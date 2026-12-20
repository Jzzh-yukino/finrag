"""Synthetic cross-issuer regression suite. Historical dataset identifiers are stable.

Every issuer in this module (`锦江精密`, `HarbourEnergy`, `ApexRobotics`, `盛华医药`,
`博雅软件`, `凌云智造`) is strictly disjoint from all corpus fixtures, unit tests, and
earlier fault suites. All five formats (A-share HTML + correction announcement,
HKEX HTML, US SEC non-calendar FY HTML, multi-sheet Excel `.xlsx`, Word `.docx`,
and native vector PDF) are parsed end-to-end through production `LocalDocumentParser`,
`extract_values`, `answer_disclosure`, `verify_citations`, and `app.rag.planner`.

Honesty disclosure: this suite is labeled `synthetic_unseen_multi_format_blind_v1`
with `human_blind_verified=False`. Real human-annotated production blind sets still
require external domain analyst labeling.
"""
from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import docx
import openpyxl

from app.rag import planner as rag_planner
from app.rag.documents.query import answer_disclosure
from app.rag.planner import (
    build_execution_plan,
    execute_plan,
    should_use_planner,
)
from app.rag.verify import verify_answer
from evaluation.harness import InMemoryDisclosureCatalog
from evaluation.metrics import latency_summary

BLIND_DATASET_ID = "finrag_cross_issuer_blind_holdout_v1"
HONESTY_NOTE = (
    "Synthetic multi-format regression (HTML/HKEX/SEC/XLSX/DOCX/PDF). "
    "These cases informed rule changes. Independent human verification is outstanding."
)


def _native_pdf(*streams: bytes) -> bytes:
    pages = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(streams)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{pages}] /Count {len(streams)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, operators in enumerate(streams):
        objects.extend([
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 400] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>"
            ).encode(),
            f"<< /Length {len(operators)} >>\nstream\n".encode() + operators + b"\nendstream",
        ])
    raw = b"%PDF-1.4\n"
    offsets: list[int] = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(raw))
        raw += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(raw)
    raw += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    raw += b"".join(f"{pos:010} 00000 n \n".encode() for pos in offsets)
    return raw + (
        f"trailer\n<< /Root 1 0 R /Size {len(objects) + 1} >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()


def _build_xlsx_shenghua() -> bytes:
    wb = openpyxl.Workbook()
    ws_is = wb.active
    assert ws_is is not None
    ws_is.title = "合并利润表"
    ws_is.append(["盛华医药2024年合并利润表（单位：万元）"])
    ws_is.append(["项目", "2024年", "2023年"])
    ws_is.append(["营业收入", 35000, 31000])
    ws_is.append(["归属于母公司股东的净利润", 4200, 3800])
    ws_is.append(["利润总额", "=B3+B4", 4100])

    ws_bs = wb.create_sheet("合并资产负债表")
    ws_bs.append(["盛华医药2024年合并资产负债表（单位：亿元）"])
    ws_bs.append(["项目", "2024年", "2023年"])
    ws_bs.append(["总资产", 18.5, 16.2])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_docx_boya() -> bytes:
    doc = docx.Document()
    doc.add_heading("博雅软件股份有限公司 2024年年度报告", level=1)
    doc.add_paragraph("合并利润表（单位：亿元）")
    tbl = doc.add_table(rows=3, cols=3)
    headers = ["项目", "2024年", "2023年"]
    rows_data = [
        ["营业收入", "15.60", "12.40"],
        ["归属于母公司股东的净利润", "2.40", "-1.80"],
    ]
    for c_idx, text in enumerate(headers):
        tbl.rows[0].cells[c_idx].text = text
    for r_idx, row in enumerate(rows_data, start=1):
        for c_idx, text in enumerate(row):
            tbl.rows[r_idx].cells[c_idx].text = text
    doc.add_paragraph(
        "管理层讨论：2024年博雅软件营业收入增长的主要原因是政务云平台订单规模扩大。"
    )
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_pdf_lingyun() -> bytes:
    operators = b"""BT /F1 16 Tf 35 365 Td (Consolidated income statement) Tj ET
BT /F1 12 Tf 35 345 Td (Unit: CNY 100 million) Tj ET
35 310 m 465 310 l 35 280 m 465 280 l 35 250 m 465 250 l S
35 250 m 35 310 l 245 250 m 245 310 l 350 250 m 350 310 l 465 250 m 465 310 l S
BT /F1 12 Tf 45 290 Td (Item) Tj ET
BT /F1 12 Tf 265 290 Td (2024) Tj ET
BT /F1 12 Tf 365 290 Td (2023) Tj ET
BT /F1 12 Tf 45 260 Td (Revenue) Tj ET
BT /F1 12 Tf 265 260 Td (64.00) Tj ET
BT /F1 12 Tf 365 260 Td (58.00) Tj ET"""
    return _native_pdf(operators)


def build_blind_holdout_manifest() -> dict[str, Any]:
    """Return the frozen metadata manifest for `blind_holdout_v1.json`."""
    return {
        "dataset_id": BLIND_DATASET_ID,
        "dataset_version": "blind_holdout_v1_frozen",
        "human_verified_source": "synthetic_unseen_multi_format_blind_v1",
        "human_blind_verified": False,
        "honesty_note": HONESTY_NOTE,
        "issuers": [
            {"company": "锦江精密", "market": "A-share", "formats": ["html", "correction_html"]},
            {"company": "HarbourEnergy", "market": "HKEX", "formats": ["html"]},
            {"company": "ApexRobotics", "market": "US-SEC", "formats": ["html"]},
            {"company": "盛华医药", "market": "A-share", "formats": ["xlsx"]},
            {"company": "博雅软件", "market": "A-share", "formats": ["docx"]},
            {"company": "凌云智造", "market": "A-share", "formats": ["pdf"]},
        ],
        "cases": [
            {
                "id": "BLIND-01",
                "issuer": "锦江精密",
                "format": "html",
                "category": "point_in_time_pre_correction",
                "question": "截至2025年4月20日，锦江精密2024年合并营业收入是多少？",
                "expected_status": "done",
                "expected_substrings": ["48.2亿元"],
            },
            {
                "id": "BLIND-02",
                "issuer": "锦江精密",
                "format": "correction_html",
                "category": "restatement_post_correction_yoy",
                "question": "截至2025年5月20日，锦江精密2024年合并营业收入同比增长率是多少？",
                "expected_status": "done",
                "expected_substrings": ["11.5476%", "46.85亿元", "重述"],
            },
            {
                "id": "BLIND-03",
                "issuer": "锦江精密",
                "format": "html",
                "category": "balance_sheet_stock_summation_refusal",
                "question": "按锦江精密2024年报.html，2024年和2023年合并总资产合计是多少？",
                "expected_status": "insufficient",
                "expected_substrings": [],
            },
            {
                "id": "BLIND-04",
                "issuer": "HarbourEnergy",
                "format": "html",
                "category": "hkex_hkd_million_extraction",
                "question": "HarbourEnergy 2024年合并营业收入是多少？",
                "expected_status": "done",
                "expected_substrings": ["6420百万港元"],
            },
            {
                "id": "BLIND-05",
                "issuer": "HarbourEnergy",
                "format": "html",
                "category": "cross_currency_verifier_defense",
                "question": "HarbourEnergy 2024年合并营业收入（币种篡改对抗：HKD→CNY）",
                "expected_status": "blocked",
                "expected_substrings": [],
            },
            {
                "id": "BLIND-06",
                "issuer": "ApexRobotics",
                "format": "html",
                "category": "non_calendar_fy_usd_extraction",
                "question": "ApexRobotics 2024年合并营业收入是多少？",
                "expected_status": "done",
                "expected_substrings": ["815百万美元", "截至6月30日"],
            },
            {
                "id": "BLIND-07",
                "issuer": "ApexRobotics",
                "format": "html",
                "category": "forecast_vs_actual_isolation",
                "question": "ApexRobotics 2025年合并营业收入（实际拒答 vs 披露预测放行）",
                "expected_status": "isolated",
                "expected_substrings": ["920百万美元"],
            },
            {
                "id": "BLIND-08",
                "issuer": "盛华医药",
                "format": "xlsx",
                "category": "multisheet_excel_unit_fidelity",
                "question": "盛华医药2024年合并营业收入与总资产（跨表万元/亿元保真）",
                "expected_status": "done",
                "expected_substrings": ["35000万元", "18.5亿元"],
            },
            {
                "id": "BLIND-09",
                "issuer": "盛华医药",
                "format": "xlsx",
                "category": "uncached_excel_formula_fail_closed",
                "question": "盛华医药2024年合并利润总额是多少？",
                "expected_status": "insufficient",
                "expected_substrings": [],
            },
            {
                "id": "BLIND-10",
                "issuer": "博雅软件",
                "format": "docx",
                "category": "negative_prior_yoy_fail_closed",
                "question": "博雅软件2024年合并归母净利润同比增长率是多少？",
                "expected_status": "insufficient",
                "expected_substrings": ["4.2亿元"],
            },
            {
                "id": "BLIND-11",
                "issuer": "博雅软件",
                "format": "docx",
                "category": "unilateral_negative_sign_flip_defense",
                "question": "博雅软件2023年亏损被篡改为盈利（极性翻转对抗）",
                "expected_status": "blocked",
                "expected_substrings": [],
            },
            {
                "id": "BLIND-12",
                "issuer": "凌云智造",
                "format": "pdf",
                "category": "native_pdf_table_bbox_provenance",
                "question": "凌云智造2024年合并营业收入是多少？",
                "expected_status": "done",
                "expected_substrings": ["64亿元"],
            },
            {
                "id": "BLIND-13",
                "issuer": "精密制造行业（跨主体）",
                "format": "planner_dag",
                "category": "unseen_multihop_planner_routing_and_dag",
                "question": "为什么精密制造行业2024年营业收入最高的公司业绩领先？",
                "expected_status": "planner",
                "expected_substrings": ["sql_aggregate", "hybrid_retrieve", "synthesize"],
            },
            {
                "id": "BLIND-14",
                "issuer": "锦江精密 vs 凌云智造",
                "format": "planner_dag",
                "category": "unseen_cross_issuer_decimal_comparison",
                "question": "对比锦江精密和凌云智造2024年的合并营业收入",
                "expected_status": "planner",
                "expected_substrings": ["17.15亿元"],
            },
        ],
    }


def _seed_blind_catalog() -> tuple[InMemoryDisclosureCatalog, dict[str, dict[str, Any]]]:
    cat = InMemoryDisclosureCatalog()
    ingested: dict[str, dict[str, Any]] = {}

    jinjiang_orig = (
        "<html><body>"
        "<h2>锦江精密2024年合并利润表（单位：亿元）</h2>"
        "<table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>"
        "<tr><td>营业收入</td><td>48.20</td><td>42.00</td></tr>"
        "<tr><td>归属于母公司股东的净利润</td><td>6.10</td><td>5.30</td></tr></table>"
        "<h2>锦江精密2024年合并资产负债表（单位：亿元）</h2>"
        "<table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>"
        "<tr><td>总资产</td><td>95.00</td><td>88.00</td></tr></table>"
        "</body></html>"
    ).encode()
    ingested["jinjiang_orig"] = cat.import_bytes(
        "锦江精密2024年报.html",
        jinjiang_orig,
        {"company": "锦江精密", "report_date": "2025-04-15", "filing_date": "2025-04-15"},
    )

    jinjiang_corr = (
        "<html><body>"
        "<h2>关于锦江精密2024年度合并利润表前期差错更正公告（重述，单位：亿元）</h2>"
        "<table><tr><th>项目</th><th>2024年（重述）</th></tr>"
        "<tr><td>营业收入</td><td>46.85</td></tr></table>"
        "</body></html>"
    ).encode()
    ingested["jinjiang_corr"] = cat.import_bytes(
        "锦江精密2024年报更正公告.html",
        jinjiang_corr,
        {
            "company": "锦江精密",
            "report_date": "2025-05-12",
            "filing_date": "2025-05-12",
            "document_type": "correction",
            "supersedes_document_id": ingested["jinjiang_orig"]["id"],
        },
    )

    harbour_html = (
        b"<html><body>"
        b"<h2>HarbourEnergy Consolidated Income Statement (HK$ in millions)</h2>"
        b"<table><tr><th>Item</th><th>2024</th><th>2023</th></tr>"
        b"<tr><td>Revenue</td><td>6,420</td><td>5,910</td></tr></table>"
        b"</body></html>"
    )
    ingested["harbour"] = cat.import_bytes(
        "HarbourEnergy_2024_Annual.html",
        harbour_html,
        {"company": "HarbourEnergy", "report_date": "2025-03-28", "filing_date": "2025-03-28"},
    )

    apex_html = (
        b"<html><body>"
        b"<h2>ApexRobotics Consolidated Statements of Operations ($ in millions)</h2>"
        b"<table><tr><th>Item</th><th>Fiscal Year Ended June 30, 2024</th>"
        b"<th>Fiscal Year Ended June 30, 2023</th><th>FY2025 Guidance (Forecast)</th></tr>"
        b"<tr><td>Revenue</td><td>815</td><td>720</td><td>920</td></tr></table>"
        b"</body></html>"
    )
    ingested["apex"] = cat.import_bytes(
        "ApexRobotics_FY2024_10K.html",
        apex_html,
        {
            "company": "ApexRobotics",
            "publisher": "ApexRobotics Management",
            "report_date": "2024-08-22",
            "filing_date": "2024-08-22",
        },
    )

    ingested["shenghua"] = cat.import_bytes(
        "盛华医药2024年财报.xlsx",
        _build_xlsx_shenghua(),
        {"company": "盛华医药", "report_date": "2025-04-10", "filing_date": "2025-04-10"},
    )
    ingested["boya"] = cat.import_bytes(
        "博雅软件2024年报.docx",
        _build_docx_boya(),
        {"company": "博雅软件", "report_date": "2025-04-18", "filing_date": "2025-04-18"},
    )
    ingested["lingyun"] = cat.import_bytes(
        "凌云智造2024年报.pdf",
        _build_pdf_lingyun(),
        {"company": "凌云智造", "report_date": "2025-04-12", "filing_date": "2025-04-12"},
    )
    return cat, ingested


def run_blind_holdout() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Execute all 14 cross-issuer synthetic regression checks offline."""
    manifest = build_blind_holdout_manifest()
    cat, ingested = _seed_blind_catalog()
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    latencies: list[float] = []

    def record(
        case_id: str,
        issuer: str,
        fmt: str,
        category: str,
        passed: bool,
        elapsed_ms: float,
        evidence: dict[str, Any],
        failure_note: str = "",
    ) -> None:
        latencies.append(elapsed_ms)
        results.append({
            "id": case_id,
            "issuer": issuer,
            "format": fmt,
            "category": category,
            "passed": passed,
            "latency_ms": round(elapsed_ms, 2),
            "evidence": evidence,
        })
        if not passed:
            failures.append({
                "sample_id": case_id,
                "suite": "blind_holdout_v1",
                "question": category,
                "expected": "pass",
                "actual": failure_note or str(evidence),
                "attribution": "data_parse_error" if fmt in {"pdf", "xlsx", "docx"} else "generation_error",
                "code_location": "evaluation/blind_holdout.py",
                "root_cause": failure_note or f"Blind holdout check {case_id} failed.",
            })

    with cat.patch_disclosure_query():
        # BLIND-01: PIT before correction
        t0 = time.perf_counter()
        q1 = "截至2025年4月20日，锦江精密2024年合并营业收入是多少？"
        docs1 = cat.select_documents(q1)
        res1 = asyncio.run(answer_disclosure(q1, docs1))
        ok1 = (
            res1["status"] == "done"
            and "48.2亿元" in res1["answer"]
            and not res1["retrieved"][0]["is_restated"]
        )
        record("BLIND-01", "锦江精密", "html", "point_in_time_pre_correction", ok1,
               (time.perf_counter() - t0) * 1000,
               {"status": res1["status"], "answer": res1["answer"]})

        # BLIND-02: PIT after correction + YoY uses restated 46.85 / 42.00 = 11.5476%
        t0 = time.perf_counter()
        q2 = "截至2025年5月20日，锦江精密2024年合并营业收入同比增长率是多少？"
        docs2 = cat.select_documents(q2)
        res2 = asyncio.run(answer_disclosure(q2, docs2))
        ok2 = (
            res2["status"] == "done"
            and "11.5476%" in res2["answer"]
            and "46.85亿元" in res2["answer"]
            and "重述" in res2["answer"]
        )
        record("BLIND-02", "锦江精密", "correction_html", "restatement_post_correction_yoy", ok2,
               (time.perf_counter() - t0) * 1000,
               {"status": res2["status"], "answer": res2["answer"]})

        # BLIND-03: Balance sheet stock summation refusal
        t0 = time.perf_counter()
        q3 = "按锦江精密2024年报.html，2024年和2023年合并总资产合计是多少？"
        docs3 = cat.select_documents(q3)
        res3 = asyncio.run(answer_disclosure(q3, docs3))
        ok3 = res3["status"] == "insufficient" and "183" not in res3["answer"]
        record("BLIND-03", "锦江精密", "html", "balance_sheet_stock_summation_refusal", ok3,
               (time.perf_counter() - t0) * 1000,
               {"status": res3["status"], "answer": res3["answer"]})

        # BLIND-04: HKEX HK$ in millions
        t0 = time.perf_counter()
        q4 = "HarbourEnergy 2024年合并营业收入是多少？"
        docs4 = cat.select_documents(q4)
        res4 = asyncio.run(answer_disclosure(q4, docs4))
        ok4 = res4["status"] == "done" and "6420百万港元" in res4["answer"]
        record("BLIND-04", "HarbourEnergy", "html", "hkex_hkd_million_extraction", ok4,
               (time.perf_counter() - t0) * 1000,
               {"status": res4["status"], "answer": res4["answer"]})

        # BLIND-05: Cross-currency verifier defense (HKD vs CNY)
        t0 = time.perf_counter()
        v5_ok, _, v5_verdicts = verify_answer(
            "HarbourEnergy 2024年合并营业收入为6420百万元。[c1]",
            [{"citation_id": "c1", "text": "HarbourEnergy 合并 2024年 营业收入：6420百万港元"}],
        )
        ok5 = not v5_ok
        record("BLIND-05", "HarbourEnergy", "html", "cross_currency_verifier_defense", ok5,
               (time.perf_counter() - t0) * 1000,
               {"verify_passed": v5_ok, "unsupported": sum(not v.supported for v in v5_verdicts)})

        # BLIND-06: US SEC non-calendar FY ended June 30, 2024 ($ in millions)
        t0 = time.perf_counter()
        q6 = "ApexRobotics 2024年合并营业收入是多少？"
        docs6 = cat.select_documents(q6)
        res6 = asyncio.run(answer_disclosure(q6, docs6))
        ok6 = (
            res6["status"] == "done"
            and "815百万美元" in res6["answer"]
            and "截至6月30日" in res6["answer"]
        )
        record("BLIND-06", "ApexRobotics", "html", "non_calendar_fy_usd_extraction", ok6,
               (time.perf_counter() - t0) * 1000,
               {"status": res6["status"], "answer": res6["answer"]})

        # BLIND-07: Forecast vs Actual isolation
        t0 = time.perf_counter()
        q7_act = "ApexRobotics 2025年合并营业收入是多少？"
        q7_fore = "ApexRobotics 2025年预计合并营业收入是多少？"
        res7_act = asyncio.run(answer_disclosure(q7_act, cat.select_documents(q7_act)))
        res7_fore = asyncio.run(answer_disclosure(q7_fore, cat.select_documents(q7_fore)))
        ok7 = (
            res7_act["status"] == "insufficient"
            and "920" not in res7_act["answer"]
            and res7_fore["status"] == "done"
            and "920百万美元" in res7_fore["answer"]
            and "ApexRobotics Management" in res7_fore["answer"]
        )
        record("BLIND-07", "ApexRobotics", "html", "forecast_vs_actual_isolation", ok7,
               (time.perf_counter() - t0) * 1000,
               {"actual_status": res7_act["status"], "forecast_answer": res7_fore["answer"]})

        # BLIND-08: Multi-sheet Excel unit fidelity (万元 vs 亿元)
        t0 = time.perf_counter()
        q8_rev = "盛华医药2024年合并营业收入是多少？"
        q8_ast = "盛华医药2024年合并总资产是多少？"
        res8_rev = asyncio.run(answer_disclosure(q8_rev, cat.select_documents(q8_rev)))
        res8_ast = asyncio.run(answer_disclosure(q8_ast, cat.select_documents(q8_ast)))
        ok8 = (
            res8_rev["status"] == "done"
            and "35000万元" in res8_rev["answer"]
            and res8_ast["status"] == "done"
            and "18.5亿元" in res8_ast["answer"]
        )
        record("BLIND-08", "盛华医药", "xlsx", "multisheet_excel_unit_fidelity", ok8,
               (time.perf_counter() - t0) * 1000,
               {"rev": res8_rev["answer"], "assets": res8_ast["answer"]})

        # BLIND-09: Uncached Excel formula fail-closed
        t0 = time.perf_counter()
        q9 = "盛华医药2024年合并利润总额是多少？"
        res9 = asyncio.run(answer_disclosure(q9, cat.select_documents(q9)))
        ok9 = res9["status"] == "insufficient"
        record("BLIND-09", "盛华医药", "xlsx", "uncached_excel_formula_fail_closed", ok9,
               (time.perf_counter() - t0) * 1000,
               {"status": res9["status"], "answer": res9["answer"]})

        # BLIND-10: Word docx negative prior YoY fail-closed
        t0 = time.perf_counter()
        q10 = "博雅软件2024年合并归母净利润同比增长率是多少？"
        res10 = asyncio.run(answer_disclosure(q10, cat.select_documents(q10)))
        ok10 = res10["status"] == "insufficient" and "4.2亿元" in res10["answer"]
        record("BLIND-10", "博雅软件", "docx", "negative_prior_yoy_fail_closed", ok10,
               (time.perf_counter() - t0) * 1000,
               {"status": res10["status"], "answer": res10["answer"]})

        # BLIND-11: Unilateral negative sign flip defense
        t0 = time.perf_counter()
        v11_ok, _, v11_verdicts = verify_answer(
            "博雅软件2023年归母净利润盈利1.80亿元。[c1]",
            [{"citation_id": "c1", "text": "博雅软件 合并 2023年 归属于母公司股东的净利润：-1.80亿元"}],
        )
        ok11 = not v11_ok
        record("BLIND-11", "博雅软件", "docx", "unilateral_negative_sign_flip_defense", ok11,
               (time.perf_counter() - t0) * 1000,
               {"verify_passed": v11_ok, "unsupported": sum(not v.supported for v in v11_verdicts)})

        # BLIND-12: Native vector PDF table extraction with page + bbox provenance
        t0 = time.perf_counter()
        q12 = "凌云智造2024年合并营业收入是多少？"
        res12 = asyncio.run(answer_disclosure(q12, cat.select_documents(q12)))
        loc12 = (res12.get("retrieved") or [{}])[0].get("location") or {}
        ok12 = (
            res12["status"] == "done"
            and "64亿元" in res12["answer"]
            and loc12.get("page") == 1
            and bool(loc12.get("bbox"))
        )
        record("BLIND-12", "凌云智造", "pdf", "native_pdf_table_bbox_provenance", ok12,
               (time.perf_counter() - t0) * 1000,
               {"status": res12["status"], "answer": res12["answer"], "location": loc12})

        # BLIND-13: Unseen multi-hop planner routing & end-to-end execute_plan()
        t0 = time.perf_counter()
        q13 = "为什么精密制造行业2024年营业收入最高的公司业绩领先？"
        trig13 = should_use_planner(q13, industries=["精密制造"], disclosure_documents=[])
        plan13 = asyncio.run(build_execution_plan(q13, industries=["精密制造"], disclosure_documents=[]))
        ops13 = [s.op for s in plan13.steps]

        async def _fake_blind_agg(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {
                "answer": "2024年精密制造行业合并营业收入最高为凌云智造（64亿元）[c1]。",
                "coverage_disclosure": {
                    "industry": "精密制造", "year": 2024, "metric": "营业收入",
                    "covered_companies": 2, "total_companies": 2, "coverage_ratio": 1.0,
                    "missing_companies": [], "has_ties": False,
                },
                "retrieved": [{
                    "citation_id": "c1", "source": "凌云智造2024年报.pdf",
                    "section_path": "Consolidated income statement", "chunk_index": 0,
                    "score": 1.0, "company": "凌云智造",
                    "text": "凌云智造 合并 2024年 Revenue：64亿元",
                }],
            }

        async def _fake_blind_search(query: str, **_kwargs: Any) -> list[dict[str, Any]]:
            return [{
                "citation_id": "c1", "source": "凌云智造2024年报.pdf",
                "section_path": "经营讨论", "chunk_index": 1, "score": 0.9,
                "company": "凌云智造", "text": f"{query[:4]}高端数控订单增长带动领先。",
            }]

        with (
            patch.object(rag_planner, "answer_aggregate", _fake_blind_agg),
            patch.object(rag_planner, "hybrid_search", _fake_blind_search),
        ):
            out13 = asyncio.run(execute_plan(
                plan13,
                question=q13,
                industries=["精密制造"],
                industry_vocabulary=("精密制造",),
                disclosure_documents=[],
            ))
        ok13 = (
            trig13
            and ops13 == ["sql_aggregate", "hybrid_retrieve", "synthesize"]
            and [s["status"] for s in out13["plan"]["steps"]] == ["done", "done", "pending"]
            and [c["citation_id"] for c in out13["retrieved"]] == ["c1", "c2"]
        )
        record("BLIND-13", "精密制造行业（跨主体）", "planner_dag",
               "unseen_multihop_planner_routing_and_dag", ok13,
               (time.perf_counter() - t0) * 1000,
               {"use_planner": trig13, "ops": ops13, "steps": [s["status"] for s in out13["plan"]["steps"]]})

        # BLIND-14: Unseen cross-issuer execute_plan() comparison (锦江精密 restated 46.85 vs 凌云智造 64)
        t0 = time.perf_counter()
        q14 = "对比锦江精密和凌云智造2024年的合并营业收入"
        docs14 = cat.select_documents(q14)
        trig14 = should_use_planner(q14, industries=[], disclosure_documents=docs14)
        plan14 = asyncio.run(build_execution_plan(q14, industries=[], disclosure_documents=docs14))

        async def _empty_search(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            return []

        with patch.object(rag_planner, "hybrid_search", _empty_search):
            out14 = asyncio.run(execute_plan(
                plan14,
                question=q14,
                industries=[],
                industry_vocabulary=("精密制造",),
                disclosure_documents=docs14,
            ))
        notes14 = "\n".join(out14["planner_notes"])
        ok14 = (
            trig14
            and [s["status"] for s in out14["plan"]["steps"]] == ["done", "done", "pending"]
            and "17.15亿元" in notes14
            and "[c3]" in notes14
        )
        record("BLIND-14", "锦江精密 vs 凌云智造", "planner_dag",
               "unseen_cross_issuer_decimal_comparison", ok14,
               (time.perf_counter() - t0) * 1000,
               {"use_planner": trig14, "notes": out14["planner_notes"]})

    passed_count = sum(1 for r in results if r["passed"])
    report = {
        "dataset_id": manifest["dataset_id"],
        "dataset_version": manifest["dataset_version"],
        "human_verified_source": manifest["human_verified_source"],
        "evaluation_role": "synthetic_regression",
        "independent_real_holdout": "not_evaluated",
        "human_blind_verified": False,
        "honesty_note": manifest["honesty_note"],
        "ingested_documents": ingested,
        "total": len(results),
        "passed": passed_count,
        "failed": len(results) - passed_count,
        "pass_rate": round(passed_count / len(results), 4) if results else 0.0,
        "latency_ms": latency_summary(latencies),
        "cases": results,
    }
    return report, failures


def export_blind_manifest(datasets_dir: Path) -> Path:
    datasets_dir.mkdir(parents=True, exist_ok=True)
    path = datasets_dir / "blind_holdout_v1.json"
    path.write_text(
        json.dumps(build_blind_holdout_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path
