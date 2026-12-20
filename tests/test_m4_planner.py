"""Regression and integration tests for M4 lightweight Pydantic DAG Planner."""
from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import main as api_main
from app.core.config import get_settings
from app.rag import graph, llm, planner, store
from app.rag.aggregate import AggregateSpec
from app.rag.planner import (
    ExecutionPlanSpec,
    PlanStepSpec,
    _compare_operands_decimal,
    _metrics_in,
    _planner_prompt,
    build_execution_plan,
    effective_operand_chunk,
    execute_plan,
    should_use_planner,
)

# ---------------------------------------------------------------------------
# 1. Pydantic whitelist DAG schema validation
# ---------------------------------------------------------------------------


def test_plan_schema_accepts_valid_three_step_dag() -> None:
    spec = ExecutionPlanSpec(
        mode="planner",
        steps=[
            PlanStepSpec(step_id="s1", op="sql_aggregate", description="行业排名"),
            PlanStepSpec(
                step_id="s2",
                op="hybrid_retrieve",
                description="检索赢家归因",
                depends_on=["s1"],
                params={"companies": "$s1.companies"},
            ),
            PlanStepSpec(
                step_id="s3",
                op="synthesize",
                description="合并证据并审核",
                depends_on=["s1", "s2"],
            ),
        ],
    )
    assert len(spec.steps) == 3
    assert spec.steps[1].depends_on == ["s1"]


def test_plan_schema_rejects_more_than_three_steps() -> None:
    with pytest.raises(ValidationError):
        ExecutionPlanSpec(
            steps=[
                PlanStepSpec(step_id="s1", op="sql_aggregate", description="a"),
                PlanStepSpec(step_id="s2", op="hybrid_retrieve", description="b"),
                PlanStepSpec(step_id="s3", op="financial_calc", description="c"),
                PlanStepSpec(step_id="s3", op="synthesize", description="d"),
            ]
        )


def test_plan_schema_rejects_disallowed_operator() -> None:
    with pytest.raises(ValidationError):
        ExecutionPlanSpec.model_validate({
            "mode": "planner",
            "steps": [
                {"step_id": "s1", "op": "raw_sql", "description": "SELECT * FROM rag.facts"},
                {"step_id": "s2", "op": "synthesize", "description": "总结", "depends_on": ["s1"]},
            ],
        })


def test_plan_schema_rejects_forward_dependency_and_duplicate_step_id() -> None:
    with pytest.raises(ValidationError, match="unknown/forward"):
        ExecutionPlanSpec(
            steps=[
                PlanStepSpec(step_id="s1", op="sql_aggregate", description="a", depends_on=["s2"]),
                PlanStepSpec(step_id="s2", op="synthesize", description="b"),
            ]
        )
    with pytest.raises(ValidationError, match="duplicate step_id"):
        ExecutionPlanSpec(
            steps=[
                PlanStepSpec(step_id="s1", op="sql_aggregate", description="a"),
                PlanStepSpec(step_id="s1", op="synthesize", description="b"),
            ]
        )


# ---------------------------------------------------------------------------
# 2. Fast Path vs Planner routing gate
# ---------------------------------------------------------------------------


def test_should_use_planner_preserves_zero_llm_fast_path_for_single_intent() -> None:
    assert should_use_planner(
        "食品饮料行业2024年营业收入最高的公司是哪家？",
        industries=["食品饮料"],
        aggregate_spec=AggregateSpec("食品饮料", 2024, "营业收入", "max"),
    ) is False
    assert should_use_planner(
        "星辰科技2024年合并营业收入是多少？",
        disclosure_documents=[{"id": "d1", "company": "星辰科技", "filename": "星辰科技2024年报.html"}],
    ) is False
    # Pure corpus multi-company retrieval (no disclosure docs, no aggregate superlatives)
    assert should_use_planner(
        "对比禾裕食品与景明科技2024年的营业收入和毛利率",
        industries=["食品饮料", "半导体"],
    ) is False


def test_should_use_planner_triggers_for_composite_and_multihop_queries() -> None:
    assert should_use_planner(
        "为什么食品饮料行业2024年营业收入最高的公司业绩领先？",
        industries=["食品饮料"],
        aggregate_spec=AggregateSpec("食品饮料", 2024, "营业收入", "max"),
    ) is True
    assert should_use_planner(
        "新能源行业2024年和2025年营业收入最高的公司分别是哪家？",
        industries=["新能源"],
    ) is True
    assert should_use_planner(
        "对比星辰科技和贵州茅台2024年的营业收入",
        disclosure_documents=[
            {"id": "d1", "company": "星辰科技", "filename": "星辰科技2024年报.html"},
            {"id": "d2", "company": "贵州茅台", "filename": "贵州茅台2024年报.html"},
        ],
    ) is True
    assert should_use_planner(
        "贵州茅台2025年营收是多少，同时总结其行业竞争格局和主要风险？",
        disclosure_documents=[{"id": "d2", "company": "贵州茅台", "filename": "贵州茅台2025年报.html"}],
    ) is True


# ---------------------------------------------------------------------------
# 3. Deterministic Decimal financial_calc & LLM planner fallback
# ---------------------------------------------------------------------------


def test_compare_operands_decimal_same_currency_and_cross_currency() -> None:
    same = _compare_operands_decimal([
        {"label": "甲公司2024年营业收入", "value": "120", "unit": "亿元"},
        {"label": "乙公司2024年营业收入", "value": "5000", "unit": "万元"},
    ])
    assert same["comparable"] is True
    assert "甲公司" in same["summary"]
    assert "119.5亿元" in same["summary"]

    cross = _compare_operands_decimal([
        {"label": "甲公司2024年营业收入", "value": "100", "unit": "万美元"},
        {"label": "乙公司2024年营业收入", "value": "500", "unit": "万元"},
    ])
    assert cross["comparable"] is False
    assert "禁止无汇率" in cross["summary"]


async def test_build_execution_plan_real_mode_parses_fenced_json_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_mode", "real")

    valid_json = (
        "```json\n"
        + json.dumps({
            "mode": "planner",
            "steps": [
                {"step_id": "s1", "op": "sql_aggregate", "description": "查行业龙头", "depends_on": [], "params": {}},
                {
                    "step_id": "s2",
                    "op": "hybrid_retrieve",
                    "description": "检索龙头归因",
                    "depends_on": ["s1"],
                    "params": {"companies": "$s1.companies"},
                },
                {
                    "step_id": "s3",
                    "op": "synthesize",
                    "description": "综合回答",
                    "depends_on": ["s1", "s2"],
                    "params": {},
                },
            ],
        }, ensure_ascii=False)
        + "\n```"
    )
    fake_llm = Mock()
    fake_llm.generate.return_value = valid_json
    monkeypatch.setattr(planner, "get_llm", lambda: fake_llm)

    parsed = await build_execution_plan(
        "为什么食品饮料行业2024年营业收入最高的公司业绩领先？",
        industries=["食品饮料"],
        disclosure_documents=[],
    )
    assert [s.op for s in parsed.steps] == ["sql_aggregate", "hybrid_retrieve", "synthesize"]
    assert fake_llm.generate.call_args.kwargs["response_format"] == {"type": "json_object"}

    # Without disclosure documents, fact_lookup cannot resolve an SQL winner.
    fake_llm.generate.return_value = valid_json.replace("hybrid_retrieve", "fact_lookup")
    followup = await build_execution_plan(
        "2024年新能源行业营业收入最高的公司是哪家？它当年的归母净利润是多少？",
        industries=["新能源"], disclosure_documents=[],
    )
    assert [s.op for s in followup.steps] == ["sql_aggregate", "hybrid_retrieve", "synthesize"]
    assert followup.steps[1].params["companies"] == "$s1.companies"

    # Disallowed op from LLM must fall back cleanly to deterministic whitelist plan
    fake_llm.generate.return_value = json.dumps({
        "mode": "planner",
        "steps": [
            {"step_id": "s1", "op": "python_exec", "description": "hack"},
            {"step_id": "s2", "op": "synthesize", "description": "end", "depends_on": ["s1"]},
        ],
    })
    fallback = await build_execution_plan(
        "为什么食品饮料行业2024年营业收入最高的公司业绩领先？",
        industries=["食品饮料"],
        disclosure_documents=[],
    )
    assert [s.op for s in fallback.steps] == ["sql_aggregate", "hybrid_retrieve", "synthesize"]


# ---------------------------------------------------------------------------
# 4. End-to-end Planner execution, parallel fan-out, API & SSE contract v2.0
# ---------------------------------------------------------------------------


def _parse_sse(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


async def test_execute_plan_parallel_fanout_for_resolved_companies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    concurrent_active = 0
    max_concurrent = 0
    seen_queries: list[str] = []

    async def fake_agg(spec: AggregateSpec, *, as_of_date: Any = None) -> dict[str, Any]:
        return {
            "answer": "2024年半导体行业合并营业收入前2名为第1名 景明科技（150.00亿元）[c1]、第2名 蓝海芯片（120.00亿元）[c2]。",
            "coverage_disclosure": {
                "industry": "半导体",
                "year": 2024,
                "metric": "营业收入",
                "scope": "合并",
                "currency": "CNY",
                "covered_companies": 4,
                "total_companies": 4,
                "coverage_ratio": 1.0,
                "missing_companies": [],
                "has_ties": False,
            },
            "retrieved": [
                {
                    "citation_id": "c1",
                    "source": "2025-半导体-景明科技-2024年报.md",
                    "section_path": "财务摘要",
                    "chunk_index": 0,
                    "score": 1.0,
                    "company": "景明科技",
                    "text": "景明科技2024年营业收入为150.00亿元。",
                    "operand": {"label": "景明科技2024年营业收入", "value": "150.00", "unit": "亿元"},
                },
                {
                    "citation_id": "c2",
                    "source": "2025-半导体-蓝海芯片-2024年报.md",
                    "section_path": "财务摘要",
                    "chunk_index": 0,
                    "score": 1.0,
                    "company": "蓝海芯片",
                    "text": "蓝海芯片2024年营业收入为120.00亿元。",
                    "operand": {"label": "蓝海芯片2024年营业收入", "value": "120.00", "unit": "亿元"},
                },
            ],
        }

    async def fake_search(query: str, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal concurrent_active, max_concurrent
        seen_queries.append(query)
        concurrent_active += 1
        max_concurrent = max(max_concurrent, concurrent_active)
        await asyncio.sleep(0.02)
        concurrent_active -= 1
        comp = "景明科技" if "景明科技" in query else "蓝海芯片"
        return [{
            "citation_id": "c1",
            "source": f"2025-半导体-{comp}-2024年报.md",
            "section_path": "经营讨论",
            "chunk_index": 2,
            "score": 0.91,
            "company": comp,
            "text": f"{comp}2024年车规级芯片出货增长带动毛利率提升至42.50%。",
        }]

    monkeypatch.setattr(planner, "answer_aggregate", fake_agg)
    monkeypatch.setattr(planner, "hybrid_search", fake_search)

    spec = await build_execution_plan(
        "为什么半导体行业2024年营业收入前二的公司业绩领先？",
        industries=["半导体"],
        disclosure_documents=[],
    )
    outcome = await execute_plan(
        spec,
        question="为什么半导体行业2024年营业收入前二的公司业绩领先？",
        industries=["半导体"],
        industry_vocabulary=("半导体", "食品饮料"),
        disclosure_documents=[],
    )
    assert max_concurrent == 2, "Expected asyncio.gather parallel fan-out across $s1.companies"
    assert len(seen_queries) == 2
    assert outcome["plan"]["mode"] == "planner"
    assert [s["status"] for s in outcome["plan"]["steps"]] == ["done", "done", "pending"]
    assert outcome["coverage_disclosure"]["covered_companies"] == 4
    assert [c["citation_id"] for c in outcome["retrieved"]] == ["c1", "c2", "c3", "c4"]


def test_planner_sse_and_sync_api_contract_v2_and_zero_leak_on_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_main, "schedule_query_trace", lambda **_: None)
    monkeypatch.setattr(store, "industry_names", AsyncMock(return_value=("食品饮料", "半导体")))
    monkeypatch.setattr(
        "app.rag.documents.catalog.select_documents",
        AsyncMock(return_value=[]),
    )

    async def fake_agg(spec: AggregateSpec, *, as_of_date: Any = None) -> dict[str, Any]:
        return {
            "answer": "2024年食品饮料行业合并营业收入最高为禾裕食品（180.50亿元）[c1]。",
            "coverage_disclosure": {
                "industry": "食品饮料",
                "year": 2024,
                "metric": "营业收入",
                "scope": "合并",
                "currency": "CNY",
                "covered_companies": 5,
                "total_companies": 5,
                "coverage_ratio": 1.0,
                "missing_companies": [],
                "has_ties": False,
            },
            "retrieved": [{
                "citation_id": "c1",
                "source": "2025-食品饮料-禾裕食品-2024年报.md",
                "section_path": "财务摘要",
                "chunk_index": 0,
                "score": 1.0,
                "company": "禾裕食品",
                "text": "禾裕食品2024年营业收入为180.50亿元。",
                "operand": {"label": "禾裕食品2024年营业收入", "value": "180.50", "unit": "亿元"},
            }],
        }

    async def fake_search(query: str, **kwargs: Any) -> list[dict[str, Any]]:
        return [{
            "citation_id": "c1",
            "source": "2025-食品饮料-禾裕食品-2024年报.md",
            "section_path": "管理层讨论",
            "chunk_index": 3,
            "score": 0.92,
            "company": "禾裕食品",
            "text": "禾裕食品2024年高端渠道放量带动营收180.50亿元。",
        }]

    monkeypatch.setattr(planner, "answer_aggregate", fake_agg)
    monkeypatch.setattr(planner, "hybrid_search", fake_search)

    api_main.app.dependency_overrides[api_main.require_api_key] = lambda: "test-key"
    try:
        client = TestClient(api_main.app)

        # 1. Successful multi-hop planner run via /ask/sync and /ask SSE
        question = "为什么食品饮料行业2024年营业收入最高的公司业绩领先？"
        sync_resp = client.post("/ask/sync", json={"question": question})
        assert sync_resp.status_code == 200
        body = sync_resp.json()
        assert body["status"] == "done"
        assert body["route"] == "planner"
        assert body["plan"]["mode"] == "planner"
        assert [s["op"] for s in body["plan"]["steps"]] == [
            "sql_aggregate", "hybrid_retrieve", "synthesize",
        ]
        assert all(s["status"] == "done" for s in body["plan"]["steps"])
        assert body["coverage_disclosure"]["covered_companies"] == 5
        assert body["verdicts"]

        sse_resp = client.post("/ask", json={"question": question})
        assert sse_resp.status_code == 200
        events = _parse_sse(sse_resp.text)
        node_names = [e["node"] for e in events if e["event"] == "node"]
        assert "understand_query" in node_names
        assert "plan" in node_names
        assert "generate" in node_names
        assert "review_answer" in node_names
        terminal = events[-1]
        assert terminal["event"] == "answer"
        assert terminal["route"] == "planner"
        assert terminal["plan"]["steps"][-1]["status"] == "done"
        assert terminal["coverage_disclosure"]["covered_companies"] == 5

        # 2. Hallucination trigger on Planner path MUST be blocked by Reviewer with zero draft leak
        halluc_q = "为什么食品饮料行业2024年营业收入最高的公司未来三年预测领先？"
        refuse_resp = client.post("/ask", json={"question": halluc_q})
        assert refuse_resp.status_code == 200
        refuse_events = _parse_sse(refuse_resp.text)
        refuse_terminal = refuse_events[-1]
        assert refuse_terminal["event"] == "refuse"
        assert refuse_terminal["route"] == "planner"
        assert refuse_terminal["plan"]["mode"] == "planner"
        assert refuse_terminal["plan"]["steps"][-1]["status"] == "failed"
        assert "现有证据无法核实" in refuse_terminal["answer"]
        assert "999.99" not in refuse_resp.text
        assert refuse_terminal["verdicts"]
        assert all("999.99" not in v.get("claim", "") for v in refuse_terminal["verdicts"])
    finally:
        api_main.app.dependency_overrides.pop(api_main.require_api_key, None)


async def test_planner_empty_evidence_short_circuits_before_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "industry_names", AsyncMock(return_value=("新能源",)))
    monkeypatch.setattr("app.rag.documents.catalog.select_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(planner, "answer_aggregate", AsyncMock(return_value=None))
    monkeypatch.setattr(planner, "hybrid_search", AsyncMock(return_value=[]))

    before_calls = llm.get_llm().calls  # type: ignore[attr-defined]
    res = await graph.ask("新能源行业2024年和2025年营业收入最高的公司分别是哪家？")
    after_calls = llm.get_llm().calls  # type: ignore[attr-defined]

    assert after_calls == before_calls, "Empty planner evidence must not invoke LLM"
    assert res["status"] == "insufficient"
    assert res["refusal_reason"] == "retrieval_empty"
    assert res["failure_class"] == "evidence_gap"
    assert res["plan"]["steps"][-1]["status"] == "skipped"


async def test_planner_multi_company_disclosure_compare_populates_coverage_and_decimal_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = [
        {"id": "d1", "company": "晶云测试", "filename": "晶云测试2024年报.html", "metadata": {}},
        {"id": "d2", "company": "光浦测试", "filename": "光浦测试2024年报.html", "metadata": {}},
    ]
    monkeypatch.setattr(store, "industry_names", AsyncMock(return_value=("陶瓷", "航空")))
    monkeypatch.setattr("app.rag.documents.catalog.select_documents", AsyncMock(return_value=docs))

    async def fake_compare_agg(spec: AggregateSpec, *, as_of_date: Any = None) -> dict[str, Any]:
        assert spec.direction == "compare"
        assert set(spec.companies) == {"晶云测试", "光浦测试"}
        return {
            "answer": "2024年指定公司合并营业收入分别为晶云测试（105亿元）[c1]、光浦测试（115亿元）[c2]。",
            "coverage_disclosure": {
                "industry": "指定公司",
                "year": 2024,
                "metric": "营业收入",
                "scope": "合并",
                "currency": "CNY",
                "covered_companies": 2,
                "total_companies": 2,
                "coverage_ratio": 1.0,
                "missing_companies": [],
                "has_ties": False,
            },
            "retrieved": [
                {
                    "citation_id": "c1",
                    "source": "晶云测试2024年报.html",
                    "section_path": "合并利润表",
                    "chunk_index": 0,
                    "score": 1.0,
                    "company": "晶云测试",
                    "text": "晶云测试 合并 2024年 营业收入：105亿元",
                    "operand": {"label": "晶云测试2024年营业收入", "value": "105", "unit": "亿元"},
                },
                {
                    "citation_id": "c2",
                    "source": "光浦测试2024年报.html",
                    "section_path": "合并利润表",
                    "chunk_index": 0,
                    "score": 1.0,
                    "company": "光浦测试",
                    "text": "光浦测试 合并 2024年 营业收入：115亿元",
                    "operand": {"label": "光浦测试2024年营业收入", "value": "115", "unit": "亿元"},
                },
            ],
        }

    monkeypatch.setattr(planner, "answer_aggregate", fake_compare_agg)

    res = await graph.ask("对比晶云测试与光浦测试在2024年的营业收入")
    assert res["status"] == "done"
    assert res["coverage_disclosure"]["covered_companies"] == 2
    assert [s["op"] for s in res["plan"]["steps"]] == ["sql_aggregate", "financial_calc", "synthesize"]
    assert any("10亿元" in note for note in res.get("planner_notes") or [])


def test_effective_operand_chunk_conflicts_and_parser_generalizations() -> None:
    from app.rag.documents.legends import unit_in_legend
    from app.rag.documents.tables import _statement_period

    chosen = effective_operand_chunk([
        {
            "document_id": "d1",
            "is_restated": False,
            "filing_date": "2025-04-15",
            "operand": {"label": "2024年营业收入", "value": "48.2", "unit": "亿元"},
        },
        {
            "document_id": "d2",
            "is_restated": True,
            "filing_date": "2025-05-12",
            "operand": {"label": "2024年营业收入（重述）", "value": "46.85", "unit": "亿元"},
        },
    ])
    assert chosen is not None and chosen["operand"]["value"] == "46.85"

    # Equal-rank un-superseded original conflict must fail closed (None)
    assert effective_operand_chunk([
        {
            "document_id": "d1",
            "is_restated": False,
            "filing_date": "2025-04-15",
            "operand": {"label": "2024年营业收入", "value": "48.2", "unit": "亿元"},
        },
        {
            "document_id": "d2",
            "is_restated": False,
            "filing_date": "2025-04-16",
            "operand": {"label": "2024年营业收入", "value": "50.0", "unit": "亿元"},
        },
    ]) is None

    # Date-inverted restatement (older than original) must fail closed (None)
    assert effective_operand_chunk([
        {
            "document_id": "d1",
            "is_restated": False,
            "filing_date": "2025-04-15",
            "operand": {"label": "2024年营业收入", "value": "48.2", "unit": "亿元"},
        },
        {
            "document_id": "d2",
            "is_restated": True,
            "filing_date": "2025-03-01",
            "operand": {"label": "2024年营业收入（重述）", "value": "46.85", "unit": "亿元"},
        },
    ]) is None

    assert unit_in_legend("Unit: CNY 100 million") == "亿元"
    assert _statement_period("Fiscal Year Ended June 30, 2024") == ("year", "6月30日")


async def test_planner_remaps_note_citations_and_orders_metrics_by_appearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Appearance order: 营业收入 appears before 归母净利润 -> s1 must rank by 营业收入
    q_order = "食品饮料行业2024年营收最高的公司其归母净利润是多少？"
    assert _metrics_in(q_order) == ["营业收入", "归母净利润"]
    plan_order = await build_execution_plan(q_order, industries=["食品饮料"], disclosure_documents=[])
    assert plan_order.steps[0].params["metrics"] == ["营业收入"]

    # Real-LLM prompt documents params schema and rejects mode='fast_path'
    prompt_text = _planner_prompt(q_order, ["食品饮料"], [])
    for key in ("$s1.companies", "$s1.operands", "fanout", "cross_stack"):
        assert key in prompt_text
    with pytest.raises(ValidationError):
        ExecutionPlanSpec.model_validate({
            "mode": "fast_path",
            "steps": [{"step_id": "s1", "op": "synthesize", "description": "bad"}],
        })

    # Multi-year fanout: each sub-call emits [c1], must remap cleanly to [c1] and [c2]
    async def fake_fanout_agg(spec: AggregateSpec, *, as_of_date: Any = None) -> dict[str, Any]:
        company = "甲新能" if spec.year == 2024 else "乙新能"
        val = "100亿元" if spec.year == 2024 else "120亿元"
        return {
            "answer": f"{spec.year}年新能源行业营业收入最高为{company}（{val}）[c1]。",
            "retrieved": [{
                "citation_id": "c1",
                "source": f"{spec.year}-{company}.md",
                "section_path": "财务摘要",
                "chunk_index": 0,
                "score": 1.0,
                "company": company,
                "text": f"{company}{spec.year}年营业收入{val}。",
            }],
        }

    monkeypatch.setattr(planner, "answer_aggregate", fake_fanout_agg)
    plan_fan = await build_execution_plan(
        "新能源行业2024年和2025年营业收入最高的公司分别是哪家？",
        industries=["新能源"],
        disclosure_documents=[],
    )
    out = await execute_plan(
        plan_fan,
        question="新能源行业2024年和2025年营业收入最高的公司分别是哪家？",
        industries=["新能源"],
        industry_vocabulary=("新能源",),
        disclosure_documents=[],
    )
    assert [c["citation_id"] for c in out["retrieved"]] == ["c1", "c2"]
    assert "[c1]" in out["planner_notes"][0]
    assert "[c2]" in out["planner_notes"][1] and "[c1]" not in out["planner_notes"][1]


async def test_planner_failed_upstream_blocks_unfiltered_retrieve_and_cross_currency_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Upstream sql_aggregate fails with low coverage -> s2 MUST skip (never run unfiltered search)
    monkeypatch.setattr(store, "industry_names", AsyncMock(return_value=("食品饮料",)))
    monkeypatch.setattr("app.rag.documents.catalog.select_documents", AsyncMock(return_value=[]))

    low_cov = {
        "coverage_disclosure": {
            "industry": "食品饮料", "year": 2024, "metric": "营业收入",
            "covered_companies": 1, "total_companies": 5, "coverage_ratio": 0.2,
            "missing_companies": ["B", "C", "D", "E"], "has_ties": False,
        },
        "evidence_gap": "可比数据覆盖率过低（1/5，20.0%），低于 50%，无法可靠计算。",
        "answer": "可比数据覆盖率过低（1/5，20.0%），低于 50%，无法可靠计算。",
        "refusal_reason": "aggregate_low_coverage",
        "retrieved": [],
    }
    search_spy = AsyncMock(return_value=[{"citation_id": "c1", "source": "x", "text": "leak"}])
    monkeypatch.setattr(planner, "answer_aggregate", AsyncMock(return_value=low_cov))
    monkeypatch.setattr(planner, "hybrid_search", search_spy)

    before_calls = llm.get_llm().calls  # type: ignore[attr-defined]
    res_cov = await graph.ask("为什么食品饮料行业2024年营业收入最高的公司业绩领先？")
    assert search_spy.call_count == 0, "Failed s1 must NOT trigger unfiltered s2 hybrid_search"
    assert llm.get_llm().calls == before_calls  # type: ignore[attr-defined]
    assert res_cov["status"] == "insufficient"
    assert res_cov["refusal_reason"] == "aggregate_low_coverage"
    assert [s["status"] for s in res_cov["plan"]["steps"]] == ["failed", "skipped", "skipped"]

    # 2. Cross-currency financial_calc fails closed with 0 LLM calls; insufficient lookup ignored
    docs = [
        {"id": "d1", "company": "美企甲", "filename": "美企甲2024年报.html", "metadata": {}},
        {"id": "d2", "company": "中企乙", "filename": "中企乙2024年报.html", "metadata": {}},
    ]
    monkeypatch.setattr("app.rag.documents.catalog.select_documents", AsyncMock(return_value=docs))

    async def fake_disclosure(q: str, comp_docs: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
        comp = comp_docs[0]["company"]
        unit = "百万美元" if comp == "美企甲" else "亿元"
        return {
            "status": "done",
            "answer": f"2024年合并营业收入为 100{unit} [c1]。",
            "retrieved": [{
                "citation_id": "c1", "source": comp_docs[0]["filename"],
                "section_path": "合并利润表", "chunk_index": 0, "score": 1.0,
                "company": comp, "text": f"{comp} 2024年 营业收入：100{unit}",
                "operand": {"label": "2024年营业收入", "value": "100", "unit": unit},
            }],
        }

    monkeypatch.setattr(planner, "answer_disclosure", fake_disclosure)
    monkeypatch.setattr(planner, "answer_aggregate", AsyncMock(return_value=None))
    monkeypatch.setattr(planner, "hybrid_search", AsyncMock(return_value=[]))

    before_calls = llm.get_llm().calls  # type: ignore[attr-defined]
    plan_fx = ExecutionPlanSpec(
        mode="planner",
        steps=[
            PlanStepSpec(
                step_id="s1", op="fact_lookup", description="查两家",
                params={"companies": ["美企甲", "中企乙"], "question": "2024年营业收入是多少？"},
            ),
            PlanStepSpec(
                step_id="s2", op="financial_calc", description="对比",
                depends_on=["s1"], params={"operands": "$s1.operands"},
            ),
            PlanStepSpec(
                step_id="s3", op="synthesize", description="总结", depends_on=["s1", "s2"],
            ),
        ],
    )
    monkeypatch.setattr(planner, "build_execution_plan", AsyncMock(return_value=plan_fx))
    monkeypatch.setattr(graph, "build_execution_plan", AsyncMock(return_value=plan_fx))
    res_fx = await graph.ask("对比美企甲和中企乙2024年的营业收入")
    assert llm.get_llm().calls == before_calls  # type: ignore[attr-defined]
    assert res_fx["status"] == "insufficient"
    assert res_fx["refusal_reason"] == "cross_currency_incomparable"
    assert res_fx["failure_class"] == "unanswerable"
    assert [s["status"] for s in res_fx["plan"]["steps"]] == ["done", "failed", "skipped"]


    # 3. fact_lookup honors step.params['question'] and ignores insufficient responses
    seen_lookup_q: list[str] = []

    async def fake_insufficient_lookup(
        q: str, comp_docs: list[dict[str, Any]], **_: Any,
    ) -> dict[str, Any]:
        seen_lookup_q.append(q)
        return {
            "status": "insufficient",
            "answer": "仅发现预测值，缺少实际披露。",
            "retrieved": [{
                "citation_id": "c1", "source": comp_docs[0]["filename"],
                "section_path": "合并利润表", "chunk_index": 0, "score": 1.0,
                "company": comp_docs[0]["company"], "text": "预计营收900亿元",
                "operand": {"label": "2025年预计营业收入", "value": "900", "unit": "亿元"},
            }],
        }

    monkeypatch.setattr(planner, "answer_disclosure", fake_insufficient_lookup)
    plan_insuff = ExecutionPlanSpec(
        mode="planner",
        steps=[
            PlanStepSpec(
                step_id="s1", op="fact_lookup", description="查实际值",
                params={"companies": ["美企甲"], "question": "美企甲2025年实际营业收入是多少？"},
            ),
            PlanStepSpec(step_id="s2", op="synthesize", description="总结", depends_on=["s1"]),
        ],
    )
    out_insuff = await execute_plan(
        plan_insuff,
        question="原始问题",
        industries=[],
        industry_vocabulary=("食品饮料",),
        disclosure_documents=docs[:1],
    )
    assert seen_lookup_q == ["美企甲2025年实际营业收入是多少？"]
    assert out_insuff["retrieved"] == []
    assert out_insuff["plan"]["steps"][0]["status"] == "failed"


async def test_bilingual_alias_single_row_fy_extract_values_and_mock_llm_newlines() -> None:
    from app.rag.documents.query import answer_disclosure
    from app.rag.verify import verify_answer
    from evaluation.harness import InMemoryDisclosureCatalog

    cat = InMemoryDisclosureCatalog()
    html = (
        b"<html><body>"
        b"<h2>NorthStar Consolidated Statements of Operations ($ in millions)</h2>"
        b"<table><tr><th>Item</th><th>Fiscal Year Ended June 30, 2024</th></tr>"
        b"<tr><td>Revenue</td><td>510</td></tr></table>"
        b"</body></html>"
    )
    cat.import_bytes(
        "NorthStar_FY2024.html",
        html,
        {"company": "NorthStar", "report_date": "2024-08-20", "filing_date": "2024-08-20"},
    )
    with cat.patch_disclosure_query():
        ans = await answer_disclosure(
            "NorthStar 2024年合并营业收入是多少？",
            cat.select_documents("NorthStar"),
        )
    assert ans["status"] == "done"
    assert "510百万美元" in ans["answer"]
    assert "截至6月30日" in ans["answer"]

    # MockLLM newline separation ensures multiple periodless fact chunks pass verify_answer()
    prompt = (
        "问题：对比甲乙公司2024年营收\n\n"
        "证据（回答必须引用编号）：\n"
        "[c1] 甲2024年报.html / 合并利润表\n"
        "甲公司 合并 2024年 营业收入：105亿元\n\n"
        "[c2] 乙2024年报.html / 合并利润表\n"
        "乙公司 合并 2024年 营业收入：115亿元\n"
    )
    generated = llm.MockLLM().generate(prompt)
    assert "\n1. " in generated and "\n2. " in generated
    ok, _, _ = verify_answer(
        generated,
        [
            {"citation_id": "c1", "text": "甲公司 合并 2024年 营业收入：105亿元"},
            {"citation_id": "c2", "text": "乙公司 合并 2024年 营业收入：115亿元"},
        ],
    )
    assert ok is True


