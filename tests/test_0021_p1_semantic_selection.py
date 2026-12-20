"""Phase 2 (P1) regression tests for SPEC 0021 & ADR-18.

Covers:
1. Bilingual & Traditional/Simplified local metric normalization (no LLM calls)
2. Local coarse ranker over ALL candidates (no 32-row truncation; finds row #45 / 80)
3. Dimension guardrails (ratio / per_share / monetary / share / yoy / neutral)
4. Controlled LLM row_id selection (authorized, no regex veto, metadata-only,
   match_type=none refusal, wrong-dimension block, unauthorized 0 outbound calls)
5. Multi-operand bilingual/traditional calculations & same-year restatement diff
6. fallback_eligible / fallback_block_reason handoff contract for Phase 3
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app.core.config import get_settings
from app.rag.documents import assistance
from app.rag.documents import query as disclosure_query
from app.rag.documents.assistance import coarse_rank_rows, is_authorized, to_simplified
from app.rag.documents.query import (
    _matches_dimension,
    _question_dimension,
    _unit_dimension,
    answer_disclosure,
)
from evaluation.harness import InMemoryDisclosureCatalog


def _make_row(
    idx: int,
    metric: str,
    *,
    unit: str = "百万元",
    value: str = "100",
    year: int = 2024,
    period: str = "2024年",
    scope: str = "合并",
    section: str = "合并利润表",
    version_tag: str = "",
    prediction: bool = False,
    uncertain: bool = False,
    company: str = "测试样本公司",
    doc_id: str = "doc1",
    authorized: bool = True,
) -> dict:
    return {
        "ordinal": idx,
        "year": year,
        "period": period,
        "metric": metric,
        "section": section,
        "scope": scope,
        "unit": unit,
        "value": value,
        "raw": value,
        "version_tag": version_tag,
        "restated": version_tag == "after_restatement",
        "prediction": prediction,
        "uncertain": uncertain,
        "location": {"kind": "html", "table": 1, "row": idx + 1, "col": 2},
        "document": {
            "id": doc_id,
            "filename": "sample_2024.html",
            "company": company,
            "metadata": {
                "report_date": "2025-03-01",
                "report_year": 2024,
                "external_text_review": authorized,
            },
        },
    }


# ---------------------------------------------------------------------------
# 1. Bilingual & Traditional/Simplified local matching
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "table_metric", "unit", "value", "expected"), [
    ("测试公司2024年Net revenue是多少？", "营业收入", "亿元", "120", "120亿元"),
    ("测试公司2024年Operating income是多少？", "經營盈利", "百万港元", "450", "450百万港元"),
    ("测试公司2024年經營盈利是多少？", "Operating profit", "百万美元", "88", "88百万美元"),
    (
        "测试公司2024年歸屬於母公司所有者的淨利潤是多少？",
        "归属于母公司所有者的净利润",
        "亿元",
        "36.5",
        "36.5亿元",
    ),
    (
        "测试公司2024年Cash and cash equivalents是多少？",
        "現金及現金等價物",
        "百万港元",
        "9800",
        "9800百万港元",
    ),
    ("测试公司2024年基本每股盈利是多少？", "Basic EPS", "港元/股", "3.14", "3.14港元/股"),
])
async def test_bilingual_and_traditional_local_matching(
    question: str, table_metric: str, unit: str, value: str, expected: str,
) -> None:
    catalog = InMemoryDisclosureCatalog()
    html = f"""<h2>合并利润表</h2><p>单位：{unit}</p>
    <table><tr><th>项目</th><th>2024年</th></tr>
    <tr><td>{table_metric}</td><td>{value}</td></tr></table>"""
    catalog.import_bytes(
        "report_2024.html",
        html.encode("utf-8"),
        {"company": "测试公司", "report_date": "2025-03-01", "report_year": 2024},
    )
    # Force unit on per-share row if needed (table extractor also handles /股).
    if "/股" in unit:
        for row in catalog.values:
            row["unit"] = unit
    with catalog.patch_disclosure_query():
        result = await answer_disclosure(question, catalog.documents)
    assert result["status"] == "done", result
    assert expected in result["answer"]
    assert result["fallback_eligible"] is False
    assert result["fallback_block_reason"] == ""


def test_to_simplified_normalizes_financial_terms() -> None:
    assert to_simplified("歸屬於母公司所有者的淨利潤") == "归属于母公司所有者的净利润"
    assert to_simplified("經營盈利（％）") == "经营盈利(%)"
    assert to_simplified("現金及現金等價物") == "现金及现金等价物"


# ---------------------------------------------------------------------------
# 2. Coarse ranking scores ALL rows (no 32-row truncation!)
# ---------------------------------------------------------------------------
def test_coarse_ranking_recalls_row_45_of_80() -> None:
    rows = [_make_row(i, f"未相关附注项目_{i:02d}") for i in range(1, 81)]
    # Place the semantically matching row strictly past the old 32-row cutoff (row #45).
    rows[44] = _make_row(45, "無形資產攤銷開支", section="附注说明", value="777")
    ranked = coarse_rank_rows("2024年无形资产摊销开支是多少？", rows, top_k=24)
    assert len(ranked) == 24
    assert any(r["ordinal"] == 45 for r in ranked)
    assert ranked[0]["ordinal"] == 45


# ---------------------------------------------------------------------------
# 3. Dimension guardrails
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "op", "expected"), [
    ("2024年毛利率是多少？", "", "ratio"),
    ("2024年资产负债率是多少？", "", "ratio"),
    ("2024年净息差是多少？", "", "ratio"),
    ("2024年不良率是多少？", "", "ratio"),
    ("2024年利息保障倍数是多少？", "", "ratio"),
    ("2024年营业收入率是多少？", "", "ratio"),
    ("2024年基本每股收益是多少？", "", "per_share"),
    ("2024年Basic EPS是多少？", "", "per_share"),
    ("2024年ROE是多少？", "", "ratio"),
    ("2024年Revenue是多少？", "", "monetary"),
    ("2024年营业收入是多少？", "", "monetary"),
    ("2024年归母净利润是多少？", "", "monetary"),
    ("2024年营业收入同比增长率是多少？", "yoy", "monetary"),
    ("2024年毛利率同比增长多少？", "yoy", "ratio"),
    ("2024年营业成本占营业收入的比例？", "share", "monetary"),
    ("2024年股东应占净利润是多少？", "", "monetary"),
    ("2024年Number of shares (in m)是多少？", "", "any"),
    ("2023年第4季度Net debt/EBITDA是多少？", "", "any"),
])
def test_question_dimension_classification(question: str, op: str, expected: str) -> None:
    assert _question_dimension(question, op) == expected


def test_unit_dimension_compatibility() -> None:
    assert _unit_dimension("亿元") == "monetary"
    assert _unit_dimension("百万美元") == "monetary"
    assert _unit_dimension("百万港元") == "monetary"
    assert _unit_dimension("百万欧元") == "monetary"
    assert _unit_dimension("%") == "ratio"
    assert _unit_dimension("％") == "ratio"
    assert _unit_dimension("倍") == "ratio"
    assert _unit_dimension("个百分点") == "ratio"
    assert _unit_dimension("元/股") == "per_share"
    assert _unit_dimension("元／股") == "per_share"
    assert _unit_dimension("百万股") == "other"

    assert _matches_dimension({"unit": "亿元"}, "ratio") is False
    assert _matches_dimension({"unit": "元/股"}, "ratio") is False
    assert _matches_dimension({"unit": "%"}, "ratio") is True
    assert _matches_dimension({"unit": "倍"}, "ratio") is True

    assert _matches_dimension({"unit": "亿元"}, "per_share") is False
    assert _matches_dimension({"unit": "%"}, "per_share") is False
    assert _matches_dimension({"unit": "元/股"}, "per_share") is True
    assert _matches_dimension({"unit": "港元／股"}, "per_share") is True

    assert _matches_dimension({"unit": "%"}, "monetary") is False
    assert _matches_dimension({"unit": "％"}, "monetary") is False
    assert _matches_dimension({"unit": "倍"}, "monetary") is False
    assert _matches_dimension({"unit": "个百分点"}, "monetary") is False
    assert _matches_dimension({"unit": "元/股"}, "monetary") is False
    assert _matches_dimension({"unit": "百万港元"}, "monetary") is True


async def test_dimension_guardrail_blocks_wrong_unit_rows_locally() -> None:
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2024年</th></tr>
      <tr><td>营业收入</td><td>500</td></tr>
      <tr><td>毛利</td><td>120</td></tr>
      <tr><td>收益</td><td>80</td></tr>
    </table>"""
    catalog.import_bytes(
        "dim_test.html",
        html.encode("utf-8"),
        {"company": "甲样本公司", "report_date": "2025-03-01", "report_year": 2024},
    )
    with catalog.patch_disclosure_query():
        # Asking for ratio "营业收入率" must NOT match monetary "营业收入" (500亿元)
        r1 = await answer_disclosure("甲样本公司2024年营业收入率是多少？", catalog.documents)
        assert r1["status"] == "insufficient" and "500亿元" not in r1["answer"]
        # Asking for ratio "毛利率" must NOT match monetary "毛利" (120亿元)
        r2 = await answer_disclosure("甲样本公司2024年毛利率是多少？", catalog.documents)
        assert r2["status"] == "insufficient" and "120亿元" not in r2["answer"]
        # Asking for per_share "基本每股收益" must NOT match monetary "收益" (80亿元)
        r3 = await answer_disclosure("甲样本公司2024年基本每股收益是多少？", catalog.documents)
        assert r3["status"] == "insufficient" and "80亿元" not in r3["answer"]


async def test_share_calculation_allows_monetary_and_single_ratio_lookup() -> None:
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2024年</th></tr>
      <tr><td>营业收入</td><td>120</td></tr>
      <tr><td>营业成本</td><td>60</td></tr>
      <tr><td>海外收入占比（%）</td><td>25</td></tr>
    </table>"""
    catalog.import_bytes(
        "share_test.html",
        html.encode("utf-8"),
        {"company": "乙样本公司", "report_date": "2025-03-01", "report_year": 2024},
    )
    with catalog.patch_disclosure_query():
        calc = await answer_disclosure(
            "乙样本公司2024年营业成本占营业收入的比例是多少？", catalog.documents,
        )
        assert calc["status"] == "done", calc
        assert "60 ÷ 120 = 50%" in calc["answer"]
        direct = await answer_disclosure(
            "乙样本公司2024年海外收入占比是多少？", catalog.documents,
        )
        assert direct["status"] == "done", direct
        assert "25%" in direct["answer"]


# ---------------------------------------------------------------------------
# 4. Controlled LLM row_id selection & authorization guardrails
# ---------------------------------------------------------------------------
async def test_authorized_llm_row_selection_no_regex_veto_and_metadata_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：百万元</p>
    <table>
      <tr><th>项目</th><th>2024年</th></tr>
      <tr><td>客户履约核心服务报酬</td><td>987654321</td></tr>
      <tr><td>其他辅助披露项目</td><td>111222</td></tr>
    </table>"""
    catalog.import_bytes(
        "auth_llm.html",
        html.encode("utf-8"),
        {
            "company": "丙样本公司",
            "report_date": "2025-03-01",
            "report_year": 2024,
            "external_text_review": True,
        },
    )
    captured_prompts: list[str] = []

    def fake_ask(prompt: str) -> str:
        captured_prompts.append(prompt)
        payload = json.loads(prompt.splitlines()[-1])
        by_metric = {c["metric"]: c["id"] for c in payload["candidates"]}
        return json.dumps({
            "selected_ids": [by_metric["客户履约核心服务报酬"]],
            "match_type": "exact_or_translation",
            "missing": "",
        })

    with catalog.patch_disclosure_query(), patch.object(assistance, "_ask", fake_ask):
        # "核心服务收入" does NOT regex-match "客户履约核心服务报酬" — LLM selects ID 1.
        result = await answer_disclosure(
            "丙样本公司2024年核心服务收入是多少？", catalog.documents,
        )
    assert len(captured_prompts) == 1
    # Strict privacy check: raw numeric value MUST NOT appear in outbound prompt!
    assert "987654321" not in captured_prompts[0]
    assert "111222" not in captured_prompts[0]
    assert "客户履约核心服务报酬" in captured_prompts[0]
    # Accepted WITHOUT regex metric_keys veto!
    assert result["status"] == "done", result
    assert "987654321百万元" in result["answer"]
    assert any(step["node"] == "disclosure_semantic_select" for step in result.get("trace", []))


async def test_authorized_llm_no_match_and_wrong_dimension_are_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：百万元</p>
    <table>
      <tr><th>项目</th><th>2024年</th></tr>
      <tr><td>其他经营收益</td><td>300</td></tr>
      <tr><td>有效税率（%）</td><td>15</td></tr>
    </table>"""
    catalog.import_bytes(
        "guard_llm.html",
        html.encode("utf-8"),
        {
            "company": "丁样本公司",
            "report_date": "2025-03-01",
            "report_year": 2024,
            "external_text_review": True,
        },
    )
    assert is_authorized(catalog.documents) is True

    # Case A: match_type == "none" refuses cleanly without substitution
    def ask_none(prompt: str) -> str:
        return json.dumps({"selected_ids": [1], "match_type": "none", "missing": "metric"})

    with catalog.patch_disclosure_query(), patch.object(assistance, "_ask", ask_none):
        res_none = await answer_disclosure("丁样本公司2024年核心云收入是多少？", catalog.documents)
    assert res_none["status"] == "insufficient"
    assert "300百万元" not in res_none["answer"]
    assert res_none["fallback_eligible"] is True
    assert res_none["fallback_block_reason"] == ""

    # Case B: LLM tries to return a monetary row ID for a ratio question -> blocked by guardrail!
    # Also note: the monetary row isn't even sent into the ratio-filtered candidate list!
    captured: list[str] = []

    def ask_wrong_dim(prompt: str) -> str:
        captured.append(prompt)
        return json.dumps({
            "selected_ids": [1],
            "match_type": "exact_or_translation",
            "missing": "",
        })

    # Table has NO matching ratio row if we ask for monetary metric while only ratio exists
    cat2 = InMemoryDisclosureCatalog()
    cat2.import_bytes(
        "only_ratio.html",
        """<h2>财务比率</h2><table><tr><th>项目</th><th>2024年</th></tr>
        <tr><td>毛利率（%）</td><td>28</td></tr></table>""".encode(),
        {
            "company": "戊样本公司",
            "report_date": "2025-03-01",
            "report_year": 2024,
            "external_text_review": True,
        },
    )
    with cat2.patch_disclosure_query(), patch.object(assistance, "_ask", ask_wrong_dim):
        # Asking for monetary "毛利" when only ratio "毛利率（%）" exists:
        res_dim = await answer_disclosure("戊样本公司2024年毛利是多少？", cat2.documents)
    assert res_dim["status"] == "insufficient"
    assert "28%" not in res_dim["answer"]
    assert captured == []  # Hard dimension filter excluded it before even calling LLM!

    # Direct defense-in-depth check: even if a monetary row somehow snuck into selection,
    # query rejects it when dimension is ratio.
    with catalog.patch_disclosure_query(), patch.object(
        disclosure_query, "select_candidate_rows",
    ) as mocked_select:
        mocked_select.return_value = {
            "selected_ids": [1],
            "match_type": "exact_or_translation",
            "missing": "",
            "selected_rows": [catalog.values[0]],  # monetary 300百万元!
            "candidates_total": 2,
            "candidates_sent": 2,
        }
        res_dd = await answer_disclosure("丁样本公司2024年不良率是多少？", catalog.documents)
    assert res_dd["status"] == "insufficient"
    assert "300百万元" not in res_dd["answer"]
    # Monetary row was already excluded by hard dimension filter before calling selector.
    assert mocked_select.await_count == 1
    assert all(r["unit"] != "百万元" for r in mocked_select.await_args.args[1])


async def test_unauthorized_document_makes_zero_outbound_llm_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th></tr>
    <tr><td>营业收入</td><td>120</td></tr></table>"""
    catalog.import_bytes(
        "unauth.html",
        html.encode("utf-8"),
        {"company": "己样本公司", "report_date": "2025-03-01", "report_year": 2024},
    )
    calls = 0

    def fail_if_called(prompt: str) -> str:
        nonlocal calls
        calls += 1
        raise AssertionError("Unauthorized document MUST NOT call external LLM!")

    with catalog.patch_disclosure_query(), patch.object(assistance, "_ask", fail_if_called):
        # Missing metric
        r1 = await answer_disclosure("己样本公司2024年主营业务收入是多少？", catalog.documents)
        # Missing multi-operand calculation
        r2 = await answer_disclosure(
            "己样本公司2024年营业收入减去未知成本是多少？", catalog.documents,
        )
    assert calls == 0
    assert r1["status"] == "insufficient"
    assert r1["fallback_eligible"] is False
    assert r1["fallback_block_reason"] == "unauthorized"
    assert r2["status"] == "insufficient"
    assert r2["fallback_eligible"] is False
    assert r2["fallback_block_reason"] == "unauthorized"


# ---------------------------------------------------------------------------
# 5. Multi-operand bilingual/traditional & same-year restatement diff
# ---------------------------------------------------------------------------
async def test_multi_operand_same_year_restatement_and_llm_operand_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>合并更正报表</h2><p>单位：百万元</p>
    <table>
      <tr><th>项目</th><th>2024年更正前</th><th>2024年更正后</th></tr>
      <tr><td>營業收入</td><td>1000</td><td>1080</td></tr>
      <tr><td>Operating cost</td><td>600</td><td>620</td></tr>
    </table>"""
    catalog.import_bytes(
        "restated.html",
        html.encode("utf-8"),
        {
            "company": "庚样本公司",
            "report_date": "2025-03-01",
            "report_year": 2024,
            "external_text_review": True,
        },
    )
    with catalog.patch_disclosure_query():
        # Same-year restatement diff in Traditional Chinese
        diff = await answer_disclosure(
            "庚样本公司2024年更正後營業收入減更正前營業收入是多少？", catalog.documents,
        )
        assert diff["status"] == "done", diff
        assert "1080 − 1000 = 80百万元" in diff["answer"]

    # LLM operand selection for non-alias custom terms in LLM_MODE=real
    monkeypatch.setattr(get_settings(), "llm_mode", "real")
    cat2 = InMemoryDisclosureCatalog()
    cat2.import_bytes(
        "custom_ops.html",
        """<h2>合并利润表</h2><p>单位：百万元</p>
        <table>
          <tr><th>项目</th><th>2024年</th></tr>
          <tr><td>平台主营商品交易总额折算净额</td><td>500</td></tr>
          <tr><td>渠道履约直接开支项目</td><td>180</td></tr>
        </table>""".encode(),
        {
            "company": "辛样本公司",
            "report_date": "2025-03-01",
            "report_year": 2024,
            "external_text_review": True,
        },
    )

    def ask_ops(prompt: str) -> str:
        # Verify metadata only — no raw numbers sent.
        assert "500" not in prompt and "180" not in prompt
        payload = json.loads(prompt.splitlines()[-1])
        by_metric = {c["metric"]: c["id"] for c in payload["candidates"]}
        return json.dumps({
            "selected_ids": [
                by_metric["平台主营商品交易总额折算净额"],
                by_metric["渠道履约直接开支项目"],
            ],
            "match_type": "exact_or_translation",
            "missing": "",
        })

    with cat2.patch_disclosure_query(), patch.object(assistance, "_ask", ask_ops):
        sub = await answer_disclosure(
            "辛样本公司2024年平台净收入减去渠道直接成本是多少？", cat2.documents,
        )
    assert sub["status"] == "done", sub
    assert "500 − 180 = 320百万元" in sub["answer"]


# ---------------------------------------------------------------------------
# 6. fallback_eligible / fallback_block_reason handoff matrix
# ---------------------------------------------------------------------------
async def test_fallback_eligibility_matrix() -> None:
    def _build(authorized: bool) -> InMemoryDisclosureCatalog:
        cat = InMemoryDisclosureCatalog()
        html = """<h2>合并利润表</h2><p>单位：亿元</p>
        <table>
          <tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
          <tr><td>营业收入</td><td>120</td><td>100</td></tr>
          <tr><td>未分类调节项</td><td>-20</td><td>-10</td></tr>
        </table>"""
        cat.import_bytes(
            "matrix.html",
            html.encode("utf-8"),
            {
                "company": "壬样本公司",
                "report_date": "2025-03-01",
                "report_year": 2024,
                "external_text_review": authorized,
            },
        )
        return cat

    auth_cat = _build(authorized=True)
    unauth_cat = _build(authorized=False)

    with auth_cat.patch_disclosure_query():
        # Answered -> not eligible
        done = await answer_disclosure("壬样本公司2024年营业收入是多少？", auth_cat.documents)
        assert done["status"] == "done"
        assert done["fallback_eligible"] is False and done["fallback_block_reason"] == ""

        # Missing metric within report year -> eligible!
        missing = await answer_disclosure("壬样本公司2024年商誉是多少？", auth_cat.documents)
        assert missing["status"] == "insufficient"
        assert missing["fallback_eligible"] is True and missing["fallback_block_reason"] == ""

        # Attribution miss ("所引材料未说明原因") on authorized doc -> eligible!
        reason = await answer_disclosure("壬样本公司2024年营业收入为什么增长？", auth_cat.documents)
        assert reason["status"] == "insufficient"
        assert "所引材料未说明原因" in reason["evidence_gap"]
        assert reason["fallback_eligible"] is True and reason["fallback_block_reason"] == ""

        # Future actual year beyond report_year -> blocked!
        future = await answer_disclosure("壬样本公司2026年实际营业收入是多少？", auth_cat.documents)
        assert future["status"] == "insufficient"
        assert future["fallback_eligible"] is False
        assert future["fallback_block_reason"] == "future_period_out_of_range"

        # Self-forecast request -> blocked!
        fc = await answer_disclosure("请帮我预测壬样本公司2026年营业收入", auth_cat.documents)
        assert fc["status"] == "insufficient"
        assert fc["fallback_eligible"] is False
        assert fc["fallback_block_reason"] == "self_forecast"

        # Unsupported operation -> blocked!
        qoq = await answer_disclosure("壬样本公司2024年营业收入环比增长多少？", auth_cat.documents)
        assert qoq["status"] == "insufficient"
        assert qoq["fallback_eligible"] is False
        assert qoq["fallback_block_reason"] == "unsupported_operation"

        # Ambiguous negative sign -> blocked!
        neg = await answer_disclosure(
            "壬样本公司2024年营业收入减去未分类调节项是多少？", auth_cat.documents,
        )
        assert neg["status"] == "insufficient"
        assert neg["fallback_eligible"] is False
        assert neg["fallback_block_reason"] == "ambiguous_negative_sign"

        # Empty documents -> blocked!
        nodoc = await answer_disclosure("壬样本公司2024年营业收入是多少？", [])
        assert nodoc["status"] == "insufficient"
        assert nodoc["fallback_eligible"] is False
        assert nodoc["fallback_block_reason"] == "missing_document"

    with unauth_cat.patch_disclosure_query():
        unauth_miss = await answer_disclosure("壬样本公司2024年商誉是多少？", unauth_cat.documents)
        assert unauth_miss["status"] == "insufficient"
        assert unauth_miss["fallback_eligible"] is False
        assert unauth_miss["fallback_block_reason"] == "unauthorized"

        unauth_reason = await answer_disclosure(
            "壬样本公司2024年营业收入为什么增长？", unauth_cat.documents,
        )
        assert unauth_reason["status"] == "insufficient"
        assert unauth_reason["fallback_eligible"] is False
        assert unauth_reason["fallback_block_reason"] == "unauthorized"
