import json

import pytest

from app.eval.answer_review import evaluate_review
from app.rag.answer_review import finalize_answer
from app.rag.llm import get_llm


def _evidence(cid, text):
    return {"citation_id": cid, "text": text, "source": "年报", "section_path": "利润表"}


def _mock_llm(monkeypatch, decisions, *, revision=""):
    replies = iter(decisions)

    def generate(prompt, **kwargs):
        if not kwargs.get("review"):
            assert "修订反馈" in prompt
            return revision
        coverage, answers, checks = next(replies)
        payload = json.loads(prompt.split("\n", 1)[1])
        assert len(payload["statements"]) == len(checks)
        return json.dumps({
            "coverage": coverage,
            "answers": [{"id": i, "citations": cites} for i, cites in answers],
            "checks": [
                {"id": i, "decision": status, "citations": cites, "reason": "证据核对"}
                for i, (status, cites) in enumerate(checks, 1)
            ],
        })

    monkeypatch.setattr(get_llm(), "generate", generate)


async def test_review_inherits_paragraph_citation_and_ignores_editorial_notes(monkeypatch):
    chunks = [_evidence("c1", "净营业收入｜47061 百万美元｜45754 百万美元")]
    _mock_llm(monkeypatch, [
        ("complete", [(2, ["c1"])], [
            ("supported", []), ("supported", ["c1"]), ("supported", ["c1"]),
            ("non_claim", ["c1"]), ("supported", []),
        ]),
    ])
    result = await finalize_answer(
        "净营业收入差额多少百万美元？给出用的两个数。",
        "先复述口径：你问的是FY2024。差额为1307百万美元。"
        "本期净营业收入47061百万美元；上期净营业收入45754百万美元。[c1]\n"
        "草稿中的语句应删除[c1]。以上无缺项。",
        chunks, "",
    )
    assert result["status"] == "done"
    assert "差额为1307百万美元[c1]" in result["answer"]
    assert "上期净营业收入45754百万美元" in result["answer"]
    assert "草稿" not in result["answer"] and "无缺项" not in result["answer"]


@pytest.mark.parametrize(("draft", "decision"), [
    ("营业收入100亿元。", "supported"),
    ("营业收入999亿元[c1]。", "non_claim"),
    ("营业收入999亿元。", "non_claim"),
    ("营业收入999亿元。净利润10亿元[c1]。", "supported"),
])
async def test_reviewer_cannot_publish_invented_citations_or_hide_unverified_amounts(
    monkeypatch, draft, decision,
):
    chunks = [_evidence("c1", "营业收入100亿元，净利润10亿元")]
    checks = [(decision, ["c1"])] * (2 if "净利润" in draft else 1)
    _mock_llm(monkeypatch, [("complete", [(1, ["c1"])], checks)])
    result = await finalize_answer("营业收入是多少？", draft, chunks, "")
    assert result["status"] == "insufficient"
    assert "营业收入" not in result["answer"]


@pytest.mark.parametrize("refusal", ["证据缺失", "未披露", "无法核实", "无法给出"])
async def test_complete_review_cannot_count_refusal_as_target_delivery(monkeypatch, refusal):
    chunks = [_evidence("c1", "总资产120亿元。")]
    _mock_llm(monkeypatch, [
        ("complete", [(2, ["c1"])], [("supported", ["c1"])] * 2),
    ])
    reply = await finalize_answer(
        "AI支出直接导致的总资产变化是多少？",
        f"总资产为120亿元[c1]。AI支出的直接影响{refusal}[c1]。", chunks, "",
    )
    assert reply["refusal_reason"] == "answer_review_insufficient"
    assert "120亿元" in reply["answer"]


async def test_qualitative_target_with_separate_missing_breakdown_is_complete(monkeypatch):
    chunks = [_evidence("c1", "汽车销售收入下降主要因车辆平均销售价格降低。")]
    _mock_llm(monkeypatch, [
        ("complete", [(1, ["c1"])], [("supported", ["c1"])] * 2),
    ])
    reply = await finalize_answer(
        "汽车销售收入下降的主要价格因素是什么？",
        "主要价格因素是车辆平均销售价格降低[c1]。具体金额未披露[c1]。", chunks, "",
    )
    assert reply["status"] == "done"


async def test_integral_citation_ids_are_normalized_before_checking_actual_tags(monkeypatch):
    chunks = [_evidence("c1", "主要价格因素是车辆平均销售价格降低。")]
    _mock_llm(monkeypatch, [("complete", [(1, [1])], [("supported", [1])])])
    reply = await finalize_answer(
        "主要价格因素是什么？", "主要价格因素是车辆平均销售价格降低[c1]。", chunks, "",
    )
    assert reply["status"] == "done"


async def test_unsupported_accounting_qualifier_cannot_survive_revision(monkeypatch):
    chunks = [_evidence("c1", "合并净利润7153百万美元\n归属于普通股股东的净利润7091百万美元")]
    _mock_llm(monkeypatch, [
        ("complete", [(1, ["c1"]), (2, ["c1"])], [("supported", ["c1"])] * 2),
        ("complete", [(1, ["c1"]), (2, ["c1"])], [("supported", ["c1"])] * 2),
    ], revision="合并净利润7153百万美元[c1]。归属于普通股股东的净利润7091百万美元[c1]。")
    result = await finalize_answer(
        "合并净利润和归属于普通股股东的净利润分别是多少？",
        "合并净利润（包含少数股东权益等）7153百万美元[c1]。"
        "归属于普通股股东的净利润7091百万美元[c1]。",
        chunks, "",
    )
    assert result["status"] == "done"
    assert result["retry_count"] == 1
    assert "少数股东权益" not in result["answer"]


@pytest.mark.parametrize("coverage", ["complete", "partial"])
async def test_revision_drops_superseded_text_and_keeps_partial_independent_fact(
    monkeypatch, coverage,
):
    chunks = [_evidence("c1", "营业收入100亿元净利润10亿元"),
              _evidence("c2", "营业收入100亿元")]
    _mock_llm(monkeypatch, [
        ("partial", [], [
            ("supported", ["c1", "c2"]), ("supported", ["c1"]), ("missing", ["c1"]),
        ]),
        (coverage, [(1, ["c1", "c2"])], [("supported", ["c1", "c2"])]),
    ], revision="营业收入为100亿元 [c2][c1]！")
    result = await finalize_answer(
        "营业收入是多少？",
        "营业收入为 100 亿元[c1][c2]。净利润10亿元[c1]。涨价导致业绩增长[c1]。",
        chunks, "",
    )
    assert result["answer"].count("营业收入") == 1
    assert ("净利润" in result["answer"]) is (coverage == "partial")


async def test_review_eval_counts_wrong_draft_and_service_failure_separately():
    evidence = [{"citation_id": "c1", "text": "营业收入为120万元。", "source": "年报",
                 "section_path": "利润表"}]
    common = {"question": "为什么营收下降？", "evidence": evidence,
              "draft": "报告将营收下降归因于销量。[c1]", "draft_correct": False,
              "accepted_answers": [], "expected_citations": []}
    cases = [{"id": "blocked", **common}, {"id": "unavailable", **common}]

    async def review(case):
        blocked = case["id"] == "blocked"
        return {"status": "insufficient", "answer": "", "retrieved": [], "retry_count": 0,
                "refusal_reason": "answer_review_insufficient" if blocked else "answer_review_unavailable",
                "trace": [{"node": "review_answer", "detail": {
                    "initial_publishable": False if blocked else None,
                }}]}

    report = await evaluate_review(cases, review)
    assert report["numeric_baseline"]["wrong_drafts_blocked"] == {"numerator": 0, "denominator": 2}
    assert report["agent"]["wrong_drafts_blocked"] == {"numerator": 1, "denominator": 1}
    assert report["agent"]["unavailable"] == {"numerator": 1, "denominator": 2}
