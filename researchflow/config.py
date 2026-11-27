from functools import lru_cache
from urllib.parse import quote_plus

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """ResearchFlow settings, read from environment variables and `.env`."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = Field("development", alias="APP_ENV")
    api_key: str = Field("", alias="RF_API_KEY")
    host: str = Field("127.0.0.1", alias="RF_HOST")
    port: int = Field(8000, alias="RF_PORT")
    # Mounting upstream couples our startup to its assets: backend/server/app.py
    # mounts frontend/static at import time, and its lifespan needs a writable
    # working directory. False serves the ResearchFlow API alone.
    mount_upstream: bool = Field(True, alias="RF_MOUNT_UPSTREAM")
    default_user_id: str = "usr_default"

    database_url: str = Field("", alias="DATABASE_URL")
    mysql_host: str = Field("127.0.0.1", alias="MYSQL_HOST")
    mysql_port: int = Field(3306, alias="MYSQL_PORT")
    mysql_user: str = Field("researchflow", alias="MYSQL_USER")
    mysql_password: str = Field("", alias="MYSQL_PASSWORD")
    mysql_database: str = Field("researchflow", alias="MYSQL_DATABASE")
    redis_url: str = Field("redis://127.0.0.1:6379/0", alias="REDIS_URL")

    max_concurrent_runs: int = Field(2, alias="MAX_CONCURRENT_RUNS", ge=1)
    max_run_seconds: float = Field(600, alias="MAX_RUN_SECONDS", gt=0)

    # Orchestration (Phase 2)
    enabled_workflows: str = Field("react,plan_execute", alias="ENABLED_WORKFLOWS")
    max_tool_calls: int = Field(30, alias="MAX_TOOL_CALLS", ge=1)
    max_react_iterations: int = Field(8, alias="MAX_REACT_ITERATIONS", ge=1)
    max_parallel_steps: int = Field(3, alias="MAX_PARALLEL_STEPS", ge=1)
    max_plan_steps: int = Field(3, alias="MAX_PLAN_STEPS", ge=1)
    router_confidence_threshold: float = Field(0.6, alias="ROUTER_CONFIDENCE_THRESHOLD", ge=0, le=1)
    checkpoint_enabled: bool = Field(True, alias="CHECKPOINT_ENABLED")
    resume_orphan_runs: bool = Field(True, alias="RESUME_ORPHAN_RUNS")
    max_resumes: int = Field(1, alias="MAX_RESUMES", ge=0)

    # Hybrid RAG (Phase 3)
    qdrant_url: str = Field("http://127.0.0.1:6333", alias="QDRANT_URL")
    embedding: str = Field("openai:text-embedding-3-small", alias="EMBEDDING")
    embedding_batch_size: int = Field(64, alias="EMBEDDING_BATCH_SIZE", ge=1)
    chunk_size: int = Field(1000, alias="CHUNK_SIZE", ge=100)
    chunk_overlap: int = Field(200, alias="CHUNK_OVERLAP", ge=0)
    dense_top_k: int = Field(20, alias="DENSE_TOP_K", ge=1)
    bm25_top_k: int = Field(20, alias="BM25_TOP_K", ge=1)
    rrf_k: int = Field(60, alias="RRF_K", ge=1)
    rerank_top_k: int = Field(30, alias="RERANK_TOP_K", ge=1)
    final_context_top_k: int = Field(8, alias="FINAL_CONTEXT_TOP_K", ge=1)
    reranker: str = Field("none", alias="RERANKER")  # none | llm
    bm25_tokenizer: str = Field("jieba", alias="BM25_TOKENIZER")
    max_upload_bytes: int = Field(20 * 1024 * 1024, alias="MAX_UPLOAD_BYTES", ge=1024)

    # Cache (Phase 4). Keys carry a version, so changing models/prompts/index versions
    # produces new keys instead of stale hits.
    llm_cache_enabled: bool = Field(True, alias="LLM_EXACT_CACHE_ENABLED")
    tool_cache_enabled: bool = Field(True, alias="TOOL_CACHE_ENABLED")
    retrieval_cache_enabled: bool = Field(True, alias="RETRIEVAL_CACHE_ENABLED")
    llm_cache_ttl_seconds: int = Field(3600, alias="LLM_CACHE_TTL_SECONDS", ge=1)
    tool_cache_ttl_seconds: int = Field(600, alias="TOOL_CACHE_TTL_SECONDS", ge=1)
    retrieval_cache_ttl_seconds: int = Field(900, alias="RETRIEVAL_CACHE_TTL_SECONDS", ge=1)
    cache_empty_ttl_seconds: int = Field(60, alias="CACHE_EMPTY_TTL_SECONDS", ge=1)

    # Skills and MCP (Phase 5)
    mcp_enabled: bool = Field(True, alias="MCP_ENABLED")
    mcp_allowed_servers: str = Field("github", alias="MCP_ALLOWED_SERVERS")
    github_mcp_url: str = Field("https://api.githubcopilot.com/mcp/", alias="GITHUB_MCP_URL")
    max_skills: int = Field(2, alias="MAX_SKILLS", ge=1)
    mcp_max_tools: int = Field(3, alias="MCP_MAX_TOOLS", ge=1)
    idempotency_retention_hours: int = Field(24, alias="IDEMPOTENCY_RETENTION_HOURS", ge=1)
    sse_stream_retention_seconds: int = Field(86400, alias="SSE_STREAM_RETENTION_SECONDS", ge=60)
    sse_stream_maxlen: int = Field(10000, alias="SSE_STREAM_MAXLEN", ge=100)
    sse_heartbeat_seconds: float = Field(15, alias="SSE_HEARTBEAT_SECONDS", gt=0)
    sse_poll_seconds: float = Field(0.5, alias="SSE_POLL_SECONDS", gt=0)

    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"mysql+aiomysql://{quote_plus(self.mysql_user)}:{quote_plus(self.mysql_password)}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}?charset=utf8mb4"
        )

    def stream_key(self, run_id: str) -> str:
        return f"rf:{self.app_env}:events:{run_id}"

    def workflows(self) -> tuple[str, ...]:
        return tuple(name.strip() for name in self.enabled_workflows.split(",") if name.strip())

    def mcp_servers(self) -> tuple[str, ...]:
        """Allowlist: an MCP server not listed here is never connected or called."""
        if not self.mcp_enabled:
            return ()
        return tuple(name.strip() for name in self.mcp_allowed_servers.split(",") if name.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
