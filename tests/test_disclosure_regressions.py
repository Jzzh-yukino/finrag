"""Regression checks for disclosure parsing, local answers and scoped retrieval."""
from __future__ import annotations

from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook

from app.core.config import get_settings
from app.rag import graph, store
from app.rag.documents import assistance
from app.rag.documents.query import answer_disclosure
from evaluation.harness import InMemoryDisclosureCatalog


def _catalog(rows: str) -> InMemoryDisclosureCatalog:
    catalog = InMemoryDisclosureCatalog()
    html = f"""<h2>合并资产负债表</h2><p>单位：千元</p>
    <table><tr><th>项目</th><th>2024年</th></tr>{rows}</table>"""
    catalog.import_bytes("annual.html", html.encode(), {"company": "甲公司"})
    return catalog


@pytest.mark.parametrize("term", ["余额", "金额"])
async def test_fragment_is_not_an_indicator(term):
    catalog = _catalog("<tr><td>額</td><td>87</td></tr>")
    with catalog.patch_disclosure_query():
        result = await answer_disclosure(f"2024年合并合同负债{term}是多少？", catalog.documents)
    assert result["status"] == "insufficient"
    assert "87" not in result["answer"]
    assert catalog.values[0]["uncertain"]  # No numeric table chunk for the fallback either.


async def test_same_document_conflict_blocks_fallback_and_preserves_evidence():
    catalog = _catalog(
        "<tr><td>存货</td><td>80</td></tr></table>"
        "<p>单位：千元</p><table><tr><th>项目</th><th>2024年</th></tr>"
        "<tr><td>存货</td><td>90</td></tr>"
    )
    catalog.documents[0]["metadata"]["external_text_review"] = True
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年合并存货是多少？", catalog.documents)
    assert result["status"] == "insufficient"
    assert not result["fallback_eligible"]
    assert result["fallback_block_reason"] == "disclosure_conflict"
    assert {c["location"]["table"] for c in result["retrieved"]} == {1, 2}


async def test_conflicting_calculation_operand_cannot_trigger_fallback():
    catalog = _catalog(
        "<tr><td>总资产</td><td>80</td></tr><tr><td>总资产</td><td>90</td></tr>"
        "<tr><td>总负债</td><td>10</td></tr>"
    )
    catalog.documents[0]["metadata"]["external_text_review"] = True
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年合并总资产减去总负债是多少？", catalog.documents)
    assert result["status"] == "insufficient"
    assert result["fallback_block_reason"] == "disclosure_conflict"


def test_subsidiary_notes_do_not_inherit_group_scope_from_title_or_metadata():
    html = """<h2>合并资产负债表</h2><p>单位：千元</p>
    <table><tr><th>项目</th><th>2024年</th></tr><tr><td>流动资产</td><td>500</td></tr></table>
    <h2>合并财务报表附注</h2><p>下表列示了上述子公司合并财务报表的主要财务信息。</p>
    <p>单位：千元</p><table><tr><th>项目</th><th>2024年</th></tr>
    <tr><td>流动资产</td><td>72</td></tr></table>"""
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("report.html", html.encode(), {"scope": "合并"})
    assert [(r["value"], r["scope"]) for r in catalog.values] == [("500", "合并"), ("72", "")]


def test_group_worksheet_title_is_evidence_only_for_financial_statements():
    book = Workbook()
    for i, title in enumerate(["Example Group – Balance sheet", "Example Group – Sales by region",
                               "Parent company balance sheet"]):
        sheet = book.active if not i else book.create_sheet()
        sheet.title = f"sheet{i}"
        sheet.append([title])
        sheet.append(["Million €", 2024])
        sheet.append(["Total assets", 42])
    data = BytesIO()
    book.save(data)
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("annual.xlsx", data.getvalue(), {})
    assert [r["scope"] for r in catalog.values] == ["合并", "", "母公司"]
    assert {"kind": "excel", "sheet": "sheet0", "cell": "A1"} in (
        catalog.values[0]["location"]["headers"]
    )


async def test_correction_infers_group_only_from_consolidation_rows_with_locations():
    html = """<p>单位：元</p><table>
    <tr><th>项目</th><th colspan="2">2024 年 12 月31 日和 2024 年年度</th></tr>
    <tr><td></td><th>更正前</th><th>更正后</th></tr>
    <tr><td>营业收入</td><td>11</td><td>18</td></tr>
    <tr><td>归属于母公司所有者权益合计</td><td>7</td><td>8</td></tr>
    <tr><td>少数股东权益</td><td>2</td><td>3</td></tr></table>"""
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("correction.html", html.encode(), {"document_type": "correction"})
    row = catalog.values[1]
    assert row["scope"] == "合并"
    assert {4, 5} <= {h.get("row") for h in row["location"]["headers"]}
    with catalog.patch_disclosure_query():
        answer = await answer_disclosure("2024年度合并营业收入更正后是多少？", catalog.documents)
    assert answer["status"] == "done" and "18元" in answer["answer"]
    other = InMemoryDisclosureCatalog()
    other.import_bytes("correction.html", html.replace("少数股东权益", "其他权益").encode(), {})
    assert not other.values[1]["scope"]


@pytest.mark.parametrize("declaration", [
    "FORM 10-K", "Form 10-Q", "All amounts are presented in U.S. dollars unless otherwise stated.",
])
def test_document_currency_and_scale_are_both_locatable(declaration):
    html = f"""<p>{declaration}</p><h2>Consolidated Balance Sheets</h2>
    <table><tr><td>(In millions)</td><td>2024</td></tr>
    <tr><td>Cash</td><td>$12</td></tr><tr><td>Inventories</td><td>8</td></tr></table>"""
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("filing.html", html.encode(), {})
    row = catalog.values[-1]
    assert row["unit"] == "百万美元" and row["value"] == "8"
    headers = row["location"]["headers"]
    assert any(h.get("block") == 1 and h.get("selector") for h in headers)
    assert any(h.get("row") == 1 and h.get("column") == 1 for h in headers)
    if declaration.startswith(("FORM", "Form")):
        assert any(h.get("row") == 2 and h.get("column") == 2 for h in headers)


@pytest.mark.parametrize(("head", "legend", "marker", "unit"), [
    ("<p>We paid in U.S. dollars.</p>", "(In millions)", "$", ""),
    ("<p hidden>Form 10-K</p>", "(In millions)", "$", ""),
    ("<p>Form 10-Q</p>", "(In millions)", "", ""),
    ("<p>Form 10-K</p>", "(In millions)", "CA$", ""),
    ("<p>Form 10-K</p><p>All amounts in Canadian dollars.</p>", "(In millions)", "$", ""),
    ("<p>Form 10-K</p>", "Million €", "", "百万欧元"),
    ("<p>FORM 10-K</p>", "Years Ended (In Millions, Except Per Share Amounts)", "$", "百万美元"),
    ("<p>Form 10-Q</p>", "(millions of dollars, unless noted)", "", "百万美元"),
])
def test_sec_merged_header_and_separate_statement_heading(head, legend, marker, unit):
    html = f"""{head}<table><tr><td colspan="3">Consolidated Statements of Operations</td></tr></table>
    <table><tr><th colspan="2">{legend}</th><th colspan="2">Dec 28, 2024</th></tr>
    <tr><td colspan="2">Net revenue</td><td>{marker}</td><td>300</td></tr></table>"""
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("filing.html", html.encode(), {})
    row = catalog.values[-1]
    assert (row["scope"], row["unit"]) == ("合并", unit)
    assert any(h.get("table") == 1 for h in row["location"]["headers"])


@pytest.mark.parametrize(("caption", "year", "expected"), [
    ("Year Ended", "December 28, 2024", "2024 财年（截至12月28日）"),
    ("Three Months Ended March 31,", "2025", "2025 年（截至3月31日的单季）"),
])
def test_sec_captions_keep_period_kind_and_usd(caption, year, expected):
    html = f"""<div>FORM 10-Q</div><div>Consolidated Statements of Operations</div>
    <table><tr><th rowspan="2">(millions of dollars)</th><th colspan="2">{caption}</th></tr>
    <tr><th colspan="2">{year}</th></tr>
    <tr><td>Net revenue</td><td>$</td><td>55</td></tr></table>"""
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("filing.html", html.encode(), {})
    row = catalog.values[0]
    assert (row["period"], row["unit"]) == (expected, "百万美元")
    assert any(h.get("row") == 1 and h.get("column") == 2 for h in row["location"]["headers"])


@pytest.mark.parametrize(("question", "english"), [
    ("2024年末合并商誉是多少？", "goodwill"),
    ("2024年合并研发费用是多少？", "research and development"),
    ("2024年集团销售收入是多少？", "sales"),
    ("2025年第一季度合并营业利润是多少？", "operating profit"),
    ("2024年经营活动产生的现金流量净额是多少？", "net cash from operating activities"),
    ("2024年現金及現金等價物是多少？", "cash and cash equivalents"),
])
async def test_scoped_fallback_finds_english_evidence(monkeypatch, question, english):
    async def search(query, *, document_id, as_of_date, **kwargs):
        assert document_id == "original" and as_of_date.isoformat() == "2025-06-30"
        assert question in query
        if english not in kwargs["english_terms"]:
            return []
        return [{"document_id": document_id, "text": english, "external_text_review": True}]

    monkeypatch.setattr(graph, "hybrid_search", search)
    state = {
        "question": question, "document_id": "original", "as_of_date": "2025-06-30",
        "disclosure_documents": [{"id": "original", "metadata": {"external_text_review": True}}],
    }
    result = await graph.disclosure_fallback_rag(state)
    assert result["retrieved"][0]["text"] == english
    assert state["question"] == question


async def test_english_phrase_survives_high_scoring_issuer_and_year_hits(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "fusion_strategy", "rrf")
    monkeypatch.setattr(settings, "embedding_mode", "mock")
    monkeypatch.setattr(settings, "retrieve_top_k", 3)
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value={}))
    common = {"document_id": "doc", "source": "report", "external_text_review": True, "score": 1}
    distractors = [{**common, "text": "2024 Revenue", "chunk_index": i} for i in range(10)]
    monkeypatch.setattr(store, "vector_search", AsyncMock(return_value=distractors))

    async def keyword_search(query, **filters):
        assert filters["document_id"] == "doc" and filters["years"] == [2024]
        assert filters["as_of_date"].isoformat() == "2025-04-30"
        if query == "goodwill":
            return [{**common, "text": "Goodwill 2024: USD 67 million", "chunk_index": 20}]
        return distractors

    monkeypatch.setattr(store, "keyword_search", keyword_search)
    result = await graph.disclosure_fallback_rag({
        "question": "2024年合并商誉是多少？", "document_id": "doc", "as_of_date": "2025-04-30",
        "disclosure_documents": [{"id": "doc", "metadata": {"external_text_review": True}}],
    })
    hits = result["retrieved"]
    assert any("Goodwill" in hit["text"] for hit in hits)
    assert len({hit["chunk_index"] for hit in hits}) == len(hits) == 3


def test_document_scope_propagates_only_to_unambiguous_companion_statements():
    book = Workbook()
    for i, title in enumerate(["Example Group – Balance Sheet", "Statement of income",
                               "Revenue by segment"]):
        sheet = book.active if not i else book.create_sheet()
        sheet.title = f"sheet{i}"
        sheet.append([title])
        sheet.append(["Million €", 2024])
        sheet.append(["Revenue", 31])
    for mixed in [False, True]:
        if mixed:
            book.worksheets[2]["A1"] = "Parent company balance sheet"
        data = BytesIO()
        book.save(data)
        catalog = InMemoryDisclosureCatalog()
        catalog.import_bytes("statements.xlsx", data.getvalue(), {})
        group, companion, detail = catalog.values
        assert group["scope"] == "合并"
        assert companion["scope"] == ("" if mixed else "合并")
        assert detail["scope"] == ("母公司" if mixed else "")
        if not mixed:
            assert {"kind": "excel", "sheet": "sheet0", "cell": "A1"} in (
                companion["location"]["headers"]
            )


async def test_english_search_keeps_existing_top_hit_and_citation_order(monkeypatch):
    monkeypatch.setattr(get_settings(), "embedding_mode", "mock")
    monkeypatch.setattr(get_settings(), "retrieve_top_k", 3)
    hits = [{"source": "report", "document_id": "doc", "external_text_review": True,
             "text": label, "chunk_index": i, "score": 1 - i / 10}
            for i, label in enumerate(["Goodwill 2024", "Assets 2024", "Equity 2024"])]
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value={}))
    monkeypatch.setattr(store, "vector_search", AsyncMock(return_value=hits))
    monkeypatch.setattr(store, "keyword_search", AsyncMock(return_value=hits))
    result = await graph.disclosure_fallback_rag({
        "question": "2024年商誉是多少？", "document_id": "doc",
        "disclosure_documents": [{"id": "doc", "metadata": {"external_text_review": True}}],
    })
    assert [(r["citation_id"], r["chunk_index"]) for r in result["retrieved"]] == [
        ("c1", 0), ("c2", 1), ("c3", 2),
    ]


async def test_semantic_operands_cannot_replace_group_with_parent_values(monkeypatch):
    catalog = InMemoryDisclosureCatalog()
    html = """<h2>母公司资产负债表</h2><p>单位：万元</p><table>
    <tr><th>项目</th><th>2024年</th></tr><tr><td>流动资产</td><td>88</td></tr>
    <tr><td>流动负债</td><td>63</td></tr></table>"""
    catalog.import_bytes("annual.html", html.encode(), {"external_text_review": True})
    monkeypatch.setattr(get_settings(), "embedding_mode", "mock")
    monkeypatch.setattr(get_settings(), "llm_mode", "real")

    class Selector:
        def generate(self, prompt, **kwargs):
            return '{"match_type":"exact_or_translation","selected_ids":[1,2],"missing":""}'

    monkeypatch.setattr(assistance, "get_llm", Selector)
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年合并流动资产减去流动负债是多少？", catalog.documents)
    assert result["status"] == "insufficient"
    assert not result["retrieved"]


async def test_comparison_word_in_company_name_preserves_year_order():
    catalog = _catalog("<tr><td>营业收入</td><td>85</td></tr>")
    catalog.values.append({**catalog.values[0], "year": 2023, "period": "2023年", "value": "60"})
    with catalog.patch_disclosure_query():
        for question in ("比特公司2024年营业收入比2023年增加了多少？",
                         "较2023年，2024年营业收入增加了多少？"):
            result = await answer_disclosure(question, catalog.documents)
            assert "85 − 60 = 25千元" in result["answer"]


async def test_inventory_change_is_not_the_closing_balance():
    catalog = _catalog("<tr><td>Inventories</td><td>90</td></tr>"
                       "<tr><td>Changes in inventories</td><td>-12</td></tr>")
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年存货变动对现金流的影响是多少？", catalog.documents)
        assert "Changes in inventories为 -12千元" in result["answer"]
        catalog.values.pop()
        result = await answer_disclosure("2024年存货变动对现金流的影响是多少？", catalog.documents)
        assert result["status"] == "insufficient"


async def test_adjusted_parent_profit_requires_the_specified_basis():
    catalog = _catalog("<tr><td>净利润</td><td>51</td></tr>"
                       "<tr><td>归属于母 公司所有者的 净利润（扣非 前）</td><td>45</td></tr>"
                       "<tr><td>归属于母 公司所有者的 净利润（扣非 后）</td><td>41</td></tr>")
    with catalog.patch_disclosure_query():
        for basis, expected in (("后", "41千元"), ("前", "45千元")):
            result = await answer_disclosure(f"2024年扣非{basis}归母净利润是多少？", catalog.documents)
            assert expected in result["answer"]
        catalog.values.pop()
        result = await answer_disclosure("2024年扣非后归母净利润是多少？", catalog.documents)
        assert result["status"] == "insufficient"


@pytest.mark.parametrize(("amount", "expected"), [(1, "16.67%"), (3, "50.00%")])
async def test_share_respects_requested_decimal_places(amount, expected):
    catalog = _catalog(f"<tr><td>毛利</td><td>{amount}</td></tr>"
                       "<tr><td>营业收入</td><td>6</td></tr>")
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年毛利占营业收入的比例是多少？保留两位小数", catalog.documents)
    assert f" = {expected}" in result["answer"]


async def test_parallel_company_and_consolidated_columns_override_statement_title():
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("dual.html", """<h2>合并及公司利润表</h2><p>单位：千元</p>
    <table><tr><th>项目</th><th>2024年度</th><th>2024年度</th></tr>
    <tr><td></td><th>合并</th><th>公司</th></tr>
    <tr><td>营业利润</td><td>90</td><td>60</td></tr></table>""".encode(), {})
    assert [v["scope"] for v in catalog.values] == ["合并", "母公司"]
    assert all(any(h.get("row") == 2 for h in v["location"]["headers"]) for v in catalog.values)
    with catalog.patch_disclosure_query():
        for scope, expected in (("合并", "90千元"), ("母公司", "60千元")):
            r = await answer_disclosure(f"2024年度{scope}营业利润是多少？", catalog.documents)
            assert r["status"] == "done" and expected in r["answer"]


async def test_inventory_is_bound_to_requested_statement_and_same_table_conflicts_remain():
    catalog = _catalog("<tr><td>Inventories</td><td>73</td></tr>")
    catalog.values.append({**catalog.values[0], "section": "Consolidated Statements of Cash Flows",
                           "value": "-8"})
    with catalog.patch_disclosure_query():
        r = await answer_disclosure("2024财年末合并存货是多少？", catalog.documents)
        assert r["status"] == "done" and "73千元" in r["answer"]
        r = await answer_disclosure("2024年合并现金流量表中Inventories是多少？", catalog.documents)
        assert r["status"] == "done" and "-8千元" in r["answer"]
        catalog.values.append({**catalog.values[0], "value": "81"})
        r = await answer_disclosure("2024财年末合并存货是多少？", catalog.documents)
        assert r["status"] == "insufficient"


async def test_bilingual_duplicate_and_note_suffix_keep_evidence_and_conflicts():
    catalog = _catalog("<tr><td>Inventories 存貨</td><td>81</td></tr>"
                       "<tr><td>Inventories Inventories 存貨 存貨 18 18</td><td>81</td></tr>"
                       "<tr><td>营业收入 十八(3)</td><td>236</td></tr>")
    with catalog.patch_disclosure_query():
        for label, value in (("存货", "81千元"), ("营业收入", "236千元")):
            r = await answer_disclosure(f"2024年合并{label}是多少？", catalog.documents)
            assert r["status"] == "done" and value in r["answer"]
        catalog.values[1]["value"] = "99"
        r = await answer_disclosure("2024年合并存货是多少？", catalog.documents)
        assert r["status"] == "insufficient" and len(r["retrieved"]) == 2


async def test_semantic_equivalents_need_same_disclosed_fact(monkeypatch):
    catalog = _catalog("<tr><td>Trade receivables 贸易应收款项</td><td>72</td></tr>"
                       "<tr><td>Trade receivables</td><td>72</td></tr>")
    catalog.documents[0]["metadata"]["external_text_review"] = True
    monkeypatch.setattr(get_settings(), "embedding_mode", "mock")
    monkeypatch.setattr(get_settings(), "llm_mode", "real")

    class Selector:
        def generate(self, prompt, **kwargs):
            return '{"match_type":"exact_or_translation","selected_ids":[1,2],"missing":""}'

    monkeypatch.setattr(assistance, "get_llm", Selector)
    with catalog.patch_disclosure_query():
        question = "2024年合并贸易应收账项是多少？"
        result = await answer_disclosure(question, catalog.documents)
        assert result["status"] == "done" and "72千元" in result["answer"]
        catalog.values[1]["value"] = "73"
        result = await answer_disclosure(question, catalog.documents)
        assert result["status"] == "insufficient" and not result["fallback_eligible"]


async def test_chinese_year_labels_are_comparable_across_reports_periods():
    catalog = _catalog("<tr><td>营业收入</td><td>65</td></tr>")
    catalog.values[0]["period"] = "二零二四年"
    catalog.values.append({**catalog.values[0], "year": 2023, "period": "二零二三年", "value": "72"})
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年营业收入较2023年变动多少？", catalog.documents)
    assert "65 − 72 = -7千元" in result["answer"]


@pytest.mark.parametrize("dated", [True, False])
async def test_week_based_annual_comparison_requires_matching_table_and_week_cycle(dated):
    catalog = InMemoryDisclosureCatalog()
    header = ("<th>Years Ended (In Millions)</th><th>Dec 28, 2024</th><th>Dec 30, 2023</th>"
              if dated else "<th>项目</th><th>Year ended December 28, 2024</th>"
              "<th>Year ended December 30, 2023</th>")
    catalog.import_bytes("financials.html", f"""<h2>合并利润表</h2><p>单位：千元</p>
    <table><tr>{header}</tr><tr><td>研发费用</td><td>85</td><td>60</td></tr></table>""".encode(), {})
    first, prior = catalog.values
    assert first["period_kind"] == prior["period_kind"] == "year"
    with catalog.patch_disclosure_query():
        q = "2024财年与2023财年的合并研发费用差多少？"
        result = await answer_disclosure(q, catalog.documents)
        assert "85 − 60 = 25千元" in result["answer"]
        prior["location"]["table"] = 2
        assert (await answer_disclosure(q, catalog.documents))["status"] == "insufficient"
        prior["location"]["table"] = 1
        prior.update(period="2023 财年（截至12月20日）", fiscal_year_end="12月20日")
        assert (await answer_disclosure(q, catalog.documents))["status"] == "insufficient"


@pytest.mark.parametrize("phrase", ["比2023年多或少多少", "相对2023年增减多少"])
async def test_directional_change_uses_signed_difference(phrase):
    catalog = _catalog("<tr><td>营业收入</td><td>61</td></tr>")
    catalog.values.append({**catalog.values[0], "year": 2023, "period": "2023年", "value": "80"})
    with catalog.patch_disclosure_query():
        result = await answer_disclosure(f"2024年合并营业收入{phrase}？", catalog.documents)
        assert "61 − 80 = -19千元" in result["answer"]


async def test_statement_total_is_a_line_item_not_a_sum_or_generic_total():
    catalog = _catalog("<tr><td>Total current liabilities</td><td>51</td></tr>"
                       "<tr><td>Total current assets</td><td>80</td></tr>"
                       "<tr><td>合计</td><td>31</td></tr>")
    with catalog.patch_disclosure_query():
        r = await answer_disclosure("2024年末合并流动负债合计是多少？", catalog.documents)
        assert r["status"] == "done" and "51千元" in r["answer"]
        r = await answer_disclosure("2024年末合并流动资产合计减去流动负债合计是多少？", catalog.documents)
        assert "80 − 51 = 29千元" in r["answer"]


async def test_comparative_year_inherits_explicit_group_scope():
    catalog = _catalog("<tr><td>营业收入</td><td>85</td></tr>")
    prior = {**catalog.values[0], "year": 2023, "period": "2023年", "value": "60"}
    catalog.values.extend([prior, {**prior, "scope": "母公司", "value": "21"}])
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年合并营业收入比2023年增加多少？", catalog.documents)
        assert "85 − 60 = 25千元" in result["answer"]


async def test_alias_uses_requested_scope_before_choosing_a_label():
    catalog = _catalog("<tr><td>Inventories</td><td>51</td></tr>")
    catalog.values.append({**catalog.values[0], "scope": "母公司", "metric": "Inventory",
                           "value": "21"})
    with catalog.patch_disclosure_query():
        r = await answer_disclosure("2024年末合并存货是多少？", catalog.documents)
        assert r["status"] == "done" and "51千元" in r["answer"]


async def test_cross_year_sales_uses_bilingual_statement_label():
    catalog = _catalog("<tr><td>Sales revenue</td><td>80</td></tr>")
    catalog.values.append({**catalog.values[0], "year": 2023, "period": "2023年", "value": "91"})
    with catalog.patch_disclosure_query():
        result = await answer_disclosure("2024年集团销售收入相对2023年增减多少？", catalog.documents)
        assert "80 − 91 = -11千元" in result["answer"]
