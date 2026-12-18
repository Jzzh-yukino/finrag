"""Isolated PostgreSQL fixtures for the disclosure projection and both recall channels."""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import asyncpg
import numpy as np
import pytest
import pytest_asyncio

from app.api import main as api
from app.rag import graph, store
from app.rag.documents import catalog, unified
from app.rag.retrieve import hybrid_search
from evaluation.fixtures import build_html_mixed_units_and_currency, build_xlsx_financial_fixture

pytestmark = pytest.mark.skipif(os.getenv("FINRAG_SKIP_DB") == "1", reason="需要 PostgreSQL/pgvector")


@pytest_asyncio.fixture(loop_scope="function")
async def corpus() -> AsyncIterator[tuple[asyncpg.Pool, str]]:
    pool = await store.init_store()
    token = "".join(chr(97 + int(c, 16)) for c in uuid.uuid4().hex[:10])
    try:
        yield pool, token
    finally:
        async with pool.acquire() as conn, conn.transaction():
            docs = await conn.fetch(
                "SELECT source, disclosure_doc_id FROM rag.documents WHERE meta->>'test_run'=$1", token,
            )
            for doc in docs:
                await store.write_chunks(conn, doc["source"], [], np.empty(0))
                await conn.execute("DELETE FROM rag.documents WHERE source=$1", doc["source"])
                await conn.execute("DELETE FROM rag.disclosure_documents WHERE id=$1", doc["disclosure_doc_id"])
            await conn.execute("DELETE FROM rag.entities WHERE right(company_id,10)=$1", token)
        await store.close_store()


async def _import(
    root: Path, token: str, name: str, industry: str, amount: int, *, unit: str = "亿元",
    filed: str = "2025-03-08", extra: dict | None = None, metric: str = "营业收入",
) -> str:
    filename = f"{name}2024年报.html"
    meta = {"company": name, "industry": industry, "test_run": token,
            "filing_date": filed, **(extra or {})}
    html = f"""<h2>合并利润表</h2><p>{name}的主要风险来自能源价格。</p><p>单位：{unit}</p>
    <table><tr><th>项目</th><th>2024年</th></tr>
    <tr><td>{metric}</td><td>{amount}</td></tr>
    <tr><td>营业成本</td><td>20</td></tr></table>"""
    path = root / filename
    path.write_text(html, encoding="utf-8")
    result = await catalog._import_file(path, filename, meta, False, set())
    assert result["status"] == "imported", result
    return result["id"]


async def test_atomic_snapshot_corrections_and_rollback(
    corpus: tuple[asyncpg.Pool, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, token = corpus
    name = "Alpha" + token
    doc_id = await _import(tmp_path, token, name, "仪器" + token, 125)
    doc = await pool.fetchrow("SELECT * FROM rag.documents WHERE disclosure_doc_id=$1", doc_id)
    assert doc["default_currency"] == "CNY" and doc["default_scope"] == "合并"
    assert doc["filing_date"] == date(2025, 3, 8)
    assert await catalog.select_documents(name.upper(), None)
    assert not await catalog.select_documents(name.lower(), None, as_of_date=date(2025, 3, 7))
    original = await catalog.original_document(doc_id)
    assert original["original"] == (tmp_path / doc["title"]).read_bytes()
    statement = """SELECT f.canonical_value, f.location, f.period_start, f.period_end, f.scope,
                   f.accounting_kind, c.text, c.report_year, c.embedding IS NOT NULL AS embedded,
                   EXISTS (SELECT 1 FROM rag.chunk_terms t WHERE t.chunk_id=c.id) AS indexed
                   FROM rag.facts f JOIN rag.chunks c USING (document_id, chunk_index, company_id)
                   WHERE f.document_id=$1 AND f.metric='营业收入'"""
    fact = await pool.fetchrow(statement, doc_id)
    assert fact["period_start"] == date(2024, 1, 1) and fact["period_end"] == date(2024, 12, 31)
    assert fact["accounting_kind"] == "flow" and fact["report_year"] == 2024
    assert fact["location"] and fact["embedded"] and fact["indexed"]
    assert fact["canonical_value"] == 125 * 10**8 and "125亿元" in fact["text"]
    assert await pool.fetchval(
        "SELECT count(*) FROM rag.chunks WHERE document_id=$1 AND kind='text'", doc_id,
    )
    change = {"document_id": doc_id, "ordinal": 1, "value": "126", "reason": "原件复核"}
    with monkeypatch.context() as patch:
        patch.setattr(unified, "get_embedder", Mock(side_effect=RuntimeError("offline")))
        with pytest.raises(RuntimeError):
            await catalog.apply_corrections([change])
    assert not await catalog.revision_history(doc_id)
    assert await pool.fetchrow(statement, doc_id) == fact
    assert (await catalog.apply_corrections([change]))[0]["status"] == "corrected"
    assert (await catalog.reparse_stored(doc_id))[0]["status"] == "reparsed"
    after = await pool.fetchrow(statement, doc_id)
    assert after["canonical_value"] == 126 * 10**8 and "126亿元" in after["text"]
    assert [r["type"] for r in await catalog.revision_history(doc_id)] == ["correction", "reparse"]
    assert await catalog.original_document(doc_id) == original


async def test_live_multi_format_import(corpus: tuple[asyncpg.Pool, str], tmp_path: Path) -> None:
    from docx import Document
    from openpyxl import load_workbook

    pool, token = corpus
    hkd = build_html_mixed_units_and_currency()[-1]
    usd = build_xlsx_financial_fixture()
    (tmp_path / "港股.html").write_bytes(hkd["data"] + f"<!--{token}-->".encode())
    excel = tmp_path / "美元.xlsx"
    excel.write_bytes(usd["data"])
    wb = load_workbook(excel)
    wb.properties.title = token
    wb.save(excel)
    wb.close()
    word = Document()
    word.add_heading("合并利润表", 1)
    word.add_paragraph(f"{token} Unit: GBP million")
    table = word.add_table(rows=2, cols=2)
    for i, value in enumerate(("Item", "2024", "Revenue", "45")):
        table.cell(i // 2, i % 2).text = value
    word.save(tmp_path / "英镑.docx")
    metadata = {name: {"company": name[:2] + token, "test_run": token, "industry": token,
                       "filing_date": "2025-03-01"} for name in ("港股.html", "美元.xlsx", "英镑.docx")}
    metadata["美元.xlsx"].update(excel_sheets=usd["metadata"]["excel_sheets"])
    results = await catalog.import_directory(tmp_path, metadata)
    assert all(r["status"] == "imported" for r in results), results
    rows = await pool.fetch(
        """SELECT f.currency, f.canonical_value FROM rag.facts f JOIN rag.chunks c
             USING(document_id,chunk_index) WHERE f.document_id=ANY($1) AND f.metric='Revenue'
             AND f.year=2024 AND c.embedding IS NOT NULL AND NOT f.uncertain""",
        [r["id"] for r in results],
    )
    assert {r["currency"]: r["canonical_value"] for r in rows} == {
        "GBP": 45_000_000, "HKD": 52_300_000_000, "USD": 8_420_000_000,
    }
    assert await store.aggregate_facts("营业收入", 2024, token) is None


async def _both(question: str) -> dict:
    req = api.AskRequest(question=question)
    sync = await api.ask_sync(req)
    stream = await api.ask_stream(req)
    frames = [json.loads(frame[6:]) async for frame in stream.body_iterator]
    final = frames[-1]
    assert final["event"] == ("answer" if sync["status"] == "done" else "refuse"), final
    assert final["coverage_disclosure"] == sync["coverage_disclosure"]
    assert final["verdicts"] and final["verdicts"] == sync["verdicts"]
    assert final["failure_class"] == sync["failure_class"]
    assert final["citations"] == sync["citations"]
    return sync


async def test_industry_coverage_and_ranking(
    corpus: tuple[asyncpg.Pool, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, token = corpus
    industry = "精密仪器" + token
    monkeypatch.setattr(api, "schedule_query_trace", Mock())
    for company, amount, unit in [("天甲", 3, "亿元"), ("天乙", 20000, "万元"), ("天丙", 2, "亿元"),
                                  ("天丁", 1, "亿元")]:
        await _import(tmp_path, token, company + token, industry, amount, unit=unit)
    q = f"{industry}行业2024年营业收入"
    result = await _both(q + "最低的公司")
    assert result["status"] == "done" and "天丁" in result["answer"]
    assert result["citations"][0]["location"]["kind"] == "html"
    item, = result["verdicts"]
    assert item["decision"] == "supported" and item["evidence_locations"][0]["kind"] == "html"
    assert item["operands"][0]["currency"] == "CNY" and item["operands"][0]["value"] == "1"
    top = await _both(q + "排名前二")
    assert len(top["citations"]) == 3 and top["coverage_disclosure"]["has_ties"]
    assert [v["citation_id"] for v in top["verdicts"]] == ["c1", "c2", "c3"]
    assert all(len(v["operands"]) == 1 for v in top["verdicts"])
    for op, val in [("平均", "2亿元"), ("合计", "8亿元"), ("有几家", "4家")]:
        assert val in (await _both(q + op))["answer"]
    for name in "戊己庚辛":
        await _import(tmp_path, token, "天" + name + token, industry, 100, metric="其他收益")
    partial = await _both(q + "最高")
    assert partial["status"] == "done" and "天戊" in partial["answer"]
    assert partial["coverage_disclosure"]["coverage_ratio"] == 0.5
    await _import(tmp_path, token, "天壬" + token, industry, 900, filed="2025-04-03")
    pit = await _both("截至2025年3月31日，" + q + "最高")
    assert "天甲" in pit["answer"] and "天壬" not in pit["answer"]
    assert "天壬" in (await _both(q + "最高"))["answer"]
    await _import(tmp_path, token, "天癸" + token, industry, 999, metric="其他收益")
    await _import(tmp_path, token, "天子" + token, industry, 999, metric="其他收益")
    refusal = await _both(q + "平均")
    assert refusal["status"] == "insufficient" and "覆盖率过低" in refusal["evidence_gap"]
    assert refusal["coverage_disclosure"]["covered_companies"] == 5
    assert refusal["coverage_disclosure"]["total_companies"] == 11


async def test_quota_hard_filters_and_year_fallback(
    corpus: tuple[asyncpg.Pool, str], tmp_path: Path,
) -> None:
    _, token = corpus
    a, b = "晶云" + token, "光浦" + token
    x, y = "陶瓷" + token, "航空" + token
    aid = await _import(tmp_path, token, a, x, 105, extra={"aliases": ["Blue" + token]})
    bid = await _import(tmp_path, token, b, y, 115)
    q = f"对比{x}行业BLUE{token}和{y}行业{b}在2024年的营业收入"
    detail: dict = {}
    rows = await hybrid_search(q, top_k=4, detail=detail)
    assert detail["filters_applied"] == {
        "companies": [a, b], "industries": [x, y], "years": [2024], "as_of_date": None,
    }
    assert detail["per_entity_counts"] == {a: 2, b: 2}
    assert {r["document_id"] for r in rows} == {aid, bid} and detail["fallback_level"] == "none"
    result = await graph.retrieve({"question": f"{a}2023年营业收入", "document_id": aid,
                                   "as_of_date": "2025-03-08"})
    trace = result["trace"][0]["detail"]
    assert trace["fallback_level"] == "relaxed_year" and trace["filters_applied"]["years"] == [2023]
    assert {r["document_id"] for r in result["retrieved"]} == {aid}
    assert not await hybrid_search(f"{a}2023年营业收入", document_id=bid)
    assert not await hybrid_search(f"截至2025年3月7日，{a}2023年营业收入", document_id=aid)
    compared = await graph.ask(f"对比{a}与{b}在2024年的营业收入")
    assert compared["status"] == "done" and compared["coverage_disclosure"]["covered_companies"] == 2


async def test_correction_cutoff_and_scope(
    corpus: tuple[asyncpg.Pool, str], tmp_path: Path,
) -> None:
    pool, token = corpus
    industry, name = "食品设备" + token, "金泉" + token
    initial = await _import(tmp_path, token, name, industry, 120)
    revised = await _import(
        tmp_path, token, name, industry, 115, filed="2025-05-05",
        extra={"document_type": "correction", "supersedes_document_id": initial},
    )
    assert await pool.fetchval(
        "SELECT supersedes_document_id FROM rag.documents WHERE disclosure_doc_id=$1", revised,
    ) == initial
    question = f"{industry}行业2024年营业收入最高"
    before = await graph.ask(question, as_of_date="2025-04-30")
    after = await graph.ask(question, as_of_date="2025-05-05")
    assert "120亿元" in before["answer"] and "115亿元" in after["answer"]
    assert before["retrieved"][0]["document_id"] == initial
    assert after["retrieved"][0]["document_id"] == revised and after["retrieved"][0]["is_restated"]
    assert after["coverage_disclosure"]["total_companies"] == 1
    wrong_scope = await graph.ask(f"{industry}行业2024年母公司营业收入最高")
    assert wrong_scope["status"] == "insufficient"
    assert wrong_scope["coverage_disclosure"]["covered_companies"] == 0
