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
    if backend == "auto":
        monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", None)
    assert rerank.rerank("q", rows) == rows


def test_flag_reranker_works_with_fastembed_and_respects_fp16(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app.core.config import get_settings
    from app.rag import rerank

    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_mode", "local")
    monkeypatch.setattr(settings, "embedding_backend", "fastembed")
    monkeypatch.setattr(settings, "embedding_device", "auto")
    monkeypatch.setattr(settings, "embedding_fp16", False)
    monkeypatch.setattr(settings, "rerank_backend", "flag")
    monkeypatch.setattr(settings, "rerank_model", "BAAI/bge-reranker-v2-m3")
    monkeypatch.setattr(rerank, "_encoder", None)
    monkeypatch.setattr(rerank, "_load_failed", False)

    seen: dict[str, object] = {}

    class FakeFlag:
        def __init__(self, model: str, *, devices: list[str], use_fp16: bool) -> None:
            seen.update(model=model, devices=devices, use_fp16=use_fp16)

        def compute_score(self, pairs: list[list[str]]) -> list[float]:
            return [0.2, 0.7]

    monkeypatch.setitem(sys.modules, "FlagEmbedding", SimpleNamespace(FlagReranker=FakeFlag))
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True),
            inference_mode=nullcontext,
        ),
    )
    out = rerank.rerank("q", [{"text": "a"}, {"text": "b"}])
    assert seen == {"model": "BAAI/bge-reranker-v2-m3", "devices": ["cuda:0"], "use_fp16": False}
    assert out[0]["text"] == "b" and out[0]["rerank_score"] == 0.7


def test_bge_m3_embedder_sparse_conversion_and_dim_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    import numpy as np

    from app.rag.embeddings import BGEM3Embedder

    class FakeM3:
        def __init__(self, path: str, *, devices: list[str], use_fp16: bool) -> None:
            self.devices = devices
            self.use_fp16 = use_fp16

        def encode(
            self, texts: list[str], *, batch_size: int, return_dense: bool,
            return_sparse: bool, return_colbert_vecs: bool,
        ) -> dict:
            return {
                "dense_vecs": np.ones((len(texts), 4), dtype=np.float32),
                "lexical_weights": [{"101": np.float16(0.5), "202": np.float16(0.0), "303": np.float16(-1.0)}]
                * len(texts),
            }

    monkeypatch.setitem(sys.modules, "FlagEmbedding", SimpleNamespace(BGEM3FlagModel=FakeM3))
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False), inference_mode=nullcontext),
    )
    monkeypatch.setitem(
        sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=lambda name, **kw: name)
    )
    embedder = BGEM3Embedder("BAAI/bge-m3", dim=4, device="auto", fp16=True)
    assert embedder.device == "cpu" and embedder.fp16 is False
    enc = embedder.encode(["goodwill"])
    assert enc.dense.shape == (1, 4)
    assert enc.sparse == [{101: pytest.approx(0.5, abs=1e-3)}]
    with pytest.raises(ValueError, match="维度不匹配"):
        BGEM3Embedder("BAAI/bge-m3", dim=8, device="cpu")


def test_fastembed_and_rerank_load_without_torch(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import numpy as np

    from app.core.config import get_settings
    from app.rag import rerank
    from app.rag.embeddings import LocalEmbedder

    monkeypatch.setitem(sys.modules, "torch", None)
    monkeypatch.setitem(sys.modules, "FlagEmbedding", None)
    fake_fastembed = SimpleNamespace(
        TextEmbedding=lambda model_name: SimpleNamespace(
            embed=lambda texts: [np.ones(4, dtype=np.float32) for _ in texts]
        )
    )
    fake_ce = SimpleNamespace(
        TextCrossEncoder=lambda model_name: SimpleNamespace(
            rerank=lambda q, texts: [0.3, 0.9][: len(texts)]
        )
    )
    monkeypatch.setitem(sys.modules, "fastembed", fake_fastembed)
    monkeypatch.setitem(sys.modules, "fastembed.rerank", SimpleNamespace(cross_encoder=fake_ce))
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", fake_ce)

    emb = LocalEmbedder("BAAI/bge-small-zh-v1.5", dim=4)
    assert emb.encode(["hello"]).dense.shape == (1, 4)

    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_mode", "local")
    monkeypatch.setattr(settings, "rerank_backend", "auto")
    monkeypatch.setattr(settings, "rerank_model", "BAAI/bge-reranker-v2-m3")
    monkeypatch.setattr(rerank, "_encoder", None)
    monkeypatch.setattr(rerank, "_load_failed", False)
    out = rerank.rerank("q", [{"text": "first"}, {"text": "second"}])
    assert out[0]["text"] == "second" and out[0]["rerank_score"] == 0.9
