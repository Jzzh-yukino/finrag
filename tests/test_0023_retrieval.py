import subprocess
import sys

import pytest

from app.core.config import Settings


@pytest.mark.parametrize(
    "options",
    [
        {"embedding_backend": "other"},
        {"lexical_mode": "other"},
        {"rerank_backend": "other"},
        {
            "embedding_mode": "local",
            "embedding_backend": "fastembed",
            "lexical_mode": "bge_m3_sparse",
        },
    ],
)
def test_invalid_retrieval_profile(options: dict) -> None:
    with pytest.raises(ValueError):
        Settings(**options)


def test_mock_sparse_encoding_needs_no_torch() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from app.rag.ingest import encode_query
from app.rag.embeddings import reset_embedder
from app.core.config import get_settings
settings = get_settings()
settings.embedding_mode = "mock"
settings.lexical_mode = "bge_m3_sparse"
dense, sparse = encode_query("Revenue 营收")
reset_embedder()
assert dense.shape == (settings.embedding_dim,)
assert sparse and sparse == encode_query("Revenue 营收")[1]
assert all(type(k) is int and type(v) is float and v > 0 for k, v in sparse.items())
assert not {"torch", "FlagEmbedding"}.intersection(sys.modules)
""",
        ],
        check=True,
    )


@pytest.mark.parametrize("strategy", ["rrf", "minmax", "rrf_rerank"])
async def test_sparse_recall_has_no_translation_or_bm25(
    monkeypatch: pytest.MonkeyPatch, strategy: str
) -> None:
    from unittest.mock import AsyncMock, Mock

    from app.core.config import get_settings
    from app.rag import graph, ingest, rerank, store

    monkeypatch.setattr(get_settings(), "lexical_mode", "bge_m3_sparse")
    monkeypatch.setattr(get_settings(), "fusion_strategy", strategy)
    monkeypatch.setattr(get_settings(), "embed_in_thread", True)
    encode = AsyncMock(return_value=([0.1], {7: 1.0}))
    monkeypatch.setattr(ingest, "encode_query_async", encode)
    row = {"source": "doc", "text": "收入", "chunk_index": 1, "score": 0.5}
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value={}))
    monkeypatch.setattr(store, "vector_search", AsyncMock(return_value=[row]))
    monkeypatch.setattr(store, "sparse_search", AsyncMock(return_value=[row]))
    monkeypatch.setattr(store, "keyword_search", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(graph, "english_search_terms", Mock(side_effect=AssertionError))
    monkeypatch.setattr(rerank, "get_reranker", lambda: Mock(rerank=lambda q, texts: [0.8]))
    result = await graph.retrieve({"question": "收入", "industries": [], "document_id": "doc"})
    encode.assert_awaited_once()
    detail = result["trace"][0]["detail"]
    assert detail["sparse_hits"] == detail["keyword_hits"] == detail["both_hits"] == 1
    item = detail["items"][0]
    assert item["via"][:2] == ["vector", "sparse"]
    if strategy == "rrf_rerank":
        assert item["rerank_score"] == 0.8 and "rerank" in item["via"]
        assert detail["rerank_model"] == get_settings().rerank_model


@pytest.mark.parametrize("backend", ["auto", "flag"])
def test_optional_multilingual_reranker(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app.core.config import get_settings
    from app.rag import rerank

    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_mode", "local")
    monkeypatch.setattr(settings, "embedding_backend", "bge_m3")
    monkeypatch.setattr(settings, "embedding_device", "auto")
    monkeypatch.setattr(settings, "rerank_backend", backend)
    monkeypatch.setattr(settings, "rerank_model", "BAAI/bge-reranker-v2-m3")
    monkeypatch.setattr(rerank, "_encoder", None)
    monkeypatch.setattr(rerank, "_load_failed", False)

    class FakeFlag:
        def __init__(self, model: str, *, devices: list[str], use_fp16: bool) -> None:
            assert model == settings.rerank_model and devices == ["cuda:0"] and use_fp16

        def compute_score(self, pairs: list[list[str]]) -> list[float]:
            assert pairs == [["q", "one"], ["q", "two"]]
            return [0.1, 0.9]

    monkeypatch.setitem(sys.modules, "FlagEmbedding", SimpleNamespace(FlagReranker=FakeFlag))
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True),
            inference_mode=nullcontext,
        ),
    )
    rows = [{"text": "one"}, {"text": "two"}]
    result = rerank.rerank("q", rows)
    assert result[0] == {"text": "two", "rerank_score": 0.9, "via": ["rerank"]}
    monkeypatch.setattr(rerank, "_encoder", None)
    monkeypatch.setitem(sys.modules, "FlagEmbedding", None)
    assert rerank.rerank("q", rows) == rows
