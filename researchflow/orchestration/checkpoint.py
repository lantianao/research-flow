"""MySQL checkpointer (ADR-004 / ADR-013).

Uses the community `langgraph-checkpoint-mysql` AIOMySQLSaver. Its tables are
created by the library's own `setup()`, not by Alembic -- the documented
deviation from ADR-004.
"""
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.base import BaseCheckpointSaver

from researchflow.config import Settings

logger = logging.getLogger(__name__)


def _aiomysql_dsn(settings: Settings) -> str:
    """AIOMySQLSaver wants a plain MySQL DSN, not the SQLAlchemy URL."""
    url = settings.resolved_database_url()
    dsn = url.replace("mysql+aiomysql://", "mysql://", 1)
    return dsn if "autocommit=" in dsn else f"{dsn}{'&' if '?' in dsn else '?'}autocommit=true"


@asynccontextmanager
async def checkpointer(settings: Settings) -> AsyncIterator[BaseCheckpointSaver | None]:
    """Yield a ready checkpointer, or None when checkpointing is disabled/unsupported."""
    if not settings.checkpoint_enabled or not settings.resolved_database_url().startswith("mysql+aiomysql://"):
        # Unit tests run on SQLite; they inject their own saver when they need one.
        yield None
        return

    from langgraph.checkpoint.mysql.aio import AIOMySQLSaver  # noqa: PLC0415 - optional dependency

    async with AIOMySQLSaver.from_conn_string(_aiomysql_dsn(settings)) as saver:
        await saver.setup()  # idempotent
        logger.info("MySQL checkpointer ready")
        yield saver
