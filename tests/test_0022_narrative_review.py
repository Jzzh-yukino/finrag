"""SPEC 0022. No external calls or real disclosure files."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core.config import get_settings
from app.rag import answer_review as review
from app.rag import graph
from app.rag.documents import assistance, catalog, query

DOC = {"id": "doc", "company": "甲", "metadata": {"external_text_review": True}}
CAUSE = "营收下降主要由于市场需求减弱"
CHUNK = {"document_id": "doc", "external_text_review": True, "source": "report",
         "section_path": "MD&A", "text": CAUSE, "citation_id": "c1"}
OK = json.dumps({"coverage": "complete", "answers": [{"id": 1, "citations": ["c1"]}],
                 "checks": [{"id": 1, "citations": ["c1"], "decision": "supported", "reason": ""}]})


@pytest.fixture
def lane(monkeypatch):
    monkeypatch.setattr(graph.store, "industry_names", AsyncMock(return_value=[]))
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[DOC]))
    monkeypatch.setattr(query, "answer_disclosure", AsyncMock(side_effect=AssertionError("查表")))
    search = AsyncMock(return_value=[CHUNK.copy()])
    monkeypatch.setattr(graph, "hybrid_search", search)
    model = Mock(side_effect=lambda prompt, **kw: OK if kw.get("review") else CAUSE + "[c1]")
    monkeypatch.setattr(graph.get_llm(), "generate", model)
    return search, model


@pytest.mark.parametrize("q", ["管理层如何解释营收变化？", "对营收下降给出了哪些直接原因？",
                                "导致净息差变动的主要因素", "采用了什么会计处理方法？", "为什么营收下降8%？"])
async def test_direct_lane(q, lane):
    search, _ = lane
    result = await graph.ask(q, document_id="doc")
    assert result["trace"][1]["node"] == "disclosure_fallback_rag"
    detail = result["trace"][1]["detail"]
    assert detail["prose_quota_applied"] and detail["prose_chunks"] == 1
    assert detail["table_chunks"] == 0
    assert search.await_args.kwargs["document_id"] == "doc"


async def test_direct_unauthorized(lane, monkeypatch):
    search, model = lane
    doc = {**DOC, "metadata": {"external_text_review": False}}
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[doc]))
    result = await graph.ask("会计处理方法是什么？", document_id="doc")
    assert result["refusal_reason"] == "text_review_not_authorized"
    search.assert_not_awaited()
    model.assert_not_called()


async def test_empty_lane_fails_closed(lane):
    search, model = lane
    search.return_value = []
    result = await graph.ask("为何营收下降？", document_id="doc")
    assert result["status"] == "insufficient" and not result["retrieved"]
    model.assert_not_called()


async def test_narrative_quota(lane):
    search, _ = lane
    rows = [("table", "营业收入 2024 2023 100 105")] * 12
    rows += [("table", "更正原因说明：由于重新审查收入确认时点，调整前期确认的收入。")] * 4
    rows += [("text", CAUSE)] * 10
    search.return_value = [{**CHUNK, "kind": k, "text": t, "chunk_index": i}
                           for i, (k, t) in enumerate(rows)]
    result = await graph.ask("为什么营收下降？", document_id="doc")
    detail = result["trace"][1]["detail"]
    assert (detail["prose_chunks"], detail["table_chunks"]) == (9, 3)
    assert "100 105" not in lane[1].call_args_list[0].args[0]
    assert "更正原因说明" in lane[1].call_args_list[0].args[0]


@pytest.mark.parametrize("block", ["period_ambiguous", "uncertain_reading", "disclosure_conflict"])
async def test_hybrid_missing_number_retains_verified_driver_only(lane, monkeypatch, block):
    structured = AsyncMock(return_value={
        "fallback_block_reason": block, "fallback_eligible": False, "status": "insufficient",
        "answer": "", "retrieved": [], "evidence_gap": "数值待核验",
        "refusal_reason": "disclosure_evidence_missing",
    })
    monkeypatch.setattr(query, "answer_disclosure", structured)
    result = await graph.ask("营收是多少，管理层如何解释下降？", document_id="doc")
    structured.assert_awaited_once()
    assert CAUSE in result["answer"] and "数值待核验" in result["answer"]
    assert result["status"] == "insufficient"


def test_translation():
    terms = assistance.english_search_terms("Gaming、DCAI 和 Upstream 上游的净息差变化原因及会计处理")
    assert {"Gaming", "DCAI", "Upstream", "net interest margin", "drivers",
            "primarily due to", "driven by", "accounting treatment"} <= set(terms)


@pytest.mark.parametrize("statement", ["营收下降8%", "Revenue fell 8%", "主要原因是营收下降8%"])
async def test_numeric_change_is_not_a_cause(monkeypatch, statement):
    monkeypatch.setattr(review.get_llm(), "generate", Mock(return_value=OK))
    result = await review._review("营收下降的原因？", statement + "[c1]", [{**CHUNK, "text": statement}])
    assert not result.publishable


@pytest.mark.parametrize(("failure", "code", "retries"), [
    (TimeoutError(), "review_timeout", 0), ("{}", "review_schema_error", 1),
    ("not json", "review_schema_error", 1), (ConnectionError(), "review_api_error", 1),
    (RuntimeError(), "review_api_error", 0), (PermissionError(), "review_unauthorized", 0),
    (httpx.ReadTimeout("timeout"), "review_timeout", 0),
])
async def test_failure_diagnostics(monkeypatch, failure, code, retries):
    model = Mock(side_effect=[failure, failure])
    monkeypatch.setattr(review.get_llm(), "generate", model)
    result = await review.finalize_answer("营收？", "秘密草稿[c1]", [CHUNK], "")
    assert result["refusal_reason"] == "answer_review_unavailable"
    assert not result["retrieved"] and "秘密草稿" not in result["answer"]
    detail = result["trace"][0]["detail"]
    assert detail["review_unavailable_reason"] == code
    assert detail["review_retries"] == retries == model.call_count - 1


@pytest.mark.parametrize(("q", "limit"), [("营收？", 8), ("为何下降？", 12), ("会计政策？", 12)])
async def test_fast_recovery(monkeypatch, q, limit):
    model = Mock(side_effect=["bad", OK])
    monkeypatch.setattr(review.get_llm(), "generate", model)
    result = await review.finalize_answer(q, CAUSE + "[c1]", [CHUNK], "")
    assert result["status"] == "done"
    detail = result["trace"][0]["detail"]
    assert detail["review_retries"] == 1 and detail["review_unavailable_reason"] is None
    assert [call.kwargs["timeout"] for call in model.call_args_list] == [limit, limit]


async def test_total_budget_includes_retry(monkeypatch):
    assert get_settings().review_total_timeout == 20
    monkeypatch.setattr(get_settings(), "review_total_timeout", 0.2)
    calls = []

    async def slow(*args, **kwargs):
        calls.append(kwargs["timeout"])
        await asyncio.sleep(0.02 if len(calls) == 1 else 0.5)
        return "bad" if len(calls) == 1 else OK

    monkeypatch.setattr(review.asyncio, "to_thread", slow)
    result = await review.finalize_answer("为何下降？", CAUSE + "[c1]", [CHUNK], "")
    assert result["refusal_reason"] == "answer_review_unavailable"
    assert result["trace"][0]["detail"]["review_unavailable_reason"] == "review_timeout"
    assert len(calls) == 2 and calls[1] < calls[0]


@pytest.mark.parametrize(("status", "reason", "attempts"), [
    (401, "review_unauthorized", 1), (403, "review_unauthorized", 1),
    (400, "review_api_error", 1), (503, "review_api_error", 2),
])
async def test_api_status(monkeypatch, status, reason, attempts):
    request = httpx.Request("POST", "https://example.invalid")
    exc = httpx.HTTPStatusError("bad", request=request, response=httpx.Response(status))
    model = Mock(side_effect=exc)
    monkeypatch.setattr(review.get_llm(), "generate", model)
    result = await review.finalize_answer("营收？", "秘密草稿[c1]", [CHUNK], "")
    assert result["review_unavailable_reason"] == reason and model.call_count == attempts


async def test_budget_shared_by_revision(monkeypatch):
    incomplete = json.dumps({"coverage": "none", "failure_class": "generation_error",
                             "checks": [{"id": 1, "citations": [], "decision": "missing", "reason": ""}]})
    model = Mock(side_effect=["bad", incomplete, "修订[c1]", "bad", OK])
    monkeypatch.setattr(review.get_llm(), "generate", model)
    result = await review.finalize_answer("营收？", "草稿" * 300 + "[c1]", [CHUNK], "")
    assert result["review_retries"] == 1 and model.call_count == 4
    assert model.call_args_list[0].kwargs["timeout"] == 12
    assert result["refusal_reason"] == "answer_review_unavailable"


async def test_no_numeric_leak_on_hybrid_gap(lane, monkeypatch):
    structured = AsyncMock(return_value={
        "fallback_block_reason": "uncertain_reading", "status": "insufficient",
        "answer": "", "retrieved": [], "evidence_gap": "读数待核验",
        "refusal_reason": "disclosure_evidence_missing",
    })
    monkeypatch.setattr(query, "answer_disclosure", structured)
    search, model = lane
    text = "营收为500万元，下降主要由于需求减弱"
    search.return_value = [{**CHUNK, "text": text}]
    model.side_effect = lambda prompt, **kw: OK if kw.get("review") else text + "[c1]"
    result = await graph.ask("营收是多少，管理层如何解释下降？", document_id="doc")
    assert "500" not in result["answer"] and result["status"] == "insufficient"


async def test_hybrid_joins_distinct_citations(lane, monkeypatch):
    structured = AsyncMock(return_value={
        "fallback_block_reason": "", "status": "done", "answer": "营收为500万元[c1]。",
        "retrieved": [{**CHUNK, "text": "营收为500万元"}], "evidence_gap": "", "refusal_reason": "",
    })
    monkeypatch.setattr(query, "answer_disclosure", structured)
    lane[1].side_effect = lambda prompt, **kw: (
        OK.replace("c1", "c2") if kw.get("review") else CAUSE + "[c2]"
    )
    result = await graph.ask("营收是多少，管理层如何解释下降？", document_id="doc")
    assert result["status"] == "done" and "500万元[c1]" in result["answer"]
    assert CAUSE + "[c2]" in result["answer"]
    assert [c["citation_id"] for c in result["retrieved"]] == ["c1", "c2"]
    assert [v["claim_id"] for v in result["verdicts"]] == ["clm-1", "clm-2"]


async def test_recall_can_reserve_prose_before_sql_limit(lane):
    search, _ = lane
    numeric = [{**CHUNK, "kind": "table", "text": "营收 100 200", "chunk_index": i} for i in range(24)]
    prose = [{**CHUNK, "kind": "text", "chunk_index": i + 24} for i in range(8)]
    search.side_effect = [numeric, prose]
    result = await graph.ask("营收变动的原因？", document_id="doc")
    assert search.await_args.kwargs["prose_only"] is True
    assert result["trace"][1]["detail"]["prose_chunks"] == 8
    assert result["trace"][1]["detail"]["table_chunks"] == 0


@pytest.mark.parametrize("q", ["列示收入和增减额，并解释原因", "先报营业收入金额，再分析原因", "收入同比变动多少，为何变动"])
def test_hybrid_requests(q):
    assert assistance.narrative_intent(q) == "hybrid"


async def test_document_metadata_scope_mismatch_blocks_narrative(lane, monkeypatch):
    search, model = lane
    doc = {**DOC, "metadata": {**DOC["metadata"], "scope": "single_entity"}}
    monkeypatch.setattr(catalog, "select_documents", AsyncMock(return_value=[doc]))
    result = await graph.ask("合并收入为什么下降？", document_id="doc")
    assert result["status"] == "insufficient"
    assert result["fallback_block_reason"] == "scope_mismatch"
    search.assert_not_awaited()
    model.assert_not_called()


async def test_schema_failure_in_quoted_attribution_has_diagnostics(monkeypatch):
    model = Mock(return_value="bad")
    monkeypatch.setattr(review.get_llm(), "generate", model)
    detail = {}
    result = await review.review_attribution("为何下降？", CAUSE + "[c1]", CHUNK, detail=detail)
    assert result == "unavailable"
    assert detail == {"review_unavailable_reason": "review_schema_error", "review_retries": 1}


async def test_no_review_on_unauthorized_evidence(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    model = Mock(side_effect=AssertionError)
    monkeypatch.setattr(review.get_llm(), "generate", model)
    result = await review.finalize_answer("为何下降？", "草稿[c1]", [{**CHUNK, "external_text_review": False}], "")
    assert result["review_unavailable_reason"] == "review_unauthorized"
    assert result["refusal_reason"] == "answer_review_unavailable"
    model.assert_not_called()


@pytest.mark.parametrize("statement", [
    "主要原因是营收下降8个百分点",
    "主要原因是营收下降8百万元",
    "营收下降8%，原因是营收下降8%",
])
async def test_tautological_numeric_cause_with_unit_or_repeat_is_rejected(monkeypatch, statement):
    monkeypatch.setattr(review.get_llm(), "generate", Mock(return_value=OK))
    result = await review._review("营收下降的原因？", statement + "[c1]", [{**CHUNK, "text": statement}])
    assert not result.publishable


async def test_review_budget_pauses_between_re_retrieve_rounds(monkeypatch):
    monkeypatch.setattr(get_settings(), "review_total_timeout", 0.25)
    gap = json.dumps({"coverage": "none", "failure_class": "evidence_gap",
                      "checks": [{"id": 1, "citations": [], "decision": "missing", "reason": ""}]})
    model = Mock(side_effect=[gap, OK])
    monkeypatch.setattr(review.get_llm(), "generate", model)
    first = await review.finalize_answer(
        "为何下降？", "草稿[c1]", [CHUNK], "", allow_retrieve=True,
    )
    pending = first["pending_review"]
    assert pending is not None and pending.budget is not None
    # Simulate a slow re_retrieve + second generate taking longer than review_total_timeout.
    await asyncio.sleep(0.3)
    second = await review.finalize_answer(
        "为何下降？", CAUSE + "[c1]", [CHUNK], "", previous=pending, new_evidence_count=1,
    )
    assert second["status"] == "done"
    assert second["trace"][0]["detail"]["review_unavailable_reason"] is None


async def test_review_schema_normalization_handles_harmless_llm_quirks(monkeypatch):
    quirky = json.dumps({
        "coverage": "complete",
        "failure_class": "",
        "missing_slot": {"company": None, "year": "2024", "need_cause": None, "extra_hint": "ignored"},
        "checks": [{"id": "1", "citations": "c1", "decision": "supported", "reason": None}],
        "answers": [{"id": "1", "citations": "c1"}],
        "previous_conflicts": None,
    })
    monkeypatch.setattr(review.get_llm(), "generate", Mock(return_value=quirky))
    result = await review.finalize_answer("为何下降？", CAUSE + "[c1]", [CHUNK], "")
    assert result["status"] == "done"
    assert result["trace"][0]["detail"]["review_unavailable_reason"] is None


async def test_direct_explanation_intent_traditional_terms_and_neighbor_stitch(monkeypatch):
    from app.rag.retrieve import keyword_weights

    assert assistance.narrative_intent("AMD管理层对2024财年 Gaming 分部收入同比变化的直接解释是什么？") == "pure"
    weights = await keyword_weights("营销服务收入变动")
    # ADR-21 removes hand-translated query expansion. BM25 keeps the input script.
    assert {"营销", "服务", "变动"} <= weights.keys()
    assert "營銷" not in weights
    traditional = await keyword_weights("營銷服務收入變動")
    assert {"營銷", "服務", "變動"} <= traditional.keys()

    monkeypatch.setattr(
        graph.store,
        "fetch_adjacent_chunks",
        AsyncMock(return_value={
            99: {"text": "及商品销售收入同比增加。", "kind": "text"},
        }),
    )
    stitched = await graph._stitch_narrative_neighbors([
        {"source": "disclosure:d1", "chunk_index": 98, "kind": "text",
         "text": "1、营业收入增加，主要系市场经营、Chinagoods和义支付等新业务、以"},
    ])
    assert "及商品销售收入同比增加。" in stitched[0]["text"]


async def test_review_strips_echoed_previously_supported_field(monkeypatch):
    echoed = json.dumps({
        "coverage": "complete",
        "previously_supported": [{"id": 1, "text": CAUSE}],
        "checks": [{"id": 1, "citations": ["c1"], "decision": "supported", "reason": ""}],
        "answers": [{"id": 1, "citations": ["c1"]}],
        "previous_conflicts": [],
    })
    monkeypatch.setattr(review.get_llm(), "generate", Mock(return_value=echoed))
    result = await review.finalize_answer("为何下降？", CAUSE + "[c1]", [CHUNK], "")
    assert result["status"] == "done"
    assert result["trace"][0]["detail"]["review_unavailable_reason"] is None
