"""Phase 5: skills registry table and the owning skill on each tool call

Revision ID: 0005_skills
Revises: 0004_documents
Create Date: 2026-10-23
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME

revision = "0005_skills"
down_revision = "0004_documents"
branch_labels = None
depends_on = None

TS = sa.DateTime().with_variant(MYSQL_DATETIME(fsp=6), "mysql")


def upgrade() -> None:
    op.create_table(
        "skills",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("version", sa.String(16), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("name", "version", name="uq_skills_name_version"),
    )
    op.create_index("ix_skills_name", "skills", ["name"])

    op.add_column("tool_calls", sa.Column("skill", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("tool_calls", "skill")
    op.drop_table("skills")  # its index goes with it (see 0001 for the MySQL FK trap)
