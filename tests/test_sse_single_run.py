"""SSE 单跑回归测试（P1-1 修复的守卫，需要本地 postgres）。

事故记录：/ask 的 SSE handler 原本 astream(updates) 之后又 await ask()
把完整图重跑一遍拿终态——一次 SSE 请求触发两轮 LLM 调用（成本延迟双倍），
且 /ask 与 /ask/sync 并发时 checkpointer 两路写可能把"未初始化"的旧状态读回来。
修复：stream_mode=["updates","values"] 一次跑完拿两种数据。

本测试的阵法：把旧的第二跑函数 ask 换成"一被调用就炸"的探针——
只要有人双跑，/ask 立刻以 error 事件暴露；单跑则正常完成。
"""
import json
import os

os.environ["EMBEDDING_MODE"] = "mock"
os.environ["LLM_MODE"] = "mock"

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.winloop import ensure_selector_loop
from app.rag import store
from app.rag.corpus import build_corpus
from app.rag.ingest import ingest_report

ensure_selector_loop()

requires_db = pytest.mark.skipif(
    os.environ.get("FINRAG_SKIP_DB") == "1",
    reason="FINRAG_SKIP_DB=1：跳过需要数据库的集成测试",
)


def _reset_and_seed(n: int = 10, seed: int = 42):
    async def body():
        await store.init_store()
        try:
            pool = store.get_pool()
            async with pool.acquire() as conn:
                await conn.execute("TRUNCATE rag.documents CASCADE")
            await store.reset_lexical_index()
            reports = build_corpus(n_reports=n, seed=seed)
            for r in reports:
                await ingest_report(r)
            return reports
        finally:
            await store.close_store()

    return asyncio.run(body())


@requires_db
def test_sse_does_not_run_graph_twice():
    reports = _reset_and_seed()
    fact = reports[0].facts[0]

    from app.api import main as api_main

    def _tripwire(*a, **k):  # 旧的第二跑入口：被调用即失败
        raise AssertionError("SSE handler 又调用了 ask()——双跑事故复发！")

    original = api_main.ask
    api_main.ask = _tripwire
    try:
        with TestClient(api_main.app) as client, client.stream(
            "POST", "/ask",
            json={"question": fact.question, "session_id": "sse-single-run"},
            headers={"X-API-Key": "dev-key-001"},
        ) as resp:
            assert resp.status_code == 200
            events = []
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
    finally:
        api_main.ask = original

    # 没有 error 事件（探针没炸）+ 有终态（answer 或 refuse）
    assert not [e for e in events if e.get("event") == "error"], events
    assert [e for e in events if e.get("event") in ("answer", "refuse")], events
    # 事件流里有全量引用字段（values 模式的产物）
    terminal = [e for e in events if e.get("event") in ("answer", "refuse")][-1]
    assert [e for e in events if e.get("event") in ("answer", "refuse")] == [terminal]
    if terminal["event"] == "answer":
        assert "citations" in terminal


@requires_db
def test_sse_整体超时返回错误终态(monkeypatch):
    """FR-5：图挂住超过 SSE_TIMEOUT_S 时必须给前端 error 终态，不能永远挂着。"""
    from app.api import main as api_main

    class SlowGraph:
        async def astream(self, *_args, **_kwargs):
            yield ("updates", {"generate": {"answer": "未经核验的草稿"}})
            await asyncio.sleep(5)
            yield ("values", {})

    monkeypatch.setattr(api_main, "get_rag_graph", lambda: SlowGraph())
    monkeypatch.setattr(api_main, "SSE_TIMEOUT_S", 0.05)

    with TestClient(api_main.app) as client, client.stream(
        "POST", "/ask", json={"question": "任意问题", "session_id": "sse-timeout"},
        headers={"X-API-Key": "dev-key-001"},
    ) as resp:
        events = [
            json.loads(line[6:])
            for line in resp.iter_lines()
            if line.startswith("data: ")
        ]
    errors = [e for e in events if e.get("event") == "error"]
    assert errors, events
    assert "超时" in errors[0].get("detail", "")
    assert not [event for event in events if "answer" in event], events


@requires_db
def test_answer_review_revises_unsupported_explanation_before_publish(monkeypatch):
    fact = _reset_and_seed()[0].facts[0]
    from app.api.main import app
    from app.rag.llm import get_llm

    calls = []

    def model(prompt, **kwargs):
        if kwargs.get("review"):
            calls.append("review")
            data = json.loads(prompt.split("\n", 1)[1])
            supported = "涨价" not in data["statements"][0]["text"]
            return json.dumps({
                "coverage": "complete" if supported else "none",
                "answers": [{"id": 1, "citations": ["c1"]}] if supported else [],
                "checks": [{
                    "id": 1, "decision": "supported" if supported else "missing",
                    "citations": ["c1"], "reason": "原文没有给出归因",
                }],
            }, ensure_ascii=False)
        if "原文没有给出归因" in prompt:
            calls.append("revise")
            return f"{fact.answer}[c1]"
        calls.append("generate")
        return "报告认为涨价是收入下降的主要原因。[c1]"

    monkeypatch.setattr(get_llm(), "generate", model)
    with TestClient(app) as client:
        request = {"question": fact.question}
        headers = {"X-API-Key": "dev-key-001"}
        sync = client.post("/ask/sync", json=request, headers=headers).json()
        stream = client.post("/ask", json=request, headers=headers)
    assert sync["status"] == "done", sync
    assert sync["answer"] == f"{fact.answer}[c1]"
    assert calls == ["generate", "review", "revise", "review"] * 2
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    assert "涨价" not in stream.text
    assert events[-1]["answer"] == sync["answer"]
    assert events[-1]["citations"] == sync["citations"]
    for result in (sync["trace"], events):
        nodes = [entry.get("node") for entry in result]
        assert nodes.count("retrieve") == 1
        assert not {"check_sufficiency", "rewrite_query"}.intersection(nodes)


@requires_db
def test_answer_review_preserves_supported_part_if_revision_loses_it(monkeypatch):
    fact = _reset_and_seed()[0].facts[0]
    from app.api.main import app
    from app.rag.llm import get_llm

    def model(prompt, **kwargs):
        if kwargs.get("review"):
            data = json.loads(prompt.split("\n", 1)[1])
            checks = []
            for item in data["statements"]:
                supported = fact.answer in item["text"]
                checks.append({
                    "id": item["id"], "decision": "supported" if supported else "missing",
                    "citations": ["c1"], "reason": "原因暂无依据",
                })
            return json.dumps({"coverage": "partial" if len(checks) == 2 else "none",
                               "checks": checks}, ensure_ascii=False)
        if "原因暂无依据" in prompt:
            return "报告认为涨价造成利润下滑。[c1]"
        return f"{fact.answer}[c1]。报告认为降价造成利润下滑。[c1]"

    monkeypatch.setattr(get_llm(), "generate", model)
    with TestClient(app) as client:
        reply = client.post(
            "/ask/sync", json={"question": fact.question + "为什么？"},
            headers={"X-API-Key": "dev-key-001"},
        ).json()

    assert reply["status"] == "insufficient", reply
    assert fact.answer in reply["answer"]
    assert "利润下滑" not in reply["answer"]
    assert [c["citation_id"] for c in reply["citations"]] == ["c1"]
    assert reply["retry_count"] == 1


@pytest.mark.parametrize("contradicted", [False, True])
@requires_db
def test_review_keeps_an_omitted_fact_unless_second_review_cites_conflict(monkeypatch, contradicted):
    fact = _reset_and_seed()[0].facts[0]
    from app.api.main import app
    from app.rag.llm import get_llm

    def model(prompt, **kwargs):
        if not kwargs.get("review"):
            if "修订反馈" in prompt:
                return f"{fact.answer}[c1]。"
            return f"{fact.answer}[c1]。口径来自经营报告[c1]。利润因涨价下滑[c1]。"
        data = json.loads(prompt.split("\n", 1)[1])
        checks = [{"id": item["id"], "citations": ["c1"], "reason": "与证据比对",
                   "decision": "missing" if "涨价" in item["text"] else "supported"}
                  for item in data["statements"]]
        conflicts = [{"id": 2, "citations": ["c1"], "reason": "该出处未披露经营报告口径"}]
        return json.dumps({"coverage": "partial", "checks": checks,
                           "previous_conflicts": conflicts if contradicted and len(checks) == 1 else []})

    monkeypatch.setattr(get_llm(), "generate", model)
    with TestClient(app, headers={"X-API-Key": "dev-key-001"}) as client:
        reply = client.post("/ask/sync", json={"question": fact.question + "以及披露口径"}).json()
    assert fact.answer in reply["answer"]
    assert ("口径来自经营报告" in reply["answer"]) is not contradicted
    assert reply["status"] == "insufficient"
    assert "涨价" not in reply["answer"]


@requires_db
def test_reviewer_cannot_complete_an_empty_revision_with_an_old_partial_answer(monkeypatch):
    fact = _reset_and_seed()[0].facts[0]
    from app.api.main import app
    from app.rag.llm import get_llm

    calls = []

    def model(prompt, **kwargs):
        if kwargs.get("review"):
            calls.append("review")
            revised = calls[-2:] == ["revision", "review"]
            return json.dumps({
                "coverage": "complete" if revised else "partial",
                "answers": [{"id": 1, "citations": ["c1"]}] if revised else [],
                "checks": [{"id": 1, "decision": "non_claim" if revised else "supported",
                            "citations": [] if revised else ["c1"], "reason": ""}],
            })
        if "修订反馈" in prompt:
            calls.append("revision")
            return "请参见报告。"
        calls.append("draft")
        return f"{fact.answer}[c1]"

    monkeypatch.setattr(get_llm(), "generate", model)
    with TestClient(app, headers={"X-API-Key": "dev-key-001"}) as client:
        request = {"question": fact.question + "原因是什么？"}
        sync = client.post("/ask/sync", json=request).json()
        stream = client.post("/ask", json=request)
    assert sync["status"] == "insufficient", sync
    assert fact.answer in sync["answer"] and "无法核实" in sync["answer"]
    assert "请参见报告" not in stream.text
    final = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")][-1]
    assert final["answer"] == sync["answer"] and final["citations"] == sync["citations"]
    assert calls == ["draft", "review", "revision", "review"] * 2


@requires_db
def test_reviewer_timeout_returns_unavailable_without_a_draft(monkeypatch):
    fact = _reset_and_seed()[0].facts[0]
    from app.api.main import app
    from app.rag.llm import get_llm

    def model(_prompt, **kwargs):
        if kwargs.get("review"):
            raise TimeoutError
        return f"未审核草稿 {fact.answer}[c1]"

    monkeypatch.setattr(get_llm(), "generate", model)
    with TestClient(app) as client:
        request = {"question": fact.question}
        headers = {"X-API-Key": "dev-key-001"}
        sync = client.post("/ask/sync", json=request, headers=headers).json()
        stream = client.post("/ask", json=request, headers=headers)
    assert sync["refusal_reason"] == "answer_review_unavailable"
    assert sync["citations"] == []
    assert "校验未完成" in sync["answer"]
    assert "未审核草稿" not in stream.text
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    assert events[-1]["answer"] == sync["answer"]
    assert events[-1]["refusal_reason"] == sync["refusal_reason"]


@pytest.mark.parametrize("refusal", [False, True])
def test_sse_and_sync_publish_verified_difference_with_matching_final_status(monkeypatch, refusal):
    from app.api.main import app
    from app.rag import graph
    from app.rag.documents import catalog
    from app.rag.llm import get_llm

    async def select_documents(*args):
        return []

    async def search(*args, **kwargs):
        return [{
            "citation_id": "c1", "source": "年报", "section_path": "利润表",
            "text": "营业收入｜100亿元｜40亿元", "score": 1.0,
        }]

    def model(prompt, **kwargs):
        if kwargs.get("review"):
            statements = json.loads(prompt.split("\n", 1)[1])["statements"]
            return json.dumps({
                "coverage": "complete",
                "answers": [{"id": len(statements), "citations": ["c1"]}],
                "checks": [{"id": item["id"], "decision": "supported", "citations": ["c1"],
                            "reason": ""} for item in statements],
            })
        answer = "营业收入差额为60亿元。营业收入本期100亿元；上期40亿元[c1]。"
        return answer + "单月收入未披露[c1]。" if refusal else answer

    monkeypatch.setattr(catalog, "select_documents", select_documents)
    monkeypatch.setattr(graph, "hybrid_search", search)
    monkeypatch.setattr(get_llm(), "generate", model)
    from unittest.mock import AsyncMock, Mock

    from app.api import main as api

    monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
    monkeypatch.setattr(api, "schedule_query_trace", Mock())
    # Replace external store calls and omit the application's startup hooks.
    request = {"question": "该公司的单月营业收入是多少？" if refusal else "两期营业收入差额是多少？"}
    client = TestClient(app, headers={"X-API-Key": "dev-key-001"})
    sync = client.post("/ask/sync", json=request).json()
    stream = client.post("/ask", json=request)
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    terminal = events[-1]
    assert terminal["event"] == ("refuse" if refusal else "answer")
    assert sync["status"] == ("insufficient" if refusal else "done")
    assert terminal["answer"] == sync["answer"]
    assert "营业收入差额为60亿元[c1]" in terminal["answer"]
    assert terminal["citations"] == sync["citations"]
    assert all("answer" not in event for event in events[:-1])
