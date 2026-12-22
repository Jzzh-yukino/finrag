"""M2 parser, currency, deterministic calculations and contract regressions."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.api.main import _citations
from app.rag.aggregate import detect_aggregate
from app.rag.documents.catalog import _validate_metadata
from app.rag.documents.protocol import DocumentParser, LocalDocumentParser
from app.rag.documents.query import answer_disclosure
from app.rag.documents.tables import Cell, extract_values
from app.rag.documents.vision import layout
from app.rag.retrieve import mentioned
from evaluation.fixtures import (
    build_html_mixed_units_and_currency,
    build_html_restatement_filings,
    build_xlsx_financial_fixture,
)
from evaluation.harness import InMemoryDisclosureCatalog, InMemoryFinRAGStore


@pytest.mark.parametrize(("legend", "code", "unit"), [
    ("Unit: HK$ million", "HKD", "百万港元"), ("HK$ in millions", "HKD", "百万港元"),
    ("$ in millions", "USD", "百万美元"), ("US$ million", "USD", "百万美元"),
    ("USD millions", "USD", "百万美元"), ("USD billion", "USD", "十亿美元"),
    ("€ 000,000s", "EUR", "百万欧元"), ("EUR million", "EUR", "百万欧元"),
    ("单位：百万元", "CNY", "百万元"), ("单位：千元", "CNY", "千元"),
    ("JPY million", "JPY", "百万日元"), ("GBP thousand", "GBP", "千英镑"),
])
def test_local_parser_units_and_parent_group(legend: str, code: str, unit: str) -> None:
    parser: DocumentParser = LocalDocumentParser()
    meta = {"html_tables": {"1": {"currency": code}}}
    _validate_metadata(meta)
    html = f"""<h2>Consolidated Statement</h2><p>{legend}</p>
    <table><tr><th>Item</th><th>2024</th></tr>
    <tr><td><b>Regional sales</b></td><td></td></tr>
    <tr><td style="padding-left: 20px">Asia</td><td>6</td></tr>
    <tr><td>Net income</td><td>4</td></tr></table>"""
    parsed = parser.parse(html.encode(), "regional.html", {})
    first, second = extract_values(parsed.tables, meta)
    assert first["metric"] == "Asia" and second["metric"] == "Net income"
    assert first["parent_metric"] == "Regional sales" and second["parent_metric"] == ""
    assert first["unit"] == second["unit"] == unit
    assert first["scope"] == "合并" and not first["uncertain"]
    assert any(loc.get("row") == 2 for loc in first["location"]["headers"])


def test_forecast_scope_and_conflicting_hints() -> None:
    cat = InMemoryDisclosureCatalog()
    cat.import_bytes(**build_html_restatement_filings()[1])
    forecast, = [v for v in cat.values if v["prediction"]]
    assert forecast["scope"] == "合并"
    html = """<h2>合并利润表</h2><p>单位：万元</p><table>
    <tr><td>项目</td><td>2024年</td></tr><tr><td>营收</td><td>90</td></tr></table>
    <h2>盈利预测</h2><p>单位：万元</p><table>
    <tr><td>项目</td><td>2025年</td></tr><tr><td>营收</td><td>95</td></tr></table>"""
    tables = LocalDocumentParser().parse(html.encode(), "a.html", {}).tables
    assert extract_values(tables, {})[-1]["scope"] == "合并"
    assert extract_values(tables, {"scope": "母公司"})[-1]["scope"] == "母公司"
    _validate_metadata({"html_tables": {"1": {"currency": "AUD"}}})
    with pytest.raises(ValueError):
        _validate_metadata({"html_tables": {"1": {"currency": "XYZ"}}})


def test_scanned_header_preserves_derived_column_positions() -> None:
    cells = [Cell(label, {"bbox": [x * 100, y * 50, x * 100 + 65, y * 50 + 20]})
             for y, labels in enumerate((["项目", "2024", "2023", "同比增减%", "占比%"],
                                         ["营收", "120", "100", "20%", "50%"]))
             for x, label in enumerate(labels)]
    rows, anchors = layout(cells)
    assert anchors and len(anchors) == 4
    assert [c.text for c in rows[1]] == ["营收", "120", "100", "20%", "50%"]


async def test_scaled_calculations_and_citation_metadata() -> None:
    cat = InMemoryDisclosureCatalog()
    for item in [*build_html_mixed_units_and_currency(), build_xlsx_financial_fixture()]:
        cat.import_bytes(**item)
    assert any(v["unit"] == "百万美元" and v["value"] == "8420" for v in cat.values)
    assert any(v["unit"] == "百万港元" and v["value"] == "52300" for v in cat.values)
    docs = cat.select_documents("海川工业")
    with cat.patch_disclosure_query():
        for question, expected in [
            ("2024年营业收入同比增长多少", "20%"),
            ("2024年与2023年营业收入合计", "176亿元"),
            ("2024年与2023年营业收入差额", "16亿元"),
            ("2024年营业收入减去2023年营业收入", "16亿元"),
        ]:
            result = await answer_disclosure(question, docs)
            assert result["status"] == "done" and expected in result["answer"], result
        current, prior = _citations(result)
        assert current["company"] == "海川工业" and current["scope"] == "合并"
        assert prior["filing_date"] == "2024-04-20" and prior["period"] == "2023年"
        assert not prior["is_restated"] and not prior["is_forecast"]
        for row in cat.values:
            if row["document"]["company"] == "海川工业" and row["metric"] == "营业收入":
                row["unit"], row["value"] = ("十亿美元", "1.2") if row["year"] == 2024 else ("百万美元", "1000")
        result = await answer_disclosure("2024年营业收入同比增长多少", docs)
        assert result["change_rate"] == Decimal(20)
        cat.values[0]["unit"] = "万元"
        assert (await answer_disclosure("2024年营业收入同比增长多少", docs))["status"] == "insufficient"


def test_dynamic_industry_and_case_insensitive_mentions() -> None:
    names = {"Alph": "短名", "Alphabet": "Alphabet", "甲商": "甲商贸", "甲商贸": "甲商贸"}
    assert mentioned("ALPHABET和甲商与甲商贸", names) == ["Alphabet", "甲商贸"]
    for operation, expected in [("前三", "top"), ("Top 3", "top"), ("最低", "min"),
                                ("平均", "avg"), ("合计", "sum"), ("有几家", "count")]:
        spec = detect_aggregate(f"光学仪器2024年营业收入{operation}", ("光学仪器",))
        assert spec and spec.direction == expected and spec.top_n == (3 if expected == "top" else 1)


def test_offline_dense_rank_and_coverage() -> None:
    mirror = InMemoryFinRAGStore()
    mirror.facts = [{"source": name, "company": name, "year": 2024, "metric": "营业收入",
                     "value": val, "unit": "亿元", "is_forecast": name == "戊"}
                    for name, val in zip("甲乙丙丁戊", (3, 2, 2, 1, 9), strict=True)]
    ranked = mirror.aggregate_facts("营业收入", 2024, direction="top", top_n=2)
    assert ranked and [r["rank_no"] for r in ranked["winners"]] == [1, 2, 2]
    coverage = ranked["coverage_disclosure"]
    assert coverage["coverage_ratio"] == 0.8 and coverage["missing_companies"] == ["戊"]
    avg = mirror.aggregate_facts("营业收入", 2024, direction="avg")
    assert avg and avg["aggregate_value"] == Decimal(200_000_000)


async def test_share_uses_a_common_currency_and_scale() -> None:
    cat = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><table>
    <tr><th>项目</th><th>2024年</th></tr>
    <tr><td>研发费用</td><td>5000万元</td></tr>
    <tr><td>营业收入</td><td>2亿元</td></tr></table>"""
    cat.import_bytes("研发.html", html.encode(), {"company": "安联科技"})
    with cat.patch_disclosure_query():
        result = await answer_disclosure("2024年研发费用占营业收入的比例", cat.documents)
        assert result["status"] == "done" and "25%" in result["answer"]
        cat.values[1]["unit"] = "亿美元"
        result = await answer_disclosure("2024年研发费用占营业收入的比例", cat.documents)
        assert result["status"] == "insufficient"


async def test_correction_preserves_before_and_after_columns() -> None:
    cat = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：亿元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年更正前</th><th>2023年更正后</th></tr>
    <tr><td>营业收入</td><td>120</td><td>90</td><td>100</td></tr></table>"""
    cat.import_bytes("年报更正公告.html", html.encode(), {"company": "安联科技"})
    assert [v["restated"] for v in cat.values] == [True, False, True]
    with cat.patch_disclosure_query():
        result = await answer_disclosure("2024年营业收入同比增长多少", cat.documents)
        assert result["status"] == "done" and "20%" in result["answer"]
