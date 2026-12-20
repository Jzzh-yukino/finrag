"""Phase 3 (P1) regression tests for SPEC 0021 & ADR-18: conditional single-doc RAG fallback.

Covers:
1. Authorized disclosure miss (`fallback_eligible=True`) routes
   understand_query -> disclosure -> disclosure_fallback_rag -> generate -> review_answer -> END
   and records `disclosure_fallback_rag` trace with trigger details.
2. Authorized attribution/narrative question (`为什么...变动`) triggers fallback,
   retrieves single-doc chunks, runs `verify_answer()` + `finalize_answer()`, and answers
   when supported or refuses when ungrounded.
3. Unauthorized document (`external_text_review=False`) NEVER triggers
   `disclosure_fallback_rag` and makes 0 outbound LLM calls.
4. Hard-blocked refusals (`self_forecast`, `future_period_out_of_range`,
   `disclosure_conflict`, `document_scope_conflict`, `unsupported_operation`,
   `ambiguous_negative_sign`) NEVER trigger `disclosure_fallback_rag` even when
   `external_text_review=True`.
5. Single-document `hybrid_search` / `constrained_fusion` with `document_id` returns
   > 2 chunks (not capped at `max_per_source=2`), while multi-document search still
   caps at 2 per source.
6. `disclosure_fallback_rag` with 0 retrieved chunks gracefully preserves refusal /
   verified partial answer without calling LLM.
7. SSE single-run parity: during `disclosure_fallback_rag -> generate -> review_answer`,
   zero draft/answer text leaks in progress events before the single terminal event,
   and `/ask` matches `/ask/sync`.
8. `re_retrieve` after `disclosure_fallback_rag` remains strictly pinned to the
   resolved document ID(s) and rejects cross-document or unauthorized chunks.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.api import main as api
from app.core.config import get_settings
from app.rag import answer_review, graph, llm, retrieve, store
from app.rag.documents import catalog as doc_catalog
from app.rag.documents import query as disclosure_query
from evaluation.harness import InMemoryDisclosureCatalog


def _doc(
    doc_id: str,
    *,
    company: str = "示例科技",
    filename: str = "sample_2024.html",
    authorized: bool = True,
    report_year: int = 2024,
    report_date: str = "2025-03-01",
) -> dict:
    return {
        "id": doc_id,
        "company": company,
        "filename": filename,
        "metadata": {
            "report_date": report_date,
            "report_year": report_year,
            "external_text_review": authorized,
        },
    }


def _chunk(
    idx: int,
    *,
    doc_id: str,
    text: str,
    source: str = "sample_2024.html",
    company: str = "示例科技",
    authorized: bool = True,
    via: tuple[str, ...] = ("vector", "keyword"),
    score: float = 0.9,
) -> dict:
    return {
        "citation_id": f"c{idx + 1}",
        "source": source,
        "section_path": "管理层讨论与分析",
        "chunk_index": idx,
        "kind": "text",
        "text": text,
        "score": score,
        "via": list(via),
        "company": company,
        "document_id": doc_id,
        "external_text_review": authorized,
        "report_year": 2024,
        "location": {"kind": "html", "paragraph": idx + 1},
    }


def _seed_catalog(
    html: str,
    *,
    doc_id: str | None = None,
    company: str = "示例科技",
    authorized: bool = True,
    filename: str = "sample_2024.html",
    report_date: str = "2025-03-01",
    report_year: int = 2024,
) -> InMemoryDisclosureCatalog:
    cat = InMemoryDisclosureCatalog()
    cat.import_bytes(
        filename,
        html.encode("utf-8"),
        {
            "company": company,
            "report_date": report_date,
            "report_year": report_year,
            "external_text_review": authorized,
        },
    )
    if doc_id is not None:
        cat.documents[0]["id"] = doc_id
        for row in cat.values:
            row["document_id"] = doc_id
            row["document"]["id"] = doc_id
    return cat


@pytest.fixture
def isolated_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_pool", None)
    monkeypatch.setattr(store, "industry_names", AsyncMock(return_value=("科技", "银行")))
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value={}))
    monkeypatch.setattr(api, "schedule_query_trace", Mock())
    monkeypatch.setattr(api, "token_bucket", AsyncMock(return_value=True))
    monkeypatch.setattr(get_settings(), "api_keys", "p3-test")


# ---------------------------------------------------------------------------
# 1. Authorized disclosure miss triggers conditional fallback RAG end-to-end
# ---------------------------------------------------------------------------
async def test_authorized_disclosure_miss_routes_to_fallback_rag(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = "a" * 64
    cat = _seed_catalog(
        """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>营业收入</td><td>500</td></tr></table>""",
        doc_id=doc_id,
        authorized=True,
    )

    search = AsyncMock(return_value=[
        _chunk(0, doc_id=doc_id, text="2024年示例科技分部云服务收入为120亿元。"),
    ])
    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    monkeypatch.setattr(graph, "hybrid_search", search)

    def model(prompt: str, **kwargs: Any) -> str:
        if kwargs.get("review"):
            data = json.loads(prompt.split("\n", 1)[1])
            return json.dumps({
                "coverage": "complete",
                "failure_class": None,
                "answers": [{"id": 1, "citations": ["c1"]}],
                "checks": [{
                    "id": item["id"],
                    "decision": "supported",
                    "citations": ["c1"],
                    "reason": "原文明确披露云服务分部收入",
                } for item in data["statements"]],
            }, ensure_ascii=False)
        return "示例科技2024年云服务收入为120亿元。[c1]"

    monkeypatch.setattr(llm.get_llm(), "generate", model)
    with cat.patch_disclosure_query():
        result = await graph.ask("示例科技2024年云服务收入是多少？", document_id=doc_id)

    nodes = [step["node"] for step in result["trace"]]
    assert nodes == [
        "understand_query",
        "disclosure",
        "disclosure_fallback_rag",
        "generate",
        "review_answer",
    ]
    assert result["status"] == "done", result
    assert "120亿元" in result["answer"]
    assert result["retrieved"][0]["document_id"] == doc_id
    assert search.await_count == 1
    assert search.await_args.kwargs["document_id"] == doc_id
    assert search.await_args.kwargs["industries"] == []
    fb_detail = next(
        s["detail"] for s in result["trace"] if s["node"] == "disclosure_fallback_rag"
    )
    assert fb_detail["status"] == "retrieved"
    assert fb_detail["trigger_reason"] == "disclosure_evidence_missing"
    assert fb_detail["document_id"] == doc_id
    assert fb_detail["n"] == 1
    assert fb_detail["evidence_gap"]


# ---------------------------------------------------------------------------
# 2. Attribution/narrative question triggers fallback; supported vs ungrounded
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("supported", [True, False])
async def test_attribution_question_fallback_verified_or_refused(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch, supported: bool,
) -> None:
    doc_id = "b" * 64
    cat = _seed_catalog(
        """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
        <tr><td>营业收入</td><td>110</td><td>100</td></tr></table>""",
        doc_id=doc_id,
        authorized=True,
    )

    evidence_text = (
        "2024年示例科技营业收入同比增长10%，增长主要由于海外市场出货量提升。"
        if supported
        else "2024年示例科技营业收入为110亿元，2023年为100亿元。"
    )
    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    monkeypatch.setattr(
        graph,
        "hybrid_search",
        AsyncMock(return_value=[_chunk(0, doc_id=doc_id, text=evidence_text)]),
    )

    def model(prompt: str, **kwargs: Any) -> str:
        if kwargs.get("review"):
            data = json.loads(prompt.split("\n", 1)[1])
            if supported:
                return json.dumps({
                    "coverage": "complete",
                    "failure_class": None,
                    "answers": [{"id": 1, "citations": ["c1"]}],
                    "checks": [{
                        "id": 1,
                        "decision": "supported",
                        "citations": ["c1"],
                        "reason": "原文说明海外市场出货量提升",
                    }],
                }, ensure_ascii=False)
            return json.dumps({
                "coverage": "none",
                "failure_class": "unanswerable",
                "answers": [],
                "checks": [{
                    "id": item["id"],
                    "decision": "missing",
                    "citations": ["c1"],
                    "reason": "原文未说明变动原因",
                } for item in data["statements"]],
            }, ensure_ascii=False)
        if supported:
            return "示例科技2024年营业收入同比增长10%，主要由于海外市场出货量提升。[c1]"
        return "示例科技2024年营业收入增长是因为产品提价。[c1]"

    monkeypatch.setattr(llm.get_llm(), "generate", model)
    with cat.patch_disclosure_query():
        result = await graph.ask("示例科技2024年营业收入为什么变动？", document_id=doc_id)

    nodes = [step["node"] for step in result["trace"]]
    assert "disclosure_fallback_rag" in nodes
    assert "generate" in nodes and "review_answer" in nodes
    if supported:
        assert result["status"] == "done", result
        assert "海外市场出货量提升" in result["answer"]
    else:
        assert result["status"] == "insufficient", result
        assert "产品提价" not in result["answer"]


# ---------------------------------------------------------------------------
# 3. Unauthorized document NEVER triggers fallback & makes 0 outbound LLM calls
# ---------------------------------------------------------------------------
async def test_unauthorized_document_never_falls_back_and_zero_llm_calls(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = "c" * 64
    cat = _seed_catalog(
        """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>营业收入</td><td>500</td></tr></table>""",
        doc_id=doc_id,
        authorized=False,
    )

    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    search_spy = AsyncMock(side_effect=AssertionError("unauthorized doc must not search"))
    monkeypatch.setattr(graph, "hybrid_search", search_spy)
    llm_spy = Mock(side_effect=AssertionError("unauthorized doc must not call LLM"))
    for module in (graph, answer_review):
        monkeypatch.setattr(module, "get_llm", llm_spy)
    monkeypatch.setattr("app.rag.documents.assistance.get_llm", llm_spy)

    with cat.patch_disclosure_query():
        result = await graph.ask("示例科技2024年研发费用为什么变动？", document_id=doc_id)

    nodes = [step["node"] for step in result["trace"]]
    assert "disclosure_fallback_rag" not in nodes
    assert result["status"] == "insufficient"
    assert result["fallback_block_reason"] == "unauthorized"
    search_spy.assert_not_awaited()
    llm_spy.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Hard-blocked refusals NEVER trigger fallback even when authorized
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "setup_kind", "expected_block"), [
    ("请预测示例科技2026年营业收入是多少？", "single", "self_forecast"),
    ("示例科技2030年实际营业收入是多少？", "single", "future_period_out_of_range"),
    ("示例科技2024年营业收入环比增长率是多少？", "single", "unsupported_operation"),
    ("2024年科技行业营业收入最高的是哪家？", "aggregate", "document_scope_conflict"),
    ("示例科技2024年合并营业收入减去其他调整项是多少？", "negative_ambiguous", "ambiguous_negative_sign"),
    ("示例科技2024年营业收入是多少？", "conflict", "disclosure_conflict"),
])
async def test_hard_blocked_refusals_never_fallback_even_if_authorized(
    isolated_graph: None,
    monkeypatch: pytest.MonkeyPatch,
    question: str,
    setup_kind: str,
    expected_block: str,
) -> None:
    doc_id = "d" * 64
    if setup_kind == "negative_ambiguous":
        html = """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>合并营业收入</td><td>100</td></tr>
        <tr><td>其他调整项</td><td>-20</td></tr></table>"""
    else:
        html = """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>营业收入</td><td>100</td></tr></table>"""

    cat = _seed_catalog(html, doc_id=doc_id, authorized=True)

    if setup_kind == "conflict":
        # Duplicate row in a different scope creates disclosure_conflict.
        dup = {
            **cat.values[0],
            "scope": "母公司",
            "value": "80",
            "raw": "80",
        }
        cat.values.append(dup)

    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    search_spy = AsyncMock(side_effect=AssertionError("hard-blocked refusal must not fallback"))
    monkeypatch.setattr(graph, "hybrid_search", search_spy)
    llm_spy = Mock(side_effect=AssertionError("hard-blocked refusal must not call LLM"))
    monkeypatch.setattr(graph, "get_llm", llm_spy)

    with cat.patch_disclosure_query():
        result = await graph.ask(question, document_id=doc_id)

    nodes = [step["node"] for step in result["trace"]]
    assert "disclosure_fallback_rag" not in nodes, (setup_kind, nodes)
    assert result["status"] == "insufficient", (setup_kind, result)
    assert result["fallback_block_reason"] == expected_block, (setup_kind, result)
    search_spy.assert_not_awaited()
    llm_spy.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Single-document retrieval returns > 2 chunks; multi-doc caps at 2/source
# ---------------------------------------------------------------------------
async def test_single_document_fusion_exceeds_two_chunks_while_multi_doc_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    single_doc_id = "e" * 64
    chunks = [
        _chunk(i, doc_id=single_doc_id, source="annual_2024.pdf", text=f"段落 {i}", score=1.0 - i * 0.05)
        for i in range(6)
    ]
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value={}))
    monkeypatch.setattr(store, "industry_names", AsyncMock(return_value=()))
    monkeypatch.setattr(store, "vector_search", AsyncMock(return_value=chunks))
    monkeypatch.setattr(store, "keyword_search", AsyncMock(return_value=chunks))
    monkeypatch.setattr(get_settings(), "embedding_mode", "mock")
    monkeypatch.setattr(get_settings(), "fusion_strategy", "rrf")
    monkeypatch.setattr(
        "app.rag.ingest.embed_query",
        lambda _q: [0.0] * get_settings().embedding_dim,
    )

    single_rows = await retrieve.hybrid_search("2024年云服务收入", top_k=6, document_id=single_doc_id)
    multi_rows = await retrieve.hybrid_search("2024年云服务收入", top_k=6, document_id=None)

    assert len(single_rows) == 6
    assert len(multi_rows) == 2

    # Direct rrf_fuse default still enforces max_per_source=2.
    default_fused = retrieve.rrf_fuse(chunks, chunks)
    assert len(default_fused) == 2


# ---------------------------------------------------------------------------
# 6. 0 retrieved chunks in disclosure_fallback_rag preserves partial refusal
# ---------------------------------------------------------------------------
async def test_fallback_zero_chunks_preserves_disclosure_partial_without_llm(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = "f" * 64
    cat = _seed_catalog(
        """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
        <tr><td>营业收入</td><td>110</td><td>100</td></tr></table>""",
        doc_id=doc_id,
        authorized=True,
    )

    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[]))
    llm_spy = Mock(side_effect=AssertionError("0 chunks must not call LLM"))
    monkeypatch.setattr(graph, "get_llm", llm_spy)

    with cat.patch_disclosure_query():
        result = await graph.ask("示例科技2024年营业收入为什么同比增长？", document_id=doc_id)

    nodes = [step["node"] for step in result["trace"]]
    assert nodes == [
        "understand_query",
        "disclosure_supplement",
        "disclosure",
        "disclosure_fallback_rag",
    ]
    assert result["status"] == "insufficient"
    assert result["refusal_reason"] == "disclosure_evidence_missing"
    assert "10%" in result["answer"]
    assert "所引材料未说明原因" in result["answer"]
    assert len(result["retrieved"]) == 2
    fb_detail = next(
        s["detail"] for s in result["trace"] if s["node"] == "disclosure_fallback_rag"
    )
    assert fb_detail["status"] == "empty" and fb_detail["n"] == 0
    llm_spy.assert_not_called()


# ---------------------------------------------------------------------------
# 7. Defense-in-depth: unauthorized chunk returned by search is blocked
# ---------------------------------------------------------------------------
async def test_fallback_blocks_unauthorized_or_cross_document_chunks(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = "1" * 64
    other_id = "2" * 64
    docs = [_doc(doc_id, authorized=True)]
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    monkeypatch.setattr(
        graph,
        "hybrid_search",
        AsyncMock(return_value=[
            _chunk(0, doc_id=other_id, text="其他公司敏感内容", authorized=True),
            _chunk(1, doc_id=doc_id, text="未授权内容", authorized=False),
        ]),
    )
    llm_spy = Mock(side_effect=AssertionError("must not call LLM"))
    monkeypatch.setattr(graph, "get_llm", llm_spy)

    out = await graph.disclosure_fallback_rag({
        "question": "示例科技2024年附注",
        "document_id": doc_id,
        "disclosure_documents": docs,
        "status": "insufficient",
        "refusal_reason": "disclosure_evidence_missing",
        "evidence_gap": "缺少可核实的披露值",
        "fallback_eligible": True,
    })
    assert out["status"] == "insufficient"
    assert out["refusal_reason"] == "text_review_not_authorized"
    assert not out["retrieved"]
    assert out["trace"][0]["detail"]["status"] == "blocked"
    llm_spy.assert_not_called()


# ---------------------------------------------------------------------------
# 8. SSE single-run parity & zero draft leak during fallback -> generate -> review
# ---------------------------------------------------------------------------
def test_sse_fallback_zero_draft_leak_and_sync_parity(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = "3" * 64
    cat = _seed_catalog(
        """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>营业收入</td><td>100</td></tr></table>""",
        doc_id=doc_id,
        authorized=True,
    )

    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    monkeypatch.setattr(
        graph,
        "hybrid_search",
        AsyncMock(return_value=[
            _chunk(0, doc_id=doc_id, text="2024年示例科技毛利率为35%。"),
        ]),
    )

    def model(prompt: str, **kwargs: Any) -> str:
        if kwargs.get("review"):
            return json.dumps({
                "coverage": "complete",
                "failure_class": None,
                "answers": [{"id": 1, "citations": ["c1"]}],
                "checks": [{
                    "id": 1,
                    "decision": "supported",
                    "citations": ["c1"],
                    "reason": "原文明确披露毛利率35%",
                }],
            }, ensure_ascii=False)
        return "示例科技2024年毛利率为35%。[c1]"

    monkeypatch.setattr(llm.get_llm(), "generate", model)
    with cat.patch_disclosure_query():
        client = TestClient(api.app, headers={"X-API-Key": "p3-test"})
        req = {"question": "示例科技2024年毛利率是多少？", "document_id": doc_id}
        sync = client.post("/ask/sync", json=req).json()
        stream = client.post("/ask", json=req)

    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    terminal = events[-1]
    assert terminal["event"] == "answer"
    assert sync["status"] == "done"
    assert terminal["answer"] == sync["answer"]
    assert terminal["citations"] == sync["citations"]
    assert all("answer" not in event and "draft" not in event for event in events[:-1])
    assert any(event.get("node") == "disclosure_fallback_rag" for event in events[:-1])


# ---------------------------------------------------------------------------
# 9. re_retrieve after fallback stays pinned to resolved document_id
# ---------------------------------------------------------------------------
async def test_re_retrieve_stays_pinned_after_disclosure_fallback(
    isolated_graph: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = "4" * 64
    other_id = "5" * 64
    cat = _seed_catalog(
        """<h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>营业收入</td><td>100</td></tr></table>""",
        doc_id=doc_id,
        authorized=True,
    )

    search = AsyncMock(side_effect=[
        [_chunk(0, doc_id=doc_id, text="2024年示例科技营业收入为100亿元。")],
        [
            _chunk(1, doc_id=other_id, text="他司干扰信息。"),
            _chunk(2, doc_id=doc_id, text="营业收入增长主要由于核心产品放量。"),
        ],
    ])
    monkeypatch.setattr(doc_catalog, "select_documents", AsyncMock(return_value=cat.documents))
    monkeypatch.setattr(graph, "hybrid_search", search)

    calls = 0

    def model(prompt: str, **kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        if kwargs.get("review"):
            if calls == 2:
                return json.dumps({
                    "coverage": "partial",
                    "failure_class": "evidence_gap",
                    "answers": [],
                    "missing_slot": {
                        "company": "示例科技",
                        "year": 2024,
                        "metric": "营业收入",
                        "need_cause": True,
                    },
                    "checks": [{
                        "id": 1,
                        "decision": "supported",
                        "citations": ["c1"],
                        "reason": "营收数字正确但缺原因",
                    }],
                }, ensure_ascii=False)
            return json.dumps({
                "coverage": "complete",
                "failure_class": None,
                "answers": [{"id": 1, "citations": ["c2"]}],
                "checks": [{
                    "id": 1,
                    "decision": "supported",
                    "citations": ["c2"],
                    "reason": "补充证据支持原因",
                }],
            }, ensure_ascii=False)
        if calls == 1:
            return "示例科技2024年营业收入为100亿元。[c1]"
        return "营业收入增长主要由于核心产品放量。[c2]"

    monkeypatch.setattr(llm.get_llm(), "generate", model)
    # Intentionally omit document_id in ask() so disclosure_fallback_rag resolves it from doc_catalog!
    with cat.patch_disclosure_query():
        result = await graph.ask("示例科技2024年营业收入为什么增长？")

    assert result["status"] == "done", result
    assert search.await_count == 2
    assert search.await_args_list[0].kwargs["document_id"] == doc_id
    assert search.await_args_list[1].kwargs["document_id"] == doc_id
    assert search.await_args_list[1].kwargs["industries"] == []
    assert all(c["document_id"] == doc_id for c in result["retrieved"])
    assert "核心产品放量" in result["answer"]
    nodes = [s["node"] for s in result["trace"]]
    assert nodes == [
        "understand_query",
        "disclosure_supplement",
        "disclosure",
        "disclosure_fallback_rag",
        "generate",
        "review_answer",
        "re_retrieve",
        "generate",
        "review_answer",
    ]
    # Keep unused import reference check tidy.
    assert disclosure_query.answer_disclosure is not None
