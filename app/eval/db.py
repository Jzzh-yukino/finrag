"""评测库隔离（FR-2）：评测用独立数据库，绝不 TRUNCATE 开发库。

事故：旧评测 runner 在开发库上 `TRUNCATE rag.documents CASCADE` 再灌语料——
开发数据被清空，评测与手工问答共库。评测是"可反复重建的实验场"，开发库是
"有状态的工作区"，两者必须物理隔离（独立 DB，而不是同库不同 schema：
trigram/HNSW 索引名、search_path、权限都按库隔离最干净）。
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote, urlsplit

import asyncpg

_DB_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _database_name(dsn: str) -> str:
    parts = urlsplit(dsn)
    name = unquote(parts.path.removeprefix("/"))
    if (not name or "/" in name or len(name.encode()) > 63 or parts.fragment
            or any(k.lower() in {"database", "dbname"} for k, _ in parse_qsl(
                parts.query, keep_blank_values=True
            ))):
        raise ValueError("无法确认评测库隔离，请在连接路径中显式指定唯一库名")
    return name


async def verify_database(conn: asyncpg.Connection, expected: str) -> None:
    if await conn.fetchval("SELECT current_database()") != expected:
        raise ValueError("连接的实际库名与配置不符，无法保证评测库隔离")


async def ensure_eval_database(admin_dsn: str, eval_dsn: str) -> str:
    """确保评测库存在（不存在则建），返回库名。

    已有评测库可直接连接。仅缺库时才通过已配置的管理连接创建。
    库名先做标识符校验再进 DDL：CREATE DATABASE 不支持参数绑定。
    """
    db = _database_name(eval_dsn)
    main = _database_name(admin_dsn)
    if not _DB_NAME_RE.fullmatch(db):
        raise ValueError("非法评测库名（只允许字母/数字/下划线）")
    if main == db:
        raise ValueError("评测库必须与主库隔离")

    admin = await asyncpg.connect(admin_dsn)
    try:
        await verify_database(admin, main)
        try:
            conn = await asyncpg.connect(eval_dsn)
        except asyncpg.InvalidCatalogNameError:
            if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db):
                await admin.execute(f'CREATE DATABASE "{db}"')
            conn = await asyncpg.connect(eval_dsn)
        try:
            await verify_database(conn, db)
        finally:
            await conn.close()
    finally:
        await admin.close()
    return db
