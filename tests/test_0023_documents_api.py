import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api import main as api
from app.core.config import get_settings
from app.rag import store
from app.rag.documents import catalog, jobs

BASE = "/api/documents"
DOC = "1" * 64


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> httpx.AsyncClient:
    monkeypatch.setattr(get_settings(), "api_keys", "test")
    monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
    return httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.ASGITransport(app=api.app),
        headers={"X-API-Key": "test"},
    )


async def _finish(client: httpx.AsyncClient, accepted: httpx.Response) -> dict:
    assert accepted.status_code == 202, accepted.text
    job = accepted.json()
    async with asyncio.timeout(10):
        while True:
            status = (await client.get(f"{BASE}/jobs/{job['job_id']}")).json()
            if status["status"] in ("done", "failed"):
                return status
            await asyncio.sleep(0.01)


async def test_reindex_single_flight_progress_and_sanitization(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def rebuild(*, on_progress: jobs.Progress, **kwargs: object) -> dict:
        on_progress(3, 8)
        started.set()
        await release.wait()
        raise RuntimeError("postgresql://private/hidden")

    monkeypatch.setattr(store, "reindex_embeddings", rebuild)
    monkeypatch.setattr(store, "get_index_status", AsyncMock(return_value={}))
    async with client:
        response = await client.post(BASE + "/reindex", json={"scope": "all"})
        assert response.status_code == 202
        await asyncio.wait_for(started.wait(), 2)
        job_id = response.json()["job_id"]
        info = (await client.get(BASE + "/index-status")).json()
        assert info["active_reindex_job_id"] == job_id
        current = (await client.get(f"{BASE}/jobs/{job_id}")).json()
        assert current["progress"] == {"processed": 3, "total": 8}
        conflict = await client.post(BASE + "/reindex", json={"scope": "sparse_only"})
        assert conflict.status_code == 409
        release.set()
        job = await _finish(client, response)
        assert job["status"] == "failed" and job["error"]
        assert "private" not in str(job) and "Traceback" not in str(job)
        assert (await client.get(BASE + "/index-status")).json()["active_reindex_job_id"] is None


async def test_document_endpoints_require_key_and_validate_inputs(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with client:
        for method, suffix in [
            ("GET", ""),
            ("GET", "/index-status"),
            ("GET", "/jobs/id"),
            ("POST", "/reindex"),
            ("POST", "/import"),
            ("POST", f"/{DOC}/reparse"),
            ("DELETE", f"/{DOC}"),
        ]:
            res = await client.request(method, BASE + suffix, headers={"X-API-Key": "wrong"})
            assert res.status_code == 401
        assert (await client.get(BASE + "/jobs/absent")).status_code == 404
        assert (await client.delete(BASE + "/bad-id")).status_code == 422
        assert (await client.post(BASE + "/reindex", json={"scope": "bad"})).status_code == 422
        invalid = await client.post(BASE + "/import", files={"file": ("test.exe", b"x")})
        assert invalid.status_code in (400, 415, 422)
        monkeypatch.setattr(catalog, "_MAX_BYTES", 2)
        large = await client.post(BASE + "/import", files={"file": ("test.pdf", b"abc")})
        assert large.status_code == 413


@pytest.mark.skipif(os.getenv("FINRAG_SKIP_DB") == "1", reason="需要 PostgreSQL")
async def test_document_lifecycle_real_postgres(client: httpx.AsyncClient) -> None:
    pool = await store.init_store()
    html = (
        "<h2>合并利润表</h2><p>单位：元</p>"
        "<table><tr><th>项目</th><th>2024年</th></tr>"
        "<tr><td>营业收入</td><td>102</td></tr></table>"
    ).encode()
    try:
        await pool.execute("TRUNCATE rag.disclosure_documents, rag.documents CASCADE")
        await store.reset_lexical_index()
        async with client:
            files = {"file": ("annual.html", html)}
            imported = await _finish(
                client,
                await client.post(
                    BASE + "/import",
                    files=files,
                    data={"company": "甲公司", "filing_date": "2025-03-01"},
                ),
            )
            assert imported["status"] == "done", imported
            doc = imported["document_id"]
            duplicate = await _finish(client, await client.post(BASE + "/import", files=files))
            assert duplicate["result"]["status"] == "skipped"
            page = (await client.get(BASE, params={"q": "甲公", "limit": 1})).json()
            assert page["total"] == 1
            item = page["items"][0]
            assert item["id"] == doc and item["report_year"] == 2024
            assert item["values_count"] and item["chunks_count"] == item["sparse_chunks_count"] > 0
            assert not item["external_text_review"] and not item["external_vision"]
            assert not (await client.get(BASE, params={"offset": 1})).json()["items"]
            reparsed = await _finish(client, await client.post(f"{BASE}/{doc}/reparse"))
            assert reparsed["status"] == "done"
            rebuilt = await _finish(
                client,
                await client.post(
                    BASE + "/reindex",
                    json={"document_id": doc, "scope": "sparse_only"},
                ),
            )
            assert rebuilt["status"] == "done"
            assert (await client.get(BASE)).json()["items"][0]["parse_revision"] == 2
            status = (await client.get(BASE + "/index-status")).json()
            assert status["index_consistent"] and status["disclosure_documents"] == 1
            assert (await client.delete(f"{BASE}/{doc}")).json() == {
                "deleted": True,
                "document_id": doc,
            }
            assert (await client.delete(f"{BASE}/{doc}")).status_code == 404
            status = (await client.get(BASE + "/index-status")).json()
            assert status["total_chunks"] == status["sparse_chunks"] == status["bm25_chunks"] == 0
            assert not await pool.fetchval("SELECT count(*) FROM rag.term_df")
            assert await pool.fetchval("SELECT n_chunks FROM rag.corpus_stats") == 0
    finally:
        await store.close_store()


async def test_reparse_lock_and_bounded_job_history(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def reparse(document_id: str) -> list[dict]:
        await release.wait()
        return [{"id": document_id, "status": "reparsed"}]

    monkeypatch.setattr(catalog, "reparse_stored", reparse)
    async with client:
        path = f"{BASE}/{DOC}/reparse"
        first = await client.post(path)
        assert first.status_code == 202
        try:
            assert (await client.post(path)).status_code == 409
        finally:
            release.set()
        assert (await _finish(client, first))["status"] == "done"
        for _ in range(50):
            last = await client.post(path)
            await asyncio.sleep(0)
            assert last.status_code == 202
        assert (await client.get(f"{BASE}/jobs/{first.json()['job_id']}")).status_code == 404
        assert (await _finish(client, last))["status"] == "done"
