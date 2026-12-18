"""问答本地遥测。写入失败不影响问答，读取错误由 API 统一转换。"""

from __future__ import annotations

import asyncio
import json
from typing import NotRequired, TypedDict

from typing_extensions import Unpack

from app.core.config import get_settings
from app.core.logging import get_logger
from app.rag import store
from app.rag.llm import TokenUsage

log = get_logger("traces")

# GROUPING(route, refusal_reason) 中未参与分组的列对应位为 1。
_GROUP_TOTAL = 3
_GROUP_ROUTE = 1
_GROUP_REFUSAL = 2
_GROUP_FAILURE = 4
_GROUP_ATTRIBUTION = 5
_pending_tasks: set[asyncio.Task[None]] = set()


def trace_answer(
    final: dict,
    *,
    route: str | None = None,
    document_id: str | None = None,
) -> str:
    if (
        document_id
        or route == "disclosure"
        or final.get("disclosure_documents")
        or any("document_id" in chunk for chunk in final.get("retrieved") or [])
    ):
        return ""
    return final.get("answer", "")


def trace_route(final: dict, document_id: str | None = None) -> str:
    for step in final.get("trace") or []:
        if step.get("node") == "understand_query" and (step.get("detail") or {}).get("route"):
            return step["detail"]["route"]
    return "disclosure" if document_id else "retrieve"


class _QueryTrace(TypedDict):
    request_id: str
    session_id: str
    endpoint: str
    question: str
    final: dict
    route: str
    document_id: NotRequired[str | None]
    total_ms: float
    usage: TokenUsage


def schedule_query_trace(**trace: Unpack[_QueryTrace]) -> asyncio.Task[None]:
    """保留后台任务的强引用，问答响应无需等待数据库。"""
    task = asyncio.create_task(record_query_trace(**trace))
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
    return task


async def flush_query_traces(timeout_s: float = 1.0) -> None:
    """关闭连接池前等待当前事件循环的在途写入，超时后取消并回收。"""
    loop = asyncio.get_running_loop()
    tasks = [task for task in _pending_tasks if task.get_loop() is loop]
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout_s)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def estimate_cost_usd(usage: TokenUsage) -> float:
    settings = get_settings()
    if settings.llm_mode == "mock":
        return 0.0
    return (
        usage["prompt_tokens"] * settings.llm_prompt_usd_per_million
        + usage["completion_tokens"] * settings.llm_completion_usd_per_million
    ) / 1_000_000


async def record_query_trace(**trace: Unpack[_QueryTrace]) -> None:
    try:
        final = trace["final"]
        usage = trace["usage"]
        preview = trace_answer(final, route=trace["route"], document_id=trace.get("document_id"))
        spans = final.get("trace") or []
        details = {step["node"]: step.get("detail") or {} for step in spans}
        # 将连接池等待与 SQL 合在同一短预算内，数据库拥堵时放弃本条遥测。
        async with asyncio.timeout(0.25):
            await store.get_pool().execute(
                """
                INSERT INTO rag.query_traces (
                    request_id, session_id, endpoint, question, route, status,
                    refusal_reason, answer_preview, total_ms, prompt_tokens,
                    completion_tokens, total_tokens, llm_calls, review_revised,
                    context_truncated, citation_count, node_spans,
                    as_of_date, failure_class, re_retrieved, estimated_cost_usd
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17::jsonb,
                          $18,$19,$20,$21)
                """,
                trace["request_id"],
                trace["session_id"],
                trace["endpoint"],
                trace["question"],
                trace["route"],
                final.get("status", "failed"),
                final.get("refusal_reason") or "",
                preview[:240],
                trace["total_ms"],
                usage["prompt_tokens"],
                usage["completion_tokens"],
                usage["total_tokens"],
                usage["llm_calls"],
                bool(details.get("review_answer", {}).get("revised")),
                any((step.get("detail") or {}).get("context_truncated") for step in spans),
                len(final.get("retrieved") or []),
                json.dumps(spans, ensure_ascii=False),
                final.get("as_of_date"),
                final.get("failure_class"),
                bool(final.get("re_retrieve_count") or "re_retrieve" in details),
                estimate_cost_usd(usage),
            )
    except asyncio.CancelledError:
        return
    except Exception as exc:  # noqa: BLE001 - 遥测故障不能中断问答
        log.warning("traces.record_failed", extra={"context": {"error": type(exc).__name__}})


async def get_traces_summary(window_hours: int = 168) -> dict:
    """同一条 SQL 按全体、路由、拒答原因分组，保证读到同一快照。"""
    rows = await store.get_pool().fetch(
        """
        WITH requests AS (
            SELECT *, CASE
                WHEN refusal_reason='retrieval_empty' THEN 'recall_error'
                WHEN refusal_reason='verification_failed' THEN 'verification_failed'
                WHEN failure_class='evidence_gap' AND context_truncated THEN 'context_truncated'
                WHEN failure_class='evidence_gap' AND route='retrieve' THEN 'recall_error'
                ELSE failure_class
            END AS attribution
            FROM rag.query_traces
            WHERE $1::int = 0 OR created_at >= now() - make_interval(hours => $1)
        )
        SELECT CASE WHEN grouping(failure_class)=0 THEN 4 WHEN grouping(attribution)=0 THEN 5
                    ELSE grouping(route, refusal_reason) END AS grouping_id,
               route, refusal_reason, failure_class, attribution,
               count(*) AS n,
               count(*) FILTER (WHERE status='done') AS done,
               count(*) FILTER (WHERE status='insufficient') AS refused,
               count(*) FILTER (WHERE status IN ('timeout','failed')) AS errors,
               count(*) FILTER (WHERE review_revised) AS revised,
               count(*) FILTER (WHERE re_retrieved) AS re_retrieve_count,
               sum(estimated_cost_usd) AS cost,
               percentile_cont(0.99) WITHIN GROUP (ORDER BY total_ms) AS p99_ms,
               avg(total_ms) AS avg_ms,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY total_ms) AS p50_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) AS p95_ms,
               sum(prompt_tokens) AS prompts, sum(completion_tokens) AS completions,
               sum(total_tokens) AS tokens
        FROM requests
        GROUP BY GROUPING SETS ((), (route), (refusal_reason), (failure_class), (attribution))
        ORDER BY n DESC, route, refusal_reason, failure_class, attribution
        """,
        window_hours,
    )
    total = next(row for row in rows if row["grouping_id"] == _GROUP_TOTAL)
    reasons = sorted(
        (row for row in rows if row["grouping_id"] == _GROUP_REFUSAL and row["refused"]),
        key=lambda row: (-row["refused"], row["refusal_reason"]),
    )
    n = total["n"]
    count = total.get("re_retrieve_count", 0)
    cost = total.get("cost") or 0.0
    return {
        "window_hours": window_hours,
        "total_requests": n,
        "p99_ms": round(total.get("p99_ms") or 0.0, 1),
        "re_retrieve_count": count,
        "re_retrieve_rate": count / n if n else 0.0,
        "estimated_total_cost_usd": cost,
        "estimated_avg_cost_usd": cost / n if n else 0.0,
        "by_failure_class": [
            {"failure_class": row["failure_class"], "count": row["n"]}
            for row in rows if row["grouping_id"] == _GROUP_FAILURE and row["failure_class"]
        ],
        "by_attribution": [
            {"attribution": row["attribution"], "count": row["n"]}
            for row in rows if row["grouping_id"] == _GROUP_ATTRIBUTION and row["attribution"]
        ],
        "done_count": total["done"],
        "refused_count": total["refused"],
        "error_count": total["errors"],
        "refusal_rate": total["refused"] / n if n else 0.0,
        "review_revised_count": total["revised"],
        "review_revised_rate": total["revised"] / n if n else 0.0,
        "avg_ms": round(total["avg_ms"] or 0.0, 1),
        "p50_ms": round(total["p50_ms"] or 0.0, 1),
        "p95_ms": round(total["p95_ms"] or 0.0, 1),
        "total_prompt_tokens": total["prompts"] or 0,
        "total_completion_tokens": total["completions"] or 0,
        "total_tokens": total["tokens"] or 0,
        "by_route": [
            {
                "route": row["route"],
                "count": row["n"],
                "avg_ms": round(row["avg_ms"], 1),
                "p95_ms": round(row["p95_ms"], 1),
            }
            for row in rows
            if row["grouping_id"] == _GROUP_ROUTE
        ],
        "refusal_reasons": [
            {"reason": row["refusal_reason"], "count": row["refused"]} for row in reasons
        ],
    }


async def list_query_traces(
    limit: int = 30,
    offset: int = 0,
    route: str | None = None,
    status: str | None = None,
    failure_class: str | None = None,
) -> dict:
    where = """
        FROM rag.query_traces
        WHERE ($1::text IS NULL OR route=$1) AND ($2::text IS NULL OR status=$2)
          AND ($3::text IS NULL OR failure_class=$3)
    """
    filters = (route or None, status or None, failure_class or None)
    async with (
        store.get_pool().acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        total = await conn.fetchval("SELECT count(*) " + where, *filters)
        rows = await conn.fetch(
            "SELECT * " + where + " ORDER BY created_at DESC, id DESC LIMIT $4 OFFSET $5",
            *filters,
            limit,
            offset,
        )
    items = []
    for row in rows:
        item = dict(row)
        item["created_at"] = item["created_at"].isoformat()
        if isinstance(item["node_spans"], str):
            item["node_spans"] = json.loads(item["node_spans"])
        items.append(item)
    return {"total": total, "items": items}
