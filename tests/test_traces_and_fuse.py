"""规格 0017 问答轨迹、用量与本地遥测契约。"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import main as api
from app.core.config import get_settings
from app.infra import traces
from app.rag import answer_review, graph, ingest, llm, store
from app.rag.documents import catalog
from app.rag.documents import query as document_query


def _chunk(index: int, text: str = "营业收入100.00亿元。") -> dict:
    return {
        "citation_id": f"c{index}",
        "source": "示例公司",
        "section_path": "利润表",
        "chunk_index": index,
        "text": text,
        "score": 1.0,
    }


def test_budget_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "max_chunk_chars_in_prompt", 4)
    monkeypatch.setattr(settings, "max_context_chars", 6)
    chunks = [_chunk(1, "甲乙丙丁戊"), _chunk(2, "己庚"), _chunk(3, "辛")]
    prompt, stats = graph._build_prompt_with_stats("测试", chunks)
    assert "甲乙丙丁…（已截断）" in prompt and "己庚" in prompt and "[c3]" not in prompt
    assert stats == {
        "context_chars": 6,
        "context_truncated": True,
        "kept_chunks": 2,
        "dropped_chunks": 1,
    }
    assert graph._build_prompt("测试", chunks) == prompt
    assert chunks[0]["text"].endswith("戊")
    assert graph._build_prompt_with_stats("", chunks[:1])[1]["context_truncated"]
    assert not graph._build_prompt_with_stats("", chunks[1:])[1]["context_truncated"]
    monkeypatch.setattr(settings, "max_context_chars", 1)
    prompt, stats = graph._build_prompt_with_stats("", chunks[1:])
    assert "己庚" in prompt and "[c3]" not in prompt and stats["kept_chunks"] == 1
    assert stats["context_truncated"] and stats["context_chars"] == 2
    assert graph._build_prompt_with_stats("", [])[1]["kept_chunks"] == 0


async def test_context_isolated_across_requests_and_threads() -> None:
    real = llm.OpenAILLM.__new__(llm.OpenAILLM)
    real._model, real.calls = "stub", 0
    mock = llm.MockLLM()

    def create(messages: list[dict], **kwargs: object) -> SimpleNamespace:
        n = int(messages[0]["content"])
        resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])
        if n > 0:
            resp.usage = SimpleNamespace(prompt_tokens=n, completion_tokens=2)
        if n == 2:
            resp.usage.total_tokens = 9
        return resp

    real._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    async def request(n: int) -> dict[str, int]:
        token = llm.start_usage_scope()
        try:
            await asyncio.gather(
                asyncio.to_thread(mock.generate, "问题：测试"),
                asyncio.to_thread(real.generate, "0"),
                asyncio.to_thread(real.generate, str(n)),
            )
            return llm.get_usage()
        finally:
            llm.reset_usage_scope(token)

    first, second = await asyncio.gather(request(1), request(2))
    assert first == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "llm_calls": 3}
    assert second == {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 9, "llm_calls": 3}
    assert real.calls == 4 and mock.calls == 2
    assert not any(llm.get_usage().values())


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(get_settings(), "api_keys", "test-key")
    monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
    monkeypatch.setattr(api, "start_trace", Mock(return_value=None))
    monkeypatch.setattr(store, "_pool", None)
    return TestClient(api.app)


@pytest.mark.parametrize("empty", [True, False])
def test_ask_routes_and_usage_without_trace_store(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    empty: bool,
) -> None:
    model = llm.MockLLM()
    monkeypatch.setattr(graph, "get_llm", lambda: model)
    monkeypatch.setattr(answer_review, "get_llm", lambda: model)
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(ingest, "embed_query_async", AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(get_settings(), "embed_in_thread", True)
    monkeypatch.setattr(get_settings(), "fusion_strategy", "rrf")
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value=["示例公司"]))
    for name, idx in (("vector_search", 2), ("keyword_search", 3)):
        rows = [] if empty else [_chunk(1), {**_chunk(idx), "source": f"其他{idx}"}]
        monkeypatch.setattr(store, name, AsyncMock(return_value=rows))
    headers = {"X-API-Key": "test-key"}
    body = {"question": "示例公司营业收入是多少？"}
    sync = client.post("/ask/sync", json=body, headers=headers).json()
    stream = client.post("/ask", json=body, headers=headers)
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data:")]
    assert events[-1]["event"] == ("refuse" if empty else "answer"), events
    assert sync["route"] == events[-1]["route"] == "retrieve"
    assert (
        sync["usage"]
        == events[-1]["usage"]
        == {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "llm_calls": 0 if empty else 2,
        }
    )
    steps = {step["node"]: step["detail"] for step in sync["trace"]}
    assert steps == {e["node"]: e["detail"] for e in events if e["event"] == "node"}
    assert steps["understand_query"]["route"] == "retrieve"
    if empty:
        assert "review_answer" not in steps and "generate" not in steps and "pre_guard" not in steps
        assert steps["retrieve"]["n"] == 0 and sync["failure_class"] == "evidence_gap"
        assert sync["verdicts"] == [] and sync["refusal_reason"] == "retrieval_empty"
        return
    review = steps["review_answer"]
    assert {
        "coverage",
        "revised",
        "verdict_count",
        "supported_count",
        "issue_count",
        "review_incomplete",
    } <= review.keys()
    detail = steps["retrieve"]
    assert detail["strategy"] == "rrf" and detail["anchor"] == "示例公司"
    assert [detail[k] for k in ("n", "vector_hits", "keyword_hits", "both_hits")] == [3, 2, 2, 1]
    assert detail["raw_table_hits"] == 0
    assert detail["items"][0] == {
        "kind": "text",
        "citation_id": "c1",
        "source": "示例公司",
        "section_path": "利润表",
        "score": pytest.approx(2 / 61),
        "via": ["vector", "keyword"],
        "anchor_hit": True,
    }
    assert {
        "answer_len",
        "context_chars",
        "context_truncated",
        "kept_chunks",
        "dropped_chunks",
    } == steps["generate"].keys()
    assert review["coverage"] == "complete" and review["supported_count"] > 0


@pytest.mark.parametrize("error", [TimeoutError, RuntimeError])
def test_failure_is_recorded_once_per_endpoint(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    write = Mock()
    monkeypatch.setattr(api, "schedule_query_trace", write)
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(graph, "answer_aggregate", AsyncMock(side_effect=error("private")))
    headers = {"X-API-Key": "test-key"}
    for path in ("/ask", "/ask/sync"):
        res = client.post(path, headers=headers, json={"question": "银行2022年营业收入最高的公司"})
        assert "private" not in res.text
        assert write.call_args.kwargs["endpoint"] == path
        assert write.call_args.kwargs["route"] == "aggregate"
        status = "timeout" if error is TimeoutError else "failed"
        assert write.call_args.kwargs["final"]["status"] == status
    assert write.call_count == 2


@pytest.mark.parametrize("path", ["/api/traces", "/api/traces/summary"])
def test_trace_auth_and_unavailable(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-API-Key": "bad"}).status_code == 401
    res = client.get(path, headers={"X-API-Key": "test-key"})
    assert res.status_code == 503 and res.json() == {"detail": "遥测存储暂不可用"}


def test_trace_filters_and_contract(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    headers = {"X-API-Key": "test-key"}
    for query in (
        "?limit=0",
        "?offset=-1",
        "?limit=101",
        "?route=bad",
        "?status=bad",
        "/summary?window_hours=-1",
        "/summary?window_hours=8761",
    ):
        assert client.get("/api/traces" + query, headers=headers).status_code == 422
    listing = AsyncMock(return_value={"total": 0, "items": []})
    monkeypatch.setattr(api, "list_query_traces", listing)
    res = client.get("/api/traces?route=aggregate&status=done&limit=1&offset=3", headers=headers)
    listing.assert_awaited_once_with(1, 3, "aggregate", "done")
    assert res.json() == {"total": 0, "items": []}
    empty = dict.fromkeys(("done", "refused", "errors", "revised", "n"), 0)
    empty.update(dict.fromkeys(("avg_ms", "p50_ms", "p95_ms", "prompts", "completions", "tokens")))
    pool = AsyncMock()
    pool.fetch.return_value = [{**empty, "grouping_id": 3}]
    monkeypatch.setattr(store, "_pool", pool)
    assert client.get("/api/traces/summary", headers=headers).json() == {
        "window_hours": 168,
        "total_requests": 0,
        "done_count": 0,
        "refused_count": 0,
        "error_count": 0,
        "refusal_rate": 0.0,
        "review_revised_count": 0,
        "review_revised_rate": 0.0,
        "avg_ms": 0.0,
        "p50_ms": 0.0,
        "p95_ms": 0.0,
        "p99_ms": 0.0,
        "re_retrieve_count": 0,
        "re_retrieve_rate": 0.0,
        "estimated_total_cost_usd": 0.0,
        "estimated_avg_cost_usd": 0.0,
        "by_failure_class": [],
        "by_attribution": [],
        "total_prompt_tokens": 0,
        "total_completion_tokens": 0,
        "total_tokens": 0,
        "by_route": [],
        "refusal_reasons": [],
    }


async def _record(index: int, status: str) -> None:
    await traces.record_query_trace(
        request_id=str(index),
        session_id="session",
        endpoint="/ask",
        question="测试",
        final={
            "status": status,
            "answer": "预览" * 200,
            "retrieved": [{"document_id": "original"}] if index == 1 else [],
            "refusal_reason": "retrieval_empty" if status == "insufficient" else "",
            "trace": [
                {"node": "generate", "detail": {"context_truncated": True}},
                {"node": "review_answer", "detail": {"revised": index == 1}},
            ],
        },
        route="disclosure" if index == 1 else "retrieve",
        total_ms=index * 10,
        usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3, "llm_calls": 1},
    )


async def test_preview_and_degraded_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_pool", None)
    await _record(1, "done")
    pool = AsyncMock()
    monkeypatch.setattr(store, "_pool", pool)
    await _record(1, "done")
    assert pool.execute.await_args.args[8] == ""
    await _record(2, "done")
    assert pool.execute.await_args.args[8] == "预览" * 120
    pool.execute.side_effect = RuntimeError("database unavailable")
    await _record(3, "done")


async def test_refusal_reasons_rank_only_refused_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = AsyncMock()
    monkeypatch.setattr(store, "_pool", pool)
    pool.fetch.return_value = [
        {
            "grouping_id": 3,
            "n": 9,
            "done": 5,
            "refused": 4,
            "errors": 0,
            "revised": 0,
            "avg_ms": 1,
            "p50_ms": 1,
            "p95_ms": 1,
            "prompts": 0,
            "completions": 0,
            "tokens": 0,
        },
        {"grouping_id": 2, "refusal_reason": "", "n": 6, "refused": 1},
        {"grouping_id": 2, "refusal_reason": "retrieval_empty", "n": 2, "refused": 2},
        {"grouping_id": 2, "refusal_reason": "model_declined", "n": 1, "refused": 1},
    ]
    assert (await traces.get_traces_summary())["refusal_reasons"] == [
        {"reason": "retrieval_empty", "count": 2},
        {"reason": "", "count": 1},
        {"reason": "model_declined", "count": 1},
    ]


@pytest.mark.parametrize(
    ("route", "document_id", "documents", "retrieved"),
    [
        ("disclosure", None, [], []),
        ("retrieve", "selected", [], []),
        ("retrieve", None, [{"id": "selected"}], []),
        ("retrieve", None, [], [{"document_id": "selected"}]),
    ],
)
async def test_disclosure_redaction(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    document_id: str | None,
    documents: list[dict],
    retrieved: list[dict],
) -> None:
    pool = AsyncMock()
    monkeypatch.setattr(store, "_pool", pool)
    final = {
        "answer": "敏感正文",
        "status": "insufficient",
        "disclosure_documents": documents,
        "retrieved": retrieved,
    }
    assert traces.trace_answer(final, route=route, document_id=document_id) == ""
    await traces.record_query_trace(
        request_id="r",
        session_id="s",
        endpoint="/ask",
        question="测试",
        final=final,
        route=route,
        document_id=document_id,
        total_ms=1,
        usage=llm.get_usage(),
    )
    pool.execute.assert_awaited_once()
    assert pool.execute.await_args.args[8] == ""


@pytest.mark.parametrize("path", ["/ask", "/ask/sync"])
async def test_response_precedes_slow_write(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    path: str,
) -> None:
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_write(*args: object) -> None:
        started.set()
        try:
            await release.wait()
            raise RuntimeError("写入失败")
        finally:
            finished.set()

    pool = AsyncMock()
    pool.execute.side_effect = slow_write
    monkeypatch.setattr(store, "_pool", pool)
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        document_query,
        "answer_disclosure",
        AsyncMock(
            return_value={
                "status": "insufficient",
                "retrieved": [],
                "answer": "敏感正文",
                "evidence_gap": "缺证据",
            }
        ),
    )
    end = Mock()
    monkeypatch.setattr(api, "end_trace", end)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app),
        base_url="http://test",
    ) as http:
        response = await http.post(
            path,
            headers={"X-API-Key": "test-key"},
            json={"question": "查看披露", "document_id": "a" * 64},
        )
    await asyncio.wait_for(started.wait(), timeout=1)
    # 写入由测试主动释放，不用耗时阈值判定响应是否受阻。
    assert not finished.is_set()
    release.set()
    await traces.flush_query_traces()
    assert finished.is_set()
    assert response.status_code == 200 and "敏感正文" in response.text
    assert end.call_args.kwargs["output"]["answer"] == ""
    assert pool.execute.await_args.args[8] == ""


async def test_flush_cancels_unfinished_write(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()

    async def blocked(*args: object) -> None:
        started.set()
        await asyncio.Event().wait()

    pool = AsyncMock()
    pool.execute.side_effect = blocked
    monkeypatch.setattr(store, "_pool", pool)
    task = traces.schedule_query_trace(
        request_id="r",
        session_id="s",
        endpoint="/ask",
        question="测试",
        final={"status": "done"},
        route="retrieve",
        total_ms=1,
        usage=llm.get_usage(),
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    await traces.flush_query_traces(timeout_s=0)
    assert task.done() and task.result() is None


@pytest.mark.skipif(os.getenv("FINRAG_SKIP_DB") == "1", reason="需要 PostgreSQL")
async def test_trace_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    # 在显式指定的数据库内执行隔离事务。回滚恢复原表、数据与序列。
    conn = await asyncpg.connect(get_settings().pg_dsn)
    transaction = conn.transaction(isolation="repeatable_read")
    await transaction.start()
    try:
        pool = SimpleNamespace(
            execute=conn.execute, fetch=conn.fetch, fetchval=conn.fetchval,
            acquire=lambda: nullcontext(conn),
        )
        monkeypatch.setattr(store, "_pool", pool)
        await conn.execute("CREATE SCHEMA IF NOT EXISTS rag")
        await pool.execute(store.QUERY_TRACES_SQL)
        await pool.execute(store.QUERY_TRACES_SQL)
        await conn.execute("TRUNCATE rag.query_traces RESTART IDENTITY")
        assert (await traces.get_traces_summary())["p95_ms"] == 0.0
        for i, status in enumerate(("done", "insufficient", "failed", "timeout"), 1):
            await _record(i, status)
        data = await traces.get_traces_summary(0)
        assert data == {
            "window_hours": 0,
            "total_requests": 4,
            "done_count": 1,
            "refused_count": 1,
            "error_count": 2,
            "refusal_rate": 0.25,
            "review_revised_count": 1,
            "review_revised_rate": 0.25,
            "avg_ms": 25.0,
            "p50_ms": 25.0,
            "p95_ms": 38.5,
            "p99_ms": 39.7,
            "re_retrieve_count": 0,
            "re_retrieve_rate": 0.0,
            "estimated_total_cost_usd": 0.0,
            "estimated_avg_cost_usd": 0.0,
            "by_failure_class": [],
            "by_attribution": [{"attribution": "recall_error", "count": 1}],
            "total_prompt_tokens": 8,
            "total_completion_tokens": 4,
            "total_tokens": 12,
            "by_route": [
                {"route": "retrieve", "count": 3, "avg_ms": 30.0, "p95_ms": 39.0},
                {"route": "disclosure", "count": 1, "avg_ms": 10.0, "p95_ms": 10.0},
            ],
            "refusal_reasons": [{"reason": "retrieval_empty", "count": 1}],
        }
        page = await traces.list_query_traces(1, 1, "retrieve")
        assert page["total"] == 3 and page["items"][0]["request_id"] == "3"
        item = (await traces.list_query_traces(status="done"))["items"][0]
        assert item["answer_preview"] == "" and item["citation_count"] == 1
        assert item["context_truncated"] and item["node_spans"][1]["detail"]["revised"]
        assert datetime.fromisoformat(item["created_at"]).tzinfo
        monkeypatch.setattr(get_settings(), "api_keys", "test-key")
        monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://test",
            headers={"X-API-Key": "test-key"},
        ) as client:
            summary = await client.get("/api/traces/summary?window_hours=0")
            assert summary.json() == data
            listing = await client.get("/api/traces?route=disclosure&status=done")
            assert listing.json() == {"total": 1, "items": [item]}
        await pool.execute(
            "UPDATE rag.query_traces SET created_at=now()-interval '2 days' WHERE id=1"
        )
        assert (await traces.get_traces_summary(24))["total_requests"] == 3
        await pool.execute(
            """
            INSERT INTO rag.query_traces(request_id, question, status, refusal_reason)
            VALUES ('5','测试','done',''),('6','测试','done',''),
                   ('7','测试','insufficient','retrieval_empty')
            """
        )
        traces.schedule_query_trace(
            request_id="8",
            session_id="s",
            endpoint="/ask/sync",
            question="测试财报",
            final={"status": "insufficient", "retrieved": [], "answer": "敏感正文"},
            route="disclosure",
            total_ms=1,
            usage=llm.get_usage(),
        )
        await traces.flush_query_traces()
        assert await pool.fetchval(
            "SELECT answer_preview FROM rag.query_traces WHERE request_id='8'"
        ) == ""
        assert (await traces.get_traces_summary(0))["refusal_reasons"] == [
            {"reason": "retrieval_empty", "count": 2},
            {"reason": "", "count": 1},
        ]
    finally:
        await transaction.rollback()
        await conn.close()
