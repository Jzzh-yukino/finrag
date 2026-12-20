from unittest.mock import AsyncMock, Mock

import pytest

from app.eval import db
from app.rag import store


@pytest.mark.parametrize(
    "main, target",
    [
        ("localhost/demo", "localhost:5432/demo"),
        ("localhost/d%65mo", "127.0.0.1/demo"),
        ("localhost/demo", "localhost/demo_eval?dbname=demo"),
        ("localhost/?dbname=demo", "localhost/demo_eval"),
    ],
)
async def test_ambiguous_database_identity_never_connects(monkeypatch, main, target):
    connect = AsyncMock()
    monkeypatch.setattr(db.asyncpg, "connect", connect)
    with pytest.raises(ValueError, match="隔离"):
        await db.ensure_eval_database("postgresql://" + main, "postgresql://" + target)
    connect.assert_not_awaited()


async def test_connection_must_match_requested_database(monkeypatch):
    conn = AsyncMock()
    conn.fetchval.return_value = "demo"
    monkeypatch.setattr(db.asyncpg, "connect", AsyncMock(return_value=conn))
    with pytest.raises(ValueError, match="隔离"):
        await db.ensure_eval_database("postgresql://host/demo", "postgresql://host/demo_eval")
    conn.execute.assert_not_awaited()
    assert conn.close.await_count


async def test_wrong_pool_connection_fails_before_ddl(monkeypatch):
    conn = AsyncMock()
    conn.fetchval.return_value = "demo"

    async def create_pool(*args, init, **kwargs):
        await init(conn)
        raise AssertionError("不应接受指向主库的连接")

    monkeypatch.setattr(store.asyncpg, "create_pool", create_pool)
    with pytest.raises(ValueError, match="隔离"):
        await store.init_store(connection_check=lambda c: db.verify_database(c, "demo_eval"))
    conn.execute.assert_not_awaited()


async def test_reparse_requires_new_permission_and_ignores_parser_grants(monkeypatch):
    import json

    from app.rag.documents import catalog
    from app.rag.documents.protocol import ParsedDocument

    pool, conn = Mock(), Mock()
    previous = {"external_text_review": True, "external_vision": True, "company": "甲"}
    pool.fetchrow = AsyncMock(return_value={"metadata": json.dumps(previous)})
    pool.acquire.return_value = AsyncMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    conn.transaction.return_value = AsyncMock()
    conn.fetchval = AsyncMock(return_value="a")
    conn.copy_records_to_table = AsyncMock()
    monkeypatch.setattr(store, "get_pool", lambda: pool)
    monkeypatch.setattr(catalog, "sync_disclosure", AsyncMock())
    parse = Mock(return_value=ParsedDocument([], [], previous))
    monkeypatch.setattr(catalog.parser, "parse", parse)
    await catalog._import_original(b"", "a", "a.pdf", {}, True)
    assert parse.call_args.args[-1] == {"company": "甲"}
    assert json.loads(conn.fetchval.await_args.args[4]) == {"company": "甲"}
