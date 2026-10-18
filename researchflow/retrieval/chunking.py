"""Chunking with the metadata citations need: order, page and heading path."""
import hashlib
import re
from dataclasses import dataclass

from langchain_text_splitters import RecursiveCharacterTextSplitter

PARSER_VERSION = "upstream-loader-1"

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$", re.M)


@dataclass(frozen=True)
class ParsedPart:
    """One unit as the upstream loader produced it (a PDF page, a whole text file, ...)."""

    text: str
    page: int | None = None


@dataclass(frozen=True)
class TextChunk:
    ordinal: int
    text: str
    page: int | None
    heading_path: str | None

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _heading_path(text: str) -> str | None:
    """Best-effort markdown heading trail, used to label where a chunk came from."""
    trail: dict[int, str] = {}
    for match in _HEADING.finditer(text):
        level = len(match.group(1))
        trail[level] = match.group(2).strip()
        for deeper in [lvl for lvl in trail if lvl > level]:
            del trail[deeper]
    if not trail:
        return None
    return " > ".join(trail[level] for level in sorted(trail))[:512]


def chunk_parts(parts: list[ParsedPart], *, chunk_size: int, chunk_overlap: int) -> list[TextChunk]:
    splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    chunks: list[TextChunk] = []
    for part in parts:
        if not part.text or not part.text.strip():
            continue
        heading = _heading_path(part.text)
        for piece in splitter.split_text(part.text):
            if piece.strip():
                chunks.append(TextChunk(ordinal=len(chunks), text=piece, page=part.page, heading_path=heading))
    return chunks
