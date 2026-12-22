import json
from unittest.mock import AsyncMock, Mock

import pytest

from app.rag import store
from app.rag.documents import catalog, unified


async def test_prose_windows_keep_all_coordinates_without_crossing_sections(monkeypatch):
    passages = [
        {"text": text, "location": json.dumps({"page": page, "heading": {"text": section}})}
        for page, section, text in [
            (1, "经营分析", "甲" * 470), (2, "经营分析", "乙" * 440),
            (3, "经营分析", "丙" * 260), (4, "风险", "丁" * 300),
            (5, "经营分析", "戊" * 90), (6, "展望", ("新计划" * 80 + "。") * 8),
        ]
    ]
    conn = AsyncMock()
    conn.fetchrow.return_value = {"filename": "doc.pdf", "company": "", "metadata": "{}"}
    conn.fetch.side_effect = lambda sql, _: passages if "disclosure_passages" in sql else []
    conn.fetchval.return_value = 0
    for name in ("write_document", "write_facts", "write_chunks"):
        monkeypatch.setattr(store, name, AsyncMock())
    await unified.sync_disclosure(conn, "doc")
    chunks = store.write_chunks.await_args.args[2]
    assert all(c.kind == "text" and len(c.text) <= 1000 for c in chunks)
    assert "甲\n乙" in chunks[0].text
    assert [loc["page"] for loc in chunks[0].meta["locations"]] == [1, 2]
    assert chunks[0].meta["location"]["page"] == 1
    assert chunks[1].text.startswith(chunks[0].text[-120:])
    assert [loc["page"] for loc in chunks[1].meta["locations"]] == [2, 3]
    assert [c.section_path for c in chunks[:4]] == ["经营分析", "经营分析", "风险", "经营分析"]
    assert len(chunks[4:]) >= 2 and chunks[4].text.endswith("。")
    assert chunks[5].text.startswith(chunks[4].text[-120:])


@pytest.mark.parametrize("grouped", [False, True])
async def test_v10_reparse_keeps_review_and_replaces_raw_snapshot(monkeypatch, grouped):
    doc_id = "a" * 64
    original = {"id": doc_id, "filename": "a.html", "parser_version": 10, "metadata": "{}",
                "original": ("<h2>合并利润表</h2><table><tr><th>项目</th><th>2024年</th></tr>"
                             "<tr><td>营业收入</td><td>135</td></tr></table>").encode()}
    old = {"metric": "营业收入", "period": "2024年", "scope": "合并",
           "prediction": False, "restated": False, "unit": "万元", "value": "155",
           "reviewed": True, "uncertain": False,
           "location": {"kind": "html", "table": 1, "row": 2, "column": 2}}
    if grouped:
        original["original"] = original["original"].replace(
            "<tr><td>营业收入".encode(), "<tr><td>业务分组：</td><td></td></tr><tr><td>营业收入".encode(),
        )
        old.update(metric="营业收入 业务分组")
        old["location"]["row"] = 3
    pool, conn = Mock(), Mock()
    pool.fetch = AsyncMock(return_value=[original])
    pool.fetchrow = AsyncMock(return_value=original)
    pool.acquire.return_value = AsyncMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.transaction.return_value = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[doc_id, None, 1])
    conn.fetch = AsyncMock(return_value=[{"ordinal": 1, "payload": json.dumps(old)}])
    conn.execute = AsyncMock()
    conn.copy_records_to_table = AsyncMock()
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    monkeypatch.setattr(catalog, "sync_disclosure", AsyncMock())
    result, = await catalog.reparse_stored("all")
    assert result["status"] == "reparsed" and not result["pending"]
    assert result["parser_version"] == pool.fetch.await_args.args[2] == 11
    assert any("DELETE FROM rag.disclosure_tables" in c.args[0] for c in conn.execute.await_args_list)
    saved = {c.args[0]: c.kwargs["records"] for c in conn.copy_records_to_table.await_args_list}
    row = json.loads(saved["disclosure_values"][0][-1])
    assert row["value"] == "155" and row["reviewed"] and not row["uncertainty_kind"]
    assert "135" in saved["disclosure_tables"][0][3]
    catalog.sync_disclosure.assert_awaited_once_with(conn, doc_id)


@pytest.mark.parametrize("stance, expected", [
    ("answered", "done"), ("declined_missing_evidence", "insufficient"), ("invalid", "insufficient"),
])
async def test_fenced_review_with_trailing_commas_still_checks_stance(monkeypatch, stance, expected):
    from app.rag import answer_review

    raw = ('```json\n{"coverage":"complete","answer_stance":"' + stance + '",'
           '"answers":[{"id":1,"citations":["c1",],},],'
           '"checks":[{"id":1,"citations":["c1"],"decision":"supported","reason":"文本,}",}],}\n```')
    model = Mock(return_value=raw)
    monkeypatch.setattr(answer_review.get_llm(), "generate", model)
    chunk = {"citation_id": "c1", "text": "收入下降主要由于订单减少",
             "source": "a.pdf", "section_path": "经营分析"}
    result = await answer_review.finalize_answer("收入为何下降？", chunk["text"] + "[c1]", [chunk], "")
    assert result["status"] == expected
    if stance == "invalid":
        assert result["review_unavailable_reason"] == "review_schema_error"
    else:
        assert model.call_count == 1


async def test_fallback_does_not_attach_unrelated_text_to_complete_section_windows(monkeypatch):
    from app.rag import graph

    row = {"source": "doc", "document_id": "doc", "section_path": "风险",
           "text": "本小节末尾", "kind": "text", "locations": [{"page": 3}],
           "external_text_review": True, "chunk_index": 3, "score": 1.0}
    monkeypatch.setattr(graph, "hybrid_search", AsyncMock(return_value=[row]))
    monkeypatch.setattr(store, "fetch_adjacent_chunks", AsyncMock(return_value={
        4: {"kind": "text", "text": "下一小节的内容。"},
    }))
    result = await graph.disclosure_fallback_rag({
        "question": "未来风险的主要原因？", "narrative": True, "document_id": "doc",
        "disclosure_documents": [{"id": "doc", "metadata": {"external_text_review": True}}],
    })
    assert result["retrieved"][0]["text"] == "本小节末尾"
    detail = result["trace"][0]["detail"]
    assert detail["items"][0]["kind"] == "text" and detail["raw_table_hits"] == 0
