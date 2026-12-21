"""目录入库后，通过真实 HTTP 契约验证财务答案。"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import uuid

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

pytestmark = pytest.mark.skipif(os.environ.get("FINRAG_SKIP_DB") == "1", reason="需要 pgvector")


def import_directory(directory, *options):
    return run_ingest("--directory", str(directory), *options)


def run_ingest(*options):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "app.rag", *options],
        capture_output=True, encoding="utf-8", timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.fixture
def client(monkeypatch):
    from app.api.main import app
    from app.core.config import get_settings

    # 独立的限流桶，避免和其他 HTTP 测试或重跑共享额度。
    key = f"finrag-test-{uuid.uuid4().hex}"
    monkeypatch.setattr(get_settings(), "api_keys", key)
    with TestClient(app) as client:
        client.headers["X-API-Key"] = key
        yield client


def test_imported_excel_yoy_agrees_between_sync_and_sse(tmp_path, client):
    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["甲桐公司", "单位：万元"])
    sheet.append(["项目", "2024年度", "2023年度"])
    sheet.append(["营业收入", 120, 100])
    book.save(tmp_path / "甲桐公司年报.xlsx")
    result = import_directory(tmp_path)
    assert result[0]["status"] in {"imported", "skipped"}
    request = {"question": "甲桐公司2024年营业收入同比增长多少？", "document_id": result[0]["id"]}
    response = client.post("/ask/sync", json=request)
    assert response.status_code == 200
    answer = response.json()
    assert answer["status"] == "done", answer
    assert "(120 − 100) ÷ 100 = 20%" in answer["answer"]
    locations = [c["location"] for c in answer["citations"]]
    assert [(p["sheet"], p["cell"]) for p in locations] == [
        ("合并利润表", "B3"), ("合并利润表", "C3"),
    ]
    assert locations[0]["headers"][0]["cell"] == "B2"
    stream = client.post("/ask", json=request)
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    assert events[-1]["answer"] == answer["answer"]
    assert events[-1]["citations"] == answer["citations"]


def test_excel_columns_distinguish_fiscal_year_quarter_and_yoy(tmp_path, client):
    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["单位：万元"])
    sheet.append(["明细", "FY 2023", "Q4 2024", "yoy in %", "FY 2024"])
    sheet.append(["营业收入", 100, 50, 0.2, 150])
    sheet["D3"].number_format = "0.0%"
    book.save(tmp_path / "安凡公司年报.xlsx")
    imported = import_directory(tmp_path, "--reparse")[0]

    def ask(period):
        return client.post("/ask/sync", json={
            "question": f"安凡公司2024{period}营业收入是多少？", "document_id": imported["id"],
        }).json()

    for period, amount, cell, header in (
        ("财年", "150万元", "E3", "E2"), ("年第4季度", "50万元", "C3", "C2"),
    ):
        result = ask(period)
        assert result["status"] == "done", result
        assert amount in result["answer"]
        location = result["citations"][0]["location"]
        assert location["cell"] == cell
        assert {"kind": "excel", "sheet": "合并利润表", "cell": header} in location["headers"]
    assert ask("年上半年")["status"] == "insufficient"


def test_stockholder_attribution_in_a_metric_name_is_not_a_ratio(tmp_path, client):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "P&L"
    sheet.append(["Income statement for DHL Group expressed in € 000,000s*"])
    sheet.append(["Item", "FY 2023"])
    sheet.append(["Net profit", 3950])
    sheet.append(["Net profit attributable to DPAG shareholders", 3677])
    path = tmp_path / "DHL股东应占.xlsx"
    workbook.save(path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({path.name: {"company": "DHL集团", "excel_sheets": {
        sheet.title: {"scope": "合并"},
    }}}), encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(manifest))[0]["id"]
    body = client.post("/ask/sync", json={"document_id": doc_id, "question":
        "DHL集团2023财年在「P&L」工作表中的德意志邮政股份公司股东应占净利润是多少？"}).json()
    assert body["status"] == "done" and "3677百万欧元" in body["answer"], body
    assert body["citations"][0]["location"]["cell"] == "B4"


def test_excel_preserves_euro_legend_and_row_specific_units(tmp_path, client):
    book = Workbook()
    sheet = book.active
    sheet.title = "P&L"
    sheet.append(["Income statement expressed in € 000,000s*"])
    sheet.append(["", "FY 2024"])
    sheet.append(["Revenue", 130])
    sheet.append(["Basic EPS", 2.86])
    sheet.append(["Number of shares (in m)", 60])
    other = book.create_sheet("Other")
    for row in [["Expressed in € 000,000s"], ["", "FY 2024"], ["Unallocated assets", 50]]:
        other.append(row)
    filename = "年桐公司年报.xlsx"
    book.save(tmp_path / filename)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({filename: {"excel_sheets": {"P&L": {"scope": "合并"}}}}))
    imported = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]

    def ask(metric):
        return client.post("/ask/sync", json={
            "question": f"年桐公司2024财年合并{metric}是多少？", "document_id": imported["id"],
        }).json()

    for metric, amount in (
        ("Revenue", "130百万欧元"), ("Basic EPS", "2.86欧元/股"),
        ("Number of shares (in m)", "60百万股"),
    ):
        result = ask(metric)
        assert result["status"] == "done", result
        assert amount in result["answer"]
        assert result["citations"][0]["location"]["sheet"] == "P&L"
    assert {"kind": "excel", "sheet": "P&L", "cell": "A1"} in (
        ask("Revenue")["citations"][0]["location"]["headers"]
    )
    assert ask("Unallocated assets")["status"] == "insufficient"


def test_excel_limits_value_and_yoy_search_to_the_requested_sheet(tmp_path, client):
    book = Workbook()
    primary = book.active
    primary.title = "合并P&L"
    for row in [["单位：万元"], ["项目", "FY 2024"], ["Revenue", 125]]:
        primary.append(row)
    summary = book.create_sheet("合并摘要")
    for row in [["单位：万元"], ["项目", "FY 2024", "FY 2023"], ["Revenue", 110, 100]]:
        summary.append(row)
    book.save(tmp_path / "文桐公司年报.xlsx")
    imported = import_directory(tmp_path, "--reparse")[0]

    def ask(sheet, ending):
        return client.post("/ask/sync", json={
            "question": f"文桐公司2024财年在「{sheet}」工作表中的Revenue{ending}？",
            "document_id": imported["id"],
        }).json()

    current = ask(primary.title, "是多少")
    assert current["status"] == "done", current
    assert "125万元" in current["answer"]
    assert [c["location"]["sheet"] for c in current["citations"]] == [primary.title]
    assert ask("合并现金流", "是多少")["status"] == "insufficient"
    yoy = ask(primary.title, "同比增长多少")
    assert yoy["status"] == "insufficient", yoy
    assert [c["location"]["sheet"] for c in yoy["citations"]] == [primary.title]
    assert [t["node"] for t in yoy["trace"]].count("disclosure_supplement") == 1


def test_year_end_uses_fourth_quarter_stock_in_balance_sheet(tmp_path, client):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Balance Sheet"
    sheet.append(["Balance sheet expressed in € 000,000s*"])
    sheet.append(["Item", "Q3 2023", "Q4 2023"])
    sheet.append(["Total assets", 54, 61])
    flow = workbook.create_sheet("Profit and Loss")
    flow.append(["Income statement expressed in € 000,000s*"])
    flow.append(["Item", "Q4 2023"])
    flow.append(["Revenue", 12])
    path = tmp_path / "年末存量公司.xlsx"
    workbook.save(path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({path.name: {"scope": "合并"}}), encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(manifest))[0]["id"]
    body = client.post("/ask/sync", json={"document_id": doc_id, "question":
        "2023年末在「Balance Sheet」工作表中的Total assets是多少？"}).json()
    assert body["status"] == "done" and "61百万欧元" in body["answer"], body
    assert "第4季度末" in body["answer"] and body["citations"][0]["location"]["cell"] == "C3"
    absent = client.post("/ask/sync", json={"document_id": doc_id, "question":
        "2023年末在「Profit and Loss」工作表中的Revenue是多少？"}).json()
    assert absent["status"] == "insufficient", absent


def test_excel_uses_displayed_percentage_precision_and_flags_uncached_formula(tmp_path, client):
    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["项目", "FY 2024"])
    sheet.append(["EBIT margin (in%)", 0.06991661321359846])
    sheet.append(["Tax rate (in %)", "=B2"])
    for cell in ("B2", "B3"):
        sheet[cell].number_format = r"0.0%_);\(0.0%\);\-\-_)"
    book.save(tmp_path / "杉桐公司年报.xlsx")
    imported = import_directory(tmp_path, "--reparse")[0]
    assert [value["cell"] for value in imported["pending"]] == ["B3"]

    def ask(metric):
        return client.post("/ask/sync", json={
            "question": f"杉桐公司2024财年{metric}是多少？", "document_id": imported["id"],
        }).json()

    ratio = ask("EBIT margin")
    assert ratio["status"] == "done", ratio
    assert "为 7%" in ratio["answer"]
    assert ratio["citations"][0]["location"]["cell"] == "B2"
    assert ask("Tax rate")["status"] == "insufficient"


def test_excel_multiple_uses_displayed_digits_and_respects_unavailable_format(tmp_path, client):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Balance Sheet"
    sheet.append(["Balance sheet expressed in € 000,000s*"])
    sheet.append(["Item", "Q3 2023", "Q4 2023"])
    sheet.append(["Net debt/EBITDA", -4.62, 1.64])
    sheet["B3"].number_format = sheet["C3"].number_format = r'0.0\x_);"nm"'
    path = tmp_path / "倍数披露公司.xlsx"
    workbook.save(path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({path.name: {"scope": "合并"}}), encoding="utf-8")
    entry = import_directory(tmp_path, "--manifest", str(manifest))[0]
    request = {"document_id": entry["id"], "question": "2023年第4季度Net debt/EBITDA是多少？"}
    reply = client.post("/ask/sync", json=request).json()
    assert reply["status"] == "done" and "1.6倍" in reply["answer"], reply
    assert reply["citations"][0]["location"]["cell"] == "C3"
    request["question"] = "2023年第3季度Net debt/EBITDA是多少？"
    unavailable = client.post("/ask/sync", json=request).json()
    assert unavailable["status"] == "insufficient" and "4.62" not in unavailable["answer"], unavailable


def test_html_grouped_quarter_and_year_headers_bind_each_value_to_its_source(tmp_path, client):
    import asyncio

    import asyncpg

    from app.core.config import get_settings

    report = tmp_path / "英文披露公司.html"
    report.write_text("""<div><font>CONSOLIDATED STATEMENTS OF INCOME</font></div>
    <div>(In millions, except per share amounts)</div><div><table>
    <tr><td></td><td colspan="4">Quarter Ended December 31,</td>
    <td colspan="4">Year Ended December 31,</td></tr>
    <tr><td></td><td colspan="2">2023</td><td colspan="2">2024</td>
    <td colspan="2">2023</td><td colspan="2">2024</td></tr>
    <tr><td></td><td colspan="4">(unaudited)</td><td colspan="4"></td></tr>
    <tr><td>Revenues</td><td>$</td><td>80</td><td>$</td><td>96</td>
    <td>$</td><td>300</td><td>$</td><td>350</td></tr>
    <tr><td>Basic net income per share</td><td>$</td><td>1.7</td><td>$</td><td>2.1</td>
    <td>$</td><td>5.8</td><td>$</td><td>8.1</td></tr>
    </table></div>""", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({report.name: {"html_tables": {"1": {"currency": "USD"}}}}),
                        encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]["id"]
    for period, metric, amount, parent, column in [
        ("财年", "Revenues", "350百万美元", 6, 9),
        ("第4季度", "Revenues", "96百万美元", 2, 5),
        ("第4季度", "Basic net income per share", "2.1美元/股", 2, 5),
    ]:
        request = {"question": f"2024{period}在 Consolidated Statements of Income 中的{metric}是多少？",
                   "document_id": doc_id}
        sync = client.post("/ask/sync", json=request).json()
        terminal = [json.loads(line[6:]) for line in client.post("/ask", json=request).text.splitlines()
                    if line.startswith("data: ")][-1]
        assert sync["status"] == "done" and amount in sync["answer"], sync
        assert period in sync["answer"] and sync["answer"] == terminal["answer"]
        location = sync["citations"][0]["location"]
        assert location["column"] == column
        assert {"kind": "html", "table": 1, "row": 1, "column": parent} in location["headers"]
        assert sync["citations"] == terminal["citations"]

    async def seed_old_period_mapping():
        db = await asyncpg.connect(get_settings().pg_dsn)
        try:
            await db.execute("UPDATE rag.disclosure_documents SET parser_version=3 WHERE id=$1", doc_id)
            await db.execute("""DELETE FROM rag.disclosure_values WHERE document_id=$1
                    AND year=2024 AND metric='Revenues' AND payload->>'period' LIKE '%财年%'""", doc_id)
            await db.execute("""UPDATE rag.disclosure_values
                    SET payload=(payload - 'fiscal_year_end' - 'period_end') || '{"period":"2024"}'::jsonb
                    WHERE document_id=$1 AND year=2024 AND metric='Revenues'""", doc_id)
        finally:
            await db.close()

    asyncio.run(seed_old_period_mapping())
    old = client.post("/ask/sync", json={"document_id": doc_id, "question":
        "2024财年在 Consolidated Statements of Income 中的Revenues是多少？"}).json()
    assert old["status"] == "insufficient" and "96百万美元" not in old["answer"], old


def test_html_interim_header_keeps_quarter_cumulative_and_snapshot_separate(tmp_path, client):
    report = tmp_path / "中期表头公司.html"
    # Identical file bytes would retain the fiscal-year override from an earlier run.
    report.write_text(f"""<!-- {uuid.uuid4().hex} --><div>CONSOLIDATED STATEMENTS OF INCOME</div>
    <div>(In millions, unaudited)</div><table>
    <tr><th></th><th>Quarter Ended June 30,</th><th>Year to Date June 30,</th></tr>
    <tr><th></th><th>2024</th><th>2024</th></tr>
    <tr><td>Revenues</td><td>80</td><td>156</td></tr></table>
    <div>CONSOLIDATED BALANCE SHEETS</div><div>(In millions)</div><table>
    <tr><th></th><th>As of December 31, 2023</th><th>As of June 30, 2024</th></tr>
    <tr><td>Total assets</td><td>400</td><td>418</td></tr></table>""", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    metadata = {"html_tables": {"1": {"currency": "USD"}, "2": {"currency": "USD"}}}
    manifest.write_text(json.dumps({report.name: metadata}), encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]["id"]

    def ask(question):
        return client.post("/ask/sync", json={"document_id": doc_id, "question": question}).json()

    unknown = ask("2024年上半年Revenues是多少？")
    assert unknown["status"] == "insufficient", unknown
    dated = ask("截至2024年6月30日累计Revenues是多少？")
    assert dated["status"] == "done" and "156百万美元" in dated["answer"], dated

    metadata["fiscal_year_end"] = "12-31"
    manifest.write_text(json.dumps({report.name: metadata}), encoding="utf-8")
    assert import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]["status"] == "reparsed"
    for question, expected, source_column in [
        ("2024年第2季度Revenues是多少？", "80百万美元", 2),
        ("2024年上半年Revenues是多少？", "156百万美元", 3),
        ("截至2024年6月30日的Total assets是多少？", "418百万美元", 3),
    ]:
        reply = ask(question)
        assert reply["status"] == "done" and expected in reply["answer"], reply
        location = reply["citations"][0]["location"]
        assert location["column"] == source_column
        assert {"kind": "html", "table": location["table"], "row": 1,
                "column": source_column} in location["headers"]
    annual = ask("2024年全年Revenues是多少？")
    assert annual["status"] == "insufficient", annual


def test_html_unknown_period_group_cannot_supply_an_annual_value(tmp_path, client):
    report = tmp_path / "期间表头公司.html"
    report.write_text("""<h2>合并利润表</h2><p>单位：万元</p><table>
    <tr><th></th><th>Six Months Ended December 31,</th><th>Year Ended December 31,</th></tr>
    <tr><th></th><th>2024</th><th>2024</th></tr>
    <tr><td>营业收入</td><td>40</td><td>100</td></tr></table>
    <h2>合并利润表</h2><p>单位：万元</p><table>
    <tr><th></th><th>Six Months Ended December 31,</th></tr>
    <tr><th></th><th>2024</th></tr>
    <tr><td>净利润</td><td>20</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path, "--reparse")[0]["id"]
    reply = client.post("/ask/sync", json={"document_id": doc_id, "question": "2024年营业收入是多少？"}).json()
    assert reply["status"] == "done" and "100万元" in reply["answer"], reply
    assert len(reply["citations"]) == 1 and reply["citations"][0]["location"]["column"] == 3
    profit = client.post("/ask/sync", json={"document_id": doc_id, "question": "2024年净利润是多少？"}).json()
    assert profit["status"] == "insufficient", profit


def test_html_keeps_merged_period_and_amount_unit(tmp_path, client):
    html = """<html><meta charset=utf-8><h2>合并利润表</h2><p>金额单位：百万元</p>
    <table><tr><th rowspan=2>项目</th><th colspan=2>2024年度</th></tr>
    <tr><th>实际值</th><th>预算值</th></tr>
    <tr><td>营业收入</td><td>82.5</td><td>100</td></tr></table></html>"""
    (tmp_path / "乙桐公司年报.html").write_text(html, encoding="utf-8")
    result = import_directory(tmp_path)[0]
    answer = client.post("/ask/sync", json={
        "question": "乙桐公司2024年营业收入是多少？", "document_id": result["id"],
    }).json()
    assert answer["status"] == "done", answer
    assert "82.5百万元" in answer["answer"]
    location = answer["citations"][0]["location"]
    assert (location["table"], location["row"], location["column"]) == (1, 3, 2)
    assert {"kind": "html", "table": 1, "row": 1, "column": 2} in location["headers"]


def test_html_fiscal_year_cites_the_cutoff_and_rejects_calendar_year(tmp_path, client):
    html = """<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>Year Ended June 30,</th><th>2024</th><th>2023</th></tr>
    <tr><td>营业收入</td><td>125</td><td>100</td></tr></table>"""
    (tmp_path / "丙桥公司年报.html").write_text(html, encoding="utf-8")
    result = import_directory(tmp_path, "--reparse")[0]

    def ask(phrase):
        return client.post("/ask/sync", json={
            "question": f"丙桥公司2024{phrase}营业收入是多少？", "document_id": result["id"],
        }).json()

    fiscal = ask("财年")
    assert fiscal["status"] == "done", fiscal
    assert "2024 财年（截至6月30日）" in fiscal["answer"]
    assert "125万元" in fiscal["answer"]
    assert {"kind": "html", "table": 1, "row": 1, "column": 1} in (
        fiscal["citations"][0]["location"]["headers"]
    )
    assert ask("自然年")["status"] == "insufficient"


def test_html_currency_and_scope_are_verified_per_table(tmp_path, client):
    html = """<h2>Income Statements</h2>
    <table><tr><td colspan=2>(In millions, except per share amounts)</td></tr>
    <tr><th>Year Ended June 30,</th><th>2024</th></tr>
    <tr><td>Net income</td><td>$ 12,345</td></tr>
    <tr><td>Other expense</td><td>(1,646)</td></tr></table>
    <h2>Additional Information</h2>
    <table><tr><td colspan=2>(In millions)</td></tr>
    <tr><th>Year Ended June 30,</th><th>2024</th></tr>
    <tr><td>External revenue</td><td>$ 80</td></tr></table>"""
    name = "英桐公司年报.html"
    (tmp_path / name).write_text(html, encoding="utf-8")
    manifest = tmp_path / "disclosures.json"

    def ingest(currency):
        meta = {"scope": "合并", **({"currency": currency} if currency else {})}
        manifest.write_text(json.dumps({name: {"html_tables": {"1": meta, "2": {"scope": "合并"}}}}))
        item = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]
        assert item["status"] in {"imported", "reparsed"}, item
        return item["id"]

    def ask(document_id, metric):
        return client.post("/ask/sync", json={
            "question": f"英桐公司2024财年合并{metric}是多少？", "document_id": document_id,
        }).json()

    assert ask(ingest(None), "Net income")["status"] == "insufficient"
    document_id = ingest("USD")
    net = ask(document_id, "Net income")
    assert net["status"] == "done", net
    assert "12345百万美元" in net["answer"]
    assert {"kind": "html", "table": 1, "row": 1, "column": 1} in (
        net["citations"][0]["location"]["headers"]
    )
    assert "-1646百万美元" in ask(document_id, "Other expense")["answer"]
    assert ask(document_id, "External revenue")["status"] == "insufficient"


def test_html_qualifies_repeated_rows_and_uses_per_share_units(tmp_path, client):
    html = """<h2>Consolidated Income Statements</h2>
    <table><tr><td colspan=2>(In millions, except per share amounts)</td></tr>
    <tr><th>Year Ended June 30,</th><th>2024</th></tr>
    <tr><td>Revenue:</td><td></td></tr><tr><td>Product</td><td>$ 400</td></tr>
    <tr><td>Cost of revenue:</td><td></td></tr><tr><td>Product</td><td>240</td></tr>
    <tr><td>Earnings per share:</td><td></td></tr><tr><td>Basic</td><td>$ 2.25</td></tr>
    <tr><td>Weighted average shares outstanding:</td><td></td></tr>
    <tr><td>Basic</td><td>51</td></tr></table>"""
    name = "久桐公司年报.html"
    (tmp_path / name).write_text(html, encoding="utf-8")
    manifest = tmp_path / "disclosures.json"
    manifest.write_text(json.dumps({name: {"html_tables": {"1": {"currency": "USD"}}}}))
    document = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]

    def ask(metric):
        return client.post("/ask/sync", json={
            "question": f"久桐公司2024财年{metric}是多少？", "document_id": document["id"],
        }).json()

    for metric, amount, row in (
        ("Product revenue", "400百万美元", 4),
        ("Product cost of revenue", "240百万美元", 6),
        ("Basic earnings per share", "2.25美元/股", 8),
        ("Basic weighted average shares outstanding", "51百万股", 10),
    ):
        result = ask(metric)
        assert result["status"] == "done", result
        assert amount in result["answer"]
        location = result["citations"][0]["location"]
        assert (location["table"], location["row"], location["column"]) == (1, row, 2)
        assert {"kind": "html", "table": 1, "row": row - 1, "column": 1} in location["headers"]
    assert ask("Basic")["status"] == "insufficient"


def test_html_requested_statement_filters_same_name_rows_and_yoy(tmp_path, client):
    html = """<h2>INCOME STATEMENTS</h2><p>合并报表 单位：万元</p>
    <table><tr><th>Year Ended June 30,</th><th>2024</th></tr>
    <tr><td>Net income</td><td>125</td></tr></table>
    <h2>Financial summary</h2><p>合并报表 单位：万元</p>
    <table><tr><th>Year Ended June 30,</th><th>2024</th><th>2023</th></tr>
    <tr><td>Net income</td><td>111</td><td>100</td></tr></table>"""
    (tmp_path / "常桐公司年报.html").write_text(html, encoding="utf-8")
    document = import_directory(tmp_path, "--reparse")[0]

    def ask(section, suffix="是多少"):
        return client.post("/ask/sync", json={
            "question": f"常桐公司2024财年在 {section} 中的NET INCOME{suffix}？",
            "document_id": document["id"],
        }).json()

    income = ask("Income Statements")
    assert income["status"] == "done", income
    assert "125万元" in income["answer"]
    assert [c["location"]["table"] for c in income["citations"]] == [1]
    assert ask("Balance Sheets")["status"] == "insufficient"

    yoy = ask("Income Statements", "同比增长多少")
    assert yoy["status"] == "insufficient", yoy
    assert [c["location"]["table"] for c in yoy["citations"]] == [1]
    assert [t["node"] for t in yoy["trace"]].count("disclosure_supplement") == 1


def test_scanned_continuation_cites_previous_page_headers(tmp_path, client):
    from PIL import Image, ImageDraw, ImageFont

    def scanned_page(lines):
        page = Image.new("RGB", (1420, 620), "white")
        draw = ImageDraw.Draw(page)
        font_name = "arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf"
        font = ImageFont.truetype(font_name, size=57)
        for y, cells in lines:
            for x, content in cells:
                draw.text((x, y), content, font=font, fill="black")
        return page

    first = scanned_page([
        (60, [(100, "Consolidated income statement")]),
        (170, [(100, "Unit: CNY")]),
        (300, [(100, "Item"), (680, "2024"), (1090, "2023")]),
    ])
    continuation = scanned_page([
        (70, [(100, "Continued")]),
        (290, [(100, "Revenue"), (680, "120"), (1090, "100")]),
    ])
    first.save(tmp_path / "丙桐公司年报.pdf", save_all=True, append_images=[continuation])
    result = import_directory(tmp_path)[0]
    assert result["status"] == "imported", result
    answer = client.post("/ask/sync", json={
        "question": "丙桐公司2024年Revenue同比增长多少？", "document_id": result["id"],
    }).json()
    assert answer["status"] == "done", (result, answer)
    assert "(120 − 100) ÷ 100 = 20%" in answer["answer"]
    locations = [c["location"] for c in answer["citations"]]
    assert [location["page"] for location in locations] == [2, 2]
    assert {p["page"] for p in locations[0]["headers"]} == {1, 2}


def test_scanned_note_column_does_not_change_the_metric_name(tmp_path, client):
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("RGB", (1480, 620), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 57)
    for y, cells in [
        (40, [(100, "Consolidated income statement")]),
        (133, [(100, "Unit: CNY")]),
        (268, [(100, "Item"), (465, "Notes"), (850, "2024"), (1190, "2023")]),
        (392, [(100, "Revenue"), (473, "53"), (850, "120"), (1190, "100")]),
    ]:
        for x, label in cells:
            draw.text((x, y), label, font=font, fill="black")
    page.save(tmp_path / "寻桐公司年报.pdf")
    entry = import_directory(tmp_path, "--reparse")[0]
    answer = client.post("/ask/sync", json={
        "document_id": entry["id"], "question": "2024年合并Revenue是多少？",
    }).json()
    assert answer["status"] == "done", answer
    assert "120元" in answer["answer"]
    assert answer["citations"][0]["location"]["page"] == 1


def test_scanned_currency_legend_beside_the_title_is_kept_as_evidence(tmp_path, client):
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("RGB", (1480, 620), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 57)
    for y, cells in [
        (60, [(100, "Consolidated income statement"), (1160, "CNY")]),
        (243, [(100, "Item"), (850, "2024"), (1190, "2023")]),
        (377, [(100, "Revenue"), (850, "125"), (1190, "100")]),
    ]:
        for x, label in cells:
            draw.text((x, y), label, font=font, fill="black")
    page.save(tmp_path / "泽桐公司年报.pdf")
    entry = import_directory(tmp_path, "--reparse")[0]
    answer = client.post("/ask/sync", json={
        "document_id": entry["id"], "question": "2024年合并Revenue是多少？",
    }).json()
    assert answer["status"] == "done", answer
    assert "125元" in answer["answer"]
    location = answer["citations"][0]["location"]
    assert any(h["bbox"][0] > 1000 and h["bbox"][1] < 130 for h in location["headers"])


def test_per_share_unit_overrides_statement_scale_and_beats_generic_revenue(tmp_path, client):
    (tmp_path / "翎桐公司年报.html").write_text("""<h2>合并利润表</h2><p>人民币千元</p>
<table><tr><th>项目</th><th>2025年度</th><th>2024年度</th></tr>
<tr><td>收益</td><td>7934</td><td>6249</td></tr>
<tr><td>基本每股收益（元／股）</td><td>0.94</td><td>1.11</td></tr></table>""", encoding="utf-8")
    entry = import_directory(tmp_path, "--reparse")[0]
    answer = client.post("/ask/sync", json={
        "document_id": entry["id"], "question": "2025年基本每股收益是多少？",
    }).json()
    assert answer["status"] == "done" and "0.94元/股" in answer["answer"], answer
    assert answer["citations"][0]["location"]["row"] == 3
    for question in ("2025年稀释每股收益是多少？", "2025年和2024年基本每股收益合计多少？"):
        declined = client.post("/ask/sync", json={
            "document_id": entry["id"], "question": question,
        }).json()
        assert declined["status"] == "insufficient", declined


def test_scanned_body_text_does_not_supply_the_statement_scope(tmp_path, client):
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("RGB", (1480, 720), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 55)
    for y, cells in [
        (40, [(100, "Income statement"), (1200, "CNY")]),
        (200, [(100, "Item"), (850, "2024"), (1190, "2023")]),
        (342, [(100, "Revenue"), (850, "125"), (1190, "100")]),
        (490, [(100, "Consolidated grants"), (850, "8"), (1190, "5")]),
    ]:
        for x, label in cells:
            draw.text((x, y), label, font=font, fill="black")
    page.save(tmp_path / "凌桐公司年报.pdf")
    entry = import_directory(tmp_path, "--reparse")[0]
    answer = client.post("/ask/sync", json={
        "document_id": entry["id"], "question": "2024年合并Revenue是多少？",
    }).json()
    assert answer["status"] == "insufficient", answer
    assert "125元" not in answer["answer"]


def test_scanned_restatement_caption_applies_only_to_its_column(tmp_path, client):
    from PIL import Image, ImageDraw, ImageFont

    suffix = uuid.uuid4().hex[:8].translate(str.maketrans("0123456789", "ghijklmnop"))
    company = f"绛桐{suffix}公司"
    (tmp_path / f"{company}原披露.html").write_text(
        f"<title>{company}</title>"
        "<h2>Consolidated income statement</h2><p>Unit: CNY</p>"
        "<table><tr><th>Item</th><th>2024</th><th>2023</th></tr>"
        "<tr><td>Revenue</td><td>119</td><td>101</td></tr></table>",
        encoding="utf-8",
    )
    page = Image.new("RGB", (1480, 720), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 54)
    for y, cells in [
        (42, [(100, "Consolidated income statement"), (1180, "CNY")]),
        (213, [(100, "Item"), (850, "2024"), (1190, "2023")]),
        (305, [(1120, "(Restated)")]),
        (467, [(100, "Revenue"), (850, "120"), (1190, "100")]),
    ]:
        for x, label in cells:
            draw.text((x, y), label, font=font, fill="black")
    page.save(tmp_path / f"{company}新披露.pdf", title=company)
    assert all(doc["status"] == "imported" for doc in import_directory(tmp_path))

    latest = client.post("/ask/sync", json={"question": f"{company}2024年合并Revenue是多少？"}).json()
    assert latest["status"] == "done" and "不同披露" in latest["answer"], latest
    assert "重述值" not in latest["answer"]
    prior = client.post("/ask/sync", json={"question": f"{company}2023年合并Revenue是多少？"}).json()
    assert prior["status"] == "done" and "重述值为 100元" in prior["answer"], prior


def test_word_number_can_be_verified_in_the_original(tmp_path, client):
    from docx import Document

    doc = Document()
    doc.add_heading("合并利润表", 2)
    doc.add_paragraph("单位：亿元")
    table = doc.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [("项目", "2024年度"), ("营业收入", "39.6")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    # Keep name-based retrieval while making the source unique across repeated DB runs.
    company = "丁桐" + "".join(secrets.choice("甲乙丙丁戊己庚辛壬癸") for _ in range(8)) + "公司"
    doc.core_properties.identifier = company
    original = tmp_path / f"{company}年报.docx"
    doc.save(original)
    imported = import_directory(tmp_path)[0]
    assert imported["status"] == "imported", imported
    response = client.post("/ask/sync", json={"question": f"{company}2024年营收是多少？"}).json()
    assert response["status"] == "done", response
    assert "39.6亿元" in response["answer"]
    cite = response["citations"][0]
    assert cite["location"]["table"] == 1
    assert cite["location"]["row"] == 2
    downloaded = client.get(cite["original_url"])
    assert downloaded.content == original.read_bytes()
    assert downloaded.headers["content-disposition"].startswith("attachment;")


def test_report_prediction_is_attributed_and_cannot_replace_actuals(tmp_path, client):
    book = Workbook()
    sheet = book.active
    sheet.title = "合并业绩预测"
    sheet.append(["单位：亿元"])
    sheet.append(["项目", "2025年度"])
    sheet.append(["营业收入", 12])
    filename = "戊桐公司预测.xlsx"
    book.save(tmp_path / filename)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({filename: {
        "publisher": "戊桐公司管理层", "report_date": "2024-12-31",
    }}, ensure_ascii=False), encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(manifest))[0]["id"]
    predicted = client.post("/ask/sync", json={
        "question": "报告预计明年营业收入多少？", "document_id": doc_id,
    }).json()
    assert predicted["status"] == "done", predicted
    assert all(term in predicted["answer"] for term in [
        "戊桐公司管理层", "2024-12-31", "2025", "12亿元",
    ])
    actual = client.post("/ask/sync", json={
        "question": "戊桐公司2025年营业收入是多少？", "document_id": doc_id,
    }).json()
    assert actual["status"] == "insufficient", actual
    assert "12亿元" not in actual["answer"]


def test_missing_operand_is_recovered_once_within_user_scope(tmp_path, client):
    for year, value in [(2024, 120), (2023, 100)]:
        book = Workbook()
        sheet = book.active
        sheet.title = "合并利润表"
        sheet.append(["单位：万元"])
        sheet.append(["项目", f"{year}年度"])
        sheet.append(["营业收入", value])
        book.save(tmp_path / f"己桐公司{year}年报.xlsx")
    entries = {item["file"]: item["id"] for item in import_directory(tmp_path)}
    question = "己桐公司2024年营收同比增长多少？"
    scoped = client.post("/ask/sync", json={
        "question": question, "document_id": entries["己桐公司2024年报.xlsx"],
    }).json()
    assert scoped["status"] == "insufficient", scoped
    assert "120万元" in scoped["answer"]
    all_disclosures = client.post("/ask/sync", json={"question": question}).json()
    assert all_disclosures["status"] == "done", all_disclosures
    assert "20%" in all_disclosures["answer"]
    assert len([s for s in all_disclosures["trace"] if s["node"] == "disclosure_supplement"]) == 1
    assert {c["source"] for c in all_disclosures["citations"]} == set(entries)


def test_restated_value_does_not_overwrite_the_original_disclosure(tmp_path, client):
    for filename, period, number in [
        ("庚桐公司原始年报.html", "2024年度", 8250),
        ("庚桐公司后续年报.html", "2024年度调整后", 8130),
    ]:
        (tmp_path / filename).write_text(
            f"<h2>合并利润表</h2><p>单位：万元</p><table><tr><th>项目</th><th>{period}</th>"
            f"</tr><tr><td>营业收入</td><td>{number}</td></tr></table>",
            encoding="utf-8-sig",
        )
    entries = {item["file"]: item["id"] for item in import_directory(tmp_path)}
    question = "庚桐公司2024年营业收入是多少？"
    unscoped = client.post("/ask/sync", json={"question": question}).json()
    assert unscoped["status"] == "done", unscoped
    assert "首次披露" in unscoped["answer"] and "重述值" in unscoped["answer"]
    assert "8250万元" in unscoped["answer"] and "8130万元" in unscoped["answer"]
    assert {c["document_id"] for c in unscoped["citations"]} == set(entries.values())
    scoped = client.post("/ask/sync", json={
        "question": question, "document_id": entries["庚桐公司原始年报.html"],
    }).json()
    assert scoped["status"] == "done" and "8250万元" in scoped["answer"]
    assert "8130万元" not in scoped["answer"]


def test_external_vision_receives_only_explicitly_authorized_document(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from PIL import Image

    requests = []

    class VisionService(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            words = [
                ("Consolidated income statement", [20, 30, 350, 60]),
                ("Unit: CNY", [20, 85, 180, 115]),
                ("Item", [20, 150, 75, 170]),
                ("2024", [350, 150, 420, 170]),
                ("Revenue", [20, 220, 140, 240]),
                ("120", [355, 220, 415, 240]),
            ]
            content = json.dumps({
                "words": [{"text": word, "bbox": box, "confidence": 0.99} for word, box in words],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), VisionService) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("FINRAG_VISION_URL", f"http://127.0.0.1:{server.server_port}")
            for name, width in [("辛桐公司授权.pdf", 500), ("壬桐公司本地.pdf", 600)]:
                Image.new("RGB", (width, 400), "white").save(tmp_path / name)
            manifest = tmp_path / "manifest.json"
            manifest.write_text(json.dumps({
                "辛桐公司授权.pdf": {"external_vision": True},
            }), encoding="utf-8")
            result = import_directory(tmp_path, "--manifest", str(manifest))
        finally:
            server.shutdown()
            worker.join()
    entries = {row["file"]: row for row in result}
    assert len(requests) == 1
    assert requests[0].startswith(b"\x89PNG")
    assert entries["辛桐公司授权.pdf"]["status"] == "imported"
    assert entries["壬桐公司本地.pdf"]["status"] == "imported"
    assert entries["壬桐公司本地.pdf"]["values"] == 0


def test_calculations_use_distinct_compatible_operands(tmp_path, client):
    f = tmp_path / "癸桐公司年报.html"
    f.write_text("""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年度</th><th>2023年度</th></tr>
    <tr><td>营业收入</td><td>120</td><td>100</td></tr>
    <tr><td>营业成本</td><td>60</td><td>0</td></tr>
    <tr><td>主营业务收入</td><td>90</td><td>85</td></tr></table>""",
        encoding="utf-8-sig",
    )
    doc_id = import_directory(tmp_path)[0]["id"]
    for question, expected in [
        ("2024年营业收入与营业成本的差额", "120 − 60 = 60万元"),
        ("2024年营业成本占营业收入的比例", "60 ÷ 120 = 50%"),
        ("2024年和2023年的营业收入合计", "120 + 100 = 220万元"),
    ]:
        result = client.post("/ask/sync", json={"question": question, "document_id": doc_id}).json()
        assert result["status"] == "done", result
        assert expected in result["answer"]
        assert len(result["citations"]) == 2
    for question, expected in [
        ("2024年营业成本同比增长多少", "分母为零"),
        ("2024年营业收入和主营业务收入合计多少", "重叠"),
    ]:
        result = client.post("/ask/sync", json={"question": question, "document_id": doc_id}).json()
        assert result["status"] == "insufficient", result
        assert expected in result["answer"]


def test_cross_quarter_difference_preserves_operand_period_and_scope(tmp_path, client):
    report = tmp_path / "单季对比公司.html"
    report.write_text("""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年第一季度</th><th>2023年第一季度</th>
    <th>2023年第二季度</th></tr><tr><td>营业收入</td><td>100</td><td>20</td><td>60</td></tr>
    </table><h2>母公司利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2023年第二季度</th></tr>
    <tr><td>营业收入</td><td>30</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path)[0]["id"]
    for question, expected in [
        ("2024年第一季度合并营收和2023年第二季度合并营收相差多少",
         "100 − 60 = 40万元"),
        ("2023年第二季度合并营收和2024年第一季度合并营收相差多少",
         "100 − 60 = 40万元"),
        ("2023年第二季度合并营收减去2024年第一季度合并营收是多少",
         "60 − 100 = -40万元"),
    ]:
        request = {"question": question, "document_id": doc_id}
        sync = client.post("/ask/sync", json=request).json()
        stream = client.post("/ask", json=request)
        final = [json.loads(line[6:]) for line in stream.text.splitlines()
                 if line.startswith("data: ")][-1]
        assert sync["status"] == "done" and expected in sync["answer"], sync
        assert sync["answer"] == final["answer"] and sync["citations"] == final["citations"]
        assert {c["location"]["column"] for c in sync["citations"]} == {2, 4}
    mixed = client.post("/ask/sync", json={
        "question": "2024年第一季度合并营收与2023年第二季度母公司营收相差多少",
        "document_id": doc_id,
    }).json()
    assert mixed["status"] == "insufficient" and "口径" in mixed["answer"], mixed
    assert "100万元" in mixed["answer"] and "30万元" in mixed["answer"]
    same_year = client.post("/ask/sync", json={
        "question": "2023年第一季度和第二季度合并营收相差多少", "document_id": doc_id,
    }).json()
    assert same_year["status"] == "done" and "60 − 20 = 40万元" in same_year["answer"], same_year
    assert {c["location"]["column"] for c in same_year["citations"]} == {3, 4}


def test_financial_operands_remain_bound_to_the_requested_year(tmp_path, client):
    f = tmp_path / "双期公司.html"
    f.write_text("""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
    <tr><td>国内收入</td><td>100</td><td>30</td></tr>
    <tr><td>海外收入</td><td>200</td><td>40</td></tr></table>""", encoding="utf-8")
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps({
        f.name: {"company": "双期公司", "additive_groups": [["国内收入", "海外收入"]]},
    }, ensure_ascii=False), encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(metadata))[0]["id"]
    request = {"question": "2024年国内收入和2023年海外收入合计", "document_id": doc_id}
    response = client.post("/ask/sync", json=request).json()
    assert response["status"] == "done" and "100 + 40 = 140万元" in response["answer"], response
    assert len(response["citations"]) == 2
    request["question"] = "2023、2024年国内和海外收入合计"
    response = client.post("/ask/sync", json=request).json()
    assert response["status"] == "insufficient" and "逐年" in response["answer"], response


@pytest.mark.parametrize(("heads", "question"), [
    (("2024年前三季度", "2023年"), "2024年第三季度营业收入是多少"),
    (("2024年1-6月", "2023年"), "2024年6月营业收入是多少"),
    (("2025E", "2024年"), "2025年实际营业收入是多少"),
    (("2024年", "2023年"), "2023年净利润是多少"),
])
def test_financial_values_keep_their_own_header(tmp_path, client, heads, question):
    f = tmp_path / "表头公司.html"
    f.write_text(f"""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>{heads[0]}</th><th>{heads[1]}</th></tr>
    <tr><td>营业收入</td><td>120</td><td>80</td></tr>
    <tr><th>项目</th><th>2022年</th><th>附注</th></tr>
    <tr><td>净利润</td><td>20</td><td>7</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path)[0]["id"]
    response = client.post("/ask/sync", json={"question": question, "document_id": doc_id}).json()
    assert response["status"] == "insufficient", response
    if heads[0] == "2025E":
        assert "仅查到预测披露" in response["answer"]
        assert response["citations"][0]["location"]["column"] == 2


@pytest.mark.parametrize(("attributed", "paragraph"), [
    (True, "管理层披露，2024年营业收入下降主要受销量下滑影响。"),
    (False, "管理层披露，2024年营业收入下降，同期销量下滑。"),
    (False, "管理层披露，2024年营业收入下降，利润下降主要受利息增加影响。"),
])
def test_disclosure_reason_uses_attributed_passage_or_reports_gap(tmp_path, client, attributed, paragraph):
    f = tmp_path / "解释公司.html"
    f.write_text(f"""<h2>经营讨论</h2><p>{paragraph}</p>
    <h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
    <tr><td>营业收入</td><td>92</td><td>100</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path)[0]["id"]
    request = {"question": "2024年营业收入同比下降多少，为什么下降", "document_id": doc_id}
    result = client.post("/ask/sync", json=request).json()
    stream = client.post("/ask", json=request)
    final = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")][-1]
    assert final["answer"] == result["answer"]
    assert final["citations"] == result["citations"]
    assert "-8%" in result["answer"]
    if attributed:
        assert result["status"] == "done", result
        assert paragraph in result["answer"]
        assert result["citations"][-1]["location"]["block"] == 2
    else:
        assert result["status"] == "insufficient", result
        assert "未说明原因" in result["answer"]
        assert len(result["citations"]) == 2
    assert [step["node"] for step in result["trace"]].count("disclosure_supplement") == 1


@pytest.mark.parametrize(("heading", "paragraph", "status"), [
    ("海外业务", "2024年海外营业收入同比下降15%，主要受销量下滑影响。", "insufficient"),
    ("集团合并营业收入", "2024年营业收入同比下降15%，主要受销量下滑影响。", "insufficient"),
    ("集团合并营业收入", "2024年营业收入同比下降8%。主要受销量下滑影响。", "done"),
])
def test_disclosure_reason_matches_the_verified_change(tmp_path, client, heading, paragraph, status):
    report = tmp_path / "归因口径公司.html"
    report.write_text(f"""<h2>{heading}</h2><p>{paragraph}</p>
    <h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
    <tr><td>营业收入</td><td>92</td><td>100</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path, "--reparse")[0]["id"]
    request = {"question": "2024年合并营业收入同比下降多少，为什么下降？", "document_id": doc_id}
    sync = client.post("/ask/sync", json=request).json()
    final = [json.loads(line[6:]) for line in client.post("/ask", json=request).text.splitlines()
             if line.startswith("data: ")][-1]
    assert sync["status"] == status, sync
    assert "-8%" in sync["answer"] and ("销量下滑" in sync["answer"]) == (status == "done")
    assert sync["answer"] == final["answer"] and sync["citations"] == final["citations"]
    if status == "done":
        assert sync["citations"][-1]["location"]["block"] == 2


def test_html_div_reason_links_its_heading_and_adjacent_paragraph(tmp_path, client):
    from bs4 import BeautifulSoup

    report = tmp_path / "区块归因公司.html"
    metric_mentions = "<div>营业收入列在下方的财务报表中。</div>" * 85
    report.write_text(f"""<html><body>{metric_mentions}
    <div class="layout"><div role="heading">集团合并营业收入</div>
    <div id="movement">2024年<span>营业</span><span>收入</span>同比下降8%。</div>
    <div id="cause"><span>主要受</span><span>销量下滑影响。</span>
    <span style="display: none">隐藏口径</span></div>
    <div hidden><div>2024年合并营业收入同比下降8%，主要受异常数据影响。</div></div></div>
    <div><div>2024年营业收入同比下降8%，主要受渠道变动影响。</div></div>
    <div>
    <div><strong>海外业务</strong></div>
    <div>2024年营业收入同比下降8%，主要受汇率变动影响。</div></div>
    <h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
    <tr><td>营业收入</td><td>92</td><td>100</td></tr></table></body></html>""", encoding="utf-8")
    doc_id = import_directory(tmp_path, "--reparse")[0]["id"]
    request = {"question": "2024年合并营业收入同比下降多少，为什么下降？", "document_id": doc_id}
    sync = client.post("/ask/sync", json=request).json()
    final = [json.loads(line[6:]) for line in client.post("/ask", json=request).text.splitlines()
             if line.startswith("data: ")][-1]
    assert sync["status"] == "done" and "销量下滑" in sync["answer"], sync
    assert all(term not in sync["answer"] for term in ("汇率变动", "异常数据", "渠道变动"))
    assert sync["answer"] == final["answer"] and sync["citations"] == final["citations"]
    assert [step["node"] for step in sync["trace"]].count("disclosure_supplement") == 1
    citation = sync["citations"][-1]
    assert "隐藏口径" not in citation["text"]
    html = BeautifulSoup(client.get(citation["original_url"]).content, "html.parser")
    location = citation["location"]
    assert html.select_one(location["selector"])["id"] == "cause"
    assert html.select_one(location["preceding"]["selector"])["id"] == "movement"
    assert html.select_one(location["heading"]["selector"]).get_text(strip=True) == "集团合并营业收入"


@pytest.mark.parametrize(("subject", "percent", "total", "expected"), [
    ("Consolidated revenues", "12", "11.2", "done"),
    ("Services revenues", "12", "11.2", "insufficient"),
    ("Consolidated revenues", "13", "11.2", "insufficient"),
    ("Consolidated revenues", "12", "11.8", "insufficient"),
])
def test_html_english_div_reason_checks_subject_and_disclosed_rounding(
    tmp_path, client, subject, percent, total, expected,
):
    report = tmp_path / "英文归因公司.html"
    report.write_text(f"""<div><font>•</font><font>{subject} in Q4 2024 increased {percent}%
    year over year to ${total} billion, primarily driven by higher unit sales.</font></div>
    <div>CONSOLIDATED STATEMENTS OF INCOME</div><div>(In millions)</div><table>
    <tr><th></th><th colspan="2">Quarter Ended December 31,</th></tr>
    <tr><th></th><th>2024</th><th>2023</th></tr>
    <tr><td>Revenues</td><td>11249</td><td>10000</td></tr></table>""", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({report.name: {"fiscal_year_end": "12-31",
                                                  "html_tables": {"1": {"currency": "USD"}}}}),
                        encoding="utf-8")
    doc_id = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]["id"]
    result = client.post("/ask/sync", json={"document_id": doc_id, "question":
        "2024年第4季度合并Revenues同比增长多少，为什么增长？"}).json()
    assert result["status"] == expected and "12.49%" in result["answer"], result
    assert ("higher unit sales" in result["answer"]) == (expected == "done")


def test_word_reason_can_inherit_scope_from_a_locatable_heading(tmp_path, client):
    from docx import Document

    report = Document()
    report.add_heading("集团合并营业收入", level=2)
    report.add_paragraph("2024年营业收入同比下降8%。")
    report.add_paragraph("主要受销量下滑影响。")
    report.add_heading("合并利润表", level=2)
    report.add_paragraph("单位：万元")
    table = report.add_table(rows=2, cols=3)
    for row, values in zip(table.rows, [("项目", "2024年", "2023年"), ("营业收入", "92", "100")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    report.save(tmp_path / "文字归因公司.docx")
    doc = import_directory(tmp_path, "--reparse")[0]
    reply = client.post("/ask/sync", json={
        "question": "2024年合并营业收入同比下降多少，为什么下降？", "document_id": doc["id"],
    }).json()
    assert reply["status"] == "done" and "销量下滑" in reply["answer"], reply
    cause = reply["citations"][-1]["location"]
    assert (cause["heading"]["paragraph"], cause["preceding"]["paragraph"], cause["paragraph"]) == (1, 2, 3)


def test_scanned_reason_preserves_two_adjacent_lines_in_one_citation(tmp_path, client):
    from PIL import Image, ImageDraw, ImageFont

    font_file = "msyh.ttc" if sys.platform == "win32" else "NotoSansCJK-Regular.ttc"
    try:
        font = ImageFont.truetype(font_file, 48)
    except OSError:
        pytest.skip("需要支持中文的本地字体")
    image = Image.new("RGB", (1420, 740), "white")
    draw = ImageDraw.Draw(image)
    for x, y, text in [
        (110, 40, "合并利润表"), (110, 120, "单位：万元"),
        (110, 230, "项目"), (680, 230, "2024"), (1080, 230, "2023"),
        (110, 330, "营业收入"), (680, 330, "92"), (1080, 330, "100"),
        (110, 530, "2024年合并营业收入同比下降8%，"),
        (110, 585, "主要受销量下滑影响。"),
    ]:
        draw.text((x, y), text, font=font, fill="black")
    image.save(tmp_path / "扫描归因公司.pdf")
    doc = import_directory(tmp_path, "--reparse")[0]
    result = client.post("/ask/sync", json={
        "question": "2024年合并营业收入同比下降多少，为什么下降？", "document_id": doc["id"],
    }).json()
    assert result["status"] == "done", (doc, result)
    assert "销量下滑" in result["answer"]
    cause = result["citations"][-1]["location"]
    assert cause["page"] == 1 and cause["bbox"][3] - cause["bbox"][1] > 50


def test_duplicate_and_review_use_one_original_and_keep_correction_history(tmp_path, client):
    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["单位：万元"])
    sheet.append(["项目", "2024年度"])
    sheet.append(["营业收入", "=SUM(80,40)"])
    sheet.append(["营业成本", 60])
    original = tmp_path / "子桐公司年报.xlsx"
    book.save(original)
    (tmp_path / "副本.xlsx").write_bytes(original.read_bytes())
    (tmp_path / "破损.docx").write_bytes(b"broken")
    result = import_directory(tmp_path)
    assert sorted(row["status"] for row in result) == ["failed", "imported", "skipped"]
    entry = next(row for row in result if row["status"] == "imported")
    doc_id = entry["id"]
    request = {"question": "2024年营业收入多少？", "document_id": doc_id}
    response = client.post("/ask/sync", json=request).json()
    assert response["status"] == "insufficient", response
    file = tmp_path / "corrections.json"
    file.write_text(json.dumps([{
        "document_id": doc_id, "ordinal": entry["pending"][0]["ordinal"],
        "value": "120", "reason": "已与原表签字版核对",
    }], ensure_ascii=False), encoding="utf-8")
    updates = run_ingest("--corrections", str(file))
    assert updates[0]["status"] == "corrected", updates
    reviewed = client.post("/ask/sync", json=request).json()
    assert reviewed["status"] == "done", reviewed
    assert "120万元" in reviewed["answer"]
    history = run_ingest("--history", doc_id)
    assert history[-1]["before"]["uncertain"]
    assert history[-1]["after"]["value"] == "120"
    assert history[-1]["reason"] == "已与原表签字版核对"


def test_stored_original_can_be_reparsed_and_old_correction_locates_same_cell(tmp_path, client):
    import asyncio

    import asyncpg

    from app.core.config import get_settings

    f = tmp_path / "旧值公司.html"
    f.write_text("""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th></tr>
    <tr><td>营业收入</td><td>120</td></tr>
    <tr><td>营业成本</td><td>?</td></tr></table>""", encoding="utf-8")
    entry = import_directory(tmp_path)[0]
    doc_id = entry["id"]
    f.unlink()

    async def mark_legacy():
        db = await asyncpg.connect(get_settings().pg_dsn)
        try:
            await db.execute(
                "UPDATE rag.disclosure_documents SET parser_version=0 WHERE id=$1", doc_id,
            )
            await db.execute(
                "UPDATE rag.disclosure_values SET ordinal=17 WHERE document_id=$1 AND ordinal=2",
                doc_id,
            )
        finally:
            await db.close()

    asyncio.run(mark_legacy())
    result = run_ingest("--reparse-stored", doc_id)
    assert result[0]["status"] == "reparsed", result
    correction = tmp_path / "corrections.json"
    correction.write_text(json.dumps([{
        "document_id": doc_id, "ordinal": 17, "value": "60", "reason": "对照原格",
    }], ensure_ascii=False), encoding="utf-8")
    assert run_ingest("--corrections", str(correction))[0]["status"] == "corrected"
    answer = client.post("/ask/sync", json={
        "question": "2024年营业成本是多少", "document_id": doc_id,
    }).json()
    assert answer["status"] == "done" and "60万元" in answer["answer"], answer


def test_legacy_report_keeps_the_confirmed_cell_available_during_migration(tmp_path, client):
    import asyncio

    import asyncpg

    from app.core.config import get_settings

    report = tmp_path / "旧表头核查公司.html"
    report.write_text("""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
    <tr><td>营业收入</td><td>120</td><td>80</td></tr>
    <tr><th>项目</th><th>2022年</th><th>附注</th></tr>
    <tr><td>净利润</td><td>20</td><td>7</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path, "--reparse")[0]["id"]

    async def seed_old_parser_result():
        db = await asyncpg.connect(get_settings().pg_dsn)
        try:
            await db.execute("UPDATE rag.disclosure_documents SET parser_version=0 WHERE id=$1", doc_id)
            await db.execute("""INSERT INTO rag.disclosure_values (document_id, ordinal, year, metric, payload)
                SELECT document_id, 17, 2023, metric, payload ||
                    '{"year":2023,"period":"2023年","value":"7","raw":"7",
                      "location":{"kind":"html","table":1,"row":4,"column":3,
                        "headers":[{"kind":"html","table":1,"row":1,"column":3}]}}'::jsonb
                FROM rag.disclosure_values WHERE document_id=$1 AND year=2022""", doc_id)
        finally:
            await db.close()

    asyncio.run(seed_old_parser_result())
    good = {"question": "2023年营业收入是多少？", "document_id": doc_id}
    sync = client.post("/ask/sync", json=good).json()
    final = [json.loads(line[6:]) for line in client.post("/ask", json=good).text.splitlines()
             if line.startswith("data: ")][-1]
    assert sync["status"] == "done" and "80万元" in sync["answer"], sync
    assert sync["answer"] == final["answer"] and sync["citations"] == final["citations"]
    bad = client.post("/ask/sync", json={**good, "question": "2023年净利润是多少？"}).json()
    assert bad["status"] == "insufficient" and "待核验" in bad["answer"], bad
    assert all("7万元" not in source["text"] for source in bad["citations"])


def test_reparse_flags_reviewed_cell_when_its_financial_meaning_changes(tmp_path, client):
    import asyncio

    import asyncpg

    from app.core.config import get_settings

    report = tmp_path / "旧预测公司.html"
    report.write_text("""<h2>合并利润表</h2><p>单位：万元</p>
    <table><tr><th>项目</th><th>2025E</th><th>2024年</th></tr>
    <tr><td>营业收入</td><td>5500</td><td>4200</td></tr></table>""", encoding="utf-8")
    doc_id = import_directory(tmp_path, "--reparse")[0]["id"]

    async def seed_old_parser_result():
        db = await asyncpg.connect(get_settings().pg_dsn)
        try:
            await db.execute("UPDATE rag.disclosure_documents SET parser_version=0 WHERE id=$1", doc_id)
            await db.execute("""UPDATE rag.disclosure_values
               SET payload = payload || '{"prediction":false,"reviewed":true,"value":"5510"}'::jsonb
               WHERE document_id=$1 AND year=2025""", doc_id)
        finally:
            await db.close()

    asyncio.run(seed_old_parser_result())
    reparsed = run_ingest("--reparse-stored", doc_id)[0]
    assert reparsed["status"] == "reparsed", reparsed
    assert [item["locator"]["prediction"] for item in reparsed["pending"]] == [True]
    current = client.post("/ask/sync", json={
        "question": "2024年实际营业收入是多少？", "document_id": doc_id,
    }).json()
    assert current["status"] == "done" and "4200万元" in current["answer"]


def test_labeled_financial_figure_in_word_preserves_image_coordinates(tmp_path, client):
    from io import BytesIO

    from docx import Document
    from PIL import Image, ImageDraw, ImageFont

    figure = Image.new("RGB", (1350, 480), "white")
    draw = ImageDraw.Draw(figure)
    font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 62)
    draw.rectangle((560, 200, 800, 410), fill="lightblue")
    draw.text((230, 60), "2024 Revenue: 120 CNY", fill="black", font=font)
    data = BytesIO()
    figure.save(data, format="PNG")
    data.seek(0)
    document = Document()
    document.add_heading("Consolidated income statement", 2)
    document.add_picture(data)
    document.save(tmp_path / "丑桐公司图表.docx")
    entry = import_directory(tmp_path)[0]
    assert entry["status"] == "imported", entry
    answer = client.post("/ask/sync", json={
        "question": "丑桐公司2024年Revenue是多少？", "document_id": entry["id"],
    }).json()
    assert answer["status"] == "done", answer
    assert "120元" in answer["answer"]
    assert answer["citations"][0]["location"]["image"] == 1
    assert len(answer["citations"][0]["location"]["bbox"]) == 4


def test_model_candidate_cannot_substitute_similar_financial_metric(tmp_path, client, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from app.core.config import get_settings
    from app.rag.llm import _llm_singleton

    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["单位：万元"])
    sheet.append(["项目", "2024年度"])
    sheet.append(["营业收入", 120])
    filename = "寅桐公司年报.xlsx"
    book.save(tmp_path / filename)
    unauth_doc_id = import_directory(tmp_path)[0]["id"]
    prompts = []

    class ModelServer(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompts.append(payload)
            prompt_text = payload["messages"][0]["content"]
            if "财务指标元数据选行器" in prompt_text:
                # Attempt a disallowed substitution: must not bind similar metric.
                answer = json.dumps({
                    "selected_ids": [1],
                    "match_type": "similar",
                    "missing": "metric",
                })
            elif "财务问答发布前的校验员" in prompt_text:
                data = json.loads(prompt_text.split("\n", 1)[1])
                answer = json.dumps({
                    "coverage": "none",
                    "failure_class": "unanswerable",
                    "answers": [],
                    "checks": [{
                        "id": item["id"],
                        "decision": "missing",
                        "citations": ["c1"],
                        "reason": "证据仅有营业收入，未披露主营业务收入",
                    } for item in data["statements"]],
                }, ensure_ascii=False)
            else:
                answer = "现有证据未披露主营业务收入。[c1]"
            content = json.dumps({"choices": [{"message": {"content": answer}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelServer) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        settings = get_settings()
        monkeypatch.setattr(settings, "llm_mode", "real")
        monkeypatch.setattr(settings, "llm_base_url", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(settings, "llm_api_key", "local-test-key")
        try:
            _llm_singleton.cache_clear()
            # (1) Unauthorized document: 0 outbound LLM calls and NO fallback RAG.
            unauth_result = client.post("/ask/sync", json={
                "document_id": unauth_doc_id, "question": "寅桐公司2024年主营业务收入多少？",
            }).json()
            assert prompts == []
            assert unauth_result["status"] == "insufficient", unauth_result
            assert "120万元" not in unauth_result["answer"]
            assert "disclosure_fallback_rag" not in [s["node"] for s in unauth_result["trace"]]

            # (2) Authorized document: metadata-only selection runs yet cannot substitute metric.
            manifest = tmp_path / "manifest.json"
            manifest.write_text(
                json.dumps({filename: {"external_text_review": True}}),
                encoding="utf-8",
            )
            auth_doc_id = import_directory(tmp_path, "--manifest", str(manifest), "--reparse")[0]["id"]
            auth_result = client.post("/ask/sync", json={
                "document_id": auth_doc_id, "question": "寅桐公司2024年主营业务收入多少？",
            }).json()
        finally:
            _llm_singleton.cache_clear()
            server.shutdown()
            thread.join()
    selector_prompts = [
        p["messages"][0]["content"] for p in prompts
        if "财务指标元数据选行器" in p["messages"][0]["content"]
    ]
    assert len(selector_prompts) == 1
    assert "2024" in selector_prompts[0] and "营业收入" in selector_prompts[0]
    assert "120" not in selector_prompts[0]
    assert auth_result["status"] == "insufficient", auth_result
    assert "120万元" not in auth_result["answer"]


def test_benchmark_scores_answer_and_source_location_through_qa(tmp_path, client):
    from app.eval.disclosure import evaluate

    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["单位：万元"])
    sheet.append(["项目", "2024年度"])
    sheet.append(["营业收入", 120])
    book.save(tmp_path / "卯桐公司年报.xlsx")
    doc_id = import_directory(tmp_path)[0]["id"]
    cases = [{
        "id": "exact", "format": "excel", "answerable": True, "document_id": doc_id,
        "question": "2024年营收是多少？", "answer_parts": ["120万元"],
        "citations": [{"location": {"sheet": "合并利润表", "cell": "B3"}}],
    }, {
        "id": "wrong-cell", "format": "excel", "answerable": True, "document_id": doc_id,
        "question": "2024年营收是多少？", "answer_parts": ["120万元"],
        "citations": [{"location": {"sheet": "合并利润表", "cell": "B2"}}],
    }, {
        "id": "missing", "format": "excel", "answerable": False, "document_id": doc_id,
        "question": "2030年营收是多少？",
    }]
    report = evaluate(cases, lambda request: client.post("/ask/sync", json=request).json())
    assert report["formats"]["excel"] == {
        "answered_correctly": {"numerator": 1, "denominator": 2},
        "answerable_correctly": {"numerator": 1, "denominator": 2},
        "answerable_answered": {"numerator": 2, "denominator": 2},
        "unanswerable_answered": {"numerator": 0, "denominator": 1},
    }


def test_legacy_office_round_trip_preserves_values_and_originals(tmp_path, client):
    executable = os.environ.get("FINRAG_SOFFICE") or shutil.which("soffice")
    if not executable:
        pytest.skip("需要 LibreOffice 验证真实 DOC/XLS 转换")
    source = tmp_path / "source"
    source.mkdir()
    directory = tmp_path / "older"
    directory.mkdir()

    # 从 Writer 的原生格式生成 DOC，避免某些 LibreOffice 版本在 OOXML→DOC 时压平测试表格。
    (source / "辰桐公司年报.fodt").write_text("""<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
 office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.text">
 <office:body><office:text><text:p>合并利润表</text:p><text:p>单位：万元</text:p>
 <table:table table:name="Income"><table:table-column table:number-columns-repeated="2"/>
 <table:table-row><table:table-cell><text:p>项目</text:p></table:table-cell>
 <table:table-cell><text:p>2024年度</text:p></table:table-cell></table:table-row>
 <table:table-row><table:table-cell><text:p>营业收入</text:p></table:table-cell>
 <table:table-cell><text:p>121</text:p></table:table-cell></table:table-row>
 </table:table></office:text></office:body>
</office:document>""", encoding="utf-8")

    book = Workbook()
    sheet = book.active
    sheet.title = "合并利润表"
    sheet.append(["单位：万元"])
    sheet.append(["项目", "2024年度"])
    sheet.append(["营业收入", 122])
    book.save(source / "巳桐公司年报.xlsx")

    profile = (tmp_path / "fixture-office").as_uri()
    for path, target in [("辰桐公司年报.fodt", "doc:MS Word 97"),
                         ("巳桐公司年报.xlsx", "xls:MS Excel 97")]:
        subprocess.run(
            [executable, f"-env:UserInstallation={profile}", "--headless", "--convert-to",
             target, "--outdir", str(directory), str(source / path)],
            timeout=60, check=True, capture_output=True,
        )
    imported = import_directory(directory)
    assert len(imported) == 2, imported
    for item in imported:
        assert item["status"] == "imported", item
        answer = client.post("/ask/sync", json={
            "document_id": item["id"], "question": "2024年营业收入是多少？",
        }).json()
        assert answer["status"] == "done", answer
        value = "121万元" if item["file"].endswith(".doc") else "122万元"
        assert value in answer["answer"]
        response = client.get(answer["citations"][0]["original_url"])
        assert response.content == (directory / item["file"]).read_bytes()


@pytest.mark.parametrize("legacy", [False, True])
def test_native_pdf_uses_table_cell_area_in_original_page(tmp_path, client, legacy):
    operators = b"""BT /F1 16 Tf 35 365 Td (Consolidated income statement) Tj ET
BT /F1 12 Tf 35 345 Td (Unit: CNY) Tj ET
35 310 m 465 310 l 35 280 m 465 280 l 35 250 m 465 250 l S
35 250 m 35 310 l 245 250 m 245 310 l 350 250 m 350 310 l 465 250 m 465 310 l S
BT /F1 12 Tf 45 290 Td (Item) Tj ET
BT /F1 12 Tf 265 290 Td (2024) Tj ET
BT /F1 12 Tf 365 290 Td (2023) Tj ET
BT /F1 12 Tf 45 260 Td (Revenue) Tj ET
BT /F1 12 Tf 265 260 Td (125) Tj ET
BT /F1 12 Tf 365 260 Td (100) Tj ET"""
    (tmp_path / "午桐公司年报.pdf").write_bytes(_native_pdf(operators))
    document = import_directory(tmp_path, "--reparse")[0]
    if legacy:
        import asyncio

        import asyncpg

        from app.core.config import get_settings

        async def simulate_old_parser():
            db = await asyncpg.connect(get_settings().pg_dsn)
            try:
                await db.execute("UPDATE rag.disclosure_documents SET parser_version=0 WHERE id=$1", document["id"])
            finally:
                await db.close()

        asyncio.run(simulate_old_parser())
    answer = client.post("/ask/sync", json={
        "document_id": document["id"], "question": "2024年Revenue是多少？",
    }).json()
    assert answer["status"] == "done", answer
    assert "125元" in answer["answer"]
    location = answer["citations"][0]["location"]
    assert location["page"] == 1
    assert location["bbox"] == [245, 120, 350, 150]


def _native_pdf(*streams: bytes, chinese: bool = False) -> bytes:
    pages = " ".join(f"{4 + 2*i} 0 R" for i in range(len(streams)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{pages}] /Count {len(streams)} >>".encode(),
        (b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H "
         b"/DescendantFonts [<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
         b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> >>] >>"
         if chinese else b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"),
    ]
    for i, operators in enumerate(streams):
        objects.extend([
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 400] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2*i} 0 R >>"
            ).encode(),
            f"<< /Length {len(operators)} >>\nstream\n".encode() + operators + b"\nendstream",
        ])
    raw = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(raw))
        raw += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(raw)
    raw += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode()
    raw += b"".join(f"{pos:010} 00000 n \n".encode() for pos in offsets)
    return raw + (
        f"trailer\n<< /Root 1 0 R /Size {len(objects)+1} >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()


@pytest.mark.parametrize("boundary", [240, 270])
def test_split_correction_keeps_previous_period_only_for_aligned_columns(boundary):
    from evaluation.harness import InMemoryDisclosureCatalog

    def grid(top, edge, rows):
        bottom = top - 30 * len(rows)
        lines = [f"{x} {bottom} m {x} {top} l S" for x in (30, edge, 350, 470)]
        for i in range(len(rows) + 1):
            y = top - 30 * i
            lines.append(f"30 {y} m 470 {y} l S")
        for i, row in enumerate(rows):
            for x, text in zip((35, edge + 5, 355), row):
                if text:
                    raw = text.encode("utf-16-be").hex()
                    lines.append(f"BT /F1 10 Tf {x} {top - 20 - i*30} Td <{raw}> Tj ET")
        return "\n".join(lines).encode()

    original = _native_pdf(
        grid(120, 240, [("项目", "2022年", "2022年"), ("", "更正前", "更正后"),
                        ("归属于母公司所有者的净利润（扣非", "80", "81")]),
        grid(360, boundary, [("前）", "", ""), ("归属于母公司所有者的净利润（扣非后）", "70", "71"),
                             ("项目", "2021年", "2021年"), ("", "更正前", "更正后"),
                             ("净利润", "60", "61")]),
        chinese=True,
    )
    catalog = InMemoryDisclosureCatalog()
    catalog.import_bytes("correction.pdf", original, {})
    assert any(v["year"] == 2021 and v["value"] == "61" for v in catalog.values)
    matches = [v for v in catalog.values if v["value"] == "71"]
    if boundary != 240:
        assert not matches
        return
    row, = matches
    assert row["year"] == 2022 and row["version_tag"] == "after_restatement"
    assert row["location"]["page"] == 2
    assert 1 in {h["page"] for h in row["location"]["headers"]}


def test_native_pdf_continues_only_the_matching_statement(tmp_path, client):
    banner = b"BT /F1 10 Tf 30 390 Td (Financial Report) Tj ET\n"
    first = b"""BT /F1 14 Tf 35 365 Td (Consolidated income statement) Tj ET
BT /F1 12 Tf 35 345 Td (Unit: CNY) Tj ET
35 300 m 465 300 l 35 270 m 465 270 l 35 40 m 465 40 l S
35 40 m 35 300 l 245 40 m 245 300 l 350 40 m 350 300 l 465 40 m 465 300 l S
BT /F1 12 Tf 45 280 Td (Item) Tj ET
BT /F1 12 Tf 265 280 Td (2024) Tj ET
BT /F1 12 Tf 365 280 Td (2023) Tj ET
BT /F1 12 Tf 45 250 Td (Revenue) Tj ET
BT /F1 12 Tf 265 250 Td (500) Tj ET
BT /F1 12 Tf 365 250 Td (400) Tj ET"""
    next_grid = b"""35 350 m 465 350 l 35 40 m 465 40 l S
35 40 m 35 350 l 245 40 m 245 350 l 352 40 m 352 350 l 465 40 m 465 350 l S
BT /F1 12 Tf 265 330 Td (125) Tj ET
BT /F1 12 Tf 365 330 Td (100) Tj ET
"""
    second = next_grid + b"BT /F1 12 Tf 45 330 Td (Operating income) Tj ET"
    third = (
        b"BT /F1 12 Tf 35 370 Td (Parent company income statement) Tj ET\n"
        + next_grid + b"BT /F1 12 Tf 45 330 Td (Other income) Tj ET"
    )
    original = _native_pdf(*(
        banner + f"BT /F1 10 Tf 440 385 Td ({n} / 3) Tj ET\n".encode() + page
        for n, page in enumerate((first, second, third), 1)
    ))
    (tmp_path / "科桐公司年报.pdf").write_bytes(original)
    document = import_directory(tmp_path, "--reparse")[0]
    answer = client.post("/ask/sync", json={
        "document_id": document["id"], "question": "2024年合并Operating income是多少？",
    }).json()
    assert answer["status"] == "done", answer
    assert "125元" in answer["answer"]
    location = answer["citations"][0]["location"]
    assert location["page"] == 2
    assert {p["page"] for p in location["headers"]} == {1, 2}
    unrelated = client.post("/ask/sync", json={
        "document_id": document["id"], "question": "2024年合并Other income是多少？",
    }).json()
    assert unrelated["status"] == "insufficient", unrelated


def test_accounting_sign_note_does_not_hide_statement_metric(tmp_path, client):
    (tmp_path / "竹桐公司年报.html").write_text("""<h2>合并利润表</h2><p>单位：万元</p>
<table><tr><th>项目</th><th>2025年度</th></tr>
<tr><td>三、营业利润（亏损以“－”号填 列）</td><td>-12</td></tr>
<tr><td>营业利润率（%）</td><td>-6</td></tr></table>""", encoding="utf-8")
    report = import_directory(tmp_path, "--reparse")[0]
    for metric, expected in [("营业利润", "-12万元"), ("营业利润率", "-6%")]:
        answer = client.post("/ask/sync", json={
            "document_id": report["id"], "question": f"2025年合并{metric}是多少？",
        }).json()
        assert answer["status"] == "done", answer
        assert expected in answer["answer"]


def test_numbered_statement_rows_are_searchable_without_the_row_number(tmp_path, client):
    (tmp_path / "兰桐公司半年报.html").write_text("""<h2>合并利润表</h2><p>单位：万元</p>
<table><tr><th>项目</th><th>2024年半年度</th></tr>
<tr><td>1.归属于母公司股东的净利润（净亏损以“-”号填列）</td><td>119</td></tr>
<tr><td>2．少数股东损益</td><td>3</td></tr>
<tr><td>2.5G业务收入</td><td>74</td></tr></table>""", encoding="utf-8")
    doc = import_directory(tmp_path, "--reparse")[0]
    for metric, value in [("归母净利润", "119万元"), ("少数股东损益", "3万元"),
                          ("2.5G业务收入", "74万元")]:
        answer = client.post("/ask/sync", json={
            "document_id": doc["id"], "question": f"2024年上半年合并{metric}是多少？",
        }).json()
        assert answer["status"] == "done", answer
        assert value in answer["answer"]


def test_half_year_answer_names_the_period_and_cannot_answer_full_year(tmp_path, client):
    (tmp_path / "松桐公司半年报.html").write_text("""<h2>合并利润表</h2><p>单位：万元</p>
<table><tr><th>项目</th><th>2024年半年度</th><th>2023年半年度</th></tr>
<tr><td>营业收入</td><td>120</td><td>100</td></tr></table>""", encoding="utf-8")
    doc = import_directory(tmp_path)[0]

    def ask(question):
        return client.post("/ask/sync", json={
            "document_id": doc["id"], "question": question,
        }).json()

    half = ask("2024年上半年合并营业收入是多少？")
    assert half["status"] == "done" and "2024 年上半年合并营业收入" in half["answer"], half
    yoy = ask("2024年上半年合并营业收入同比增长多少？")
    assert yoy["status"] == "done" and "2024 年上半年营业收入" in yoy["answer"], yoy
    assert "20%" in yoy["answer"]
    assert ask("2024年全年合并营业收入是多少？")["status"] == "insufficient"


def test_chart_uses_printed_labels_and_never_estimates_bar_height(tmp_path, client):
    from base64 import b64encode
    from io import BytesIO

    from PIL import Image, ImageDraw, ImageFont

    for filename, show_numbers in [
        ("未桐公司图表.html", True), ("申桐公司图表.html", False),
    ]:
        image = Image.new("RGB", (1300, 620), "white")
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype("arial.ttf" if sys.platform == "win32" else "DejaVuSans.ttf", 56)
        draw.rectangle((444, 220, 660, 500), fill="#a5c2ee")
        draw.rectangle((868, 260, 1084, 500), fill="#a5c2ee")
        draw.text((65, 228), "150", font=font, fill="black")
        draw.text((482, 526), "2024", font=font, fill="black")
        draw.text((906, 526), "2023", font=font, fill="black")
        if show_numbers:
            draw.text((506, 152), "120", font=font, fill="black")
            draw.text((930, 194), "100", font=font, fill="black")
        data = BytesIO()
        image.save(data, format="PNG")
        html = (
            f"<!-- {uuid.uuid4().hex} -->"
            "<h2>Consolidated chart</h2><p>Metric: Revenue</p><p>Unit: CNY</p>"
            f'<img src="data:image/png;base64,{b64encode(data.getvalue()).decode()}">'
        )
        (tmp_path / filename).write_text(html, encoding="utf-8")
    by_file = {item["file"]: item for item in import_directory(tmp_path)}
    entry = by_file["未桐公司图表.html"]
    assert entry["status"] == "imported", entry
    answer = client.post("/ask/sync", json={
        "document_id": entry["id"], "question": "未桐公司2024年Revenue是多少？",
    }).json()
    assert answer["status"] == "done" and "120元" in answer["answer"], answer
    unclear = client.post("/ask/sync", json={
        "question": "申桐公司2024年Revenue是多少？",
        "document_id": by_file["申桐公司图表.html"]["id"],
    }).json()
    assert unclear["status"] == "insufficient" and "150元" not in unclear["answer"], unclear
