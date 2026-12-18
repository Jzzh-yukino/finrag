"""M1 financial invariants independent of the PostgreSQL integration fixtures."""
from __future__ import annotations

import pytest

from app.rag.documents.query import _can_sum, _resolve_effective_version, answer_disclosure
from evaluation.harness import InMemoryDisclosureCatalog


def _row(year=2024, value=100, *, restated=False, report_date="2025-03-01", **changes):
    return {
        "year": year, "period": f"{year}年", "value": str(value), "restated": restated,
        "prediction": False, "scope": "合并", "section": "主要财务指标", "metric": "营业收入",
        "unit": "亿元", "document": {"id": "d", "company": "甲", "metadata": {"report_date": report_date}},
        **changes,
    }


@pytest.mark.parametrize(("metric", "section", "kind", "allowed"), [
    ("营业收入", "主要财务指标", "year", True),
    ("营业收入", "合并资产负债表", "year", False),
    ("营业收入", "主要财务指标", "point", False),
    ("总资产", "主要财务指标", "year", False),
    ("未知项目", "主要财务指标", "year", False),
    ("未知项目", "合并利润表", "year", True),
    ("未知项目", "现金流量表", "year", True),
    ("毛利率", "合并利润表", "year", False),
    ("每股收益", "合并利润表", "year", False),
])
def test_sum_whitelist(metric, section, kind, allowed):
    rows = [_row(y, metric=metric, section=section, period_kind=kind) for y in (2024, 2023)]
    assert _can_sum([metric], rows) is allowed
    assert not _can_sum([metric], [rows[0], rows[0]])
    if metric == "未知项目":
        for row in rows:
            row["document"]["metadata"]["additive_groups"] = [[metric]]
        assert _can_sum([metric], rows)


def test_version_resolution_refuses_inversion_and_same_tier_conflicts():
    initial = _row()
    correction = _row(value=105, restated=True)
    assert _resolve_effective_version([correction, initial]) == correction
    assert _resolve_effective_version([initial, _row(value=99)]) is None
    assert _resolve_effective_version([correction, _row(value=99, restated=True)]) is None
    earlier = _row(value=90, restated=True, report_date="2025-02-01")
    assert _resolve_effective_version([earlier, initial]) is None
    assert _resolve_effective_version([earlier, correction]) == correction
    assert _resolve_effective_version([correction, _row(scope="母公司")]) is None


def test_undated_correction_only_supersedes_dated_original_within_document():
    initial = _row(report_date=None)
    correction = _row(value=105, restated=True, report_date=None)
    assert _resolve_effective_version([initial, correction]) == correction
    correction["document"]["id"] = "other"
    assert _resolve_effective_version([_row(), correction]) is None
    dated = _row(value=105, restated=True)
    assert _resolve_effective_version([_row(), correction, dated]) is None


async def test_filename_and_same_document_restated_columns():
    catalog = InMemoryDisclosureCatalog()
    filename = "甲公司2024年报.html"
    html = """<h2>合并利润表</h2><p>单位：亿元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年调整前</th><th>2023年调整后</th></tr>
    <tr><td>营业收入</td><td>120</td><td>100</td><td>105</td></tr>
    <tr><td>研究与开发费用</td><td>9.6</td><td>5</td><td>6</td></tr></table>"""
    catalog.import_bytes(filename, html.encode(), {"company": "甲公司", "report_date": "2025-03-01"})

    async def ask(q):
        return await answer_disclosure(f"按{filename}，{q}", catalog.documents)

    with catalog.patch_disclosure_query():
        missing = await ask("合并营业收入是多少")
        assert missing["status"] == "insufficient" and "请明确所问年度" in missing["answer"]
        assert (await ask("2024年和2024年营业收入合计"))["status"] == "insufficient"
        for question, value in [
            ("2024年合并营业收入同比增长多少", "14.2857%"),
            ("2024年和2023年营业收入合计", "120 + 105 = 225亿元"),
            ("2023年合并营业收入减去研究与开发费用多少", "105 − 6 = 99亿元"),
        ]:
            result = await ask(question)
            assert result["status"] == "done", result
            assert value in result["answer"] and "（采用重述/更正后披露值）" in result["answer"]
        single = await ask("2023年合并营业收入是多少")
        assert "首次披露" in single["answer"] and "重述值" in single["answer"]
        early = await answer_disclosure("2024年合并营业收入是多少", catalog.documents,
                                        as_of_date="2025-02-28")
        assert early["status"] == "insufficient" and not early["retrieved"]
