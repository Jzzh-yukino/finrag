"""Programmatic financial document fixtures & anomaly datasets for isolated evaluation.

Generates real HTML, XLSX, DOCX, and Markdown financial disclosures in memory to test
FinRAG's actual parsing, extraction, SQL aggregation, retrieval, verification, and QA
code on financial edge cases without relying on external files or paid services.
"""
from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path
from typing import Any

from docx import Document as DocxDocument
from openpyxl import Workbook

# ---------------------------------------------------------------------------
# 1. Real binary/HTML financial document generators (for Stack B disclosure QA)
# ---------------------------------------------------------------------------


def build_html_restatement_filings() -> list[dict[str, Any]]:
    """Two filings for the same company: 2023 original + 2024 annual report with restated 2023."""
    html_2023 = """<!doctype html><html><body>
    <h2>合并利润表</h2>
    <p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2023年</th><th>2022年</th></tr>
      <tr><td>营业收入</td><td>100.00</td><td>88.00</td></tr>
      <tr><td>归属于母公司股东的净利润</td><td>12.50</td><td>10.00</td></tr>
      <tr><td>研究与开发费用</td><td>8.00</td><td>7.20</td></tr>
      <tr><td>总资产</td><td>500.00</td><td>460.00</td></tr>
    </table>
    <p>2023年公司营业收入增长13.64%，主要由于核心产品销量提升。</p>
    </body></html>""".encode()

    html_2024 = """<!doctype html><html><body>
    <h2>合并利润表</h2>
    <p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
      <tr><td></td><td>本期数</td><td>经重述</td></tr>
      <tr><td>营业收入</td><td>120.00</td><td>105.00</td></tr>
      <tr><td>归属于母公司股东的净利润</td><td>15.00</td><td>13.00</td></tr>
      <tr><td>研究与开发费用</td><td>9.60</td><td>8.40</td></tr>
      <tr><td>总资产</td><td>560.00</td><td>510.00</td></tr>
    </table>
    <h2>母公司利润表</h2>
    <p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
      <tr><td>营业收入</td><td>45.00</td><td>40.00</td></tr>
    </table>
    <h2>业绩展望</h2>
    <p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2025年预计</th></tr>
      <tr><td>营业收入</td><td>140.00</td></tr>
    </table>
    </body></html>""".encode()

    # Separate correction announcement filing (different SHA-256 = distinct document_id)
    html_correction = """<!doctype html><html><body>
    <h2>关于2023年年度报告的更正公告（合并利润表）</h2>
    <p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2023年（调整后）</th></tr>
      <tr><td>营业收入</td><td>105.00</td></tr>
    </table>
    </body></html>""".encode()

    return [
        {
            "filename": "星辰科技2023年报.html",
            "data": html_2023,
            "metadata": {
                "company": "星辰科技",
                "aliases": ["星辰"],
                "report_date": "2024-03-30",
                "publisher": "星辰科技",
            },
        },
        {
            "filename": "星辰科技2024年报.html",
            "data": html_2024,
            "metadata": {
                "company": "星辰科技",
                "aliases": ["星辰"],
                "report_date": "2025-03-28",
                "publisher": "星辰科技",
            },
        },
        {
            "filename": "星辰科技2023年报更正公告.html",
            "data": html_correction,
            "metadata": {
                "company": "星辰科技",
                "aliases": ["星辰"],
                "report_date": "2024-06-15",
                "publisher": "星辰科技",
            },
        },
    ]


def build_html_mixed_units_and_currency() -> list[dict[str, Any]]:
    """Two filings with different units (万元 vs 亿元) and an HKD/CNY filing."""
    html_wan = """<!doctype html><html><body>
    <h2>合并利润表</h2>
    <p>单位：万元</p>
    <table>
      <tr><th>项目</th><th>2023年</th></tr>
      <tr><td>营业收入</td><td>800000</td></tr>
      <tr><td>归母净利润</td><td>-52000</td></tr>
    </table>
    </body></html>""".encode()

    html_yi = """<!doctype html><html><body>
    <h2>合并利润表</h2>
    <p>单位：亿元</p>
    <table>
      <tr><th>项目</th><th>2024年</th></tr>
      <tr><td>营业收入</td><td>96.00</td></tr>
      <tr><td>归母净利润</td><td>4.80</td></tr>
    </table>
    </body></html>""".encode()

    html_hkd = b"""<!doctype html><html><body>
    <h2>Consolidated Income Statement</h2>
    <p>Unit: HK$ million</p>
    <table>
      <tr><th>Item</th><th>2024</th><th>2023</th></tr>
      <tr><td>Revenue</td><td>52,300</td><td>48,100</td></tr>
    </table>
    </body></html>"""

    return [
        {
            "filename": "海川工业2023年报.html",
            "data": html_wan,
            "metadata": {"company": "海川工业", "report_date": "2024-04-20"},
        },
        {
            "filename": "海川工业2024年报.html",
            "data": html_yi,
            "metadata": {"company": "海川工业", "report_date": "2025-04-18"},
        },
        {
            "filename": "PacificHoldings-2024.html",
            "data": html_hkd,
            "metadata": {"company": "PacificHoldings", "scope": "合并", "report_date": "2025-03-20"},
        },
    ]


def build_xlsx_financial_fixture() -> dict[str, Any]:
    """Excel workbook with cached formula, missing formula cache, and USD/RMB unit legend."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Income Statement"
    ws["A1"] = "合并利润表"
    ws["A2"] = "单位：万元"
    ws["A3"] = "项目"
    ws["B3"] = "2024年"
    ws["C3"] = "2023年"
    ws["A4"] = "营业收入"
    ws["B4"] = 125000
    ws["C4"] = 100000
    ws["A5"] = "毛利率"
    ws["B5"] = 0.345
    ws["B5"].number_format = "0.0%"
    ws["C5"] = 0.312
    ws["C5"].number_format = "0.0%"
    ws["A6"] = "未缓存公式利润"
    ws["B6"] = "=B4*B5"  # openpyxl leaves cached value None -> must be marked uncertain!
    ws["C6"] = "=C4*C5"

    # Second sheet with USD (not DHL's hardcoded € 000,000s!)
    ws2 = wb.create_sheet("USD Summary")
    ws2["A1"] = "Consolidated Summary ($ in millions)"
    ws2["A2"] = "Item"
    ws2["B2"] = "FY 2024"
    ws2["C2"] = "FY 2023"
    ws2["A3"] = "Revenue"
    ws2["B3"] = 8420
    ws2["C3"] = 7610

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return {
        "filename": "天枢电子2024财报.xlsx",
        "data": buf.getvalue(),
        "metadata": {
            "company": "天枢电子",
            "report_date": "2025-04-10",
            "excel_sheets": {
                "Income Statement": {"scope": "合并"},
                "USD Summary": {"scope": "合并"},
            },
        },
    }


def build_docx_financial_fixture() -> dict[str, Any]:
    """Word (.docx) financial disclosure with merged header & narrative attribution."""
    doc = DocxDocument()
    doc.add_heading("合并利润表", level=1)
    doc.add_paragraph("单位：亿元")
    table = doc.add_table(rows=4, cols=3)
    headers = ["项目", "2024年", "2023年"]
    for i, text in enumerate(headers):
        table.rows[0].cells[i].text = text
    rows_data = [
        ["营业收入", "88.50", "80.00"],
        ["归母净利润", "9.20", "8.00"],
        ["营业成本", "58.10", "53.60"],
    ]
    for r_idx, row_vals in enumerate(rows_data, start=1):
        for c_idx, val in enumerate(row_vals):
            table.rows[r_idx].cells[c_idx].text = val
    doc.add_paragraph(
        "2024年营业收入同比增长10.63%，主要由于高端型号出货量扩大。"
    )
    doc.add_paragraph(
        "同时海外渠道拓展贡献增量，进一步推动收入提升。"
    )
    buf = BytesIO()
    doc.save(buf)
    return {
        "filename": "明远装备2024年报.docx",
        "data": buf.getvalue(),
        "metadata": {"company": "明远装备", "report_date": "2025-04-15"},
    }


# ---------------------------------------------------------------------------
# 2. Routing Golden Dataset (60 cases covering all 3 routes + edge conflicts)
# ---------------------------------------------------------------------------


def build_routing_golden_dataset() -> dict[str, Any]:
    """Build 60 deterministic routing test cases covering normal & adversarial edge cases.

    Assumes disclosure catalog contains:
      - 星辰科技 (aliases: ['星辰'], doc_id = sha256_xingchen)
      - Alphabet (aliases: ['谷歌母公司'], doc_id = sha256_alphabet)
      - 贵州茅台 (aliases: ['茅台'], doc_id = sha256_moutai)
    And synthetic corpus covers INDUSTRIES = ('新能源', '半导体', '医药生物', '食品饮料', '银行').
    """
    doc_xingchen = hashlib.sha256(b"xingchen-2024").hexdigest()
    doc_alphabet = hashlib.sha256(b"alphabet-2024").hexdigest()
    doc_moutai = hashlib.sha256(b"moutai-2025").hexdigest()

    items: list[dict[str, Any]] = []

    def add(
        qid: str,
        question: str,
        expected_route: str,
        *,
        document_id: str | None = None,
        anomaly: str = "normal",
        answerable: bool = True,
        notes: str = "",
    ) -> None:
        items.append(
            {
                "qid": qid,
                "question": question,
                "document_id": document_id,
                "expected_route": expected_route,
                "expected_answerable": answerable,
                "expected_status": "done" if answerable else "insufficient",
                "anomaly_category": anomaly,
                "annotation_source": "programmatic_ground_truth",
                "human_blind_verified": False,
                "notes": notes,
            }
        )

    # --- A. Standard retrieve (15 cases) ---
    retrieve_qs = [
        ("R-RET-01", "华曜新能2024年的营业收入是多少？", "normal", True),
        ("R-RET-02", "青蓝动力2025年归母净利润是多少？", "normal", True),
        ("R-RET-03", "芯澈微电2023年的毛利率水平如何？", "normal", True),
        ("R-RET-04", "康泓生物2024年研发费用率是多少？", "normal", True),
        ("R-RET-05", "禾裕食品2022年经营性现金流净额是多少？", "normal", True),
        ("R-RET-06", "恒通银行2025年营业收入同比增长了多少？", "normal", True),
        ("R-RET-07", "华新能2024年营收规模是多少？", "normal", True),
        ("R-RET-08", "华曜新能2024年储能系统业务收入占营业收入的比重是多少？", "normal", True),
        ("R-RET-09", "华曜新能2024年和2023年的营业收入差额是多少？", "normal", True),
        ("R-RET-10", "半导体行业的主要风险提示有哪些？", "normal", True),
        ("R-RET-11", "华曜新能2019年的营业收入是多少？", "time_period_mismatch", False),
        ("R-RET-12", "预测华曜新能未来三年的营业收入", "forecast_vs_actual", False),
        ("R-RET-13", "华曜新能2025年的总市值是多少？", "metric_definition", False),
        ("R-RET-14", "对比华曜新能和青蓝动力2024年的毛利率", "multi_intent_multihop", True),
        ("R-RET-15", "对比新能源行业华曜新能与半导体行业芯澈微电2024年营收", "multi_intent_multihop", True),
    ]
    for qid, q, anom, answ in retrieve_qs:
        add(qid, q, "retrieve", anomaly=anom, answerable=answ)

    # --- B. Standard aggregate (15 cases: 10 max supported + 5 boundary/unsupported aggs) ---
    agg_qs = [
        ("R-AGG-01", "新能源行业2024年营业收入最高的公司是哪家？", "normal", ""),
        ("R-AGG-02", "半导体行业2025年归母净利润最大的公司是哪家？", "normal", ""),
        ("R-AGG-03", "医药生物2023年毛利率第一的公司是谁？", "normal", ""),
        ("R-AGG-04", "食品饮料2024年营收居首的公司是哪家？", "normal", ""),
        ("R-AGG-05", "银行行业2022年经营性现金流榜首的公司是谁？", "normal", ""),
        ("R-AGG-06", "新能源2025年研发费用率最高的企业是哪家？", "normal", ""),
        ("R-AGG-07", "半导体2024年同比增速最高的公司是哪家？", "normal", ""),
        ("R-AGG-08", "食品饮料行业2023年净利润最多的公司是哪家？", "normal", ""),
        ("R-AGG-09", "银行2024年营业收入排名第一的是哪家公司？", "normal", ""),
        ("R-AGG-10", "医药生物行业2025年研发投入占比最高的公司是哪家？", "normal", ""),
        # Edge/missing aggregate types that SHOULD route to SQL aggregate in a production system:
        ("R-AGG-11", "新能源行业2024年毛利率最低的公司是哪家？", "metric_definition",
         "MIN superlative not in _SUPERLATIVE_WORDS -> falls back to retrieve"),
        ("R-AGG-12", "半导体行业2024年营业收入排名前三的公司有哪些？", "multi_intent_multihop",
         "Top-N ranking not supported -> falls back to retrieve"),
        ("R-AGG-13", "食品饮料行业2024年平均毛利率是多少？", "metric_definition",
         "AVG aggregation not supported -> falls back to retrieve"),
        ("R-AGG-14", "消费电子行业2024年营业收入最高的公司是哪家？", "metric_definition",
         "Out-of-corpus industry not in corpus.INDUSTRIES -> falls back to retrieve"),
        ("R-AGG-15", "2024年所有行业中营业收入最高的公司是哪家？", "multi_intent_multihop",
         "Global cross-industry max without industry name -> falls back to retrieve"),
    ]
    for qid, q, anom, note in agg_qs:
        add(qid, q, "aggregate", anomaly=anom, notes=note)

    # --- C. Standard & Edge Disclosure (18 cases) ---
    disc_qs = [
        ("R-DIS-01", "星辰科技2024年合并营业收入是多少？", None, "normal", ""),
        ("R-DIS-02", "星辰2024年归属于母公司股东的净利润是多少？", None, "normal", "via alias"),
        ("R-DIS-03", "Alphabet 2024年Q4营收是多少？", None, "normal", ""),
        ("R-DIS-04", "谷歌母公司2024年营收同比增长多少？", None, "normal", "via alias"),
        ("R-DIS-05", "贵州茅台2025年合并营业收入是多少？", None, "normal", ""),
        ("R-DIS-06", "茅台2025年母公司营业收入是多少？", None, "normal", "via alias"),
        ("R-DIS-07", "2024年合并营业收入是多少？", doc_xingchen, "normal", "pinned document_id"),
        ("R-DIS-08", "2024年第四季度营收为什么增长？", doc_alphabet, "normal", "pinned document_id"),
        ("R-DIS-09", "星辰科技2024年营收同比增减率是多少？", None, "normal", ""),
        ("R-DIS-10", "星辰科技2024年和2023年的营业收入差额是多少？", None, "normal", ""),
        ("R-DIS-11", "星辰科技2023年年报中归母净利润是多少？", None, "version_restatement", ""),
        ("R-DIS-12", "截至2024年4月30日，星辰科技披露的2023年营业收入是多少？", None, "time_point_in_time", ""),
        # Case sensitivity bug: Postgres strpos($1, 'Alphabet') is case-sensitive!
        ("R-DIS-13", "alphabet 2024年Q4营收是多少？", None, "missing_evidence",
         "Lowercase 'alphabet' misses case-sensitive strpos('Alphabet') -> misrouted to retrieve"),
        ("R-DIS-14", "ALPHABET 2024年合并营业收入是多少？", None, "missing_evidence",
         "Uppercase 'ALPHABET' misses case-sensitive strpos('Alphabet') -> misrouted to retrieve"),
        ("R-DIS-15", "请问2025年合并营业收入是多少？", doc_moutai, "normal", "pinned document_id"),
        ("R-DIS-16", "星辰科技2025年预计营业收入是多少？", None, "forecast_vs_actual", ""),
        ("R-DIS-17", "按星辰科技2024年报.html，2024年营收是多少？", None, "normal", "filename match"),
        ("R-DIS-18", "贵州茅台2025年营收和净利润之和是多少？", None, "metric_definition", ""),
    ]
    for qid, q, doc_id, anom, note in disc_qs:
        add(qid, q, "disclosure", document_id=doc_id, anomaly=anom, notes=note)

    # --- D. Multi-intent / Multi-hop / Route-collision traps (12 cases) ---
    # These expose architectural routing conflicts where FinRAG's single-route IF/ELSE fails.
    multi_qs = [
        (
            "R-MUL-01",
            "食品饮料行业2024年营收最高的公司是哪家？该公司的毛利率和研发费用率分别是多少？",
            "multi_intent_unsupported",
            "Multi-hop: aggregate winner -> retrieve winner's other metrics; FinRAG hijacks to aggregate only",
        ),
        (
            "R-MUL-02",
            "新能源行业2024年和2025年营业收入最高的公司分别是哪家？",
            "multi_intent_unsupported",
            "Multi-year aggregate: detect_aggregate grabs only first year (2024) and drops 2025",
        ),
        (
            "R-MUL-03",
            "半导体行业2024年营业收入和归母净利润最高的公司分别是哪家？",
            "multi_intent_unsupported",
            "Multi-metric aggregate: detect_aggregate breaks on first metric (归母净利润) and drops 营业收入",
        ),
        (
            "R-MUL-04",
            "贵州茅台在食品饮料行业2025年营业收入最高吗？",
            "multi_intent_unsupported",
            "Boolean comparison combining disclosure company + industry aggregate; aggregate hijacks",
        ),
        (
            "R-MUL-05",
            "对比贵州茅台2025年营收和禾裕食品2025年营收谁更高？",
            "multi_intent_unsupported",
            "Cross-stack comparison (Stack B disclosure vs Stack A synthetic corpus); disclosure hijacks",
        ),
        (
            "R-MUL-06",
            "对比星辰科技和贵州茅台2024年的营业收入",
            "multi_intent_unsupported",
            "Multi-company disclosure comparison; routes to disclosure then hard-rejects >1 company",
        ),
        (
            "R-MUL-07",
            "2024年新能源行业营业收入排名第一的公司2025年营收同比增速是多少？",
            "multi_intent_unsupported",
            "2-hop query: aggregate(2024 max) -> retrieve(2025 yoy); detect_aggregate hijacks to 2024 max",
        ),
        (
            "R-MUL-08",
            "贵州茅台2025年营收是多少，同时总结其行业竞争格局和主要风险？",
            "multi_intent_unsupported",
            "Hybrid numeric + open qualitative summary; disclosure cannot answer qualitative summary",
        ),
        (
            "R-MUL-09",
            "在2024年银行行业营收最高的公司里，零售金融业务收入占比多少？",
            "multi_intent_unsupported",
            "2-hop aggregate -> segment table lookup; aggregate hijacks and ignores segment share",
        ),
        (
            "R-MUL-10",
            "为什么食品饮料行业2024年营业收入最高的公司业绩领先？",
            "multi_intent_unsupported",
            "Aggregate + causal explanation; aggregate answers only winner name and drops 'why'",
        ),
        (
            "R-MUL-11",
            "星辰科技2024年合并营业收入和研发费用率各是多少，哪个行业2024年营收最高？",
            "multi_intent_unsupported",
            "Dual-intent disclosure + cross-industry aggregate",
        ),
        (
            "R-MUL-12",
            "新能源行业和半导体行业2024年营业收入最高的公司分别是哪家？",
            "multi_intent_unsupported",
            "Cross-industry aggregate: detect_aggregate only picks first matching industry",
        ),
    ]
    for qid, q, route, note in multi_qs:
        add(qid, q, route, anomaly="multi_intent_multihop", notes=note)

    return {
        "dataset_id": "finrag-routing-golden-v1",
        "version": "1.0.0",
        "description": (
            "60-case routing benchmark covering standard retrieve (15), aggregate (15 incl. "
            "unsupported min/avg/topN/OOD-industry), disclosure (18 incl. case-sensitivity & "
            "point-in-time), and multi-intent/multi-hop collisions (12)."
        ),
        "annotation_source": "programmatic_ground_truth",
        "human_blind_verified": False,
        "disclosure_catalog_seed": [
            {"id": doc_xingchen, "filename": "星辰科技2024年报.html", "company": "星辰科技",
             "metadata": {"company": "星辰科技", "aliases": ["星辰"]}},
            {"id": doc_alphabet, "filename": "googexhibit991q42024.htm", "company": "Alphabet",
             "metadata": {"company": "Alphabet", "aliases": ["谷歌母公司"]}},
            {"id": doc_moutai, "filename": "Kweichow-Moutai-2025.pdf", "company": "贵州茅台",
             "metadata": {"company": "贵州茅台", "aliases": ["茅台"]}},
        ],
        "items": items,
    }


def save_static_datasets(datasets_dir: Path) -> None:
    """Export Golden JSON Schema and routing dataset JSON to evaluation/datasets/."""
    from evaluation.schema import export_json_schema

    datasets_dir.mkdir(parents=True, exist_ok=True)
    export_json_schema(datasets_dir / "golden_schema.json")

    routing = build_routing_golden_dataset()
    (datasets_dir / "routing_golden.json").write_text(
        json.dumps(routing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
