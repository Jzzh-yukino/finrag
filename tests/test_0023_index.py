import os
from collections.abc import AsyncIterator
from datetime import date

import asyncpg
import pytest

from app.core.config import get_settings
from app.rag import store
from app.rag.chunker import Chunk
from app.rag.embeddings import get_embedder, reset_embedder

pytestmark = [
    pytest.mark.skipif(os.getenv("FINRAG_SKIP_DB") == "1", reason="需要 PostgreSQL"),
    pytest.mark.asyncio(loop_scope="module"),
]


@pytest.fixture
async def index(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncpg.Pool]:
    monkeypatch.setattr(get_settings(), "embedding_mode", "mock")
    reset_embedder()
    pool = await store.init_store()
    try:
        await pool.execute("TRUNCATE rag.disclosure_documents, rag.documents CASCADE")
        await store.reset_lexical_index()
        await store.upsert_document(
            "report",
            "report",
            "tech",
            "2024-03-01",
            {"report_year": 2023},
        )
        chunks = [Chunk("cash", "report", "", 0, "text"), Chunk("debt", "report", "", 1, "table")]
        vectors = get_embedder().embed(["cash", "debt"])
        await store.upsert_chunks(chunks, vectors, [{11: 2.0, 22: 1.0}, {11: 4.0}])
        yield pool
    finally:
        await store.close_store()
        reset_embedder()


async def test_sparse_inner_product_filters_and_parallel_bm25(index: asyncpg.Pool) -> None:
    weights = {11: 3.0, 22: 2.0}
    results = await store.sparse_search(weights, 2)
    assert [item["score"] for item in results] == [12.0, 8.0]
    filtered = await store.sparse_search(
        weights,
        1,
        industries=["tech"],
        document_id="report",
        years=[2023],
        prose_only=True,
        as_of_date=date(2024, 3, 1),
    )
    assert [row["text"] for row in filtered] == ["cash"]
    assert not await store.sparse_search(weights, 1, industry="other")
    assert not await store.sparse_search(weights, 1, as_of_date=date(2024, 2, 1))
    assert await store.keyword_search("debt", 1)


async def test_rebuild_preserves_bm25_and_sparse_only_preserves_dense(
    index: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    before = await index.fetch("SELECT id, embedding::text FROM rag.chunks ORDER BY id")
    df = await index.fetch("SELECT * FROM rag.term_df ORDER BY term")
    await index.execute("TRUNCATE rag.chunk_sparse_terms")
    monkeypatch.setattr(settings, "lexical_mode", "bge_m3_sparse")
    assert not (await store.get_index_status())["index_consistent"]
    progress = []
    await store.reindex_embeddings(
        sparse_only=True,
        batch_size=1,
        document_id="report",
        on_progress=lambda n, total: progress.append((n, total)),
    )
    assert progress[-1] == (2, 2)
    assert before == await index.fetch("SELECT id, embedding::text FROM rag.chunks ORDER BY id")
    original_dim = settings.embedding_dim
    try:
        monkeypatch.setattr(settings, "embedding_dim", 1024)
        reset_embedder()
        with pytest.raises(ValueError):
            await store.reindex_embeddings(document_id="report")
        await store.reindex_embeddings(batch_size=1)
        status = await store.get_index_status()
        assert status["index_consistent"] and status["db_embedding_dim"] == 1024
        assert status["sparse_chunks"] == status["bm25_chunks"] == 2
        assert df == await index.fetch("SELECT * FROM rag.term_df ORDER BY term")
        assert await index.fetchval("SELECT vector_dims(embedding) FROM rag.chunks LIMIT 1") == 1024
    finally:
        settings.embedding_dim = original_dim
        reset_embedder()
        await store.reindex_embeddings()


async def test_failed_rebuild_rolls_back_dimension_and_postings(
    index: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    before = await store.get_index_status()
    monkeypatch.setattr(settings, "embedding_dim", 1024)
    reset_embedder()

    def interrupt(processed: int, total: int) -> None:
        if processed == 1:
            raise RuntimeError("failure during migration")

    with pytest.raises(RuntimeError, match="during migration"):
        await store.reindex_embeddings(batch_size=1, on_progress=interrupt)
    settings.embedding_dim = before["embedding_dim"]
    reset_embedder()
    assert await store.get_index_status() == before
    assert await index.fetchval("SELECT to_regclass('rag.chunks_embedding_hnsw') IS NOT NULL")
    assert (await store.sparse_search({11: 1.0}, 1))[0]["score"] == 4.0


async def test_legacy_partial_backfill_does_not_certify_unknown_dense_model(
    index: asyncpg.Pool,
) -> None:
    await index.execute("TRUNCATE rag.index_meta")
    for _ in range(2):
        await store.reindex_embeddings(sparse_only=True)
        status = await store.get_index_status()
        assert not status["index_consistent"]
        assert status["indexed_sparse_model"] and not status["indexed_embedding_model"]
    await store.reindex_embeddings()
    assert (await store.get_index_status())["index_consistent"]


async def test_reindex_encoding_stage_does_not_block_concurrent_reads(
    index: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    settings = get_settings()
    original_dim = settings.embedding_dim
    entered = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    embedder = get_embedder()
    real_encode = embedder.encode

    def slow_encode(texts: list[str], *, return_sparse: bool = True):
        loop.call_soon_threadsafe(entered.set)
        fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
        fut.result(timeout=5)
        return real_encode(texts, return_sparse=return_sparse)

    try:
        monkeypatch.setattr(settings, "embedding_dim", 1024)
        reset_embedder()
        embedder = get_embedder()
        real_encode = embedder.encode
        monkeypatch.setattr(embedder, "encode", slow_encode)
        task = asyncio.create_task(store.reindex_embeddings(batch_size=1))
        await asyncio.wait_for(entered.wait(), timeout=3)
        # Concurrent status read must NOT block on an ACCESS EXCLUSIVE lock during Stage 1 encoding.
        status = await asyncio.wait_for(store.get_index_status(), timeout=2)
        assert status["total_chunks"] == 2
        release.set()
        await task
        assert (await store.get_index_status())["db_embedding_dim"] == 1024
    finally:
        release.set()
        settings.embedding_dim = original_dim
        reset_embedder()
        await store.reindex_embeddings()
