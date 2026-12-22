"""pgvector 检索库：schema 初始化 / 写入 / 向量召回 / 关键词召回。

设计决策（ADR-01）：为什么向量库用 pgvector 而不是 Chroma/Milvus：
- 少一个服务：FinRAG 已经有 postgres（评测结果、文档元数据都存它），
  向量放同一实例不同 schema，运维面不扩大
- 元数据过滤（行业/报告日期/公司）用 SQL 表达最直接，混合检索
  （向量 + 关键词并集）一条 SQL 搞定，不用在应用层缝两个系统
- 万级-十万级文档 HNSW 完全够；真到千万级再迁 Milvus 不迟
  （检索接口是协议，换实现不动上层）

端口约定：默认 5433，与 DataCrew 的 5432 物理隔离——两个项目
数据库零共享，FinRAG 挂掉不影响 DataCrew 开发。
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from typing import TYPE_CHECKING, Any

import asyncpg
import numpy as np

from app.core.config import get_settings
from app.core.logging import get_logger
from app.rag.accounting_ontology import accounting_kind
from app.rag.chunker import Chunk
from app.rag.embeddings import MockEmbedder, get_embedder
from app.rag.units import normalize_fact

if TYPE_CHECKING:
    from app.rag.aggregate import AggregateSpec

log = get_logger("store")

# holdout_v2 pgvector audit: use a larger graph on new indexes only.
# Existing valid indexes stay online until an explicitly scheduled rebuild.
HNSW_EF_SEARCH = 200
HNSW_M = 24
HNSW_EF_CONSTRUCTION = 128

QUERY_TRACES_SQL = """
CREATE TABLE IF NOT EXISTS rag.query_traces (
    id                BIGSERIAL PRIMARY KEY,
    request_id        TEXT NOT NULL,
    session_id        TEXT NOT NULL DEFAULT 'default',
    endpoint          TEXT NOT NULL DEFAULT '/ask',
    question          TEXT NOT NULL,
    route             TEXT NOT NULL DEFAULT 'retrieve',
    status            TEXT NOT NULL,
    refusal_reason    TEXT NOT NULL DEFAULT '',
    answer_preview    TEXT NOT NULL DEFAULT '',
    total_ms          DOUBLE PRECISION NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    llm_calls         INTEGER NOT NULL DEFAULT 0,
    review_revised    BOOLEAN NOT NULL DEFAULT FALSE,
    context_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    citation_count    INTEGER NOT NULL DEFAULT 0,
    node_spans        JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE rag.query_traces
    ADD COLUMN IF NOT EXISTS as_of_date TEXT,
    ADD COLUMN IF NOT EXISTS failure_class TEXT,
    ADD COLUMN IF NOT EXISTS re_retrieved BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0;
CREATE INDEX IF NOT EXISTS query_traces_created_idx ON rag.query_traces (created_at DESC);
CREATE INDEX IF NOT EXISTS query_traces_route_status_idx ON rag.query_traces (route, status);
"""

SCHEMA_SQL = QUERY_TRACES_SQL + """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;  -- 关键词召回的 trigram 索引

CREATE TABLE IF NOT EXISTS rag.documents (
    source      TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    industry    TEXT,
    report_date DATE,
    meta        JSONB NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rag.chunks (
    id            BIGSERIAL PRIMARY KEY,
    source        TEXT NOT NULL REFERENCES rag.documents(source) ON DELETE CASCADE,
    section_path  TEXT NOT NULL DEFAULT '',
    chunk_index   INTEGER NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'text',
    text          TEXT NOT NULL,
    embedding     vector({dim}),
    char_len      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source, chunk_index)
);

-- 结构化事实表（FR-10 跨文档聚合）：入库时从正文/表格抽取数值落成行，
-- "行业营收最高的公司"这类 argmax 查询不再靠检索撞运气，直接 SQL 聚合。
-- RW-1：数据来自 fact_extract 的文本解析，不读语料生成的 ground truth。
CREATE TABLE IF NOT EXISTS rag.facts (
    fact_id TEXT PRIMARY KEY,
    source  TEXT NOT NULL REFERENCES rag.documents(source) ON DELETE CASCADE,
    year    INTEGER NOT NULL,
    metric  TEXT NOT NULL,
    segment TEXT,
    value   DOUBLE PRECISION NOT NULL,
    unit    TEXT NOT NULL DEFAULT '',
    answer  TEXT NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE rag.facts ADD COLUMN IF NOT EXISTS currency TEXT;
ALTER TABLE rag.facts ADD COLUMN IF NOT EXISTS canonical_value NUMERIC;
CREATE INDEX IF NOT EXISTS facts_metric_year_idx ON rag.facts(metric, year);
CREATE INDEX IF NOT EXISTS facts_source_idx ON rag.facts(source);

-- HNSW 向量索引不在 SCHEMA_SQL 里建：算子类必须和查询运算符一致（查询用 <=>
-- 余弦距离，索引就得是 vector_cosine_ops（ADR-08）。曾经用 vector_ip_ops，
-- 计划器直接用不上索引，万行 chunks 全表扫描（EXPLAIN 可见 Seq Scan）。向量已
-- L2 归一化，余弦/内积数值等价，但 pgvector 要求算子类与运算符一一对应。
-- 索引由 init_store() 里的 _ensure_hnsw_opclass() 建：只在缺失或算子类不
-- 对（旧库升级路径）时才 DDL——早期版每次 init_store 都 DROP+CREATE，万行
-- 级 chunks 的 HNSW 重建是分钟级阻塞，API/测试每起一次就付一次。
-- （另：DO $$  dollar-quoting 曾在本文件被写成单 $，直接 PostgresSyntaxError，
--   条件逻辑放 Python 后这类问题也顺带消除。）
-- trigram 索引：关键词召回走 ILIKE 路径（中文内置分词不可用，见 keyword_search）
CREATE INDEX IF NOT EXISTS chunks_text_trgm
    ON rag.chunks USING gin (text gin_trgm_ops);

-- FR-4 词法倒排索引：入库时维护 term -> (chunk, tf)，查询时不再全表 ILIKE、
-- 不再 count(*) 算 df。2 字中文二元组直接做词条（pg 内置中文分词不可用）。
CREATE TABLE IF NOT EXISTS rag.chunk_terms (
    chunk_id BIGINT NOT NULL REFERENCES rag.chunks(id) ON DELETE CASCADE,
    term     TEXT NOT NULL,
    tf       INT NOT NULL,
    PRIMARY KEY (chunk_id, term)
);
CREATE INDEX IF NOT EXISTS chunk_terms_term_idx ON rag.chunk_terms(term);
CREATE TABLE IF NOT EXISTS rag.chunk_sparse_terms (
    chunk_id BIGINT NOT NULL REFERENCES rag.chunks(id) ON DELETE CASCADE,
    token_id INTEGER NOT NULL,
    weight REAL NOT NULL,
    PRIMARY KEY (chunk_id, token_id)
);
CREATE INDEX IF NOT EXISTS chunk_sparse_token_chunk_weight_idx
    ON rag.chunk_sparse_terms (token_id, chunk_id) INCLUDE (weight);
CREATE TABLE IF NOT EXISTS rag.index_meta (
    id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    embedding_backend TEXT NOT NULL DEFAULT '',
    embedding_model TEXT NOT NULL DEFAULT '',
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    sparse_model TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chunk_terms_term_chunk_tf_idx
    ON rag.chunk_terms(term, chunk_id) INCLUDE (tf);

CREATE TABLE IF NOT EXISTS rag.term_df (
    term TEXT PRIMARY KEY,
    df   INT NOT NULL
);

-- 单行统计（N / 平均块长）：BM25 需要，入库时刷新；查询时零 count(*)
CREATE TABLE IF NOT EXISTS rag.corpus_stats (
    id       INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    n_chunks BIGINT NOT NULL DEFAULT 0,
    avg_len  DOUBLE PRECISION NOT NULL DEFAULT 0
);
"""

UNIFIED_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rag.entities (
    company_id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,
    industry TEXT,
    aliases JSONB NOT NULL DEFAULT '[]'::jsonb
);
CREATE INDEX IF NOT EXISTS entity_name_idx ON rag.entities(lower(canonical_name));
CREATE INDEX IF NOT EXISTS entity_alias_idx ON rag.entities USING gin(lower(aliases::text) gin_trgm_ops);
ALTER TABLE rag.documents
    ADD COLUMN IF NOT EXISTS disclosure_doc_id TEXT REFERENCES rag.disclosure_documents(id) ON DELETE CASCADE,
    ADD COLUMN IF NOT EXISTS company_id TEXT,
    ADD COLUMN IF NOT EXISTS filing_date DATE,
    ADD COLUMN IF NOT EXISTS document_type TEXT,
    ADD COLUMN IF NOT EXISTS supersedes_document_id TEXT,
    ADD COLUMN IF NOT EXISTS default_scope TEXT,
    ADD COLUMN IF NOT EXISTS default_currency TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS documents_disclosure_idx ON rag.documents(disclosure_doc_id);
CREATE INDEX IF NOT EXISTS documents_company_idx ON rag.documents(company_id, filing_date);
ALTER TABLE rag.facts
    ADD COLUMN IF NOT EXISTS company_id TEXT,
    ADD COLUMN IF NOT EXISTS document_id TEXT,
    ADD COLUMN IF NOT EXISTS period_start DATE,
    ADD COLUMN IF NOT EXISTS period_end DATE,
    ADD COLUMN IF NOT EXISTS period_kind TEXT,
    ADD COLUMN IF NOT EXISTS scope TEXT,
    ADD COLUMN IF NOT EXISTS accounting_kind TEXT,
    ADD COLUMN IF NOT EXISTS is_restated BOOLEAN DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS is_forecast BOOLEAN DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS filing_date DATE,
    ADD COLUMN IF NOT EXISTS uncertain BOOLEAN DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS location JSONB;
ALTER TABLE rag.chunks
    ADD COLUMN IF NOT EXISTS company_id TEXT,
    ADD COLUMN IF NOT EXISTS document_id TEXT,
    ADD COLUMN IF NOT EXISTS report_year INT,
    ADD COLUMN IF NOT EXISTS filing_date DATE,
    ADD COLUMN IF NOT EXISTS location JSONB;
CREATE INDEX IF NOT EXISTS chunks_entity_year_idx ON rag.chunks(company_id, report_year);
CREATE INDEX IF NOT EXISTS chunks_doc_idx ON rag.chunks(document_id);
"""

_pool: asyncpg.Pool | None = None
# 公司名缓存（实体锚定用）：进程内，60s TTL，见 company_names()
_company_cache: dict[str, str] | None = None
_company_cache_at: float = 0.0


async def _ensure_hnsw_opclass(conn: asyncpg.Connection) -> None:
    """确保 HNSW 索引存在且算子类与查询运算符匹配（ADR-08，Python 侧条件执行）。"""
    row = await conn.fetchrow(
        """
        SELECT op.opcname AS opclass
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_class t ON t.oid = i.indrelid
        JOIN pg_opclass op ON op.oid = i.indclass[0]
        WHERE t.relnamespace = 'rag'::regnamespace
          AND t.relname = 'chunks'
          AND c.relname = 'chunks_embedding_hnsw'
        """
    )
    if row and row["opclass"] == "vector_cosine_ops":
        return  # 索引已正确：热路径零 DDL
    if row:
        log.warning("store.hnsw_opclass_mismatch", extra={"context": {"found": row["opclass"]}})
        await conn.execute("DROP INDEX IF EXISTS rag.chunks_embedding_hnsw")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw "
        "ON rag.chunks USING hnsw (embedding vector_cosine_ops) "
        f"WITH (m={HNSW_M}, ef_construction={HNSW_EF_CONSTRUCTION})"
    )

async def init_store(
    dsn: str | None = None, *,
    allow_dimension_mismatch: bool = False,
    connection_check: Callable[[asyncpg.Connection], Awaitable[None]] | None = None,
) -> asyncpg.Pool:
    """建 schema（幂等）并返回连接池。

    dsn 参数（FR-2）：评测进程传入独立评测库 DSN，**同一个进程内所有
    store.get_pool() 调用都走它**——评测的 TRUNCATE/灌数据因此只作用于
    评测库，绝不碰开发库。业务进程（API）不传，沿用 settings.pg_dsn。
    """
    global _pool
    settings = get_settings()
    _pool = await asyncpg.create_pool(
        dsn or settings.pg_dsn, min_size=settings.pg_pool_min, max_size=settings.pg_pool_max,
        init=connection_check,
    )
    async with _pool.acquire() as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS rag")
        # 用字面替换而不是 .format()：SQL 里有 JSONB 默认值的花括号，
        # format 会把它们当占位符直接炸（IndexError）
        await conn.execute(SCHEMA_SQL.replace("{dim}", str(settings.embedding_dim)))
        from app.rag.documents.catalog import ensure_schema

        await ensure_schema(conn)
        await conn.execute(UNIFIED_SCHEMA_SQL)
        # 旧库升级：RW-1 给 rag.facts 增加 chunk_index（CREATE IF NOT EXISTS 不改旧表）
        await conn.execute(
            "ALTER TABLE rag.facts ADD COLUMN IF NOT EXISTS"
            " chunk_index INTEGER NOT NULL DEFAULT 0"
        )
        # HNSW 索引条件建/纠（在连接内：需要 conn；逻辑见 _ensure_hnsw_opclass）
        await _ensure_hnsw_opclass(conn)
        dim = await _db_dimension(conn)
        if dim != settings.embedding_dim and not allow_dimension_mismatch:
            raise ValueError(
                f"rag.chunks.embedding 列宽 {dim} 与配置 embedding_dim={settings.embedding_dim} "
                "不一致，请先运行 python -m app.rag --reindex-embeddings"
            )
        identity = await _indexed_identity(conn)
        if identity and identity != _index_identity():
            log.warning("store.embedding_model_mismatch")
    log.info("store.ready", extra={"context": {"dim": settings.embedding_dim}})
    return _pool


async def close_store() -> None:
    """关闭连接池（评测进程切换 DSN / 测试收尾用）；同时清公司名缓存。"""
    global _pool, _company_cache, _company_cache_at
    if _pool is not None:
        await _pool.close()
        _pool = None
    _company_cache = None
    _company_cache_at = 0.0


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("store 未初始化：先 await init_store()")
    return _pool


def _vec_literal(vec: np.ndarray) -> str:
    return "[" + ",".join(repr(float(v)) for v in vec) + "]"


async def upsert_document(
    source: str, title: str, industry: str | None, report_date: str | None, meta: dict
) -> None:
    async with get_pool().acquire() as conn, conn.transaction():
        await write_document(conn, source, title, industry, report_date, meta)
    invalidate_company_cache()


async def write_document(
    conn: asyncpg.Connection, source: str, title: str, industry: str | None,
    report_date: str | None, meta: dict, *, disclosure_id: str | None = None,
) -> None:
    """Use a content key for disclosures so filenames may repeat across issuers."""
    parsed_date = date.fromisoformat(report_date) if report_date else None
    filed = date.fromisoformat(meta["filing_date"]) if meta.get("filing_date") else parsed_date
    parts = source.split("-")
    name = meta.get("short") or meta.get("company") or (
        parts[2] if not disclosure_id and len(parts) >= 3 else ""
    )
    if not name and not disclosure_id:
        name = title or source
    company_id = meta.get("company_id") or (name.casefold() if name else None)
    if company_id and name:
        aliases = [name, meta.get("abbr"), meta.get("code"), meta.get("full"),
                   *meta.get("aliases", [])]
        await conn.execute(
            """
            INSERT INTO rag.entities AS e(company_id, canonical_name, industry, aliases)
            VALUES ($1,$2,$3,$4)
            ON CONFLICT (company_id) DO UPDATE SET
                industry=COALESCE(EXCLUDED.industry,e.industry),
                aliases=(SELECT jsonb_agg(DISTINCT a ORDER BY a)
                         FROM jsonb_array_elements(e.aliases || EXCLUDED.aliases) AS a)
            """, company_id, name, industry, json.dumps(sorted({str(a) for a in aliases if a})),
        )
    await conn.execute(
        """
        INSERT INTO rag.documents
            (source, title, industry, report_date, meta, disclosure_doc_id, company_id,
             filing_date, document_type, supersedes_document_id, default_scope, default_currency)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
        ON CONFLICT (source) DO UPDATE SET
            title=EXCLUDED.title, industry=EXCLUDED.industry, report_date=EXCLUDED.report_date,
            meta=EXCLUDED.meta, disclosure_doc_id=EXCLUDED.disclosure_doc_id,
            company_id=EXCLUDED.company_id, filing_date=EXCLUDED.filing_date,
            document_type=EXCLUDED.document_type, supersedes_document_id=EXCLUDED.supersedes_document_id,
            default_scope=EXCLUDED.default_scope, default_currency=EXCLUDED.default_currency
        """,
        source, title, industry, parsed_date, json.dumps(meta, ensure_ascii=False), disclosure_id,
        company_id, filed, meta.get("document_type") or ("annual_report" if disclosure_id else "research_report"),
        meta.get("supersedes_document_id"), meta.get("scope") or (None if disclosure_id else "合并"),
        meta.get("currency") or (None if disclosure_id else "CNY"),
    )


async def upsert_facts(source: str, facts: list[dict]) -> None:
    async with get_pool().acquire() as conn, conn.transaction():
        await write_facts(conn, source, facts)


def fact_kind(metric: str, unit: str, section: str = "") -> str | None:
    return {"flow_additive": "flow", "stock_point_in_time": "stock",
            "ratio_non_additive": "ratio", "per_share": "per_share"}.get(
                accounting_kind(metric, unit, section)
            )


async def write_facts(conn: asyncpg.Connection, source: str, facts: list[dict]) -> None:
    await conn.execute("DELETE FROM rag.facts WHERE source = $1", source)
    if not facts:
        return
    await conn.executemany(
        """
        INSERT INTO rag.facts
            (fact_id, source, year, metric, segment, value, unit, answer, chunk_index,
             company_id, document_id, filing_date, period_start, period_end, period_kind, scope,
             accounting_kind, is_restated, is_forecast, uncertain, location, currency, canonical_value)
        SELECT $1, d.source, $3, $4, $5, $6, $7, $8, $9, d.company_id,
               COALESCE(d.disclosure_doc_id, d.source), d.filing_date, $10, $11, $12,
               COALESCE($13, d.default_scope), $14, $15, $16, $17, $18, $19, $20
          FROM rag.documents d WHERE d.source=$2
        """,
        [
            (
                f["fact_id"], source, f["year"], f["metric"], f.get("segment"),
                f["value"], f.get("unit") or "", f["answer"], int(f.get("chunk_index", 0)),
                f.get("period_start", date(f["year"], 1, 1)),
                f.get("period_end", date(f["year"], 12, 31)), f.get("period_kind", "annual"),
                f.get("scope"), f.get("accounting_kind") or fact_kind(f["metric"], f.get("unit") or ""),
                f.get("is_restated", False), f.get("is_forecast", False), f.get("uncertain", False),
                json.dumps(f["location"]) if f.get("location") else None, *normalize_fact(f),
            )
            for f in facts
        ],
    )


async def aggregate_facts(
    metric: str | AggregateSpec, year: int | None = None, industry: str | None = None,
    direction: str = "max",
    *, as_of_date: date | None = None, top_n: int = 1, scope: str = "合并",
    period_kind: str = "annual", currency: str | None = None, companies: tuple[str, ...] = (),
) -> dict | None:
    from app.rag.aggregate import AggregateSpec
    from app.rag.sql_aggregate import aggregate

    if isinstance(metric, AggregateSpec):
        spec = metric
    else:
        if year is None:
            raise ValueError("聚合查询缺少年份")
        spec = AggregateSpec(industry or "所有行业", year, metric, direction, top_n,
                             scope, period_kind, currency, companies)

    async with get_pool().acquire() as conn:
        return await aggregate(conn, spec, as_of_date=as_of_date)


async def industry_names() -> tuple[str, ...]:
    from app.rag.aggregate import industry_words

    if _pool is None:
        return industry_words()
    rows = await get_pool().fetch(
        "SELECT industry FROM rag.entities WHERE industry IS NOT NULL "
        "UNION SELECT industry FROM rag.documents WHERE industry IS NOT NULL"
    )
    return tuple(dict.fromkeys([*(r["industry"] for r in rows if r["industry"]), *industry_words()]))


async def chunks_for_source(source: str) -> list[dict]:
    """一篇文档的全部块（聚合答案选证据块用）。"""
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT source, section_path, chunk_index, kind, text
              FROM rag.chunks WHERE source = $1 ORDER BY chunk_index
            """,
            source,
        )
    return [dict(r) for r in rows]


async def _db_dimension(conn: asyncpg.Connection) -> int:
    return await conn.fetchval(
        """SELECT atttypmod FROM pg_attribute
           WHERE attrelid='rag.chunks'::regclass AND attname='embedding'"""
    )


async def _indexed_identity(conn: asyncpg.Connection) -> tuple[str, str, int] | None:
    row = await conn.fetchrow(
        "SELECT embedding_backend, embedding_model, embedding_dim FROM rag.index_meta WHERE id=1"
    )
    return tuple(row) if row and row["embedding_model"] else None


def _index_identity() -> tuple[str, str, int]:
    settings = get_settings()
    if settings.embedding_mode == "mock":
        return MockEmbedder.backend, MockEmbedder.model_name, settings.embedding_dim
    return settings.embedding_backend, settings.embedding_model, settings.embedding_dim


async def _set_index_meta(
    conn: asyncpg.Connection, sparse: bool, *, known_dense: bool = True,
) -> None:
    backend, model, dim = _index_identity()
    # A partial write cannot certify dense vectors inherited from an unversioned database.
    sparse_model = model if sparse else ""
    if not known_dense:
        backend, model, dim = "", "", 0
    await conn.execute(
        """INSERT INTO rag.index_meta
               (embedding_backend, embedding_model, embedding_dim, sparse_model)
           VALUES ($1, $2, $3, $4)
           ON CONFLICT (id) DO UPDATE SET embedding_backend=EXCLUDED.embedding_backend,
               embedding_model=EXCLUDED.embedding_model, embedding_dim=EXCLUDED.embedding_dim,
               sparse_model=EXCLUDED.sparse_model, updated_at=now()""",
        backend, model, dim, sparse_model,
    )


CHUNK_WRITE_LOCK = (1734439527, 1)
INDEX_MIGRATION_LOCK = (1734439527, 2)


async def lock_chunk_writes(conn: asyncpg.Connection) -> None:
    """Serialize chunk/BM25/sparse/index_meta mutations within the active transaction."""
    await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", *CHUNK_WRITE_LOCK)


async def decay_chunk_terms(conn: asyncpg.Connection, chunk_ids: list[int]) -> None:
    """Decrement term_df before deleting chunks."""
    await _decay_term_df(conn, chunk_ids)


async def finalize_chunk_deletions(conn: asyncpg.Connection) -> None:
    """Prune zero-df terms and refresh corpus_stats after chunk deletions."""
    await conn.execute("DELETE FROM rag.term_df WHERE df <= 0")
    await _refresh_corpus_stats(conn)


async def _copy_sparse(
    conn: asyncpg.Connection, ids: list[int], weights: list[dict[int, float]],
) -> None:
    await conn.copy_records_to_table(
        "chunk_sparse_terms", schema_name="rag", columns=("chunk_id", "token_id", "weight"),
        records=((cid, token, weight) for cid, row in zip(ids, weights, strict=True)
                 for token, weight in row.items() if weight > 0),
    )


async def upsert_chunks(
    chunks: list[Chunk], vectors: np.ndarray, sparse_weights: list[dict[int, float]] | None = None,
) -> int:
    """批量写入块。先删旧块再插（文档重建时不留孤儿），同步维护词法索引。

    FR-4：写块同时更新 `chunk_terms`（chunk→term tf）与 `term_df`（全局 df），
    查询时只查倒排索引，不再对 chunks 全表 ILIKE。删除旧块前先扣减旧词频，
    否则重灌同一篇会让 df 越来越大（IDF 失真、热门词被过度惩罚）。
    """
    if len(chunks) != len(vectors) or (
        sparse_weights is not None and len(chunks) != len(sparse_weights)
    ):
        raise ValueError("chunks 与 vectors 数量不一致")
    if not chunks:
        return 0
    async with get_pool().acquire() as conn, conn.transaction():
        await write_chunks(conn, chunks[0].source, chunks, vectors, sparse_weights)
    log.info("chunks.upserted", extra={"context": {"source": chunks[0].source, "n": len(chunks)}})
    return len(chunks)


def _chunk_location(chunk: Chunk) -> str | None:
    location = chunk.meta.get("location")
    if chunk.meta.get("locations"):
        location = {**(location or {}), "locations": chunk.meta["locations"]}
    return json.dumps(location) if location else None


async def write_chunks(
    conn: asyncpg.Connection, source: str, chunks: list[Chunk], vectors: np.ndarray,
    sparse_weights: list[dict[int, float]] | None = None,
) -> None:
    """Replace a complete snapshot, including a reparse that yielded no usable chunks."""
    if (len(chunks) != len(vectors) or any(c.source != source for c in chunks)
            or (sparse_weights is not None and len(sparse_weights) != len(chunks))):
        raise ValueError("invalid chunk snapshot")
    # Both disclosure and synthetic snapshots take the same transaction lock
    # before touching postings, term_df and the singleton corpus_stats row.
    await lock_chunk_writes(conn)
    old_ids = [r["id"] for r in await conn.fetch(
        "SELECT id FROM rag.chunks WHERE source = $1", source,
    )]
    if old_ids:
        await _decay_term_df(conn, old_ids)
    await conn.execute("DELETE FROM rag.chunks WHERE source = $1", source)
    if chunks:
        identity = await _indexed_identity(conn)
        consistent = identity == _index_identity() or not await conn.fetchval(
            "SELECT EXISTS(SELECT FROM rag.chunks)"
        )
        if identity and not consistent:
            raise ValueError("已有向量模型与配置不一致，请先全量重建索引")
        ids: dict[int, int] = {}
        # One server-side insert per batch. RETURNING binds lexical postings to exact IDs.
        for offset in range(0, len(chunks), 512):
            batch = chunks[offset:offset + 512]
            inserted = await conn.fetch(
                """
                INSERT INTO rag.chunks
                    (source, section_path, chunk_index, kind, text, embedding, char_len,
                     company_id, document_id, report_year, filing_date, location)
                SELECT d.source, c.section, c.idx, c.kind, c.body, c.vec::vector, length(c.body),
                       d.company_id, COALESCE(d.disclosure_doc_id,d.source),
                       COALESCE((d.meta->>'report_year')::int,
                                CASE WHEN d.disclosure_doc_id IS NULL
                                     THEN EXTRACT(YEAR FROM d.report_date)::int END),
                       d.filing_date, c.location
                  FROM rag.documents d CROSS JOIN
                    unnest($2::text[], $3::int[], $4::text[], $5::text[], $6::text[], $7::jsonb[])
                    AS c(section, idx, kind, body, vec, location)
                 WHERE d.source=$1 RETURNING id, chunk_index
                """, source, [c.section_path for c in batch], [c.chunk_index for c in batch],
                [c.kind for c in batch], [c.text for c in batch],
                [_vec_literal(vec) for vec in vectors[offset:offset + len(batch)]],
                [_chunk_location(c) for c in batch],
            )
            ids.update({r["chunk_index"]: r["id"] for r in inserted})
        if len(ids) != len(chunks):
            raise ValueError("检索块未完整写入")
        ordered = [ids[c.chunk_index] for c in chunks]
        await _index_chunk_terms(conn, ordered, chunks)
        if sparse_weights is not None:
            await _copy_sparse(conn, ordered, sparse_weights)
        await _set_index_meta(conn, sparse_weights is not None, known_dense=consistent)
    await _refresh_corpus_stats(conn)
    await conn.execute("DELETE FROM rag.term_df WHERE df <= 0")


async def _decay_term_df(conn, chunk_ids: list[int]) -> None:
    """旧块删除前扣减 df（与 _index_chunk_terms 的增量对称）。"""
    await conn.execute(
        """
        UPDATE rag.term_df td
           SET df = td.df - sub.c
          FROM (
                SELECT term, count(*) AS c
                  FROM rag.chunk_terms
                 WHERE chunk_id = ANY($1::bigint[])
                 GROUP BY term
               ) sub
         WHERE td.term = sub.term
        """,
        chunk_ids,
    )


async def _index_chunk_terms(conn: asyncpg.Connection, chunk_ids: list[int], chunks: list[Chunk]) -> None:
    """把每块的词条（正文 + source 元数据）写入倒排索引并累加 df。

    tf 必须是**真实词频**：先在保留重复的 token 流上 Counter，再去重
    生成写入词表。早期版先调用 `_extract_terms()`（已去重）再 Counter，
    导致重复词永远只记 1，BM25 的 tf 饱和实际失效（见 test_入库tf写真实词频）。
    """
    rows: list[tuple[int, str, int]] = []
    for cid, chunk in zip(chunk_ids, chunks, strict=True):
        # source 也进索引：财务块的正文只有指标、公司名只在 source 里
        # （旧 ILIKE 路同时查 text/source，这一条是它的等价物）
        merged: dict[str, int] = {}
        for term, tf in _term_frequencies(chunk.text):
            merged[term] = merged.get(term, 0) + tf
        for term, tf in _term_frequencies(chunk.source):
            merged[term] = merged.get(term, 0) + tf
        for term, tf in merged.items():
            rows.append((cid, term, tf))
    if not rows:
        return
    await conn.copy_records_to_table(
        "chunk_terms", schema_name="rag", columns=("chunk_id", "term", "tf"), records=rows,
    )
    await conn.execute(
        """
        INSERT INTO rag.term_df (term, df)
        SELECT term, count(*) FROM rag.chunk_terms
         WHERE chunk_id = ANY($1::bigint[])
         GROUP BY term
        ON CONFLICT (term) DO UPDATE SET df = rag.term_df.df + EXCLUDED.df
        """,
        chunk_ids,
    )


async def _refresh_corpus_stats(conn) -> None:
    await conn.execute(
        """
        INSERT INTO rag.corpus_stats (id, n_chunks, avg_len)
        SELECT 1, count(*), coalesce(avg(char_len), 0) FROM rag.chunks
        ON CONFLICT (id) DO UPDATE
           SET n_chunks = EXCLUDED.n_chunks, avg_len = EXCLUDED.avg_len
        """
    )


async def reset_lexical_index() -> None:
    """清空词法索引（评测/测试 TRUNCATE 文档后必须调用，否则 df 是脏的）。"""
    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(1734439527, 1)")
        await conn.execute("TRUNCATE rag.chunk_terms")
        await conn.execute("TRUNCATE rag.chunk_sparse_terms")
        await conn.execute("TRUNCATE rag.term_df")
        await conn.execute("TRUNCATE rag.corpus_stats")
        await conn.execute(
            "INSERT INTO rag.corpus_stats (id, n_chunks, avg_len) VALUES (1, 0, 0)"
        )
    invalidate_company_cache()


def invalidate_company_cache() -> None:
    """文档集合变化后清公司名缓存（评测重灌/测试隔离）。"""
    global _company_cache, _company_cache_at
    _company_cache = None
    _company_cache_at = 0.0



# Both recall channels and the legacy lexical fallback share the same SQL boundary.
_SEARCH_FIELDS = """
    c.source, c.section_path, c.chunk_index, c.kind, c.text, c.company_id,
    c.report_year, c.location, d.disclosure_doc_id AS document_id,
    (d.meta->'external_text_review' = 'true'::jsonb) AS external_text_review,
    d.default_scope AS scope, (d.document_type = 'correction') AS is_restated,
    COALESCE(e.canonical_name,d.meta->>'short') AS company,
    COALESCE(NULLIF(d.meta->>'filing_date','')::date,c.filing_date,d.filing_date,d.report_date) AS filing_date
"""
_SEARCH_JOINS = """
    JOIN rag.documents d ON d.source=c.source
    LEFT JOIN rag.entities e ON e.company_id=d.company_id
"""


def _build_search_filters(
    *,
    selected: list[str] | None,
    as_of_date: date | None,
    document_id: str | None,
    company: str | None,
    years: list[int] | None,
    start_idx: int,
    prose_only: bool = False,
) -> tuple[str, list[Any]]:
    """Build dynamic WHERE clauses for active filters only.

    Omitting inactive ($N IS NULL OR ...) predicates prevents PostgreSQL's
    6th-execution generic prepared plan from misestimating selectivity.
    """
    clauses: list[str] = []
    params: list[Any] = []
    idx = start_idx
    if prose_only:
        clauses.append("c.kind NOT IN ('table', 'raw_table')")
    if selected:
        clauses.append(f"d.industry = ANY(${idx}::text[])")
        params.append(selected)
        idx += 1
    if as_of_date is not None:
        clauses.append(
            f"(COALESCE(NULLIF(d.meta->>'filing_date','')::date,d.filing_date,d.report_date) <= ${idx}::date"
            f" AND COALESCE(NULLIF(d.meta->>'filing_date','')::date,c.filing_date,d.filing_date,d.report_date) <= ${idx}::date)"
        )
        clauses.append(
            f"(d.disclosure_doc_id IS NULL OR (d.filing_date <= ${idx}::date AND c.filing_date <= ${idx}::date))"
        )
        params.append(as_of_date)
        idx += 1
    if document_id is not None:
        clauses.append(f"c.document_id = ${idx}::text")
        params.append(document_id)
        idx += 1
    if company is not None:
        clauses.append(f"(c.company_id = d.company_id AND e.canonical_name = ${idx}::text)")
        params.append(company)
        idx += 1
    if years:
        clauses.append(f"c.report_year = ANY(${idx}::int[])")
        params.append(years)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


def _search_hits(rows: list[asyncpg.Record]) -> list[dict]:
    hits = []
    for row in rows:
        item = dict(row)
        item.pop("embedding", None)
        if item.get("filing_date"):
            item["filing_date"] = item["filing_date"].isoformat()
        if item.get("location"):
            item["location"] = json.loads(item["location"])
        if item.get("report_year") and not item.get("period"):
            item["period"] = f"{item['report_year']}年"
        loc = item.get("location")
        if isinstance(loc, dict):
            if loc.get("locations"):
                item["locations"] = loc["locations"]
            if loc.get("fiscal_year_label"):
                item["fiscal_year_label"] = loc["fiscal_year_label"]
            if loc.get("period") and not item.get("period"):
                item["period"] = str(loc["period"])
            if loc.get("scope") and not item.get("scope"):
                item["scope"] = str(loc["scope"])
            if "is_restated" in loc:
                item["is_restated"] = bool(loc["is_restated"])
            if "is_forecast" in loc:
                item["is_forecast"] = bool(loc["is_forecast"])
        if doc_id := item.get("document_id"):
            item["original_url"] = f"/documents/{doc_id}/original"
        hits.append(item)
    return hits


async def vector_search(
    query_vec: np.ndarray, top_k: int, industry: str | None = None, *,
    as_of_date: date | None = None, industries: list[str] | None = None,
    document_id: str | None = None, company: str | None = None, years: list[int] | None = None,
    prose_only: bool = False,
) -> list[dict]:
    selected = industries or ([industry] if industry else None)
    where_sql, filter_params = _build_search_filters(
        selected=selected, as_of_date=as_of_date, document_id=document_id,
        company=company, years=years or None, prose_only=prose_only, start_idx=3,
    )
    # Materialize selective cohorts first. HNSW post-filtering can return zero rows for
    # a small issuer, even when that issuer has an entire report in the index.
    if where_sql:
        sql = f"""
            WITH candidates AS MATERIALIZED (
                SELECT {_SEARCH_FIELDS}, c.embedding
                FROM rag.chunks c {_SEARCH_JOINS} {where_sql}
            )
            SELECT *, 1 - (embedding <=> $1::vector) AS score FROM candidates
            ORDER BY embedding <=> $1::vector LIMIT $2
        """
    else:
        sql = f"""
            SELECT {_SEARCH_FIELDS}, 1 - (c.embedding <=> $1::vector) AS score
            FROM rag.chunks c {_SEARCH_JOINS}
            ORDER BY c.embedding <=> $1::vector LIMIT $2
        """
    async with get_pool().acquire() as conn, conn.transaction():
        await conn.execute(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH}")
        rows = await conn.fetch(sql, _vec_literal(query_vec), top_k, *filter_params)
    return _search_hits(rows)


async def sparse_search(
    query_weights: dict[int, float], top_k: int, industry: str | None = None,
    *, as_of_date: date | None = None, industries: list[str] | None = None,
    document_id: str | None = None, company: str | None = None, years: list[int] | None = None,
    prose_only: bool = False,
) -> list[dict]:
    if not query_weights or top_k <= 0:
        return []
    where_sql, params = _build_search_filters(
        selected=industries or ([industry] if industry else None), as_of_date=as_of_date,
        document_id=document_id, company=company, years=years, prose_only=prose_only, start_idx=4,
    )
    candidates = ""
    query = "unnest($1::int[], $2::real[]) AS q(token_id, weight)"
    postings = f"{query} JOIN rag.chunk_sparse_terms st ON st.token_id=q.token_id"
    if where_sql:
        candidates = f"""candidates AS MATERIALIZED (
            SELECT c.id FROM rag.chunks c {_SEARCH_JOINS} {where_sql}
        ),"""
        postings = f"""candidates ca JOIN rag.chunk_sparse_terms st ON st.chunk_id=ca.id
                       JOIN {query} ON q.token_id=st.token_id"""
    rows = await get_pool().fetch(
        f"""WITH {candidates} scored AS (
                SELECT st.chunk_id, SUM(q.weight * st.weight) AS score
                FROM {postings} GROUP BY st.chunk_id
                ORDER BY score DESC, st.chunk_id LIMIT $3
            )
            SELECT {_SEARCH_FIELDS}, s.score
            FROM scored s JOIN rag.chunks c ON c.id=s.chunk_id {_SEARCH_JOINS}
            ORDER BY s.score DESC, s.chunk_id""",
        list(query_weights), list(query_weights.values()), top_k, *params,
    )
    return _search_hits(rows)


async def keyword_search(
    query: str, top_k: int, industry: str | None = None, weights: dict[str, float] | None = None,
    *, as_of_date: date | None = None, industries: list[str] | None = None,
    document_id: str | None = None, company: str | None = None, years: list[int] | None = None,
    prose_only: bool = False,
) -> list[dict]:
    weighted = lexical_weights(query, await company_names(), weights)
    if not weighted:
        return []
    selected = industries or ([industry] if industry else None)
    where_sql, filter_params = _build_search_filters(
        selected=selected, as_of_date=as_of_date, document_id=document_id,
        company=company, years=years or None, prose_only=prose_only, start_idx=4,
    )
    terms = list(weighted)
    term_weights = list(weighted.values())
    async with get_pool().acquire() as conn:
        n = await conn.fetchval("SELECT n_chunks FROM rag.corpus_stats WHERE id = 1")
        if not n:
            # Legacy, unindexed corpora still obey every hard filter.
            sql = f"""
                SELECT {_SEARCH_FIELDS}, SUM(q.weight * length(q.term)) AS score
                FROM unnest($1::text[], $2::float8[]) AS q(term, weight)
                JOIN rag.chunks c ON c.text ILIKE '%'||q.term||'%' OR c.source ILIKE '%'||q.term||'%'
                {_SEARCH_JOINS} {where_sql}
                GROUP BY c.id, d.source, e.company_id
                ORDER BY score DESC LIMIT $3
            """
        elif where_sql:
            # Selective hard filters narrow chunks first, then join chunk_terms via PK (chunk_id, term).
            sql = f"""
                WITH candidates AS MATERIALIZED (
                    SELECT c.id, c.char_len
                    FROM rag.chunks c {_SEARCH_JOINS} {where_sql}
                ),
                scored AS (
                    SELECT c.id AS chunk_id,
                        SUM(q.weight * ln(1 + (st.n_chunks - td.df + 0.5) / (td.df + 0.5))
                            * (ct.tf * 2.2) / (ct.tf + 1.2 * (0.25 + 0.75 * c.char_len
                                                               / NULLIF(st.avg_len, 0)))) AS score
                    FROM candidates c
                    JOIN rag.chunk_terms ct ON ct.chunk_id = c.id
                    JOIN unnest($1::text[], $2::float8[]) AS q(term, weight) ON q.term = ct.term
                    JOIN rag.term_df td ON td.term = q.term
                    CROSS JOIN rag.corpus_stats st
                    GROUP BY c.id
                    ORDER BY score DESC LIMIT $3
                )
                SELECT {_SEARCH_FIELDS}, s.score
                FROM scored s
                JOIN rag.chunks c ON c.id = s.chunk_id
                {_SEARCH_JOINS}
                ORDER BY s.score DESC
            """
        else:
            # Unfiltered BM25: score narrow chunk_id using covering index (term, chunk_id) INCLUDE (tf)
            # and LIMIT top_k before fetching wide c.text / documents / entities rows.
            sql = f"""
                WITH scored AS (
                    SELECT ct.chunk_id,
                        SUM(q.weight * ln(1 + (st.n_chunks - td.df + 0.5) / (td.df + 0.5))
                            * (ct.tf * 2.2) / (ct.tf + 1.2 * (0.25 + 0.75 * c.char_len
                                                               / NULLIF(st.avg_len, 0)))) AS score
                    FROM unnest($1::text[], $2::float8[]) AS q(term, weight)
                    JOIN rag.term_df td ON td.term = q.term
                    JOIN rag.chunk_terms ct ON ct.term = q.term
                    JOIN rag.chunks c ON c.id = ct.chunk_id
                    CROSS JOIN rag.corpus_stats st
                    GROUP BY ct.chunk_id
                    ORDER BY score DESC LIMIT $3
                )
                SELECT {_SEARCH_FIELDS}, s.score
                FROM scored s
                JOIN rag.chunks c ON c.id = s.chunk_id
                {_SEARCH_JOINS}
                ORDER BY s.score DESC
            """
        rows = await conn.fetch(sql, terms, term_weights, top_k, *filter_params)
    return _search_hits(rows)


async def fetch_adjacent_chunks(source: str, indices: list[int]) -> dict[int, dict]:
    """Fetch sibling chunks by (source, chunk_index) to heal mid-sentence PDF splits."""
    wanted = sorted({int(i) for i in indices if i >= 0})
    if not wanted or _pool is None:
        return {}
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT chunk_index, text, kind
               FROM rag.chunks
               WHERE source = $1 AND chunk_index = ANY($2::int[])""",
            source, wanted,
        )
    return {
        int(r["chunk_index"]): {"text": r["text"], "kind": r["kind"]}
        for r in rows
    }


async def company_names() -> dict[str, str]:
    """全部已知公司名（source 形如 `{industry}-{idx:03d}-{company}-{year}`）。

    返回公司简称与 3 字缩写（FR-1：问题会用简称/缩写而非全名）。实体锚定
    （D13）靠"问题里出现哪个名字"给对应文档加权——易混公司共享前缀时，
    完整简称是最长匹配依据；缩写在简称里是前缀，最长匹配会优先选简称。
    60s TTL：一次评测上千次检索，公司集合在评测周期内不变。
    """
    global _company_cache, _company_cache_at
    import time as _time

    now = _time.monotonic()
    if _company_cache is not None and now - _company_cache_at < 60.0:
        return dict(_company_cache)
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT d.source, d.meta, e.canonical_name, e.aliases
               FROM rag.documents d LEFT JOIN rag.entities e ON d.company_id=e.company_id"""
        )
    _company_cache = company_aliases(rows)
    _company_cache_at = now
    return dict(_company_cache)


def company_aliases(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Keep unambiguous alias → canonical short names, including legacy source IDs."""
    names: dict[str, set[str]] = {}
    for row in rows:
        parts = row["source"].split("-")
        meta = row["meta"] or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except json.JSONDecodeError:
                meta = {}
        if not isinstance(meta, dict):
            meta = {}
        short = row.get("canonical_name") or meta.get("short") or meta.get("company") or (
            parts[2] if len(parts) >= 3 else ""
        )
        aliases = row.get("aliases") or meta.get("aliases", [])
        if isinstance(aliases, str):
            aliases = json.loads(aliases)
        if short:
            for alias in (short, meta.get("abbr"), meta.get("code"), *aliases):
                # A synthetic legal name already contains the short name verbatim.
                if alias and not (alias == meta.get("full") and short in alias and short != alias):
                    names.setdefault(str(alias), set()).add(short)
    folded: dict[str, set[str]] = {}
    for name, values in names.items():
        folded.setdefault(name.casefold(), set()).update(values)
    return {key: next(iter(values)) for key, values in names.items() if len(folded[key.casefold()]) == 1}


async def corpus_stats() -> tuple[int, float]:
    """(N, 平均块长) —— 入库时维护在 corpus_stats 单行表，查询期零 count(*)。"""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT n_chunks, avg_len FROM rag.corpus_stats WHERE id = 1"
        )
    if not row:
        return 0, 0.0
    return int(row["n_chunks"]), float(row["avg_len"] or 0.0)


async def term_df(terms: list[str]) -> dict[str, int]:
    """一批词各自的文档频率（df）——从入库时维护的 term_df 表查（FR-4）。

    旧实现在查询时对 chunks 全表做 12 路 ILIKE + 逐列聚合，是关键词路最贵的
    一步；现在退化成一次主键/索引查询。索引未建立（旧库未重灌）时兜底到
    旧算法，保证升级期数值不突变。
    """
    terms = list(dict.fromkeys(terms))
    if not terms:
        return {}
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT term, df FROM rag.term_df WHERE term = ANY($1::text[])", terms
        )
        counts = dict.fromkeys(terms, 0)
        for row in rows:
            counts[row["term"]] = int(row["df"])
        if not any(counts.values()):
            n_chunks = await conn.fetchval("SELECT count(*) FROM rag.chunks")
            if n_chunks:
                return await _term_df_legacy(conn, terms)
    return counts


async def _term_df_legacy(conn, terms: list[str]) -> dict[str, int]:
    """旧的全表 df 计算（仅索引未建立时兜底）。"""
    clauses = " OR ".join(
        "text ILIKE '%'||$" + str(i + 1) + "||'%'"
        " OR source ILIKE '%'||$" + str(i + 1) + "||'%'"
        for i in range(len(terms))
    )
    selects = ", ".join(
        "((text ILIKE '%'||$" + str(i + 1) + "||'%')::int"
        " + (source ILIKE '%'||$" + str(i + 1) + "||'%')::int > 0)::int AS hit_" + str(i)
        for i in range(len(terms))
    )
    rows = await conn.fetch(f"SELECT {selects} FROM rag.chunks WHERE {clauses}", *terms)
    counts = dict.fromkeys(terms, 0)
    for row in rows:
        for i, t in enumerate(terms):
            counts[t] += row["hit_" + str(i)]
    return counts


def idf_weights(terms: list[str], df: dict[str, int], n_docs: int) -> dict[str, float]:
    """BM25 风格 IDF：词越稀有权重越高，且保证为正。

    n_docs 为 0（空库）时全部等权——空库没什么可加权的。
    """
    import math

    if n_docs <= 0:
        return dict.fromkeys(terms, 1.0)
    out: dict[str, float] = {}
    for t in terms:
        d = df.get(t, 0)
        out[t] = math.log((n_docs - d + 0.5) / (d + 0.5) + 1.0)
    return out


# 金融指标词典：查询命中指标时，含该指标短语的块加权——问"归母净利润"
# 时该把写净利润的财务块排前，而不是只写营业收入的概况块
# （评测实测：无此加权时 answer_accuracy 卡在 70%，根因是概况块霸榜）
FINANCIAL_METRICS = (
    "营业收入",
    "归母净利润",
    "净利润",
    "毛利率",
    "研发费用率",
    "研发费用",
    "经营性现金流",
    "现金流",
    "资产负债率",
    "每股收益",
)

METRIC_BOOST = 4.0


def boost_metric_terms(question: str, weights: dict[str, float]) -> dict[str, float]:
    """查询命中金融指标时，把属于该指标的检索词权重乘以 METRIC_BOOST。

    指标词是查询的"意图核心"：公司名只定位文档，指标才定位到回答问题的
    那个块。纯 IDF 分不开两者（公司名在一篇里也只出现一次，df 同样低），
    所以用领域词典显式表达这个先验。
    """
    hit_metrics = [m for m in FINANCIAL_METRICS if m in question]
    if not hit_metrics:
        return weights
    out = dict(weights)
    for term, w in list(out.items()):
        if any(term in m for m in hit_metrics):
            out[term] = w * METRIC_BOOST
    return out


def _tokenize_terms(text: str) -> list[str]:
    """把文本切成检索 token，**保留重复**，供入库统计真实 tf。

    与 `_extract_terms()` 的切分规则一致（中文整串+二元组、英文数字整串），
    但这里不做去重/截断——去重会丢掉词频，必须在 Counter 之后再做。
    查询侧用 `_extract_terms()` 去停用词和重复词。
    """
    terms: list[str] = []
    for run in re.findall(r"[一-龥]+|[A-Za-z0-9]+", text.lower()):
        if re.fullmatch(r"[A-Za-z0-9]+", run):
            if len(run) >= 2:
                terms.append(run)
            continue
        if len(run) <= 8:
            terms.append(run)
            if len(run) >= 2:
                terms.extend(run[i : i + 2] for i in range(len(run) - 1))
        else:
            terms.extend(run[i : i + 2] for i in range(len(run) - 1))
    return terms


def _term_frequencies(text: str, limit: int | None = None) -> list[tuple[str, int]]:
    return list(Counter(_tokenize_terms(text)).items())[:limit]


_STOP_WORDS = frozenset(["请问", "请帮", "帮我", "一下", "查阅", "核实", "研报", "报告", "公司", "这家", "披露", "多少", "是多", "分别", "别是", "的", "是", "的公"])


def _extract_terms(query: str, limit: int | None = None) -> list[str]:
    seen = dict.fromkeys(t for t in _tokenize_terms(query) if t not in _STOP_WORDS)
    return list(seen)[:limit]


def lexical_weights(query: str, aliases: dict[str, str], weights: dict[str, float] | None = None,
                    *, limit: int | None = None) -> dict[str, float]:
    """Use the same lexical expansion and priorities in PostgreSQL and offline evaluation."""
    from app.rag.metric_lexicon import METRIC_GROUPS, expand_metric_terms

    terms = _extract_terms(query, limit)
    weights = weights or boost_metric_terms(query, dict.fromkeys(terms, 1.0))
    companies = dict.fromkeys(short.lower() for alias, short in aliases.items()
                              if alias.lower() in query.lower())
    metrics = set()
    for canonical, synonyms in METRIC_GROUPS.items():
        if any(s in query for s in (canonical, *synonyms)):
            for name in (canonical, *synonyms):
                metrics.update(_extract_terms(name))
    if any(k in query for k in ("占比", "比重", "份额", "比例", "百分比", "百分之几", "贡献")):
        metrics.update(_extract_terms("占比 比重 比例 百分比 百分之几 分业务 业务 板块 收入"))
    for extra in expand_metric_terms(query):
        metrics.update(_extract_terms(extra))
    years = [t for t in terms if re.fullmatch(r"(?:19|20)\d{2}", t)]
    ordered = dict.fromkeys([*companies, *sorted(metrics), *years, *terms])
    result = {}
    for term in ordered:
        boost = 6 if term in companies else 3 if term in metrics or term in years else 1
        # The caller already boosts metric terms. Stacking both boosts makes a short
        # unrelated company's chunk outrank the explicitly requested company.
        result[term] = max(float(weights.get(term, 1.0)), float(boost))
    return result


async def get_index_status() -> dict:
    from app.rag.documents.catalog import PARSER_VERSION

    settings = get_settings()
    async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read"):
        db_dim = await _db_dimension(conn)
        meta = await conn.fetchrow("SELECT * FROM rag.index_meta WHERE id=1") or {}
        counts = await conn.fetchrow(
            """SELECT (SELECT count(*) FROM rag.documents) AS total_documents,
                count(*) AS disclosure_documents,
                count(*) FILTER (WHERE parser_version < $1) AS outdated_parser_docs,
                (SELECT count(*) FROM rag.chunks) AS total_chunks,
                (SELECT count(DISTINCT chunk_id) FROM rag.chunk_terms) AS bm25_chunks,
                (SELECT count(DISTINCT chunk_id) FROM rag.chunk_sparse_terms) AS sparse_chunks
               FROM rag.disclosure_documents""", PARSER_VERSION,
        )
    reasons = []
    backend, model, dim = _index_identity()
    if db_dim != dim:
        reasons.append("数据库向量维度与配置不一致")
    if counts["total_chunks"]:
        if (meta.get("embedding_backend"), meta.get("embedding_model"),
                meta.get("embedding_dim")) != (backend, model, dim):
            reasons.append("向量模型元数据缺失或与当前配置不一致")
        if counts["bm25_chunks"] != counts["total_chunks"]:
            reasons.append("BM25 未覆盖全部块")
        if settings.lexical_mode == "bge_m3_sparse":
            if meta.get("sparse_model") != model:
                reasons.append("稀疏索引模型与配置不一致")
            if counts["sparse_chunks"] != counts["total_chunks"]:
                reasons.append("稀疏索引未覆盖全部块")
    return {
        "embedding_mode": settings.embedding_mode, "embedding_backend": settings.embedding_backend,
        "embedding_model": settings.embedding_model, "embedding_dim": dim,
        "db_embedding_dim": db_dim, "indexed_embedding_backend": meta.get("embedding_backend", ""),
        "indexed_embedding_model": meta.get("embedding_model", ""),
        "indexed_sparse_model": meta.get("sparse_model", ""), "lexical_mode": settings.lexical_mode,
        "rerank_model": settings.rerank_model, "parser_version": PARSER_VERSION, **counts,
        "index_consistent": not reasons, "inconsistency_reasons": reasons,
        "active_reindex_job_id": None,
    }


async def reindex_embeddings(
    *, batch_size: int = 64, sparse_only: bool = False, document_id: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    """Rebuild from stored text via shadow staging so reads stay unblocked during encoding.

    Stage 1 encodes all chunks outside any write lock into session-local pg_temp tables;
    Stage 2 swaps DDL, vectors, sparse postings, and index_meta atomically in one short
    transaction, preserving full rollback on any failure.
    """
    if batch_size < 1:
        raise ValueError("batch_size 必须为正数")
    embedder = await asyncio.to_thread(get_embedder)
    if sparse_only and not embedder.supports_sparse:
        raise ValueError("当前模型不支持稀疏索引")
    identity = _index_identity()
    if (embedder.backend, embedder.model_name, embedder.dim) != identity:
        raise ValueError("模型实例与当前配置不一致")
    dim = embedder.dim
    partial = sparse_only or document_id is not None

    async def _stage_batch(conn: asyncpg.Connection, rows: list[asyncpg.Record]) -> None:
        ids = [r["id"] for r in rows]
        encoded = await asyncio.to_thread(embedder.encode, [r["text"] for r in rows])
        if encoded.sparse is None and embedder.supports_sparse:
            raise ValueError("模型缺少稀疏权重")
        if not sparse_only:
            await conn.copy_records_to_table(
                "_reindex_vecs", columns=("id", "vec"),
                records=((cid, _vec_literal(vec))
                         for cid, vec in zip(ids, encoded.dense, strict=True)),
            )
        if encoded.sparse is not None:
            await conn.copy_records_to_table(
                "_reindex_sparse", columns=("chunk_id", "token_id", "weight"),
                records=((cid, token, weight)
                         for cid, row in zip(ids, encoded.sparse, strict=True)
                         for token, weight in row.items() if weight > 0),
            )

    async with get_pool().acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock($1, $2)", *INDEX_MIGRATION_LOCK)
        try:
            old_dim = await _db_dimension(conn)
            current = await _indexed_identity(conn)
            if partial and (old_dim != dim or (current and current != identity)):
                raise ValueError("更换向量模型或维度必须全量重建")
            total = await conn.fetchval(
                "SELECT count(*) FROM rag.chunks WHERE $1::text IS NULL OR document_id=$1",
                document_id,
            )
            if document_id is not None and not total:
                raise ValueError("指定文档没有可重建的块")
            await conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _reindex_vecs (id BIGINT PRIMARY KEY, vec TEXT);"
                "CREATE TEMP TABLE IF NOT EXISTS _reindex_sparse "
                "(chunk_id BIGINT NOT NULL, token_id INTEGER NOT NULL, weight REAL NOT NULL);"
                "TRUNCATE _reindex_vecs, _reindex_sparse;"
            )
            processed = cursor = 0
            if on_progress:
                on_progress(0, total)
            while True:
                rows = await conn.fetch(
                    """SELECT id, text FROM rag.chunks WHERE id > $1
                       AND ($2::text IS NULL OR document_id=$2) ORDER BY id LIMIT $3""",
                    cursor, document_id, batch_size,
                )
                if not rows:
                    break
                await _stage_batch(conn, rows)
                processed += len(rows)
                cursor = rows[-1]["id"]
                if on_progress:
                    on_progress(processed, max(total, processed))

            async with conn.transaction():
                # Short atomic swap: serialize with live writes only during metadata/DDL commit.
                await lock_chunk_writes(conn)
                old_dim = await _db_dimension(conn)
                current = await _indexed_identity(conn)
                if partial and (old_dim != dim or (current and current != identity)):
                    raise ValueError("更换向量模型或维度必须全量重建")
                delta = await conn.fetch(
                    """SELECT id, text FROM rag.chunks WHERE id > $1
                       AND ($2::text IS NULL OR document_id=$2) ORDER BY id""",
                    cursor, document_id,
                )
                if delta:
                    await _stage_batch(conn, delta)
                    processed += len(delta)
                    total = max(total, processed)
                if not partial:
                    await conn.execute("DROP INDEX IF EXISTS rag.chunks_embedding_hnsw")
                    if old_dim != dim:
                        await conn.execute(
                            "ALTER TABLE rag.chunks ALTER COLUMN embedding "
                            f"TYPE vector({dim}) USING NULL"
                        )
                if not sparse_only:
                    await conn.execute(
                        "UPDATE rag.chunks c SET embedding=s.vec::vector "
                        "FROM _reindex_vecs s WHERE c.id=s.id"
                    )
                if document_id is None:
                    await conn.execute("TRUNCATE rag.chunk_sparse_terms")
                else:
                    await conn.execute(
                        "DELETE FROM rag.chunk_sparse_terms st USING rag.chunks c "
                        "WHERE st.chunk_id=c.id AND c.document_id=$1", document_id,
                    )
                await conn.execute(
                    "INSERT INTO rag.chunk_sparse_terms (chunk_id, token_id, weight) "
                    "SELECT s.chunk_id, s.token_id, s.weight FROM _reindex_sparse s "
                    "JOIN rag.chunks c ON c.id=s.chunk_id"
                )
                if not partial:
                    await _ensure_hnsw_opclass(conn)
                await conn.execute("ANALYZE rag.chunks; ANALYZE rag.chunk_sparse_terms")
                await _set_index_meta(
                    conn, embedder.supports_sparse, known_dense=not partial or current is not None,
                )
            if not partial and old_dim != dim and _pool is not None:
                # Refresh pooled connections so cached prepared statements do not fail
                # with InvalidCachedStatementError after ALTER COLUMN embedding TYPE.
                await _pool.expire_connections()
        finally:
            await conn.execute(
                "DROP TABLE IF EXISTS _reindex_vecs; DROP TABLE IF EXISTS _reindex_sparse"
            )
            await conn.execute("SELECT pg_advisory_unlock($1, $2)", *INDEX_MIGRATION_LOCK)
    return {"processed": processed, "total": total, "sparse_only": sparse_only,
            "document_id": document_id}
