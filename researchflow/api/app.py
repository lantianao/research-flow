"""ResearchFlow ASGI entry point: `uvicorn researchflow.api.app:app` (ADR-010)."""

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from langgraph.checkpoint.base import BaseCheckpointSaver

from researchflow.api.routes import api_router, health_router
from researchflow.config import Settings, get_settings
from researchflow.errors import ErrorCode, RFError
from researchflow.events.publisher import EventPublisher
from researchflow.ids import new_id
from researchflow.orchestration.checkpoint import checkpointer
from researchflow.orchestration.orchestrator import Orchestrator
from researchflow.persistence.db import create_engine, create_session_factory
from researchflow.persistence.repository import TaskRepository
from researchflow.runtime.runner import InProcessTaskRunner
from researchflow.services.tasks import TaskService

logger = logging.getLogger(__name__)


def _error(request: Request, status_code: int, code: str, message: str) -> JSONResponse:
    request_id = request.headers.get("X-Request-ID") or new_id("req")
    return JSONResponse(
        {"error": {"code": code, "message": message, "request_id": request_id}},
        status_code=status_code,
        headers={"X-Request-ID": request_id},
    )


def create_app(
    settings: Settings | None = None,
    *,
    orchestrator: Orchestrator | None = None,
    checkpoint_saver: BaseCheckpointSaver | None = None,
    redis: Redis | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    mount_upstream: bool = True,
) -> FastAPI:
    """Build the app. Tests inject fakes; production creates real clients from settings."""
    settings = settings or get_settings()
    upstream: Any = None
    if mount_upstream:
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
            run_orchestrator = orchestrator or Orchestrator(settings=settings, repo=repo, checkpointer=saver)
            service = TaskService(
                settings=settings,
                repo=repo,
                publisher=publisher,
                runner=InProcessTaskRunner(settings.max_concurrent_runs),
                orchestrator=run_orchestrator,
            )
            app.state.settings = settings
            app.state.repo = repo
            app.state.redis = redis_client
            app.state.publisher = publisher
            app.state.service = service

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
