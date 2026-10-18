"""Pure-function retrieval pieces: tokenisation, sparse vectors, RRF, chunking."""
import pytest

from researchflow.retrieval.chunking import ParsedPart, chunk_parts
from researchflow.retrieval.fusion import rrf_fuse
from researchflow.retrieval.sparse import build_sparse, token_id
from researchflow.retrieval.tokenize import tokenize


def test_tokenize_keeps_identifiers_and_segments_chinese():
    tokens = tokenize("Redis Streams XREADGROUP 用于事件驱动架构 gpt-5.6-luna")
    assert "xreadgroup" in tokens  # lowercased
    assert "gpt-5.6-luna" in tokens  # identifiers survive as one token
    assert any("事件" in token for token in tokens)  # CJK is segmented, not dropped
    assert all(token.strip() for token in tokens)


def test_tokenize_is_stable_between_indexing_and_query():
    assert tokenize("Qdrant 混合检索") == tokenize("Qdrant 混合检索")


def test_sparse_vector_counts_terms_and_hashes_stably():
    sparse = build_sparse("redis redis streams")
    assert len(sparse.indices) == 2  # two distinct terms
    assert sorted(sparse.values) == [1.0, 2.0]  # "redis" twice
    assert sparse.indices[sparse.values.index(2.0)] == token_id("redis")
    assert bool(sparse)
    assert not bool(build_sparse("   "))


def test_rrf_fuses_both_paths_and_keeps_provenance():
    fused = rrf_fuse({"dense": [("a", 0.9), ("b", 0.8)], "bm25": [("b", 11.0), ("c", 7.0)]}, k=60)
    by_id = {hit.chunk_id: hit for hit in fused}
    # "b" is ranked by both retrievers, so it wins even though it is second in each
    assert fused[0].chunk_id == "b"
    assert by_id["b"].rrf_score == pytest.approx(1 / 62 + 1 / 61)
    assert by_id["b"].ranks == {"dense": 2, "bm25": 1}
    assert by_id["a"].scores == {"dense": 0.9}
    assert by_id["c"].ranks == {"bm25": 2}


def test_rrf_handles_a_missing_path():
    assert [hit.chunk_id for hit in rrf_fuse({"dense": [("a", 1.0)], "bm25": []})] == ["a"]


def test_chunking_carries_page_and_heading_metadata():
    parts = [
        ParsedPart(text="# Guide\n\n## Streams\n\n" + "redis " * 400, page=1),
        ParsedPart(text="plain page", page=2),
    ]
    chunks = chunk_parts(parts, chunk_size=200, chunk_overlap=20)
    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))  # contiguous order
    assert chunks[0].heading_path == "Guide > Streams"
    assert chunks[0].page == 1
    assert chunks[-1].page == 2 and chunks[-1].heading_path is None
    assert len(chunks[0].content_hash) == 64


def test_chunking_skips_blank_parts():
    assert chunk_parts([ParsedPart(text="   ", page=1)], chunk_size=100, chunk_overlap=0) == []
