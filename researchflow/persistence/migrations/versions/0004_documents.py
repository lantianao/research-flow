"""Phase 3: documents, versions, blobs, parsed text, chunks; task sources

Revision ID: 0004_documents
Revises: 0003_datetime_us
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME
from sqlalchemy.dialects.mysql import LONGBLOB

revision = "0004_documents"
down_revision = "0003_datetime_us"
branch_labels = None
depends_on = None

TS = sa.DateTime().with_variant(MYSQL_DATETIME(fsp=6), "mysql")
BLOB = sa.LargeBinary().with_variant(LONGBLOB(), "mysql")


def _content_columns(parent: str) -> list[sa.Column]:
    return [
        sa.Column("document_version_id", sa.String(40), sa.ForeignKey("document_versions.id"), primary_key=True),
        sa.Column("compression", sa.String(16), nullable=False),
        sa.Column("original_size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("data", BLOB, nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("media_type", sa.String(128), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("active_version_id", sa.String(40), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("user_id", "content_hash", name="uq_documents_user_content"),
    )
    op.create_index("ix_documents_user_id", "documents", ["user_id"])
    op.create_index("ix_documents_status", "documents", ["status"])

    op.create_table(
        "document_versions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("document_id", sa.String(40), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parser_version", sa.String(32), nullable=False),
        sa.Column("tokenizer_version", sa.String(32), nullable=False),
        sa.Column("embedding_model", sa.String(64), nullable=False),
        sa.Column("index_status", sa.String(16), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("activated_at", TS, nullable=True),
        sa.UniqueConstraint("document_id", "version", name="uq_document_versions_doc_version"),
    )
    op.create_index("ix_document_versions_document_id", "document_versions", ["document_id"])
    op.create_index("ix_document_versions_index_status", "document_versions", ["index_status"])

    op.create_table("document_blobs", *_content_columns("document_blobs"))
    op.create_table("document_texts", *_content_columns("document_texts"))

    op.create_table(
        "chunks",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("document_version_id", sa.String(40), sa.ForeignKey("document_versions.id"), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("heading_path", sa.String(512), nullable=True),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("document_version_id", "ordinal", name="uq_chunks_version_ordinal"),
    )
    op.create_index("ix_chunks_document_version_id", "chunks", ["document_version_id"])

    op.add_column("tasks", sa.Column("sources", sa.String(64), nullable=False, server_default="web"))


def downgrade() -> None:
    # Child tables first; indexes go with them (see 0001 for the MySQL FK-index trap).
    op.drop_column("tasks", "sources")
    op.drop_table("chunks")
    op.drop_table("document_texts")
    op.drop_table("document_blobs")
    op.drop_table("document_versions")
    op.drop_table("documents")
