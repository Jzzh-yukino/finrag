"""M3 production graph, publication, telemetry and concurrent lexical writes."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import asyncpg
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api import main as api
from app.core.config import get_settings
from app.infra import traces
from app.rag import graph, llm, store
from app.rag.answer_review import finalize_answer
from app.rag.chunker import Chunk
from app.rag.documents import catalog
from evaluation.fixtures import build_html_mixed_units_and_currency
from evaluation.harness import InMemoryDisclosureCatalog

requires_db = pytest.mark.skipif(os.getenv("FINRAG_SKIP_DB") == "1", reason="需要 PostgreSQL")


def _chunk(index: int = 0) -> dict:
    return {
        "source": "年报", "section_path": "经营分析", "score": 1.0, "chunk_index": index,
        "citation_id": "c1", "report_year": 2024,
        "text": "2024年营业收入100亿元。" if not index else "营业收入下降主要因为需求减少。",
        "location": {"kind": "pdf", "page": index + 1},
    }


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(store, "_pool", None)
    monkeypatch.setattr(api, "schedule_query_trace", Mock())
    monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
    monkeypatch.setattr(get_settings(), "api_keys", "m3-test")


async def test_empty_retrieval_refuses_in_retrieve_with_zero_llm_calls(
    isolated: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[]))
    model = Mock(side_effect=AssertionError("empty retrieval called model"))
    monkeypatch.setattr(llm.get_llm(), "generate", model)
    state = await graph.ask("2024年营业收入？")
    assert state["refusal_reason"] == "retrieval_empty" and state["status"] == "insufficient"
    assert state["failure_class"] == "evidence_gap"
    assert [step["node"] for step in state["trace"]] == ["understand_query", "retrieve"]
    assert not ({"pre_guard", "check_sufficiency"} & set(graph.build_rag_graph().nodes))
    model.assert_not_called()


async def test_non_empty_retrieval_routes_directly_to_generate_and_review(
    isolated: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[_chunk()]))

    def generate(prompt: str, **kwargs: Any) -> str:
        if kwargs.get("review"):
            return json.dumps({
                "coverage": "none", "failure_class": "unanswerable",
                "answers": [], "checks": [{"id": 1, "decision": "missing", "citations": ["c1"],
                                           "reason": "证据无未来预测"}],
            })
        return "证据未披露未来三年营收预测。[c1]"

    monkeypatch.setattr(llm.get_llm(), "generate", generate)
    state = await graph.ask("请预测2026年营收")
    assert state["status"] == "insufficient" and state["failure_class"] == "unanswerable"
    assert [step["node"] for step in state["trace"]] == [
        "understand_query", "retrieve", "generate", "review_answer",
    ]


def _check(i: int, decision: str, cid: str = "c1") -> dict:
    return {"id": i, "decision": decision, "citations": [cid], "reason": "审核依据"}


@pytest.mark.parametrize(("failure", "new", "second", "calls", "done"), [
    ("unanswerable", False, None, 1, False),
    ("generation_error", False, None, 2, True),
    ("generation_error", False, "evidence_gap", 2, False),
    ("evidence_gap", False, None, 1, False),
    ("evidence_gap", True, None, 2, True),
    ("evidence_gap", True, "evidence_gap", 2, False),
    ("evidence_gap", True, "generation_error", 2, False),
])
async def test_review_budget_and_target(
    isolated: None, monkeypatch: pytest.MonkeyPatch, failure: str, new: bool,
    second: str | None, calls: int, done: bool,
) -> None:
    search = AsyncMock(side_effect=[[_chunk()], [{**_chunk(), "citation_id": "c7"}, _chunk(int(new))]])
    monkeypatch.setattr(graph, "hybrid_search", search)
    stages = []

    def generate(prompt: str, **kwargs: Any) -> str:
        review = bool(kwargs.get("review"))
        stages.append(review)
        if not review:
            if len(stages) == 1:
                return "营业收入100亿元[c1]。原因是火灾事故[c1]。"
            if new:
                assert "[c2]" in prompt and "需求减少" in prompt
                return "营业收入下降主要因为需求减少[c2]。"
            assert "修订反馈" in prompt
            return "营业收入100亿元[c1]。"
        assert "即使所有数字都正确" in prompt
        if len(stages) == 2:
            return json.dumps({
                "coverage": "partial", "failure_class": failure, "answers": [],
                "missing_slot": {"company": "甲方", "year": 2024, "scope": "合并",
                                 "metric": "营业收入", "need_cause": True},
                "checks": [_check(1, "supported"), _check(2, "missing")],
            })
        cid = "c2" if new else "c1"
        return json.dumps({
            "coverage": "none" if second else "complete", "failure_class": second,
            "missing_slot": None, "checks": [_check(1, "missing" if second else "supported", cid)],
            "answers": [] if second else [{"id": 1, "citations": [cid]}],
        })

    monkeypatch.setattr(llm.get_llm(), "generate", generate)
    result = await graph.ask("营业收入是多少？", as_of_date="2025-04-30")
    assert stages == [False, True] * calls
    assert result["status"] == ("done" if done else "insufficient")
    assert result["failure_class"] == (None if done else second or failure)
    assert result.get("retry_count", 0) == int(failure == "generation_error")
    assert "火灾" not in json.dumps(result["verdicts"], ensure_ascii=False)
    if not done:
        assert "100亿元" in result["answer"]
        assert any(not v["supported"] for v in result["verdicts"])
    if failure == "evidence_gap":
        assert result["re_retrieve_count"] == 1 and search.await_count == 2
        assert search.await_args.kwargs["as_of_date"] == date(2025, 4, 30)
        assert all(cue in search.await_args.args[0] for cue in ["甲方", "2024年", "营业收入", "合并", "原因"])
        detail, = [s["detail"] for s in result["trace"] if s["node"] == "re_retrieve"]
        assert detail["new_evidence_count"] == int(new)
        assert {"filters_applied", "fallback_level", "per_entity_counts"} <= detail.keys()
        reviews = [s["detail"] for s in result["trace"] if s["node"] == "review_answer"]
        assert reviews[-1]["re_retrieved"] and reviews[-1]["new_evidence_count"] == int(new)
    else:
        assert search.await_count == 1


@pytest.mark.parametrize(
    "metadata, accepted",
    [({"type": "json_object"}, True), ({"type": "text"}, False),
     ({"type": "json_object", "trust_draft": True}, False)],
)
async def test_review_response_format_echo(
    monkeypatch: pytest.MonkeyPatch, metadata: dict, accepted: bool,
) -> None:
    payload = {
        **metadata, "coverage": "complete", "checks": [_check(1, "supported")],
        "answers": [{"id": 1, "citations": ["c1"]}],
    }
    monkeypatch.setattr(llm.get_llm(), "generate", Mock(return_value=json.dumps(payload)))
    draft = "2024年营业收入100亿元[c1]。"
    result = await finalize_answer("2024年营业收入是多少？", draft, [_chunk()], "")
    if accepted:
        assert result["status"] == "done" and result["answer"] == draft
    else:
        assert result["failure_class"] == "review_unavailable"
        assert draft not in result["answer"]


@pytest.mark.parametrize("mode", ["success", "contradicted", "numeric", "invalid"])
def test_terminal_verdict_parity(
    isolated: None, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[_chunk()]))

    def generate(prompt: str, **kwargs: Any) -> str:
        if not kwargs.get("review"):
            return "2024年营业收入100亿元[c1]。" if mode == "success" else "秘密草稿营业收入999亿元[c1]。"
        return json.dumps({
            "coverage": "complete", "failure_class": "invalid" if mode == "invalid" else None,
            "checks": [_check(1, "contradicted" if mode == "contradicted" else "supported")],
            "answers": [{"id": 1, "citations": ["c1"]}],
        })

    monkeypatch.setattr(llm.get_llm(), "generate", generate)
    client = TestClient(api.app, headers={"X-API-Key": "m3-test"})
    body = {"question": "2024年营业收入多少？"}
    sync = client.post("/ask/sync", json=body).json()
    stream = client.post("/ask", json=body)
    frame = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")][-1]
    assert frame["event"] == ("answer" if mode == "success" else "refuse")
    assert frame["failure_class"] == sync["failure_class"]
    assert frame["verdicts"] == sync["verdicts"]
    item, = frame["verdicts"]
    assert {"claim_id", "claim", "citation_id", "cited_ids", "decision", "supported", "reason",
            "missing", "failure_class", "operands", "evidence_locations"} <= item.keys()
    assert "秘密草稿" not in stream.text and "999亿元" not in stream.text
    if mode == "invalid":
        assert frame["failure_class"] == "review_unavailable"
    elif mode == "success":
        assert item["supported"] and item["evidence_locations"][0]["page"] == 1
        amount, = item["operands"]
        assert (amount["value"], amount["unit"], amount["currency"]) == ("100", "亿元", "CNY")
    else:
        assert item["decision"] == ("contradicted" if mode == "contradicted" else "missing")
        assert item["failure_class"] == "generation_error" and item["missing"]


async def test_mock_reviewer_rejects_unsubstantiated_cause() -> None:
    claim = "营业收入100亿元完全是由于火灾导致的。[c1]"
    result = await finalize_answer("营业收入下降原因？", claim, [_chunk()], "")
    assert result["status"] == "insufficient" and "火灾" not in result["answer"]


async def test_disclosure_yoy_verdict_uses_original_cells() -> None:
    cat = InMemoryDisclosureCatalog()
    for item in build_html_mixed_units_and_currency():
        cat.import_bytes(**item)
    docs = cat.select_documents("海川工业")
    with cat.patch_disclosure_query():
        for question, expected in [("2024年营业收入同比增长多少", "20%"),
                                   ("2024年与2023年营业收入合计", "176亿元"),
                                   ("2024年营业收入是多少", "96亿元")]:
            result = await graph.disclosure({"question": question, "disclosure_documents": docs})
            item, = result["verdicts"]
            assert item["supported"] and expected in item["claim"]
            assert item["operands"][0]["value"] == "96" and item["operands"][0]["currency"] == "CNY"
            assert item["evidence_locations"][0]["kind"] == "html"
            assert item["evidence_locations"][0]["document_id"] == result["retrieved"][0]["document_id"]
            if "2023" in question or "同比" in question:
                assert item["citation_id"] == "c1+c2"
                assert item["operands"][1]["value"] == "800000" and item["operands"][1]["unit"] == "万元"


def test_configured_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    usage: llm.TokenUsage = {"prompt_tokens": 2000, "completion_tokens": 1000,
                             "total_tokens": 3000, "llm_calls": 2}
    assert traces.estimate_cost_usd(usage) == 0.0
    monkeypatch.setattr(traces, "get_settings", lambda: SimpleNamespace(
        llm_mode="stub", llm_prompt_usd_per_million=2, llm_completion_usd_per_million=5,
    ))
    assert traces.estimate_cost_usd(usage) == pytest.approx(0.009)


@requires_db
async def test_trace_contract_and_filters(isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = await asyncpg.connect(get_settings().pg_dsn)
    tx = conn.transaction(isolation="repeatable_read")
    await tx.start()
    try:
        monkeypatch.setattr(store, "_pool", SimpleNamespace(
            execute=conn.execute, fetch=conn.fetch, acquire=lambda: nullcontext(conn),
        ))
        await conn.execute("CREATE SCHEMA IF NOT EXISTS rag")
        await conn.execute(store.QUERY_TRACES_SQL)
        await conn.execute("TRUNCATE rag.query_traces")
        await traces.record_query_trace(
            request_id="m3", session_id="test", endpoint="/ask", question="测试",
            final={"status": "insufficient", "failure_class": "evidence_gap",
                   "as_of_date": "2025-03-01", "trace": [{"node": "re_retrieve"}]},
            route="retrieve", total_ms=100, usage=llm.get_usage(),
        )
        await conn.execute("""INSERT INTO rag.query_traces
            (request_id, question, status, route, total_ms, estimated_cost_usd)
            VALUES ('plan', '测试', 'done', 'planner', 200, 0.04)""")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test",
            headers={"X-API-Key": "m3-test"},
        ) as client:
            data = (await client.get("/api/traces/summary")).json()
            assert data["p99_ms"] == 199 and data["re_retrieve_count"] == 1
            assert data["re_retrieve_rate"] == 0.5 and data["estimated_total_cost_usd"] == 0.04
            assert data["estimated_avg_cost_usd"] == 0.02
            assert data["by_failure_class"] == [{"failure_class": "evidence_gap", "count": 1}]
            assert data["by_attribution"] == [{"attribution": "recall_error", "count": 1}]
            item, = (await client.get("/api/traces?failure_class=evidence_gap")).json()["items"]
            assert item["as_of_date"] == "2025-03-01" and item["re_retrieved"]
            assert item["failure_class"] == "evidence_gap" and item["estimated_cost_usd"] == 0
            assert (await client.get("/api/traces?route=planner")).json()["total"] == 1
            assert (await client.get("/api/traces?failure_class=oops")).status_code == 422
    finally:
        await tx.rollback()
        await conn.close()


@requires_db
async def test_concurrent_replacement_serializes_shared_index() -> None:
    pool = await store.init_store()
    sources = [f"m3{uuid.uuid4().hex}" for _ in range(4)]
    vectors = np.ones((1, get_settings().embedding_dim))
    try:
        for source in sources:
            await store.upsert_document(source, source, None, "2024-12-31", {})
        base = await pool.fetchval("SELECT df FROM rag.term_df WHERE term='营业'") or 0
        async with pool.acquire() as conn, conn.transaction():
            await store.write_chunks(conn, sources[0], [], np.empty(0))
            assert await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() "
                "AND locktype='advisory' AND granted)"
            )
        for _ in range(3):
            tasks = [store.upsert_chunks([Chunk("营业收入与营业成本", s, "利润", 0)], vectors)
                     for s in sources]
            assert await asyncio.wait_for(asyncio.gather(*tasks), 15) == [1] * len(sources)
        assert await pool.fetchval("SELECT df FROM rag.term_df WHERE term='营业'") == base + len(sources)
        assert (await store.corpus_stats())[0] == await pool.fetchval("SELECT COUNT(*) FROM rag.chunks")
    finally:
        async with pool.acquire() as conn, conn.transaction():
            for source in sources:
                await store.write_chunks(conn, source, [], np.empty(0))
            await conn.execute("DELETE FROM rag.documents WHERE source=ANY($1)", sources)
            await conn.execute("DELETE FROM rag.entities WHERE company_id=ANY($1)", sources)
        await store.close_store()


def test_review_fix_regressions() -> None:
    from app.rag.as_of import available_by
    from app.rag.sql_aggregate import aggregate_result
    from app.rag.verdicts import verdict as build_verdict

    # 1. as_of.available_by falls back to report_date when filing_date is empty/None
    assert available_by(
        {"filing_date": "", "metadata": {"filing_date": None, "report_date": "2024-03-30"}},
        "2024-04-30",
    )
    assert not available_by(
        {"filing_date": None, "metadata": {"report_date": "2024-05-01"}},
        "2024-04-30",
    )

    # 2. sql_aggregate: avg/sum/count never report has_ties; %/倍 never leak PERCENT/MULTIPLE
    rows = [
        {"company": "甲", "currency": "PERCENT", "rank_no": 1, "avg_value": "25.0"},
        {"company": "乙", "currency": "PERCENT", "rank_no": 1, "avg_value": "25.0"},
    ]
    avg_res = aggregate_result(rows, ["甲", "乙"], "毛利率", 2024, "科技", "avg", 1, "合并", None)
    assert avg_res is not None
    assert avg_res["coverage_disclosure"]["has_ties"] is False
    assert avg_res["coverage_disclosure"]["currency"] == ""
    max_res = aggregate_result(rows, ["甲", "乙"], "毛利率", 2024, "科技", "max", 1, "合并", None)
    assert max_res is not None and max_res["coverage_disclosure"]["has_ties"] is True

    # 3. verdicts: non_claim is non-failing, % operand currency is empty
    nc = build_verdict(1, "非事实性陈述", [], decision="non_claim", reason="过渡语")
    assert nc["supported"] is True and nc["decision"] == "non_claim"
    pct_v = build_verdict(
        1, "毛利率为25%。",
        [{"citation_id": "c1", "source": "s1", "section_path": "经营", "chunk_index": 0,
          "text": "毛利率25%", "operand": {"label": "毛利率", "value": "25", "unit": "%"}}],
    )
    assert pct_v["operands"][0]["currency"] == ""

    # 4. store._search_hits exposes period/scope/is_restated/is_forecast for retrieve citations
    hits = store._search_hits([{
        "source": "doc-1", "section_path": "利润表", "chunk_index": 0, "kind": "table",
        "text": "2024年营业收入120亿元", "company_id": "c1", "report_year": 2024,
        "location": json.dumps({"kind": "html", "table": 1, "is_forecast": True}),
        "document_id": "a" * 64, "scope": "合并", "is_restated": True,
        "company": "星辰科技", "filing_date": date(2025, 3, 28),
    }])
    assert hits[0]["period"] == "2024年" and hits[0]["scope"] == "合并"
    assert hits[0]["is_restated"] is True and hits[0]["is_forecast"] is True
