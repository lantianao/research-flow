"""Tokenisation for BM25 sparse vectors (ADR-002/ADR-014).

Indexing and querying must use the same tokenizer, so its version is stored on
every document version and any change counts as an index version change.
"""
import re

TOKENIZER_VERSION = "jieba-1"

_LATIN = re.compile(r"[a-z0-9][a-z0-9_.+#-]*", re.I)
_CJK = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """Lowercased latin/identifier tokens plus jieba-segmented CJK runs."""
    tokens = [match.group(0).lower() for match in _LATIN.finditer(text)]
    cjk_runs = _CJK.findall(text)
    if cjk_runs:
        import jieba  # noqa: PLC0415 - loading the dictionary is expensive; only pay for CJK text

        for run in cjk_runs:
            tokens.extend(piece for piece in jieba.cut_for_search(run) if piece.strip())
    return tokens
