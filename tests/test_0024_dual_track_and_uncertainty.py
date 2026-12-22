from unittest.mock import AsyncMock

import pytest

from app.rag.documents import query
from app.rag.documents.tables import Cell, Table, extract_values


def cell(text, **kwargs):
    return Cell(text, {"kind": "pdf", "page": 1}, **kwargs)


@pytest.mark.parametrize("ocr, authorized, expected", [
    (True, True, "uncertain_reading"), (False, True, ""), (False, False, "unauthorized"),
])
async def test_only_readable_authorized_gaps_can_fall_back(monkeypatch, ocr, authorized, expected):
    doc = {"id": "d", "filename": "report.pdf", "company": "",
           "metadata": {"external_text_review": authorized}}
    table = Table("合并利润表", [[cell("项目"), cell("2024年")],
                            [cell("营业收入"), cell("886", uncertain=ocr)]])
    row, = extract_values([table], {})
    assert row["uncertain"]
    assert row["uncertainty_kind"] == ("ocr_uncertain" if ocr else "parse_incomplete")
    monkeypatch.setattr(query, "select_values", AsyncMock(return_value=[dict(row, document=doc)]))
    answer = await query.answer_disclosure("2024年营业收入是多少？", [doc])
    assert answer["status"] == "insufficient"
    assert answer["fallback_eligible"] is (not expected)
    assert answer["fallback_block_reason"] == expected
    assert answer["retrieved"][0]["uncertainty_kind"] == row["uncertainty_kind"]


async def test_import_indexes_only_clear_facts_and_repeats_sanitized_headers(monkeypatch):
    import json
    from unittest.mock import Mock

    from app.rag import store
    from app.rag.documents import catalog
    from app.rag.documents.protocol import ParsedDocument

    table = Table("合并利润表", [
        [cell("项目"), cell("2024年")],
        [cell(""), cell("Non-IFRS")],
        [cell("营业收入"), cell("200")],
        [cell("营业成本"), cell("998877", uncertainty_kind="ocr_uncertain")],
        [cell("研发费用"), cell("321", uncertainty_kind="parse_incomplete")],
        *[[cell("说明文字" * 12), cell("")] for _ in range(50)],
    ], [cell("单位：万元")], inherited_context=[cell("币种：人民币")])
    monkeypatch.setattr(catalog.parser, "parse", Mock(return_value=ParsedDocument([table], [])))
    pool, conn = Mock(), Mock()
    pool.fetchrow = AsyncMock(return_value=None)
    pool.acquire.return_value = AsyncMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.transaction.return_value = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=["d", 1])
    conn.fetchrow = AsyncMock(return_value={"company": "", "filename": "a.pdf", "metadata": "{}"})
    saved = {}

    async def copy(name, *, schema_name, columns, records):
        saved[name] = [dict(zip(columns, row)) for row in records]

    conn.copy_records_to_table = copy
    conn.fetch = AsyncMock(side_effect=lambda sql, _: next(v for k, v in saved.items() if k in sql))
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    for method in ("write_document", "write_facts", "write_chunks"):
        monkeypatch.setattr(store, method, AsyncMock())
    await catalog.import_uploaded_bytes(b"data", "a.pdf", {})
    assert "998877" not in json.dumps(saved["disclosure_tables"])
    chunks = store.write_chunks.await_args.args[2]
    fact, = store.write_facts.await_args.args[2]
    assert [c.kind for c in chunks].count("table") == 1
    assert "200万元" in chunks[fact["chunk_index"]].text
    assert "Non-GAAP" in chunks[fact["chunk_index"]].text
    raw = [c.text for c in chunks if c.kind == "raw_table"]
    assert len(raw) >= 2
    for part in raw:
        assert len(part) <= 1200
        assert all(t in part for t in ("合并利润表", "币种：人民币", "单位：万元", "项目", "2024年", "IFRS", "---"))
    assert "[OCR待核验]" in raw[0] and "321" in raw[0]
    assert all("998877" not in c.text for c in chunks)


async def test_raw_tables_are_visible_in_trace_and_citations_but_not_prose(monkeypatch):
    from app.api.main import _citations
    from app.rag import graph
    from app.rag.retrieve import prose_first

    rows = [{"citation_id": "c1", "kind": "raw_table", "source": "doc", "score": 1,
             "text": "| 金额 | 123 |"}]
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=rows))
    result = await graph.retrieve({"question": "金额"})
    detail = result["trace"][0]["detail"]
    assert detail["items"][0]["kind"] == "raw_table"
    assert detail["raw_table_hits"] == 1
    assert _citations(result)[0]["chunk_kind"] == "raw_table"
    assert not prose_first(rows, 3, {})


def test_ocr_threshold_and_uncached_workbook_formula(monkeypatch):
    from io import BytesIO
    from unittest.mock import Mock

    from openpyxl import Workbook
    from PIL import Image

    from app.rag.documents import vision
    from app.rag.documents.protocol import LocalDocumentParser

    box = [(0, 0), (20, 0), (20, 10), (0, 10)]
    engine = Mock(return_value=([(box, "17", 0.899), (box, "23", 0.9)], None))
    monkeypatch.setattr(vision, "_engine", lambda: engine)
    words = vision.read_image(Image.new("RGB", (30, 20)), {"kind": "pdf"})
    assert [(w.uncertain, w.uncertainty_kind) for w in words] == [(True, "ocr_uncertain"), (False, "")]
    workbook = Workbook()
    workbook.active.append(["项目", "2024年"])
    workbook.active.append(["营业收入", "=10+20"])
    data = BytesIO()
    workbook.save(data)
    parsed = LocalDocumentParser().parse(data.getvalue(), "a.xlsx", {})
    assert parsed.tables[0].rows[1][1].uncertainty_kind == "ocr_uncertain"
    assert extract_values(parsed.tables, {})[0]["uncertainty_kind"] == "ocr_uncertain"


async def test_native_html_missing_scope_can_reach_raw_fallback(monkeypatch):
    from app.rag.documents.protocol import LocalDocumentParser

    html = "<table><tr><td>项目</td><td>2024年</td></tr><tr><td>营业收入</td><td>88万元</td></tr></table>"
    parsed = LocalDocumentParser().parse(html.encode(), "a.html", {})
    row, = extract_values(parsed.tables, {})
    assert row["uncertainty_kind"] == "parse_incomplete" and row["value"] == "88"
    doc = {"id": "doc", "filename": "a.html", "company": "", "metadata": {"external_text_review": True}}
    monkeypatch.setattr(query, "select_values", AsyncMock(return_value=[dict(row, document=doc)]))
    result = await query.answer_disclosure("2024年营业收入是多少？", [doc])
    assert result["status"] == "insufficient" and result["fallback_eligible"]


async def test_ocr_prior_value_cannot_be_recovered_as_an_unverified_yoy(monkeypatch):
    doc = {"id": "doc", "filename": "a.pdf", "company": "", "metadata": {"external_text_review": True}}
    table = Table("合并利润表", [[cell("项目"), cell("2024年"), cell("2023年")],
                            [cell("营业收入"), cell("100"), cell("98", uncertain=True)]],
                  [cell("单位：万元")])
    rows = [dict(r, document=doc) for r in extract_values([table], {})]
    monkeypatch.setattr(query, "select_values", AsyncMock(
        side_effect=[rows, [rows[1]]],
    ))
    result = await query.answer_disclosure("2024年营业收入同比增长率是多少？", [doc])
    assert result["fallback_block_reason"] == "uncertain_reading"
    assert not result["fallback_eligible"] and "98" not in result["answer"]
