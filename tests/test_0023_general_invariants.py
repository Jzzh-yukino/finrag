"""SPEC 0023 — language-independent review and structured lookup guards."""

import json
from unittest.mock import Mock

import pytest

from app.rag import llm
from app.rag.answer_review import finalize_answer
from app.rag.documents.query import answer_disclosure
from evaluation.harness import InMemoryDisclosureCatalog


@pytest.mark.parametrize("draft", ["这笔金额仍是未知数", "No determination is possible"])
async def test_declined_stance_overrides_complete_review(
    monkeypatch: pytest.MonkeyPatch, draft: str
) -> None:
    review = {
        "answer_stance": "declined_missing_evidence",
        "coverage": "complete",
        "checks": [{"id": 1, "decision": "supported", "citations": ["c1"], "reason": "ok"}],
        "answers": [{"id": 1, "citations": ["c1"]}],
    }
    monkeypatch.setattr(llm.get_llm(), "generate", Mock(return_value=json.dumps(review)))
    evidence = [{"citation_id": "c1", "text": draft, "source": "report", "section_path": ""}]
    result = await finalize_answer("能否给出金额？", draft + "[c1]。", evidence, "")
    assert result["status"] == "insufficient"
    assert result["failure_class"] == "evidence_gap"
    detail = result["trace"][0]["detail"]
    assert detail["coverage"] == "partial"
    assert detail["answer_stance"] == "declined_missing_evidence"


@pytest.mark.parametrize("authorized", [False, True])
@pytest.mark.parametrize(
    "question",
    [
        "2024年总资产与总负债的净差值",
        "2024 excess of revenue over cost",
        "2024和2023年总资产分别是多少？",
    ],
)
async def test_ambiguous_targets_follow_document_permission(
    question: str, authorized: bool
) -> None:
    cat = _catalog(authorized)
    with cat.patch_disclosure_query():
        result = await answer_disclosure(question, cat.documents)
    assert result["status"] == "insufficient"
    assert result["evidence_gap"] == "问句包含多个指标或期间但运算关系不明确"
    assert result["fallback_eligible"] is authorized
    assert result["fallback_block_reason"] == ("" if authorized else "unauthorized")


def _catalog(authorized: bool) -> InMemoryDisclosureCatalog:
    cat = InMemoryDisclosureCatalog()
    rows = "".join(
        f"<tr><td>{name}</td><td>100</td></tr>"
        for name in (
            "总资产",
            "总负债",
            "Revenue",
            "Cost",
            "净利润",
            "归属于母公司股东的净利润",
        )
    )
    cat.import_bytes(
        "statement.html",
        (
            "<h1>合并利润表</h1><p>单位：元</p><table><tr><th>项目</th><th>2024年度</th></tr>"
            + rows
            + "</table>"
        ).encode(),
        {"external_text_review": authorized, "company": "甲公司", "report_year": 2024},
    )
    return cat


async def test_single_fiscal_label_and_qualified_metric() -> None:
    cat = _catalog(False)
    with cat.patch_disclosure_query():
        result = await answer_disclosure("2023/24归属于母公司股东的净利润", cat.documents)
    assert result["status"] == "done"


@pytest.mark.parametrize("stance", [None, 1, "unknown", False])
async def test_review_stance_nullable_but_strict(
    monkeypatch: pytest.MonkeyPatch, stance: object
) -> None:
    review = {
        "answer_stance": stance,
        "coverage": "complete",
        "checks": [{"id": 1, "decision": "supported", "citations": ["c1"], "reason": "ok"}],
        "answers": [{"id": 1, "citations": ["c1"]}],
    }
    monkeypatch.setattr(llm.get_llm(), "generate", Mock(return_value=json.dumps(review)))
    evidence = [{"citation_id": "c1", "text": "营业收入100元", "source": "report"}]
    result = await finalize_answer("收入是多少？", "营业收入100元[c1]。", evidence, "")
    if stance is None:
        assert result["status"] == "done"
        assert result["trace"][0]["detail"]["answer_stance"] == "answered"
    else:
        assert result["review_unavailable_reason"] == "review_schema_error"


async def test_contradicted_table_row_cannot_be_published(monkeypatch: pytest.MonkeyPatch) -> None:
    def reviewer(prompt: str, **kwargs: object) -> str:
        assert "归母" in prompt and "非控制性权益" in prompt and "相邻行" in prompt
        return json.dumps(
            {
                "coverage": "none",
                "failure_class": "evidence_gap",
                "checks": [
                    {"id": 1, "decision": "contradicted", "citations": ["c1"], "reason": "归属不符"}
                ],
            }
        )

    monkeypatch.setattr(llm.get_llm(), "generate", reviewer)
    evidence = [
        {
            "citation_id": "c1",
            "kind": "table",
            "source": "report",
            "text": "Net loss 100元\nNet loss attributable to parent 90元",
        }
    ]
    result = await finalize_answer("归母亏损？", "归母亏损100元[c1]。", evidence, "")
    assert result["status"] == "insufficient"
    assert result["trace"][0]["detail"]["issue_count"] == 1
    assert "100元" not in result["answer"]


async def test_absent_second_metric_and_independent_short_metric_refuse() -> None:
    single_cat = InMemoryDisclosureCatalog()
    single_cat.import_bytes(
        "partial.html",
        (
            "<h1>合并资产负债表</h1><p>单位：元</p>"
            "<table><tr><th>项目</th><th>2024年度</th></tr>"
            "<tr><td>总资产</td><td>100</td></tr>"
            "<tr><td>Revenue</td><td>100</td></tr></table>"
        ).encode(),
        {"external_text_review": True, "company": "甲公司", "report_year": 2024},
    )
    with single_cat.patch_disclosure_query():
        for question in ("2024年总资产与总负债的净差值？", "2024 excess of revenue over cost"):
            res = await answer_disclosure(question, single_cat.documents)
            assert res["status"] == "insufficient"
            assert res["evidence_gap"] == "问句包含多个指标或期间但运算关系不明确"

    both_cat = _catalog(True)
    with both_cat.patch_disclosure_query():
        res = await answer_disclosure(
            "2024年净利润与归属于母公司股东的净利润分别是多少？", both_cat.documents
        )
        assert res["status"] == "insufficient"
        assert res["evidence_gap"] == "问句包含多个指标或期间但运算关系不明确"


async def test_multi_target_preserves_fail_closed_blocks_and_single_cutoff() -> None:
    cat = _catalog(True)
    with cat.patch_disclosure_query():
        forecast = await answer_disclosure("请预测2026年总资产和总负债是多少？", cat.documents)
        assert forecast["status"] == "insufficient"
        assert forecast["fallback_eligible"] is False
        assert forecast["fallback_block_reason"] == "self_forecast"

        future = await answer_disclosure("2030和2031年实际总资产是多少？", cat.documents)
        assert future["status"] == "insufficient"
        assert future["fallback_eligible"] is False
        assert future["fallback_block_reason"] == "future_period_out_of_range"

        cutoff = await answer_disclosure("2024财年（截至2025年3月31日）总资产是多少？", cat.documents)
        assert cutoff["status"] == "done" and "100" in cutoff["answer"]

    single_entity = InMemoryDisclosureCatalog()
    single_entity.import_bytes(
        "agency.html",
        (
            b"<p>As a public sector body, the agency prepares single-entity financial statements.</p>"
            b"<p>All amounts are in Australian dollars.</p>"
            b"<h2>Balance Sheet</h2><p>($ thousand)</p>"
            b"<table><tr><th>Item</th><th>2024</th></tr>"
            b"<tr><td>Total Assets</td><td>100</td></tr>"
            b"<tr><td>Total Liabilities</td><td>40</td></tr></table>"
        ),
        {"external_text_review": True, "company": "乙机构", "report_year": 2024},
    )
    with single_entity.patch_disclosure_query():
        mismatch = await answer_disclosure("2024年合并总资产和总负债是多少？", single_entity.documents)
        assert mismatch["status"] == "insufficient"
        assert mismatch["fallback_eligible"] is False
        assert mismatch["fallback_block_reason"] == "scope_mismatch"


async def test_answer_stance_is_none_when_review_did_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = await finalize_answer("营收？", "草稿", [], "")
    assert empty["trace"][0]["detail"]["answer_stance"] is None

    declined = await finalize_answer("营收？", "   ", [{"citation_id": "c1", "text": "x"}], "")
    assert declined["trace"][0]["detail"]["answer_stance"] is None

    monkeypatch.setattr(llm.get_llm(), "generate", Mock(side_effect=TimeoutError()))
    unavail = await finalize_answer(
        "营收？", "营收100元[c1]。", [{"citation_id": "c1", "text": "营收100元"}], ""
    )
    assert unavail["refusal_reason"] == "answer_review_unavailable"
    assert unavail["trace"][0]["detail"]["answer_stance"] is None


async def test_difference_phrase_and_rollforward_year_end_label_invariants() -> None:
    """'之差' never silently answers one metric; a '年末' rollforward row never blocks single-metric lookup."""
    cat = InMemoryDisclosureCatalog()
    cat.import_bytes(
        "balance.html",
        (
            "<h1>合并资产负债表</h1><p>单位：人民币千元</p>"
            "<table><tr><th>项目</th><th>2024年度</th></tr>"
            "<tr><td>年末</td><td>12</td></tr>"
            "<tr><td>存货</td><td>345</td></tr>"
            "<tr><td>总资产</td><td>1000</td></tr></table>"
        ).encode(),
        {"external_text_review": False, "company": "丙公司", "report_year": 2024},
    )
    with cat.patch_disclosure_query():
        # A generic rollforward row labeled "年末" must not collide with "2024年末" as a 2nd metric.
        inv = await answer_disclosure("丙公司2024年末的存货为多少？", cat.documents)
        assert inv["status"] == "done" and "345" in inv["answer"]

        # "总资产与负债之差" with missing second operand must refuse, never return only Total Assets.
        diff = await answer_disclosure("丙公司2024年总资产与负债之差是多少？", cat.documents)
        assert diff["status"] == "insufficient"
        assert "1000" not in diff["answer"] or "缺少" in diff["answer"]

        # Non-operation multi-metric with bare "负债" also refuses instead of returning only Total Assets.
        both = await answer_disclosure("丙公司2024年总资产和负债分别是多少？", cat.documents)
        assert both["status"] == "insufficient"
        assert both["evidence_gap"] == "问句包含多个指标或期间但运算关系不明确"
