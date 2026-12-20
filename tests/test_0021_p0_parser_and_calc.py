"""Phase 1 (P0) regression tests for SPEC 0021 & ADR-18.

Covers:
1. Expense/outflow ontology classification (Simplified/Traditional Chinese & English)
2. Negative-presented expense subtraction vs signed cross-period turnaround vs fail-closed refusal
3. Chinese directed-change operators and operand ordering (target - base)
4. Period/metric leakage guard (bare year/date rows & full Chinese dates)
5. General period header detection (4-digit years, Chinese numeral years, slash/dash FY, English dates,
   auxiliary Note columns, degenerate 1-column PDF table filtering)
6. Traditional/Simplified & bilingual scope normalization (including false-positive guards)
7. Hierarchical unit resolution, column-level % isolation, and header provenance
8. Explicit restatement version tagging (before/after/impact) and same-year version querying/subtraction
9. Anti-overfitting check (no R1 issuer names hardcoded in app/)
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.rag.accounting_ontology import is_expense_or_outflow
from app.rag.documents.legends import unit_in_legend
from app.rag.documents.pdf import _is_multi_column_native, _update_section_unit
from app.rag.documents.query import _granularity, _metrics, _operation, answer_disclosure
from app.rag.documents.tables import (
    Cell,
    Table,
    chinese_year_to_ascii,
    extract_values,
    number_of,
    period_headers,
    scope_of,
)
from app.rag.documents.vision import layout
from evaluation.harness import InMemoryDisclosureCatalog


# ---------------------------------------------------------------------------
# 1. Expense / outflow ontology classification
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("metric", [
    "利息支出", "利息费用", "营业成本", "销售费用", "管理费用", "研发费用", "财务费用",
    "所得税费用", "信用减值损失", "资产减值损失", "折旧及摊销", "营业外支出", "利息净支出",
    "營業成本", "經營開支", "銷售及市場推廣開支", "一般及行政開支", "所得稅開支", "融資成本",
    "收入成本", "分銷成本", "減值虧損", "稅項",
    "Cost of sales", "Cost of revenue", "COGS", "Selling expenses",
    "Interest expense", "Income tax expense", "Provision for income taxes",
    "Depreciation and amortization", "Impairment loss", "Finance costs",
])
def test_is_expense_or_outflow_positive(metric: str) -> None:
    assert is_expense_or_outflow(metric) is True


@pytest.mark.parametrize("metric", [
    "营业收入", "利息净收入", "净利润", "歸母淨利潤", "营业利润", "利润总额", "毛利",
    "經營盈利", "除稅前盈利", "年度盈利", "经营活动产生的现金流量净额",
    "递延所得税资产", "递延所得税负债", "所得税退税", "费用率", "毛利率", "营业成本占比",
    "Net income", "Operating profit", "Gross profit", "Revenue",
    "Deferred tax assets", "Income tax benefit", "Operating margin", "Cash flow",
    "EBITDA", "EBIT", "Tax rate", "Cost of sales ratio", "",
])
def test_is_expense_or_outflow_negative(metric: str) -> None:
    assert is_expense_or_outflow(metric) is False


# ---------------------------------------------------------------------------
# 2. Negative-presented expense calculation & signed cross-period turnaround
# ---------------------------------------------------------------------------
async def test_negative_presented_expense_subtract_vs_turnaround_vs_fail_closed() -> None:
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：百万元</p>
    <table>
      <tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
      <tr><td>利息净收入</td><td>374271</td><td>350000</td></tr>
      <tr><td>利息支出</td><td>-162994</td><td>-150000</td></tr>
      <tr><td>净利润</td><td>500</td><td>-200</td></tr>
      <tr><td>未分类调节项</td><td>-30</td><td>-10</td></tr>
    </table>"""
    catalog.import_bytes("银行2024年报.html", html.encode(), {"company": "测试银行", "report_date": "2025-03-01"})

    with catalog.patch_disclosure_query():
        # Cross-metric subtraction with negative-presented expense:
        # 374271 - |-162994| = 211277 (NOT 537265!)
        exp = await answer_disclosure("测试银行2024年利息净收入减去利息支出是多少？", catalog.documents)
        assert exp["status"] == "done", exp
        assert "374271 − |-162994| = 211277百万元" in exp["answer"]
        assert "以负数列报为 -162994百万元" in exp["answer"]
        # Original signed value preserved in citations/operands
        right_cit = exp["retrieved"][1]
        assert right_cit["operand"]["value"] == "-162994"

        # Same-metric cross-period turnaround: signed algebraic subtraction 500 - (-200) = 700
        turn = await answer_disclosure("测试银行2024年净利润较2023年变动多少？", catalog.documents)
        assert turn["status"] == "done", turn
        assert "500 − (-200) = 700百万元" in turn["answer"]

        # Reversed wording ("较2023年，2024年...") must still compute target (2024) - base (2023)
        rev_turn = await answer_disclosure("较2023年，测试银行2024年净利润变动多少？", catalog.documents)
        assert rev_turn["status"] == "done", rev_turn
        assert "500 − (-200) = 700百万元" in rev_turn["answer"]

        # Cross-metric subtraction with unknown/non-expense negative right operand: Fail-Closed!
        unknown = await answer_disclosure("测试银行2024年利息净收入减去未分类调节项是多少？", catalog.documents)
        assert unknown["status"] == "insufficient", unknown
        assert unknown["evidence_gap"] == "负数列报语义不明确"
        assert "374271" in unknown["answer"] and "-30" in unknown["answer"]
        assert len(unknown["retrieved"]) == 2


# ---------------------------------------------------------------------------
# 3. Chinese directed-change operators
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "expected"), [
    ("2024年度营业收入较2023年度变动多少？", "subtract"),
    ("2024年净利润比2023年增加或减少了多少？", "subtract"),
    ("2024年毛利比2023年增加了多少？", "subtract"),
    ("2024年营业收入增减额是多少？", "subtract"),
    ("2024年营业收入变动额", "subtract"),
    ("2024年营业收入同比增长多少？", "yoy"),
    ("2024年和2023年营业收入差额是多少？", "difference"),
])
def test_chinese_change_operators(question: str, expected: str) -> None:
    assert _operation(question) == expected


# ---------------------------------------------------------------------------
# 4. Period / metric leakage guard
# ---------------------------------------------------------------------------
def test_period_and_metric_leakage_guards() -> None:
    assert _granularity("截至2024年6月30日") == "时点/6月30日"
    assert _granularity("2024年6月30日") == "时点/6月30日"
    assert _granularity("2024年6月") == "M6"

    # Pure year/fiscal-year labels must never be matched as metrics
    fake_rows = [{"metric": m} for m in ("2024", "2023", "2023–24", "2023/24", "FY 2024", "Revenue")]
    assert _metrics("2024年6月30日Revenue是多少", fake_rows) == ["Revenue"]
    assert _metrics("2024年6月30日未知项目是多少", fake_rows) == []

    # Table extractor skips rows whose label is purely a year or date
    table = Table("Summary", [
        [Cell("Item", {}), Cell("2024", {}), Cell("2023", {})],
        [Cell("2024", {}), Cell("100", {}), Cell("90", {})],
        [Cell("2023–24", {}), Cell("10", {}), Cell("9", {})],
        [Cell("Operating revenue", {}), Cell("200", {}), Cell("180", {})],
    ])
    vals = extract_values([table], {})
    assert {v["metric"] for v in vals} == {"Operating revenue"}


# ---------------------------------------------------------------------------
# 5. General period headers, Chinese years, slash FY, English dates, PDF filter
# ---------------------------------------------------------------------------
def test_general_period_headers_and_chinese_years() -> None:
    assert chinese_year_to_ascii("二零二四年") == "2024年"
    assert chinese_year_to_ascii("二〇二三年") == "2023年"
    assert number_of("( 19,233 )") == ("-19233", "")

    # Excel header with unit legend in col 0 and auxiliary Note column
    excel_hdr = [Cell(t, {}) for t in ("Million €", "Explanations in Note", "2024", "2023", "")]
    assert list(period_headers(excel_hdr, worksheet=False)) == [2, 3]

    # English date columns with NBSP and soft hyphen
    date_hdr = [Cell(t, {}) for t in ("Million €", "Expla\xad nations in Note", "Dec.\xa031,\xa02024", "31 December 2023")]
    assert list(period_headers(date_hdr, worksheet=False)) == [2, 3]

    # Slash / dash fiscal years
    fy_hdr = [Cell(t, {}) for t in ("", "2022–23", "2023/24")]
    assert list(period_headers(fy_hdr)) == [1, 2]

    # Chinese numeral years with Traditional 附註
    cn_hdr = [Cell(t, {}) for t in ("項目", "附註", "二零二四年", "二零二三年")]
    assert list(period_headers(cn_hdr)) == [2, 3]

    # Guard: data row with metric name + integer counts must NOT become a period header
    count_row = [Cell(t, {}) for t in ("员工人数", "2024", "2023")]
    assert period_headers(count_row) == {}

    # Degenerate 1-column PDF native table (shaded current-year highlight box) is rejected
    one_col = [[Cell("二零二四年", {"bbox": [400, 100, 460, 120]})],
               [Cell("660,257", {"bbox": [400, 130, 460, 150]})]]
    two_col = [[Cell("收入", {"bbox": [50, 130, 120, 150]}),
                Cell("660,257", {"bbox": [400, 130, 460, 150]})]]
    assert _is_multi_column_native(one_col) is False
    assert _is_multi_column_native(two_col) is True


def test_layout_handles_chinese_years_without_leading_label_and_trad_notes() -> None:
    cells = [
        Cell("二零二四年", {"bbox": [300, 50, 360, 70]}),
        Cell("二零二三年", {"bbox": [400, 50, 460, 70]}),
        Cell("附註", {"bbox": [220, 80, 260, 100]}),
        Cell("人民幣百萬元", {"bbox": [300, 80, 365, 100]}),
        Cell("人民幣百萬元", {"bbox": [400, 80, 465, 100]}),
        Cell("收入", {"bbox": [50, 110, 90, 130]}),
        Cell("660,257", {"bbox": [300, 110, 360, 130]}),
        Cell("609,015", {"bbox": [400, 110, 460, 130]}),
    ]
    rows, anchors = layout(cells)
    assert anchors and len(anchors) == 2
    vals = extract_values([Table("綜合收益表", rows)], {})
    assert len(vals) == 2
    assert {(v["year"], v["value"], v["unit"], v["scope"]) for v in vals} == {
        (2024, "660257", "百万元", "合并"),
        (2023, "609015", "百万元", "合并"),
    }


# ---------------------------------------------------------------------------
# 6. Traditional/Simplified & bilingual scope normalization
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("text", "expected"), [
    ("綜合收益表", "合并"),
    ("合併利潤表", "合并"),
    ("綜合財務狀況表", "合并"),
    ("本公司財務狀況表", "母公司"),
    ("Consolidated Income Statement", "合并"),
    ("Parent company balance sheet", "母公司"),
    # False-positive guards:
    ("其他綜合收益", ""),
    ("綜合評估報告", ""),
    ("本公司擁有人應佔盈利", ""),
    ("歸屬於母公司\n所有者權益合計", ""),
    ("归属于母公司股东的净利润", ""),
])
def test_scope_normalization_and_guards(text: str, expected: str) -> None:
    assert scope_of(text) == expected


# ---------------------------------------------------------------------------
# 7. Hierarchical unit resolution, % column isolation & legend provenance
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("legend", "expected"), [
    ("财务附注中报表的单位为：千元", "千元"),
    ("(除特别注明外，金额单位为人民币千元)", "千元"),
    ("（除特別註明外，金額單位為人民幣百萬元）", "百万元"),
    ("RMB’000", "千元"),
    ("RMB'000", "千元"),
    ("人民幣百萬元", "百万元"),
    ("HK$'000", "千港元"),
    ("EUR m", "百万欧元"),
    ("Million €", "百万欧元"),
    ("millions of U.S. dollars", "百万美元"),
    # Must NOT infer USD from bare $ + (In millions) without currency
    ("(In millions)", ""),
    ("$'000", ""),
])
def test_unit_in_legend_formats(legend: str, expected: str) -> None:
    assert unit_in_legend(legend) == expected


def test_hierarchical_unit_provenance_and_percent_column_isolation() -> None:
    header_unit_loc = {"kind": "pdf", "page": 3, "bbox": [400, 80, 480, 95]}
    table = Table(
        "",
        [
            [Cell("项目", {"kind": "pdf", "page": 4, "bbox": [10, 10, 50, 25]}),
             Cell("2024年", {"kind": "pdf", "page": 4, "bbox": [100, 10, 200, 25]}),
             Cell("", {}), Cell("", {}), Cell("", {})],
            [Cell("", {}),
             Cell("更正前", {"kind": "pdf", "page": 4, "bbox": [100, 30, 140, 45]}),
             Cell("影响数", {"kind": "pdf", "page": 4, "bbox": [150, 30, 190, 45]}),
             Cell("更正后", {"kind": "pdf", "page": 4, "bbox": [200, 30, 240, 45]}),
             Cell("影响比例", {"kind": "pdf", "page": 4, "bbox": [250, 30, 290, 45]})],
            [Cell("未分配利润", {"kind": "pdf", "page": 4, "bbox": [10, 50, 80, 65]}),
             Cell("632,221,378.20", {"kind": "pdf", "page": 4, "bbox": [100, 50, 145, 65]}),
             Cell("-7,651.29", {"kind": "pdf", "page": 4, "bbox": [150, 50, 195, 65]}),
             Cell("632,213,726.91", {"kind": "pdf", "page": 4, "bbox": [200, 50, 245, 65]}),
             Cell("0.00%", {"kind": "pdf", "page": 4, "bbox": [250, 50, 290, 65]})],
        ],
        context=[Cell("单位：元", header_unit_loc)],
    )
    vals = extract_values([table], {"document_type": "correction"})
    assert len(vals) == 4
    by_tag = [(v["version_tag"], v["value"], v["unit"], v["restated"]) for v in vals]
    assert by_tag == [
        ("before_restatement", "632221378.20", "元", False),
        ("restatement_impact", "-7651.29", "元", False),
        ("after_restatement", "632213726.91", "元", True),
        ("restatement_impact", "0.00", "%", False),
    ]
    # Inherited page-3 unit legend provenance MUST be preserved in location["headers"]
    for v in vals[:3]:
        assert header_unit_loc in v["location"]["headers"]
    # % column must NOT contaminate monetary columns or inherit 元
    assert vals[3]["unit"] == "%"


def test_section_unit_inheritance_across_widths_override_and_provenance() -> None:
    section_unit = Cell(
        "财务附注中报表的单位为：千元",
        {"kind": "pdf", "page": 143, "bbox": [50, 90, 240, 105]},
    )
    # Table A (3 cols) has no local unit legend -> inherits 千元 with page 143 provenance
    table_a = Table(
        "2、合并利润表",
        [
            [Cell("项目", {"kind": "pdf", "page": 146, "bbox": [10, 10, 50, 25]}),
             Cell("2024年", {"kind": "pdf", "page": 146, "bbox": [100, 10, 150, 25]}),
             Cell("2023年", {"kind": "pdf", "page": 146, "bbox": [160, 10, 210, 25]})],
            [Cell("营业收入", {"kind": "pdf", "page": 146, "bbox": [10, 30, 80, 45]}),
             Cell("777,102,455", {"kind": "pdf", "page": 146, "bbox": [100, 30, 150, 45]}),
             Cell("602,315,354", {"kind": "pdf", "page": 146, "bbox": [160, 30, 210, 45]})],
            [Cell("毛利率", {"kind": "pdf", "page": 146, "bbox": [10, 50, 80, 65]}),
             Cell("19.44%", {"kind": "pdf", "page": 146, "bbox": [100, 50, 150, 65]}),
             Cell("18.10%", {"kind": "pdf", "page": 146, "bbox": [160, 50, 210, 65]})],
        ],
        inherited_context=[section_unit],
    )
    # Table B (5 cols, different width) declares its own local 单位：元 -> overrides 千元 cleanly
    local_unit = Cell("单位：元", {"kind": "pdf", "page": 188, "bbox": [300, 20, 360, 35]})
    table_b = Table(
        "附注",
        [
            [Cell("项目", {}), Cell("2024年", {}), Cell("", {}), Cell("", {}), Cell("", {})],
            [Cell("", {}), Cell("期初", {}), Cell("本期增加", {}), Cell("期末", {}), Cell("变动%", {})],
            [Cell("货币资金", {"kind": "pdf", "page": 188, "bbox": [10, 50, 80, 65]}),
             Cell("100", {}), Cell("50", {}), Cell("150", {}), Cell("50%", {})],
        ],
        context=[local_unit],
        inherited_context=[section_unit],
    )
    # Table C (4 cols) has NO local unit legend -> inherits 千元; % column isolated from 千元
    table_c = Table(
        "4、合并现金流量表",
        [
            [Cell("项目", {}), Cell("2024年", {}), Cell("2023年", {}), Cell("2024年变动%", {})],
            [Cell("经营现金流净额", {"kind": "pdf", "page": 150, "bbox": [10, 40, 100, 55]}),
             Cell("120,000", {"kind": "pdf", "page": 150, "bbox": [120, 40, 170, 55]}),
             Cell("100,000", {"kind": "pdf", "page": 150, "bbox": [180, 40, 230, 55]}),
             Cell("20%", {"kind": "pdf", "page": 150, "bbox": [240, 40, 280, 55]})],
        ],
        inherited_context=[section_unit],
    )
    vals = extract_values([table_a, table_b, table_c], {})
    # Table A: monetary rows inherit 千元 with page 143 bbox; ratio row stays %
    a_rev = [v for v in vals if v["metric"] == "营业收入"]
    assert [(v["value"], v["unit"], v["scope"]) for v in a_rev] == [
        ("777102455", "千元", "合并"),
        ("602315354", "千元", "合并"),
    ]
    assert section_unit.location in a_rev[0]["location"]["headers"]
    a_margin = [v for v in vals if v["metric"] == "毛利率"]
    assert all(v["unit"] == "%" for v in a_margin)
    # Table B: local 单位：元 overrides inherited 千元 (no conflict clobbering!)
    b_cash = [v for v in vals if v["metric"] == "货币资金" and v["value"] == "100"]
    assert len(b_cash) == 1
    assert b_cash[0]["unit"] == "元"
    assert local_unit.location in b_cash[0]["location"]["headers"]
    assert section_unit.location not in b_cash[0]["location"]["headers"]
    # Table C: different column width still inherits 千元; % column isolated
    c_cf = [v for v in vals if v["metric"] == "经营现金流净额"]
    assert [(v["value"], v["unit"]) for v in c_cf] == [
        ("120000", "千元"), ("100000", "千元"), ("20", "%"),
    ]
    assert section_unit.location in c_cf[0]["location"]["headers"]
    assert section_unit.location not in c_cf[2]["location"]["headers"]


def test_update_section_unit_overrides_and_resets_on_non_financial_chapter() -> None:
    decl_k = Cell("财务附注中报表的单位为：千元", {"kind": "pdf", "page": 143, "bbox": [10, 10, 200, 25]})
    toc_line = Cell("第十一节 备查文件目录……300", {"kind": "pdf", "page": 3, "bbox": [10, 10, 200, 25]})
    fin_chapter = Cell("第十节 财务报告", {"kind": "pdf", "page": 142, "bbox": [10, 10, 200, 25]})
    decl_yuan = Cell("除特别注明外，金额单位为人民币元", {"kind": "pdf", "page": 160, "bbox": [10, 10, 200, 25]})
    non_fin_chapter = Cell("第十一节 备查文件目录", {"kind": "pdf", "page": 299, "bbox": [10, 10, 200, 25]})

    state = _update_section_unit([fin_chapter, decl_k], None)
    assert state is decl_k
    # TOC line must not reset active financial section unit
    assert _update_section_unit([toc_line], state) is decl_k
    # Staying inside financial chapter preserves current declaration
    assert _update_section_unit([fin_chapter], state) is decl_k
    # New explicit section-wide declaration overrides prior unit
    state = _update_section_unit([decl_yuan], state)
    assert state is decl_yuan
    # Real non-financial top-level chapter resets section unit to None
    assert _update_section_unit([non_fin_chapter], state) is None


# ---------------------------------------------------------------------------
# 8. Restatement version querying and same-year after - before subtraction
# ---------------------------------------------------------------------------
async def test_restatement_version_query_and_difference() -> None:
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并资产负债表</h2><p>单位：元</p>
    <table>
      <tr><th>项目</th><th>2023年更正前</th><th>2023年影响数</th><th>2023年更正后</th></tr>
      <tr><td>未分配利润</td><td>632221378.20</td><td>-7651.29</td><td>632213726.91</td></tr>
    </table>"""
    catalog.import_bytes(
        "更正公告.html", html.encode(),
        {"company": "示例乳企", "document_type": "correction", "report_date": "2025-04-01"},
    )
    with catalog.patch_disclosure_query():
        before = await answer_disclosure("示例乳企2023年未分配利润更正前是多少？", catalog.documents)
        assert before["status"] == "done" and "632221378.2" in before["answer"], before

        impact = await answer_disclosure("示例乳企2023年未分配利润影响数是多少？", catalog.documents)
        assert impact["status"] == "done" and "-7651.29" in impact["answer"], impact

        diff = await answer_disclosure("示例乳企2023年未分配利润更正后减去更正前是多少？", catalog.documents)
        assert diff["status"] == "done" and "-7651.29元" in diff["answer"], diff


# ---------------------------------------------------------------------------
# 9. Anti-overfitting check: no R1 issuer names hardcoded in app/
# ---------------------------------------------------------------------------
def test_no_r1_issuer_hardcoding_in_app() -> None:
    forbidden = ("Tencent", "腾迅", "腾讯", "BASF", "巴斯夫", "Midea", "美的",
                 "Baifei", "百菲", "SANVO", "三和精化", "VictoriaPolice", "Victoria Police",
                 "ExxonMobil", "埃克森美孚", "Intel", "英特尔", "AMD", "比亚迪", "招商银行", "小商品城")
    app_dir = Path(__file__).resolve().parents[1] / "app"
    hits = []
    for path in app_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token.lower() in text.lower():
                hits.append((str(path.relative_to(app_dir)), token))
    assert not hits, f"Found hardcoded R1 issuer token(s) in app/: {hits}"
