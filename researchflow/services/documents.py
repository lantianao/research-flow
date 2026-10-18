"""Document lifecycle: accept an upload, index it in the background, publish events."""
import logging

from researchflow.events.publisher import EventPublisher
from researchflow.persistence.documents import DocumentRepository
from researchflow.retrieval.ingestion import IngestionService, Upload
from researchflow.runtime.runner import TaskRunner

logger = logging.getLogger(__name__)


class DocumentService:
    def __init__(
        self,
        *,
        ingestion: IngestionService,
        documents: DocumentRepository,
        publisher: EventPublisher,
        runner: TaskRunner,
    ) -> None:
        self._ingestion = ingestion
        self.documents = documents
        self._publisher = publisher
        self._runner = runner

    async def submit(self, upload: Upload, user_id: str) -> tuple[str, str, bool]:
        """Validate and register, then index in the background (reuses the task runner)."""
        document_id, version_id, duplicate = await self._ingestion.register(upload, user_id)
        if duplicate:
            return document_id, version_id, True

        await self._publish(document_id, version_id, "document.ingesting", {"filename": upload.filename})
        self._runner.submit(version_id, lambda: self._index(upload, user_id, document_id, version_id))
        return document_id, version_id, False

    async def delete(self, document_id: str, user_id: str) -> bool:
        return await self._ingestion.delete(document_id, user_id)

    async def _index(self, upload: Upload, user_id: str, document_id: str, version_id: str) -> None:
        try:
            chunks = await self._ingestion.index_version(upload, user_id, document_id, version_id)
        except Exception as exc:
            await self._publish(
                document_id, version_id, "document.failed", {"error": f"{type(exc).__name__}: {exc}"[:300]}
            )
            return
        await self._publish(document_id, version_id, "document.indexed", {"chunk_count": chunks})

    async def _publish(self, document_id: str, version_id: str, event: str, payload: dict) -> None:
        # Document events share the run-event stream keyed by version id, so a client
        # can follow one ingestion the same way it follows a task.
        await self._publisher.publish(document_id, version_id, event, payload)
