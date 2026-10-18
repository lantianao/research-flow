"""Cache keys: `rf:{env}:{type}:{version}:{sha256(canonical_input)}` (DESIGN §13.1).

The canonical input is sorted JSON of every field that can change the result, so a
changed model, prompt template, tokenizer or index version naturally yields a new key.
Raw prompts, document text and credentials never enter a key -- only their hash.
"""
import hashlib
import json
from typing import Any


def canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def cache_key(environment: str, cache_type: str, version: str, payload: dict[str, Any]) -> str:
    return f"rf:{environment}:{cache_type}:{version}:{digest(payload)}"
