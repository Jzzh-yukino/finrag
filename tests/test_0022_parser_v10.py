"""Evidence-backed defaults and fiscal periods for SPEC 0022."""
import pytest

from app.api.main import _citations
from app.rag.documents import catalog, unified
from app.rag.documents.query import answer_disclosure
from app.rag.retrieve import query_years
from evaluation.blind_holdout import _native_pdf
from evaluation.harness import InMemoryDisclosureCatalog


def filing(head="", year="2023/24", legend="in thousands", value="$123", tail="", **meta):
    cat = InMemoryDisclosureCatalog()
    html = f"""{head}<h2>Statement of financial position</h2>
    <table><tr><th>{legend}</th><th>{year}</th></tr>
    <tr><td>Cash</td><td>{value}</td></tr></table>{tail}"""
    cat.import_bytes("example.html", html.encode(), meta)
    return cat


@pytest.mark.parametrize("declaration", [
    "All amounts are in Australian dollars.", "Amounts in thousands of Australian dollars",
    "AUD", "The presentation currency is AUD.", "Australian dollars",
])
def test_unique_currency_inherits_scale_and_provenance(declaration):
    cat = filing(tail=f"<h2>Notes</h2><p>{declaration}</p>")
    row, = cat.values
    assert (row["unit"], row["value"]) == ("千澳元", "123")
    marker, = [h for h in row["location"]["headers"] if h["kind"] == "currency_declaration"]
    assert marker["paragraph"] and marker["block"] and marker["selector"]


@pytest.mark.parametrize("text", [
    "All amounts in Australian dollars and USD.",
    "All amounts in Australian dollars.</p><p>Presentation currency is USD.",
    "Paid suppliers in Australian dollars.", "Income from AUD investments.", "",
])
def test_ambiguous_or_incidental_currency(text):
    row, = filing(f"<p>{text}</p>").values
    assert not row["unit"]


@pytest.mark.parametrize(("declaration", "legend", "value", "unit"), [
    ("以人民币百万元列示", "in thousands", "123", "千元"),
    ("All figures in Australian dollars.", "$", "123", "澳元"),
    ("AUD", "$'000", "123", "千澳元"),
    ("AUD", "", "$123", "澳元"),
    ("AUD", "USD millions", "123", "百万美元"),
    ("AUD", "in thousands", "12%", "%"),
])
def test_table_scale_and_explicit_unit_win(declaration, legend, value, unit):
    row, = filing(f"<p>{declaration}</p>", legend=legend, value=value).values
    assert row["unit"] == unit
    inherited = any(h["kind"] == "currency_declaration" for h in row["location"]["headers"])
    assert inherited == (unit not in {"%", "百万美元"})


@pytest.mark.parametrize("label", ["2023/24", "2023-24", "2023–24", "FY24"])
async def test_fiscal_query_and_single_entity(label):
    cat = filing("<p>The department is a public sector reporting entity.</p><p>AUD</p>", label,
                 external_text_review=True)
    row, = cat.values
    assert row["scope"] == "single_entity"
    assert (row["year"], row["fiscal_year_label"]) == (2024, "2023/24")
    assert query_years(f"{label}财年现金") == [2024]
    assert unified._period(row, None) == ("annual", None, None)
    with cat.patch_disclosure_query():
        result = await answer_disclosure(f"{label}财年Cash是多少？", cat.documents)
        assert result["status"] == "done" and "单主体口径" in result["answer"]
        assert "single_entity" not in result["answer"]
        citation, = _citations(result)
        assert (citation["scope"], citation["fiscal_year_label"]) == ("single_entity", "2023/24")
        mismatch = await answer_disclosure("2023/24财年合并Cash是多少？", cat.documents)
        assert mismatch["status"] == "insufficient" and not mismatch["fallback_eligible"]
        assert "123" not in mismatch["answer"]


async def test_exact_label_precedes_same_end_year_and_calendar_stays_separate():
    cat = filing("<p>All amounts in Australian dollars.</p>", scope="single_entity")
    row, = cat.values
    other = {**row, "year": 2024, "period": "2024年", "value": "999", "raw": "999"}
    other.pop("fiscal_year_label", None)
    cat.values.append(other)
    with cat.patch_disclosure_query():
        result = await answer_disclosure("2023-24财年Cash是多少？", cat.documents)
        assert result["status"] == "done" and "123" in result["answer"]
        result = await answer_disclosure("2024自然年Cash是多少？", cat.documents)
        assert result["status"] == "done" and "999" in result["answer"]


def test_never_infer_single_from_absence_of_group():
    assert not filing("<p>All figures in Australian dollars</p>").values[0]["scope"]
    cat = filing("<p>Public sector entity</p><h1>Consolidated financial statements</h1>")
    assert cat.values[0]["scope"] != "single_entity"


def test_chapter_resets_at_parent_or_notes():
    cat = InMemoryDisclosureCatalog()
    table = """<p>单位：千元</p><table><tr><td>项目</td><td>2024年</td></tr>
    <tr><td>存款</td><td>100</td></tr></table>"""
    html = (f"<h1>本集团财务报表</h1><h2>资产负债表</h2>{table}"
            f"<h2>母公司利润表</h2>{table}<h2>财务报表附注</h2>{table}")
    cat.import_bytes("statements.html", html.encode(), {})
    assert [r["scope"] for r in cat.values] == ["合并", "母公司", ""]
    assert any(h.get("block") == 1 for h in cat.values[0]["location"]["headers"])


def test_native_pdf_chapter_and_currency_cross_page():
    data = _native_pdf(
        b"""BT /F1 14 Tf 35 365 Td (Consolidated financial statements) Tj ET
        BT /F1 12 Tf 35 345 Td (All amounts are in Australian dollars.) Tj ET""",
        b"""BT /F1 14 Tf 35 365 Td (Balance sheet) Tj ET
        35 310 m 465 310 l 35 280 m 465 280 l 35 250 m 465 250 l S
        35 250 m 35 310 l 245 250 m 245 310 l 465 250 m 465 310 l S
        BT /F1 12 Tf 45 290 Td (in thousands) Tj ET
        BT /F1 12 Tf 265 290 Td (2023/24) Tj ET
        BT /F1 12 Tf 45 260 Td (Cash) Tj ET
        BT /F1 12 Tf 265 260 Td ($123) Tj ET""",
    )
    cat = InMemoryDisclosureCatalog()
    cat.import_bytes("statements.pdf", data, {})
    row, = cat.values
    assert (row["scope"], row["unit"], row["year"]) == ("合并", "千澳元", 2024)
    assert any(h.get("page") == 1 and h.get("bbox") and h["kind"] == "currency_declaration"
               for h in row["location"]["headers"])


def test_parser_version_and_manifest():
    assert catalog.PARSER_VERSION == 10
    catalog._validate_metadata({"scope": "single_entity", "currency": "AUD"})


@pytest.mark.parametrize("head", [
    "<p>All amounts are in AUD.</p><p>All amounts are in USD.</p>",
    "<p>All amounts in Australian dollars and Canadian dollars.</p>",
])
def test_unbound_dollar_never_implies_usd(head):
    for legend in ["$", "$'000", "$ in millions"]:
        assert not filing(head, legend=legend, value="123").values[0]["unit"]


def test_single_entity_chinese_and_negative_dual():
    row, = filing("<p>本单位无子公司。</p><p>人民币百万元</p>", value="15").values
    assert row["scope"] == "single_entity" and row["unit"] == "千元"
    row, = filing("<p>本单位以合并口径披露本集团财务报表。</p>").values
    assert not row["scope"]


def test_declaration_inside_same_context_does_not_override_scale():
    html = """<h2>Financial statements</h2><p>AUD</p>
    <table><tr><td>in thousands</td><td>2023/24</td></tr>
    <tr><td>Cash</td><td>$123</td></tr></table>"""
    cat = InMemoryDisclosureCatalog()
    cat.import_bytes("statement.html", html.encode(), {})
    row, = cat.values
    assert row["unit"] == "千澳元"
    assert any(h["kind"] == "currency_declaration" for h in row["location"]["headers"])


def test_no_unbound_fiscal_date_or_calendar_guess():
    assert query_years("截至2023-12-31") == [2023]
    assert query_years("2023/24财年较2022/23财年") == [2024, 2023]
    assert query_years("报告FY24财年") == [2024]


def test_explanatory_table_passages_have_original_location():
    from app.rag.documents.protocol import LocalDocumentParser

    html = """<h2>更正说明</h2><table><tr><th>项目</th><th>更正原因</th></tr>
    <tr><td>营业收入</td><td>由于重新审核长期合同的收入确认时点，对前期列报进行了调整。</td></tr>
    <tr><td>数值</td><td>1000</td></tr></table>"""
    parsed = LocalDocumentParser().parse(html.encode(), "report.html", {})
    passage, = [p for p in parsed.passages if p.location.get("table")]
    assert "营业收入" in passage.text and "长期合同" in passage.text
    assert passage.location["row"] == 2 and passage.location["column"] == 2
    assert "1000" not in passage.text


async def test_fiscal_yoy_same_basis_and_different_basis():
    cat = filing("<p>Single reporting entity</p><p>AUD</p>")
    row, = cat.values
    prior = {**row, "period": "2022-23", "year": 2023, "fiscal_year_label": "2022/23",
             "raw": "100", "value": "100"}
    cat.values.append(prior)
    with cat.patch_disclosure_query():
        result = await answer_disclosure("2023/24财年Cash同比增长率是多少？", cat.documents)
        assert result["status"] == "done" and "23%" in result["answer"]
        prior.pop("fiscal_year_label")
        prior["period"] = "2023年"
        result = await answer_disclosure("2023/24财年Cash同比增长率是多少？", cat.documents)
        assert result["status"] == "insufficient"


def test_no_unverified_decimal_conversion():
    from app.rag.units import comparable_units
    from app.rag.verify import verify_answer

    assert not comparable_units("千美元", "千澳元")
    chunks = [{"citation_id": "c1", "text": "营业收入123千澳元"}]
    assert verify_answer("营业收入123千澳元[c1]", chunks)[0]
    assert not verify_answer("营业收入123千美元[c1]", chunks)[0]


@pytest.mark.parametrize("title", ["本集团及本行资产负债表", "本集团和本公司财务报表", "本集团与母公司利润表"])
def test_dual_bank_title_without_column_headings_is_ambiguous(title):
    cat = InMemoryDisclosureCatalog()
    html = f"""<h2>{title}</h2><p>单位：千元</p>
    <table><tr><td>项目</td><td>2024年</td></tr><tr><td>存款</td><td>100</td></tr></table>"""
    cat.import_bytes("statement.html", html.encode(), {})
    assert not cat.values[0]["scope"]


def test_group_column_label_is_provenance():
    cat = InMemoryDisclosureCatalog()
    html = """<h2>资产负债表</h2><p>单位：千元</p>
    <table><tr><td>项目</td><td>2024年</td><td>2023年</td></tr>
    <tr><td></td><td>本集团</td><td>本集团</td></tr>
    <tr><td>存款</td><td>100</td><td>90</td></tr></table>"""
    cat.import_bytes("statement.html", html.encode(), {})
    assert [r["scope"] for r in cat.values] == ["合并", "合并"]
    for i, row in enumerate(cat.values, 2):
        assert any(h.get("row") == 2 and h.get("column") == i for h in row["location"]["headers"])


def test_isolated_no_subsidiaries_is_not_consolidated():
    cat = InMemoryDisclosureCatalog()
    html = """<h2>资产负债表</h2><p>本单位不存在纳入合并范围的子公司。</p><p>单位：千元</p>
    <table><tr><td>项目</td><td>2024年</td></tr><tr><td>存款</td><td>100</td></tr></table>"""
    cat.import_bytes("statement.html", html.encode(), {})
    assert cat.values[0]["scope"] == "single_entity"


def test_bare_dollar_legends_respect_aud_and_fail_closed_on_conflict():
    from app.rag.documents.legends import declared_currencies, html_unit_legend, unit_in_legend

    assert unit_in_legend("($ in thousands, except per share)", allow_bare_dollar=False) == ""
    assert unit_in_legend("Total ($ millions)", allow_bare_dollar=False) == ""
    assert unit_in_legend("($ in thousands, except per share)", "AUD") == "千澳元"
    assert unit_in_legend("Total ($ millions)", "AUD") == "百万澳元"
    assert html_unit_legend("($ in thousands, except per share)")
    assert html_unit_legend("Total ($ millions)")
    # Incidental prose mentioning millions of EUR must NOT become a document currency declaration.
    assert declared_currencies("The company invested millions of EUR in battery factories.") == set()
    assert declared_currencies("(in thousands of Australian dollars)") == {"AUD"}
    # End-to-end: AUD declaration overrides bare ($ in thousands, except per share); conflict fails closed.
    cat_aud = InMemoryDisclosureCatalog()
    cat_aud.import_bytes(
        "aud.html",
        (
            b"<p>All amounts are in Australian dollars.</p>"
            b"<p>($ in thousands, except per share)</p>"
            b"<table><tr><td>Item</td><td>2023/24</td></tr><tr><td>Cash</td><td>123</td></tr></table>"
        ),
        {},
    )
    assert cat_aud.values[0]["unit"] == "千澳元"
    assert any(h.get("kind") == "currency_declaration" for h in cat_aud.values[0]["location"]["headers"])

    cat_conflict = InMemoryDisclosureCatalog()
    cat_conflict.import_bytes(
        "conflict.html",
        (
            b"<p>All amounts are in Australian dollars.</p>"
            b"<p>All amounts are in U.S. dollars.</p>"
            b"<p>($ in thousands, except per share)</p>"
            b"<table><tr><td>Item</td><td>2023/24</td></tr><tr><td>Cash</td><td>123</td></tr></table>"
        ),
        {},
    )
    assert cat_conflict.values[0]["unit"] == ""


def test_borderless_pdf_layout_supports_non_calendar_fiscal_years():
    from app.rag.documents.tables import Cell
    from app.rag.documents.vision import layout

    words = [
        Cell("Item", {"kind": "pdf", "page": 1, "bbox": [10, 10, 50, 22]}),
        Cell("2023/24", {"kind": "pdf", "page": 1, "bbox": [120, 10, 170, 22]}),
        Cell("2022/23", {"kind": "pdf", "page": 1, "bbox": [220, 10, 270, 22]}),
        Cell("Cash", {"kind": "pdf", "page": 1, "bbox": [10, 35, 50, 47]}),
        Cell("123", {"kind": "pdf", "page": 1, "bbox": [125, 35, 165, 47]}),
        Cell("100", {"kind": "pdf", "page": 1, "bbox": [225, 35, 265, 47]}),
    ]
    rows, columns = layout(words)
    assert columns is not None and len(columns) == 2
    assert len(rows) == 2 and rows[1][0].text == "Cash"


def test_pdf_continuation_title_and_blank_col0_chapter_scope():
    from app.rag.documents.pdf import _match_statement_title, _row_top
    from app.rag.documents.tables import Cell, Table, extract_values

    assert _match_statement_title("资产负债表（续）") == "资产负债表（续）"
    assert _match_statement_title("Consolidated Balance Sheet (continued)") == "Consolidated Balance Sheet (continued)"
    # Period row with empty col 0 still resolves top y-coordinate from col 1.
    period_row = [Cell("", {}), Cell("2024年", {"kind": "pdf", "page": 5, "bbox": [120, 80, 170, 92]})]
    assert _row_top(period_row) == 80
    # Titled continuation table under chapter_scope inherits 合并 scope; untitled note table does NOT.
    chapter_cell = Cell("合并财务报表", {"kind": "pdf", "page": 4, "bbox": [20, 20, 100, 32]})
    table = Table(
        "资产负债表（续）",
        [
            [Cell("项目", {"kind": "pdf", "page": 5, "bbox": [10, 80, 40, 92]}),
             Cell("2024年", {"kind": "pdf", "page": 5, "bbox": [120, 80, 170, 92]})],
            [Cell("货币资金", {"kind": "pdf", "page": 5, "bbox": [10, 100, 60, 112]}),
             Cell("500", {"kind": "pdf", "page": 5, "bbox": [120, 100, 170, 112]})],
        ],
        [Cell("单位：千元", {"kind": "pdf", "page": 5, "bbox": [200, 60, 260, 72]})],
        chapter_scope=chapter_cell,
    )
    untitled_note = Table(
        "",
        [
            [Cell("项目", {"kind": "pdf", "page": 239, "bbox": [10, 80, 40, 92]}),
             Cell("2024年", {"kind": "pdf", "page": 239, "bbox": [120, 80, 170, 92]})],
            [Cell("利息收入", {"kind": "pdf", "page": 239, "bbox": [10, 100, 60, 112]}),
             Cell("8", {"kind": "pdf", "page": 239, "bbox": [120, 100, 170, 112]})],
        ],
        [Cell("单位：百万元", {"kind": "pdf", "page": 239, "bbox": [200, 60, 260, 72]})],
        chapter_scope=chapter_cell,
    )
    values = extract_values([table, untitled_note], {})
    assert values[0]["scope"] == "合并"
    assert values[1]["scope"] == ""


def test_non_december_fy_end_derives_fiscal_year_label_and_isolates_administered():
    cat = InMemoryDisclosureCatalog()
    html = (
        "<p>As a public sector body, the agency prepares single-entity financial statements.</p>"
        "<p>All amounts are in Australian dollars.</p>"
        "<h2>Comprehensive operating statement</h2>"
        "<p>For the financial year ended 30 June 2024</p>"
        "<p>($ thousand)</p>"
        "<table><tr><td>Item</td><td>2024</td><td>2023</td></tr>"
        "<tr><td>Employee expenses</td><td>3200000</td><td>3000000</td></tr></table>"
        "<h2>Administered (Non-Controlled) Income and Expenses</h2>"
        "<p>For the financial year ended 30 June 2024</p>"
        "<p>($ thousand)</p>"
        "<table><tr><td>Item</td><td>2024</td></tr>"
        "<tr><td>Employee expenses</td><td>3831</td></tr></table>"
    )
    cat.import_bytes("gov.html", html.encode(), {})
    main_2024 = next(v for v in cat.values if v["value"] == "3200000")
    main_2023 = next(v for v in cat.values if v["value"] == "3000000")
    admin_2024 = next(v for v in cat.values if v["value"] == "3831")
    assert main_2024["fiscal_year_label"] == "2023/24" and main_2024["scope"] == "single_entity"
    assert main_2023["fiscal_year_label"] == "2022/23"
    assert admin_2024["scope"] == ""


def test_explicit_unit_yuan_not_stripped_under_currency_conflict_and_standard_citation_not_dual():
    # 1. Explicit "单位：元 币种：人民币" must NOT be stripped even if another note mentions USD.
    cat = InMemoryDisclosureCatalog()
    html = (
        "<h2>合并资产负债表</h2><p>单位：元 币种：人民币</p>"
        "<table><tr><td>项目</td><td>2024年</td></tr><tr><td>货币资金</td><td>12345</td></tr></table>"
        "<p>外币折算：币种：美元</p>"
    )
    cat.import_bytes("rmb.html", html.encode(), {})
    assert cat.values[0]["unit"] == "元" and cat.values[0]["scope"] == "合并"

    # 2. Citing AASB 10 / IFRS 10 Consolidated Financial Statements in prose must NOT suppress single_entity.
    cat2 = InMemoryDisclosureCatalog()
    html2 = (
        "<p>As a public sector body, the agency prepares single-entity financial statements.</p>"
        "<p>In accordance with AASB 10 Consolidated Financial Statements, the financial statements exclude outside bodies.</p>"
        "<p>All amounts are in Australian dollars.</p>"
        "<h2>Balance Sheet</h2><p>($ thousand)</p>"
        "<table><tr><td>Item</td><td>2023/24</td></tr><tr><td>Cash</td><td>500</td></tr></table>"
    )
    cat2.import_bytes("pub.html", html2.encode(), {})
    assert cat2.values[0]["scope"] == "single_entity"
    assert cat2.values[0]["unit"] == "千澳元"


async def test_primary_statement_precedence_and_parenthetical_metric_and_as_at_point():
    cat = InMemoryDisclosureCatalog()
    html = (
        "<h2>合并资产负债表</h2><p>单位：百万元</p>"
        "<table><tr><td>项目</td><td>2024年</td></tr><tr><td>客户存款</td><td>9195329</td></tr></table>"
        "<h2>本集团</h2><p>单位：百万元</p>"
        "<table><tr><td>项目</td><td>2024年</td></tr><tr><td>客户存款</td><td>130824</td></tr></table>"
    )
    cat.import_bytes("bank.html", html.encode(), {})
    with cat.patch_disclosure_query():
        res = await answer_disclosure("2024年末合并客户存款是多少？", cat.documents)
        assert res["status"] == "done" and "9195329" in res["answer"]
        # Explicit note/breakdown query still respects conflict protection.
        note_res = await answer_disclosure("附注中2024年合并客户存款是多少？", cat.documents)
        assert note_res["status"] == "insufficient"

    cat2 = InMemoryDisclosureCatalog()
    html2 = (
        "<p>As a public sector body, the agency prepares single-entity financial statements.</p>"
        "<p>All amounts are in Australian dollars.</p>"
        "<h2>Balance Sheet</h2><p>As at 30 June 2024</p><p>($ thousand)</p>"
        "<table><tr><td>Item</td><td>2024</td></tr><tr><td>Net Assets</td><td>2040687</td></tr></table>"
        "<h2>Comprehensive operating statement</h2><p>For the financial year ended 30 June 2024</p><p>($ thousand)</p>"
        "<table><tr><td>Item</td><td>2024</td></tr>"
        "<tr><td>Net Result From Transactions (Net Operating Balance)</td><td>-33031</td></tr></table>"
    )
    cat2.import_bytes("gov2.html", html2.encode(), {})
    with cat2.patch_disclosure_query():
        na = await answer_disclosure("2024年6月30日净资产是多少？", cat2.documents)
        assert na["status"] == "done" and "2040687" in na["answer"] and "千澳元" in na["answer"]
        nob = await answer_disclosure("2023/24财年的净经营结余（Net Operating Balance）是多少？", cat2.documents)
        assert nob["status"] == "done" and "-33031" in nob["answer"] and "千澳元" in nob["answer"]
