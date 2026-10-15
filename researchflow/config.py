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


@lru_cache
def get_settings() -> Settings:
    return Settings()
