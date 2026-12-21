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
