"""SQL for documents, versions and chunks. One transaction per method."""
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.ids import new_id, utcnow
from researchflow.persistence.blob import decode_text, encode_bytes, encode_text
from researchflow.persistence.models import (
    Chunk,
    Document,
    DocumentBlob,
    DocumentStatus,
    DocumentText,
    DocumentVersion,
)


class DocumentRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def find_by_hash(self, user_id: str, content_hash: str) -> Document | None:
        async with self._sessions() as session:
            return (
                await session.execute(
                    select(Document).where(Document.user_id == user_id, Document.content_hash == content_hash)
                )
            ).scalar_one_or_none()

    async def get(self, document_id: str, user_id: str) -> tuple[Document, DocumentVersion | None] | None:
        async with self._sessions() as session:
            document = (
                await session.execute(select(Document).where(Document.id == document_id, Document.user_id == user_id))
            ).scalar_one_or_none()
            if document is None:
                return None
            if document.active_version_id:
                query = select(DocumentVersion).where(DocumentVersion.id == document.active_version_id)
            else:  # no active version yet: report on the latest attempt
                query = (
                    select(DocumentVersion)
                    .where(DocumentVersion.document_id == document.id)
                    .order_by(DocumentVersion.version.desc())
                    .limit(1)
                )
            return document, (await session.execute(query)).scalar_one_or_none()

    async def list_documents(self, user_id: str) -> list[Document]:
        async with self._sessions() as session:
            result = await session.execute(
                select(Document)
                .where(Document.user_id == user_id, Document.status != DocumentStatus.DELETED)
                .order_by(Document.created_at.desc())
            )
            return list(result.scalars())

    async def active_version_ids(self, user_id: str) -> list[str]:
        """Retrieval pins these ids, so a half-indexed version is never searchable."""
        async with self._sessions() as session:
            result = await session.execute(
                select(Document.active_version_id).where(
                    Document.user_id == user_id,
                    Document.status == DocumentStatus.ACTIVE,
                    Document.active_version_id.is_not(None),
                )
            )
            return [row[0] for row in result.all()]

    async def create_version(
        self,
        *,
        user_id: str,
        filename: str,
        media_type: str,
        content_hash: str,
        raw: bytes,
        parser_version: str,
        tokenizer_version: str,
        embedding_model: str,
        document_id: str | None = None,
    ) -> tuple[str, str]:
        """Create a document (or add a version to one) and store the uploaded bytes."""
        async with self._sessions.begin() as session:
            now = utcnow()
            if document_id is None:
                document_id = new_id("doc")
                session.add(
                    Document(
                        id=document_id,
                        user_id=user_id,
                        filename=filename,
                        media_type=media_type,
                        content_hash=content_hash,
                        status=DocumentStatus.INDEXING,
                        created_at=now,
                    )
                )
                await session.flush()
                next_version = 1
            else:
                await session.execute(
                    update(Document).where(Document.id == document_id).values(status=DocumentStatus.INDEXING)
                )
                current = (
                    await session.execute(
                        select(func.max(DocumentVersion.version)).where(DocumentVersion.document_id == document_id)
                    )
                ).scalar()
                next_version = (current or 0) + 1

            version_id = new_id("dver")
            session.add(
                DocumentVersion(
                    id=version_id,
                    document_id=document_id,
                    version=next_version,
                    parser_version=parser_version,
                    tokenizer_version=tokenizer_version,
                    embedding_model=embedding_model,
                    index_status="indexing",
                    created_at=now,
                )
            )
            await session.flush()
            blob = encode_bytes(raw)
            session.add(
                DocumentBlob(
                    document_version_id=version_id,
                    compression=blob.compression,
                    original_size=blob.original_size,
                    sha256=blob.sha256,
                    data=blob.data,
                )
            )
            return document_id, version_id

    async def save_parsed_text(self, version_id: str, text: str) -> None:
        blob = encode_text(text)
        async with self._sessions.begin() as session:
            session.add(
                DocumentText(
                    document_version_id=version_id,
                    compression=blob.compression,
                    original_size=blob.original_size,
                    sha256=blob.sha256,
                    data=blob.data,
                )
            )

    async def get_parsed_text(self, version_id: str) -> str | None:
        async with self._sessions() as session:
            row = (
                await session.execute(select(DocumentText).where(DocumentText.document_version_id == version_id))
            ).scalar_one_or_none()
            return decode_text(row.compression, row.data, row.sha256) if row else None

    async def save_chunks(self, version_id: str, chunks: list[dict]) -> list[str]:
        """`chunks` rows carry ordinal, heading_path, page, char_count and content_hash."""
        chunk_ids: list[str] = []
        async with self._sessions.begin() as session:
            for chunk in chunks:
                chunk_id = new_id("chk")
                chunk_ids.append(chunk_id)
                session.add(Chunk(id=chunk_id, document_version_id=version_id, **chunk))
        return chunk_ids

    async def activate_version(self, document_id: str, version_id: str, chunk_count: int) -> None:
        """Flip active only once the index is complete (DESIGN §12.1)."""
        now = utcnow()
        async with self._sessions.begin() as session:
            await session.execute(
                update(DocumentVersion)
                .where(DocumentVersion.id == version_id)
                .values(index_status="active", chunk_count=chunk_count, activated_at=now)
            )
            await session.execute(
                update(Document)
                .where(Document.id == document_id)
                .values(active_version_id=version_id, status=DocumentStatus.ACTIVE)
            )

    async def fail_version(self, document_id: str, version_id: str, message: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(DocumentVersion)
                .where(DocumentVersion.id == version_id)
                .values(index_status="failed", error_message=message[:500])
            )
            # A previously active version keeps serving; only a document that never
            # indexed successfully is marked failed.
            await session.execute(
                update(Document)
                .where(Document.id == document_id, Document.active_version_id.is_(None))
                .values(status=DocumentStatus.FAILED)
            )

    async def mark_deleted(self, document_id: str, user_id: str) -> bool:
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(Document)
                .where(
                    Document.id == document_id,
                    Document.user_id == user_id,
                    Document.status != DocumentStatus.DELETED,
                )
                .values(status=DocumentStatus.DELETED, active_version_id=None)
            )
            return result.rowcount == 1

    async def superseded_version_ids(self, document_id: str, keep_version_id: str) -> list[str]:
        async with self._sessions() as session:
            result = await session.execute(
                select(DocumentVersion.id).where(
                    DocumentVersion.document_id == document_id, DocumentVersion.id != keep_version_id
                )
            )
            return [row[0] for row in result.all()]
