import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.rag import answer_review, graph, planner
from app.rag.answer_review import DraftReview


def _chunk(**extra):
    return {
        "citation_id": "c1",
        "source": "报告",
        "section_path": "附注",
        "text": "测试正文",
        "score": 1.0,
        "document_id": "a" * 64,
        **extra,
    }


@pytest.mark.parametrize("flag", [False, None, "true", True])
async def test_external_generation_requires_document_permission(monkeypatch, flag):
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    llm = Mock()
    llm.generate.return_value = "回答"
    monkeypatch.setattr(graph, "get_llm", lambda: llm)
    state = {"question": "主要风险", "retrieved": [_chunk(external_text_review=flag)]}
    result = await graph.generate(state)
    if flag is True:
        llm.generate.assert_called_once()
    else:
        llm.generate.assert_not_called()
        assert result["status"] == "insufficient"


async def test_supplement_does_not_export_unauthorized_source(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[_chunk()]))
    pending = DraftReview("partial", [], [], failure_class="evidence_gap")
    result = await graph.re_retrieve(
        {
            "question": "主要风险",
            "pending_review": pending,
            "retrieved": [_chunk(document_id=None, text="有效证据")],
            "partial_result": {"answer": "已核实部分[c1]", "status": "insufficient"},
        }
    )
    assert result["new_evidence_count"] == 0
    assert result["answer"] == "已核实部分[c1]"


async def test_narrative_query_with_pinned_unapproved_report_stays_local(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    docs = [{"company": "甲", "id": "a" * 64, "metadata": {"external_vision": True}}]
    monkeypatch.setattr("app.rag.documents.catalog.select_documents", AsyncMock(return_value=docs))
    monkeypatch.setattr(graph.store, "industry_names", AsyncMock(return_value=("白酒",)))
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[_chunk()]))
    model = Mock(side_effect=AssertionError("不得调用外部模型"))
    for module in (graph, planner, answer_review):
        monkeypatch.setattr(module, "get_llm", model)
    result = await graph.ask("甲的主要风险是什么？", document_id="a" * 64)
    assert result["refusal_reason"] == "text_review_not_authorized"
    assert not result["retrieved"]
    result = await graph.ask(
        "2024年白酒行业营业收入最高的是哪家，并分析主要风险", document_id="a" * 64
    )
    assert result["refusal_reason"] == "document_scope_conflict"
    model.assert_not_called()


async def test_mixed_inputs_block_planner_notes_and_external_review(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    chunks = [_chunk(external_text_review=True), _chunk(citation_id="c2", document_id="b" * 64)]
    monkeypatch.setattr(
        planner,
        "answer_aggregate",
        AsyncMock(
            return_value={
                "answer": "测试正文[c1][c2]",
                "retrieved": chunks,
            }
        ),
    )
    plan = planner.ExecutionPlanSpec.model_validate(
        {
            "steps": [
                {"step_id": "s1", "op": "sql_aggregate", "description": "排名"},
                {"step_id": "s2", "op": "synthesize", "description": "汇总", "depends_on": ["s1"]},
            ]
        }
    )
    result = await planner.execute_plan(
        plan,
        question="2024年白酒行业营业收入最高的是谁",
        industries=["白酒"],
        industry_vocabulary=("白酒",),
        disclosure_documents=[],
    )
    assert result["refusal_reason"] == "text_review_not_authorized"
    assert not result["retrieved"] and not result["planner_notes"]
    model = Mock(side_effect=AssertionError("不得调用外部模型"))
    monkeypatch.setattr(answer_review, "get_llm", model)
    result = await answer_review.finalize_answer("问题", "回答[c1]", chunks, "提示")
    assert result["status"] == "insufficient"
    model.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        [{"label": "甲", "unit": "元", "value": 1}],
        "$s2.operands",
        "$s1.companies",
    ],
)
def test_calculation_requires_typed_dependency(value):
    with pytest.raises(ValidationError):
        planner.ExecutionPlanSpec.model_validate(
            {
                "steps": [
                    {"step_id": "s1", "op": "sql_aggregate", "description": "查数"},
                    {
                        "step_id": "s2",
                        "op": "financial_calc",
                        "description": "比较",
                        "depends_on": ["s1"],
                        "params": {"operands": value},
                    },
                ]
            }
        )


async def test_pinned_report_never_dispatches_industry_sql(monkeypatch):
    spy = AsyncMock(return_value=None)
    monkeypatch.setattr(planner, "answer_aggregate", spy)
    plan = planner.ExecutionPlanSpec.model_validate(
        {
            "steps": [
                {"step_id": "s1", "op": "sql_aggregate", "description": "行业排名"},
                {"step_id": "s2", "op": "synthesize", "description": "汇总", "depends_on": ["s1"]},
            ]
        }
    )
    outcome = await planner.execute_plan(
        plan,
        document_id="a" * 64,
        question="2024年白酒行业营业收入最高的是哪家，并分析主要风险",
        industries=["白酒"],
        industry_vocabulary=("白酒",),
        disclosure_documents=[],
    )
    spy.assert_not_awaited()
    assert outcome["refusal_reason"] and not outcome["retrieved"]


async def test_top_five_preserves_every_company_and_real_fallback(monkeypatch):
    question = "2024年白酒行业营业收入前5名的公司，并分析增长原因"
    opts = {"industries": ["白酒"], "disclosure_documents": []}
    plan = await planner.build_execution_plan(question, **opts)
    companies = list("甲乙丙丁戊")
    chunks = [_chunk(company=c, source=c, document_id=None, text=c) for c in companies]
    monkeypatch.setattr(
        planner,
        "answer_aggregate",
        AsyncMock(
            return_value={
                "answer": "收入",
                "retrieved": chunks,
            }
        ),
    )
    active = peak = 0

    async def search(query, *, detail, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        detail["fallback_level"] = "relaxed_year" if query.startswith("戊") else "none"
        return [_chunk(text="相同前缀" * 25 + query[0])]

    monkeypatch.setattr(planner, "hybrid_search", search)
    result = await planner.execute_plan(
        plan, question=question, industry_vocabulary=("白酒",), **opts
    )
    detail = result["retrieval_detail"]
    assert 1 < peak <= 4
    assert detail["per_entity_counts"] == dict.fromkeys(companies, 1)
    assert detail["fallback_level"] == "relaxed_year"
    assert len(result["retrieved"]) == 10
