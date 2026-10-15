"""Phase 2: routing columns on agent_runs, plus run_steps and tool_calls

Revision ID: 0002_orchestration
Revises: 0001_mvp0
Create Date: 2026-09-19
"""
import sqlalchemy as sa
from alembic import op

revision = "0002_orchestration"
down_revision = "0001_mvp0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_runs", sa.Column("route_reason", sa.String(255), nullable=True))
    op.add_column("agent_runs", sa.Column("route_confidence", sa.Float(), nullable=True))
    op.add_column("agent_runs", sa.Column("degraded_from", sa.String(32), nullable=True))
    op.add_column("agent_runs", sa.Column("iterations", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("agent_runs", sa.Column("resume_count", sa.Integer(), nullable=False, server_default="0"))

    op.create_table(
        "run_steps",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("run_id", sa.String(40), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("step_key", sa.String(64), nullable=False),
        sa.Column("node_name", sa.String(64), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(32), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("output_summary", sa.Text(), nullable=True),
        sa.UniqueConstraint("run_id", "step_key", "attempt", name="uq_run_steps_key_attempt"),
    )
    op.create_index("ix_run_steps_run_id", "run_steps", ["run_id"])

    op.create_table(
        "tool_calls",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("run_id", sa.String(40), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("step_id", sa.String(40), sa.ForeignKey("run_steps.id"), nullable=True),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("arguments_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tool_calls_run_id", "tool_calls", ["run_id"])


def downgrade() -> None:
    # Child tables first; their indexes go with them (dropping an index that a
    # foreign key still needs fails on MySQL -- see 0001).
    op.drop_table("tool_calls")
    op.drop_table("run_steps")
    for column in ("resume_count", "iterations", "degraded_from", "route_confidence", "route_reason"):
        op.drop_column("agent_runs", column)
