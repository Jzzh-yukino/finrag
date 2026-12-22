from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.rag.documents import assistance, query
from app.rag.documents.tables import Cell, Table, extract_values

DOC = {"id": "d", "company": "", "filename": "report.html",
       "metadata": {"external_text_review": True}}


def table_rows(*pairs, section="合并利润表", context="单位：万元"):
    rows = [[Cell("项目", {}), Cell("2024年", {})]]
    for i, (name, value, *indent) in enumerate(pairs):
        rows.append([Cell(name, {"row": i}, indent=indent[0] if indent else 0),
                     Cell(value, {"row": i, "column": 2})])
    table = Table(section, rows, [Cell(context, {})], html_index=1)
    return [dict(r, document=DOC) for r in extract_values([table], {})]


async def ask(monkeypatch, question, rows):
    monkeypatch.setattr(query, "select_values", AsyncMock(return_value=rows))
    return await query.answer_disclosure(question, [DOC])


async def test_nested_groups_preserve_leaf_and_resolve_qualified_names(monkeypatch):
    rows = table_rows(("流动负债：", ""), ("短期融资", "", 2), ("银行借款", "17", 4),
                      ("其他借款", "19", 2), ("小计", "36"), ("独立科目", "42"),
                      ("非流动负债", ""), ("银行借款", "29"), ("项目", "2024年"), ("尾行", "99"))
    assert [r["parent_metric"] for r in rows] == [
        "流动负债 > 短期融资", "流动负债", "", "", "非流动负债", "",
    ]
    assert rows[0]["metric"] == "银行借款"
    result = await ask(monkeypatch, "2024年非流动负债下的银行借款是多少？", rows)
    assert result["status"] == "done" and "29万元" in result["answer"]
    assert result["retrieved"][0]["parent_metric"] == "非流动负债"
    assert (await ask(monkeypatch, "2024年银行借款是多少？", rows))["status"] == "insufficient"
    ranked = assistance.coarse_rank_rows("非流动负债 银行借款", [rows[0], rows[4]])
    assert [r["value"] for r in ranked] == ["29", "17"]


@pytest.mark.parametrize("first, second, amount, note, status", [
    ("披露摘要", "附注", "17.00", "", "done"),
    ("合并利润表", "附注", "24", "", "done"),
    ("合并利润表", "附注", "24", "明细", "insufficient"),
    ("合并利润表", "合并利润表", "24", "", "insufficient"),
    ("附注", "附注", "24", "", "insufficient"),
])
async def test_selection_reconciles_only_identical_values_or_unique_primary(
    monkeypatch, first, second, amount, note, status,
):
    from unittest.mock import Mock

    rows = table_rows(("分类标题", ""), ("Alpha", "17"))
    rows += table_rows(("Beta", amount))
    rows[0]["section"], rows[1]["section"] = first, second
    settings = SimpleNamespace(llm_mode="real", embedding_mode="mock")
    monkeypatch.setattr(query, "get_settings", lambda: settings)
    monkeypatch.setattr(assistance, "get_settings", lambda: settings)
    selector = Mock(return_value='{"selected_ids":[2,1],"match_type":"exact_or_translation"}')
    monkeypatch.setattr(assistance, "_ask", selector)
    result = await ask(monkeypatch, f"2024年{note}目标科目的披露值是多少？", rows)
    assert '"parent": "分类标题"' in selector.call_args.args[0]
    assert result["status"] == status
    if status == "done":
        assert "17万元" in result["answer"]
        assert result["retrieved"][0]["section_path"] == first
    else:
        assert not result["fallback_eligible"]


@pytest.mark.parametrize("section, metric, kind, status", [
    ("合并资产负债表", "货币资金", "point", "done"),
    ("合并财务概要", "存货", "point", "done"),
    ("合并利润表", "营业收入", "quarter", "insufficient"),
    ("合并现金流量表", "经营净流量", "quarter", "insufficient"),
])
async def test_point_in_time_comparison_preserves_flow_span_guard(
    monkeypatch, section, metric, kind, status,
):
    recent, older = table_rows((metric, "120"), (metric, "100"), section=section)
    recent.update(year=2025, period="2025年第一季度", period_kind=kind, fiscal_year_end="3月31日")
    older.update(period_kind="point" if kind == "point" else "year", fiscal_year_end="12月31日")
    result = await ask(monkeypatch, f"2025年第一季度末与2024年末{metric}相差多少？", [recent, older])
    assert result["status"] == status
    if status == "done":
        assert "20万元" in result["answer"]
    else:
        assert result["fallback_block_reason"] == "incomparable_operands"


@pytest.mark.parametrize("expression, expected", [
    ("按毛利和营业收入计算毛利率，保留两位小数", "33.33%"),
    ("毛利除以营业收入，保留一位小数", "33.3%"),
    ("毛利率是多少", "37%"),
])
async def test_explicit_ratio_ignores_disclosed_ratio_but_direct_lookup_uses_it(
    monkeypatch, expression, expected,
):
    rows = table_rows(("毛利", "1"), ("营业收入", "3"), ("毛利率", "37%"))
    result = await ask(monkeypatch, "2024年" + expression, rows)
    assert result["status"] == "done" and expected in result["answer"]
    rows[1]["value"] = "0"
    if "多少" not in expression:
        result = await ask(monkeypatch, "2024年" + expression, rows)
        assert result["fallback_block_reason"] == "math_undefined"


@pytest.mark.parametrize("label", [
    "非国际财务报告准则", "非公认会计准则", "非通用会计准则", "Non-IFRS", "NON-GAAP", "Adjusted", "经调整",
])
async def test_basis_isolation_and_explicit_cross_basis_subtraction(monkeypatch, label):
    statutory = table_rows(("净利润", "56"), context="国际财务报告准则 IFRS GAAP 单位：万元")
    adjusted = table_rows(("净利润", "61"), context=f"{label} 单位：万元")
    rows = statutory + adjusted
    assert [r["accounting_basis"] for r in rows] == ["gaap", "non_gaap"]
    assert "56万元" in (await ask(monkeypatch, "2024年净利润是多少？", rows))["answer"]
    assert (await ask(monkeypatch, "2024年净利润是多少？", adjusted))["status"] == "insufficient"
    only = await ask(monkeypatch, f"2024年{label}净利润是多少？", rows)
    assert only["status"] == "done" and "61万元" in only["answer"]
    diff = await ask(monkeypatch, f"2024年{label}与国际财务报告准则净利润相差多少？", rows)
    assert diff["status"] == "done" and "5万元" in diff["answer"]
    assert "Non-GAAP" in diff["answer"] and "GAAP" in diff["answer"]
    assert [c["accounting_basis"] for c in diff["retrieved"]] == ["non_gaap", "gaap"]
    signed = await ask(monkeypatch, f"2024年GAAP净利润减去{label}净利润是多少？", rows)
    assert "-5万元" in signed["answer"]


def test_basis_applies_to_one_column_or_row_without_contaminating_siblings():
    table = Table("合并利润表", [
        [Cell("项目", {}), Cell("2024年", {}), Cell("2024年", {})],
        [Cell("", {}), Cell("IFRS", {}), Cell("Non-IFRS", {})],
        [Cell("净收益", {}), Cell("20", {}), Cell("33", {})],
        [Cell("Adjusted profit", {}), Cell("25", {}), Cell("28", {})],
    ], [Cell("单位：万元", {})])
    rows = extract_values([table], {})
    assert [r["accounting_basis"] for r in rows] == ["gaap", "non_gaap", "non_gaap", "non_gaap"]


@pytest.mark.parametrize("qualifier, unit", [
    ("earnings per share", "美元/股"), ("weighted average shares outstanding", "百万股"),
])
async def test_old_qualified_metric_queries_keep_units_and_original_metric(monkeypatch, qualifier, unit):
    rows = table_rows(("Earnings per share:", ""), ("Basic", "2.25"),
                      ("Weighted average shares outstanding:", ""), ("Basic", "51"),
                      context="USD in millions, except per share amounts")
    result = await ask(monkeypatch, f"2024年Basic {qualifier}是多少？", rows)
    assert result["status"] == "done"
    assert result["retrieved"][0]["metric"] == "Basic"
    assert result["retrieved"][0]["operand"]["unit"] == unit


async def test_point_dates_and_quarter_end_wording_are_equivalent(monkeypatch):
    recent, older = table_rows(("存货", "120"), ("存货", "100"), section="合并资产负债表")
    recent.update(year=2025, period="2025年3月31日", period_kind="point", period_end="3月31日")
    older.update(period="2024年12月31日", period_kind="point", period_end="12月31日")
    for question in ("2025年一季度末存货比2024年末增加多少？", "2025-03-31与2024-12-31存货相差多少？"):
        result = await ask(monkeypatch, question, [recent, older])
        assert result["status"] == "done" and "20万元" in result["answer"]


async def test_basis_in_row_label_and_shared_metric_in_comparison(monkeypatch):
    rows = table_rows(("净利润", "22"), ("经调整净利润", "19"))
    result = await ask(monkeypatch, "2024年GAAP与Non-GAAP的净利润相差多少？", rows)
    assert result["status"] == "done" and "3万元" in result["answer"]
    assert "19万元" in (await ask(monkeypatch, "2024年Non-GAAP净利润是多少？", rows))["answer"]


def test_basis_in_first_header_cell_resets_at_next_period_header():
    rows = [[Cell(label, {}), Cell(value, {"row": i})] for i, (label, value) in enumerate([
        ("Non-GAAP", "2024年"), ("营业利润", "30"), ("GAAP", "2024年"), ("营业利润", "24"),
    ])]
    table = Table("合并利润表", rows, [Cell("单位：万元", {})])
    assert [r["accounting_basis"] for r in extract_values([table], {})] == ["non_gaap", "gaap"]


def test_reconciliation_table_keeps_explicit_gaap_rows_and_columns_as_gaap():
    table = Table("IFRS 与 Non-IFRS 盈利调节表", [
        [Cell("项目", {}), Cell("2024年", {}), Cell("2024年", {})],
        [Cell("", {}), Cell("IFRS", {}), Cell("Non-IFRS", {})],
        [Cell("年度盈利", {}), Cell("100", {}), Cell("120", {})],
    ], [Cell("非国际财务报告准则调节 单位：万元", {})])
    rows = extract_values([table], {})
    assert [r["accounting_basis"] for r in rows] == ["gaap", "non_gaap"]

    row_table = Table("Non-GAAP 调节表", [
        [Cell("项目", {}), Cell("2024年", {})],
        [Cell("GAAP 净利润", {}), Cell("80", {})],
        [Cell("Non-GAAP 净利润", {}), Cell("95", {})],
    ], [Cell("单位：万元", {})])
    assert [r["accounting_basis"] for r in extract_values([row_table], {})] == ["gaap", "non_gaap"]


async def test_cross_basis_bilingual_leading_compare_yoy_and_ocr_multisel(monkeypatch):
    from unittest.mock import Mock

    gaap_rows = table_rows(("净利润", "100"), context="国际财务报告准则 单位：万元")
    non_gaap_rows = table_rows(("经调整净利润", "125"), context="非国际财务报告准则 单位：万元")
    rows = gaap_rows + non_gaap_rows

    bilingual = await ask(
        monkeypatch,
        "2024年非国际财务报告准则（Non-IFRS）与国际财务报告准则（IFRS）净利润相差多少？",
        rows,
    )
    assert bilingual["status"] == "done" and "25万元" in bilingual["answer"]
    assert "Non-GAAP" in bilingual["answer"]

    leading = await ask(
        monkeypatch,
        "较2024年国际财务报告准则净利润，非国际财务报告准则净利润增加多少？",
        rows,
    )
    assert leading["status"] == "done" and "25万元" in leading["answer"] and "-25" not in leading["answer"]

    prior_ng = [{**non_gaap_rows[0], "year": 2023, "period": "2023年", "value": "100"}]
    calls = {"n": 0}

    async def fake_select(documents, years, anchor_year=None, metric=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return non_gaap_rows
        assert metric == "经调整净利润"
        return prior_ng

    monkeypatch.setattr(query, "select_values", fake_select)
    yoy_res = await query.answer_disclosure("2024年Non-GAAP净利润同比增长多少？", [DOC])
    assert yoy_res["status"] == "done" and "25%" in yoy_res["answer"]

    # Co-selected ocr_uncertain row must fail closed instead of being silently dropped.
    clear_row = table_rows(("Alpha", "17"))[0]
    ocr_row = {**table_rows(("Beta", "17"))[0], "uncertain": True, "uncertainty_kind": "ocr_uncertain"}
    settings = SimpleNamespace(llm_mode="real", embedding_mode="mock")
    monkeypatch.setattr(query, "get_settings", lambda: settings)
    monkeypatch.setattr(assistance, "get_settings", lambda: settings)
    monkeypatch.setattr(
        assistance, "_ask",
        Mock(return_value='{"selected_ids":[1,2],"match_type":"exact_or_translation"}'),
    )
    ocr_res = await ask(monkeypatch, "2024年目标指标是多少？", [clear_row, ocr_row])
    assert ocr_res["status"] == "insufficient"
    assert ocr_res["fallback_block_reason"] == "uncertain_reading"
