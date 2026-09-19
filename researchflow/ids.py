import uuid
from datetime import UTC, datetime


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def utcnow() -> datetime:
    """Naive UTC timestamp, matching MySQL DATETIME columns."""
    return datetime.now(UTC).replace(tzinfo=None)
