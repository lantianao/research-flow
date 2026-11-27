"""ResearchFlow ASGI entry point: `uvicorn researchflow.api.app:app` (ADR-010)."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from langgraph.checkpoint.base import BaseCheckpointSaver

from researchflow.api.routes import api_router, health_router
from researchflow.cache.store import CacheStore
from researchflow.config import Settings, get_settings
from researchflow.errors import ErrorCode, RFError
from researchflow.events.publisher import EventPublisher
from researchflow.ids import new_id
from researchflow.orchestration.checkpoint import checkpointer
from researchflow.orchestration.orchestrator import Orchestrator
from researchflow.persistence.db import create_engine, create_session_factory
from researchflow.persistence.repository import TaskRepository
from researchflow.runtime.runner import InProcessTaskRunner
from researchflow.skills.stack import SkillStack
from researchflow.services.tasks import TaskService

logger = logging.getLogger(__name__)

# Known output sizes; anything else is probed on first use via ensure_collection.
EMBEDDING_DIMS = {"text-embedding-3-small": 1536, "text-embedding-3-large": 3072}


def _error(request: Request, status_code: int, code: str, message: str) -> JSONResponse:
    request_id = request.headers.get("X-Request-ID") or new_id("req")
    return JSONResponse(
        {"error": {"code": code, "message": message, "request_id": request_id}},
        status_code=status_code,
        headers={"X-Request-ID": request_id},
    )


def _build_rag(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    publisher: EventPublisher,
    runner: Any,
    stack: AsyncExitStack,
    client: Any | None,
    cache: Any | None = None,
) -> tuple[Any, Any]:
    """Wire Qdrant + embeddings + reranker into retrieval and ingestion services."""
    from qdrant_client import AsyncQdrantClient  # noqa: PLC0415 - optional dependency

    from researchflow.adapters.llm import UpstreamStructuredLLM  # noqa: PLC0415
    from researchflow.persistence.documents import DocumentRepository  # noqa: PLC0415
    from researchflow.retrieval.embeddings import UpstreamEmbedder  # noqa: PLC0415
    from researchflow.retrieval.ingestion import IngestionService  # noqa: PLC0415
    from researchflow.retrieval.qdrant_index import QdrantIndex, collection_name  # noqa: PLC0415
    from researchflow.retrieval.rerank import build_reranker  # noqa: PLC0415
    from researchflow.retrieval.service import RetrievalService  # noqa: PLC0415
    from researchflow.services.documents import DocumentService  # noqa: PLC0415

    qdrant_client = client or AsyncQdrantClient(url=settings.qdrant_url)
    if client is None:
        stack.push_async_callback(qdrant_client.close)

    embedder = UpstreamEmbedder(settings)
    documents = DocumentRepository(sessions)
    # Collection names carry the model and dimension, so switching models builds a new index.
    index = QdrantIndex(qdrant_client, collection_name(settings, embedder.model, EMBEDDING_DIMS.get(embedder.model, 1536)))
    retrieval = RetrievalService(
        settings=settings,
        documents=documents,
        index=index,
        embedder=embedder,
        reranker=build_reranker(settings.reranker, UpstreamStructuredLLM()),
    )
    if cache is not None:
        from researchflow.cache.retrieval_cache import CachedRetrievalService  # noqa: PLC0415
        from researchflow.retrieval.tokenize import TOKENIZER_VERSION  # noqa: PLC0415

        retrieval = CachedRetrievalService(
            retrieval, cache, settings, documents, TOKENIZER_VERSION, embedder.model
        )
    ingestion = IngestionService(settings=settings, documents=documents, index=index, embedder=embedder)
    return retrieval, DocumentService(ingestion=ingestion, documents=documents, publisher=publisher, runner=runner)


def create_app(
    settings: Settings | None = None,
    *,
    orchestrator: Orchestrator | None = None,
    orchestrator_factory: Callable[[Any], Orchestrator] | None = None,
    checkpoint_saver: BaseCheckpointSaver | None = None,
    redis: Redis | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    build_rag: Callable[..., tuple[Any, Any]] | None = None,
    skills: Any | None = None,
    qdrant: Any | None = None,
    mount_upstream: bool | None = None,
) -> FastAPI:
    """Build the app. Tests inject fakes; production creates real clients from settings."""
    settings = settings or get_settings()
    upstream: Any = None
    # None: follow RF_MOUNT_UPSTREAM. Tests pass the flag explicitly.
    if settings.mount_upstream if mount_upstream is None else mount_upstream:
        from backend.server.app import app as upstream  # noqa: PLC0415 - heavy, optional in tests

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if not settings.api_key:
            raise RuntimeError("RF_API_KEY must be set")
        async with AsyncExitStack() as stack:
            sessions = session_factory
            if sessions is None:
                engine = create_engine(settings.resolved_database_url())
                stack.push_async_callback(engine.dispose)
                sessions = create_session_factory(engine)
            redis_client = redis
            if redis_client is None:
                redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
                stack.push_async_callback(redis_client.aclose)

            repo = TaskRepository(sessions)
            publisher = EventPublisher(redis_client, settings)
            saver = await stack.enter_async_context(checkpointer(settings)) if checkpoint_saver is None else checkpoint_saver
            runner = InProcessTaskRunner(settings.max_concurrent_runs)
            # Phase 4: one store shared by the LLM, tool and retrieval caches, so hit
            # rates are reported together. Redis failures degrade to direct calls.
            cache_store = CacheStore(redis_client)

            # Hybrid RAG (Phase 3). Tests inject `retrieval`; production builds it from
            # settings. Ingestion shares the task runner, so there is no second runtime.
            builder = build_rag
            if builder is None and settings.qdrant_url:

                def builder(settings_: Settings, sessions_: Any, publisher_: Any, runner_: Any) -> tuple[Any, Any]:
                    return _build_rag(settings_, sessions_, publisher_, runner_, stack, qdrant, cache_store)

            retrieval_service, documents_service = (
                builder(settings, sessions, publisher, runner) if builder is not None else (None, None)
            )

            # Phase 5: skill registry + policy + MCP discovery, shared by the API and
            # the orchestrator so both see the same enabled skills and MCP tools.
            skill_stack = skills if skills is not None else SkillStack(settings, redis=redis_client)
            await skill_stack.sync_to_db(sessions)
            await skill_stack.discover()
            stack.push_async_callback(skill_stack.aclose)

            run_orchestrator = (
                orchestrator
                or (orchestrator_factory(retrieval_service) if orchestrator_factory else None)
                or Orchestrator(
                    settings=settings,
                    repo=repo,
                    checkpointer=saver,
                    retrieval=retrieval_service,
                    cache=cache_store,
                    skills=skill_stack,
                )
            )
            service = TaskService(
                settings=settings,
                repo=repo,
                publisher=publisher,
                runner=runner,
                orchestrator=run_orchestrator,
            )
            app.state.settings = settings
            app.state.repo = repo
            app.state.redis = redis_client
            app.state.publisher = publisher
            app.state.service = service
            app.state.retrieval = retrieval_service
            app.state.documents = documents_service
            app.state.cache = cache_store
            app.state.skills = skill_stack

            await service.recover_orphans()
            stack.push_async_callback(service.shutdown)
            if upstream is not None:
                await stack.enter_async_context(upstream.router.lifespan_context(upstream))
            logger.info("ResearchFlow API ready", extra={"upstream_mounted": upstream is not None})
            yield

    app = FastAPI(title="ResearchFlow", lifespan=lifespan)

    @app.exception_handler(RFError)
    async def _rf_error(request: Request, exc: RFError) -> JSONResponse:
        return _error(request, exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        return _error(request, 422, ErrorCode.INVALID_REQUEST, details)

    app.include_router(api_router)
    app.include_router(health_router)
    if upstream is not None:
        # Must come after ResearchFlow routes: the mount at "/" matches everything else.
        app.mount("/", upstream)
    return app


_app: FastAPI | None = None


def __getattr__(name: str) -> FastAPI:
    """Build the production app lazily so importing this module (e.g. in tests) has no side effects."""
    global _app
    if name != "app":
        raise AttributeError(name)
    if _app is None:
        from dotenv import load_dotenv  # noqa: PLC0415

        load_dotenv()  # upstream reads OPENAI_API_KEY, FAST_LLM, ... from os.environ
        _app = create_app()
    return _app
