"""Regression tests for amounts, signs, derived calculations and review isolation."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from app.eval.runner import answer_matches
from app.rag.answer_review import _review, _unsupported_qualifier
from app.rag.llm import get_llm
from app.rag.verify import _parse_numbers_ex, verify_answer


@pytest.mark.parametrize(("text", "value", "currency"), [
    ("US$1.2 billion", 1200000000, "USD"), ("100万美元", 1000000, "USD"),
    ("HK$ 8 million", 8000000, "HKD"), ("5亿港元", 500000000, "HKD"),
    ("1,024 million USD", 1024000000, "USD"), ("5万欧元", 50000, "EUR"),
    ("€ 12 thousand", 12000, "EUR"), ("¥5万", 50000, "CNY"),
    ("5百万日元", 5000000, "JPY"), ("(5.20)亿元", -520000000, "CNY"),
    ("100万", 1000000, "UNSPECIFIED"), ("亏损10万元", -100000, "CNY"),
])
def test_quantity_parsing(text, value, currency):
    q, = _parse_numbers_ex(text)
    assert q.value == Decimal(value) and q.currency == currency
    assert q.dimension == "money" and q.polarity == (1 if value > 0 else -1)


@pytest.mark.parametrize(("claim", "source", "allowed"), [
    ("5亿", "5亿美元", False), ("5亿美元", "5亿元", False),
    ("5亿", "5亿元", True), ("100万美元", "100万", False),
    ("5美元/股", "5美元", False), ("50亿港元", "5000百万港元", True),
    ("盈利5.20亿元", "-5.20亿元", False), ("亏损5.20亿元", "5.20亿元", False),
    ("-5.20亿元", "盈利5.20亿元", False), ("5.20亿元", " (5.20)亿元", False),
    ("亏损5.20亿元", " (5.20)亿元", True), ("下降12.5%", "-12.5%", True),
    ("-12.5%", "下降12.5%", True), ("增长12.5%", "-12.5%", False),
    ("（单位：亿元）为378.43", "378.43亿元", True),
    ("（单位：亿元）为378.43", "378.43亿美元", False),
])
def test_currency_and_polarity(claim, source, allowed):
    evidence = [{"citation_id": "c1", "text": f"归母净利润{source}。"}]
    assert verify_answer(f"归母净利润{claim}[c1]", evidence)[0] is allowed


@pytest.mark.parametrize(("claim", "allowed"), [
    ("合计220亿元（120亿元+100亿元）", True),
    ("合计220亿元（110亿元+110亿元）", False),
    ("120亿元+100亿元=100亿元", False),
    ("120亿元+100亿美元=220亿元", False),
    ("120亿元+120亿元=240亿元", False),
    ("2024年120亿元，2023年100亿元，同比增长率为20%", True),
    ("2024年120亿元，2023年100亿元，同比增长率为21%", False),
    ("2024年120亿元，2023年100亿元，同比下降20%", False),
    ("100亿元÷120亿元=83.33%", True),
    ("100亿元÷120亿元=80%", False),
    ("增长率为(120亿元-100亿元)/100亿元=20%", True),
    ("增长率为(120亿元-100亿元)/80亿元=25%", False),
    ("同比增长20%", True),
    ("同比增长21%", False),
])
def test_derived_verification(claim, allowed):
    evidence = [{"citation_id": "c1", "text": "2024年营业收入120亿元，2023年营业收入100亿元。"}]
    assert verify_answer(f"营业收入{claim}[c1]", evidence)[0] is allowed


def test_negative_cue_and_repeated_amount_binding():
    assert verify_answer("下降12.5%[c1]", [{"citation_id": "c1", "text": "-12.5%"}])[0]
    evidence = [{"citation_id": "c1", "text": "归母净利润-5亿元，营业收入5亿元"}]
    assert not verify_answer("归母净利润盈利5亿元[c1]", evidence)[0]
    assert verify_answer("归母净利润亏损5亿元[c1]", evidence)[0]


def test_aggregate_explanation_preserves_positive_amount():
    answer = "2024年新能源行业营业收入最高的公司是星辰科技（120亿元）[c1]"
    evidence = [{"citation_id": "c1", "text": "星辰科技2024年实现营业收入120亿元"}]
    assert verify_answer(answer, evidence)[0]
    assert answer_matches("120亿元", answer)
    for text in ("星辰科技(120)", "（120）", "(120亿元)", "(120%)"):
        assert _parse_numbers_ex(text)[0].polarity == 1


def test_standalone_accounting_loss():
    row = "| 归母净利润 | (5.20) |"
    assert _parse_numbers_ex(row)[0].value == Decimal("-5.20")
    assert _parse_numbers_ex(" ($5.20)")[0].value == Decimal("-5.20")
    evidence = [{"citation_id": "c1", "text": row}]
    assert verify_answer("归母净利润亏损5.20[c1]", evidence)[0]
    assert not verify_answer("归母净利润盈利5.20[c1]", evidence)[0]


def test_verbatim_growth_does_not_require_derivation_but_equations_do():
    text = "营业收入120亿元，净利润20亿元，同比增长15%"
    evidence = [{"citation_id": "c1", "text": text}]
    assert verify_answer(text + "[c1]", evidence)[0]
    assert not verify_answer("营业收入20亿元÷120亿元=15%[c1]", evidence)[0]


@pytest.mark.parametrize(("formula", "a", "b", "allowed"), [
    ("(120 − 105) ÷ 105 = 14.2857%", "120亿元", "105亿元", True),
    ("105/120=87.5%", "120万元", "105万元", True),
    ("105÷120=87.5%", "120亿美元", "105亿美元", True),
    ("105÷120=87.5%", "120亿元", "105亿美元", False),
    ("105÷120=87.5%", "120亿元", "105万元", False),
    ("(120 − 105) ÷ 100 = 14.2857%", "120亿元", "105亿元", False),
    ("(120 − 105) ÷ 105 = 15%", "120亿元", "105亿元", False),
])
def test_bare_formula_operands_need_one_cited_scale(formula, a, b, allowed):
    evidence = [{"citation_id": "c1", "text": f"营业收入本期{a}，上期{b}"}]
    assert verify_answer(f"营业收入{formula}[c1]", evidence)[0] is allowed


def test_unverified_accounting_basis_is_rejected():
    assert _unsupported_qualifier("净利润（经调整非国际财务报告准则口径）100元", "净利润100元")


def test_table_column_and_currency_inheritance():
    table = "|指标|金额（百万美元）|\n|---|---|\n|营业收入|100[c1]|"
    evidence = [{"citation_id": "c1", "text": "营业收入100百万美元"}]
    assert verify_answer(table, evidence)[0]
    assert not verify_answer(table.replace("百万美元", "百万元"), evidence)[0]


async def test_rejected_sibling_does_not_supply_operands(monkeypatch):
    evidence = [{"citation_id": "c1", "text": "本期营业收入100亿元\n上期营业收入40亿元"}]

    def generate(prompt, **kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        checks = [{"id": i, "decision": decision, "citations": ["c1"], "reason": "核验"}
                  for i, decision in enumerate(["supported", "contradicted"], 1)]
        data = {"coverage": "complete", "answers": [{"id": 1, "citations": ["c1"]}], "checks": checks}
        return "```json\n" + json.dumps(data) + "\n```"

    monkeypatch.setattr(get_llm(), "generate", generate)
    draft = "营业收入差额为60亿元[c1]。本期营业收入100亿元，上期40亿元[c1]。"
    review = await _review("差额多少", draft, evidence)
    assert not review.supported and len(review.issues) == 2
