import pytest

from app.rag.answer_review import finalize_answer
from app.rag.fact_extract import IngestDoc, extract_facts, supports_body_fact
from app.rag.verify import verify_answer


def _facts(text):
    return extract_facts(IngestDoc("a", "财报", None, None, text, 2024), [])


@pytest.mark.parametrize(
    "text, metric, value",
    [
        ("预计2025年，营业收入为100亿元。", "营业收入", "100亿元"),
        ("2023年，营业收入为100亿元。", "营业收入", "100亿元"),
        ("预计2025年营业收入100亿元，归母净利润为10亿元。", "归母净利润", "10亿元"),
        ("2023年营业收入为100亿元，归母净利润为10亿元。", "归母净利润", "10亿元"),
    ],
)
def test_non_actual_context(text, metric, value):
    assert not _facts(text)
    assert not supports_body_fact(text, metric, value, 2024)
    (row,) = _facts(text.rstrip("。") + "，本期营业收入为80亿元。")
    assert row["answer"] == "80亿元"


@pytest.mark.parametrize(
    "unit, value, expected",
    [
        ("百万美元", "100", "100百万美元"),
        ("亿港元", "10", "10亿港元"),
        ("百万美元", "100元", None),
        ("澳元", "100", "100澳元"),
        ("加元", "100", None),
        ("万元", "3万元", "3万元"),
        ("万元", "3亿美元", None),
    ],
)
def test_segment_currency(unit, value, expected):
    text = f"## 分业务收入\n|业务|2024年收入（{unit}）|\n|---|---|\n|海外|{value}|"
    assert [r["answer"] for r in _facts(text)] == ([expected] if expected else [])


_YEARS = "2023年营业收入100亿元，2024年营业收入80亿元。"
_METRICS = "2024年营业收入100亿元，2024年归母净利润20亿元。"


@pytest.mark.parametrize(
    "text, claim, passed",
    [
        (_YEARS, "2024年营业收入较2023年增加20亿元", False),
        ("上期营业收入100亿元，本期营业收入80亿元", "营业收入增加20亿元", False),
        ("上期营业收入100亿元，本期营业收入80亿元", "营业收入减少20亿元", True),
        (_YEARS, "2024年营业收入较2023年减少20亿元", True),
        (_YEARS, "2024年营业收入较2023年相差20亿元", True),
        (_YEARS, "2024年营业收入比2023年高出20亿元", False),
        (_YEARS, "2023年营业收入比2024年高出20亿元", True),
        (_YEARS, "2023年营业收入80亿元，2024年营业收入100亿元", False),
        (_YEARS, "2024年营业收入80亿元，2023年营业收入100亿元", True),
        (_METRICS, "2024年营业收入20亿元，归母净利润100亿元", False),
        (_METRICS, "2024年营业收入100亿元，归母净利润20亿元", True),
        (_METRICS, "营业收入20亿元和归母净利润100亿元", False),
        (_METRICS, "营业收入和归母净利润分别为20亿元和100亿元", False),
        (_METRICS, "营业收入、归母净利润分别为100亿元、20亿元", True),
        (_METRICS, "营业收入、归母净利润分别为20亿元、100亿元", False),
        ("2023年营业收入80亿元，2024年归母净利润100亿元", "营业收入增加20亿元", False),
        (
            "2024年营业收入100亿元，2023年归母净利润80亿元",
            "2024年营业收入100亿元，归母净利润80亿元",
            False,
        ),
        (_METRICS, "归母净利润比营业收入高出80亿元", False),
        (_METRICS, "营业收入比归母净利润高出80亿元", True),
        (
            "合并营业收入80亿元，母公司营业收入50亿元",
            "母公司营业收入80亿元，合并营业收入50亿元",
            False,
        ),
    ],
)
def test_financial_binding(text, claim, passed):
    assert (
        verify_answer(claim + "[c1]。", [{"citation_id": "c1", "text": text}], cohesive=True)[0]
        is passed
    )


async def test_supported_mock_review_still_requires_correct_direction():
    chunks = [{"citation_id": "c1", "source": "报告", "text": _YEARS}]
    result = await finalize_answer(
        "2024年营业收入变化多少？", "2024年营业收入较2023年增加20亿元[c1]。", chunks, ""
    )
    assert "增加20亿元" not in result["answer"]
