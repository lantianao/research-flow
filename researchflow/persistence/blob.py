import hashlib
import zlib
from dataclasses import dataclass

COMPRESSION_ZLIB = "zlib"


@dataclass(frozen=True)
class EncodedBlob:
    compression: str
    original_size: int
    sha256: str
    data: bytes


def encode_text(text: str) -> EncodedBlob:
    raw = text.encode("utf-8")
    return EncodedBlob(
        compression=COMPRESSION_ZLIB,
        original_size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        data=zlib.compress(raw),
    )


def decode_text(compression: str, data: bytes, sha256: str) -> str:
    if compression != COMPRESSION_ZLIB:
        raise ValueError(f"Unsupported compression: {compression}")
    raw = zlib.decompress(data)
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("Blob checksum mismatch")
    return raw.decode("utf-8")
