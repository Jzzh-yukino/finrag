"""Run the holdout_v2 pgvector comparison in the disposable audit database only."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import numpy as np

from app.core.config import get_settings
from app.eval.holdout import HOLDOUT_V2_CORPUS_SEED, build_holdout_v2
from app.rag.corpus import build_corpus
from app.rag.store import _vec_literal
from evaluation.harness import InMemoryFinRAGStore, OfflineLocalEmbedder
from evaluation.metrics import latency_summary, retrieval_metrics

RESULTS = Path(__file__).parent / "results"
DATABASE = "finrag_hnsw_exp"
TOP_K = 8  # MRR uses the same eight retrieved chunks as run_experiments.
SEARCH = """
    SELECT id, source, text, 1 - (embedding <=> $1::vector) AS score
    FROM hnsw_audit.{table} ORDER BY embedding <=> $1::vector LIMIT {k}
"""


def _prepare() -> tuple[dict, list, list, list]:
    reports = build_corpus(
        n_companies=200, years=(2021, 2022, 2023, 2024, 2025), seed=HOLDOUT_V2_CORPUS_SEED,
    )
    questions = [q for q in build_holdout_v2(reports) if q.expected == "answer"]
    cache = RESULTS / "hv2_bge_small_zh_chunks.npy"
    vectors = np.load(cache, allow_pickle=False)
    store = InMemoryFinRAGStore()
    store.ingest_reports(reports, precomputed_vectors=vectors)
    if (len(reports), len(store.chunks), len(questions), vectors.shape) != (1000, 8000, 160, (8000, 512)):
        raise ValueError("Unexpected holdout corpus, query count or embedding shape")
    embedder = OfflineLocalEmbedder()
    checks = [0, 511, 3999, 7999]
    samples = embedder.embed([store.chunks[i]["text"] for i in checks])
    agreement = (samples * vectors[checks]).sum(axis=1)
    if not np.isfinite(vectors).all() or not np.all(agreement > 0.99):
        raise ValueError(f"Cache order/model mismatch at {checks}: {agreement}")
    queries, elapsed = [], []
    for q in questions:
        start = time.perf_counter()
        vector = embedder.embed([q.question])[0]
        elapsed.append((time.perf_counter() - start) * 1000)
        queries.append(_vec_literal(vector))
    records = [
        (i, chunk["source"], chunk["text"], _vec_literal(vectors[i]))
        for i, chunk in enumerate(store.chunks)
    ]
    info = {
        "corpus_seed": HOLDOUT_V2_CORPUS_SEED, "reports": len(reports), "chunks": len(records),
        "questions": len(queries), "embedding_model": embedder.model_name, "dim": vectors.shape[1],
        "vector_cache": cache.name, "sha256": hashlib.sha256(cache.read_bytes()).hexdigest(),
        "sample_cosines": dict(zip(map(str, checks), agreement.tolist(), strict=True)),
        "embed_latency_ms": latency_summary(elapsed), "top_k": TOP_K,
        "sql": SEARCH.strip(), "index_opclass": "vector_cosine_ops",
    }
    return info, records, questions, queries


async def _plan(conn: asyncpg.Connection, sql: str, value: str) -> list[dict]:
    root = json.loads(await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql, value))[0]["Plan"]
    nodes = [root]
    for node in nodes:
        nodes.extend(node.get("Plans", []))
    fields = ("Node Type", "Relation Name", "Index Name", "Plan Rows", "Total Cost")
    return [{k: node[k] for k in fields if k in node} for node in nodes]


async def _measure(
    conn: asyncpg.Connection, table: str, ef: int | None, questions: list, queries: list,
) -> tuple[dict, list[list[int]], list[dict], list[float]]:
    sql = SEARCH.format(table=table, k=TOP_K)
    await conn.execute("SET LOCAL enable_seqscan = on")
    if ef is None:
        await conn.execute("SET LOCAL enable_indexscan = off; SET LOCAL enable_bitmapscan = off")
    else:
        await conn.execute("SET LOCAL enable_indexscan = on; SET LOCAL enable_bitmapscan = on")
        await conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")
        if int(await conn.fetchval("SHOW hnsw.ef_search")) != ef:
            raise RuntimeError("Incorrect ef_search")
    natural = await _plan(conn, sql, queries[0])
    if ef is not None:
        # On 8k rows a large ef_search can otherwise silently benchmark an exact scan.
        await conn.execute("SET LOCAL enable_seqscan = off")
    plan = await _plan(conn, sql, queries[0])
    if ef is None:
        if "Seq Scan" not in str(plan) or "Index Scan" in str(plan):
            raise RuntimeError(plan)
    elif f"{table}_hnsw" not in str(plan) or "Index Scan" not in str(plan):
        raise RuntimeError(plan)
    for value in queries[:5]:
        await conn.fetch(sql, value)
    rows, ids, elapsed = [], [], []
    for q, value in zip(questions, queries, strict=True):
        start = time.perf_counter()
        hits = await conn.fetch(sql, value)
        elapsed.append((time.perf_counter() - start) * 1000)
        ids.append([hit["id"] for hit in hits])
        rows.append({
            "qid": q.qid, "retrieved_sources": [hit["source"] for hit in hits],
            "retrieved_texts": [hit["text"] for hit in hits],
            "gold_sources": [q.source], "gold_evidence_terms": list(q.evidence_terms),
        })
    metrics = retrieval_metrics(rows, ks=(5,))
    stats = {
        "ef_search": ef, "plan": plan, "planner_before_seqscan_override": natural,
        "metrics": metrics, "latency_ms": latency_summary(elapsed),
        "source_misses": [r["qid"] for r in rows if r["gold_sources"][0] not in r["retrieved_sources"][:5]],
    }
    print(table, ef, metrics, stats["latency_ms"], flush=True)
    return stats, ids, rows, elapsed


async def _build(conn: asyncpg.Connection, table: str, records: list, m: int, ef: int) -> dict:
    start = time.perf_counter()
    await conn.execute(f"""
        CREATE TABLE hnsw_audit.{table} (
            id int PRIMARY KEY, source text NOT NULL, text text NOT NULL, embedding vector(512) NOT NULL
        )
    """)
    index = (
        f"CREATE INDEX {table}_hnsw ON hnsw_audit.{table} "
        f"USING hnsw (embedding vector_cosine_ops) WITH (m={m}, ef_construction={ef})"
    )
    if table in {"incremental", "incremental_high"}:
        await conn.execute(index)
        await conn.executemany(
            f"INSERT INTO hnsw_audit.{table} VALUES ($1, $2, $3, $4::vector)", records,
        )
    else:
        await conn.execute(
            "INSERT INTO hnsw_audit.bulk SELECT * FROM hnsw_audit.incremental ORDER BY id"
        )
        await conn.execute(index)
    await conn.execute(f"ANALYZE hnsw_audit.{table}")
    size = await conn.fetchval(f"SELECT pg_relation_size('hnsw_audit.{table}_hnsw')")
    return {
        "m": m, "ef_construction": ef, "index_bytes": size,
        "load_and_index_s": round(time.perf_counter() - start, 3),
    }


async def _trial(
    conn: asyncpg.Connection, records: list, questions: list, queries: list,
    all_rows: dict, timings: dict,
) -> dict:
    # A new graph for each trial. No schema, data or session settings survive the rollback.
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute("CREATE SCHEMA hnsw_audit")
        await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        runs, indexes = {}, {}
        # Include a higher-quality incremental control to isolate loading order.
        for table, m, ef in (("incremental", 16, 64), ("bulk", 24, 128),
                             ("incremental_high", 24, 128)):
            indexes[table] = await _build(conn, table, records, m, ef)
            searches = (None, 40, 100, 200) if table == "incremental" else (40, 100, 200)
            for search in searches:
                key = "exact" if search is None else f"{table}_{search}"
                stats, ids, rows, elapsed = await _measure(conn, table, search, questions, queries)
                if search is None:
                    exact = ids
                shared = sum(len(set(a[:5]) & set(b[:5])) for a, b in zip(exact, ids, strict=True))
                stats["exact_chunk_overlap@5"] = shared / (5 * len(questions))
                runs[key] = stats
                all_rows[key].extend(rows)
                timings[key].extend(elapsed)
        return {"indexes": indexes, "runs": runs}
    finally:
        await tx.rollback()


async def main() -> None:
    settings = get_settings()
    target = urlsplit(settings.pg_dsn)
    if (target.hostname, target.port, target.path, target.query) != ("127.0.0.1", 5433, "/" + DATABASE, ""):
        raise ValueError("Audit requires the designated disposable database on 127.0.0.1:5433")
    if (settings.embedding_mode, settings.llm_mode, os.getenv("HF_HUB_OFFLINE")) != ("local", "mock", "1"):
        raise ValueError("Use local embeddings, mock LLM and HF_HUB_OFFLINE=1")
    report, records, questions, queries = _prepare()
    conn = await asyncpg.connect(settings.pg_dsn, statement_cache_size=0)
    try:
        if await conn.fetchval("SELECT current_database()") != DATABASE:
            raise ValueError("Unexpected database")
        report["postgres"] = await conn.fetchval("SHOW server_version")
        report["pgvector"] = await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname='vector'")
        all_rows, timings = defaultdict(list), defaultdict(list)
        builds = [await _trial(conn, records, questions, queries, all_rows, timings) for _ in range(3)]
    finally:
        await conn.close()
    # Pool the 160 observations per build. Recall and evidence counts avoid rounding ambiguity.
    report["builds"] = builds
    report["runs"] = {}
    for name, rows in all_rows.items():
        metrics = retrieval_metrics(rows, ks=(5,))
        trials = [build["runs"][name] for build in builds]
        hits = [len(queries) - len(trial["source_misses"]) for trial in trials]
        report["runs"][name] = {
            "metrics": metrics, "latency_ms": latency_summary(timings[name]),
            "source_hits_per_build@5": hits,
            "evidence_hits_per_build@5": [
                round(t["metrics"]["evidence_hit@5"] * len(queries)) for t in trials
            ],
            "exact_chunk_overlap@5": sum(t["exact_chunk_overlap@5"] for t in trials) / len(builds),
        }
    (RESULTS / "hnsw_audit.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    asyncio.run(main())
