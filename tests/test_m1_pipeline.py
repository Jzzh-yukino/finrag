"""Offline M1 tests for extraction, ties, retrieval and API boundaries."""
from __future__ import annotations

import json
import threading
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.api import main as api
from app.core.config import get_settings
from app.infra import cache
from app.rag import answer_review, graph, ingest, rerank, retrieve, store
from app.rag.aggregate import AggregateSpec, answer_aggregate
from app.rag.chunker import chunk_document
from app.rag.documents import catalog
from app.rag.fact_extract import IngestDoc, extract_facts, supports_body_fact
from evaluation.harness import InMemoryFinRAGStore


def facts(text):
    doc = IngestDoc("s", "报告", "行业", "2025-01-01", text, 2024)
    return extract_facts(doc, chunk_document(text, "s"))


def test_fact_selection_and_support():
    text = ("2023年实现营业收入88亿元，上年实现营业收入89亿元，预计实现营业收入90亿元，"
            "实现营业收入99亿元，本期营业收入为−12万元，研发费用率－3.4％，归母净利润-500元。")
    rows = facts(text)
    assert {r["answer"] for r in rows} == {"-12万元", "-3.4%", "-500元"}
    assert all(supports_body_fact(text, r["metric"], r["answer"], 2024) for r in rows)
    assert not supports_body_fact(text, "营业收入", "88亿元", 2024)
    assert not facts("预计营业收入100亿元；同期毛利率10%；2023年归母净利润7亿元。")
    assert not facts("报告期实现营业收入100万元，本年实现营业收入120万元，营业收入120万元。")
    assert not facts("营业收入100万元。营业收入100亿元。")
    assert len(facts("本期营业收入100.0万元，本年营业收入100万元。")) == 1


def test_segment_columns_and_heading_stack():
    text = """# 年报
## 二
#### 四
##### 五
###### 分业务收入
| 2023年收入 | 2024年收入（万元） | 业务 | 同比 | 占比 |
| --- | --- | --- | --- | --- |
| 10 | −11 | 风电 | 50% | 20% |
### 新标题
正文"""
    row, = facts(text)
    assert row["answer"] == "-11万元" and row["segment"] == "风电"
    chunks = chunk_document(text, "s")
    assert chunks[0].section_path == "二 > 四 > 五 > 分业务收入"
    assert chunks[-1].section_path == "二 > 新标题"


@pytest.mark.parametrize("overlap", [0, 10, 49, 60])
def test_bounded_chunks(overlap):
    text = "甲" * 126 + "。乙。" * 40
    chunks = chunk_document(text, "s", max_chars=50, overlap=overlap)
    assert max(len(c.text) for c in chunks) <= 50
    assert chunks[0].text + "".join(c.text[min(overlap, 49):] for c in chunks[1:]) == text
    table = "| 甲 | 乙 |\n|---|---|\n| " + "数" * 100 + " | 1 |"
    assert all(len(c.text) <= 50 for c in chunk_document(table, "s", max_chars=50))


def _row(name, amount, unit):
    return {"source": f"行业-001-{name}-2024", "year": 2024, "metric": "营业收入", "chunk_index": 0,
            "value": amount, "unit": unit, "answer": f"{amount}{unit}", "industry": "行业"}


@pytest.mark.parametrize("bad_unit", [None, "", "不明", "万美元", "亿港元", "%"])
def test_dirty_or_mixed_cohort_refused(bad_unit):
    mirror = InMemoryFinRAGStore()
    mirror.facts = [_row("甲", 1, "亿元"), _row("乙", 2, bad_unit)]
    assert mirror.aggregate_facts("营业收入", 2024) is None


async def test_winners_all_require_supported_evidence(monkeypatch):
    mirror = InMemoryFinRAGStore()
    mirror.facts = [_row("甲", 1, "亿元"), _row("乙", 10000, "万元"), _row("丙", 5000, "万元")]
    assert mirror.aggregate_facts("营业收入", 2024, direction="min")["source"] == mirror.facts[2]["source"]
    result = mirror.aggregate_facts("营业收入", 2024)
    assert len(result["winners"]) == 2 and result["norm_val"] == Decimal(10**8)
    monkeypatch.setattr(store, "aggregate_facts", AsyncMock(return_value=result))
    chunks = {r["source"]: [{"source": r["source"], "chunk_index": 0,
                              "text": f"本期营业收入{r['answer']}"}] for r in mirror.facts}
    monkeypatch.setattr(store, "chunks_for_source", AsyncMock(side_effect=chunks.get))
    spec = AggregateSpec("行业", 2024, "营业收入")
    answer = await answer_aggregate(spec)
    assert "并列" in answer["answer"] and "[c1]" in answer["answer"] and "[c2]" in answer["answer"]
    assert len(answer["retrieved"]) == 2
    reviewer = Mock()
    reviewer.generate.return_value = json.dumps({
        "coverage": "complete",
        "checks": [{"id": 1, "decision": "supported", "citations": ["c1", "c2"], "reason": "并列"}],
        "answers": [{"id": 1, "citations": ["c1", "c2"]}],
    })
    monkeypatch.setattr(answer_review, "get_llm", lambda: reviewer)
    await answer_review.finalize_answer(
        "2024年营业收入最高的是谁？", answer["answer"], answer["retrieved"], "",
    )
    evidence = json.loads(reviewer.generate.call_args.args[0].split("\n", 1)[1])["evidence"]
    for item in evidence:
        rank = item["sql_rank"]
        assert rank["company"] in item["source"] and rank["rank"] == 1 and rank["tied"]
        assert rank["covered"] == rank["total"] == 3 and rank["direction"] == "max"
        assert item["text"] == chunks[item["source"]][0]["text"]
    chunks[mirror.facts[1]["source"]][0]["text"] = "预计营业收入10000万元"
    assert await answer_aggregate(spec) is None


async def test_normalized_write_and_rank_sql(monkeypatch):
    conn = Mock()
    conn.transaction.return_value = AsyncMock()
    conn.executemany = AsyncMock()
    conn.execute = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    pool = Mock()
    pool.acquire.return_value = AsyncMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    await store.upsert_facts("s", facts("本期营业收入为−12.5万元"))
    assert conn.executemany.await_args.args[1][0][-2:] == ("CNY", Decimal(-125000))
    await store.aggregate_facts("营业收入", 2024, direction="min")
    sql = conn.fetch.await_args.args[0]
    assert "DENSE_RANK() OVER (ORDER BY norm_val ASC)" in sql
    assert "COALESCE(f.canonical_value" in sql and "COUNT(DISTINCT currency)" in sql
    assert "LIMIT 1" not in sql


async def test_new_hnsw_index_uses_audited_graph_parameters():
    conn = AsyncMock()
    conn.fetchrow.return_value = None
    await store._ensure_hnsw_opclass(conn)
    assert "WITH (m=24, ef_construction=128)" in conn.execute.await_args.args[0]


async def test_alias_bm25_and_rerank_thread(monkeypatch):
    names = store.company_aliases([{"source": "行业-001-甲方科技-2024", "meta": '{"abbr":"甲科技"}'}])
    assert retrieve.detect_anchor("甲科技2024年营业收入", names) == "甲方科技"
    terms = store.lexical_weights("详细核实一下年度报告各项主要业务披露信息甲科技2024年营业收入和EBITDA", names)
    assert all(t in terms for t in ("甲方科技", "2024", "营业收入", "ebitda"))
    assert terms["甲方科技"] > terms["营业"] > terms["ebitda"]
    assert "ebitda" in dict(store._term_frequencies("研报" * 100 + " EBITDA"))
    settings = get_settings()
    monkeypatch.setattr(settings, "fusion_strategy", "rrf_rerank")
    monkeypatch.setattr(settings, "rerank_candidates", 20)
    monkeypatch.setattr(settings, "embed_in_thread", True)
    monkeypatch.setattr(ingest, "embed_query_async", AsyncMock(return_value=[1]))
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value=names))
    for method in ("vector_search", "keyword_search"):
        monkeypatch.setattr(store, method, AsyncMock(return_value=[]))
    loop_thread = threading.get_ident()

    def score(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        return []

    monkeypatch.setattr(rerank, "rerank", score)
    await retrieve.hybrid_search("甲科技", as_of_date=date(2024, 3, 1))
    for method in (store.vector_search, store.keyword_search):
        assert method.await_args.kwargs["top_k"] >= 20
        assert method.await_args.kwargs["as_of_date"] == date(2024, 3, 1)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
    monkeypatch.setattr(api, "schedule_query_trace", Mock())
    return TestClient(api.app, headers={"X-API-Key": "dev-key-001"})


@pytest.mark.parametrize(("pg", "redis", "status", "code"), [
    (True, True, "ok", 200), (True, False, "degraded", 200), (False, True, "unavailable", 503),
    (False, False, "unavailable", 503),
])
def test_readiness(client, monkeypatch, pg, redis, status, code):
    pool = Mock(fetchval=AsyncMock(return_value=1 if pg else None))
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    monkeypatch.setattr(cache, "healthcheck", AsyncMock(return_value=redis))
    assert client.get("/health/live").status_code == 200
    pool.fetchval.assert_not_called()
    for path in ("/health", "/health/ready"):
        response = client.get(path)
        assert response.status_code == code
        data = response.json()
        assert data["status"] == status and data["embedding_mode"] == get_settings().embedding_mode
        assert data["rate_limiter_mode"] == ("redis" if redis else "local_fallback")
        for key, ok in (("postgres", pg), ("redis", redis)):
            probe = data["dependencies"][key]
            assert probe["ok"] == ok and probe["latency_ms"] >= 0


def test_down_at_startup_still_serves_probes(monkeypatch):
    monkeypatch.setattr(store, "init_store", AsyncMock(side_effect=ConnectionRefusedError))
    monkeypatch.setattr(cache, "healthcheck", AsyncMock(return_value=False))
    with TestClient(api.app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503


async def test_local_bucket_refills_and_isolates_keys(monkeypatch):
    redis = Mock(eval=AsyncMock(side_effect=ConnectionError))
    monkeypatch.setattr(cache, "get_redis", lambda: redis)
    monkeypatch.setattr(cache, "time", Mock(monotonic=Mock(side_effect=[0, 0, 0, 30]), time=lambda: 0))
    assert await cache.token_bucket("test-local-a", 1, 2)
    assert not await cache.token_bucket("test-local-a", 1, 2)
    assert await cache.token_bucket("test-local-b", 1, 2)
    assert await cache.token_bucket("test-local-a", 1, 2)


def test_validation_before_database(client, monkeypatch):
    original = AsyncMock()
    monkeypatch.setattr(catalog, "original_document", original)
    for invalid in ("bad", "a" * 63, "A" * 64, "0" * 65):
        assert client.get(f"/documents/{invalid}/original").status_code == 422
    original.assert_not_called()
    for path in ("/ask", "/ask/sync"):
        for invalid in ("2025-02-29", "2024-4-01", "2024-04-31", 20240401, "2024-01-01T00:00"):
            body = {"question": "营业收入多少", "as_of_date": invalid}
            assert client.post(path, json=body).status_code == 422


@pytest.mark.parametrize("explicit", [True, False])
def test_date_propagates_to_both_paths(client, monkeypatch, explicit):
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(graph, "hybrid_search", search)
    body = {"question": "2023年营业收入多少"}
    if explicit:
        body["as_of_date"] = "2024-02-29"
    else:
        body["question"] = "截至2024年2月29日，" + body["question"]
    sync = client.post("/ask/sync", json=body).json()
    stream = client.post("/ask", json=body)
    terminal = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")][-1]
    assert sync["as_of_date"] == terminal["as_of_date"] == "2024-02-29"
    assert search.await_count == 2
    assert all(call.kwargs["as_of_date"] == date(2024, 2, 29) for call in search.await_args_list)
