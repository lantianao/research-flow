"""Ingestion: validate -> store -> parse -> chunk -> embed -> index -> activate (DESIGN §12.1).

Parsing reuses the upstream loaders (`gpt_researcher/document/document.py`), so PDF,
DOCX, MD, TXT, CSV and HTML all come for free.
"""
import hashlib
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

from researchflow.config import Settings
from researchflow.errors import ErrorCode, RFError
from researchflow.persistence.documents import DocumentRepository
from researchflow.retrieval.chunking import PARSER_VERSION, ParsedPart, chunk_parts
from researchflow.retrieval.embeddings import Embedder
from researchflow.retrieval.qdrant_index import IndexPoint, QdrantIndex
from researchflow.retrieval.sparse import build_sparse
from researchflow.retrieval.tokenize import TOKENIZER_VERSION

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {"pdf", "txt", "md", "markdown", "docx", "doc", "csv", "html", "htm"}
# Decoded in-process: no loader, no network, and markdown keeps its heading markers.
TEXT_EXTENSIONS = {"txt", "md", "markdown"}


@dataclass(frozen=True)
class Upload:
    filename: str
    media_type: str
    data: bytes

    @property
    def extension(self) -> str:
        return Path(self.filename).suffix.lstrip(".").lower()

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


class IngestionService:
    def __init__(
        self,
        *,
        settings: Settings,
        documents: DocumentRepository,
        index: QdrantIndex,
        embedder: Embedder,
    ) -> None:
        self._settings = settings
        self._documents = documents
        self._index = index
        self._embedder = embedder

    def validate(self, upload: Upload) -> None:
        if not upload.data:
            raise RFError(422, ErrorCode.INVALID_REQUEST, "Uploaded file is empty")
        if len(upload.data) > self._settings.max_upload_bytes:
            raise RFError(
                422, ErrorCode.INVALID_REQUEST, f"File exceeds MAX_UPLOAD_BYTES ({self._settings.max_upload_bytes} bytes)"
            )
        if upload.extension not in SUPPORTED_EXTENSIONS:
            raise RFError(
                422,
                ErrorCode.INVALID_REQUEST,
                f"Unsupported file type '{upload.extension}'; supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
            )

    async def register(self, upload: Upload, user_id: str) -> tuple[str, str, bool]:
        """Create the version row up front so the API can return a status handle.

        Returns (document_id, version_id, is_duplicate); a byte-identical re-upload of
        an already indexed document is a no-op.
        """
        self.validate(upload)
        existing = await self._documents.find_by_hash(user_id, upload.content_hash)
        if existing is not None and existing.active_version_id:
            return existing.id, existing.active_version_id, True

        document_id, version_id = await self._documents.create_version(
            user_id=user_id,
            filename=upload.filename,
            media_type=upload.media_type,
            content_hash=upload.content_hash,
            raw=upload.data,
            parser_version=PARSER_VERSION,
            tokenizer_version=TOKENIZER_VERSION,
            embedding_model=self._embedder.model,
            document_id=existing.id if existing else None,
        )
        return document_id, version_id, False

    async def index_version(self, upload: Upload, user_id: str, document_id: str, version_id: str) -> int:
        """Parse, chunk, embed and index one version, then activate it. Returns chunk count."""
        try:
            parts = await self._parse(upload)
            text = "\n\n".join(part.text for part in parts)
            if not text.strip():
                raise RFError(422, ErrorCode.INVALID_REQUEST, "No readable text found in the document")
            await self._documents.save_parsed_text(version_id, text)

            chunks = chunk_parts(
                parts, chunk_size=self._settings.chunk_size, chunk_overlap=self._settings.chunk_overlap
            )
            if not chunks:
                raise RFError(422, ErrorCode.INVALID_REQUEST, "Document produced no chunks")

            chunk_ids = await self._documents.save_chunks(
                version_id,
                [
                    {
                        "ordinal": chunk.ordinal,
                        "heading_path": chunk.heading_path,
                        "page": chunk.page,
                        "char_count": len(chunk.text),
                        "content_hash": chunk.content_hash,
                    }
                    for chunk in chunks
                ],
            )

            vectors = await self._embedder.embed_documents([chunk.text for chunk in chunks])
            await self._index.ensure_collection(len(vectors[0]))
            await self._index.upsert(
                [
                    IndexPoint(
                        chunk_id=chunk_id,
                        text=chunk.text,
                        dense=vector,
                        sparse=build_sparse(chunk.text),
                        payload={
                            "user_id": user_id,
                            "document_id": document_id,
                            "version_id": version_id,
                            "filename": upload.filename,
                            "source": upload.filename,
                            "ordinal": chunk.ordinal,
                            "page": chunk.page,
                            "heading_path": chunk.heading_path,
                        },
                    )
                    for chunk_id, chunk, vector in zip(chunk_ids, chunks, vectors, strict=True)
                ]
            )

            await self._documents.activate_version(document_id, version_id, len(chunks))
            for stale in await self._documents.superseded_version_ids(document_id, version_id):
                await self._index.delete_version(stale)
            logger.info("document indexed", extra={"document_id": document_id, "chunks": len(chunks)})
            return len(chunks)
        except Exception as exc:
            message = exc.message if isinstance(exc, RFError) else f"{type(exc).__name__}: {exc}"
            logger.exception("ingestion failed", extra={"document_id": document_id, "version_id": version_id})
            await self._documents.fail_version(document_id, version_id, message)
            await self._index.delete_version(version_id)  # leave no half-indexed points behind
            raise

    async def delete(self, document_id: str, user_id: str) -> bool:
        if not await self._documents.mark_deleted(document_id, user_id):
            return False
        await self._index.delete_document(user_id, document_id)
        return True

    async def _parse(self, upload: Upload) -> list[ParsedPart]:
        """Plain text is decoded directly; everything else goes through the upstream loaders.

        Markdown deliberately skips `UnstructuredMarkdownLoader`: it downloads NLTK data
        (so it fails offline) and strips `#` markers, which would destroy heading paths.
        """
        if upload.extension in TEXT_EXTENSIONS:
            return [ParsedPart(text=upload.data.decode("utf-8", errors="replace"))]

        from gpt_researcher.document.document import DocumentLoader  # noqa: PLC0415 - heavy import

        with tempfile.TemporaryDirectory(prefix="rf-ingest-") as directory:
            path = Path(directory) / Path(upload.filename).name
            path.write_bytes(upload.data)
            documents = await DocumentLoader(directory)._load_document(str(path), upload.extension)
        return [
            ParsedPart(text=document.page_content, page=_page_of(document))
            for document in documents
            if getattr(document, "page_content", "")
        ]


def _page_of(document: object) -> int | None:
    page = getattr(document, "metadata", {}).get("page")
    if isinstance(page, int):
        return page + 1  # upstream PDF pages are zero-based
    return None
