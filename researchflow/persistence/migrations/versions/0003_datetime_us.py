"""Keep microsecond precision on MySQL DATETIME columns

MySQL's DATETIME defaults to second precision, which truncates timestamps and
collapses the ordering of steps that run within the same second.

Revision ID: 0003_datetime_us
Revises: 0002_orchestration
Create Date: 2026-10-14
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME

revision = "0003_datetime_us"
down_revision = "0002_orchestration"
branch_labels = None
depends_on = None

# (table, column, nullable)
COLUMNS = [
    ("tasks", "created_at", False),
    ("agent_runs", "created_at", False),
    ("agent_runs", "started_at", True),
    ("agent_runs", "finished_at", True),
    ("reports", "created_at", False),
    ("run_steps", "started_at", False),
    ("run_steps", "finished_at", True),
    ("tool_calls", "created_at", False),
]


def _is_mysql() -> bool:
    return op.get_bind().dialect.name == "mysql"


def upgrade() -> None:
    if not _is_mysql():  # SQLite already stores microseconds
        return
    for table, column, nullable in COLUMNS:
        op.alter_column(table, column, type_=MYSQL_DATETIME(fsp=6), existing_type=sa.DateTime(), existing_nullable=nullable)


def downgrade() -> None:
    if not _is_mysql():
        return
    for table, column, nullable in COLUMNS:
        op.alter_column(table, column, type_=sa.DateTime(), existing_type=MYSQL_DATETIME(fsp=6), existing_nullable=nullable)
