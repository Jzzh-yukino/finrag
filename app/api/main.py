"""FinRAG API：健康检查 + 问答（SSE 流式 / 同步两种形态）。

SSE 事件契约（扁平 dict，无 data 包装——与 DataCrew 保持一致）：
    {"event": "node",    "node": "retrieve", "latency_ms": 12.3, "detail": {...}}
    {"event": "status",  "status": "done", "retry_count": 1}
    {"event": "answer",  "answer": "...", "citations": [...], "total_ms": 90.2}  # 终态（带全字段）
    {"event": "refuse",  "reason": "...", "verdicts": [...]}     # 证据不足拒答（终态）
    {"event": "error",   "detail": "..."}

为什么流式：问答链路 3-6 个节点、每节点几十到几百毫秒，流式让用户
第一时间看到"在检索/在生成"，而不是对着转圈等 2 秒。评测脚本用同步
接口（/ask/sync），前端/DEMO 用 SSE。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Path, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.winloop import ensure_selector_loop
from app.infra import cache
from app.infra.cache import close_redis, token_bucket
from app.infra.observability import end_trace, record_span, start_trace
from app.infra.observability import shutdown as obs_shutdown
from app.infra.traces import (
    flush_query_traces,
    get_traces_summary,
    list_query_traces,
    schedule_query_trace,
    trace_route,
)
from app.infra.traces import trace_answer as _trace_answer
from app.rag import store
from app.rag.as_of import split_cutoff
from app.rag.documents import catalog, jobs
from app.rag.graph import ask, capture_partial_steps, get_rag_graph
from app.rag.llm import get_usage, reset_usage_scope, start_usage_scope

log = get_logger("api")

ensure_selector_loop()

# SSE 整体超时（FR-5）：单次问答最多跑这么久，超时给前端一个 error 终态，
# 而不是让连接永远挂着（客户端断开/代理超时后再写会静默失败）。
SSE_TIMEOUT_S = 120.0

async def _retry_startup(app: FastAPI) -> None:
    """Keep liveness available during a transient database outage at startup."""
    while True:
        await asyncio.sleep(5)
        try:
            await store.init_store()
        except OSError:
            await store.close_store()
        else:
            app.state.starting_store = False
            return


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """启动/关闭钩子（最终审查修复：@app.on_event 在 FastAPI 0.10x 已废弃，
    lifespan 是官方替代；本地 embedding 模式在启动时预热，首问不付下载/初始化）"""
    _app.state.starting_store = False
    retry = None
    try:
        await store.init_store()
    except OSError:
        await store.close_store()
        _app.state.starting_store = True
        log.warning("api.postgres_unavailable")
        retry = asyncio.create_task(_retry_startup(_app))
    if get_settings().embedding_mode == "local":
        # 本地 ONNX 模型首次加载约数秒——放启动处，首问不背这个延迟
        from app.rag.embeddings import get_embedder

        get_embedder()
        log.info("api.embedder_warm")
    log.info("api.startup", extra={"context": {"store": "starting" if retry else "ready"}})
    try:
        yield
    finally:
        if retry:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)
            _app.state.starting_store = False
        await jobs.drain()
        await flush_query_traces()
        obs_shutdown()
        await close_redis()
        await store.close_store()


app = FastAPI(
    title="FinRAG",
    version="0.5.0",
    description="金融研报知识库问答",
    lifespan=lifespan,
)
# CORS 收紧到前端源（FR-8）：`*` 让任意站点都能在用户浏览器里发起调用；
# 允许的源从配置来，dev 默认 Vite 5173，生产用 CORS_ORIGINS 覆盖。
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-API-Key"],
    allow_credentials=False,
)


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    session_id: str = "default"
    document_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    as_of_date: str | None = Field(default=None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

    @model_validator(mode="after")
    def validate_cutoff(self) -> AskRequest:
        _, self.as_of_date = split_cutoff(self.question, self.as_of_date)
        return self


async def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> str:
    """API Key 鉴权 + 每 key 令牌桶限流（FR-8）。

    顺序很重要：先鉴权再限流——未授权的请求不应该消耗任何 key 的桶。
    Redis 故障时自动切换到进程内令牌桶，
    由日志与 /health 暴露降级状态。
    """
    settings = get_settings()
    if settings.api_key_set and (not x_api_key or x_api_key not in settings.api_key_set):
        raise HTTPException(status_code=401, detail="invalid api key")
    key = x_api_key or "anonymous"
    allowed = await token_bucket(
        key, capacity=settings.rate_limit_per_min, refill_per_min=settings.rate_limit_per_min
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded",
            headers={"Retry-After": "60"},
        )
    return key


@app.get("/health/live")
async def live() -> dict:
    return {"status": "ok", "service": "finrag"}


async def _postgres_ready() -> bool:
    if getattr(app.state, "starting_store", False):
        return False
    return await store.get_pool().fetchval("SELECT 1") == 1


async def _probe(check: Callable[[], Awaitable[bool]]) -> dict:
    started = time.perf_counter()
    try:
        async with asyncio.timeout(1):
            ok = bool(await check())
    except Exception:  # noqa: BLE001 - readiness must never expose connection details
        ok = False
    return {"ok": ok, "latency_ms": round((time.perf_counter() - started) * 1000, 2)}


@app.get("/health")
@app.get("/health/ready")
async def health(response: Response) -> dict:
    postgres, redis = await asyncio.gather(_probe(_postgres_ready), _probe(cache.healthcheck))
    status = "ok" if redis["ok"] else "degraded"
    if not postgres["ok"]:
        status = "unavailable"
        response.status_code = 503
    return {
        "status": status, "service": "finrag",
        "dependencies": {"postgres": postgres, "redis": redis},
        "rate_limiter_mode": "redis" if redis["ok"] else "local_fallback",
        "embedding_mode": get_settings().embedding_mode,
    }


@app.get("/documents/{document_id}/original")
async def download_original(
    document_id: str = Path(pattern=r"^[a-f0-9]{64}$"), _key: str = Depends(require_api_key),
) -> Response:
    from app.rag.documents.catalog import original_document

    original = await original_document(document_id)
    if original is None:
        raise HTTPException(status_code=404, detail="找不到该版本原件")
    filename = quote(original["filename"].rsplit("/", 1)[-1], safe="")
    return Response(
        content=original["original"], media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                 "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )


class ReindexRequest(BaseModel):
    scope: Literal["sparse_only", "all"]
    document_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


@app.exception_handler(jobs.JobConflict)
async def job_conflict(_request: Request, exc: jobs.JobConflict) -> Response:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/api/documents")
async def documents(
    limit: int = Query(default=30, ge=1, le=100), offset: int = Query(default=0, ge=0),
    q: str | None = None, _key: str = Depends(require_api_key),
) -> dict:
    return await catalog.list_documents(limit, offset, q)


@app.post("/api/documents/import", status_code=202)
async def import_document(
    file: UploadFile, company: Annotated[str | None, Form()] = None,
    filing_date: Annotated[date | None, Form()] = None,
    report_year: Annotated[int | None, Form(ge=1900, le=2099)] = None,
    external_text_review: Annotated[bool, Form()] = False, reparse: Annotated[bool, Form()] = False,
    _key: str = Depends(require_api_key),
) -> dict:
    try:
        filename = catalog.validate_upload(file.filename or "", file.size)
        data = await file.read(catalog.MAX_UPLOAD_BYTES + 1)
        catalog.validate_upload(filename, len(data))
    except OverflowError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from None
    metadata: dict = {"external_text_review": external_text_review, "external_vision": False}
    if company:
        metadata["company"] = company.strip()
    if filing_date:
        metadata["filing_date"] = filing_date.isoformat()
    if report_year:
        metadata["report_year"] = report_year

    async def work(_: jobs.Progress) -> dict:
        result = await catalog.import_uploaded_bytes(data, filename, metadata, reparse=reparse)
        if "pending" in result:
            result["pending_count"] = len(result.pop("pending"))
        return result

    return await jobs.submit("import", work, hashlib.sha256(data).hexdigest())


@app.post("/api/documents/{document_id}/reparse", status_code=202)
async def reparse_document(
    document_id: str = Path(pattern=r"^[a-f0-9]{64}$"), _key: str = Depends(require_api_key),
) -> dict:
    async def work(_: jobs.Progress) -> dict:
        results = await catalog.reparse_stored(document_id)
        if not results or results[0]["status"] == "failed":
            raise ValueError("重解析失败")
        result = results[0]
        result["pending_count"] = len(result.pop("pending", []))
        return result

    return await jobs.submit("reparse", work, document_id)


@app.delete("/api/documents/{document_id}")
async def delete_document(
    document_id: str = Path(pattern=r"^[a-f0-9]{64}$"), _key: str = Depends(require_api_key),
) -> dict:
    if not await catalog.delete_document(document_id):
        raise HTTPException(status_code=404, detail="找不到该版本原件")
    return {"deleted": True, "document_id": document_id}


@app.get("/api/documents/index-status")
async def index_status(_key: str = Depends(require_api_key)) -> dict:
    status = await store.get_index_status()
    return {**status, "active_reindex_job_id": jobs.active_reindex_job_id()}


@app.post("/api/documents/reindex", status_code=202)
async def reindex(req: ReindexRequest, _key: str = Depends(require_api_key)) -> dict:
    return await jobs.submit("reindex", lambda progress: store.reindex_embeddings(
        sparse_only=req.scope == "sparse_only", document_id=req.document_id,
        batch_size=get_settings().embedding_batch_size, on_progress=progress,
    ), req.document_id)


@app.get("/api/documents/jobs/{job_id}")
async def document_job(job_id: str, _key: str = Depends(require_api_key)) -> dict:
    job = jobs.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="未找到该任务")
    return job


@app.get("/api/traces/summary")
async def traces_summary(
    window_hours: int = Query(default=168, ge=0, le=8760),
    _key: str = Depends(require_api_key),
) -> dict:
    try:
        return await get_traces_summary(window_hours)
    except Exception:  # noqa: BLE001 - 避免底层连接信息进入响应
        raise HTTPException(status_code=503, detail="遥测存储暂不可用") from None


@app.get("/api/traces")
async def traces_list(
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    route: str | None = Query(default=None, pattern="^(disclosure|aggregate|retrieve|planner|)$"),
    failure_class: str | None = Query(
        default=None, pattern="^(generation_error|evidence_gap|unanswerable|review_unavailable|)$",
    ),
    status: str | None = Query(default=None, pattern="^(done|insufficient|timeout|failed|)$"),
    _key: str = Depends(require_api_key),
) -> dict:
    try:
        options = {"failure_class": failure_class} if failure_class else {}
        return await list_query_traces(limit, offset, route or None, status or None, **options)
    except Exception:  # noqa: BLE001 - 避免底层连接信息进入响应
        raise HTTPException(status_code=503, detail="遥测存储暂不可用") from None


def _metrics(req: AskRequest, final: dict, started: float) -> dict:
    final.setdefault("as_of_date", req.as_of_date)
    return {
        "total_ms": round((time.perf_counter() - started) * 1000, 1),
        "route": trace_route(final, req.document_id),
        "usage": get_usage(),
    }


@app.post("/ask/sync")
async def ask_sync(req: AskRequest, _key: str = Depends(require_api_key)) -> dict:
    """同步问答：跑完整状态机，返回终态（评测脚本用这个）。"""
    started = time.perf_counter()
    trace = start_trace(req.question, req.session_id)
    token = start_usage_scope()
    final: dict = {"status": "failed", "trace": []}
    try:
        extras = {"document_id": req.document_id} if req.document_id else {}
        if req.as_of_date:
            extras["as_of_date"] = req.as_of_date
        async with asyncio.timeout(SSE_TIMEOUT_S):
            with capture_partial_steps(final["trace"]):
                final = await ask(req.question, session_id=req.session_id, **extras)
    except TimeoutError:
        final["status"] = "timeout"
        end_trace(trace, {"status": "timeout"}, "timeout")
        raise HTTPException(status_code=504, detail="请求超时，请缩小问题范围后重试") from None
    except Exception:
        # 错误详情只进日志，不出接口（FR-8）：异常原文可能带 DSN / 路径 / key
        log.exception("api.ask_sync_failed")
        end_trace(trace, {"status": "failed"}, "failed")
        raise HTTPException(status_code=500, detail="服务内部错误，请稍后重试") from None
    finally:
        metrics = _metrics(req, final, started)
        reset_usage_scope(token)
        schedule_query_trace(
            request_id=uuid.uuid4().hex, session_id=req.session_id, endpoint="/ask/sync",
            question=req.question, document_id=req.document_id, final=final, **metrics,
        )

    for step in final.get("trace") or []:
        record_span(
            trace,
            name=str(step.get("node", "node")),
            metadata={"latency_ms": step.get("latency_ms")},
            output=step.get("detail") or {},
        )
    end_trace(
        trace,
        output={
            "status": final.get("status"),
            "answer": _trace_answer(final, route=metrics["route"], document_id=req.document_id),
            "refusal_reason": final.get("refusal_reason", ""),
        },
        status=final.get("status"),
    )
    return {
        "question": req.question,
        "as_of_date": final.get("as_of_date"),
        "failure_class": final.get("failure_class"),
        "answer": final.get("answer", ""),
        "status": final.get("status", "failed"),
        "refusal_reason": final.get("refusal_reason", ""),
        "evidence_gap": final.get("evidence_gap", ""),
        "coverage_disclosure": final.get("coverage_disclosure"),
        "plan": final.get("plan"),
        "citations": _citations(final),
        "verdicts": final.get("verdicts") or [],
        "retry_count": final.get("retry_count", 0),
        "trace": final.get("trace") or [],
        **metrics,
    }


@app.post("/ask")
async def ask_stream(req: AskRequest, _key: str = Depends(require_api_key)) -> StreamingResponse:
    """SSE 流式问答：节点级事件 + 终态（answer 或 refuse）。"""
    request_id = uuid.uuid4().hex[:8]

    async def gen() -> AsyncIterator[str]:
        started = time.perf_counter()
        final: dict = {}
        trace = start_trace(req.question, req.session_id)
        token = start_usage_scope()
        metrics = None
        try:
            graph = get_rag_graph()
            # stream_mode=["updates","values"]：一次跑完同时拿两种数据——
            #   updates：每节点增量，用于 node/status 进度事件
            #   values ：每节点后的全量快照（最后一个就是终态，citations 要全量）
            # 曾经 astream(updates) 之后又 await ask() 重跑一遍完整图：
            # 一次 SSE 请求触发两轮 LLM 调用（成本翻倍、延迟翻倍）。
            # 修复：一次 astream 同时拿 updates（节点事件）和 values（终态），
            # 由 test_sse_single_run 的"一调用就炸"探针守护回归（README D7）。
            # 本图未挂 checkpointer（无会话持久化诉求），状态只活在单次请求里。
            async with asyncio.timeout(SSE_TIMEOUT_S):
                async for mode, chunk in graph.astream(
                    {
                        "question": req.question,
                        "document_id": req.document_id,
                        "as_of_date": req.as_of_date,
                        "session_id": req.session_id,
                        "status": "running",
                        "retry_count": 0,
                    },
                    stream_mode=["updates", "values"],
                ):
                    if mode == "values":
                        final = chunk
                        continue
                    for node, delta in chunk.items():
                        for step in delta.get("trace") or []:
                            # Langfuse span（FR-8）：检索/守卫/生成/校验逐节点
                            record_span(
                                trace,
                                name=str(node),
                                metadata={"latency_ms": step.get("latency_ms")},
                                output=step.get("detail") or {},
                            )
                            yield _sse({"event": "node", "node": node, **step})
                        if "status" in delta:
                            yield _sse({
                                "event": "status",
                                "status": delta["status"],
                                "retry_count": delta.get("retry_count", 0),
                            })
            metrics = _metrics(req, final, started)
            end_trace(
                trace,
                output={
                    "status": final.get("status"),
                    "answer": _trace_answer(
                        final, route=metrics["route"], document_id=req.document_id,
                    ),
                    "refusal_reason": final.get("refusal_reason", ""),
                },
                status=final.get("status"),
            )
            if final.get("status") == "done":
                yield _sse({
                    "event": "answer",
                    "coverage_disclosure": final.get("coverage_disclosure"),
                    "plan": final.get("plan"),
                    "as_of_date": final.get("as_of_date"),
                    "failure_class": final.get("failure_class"),
                    "verdicts": final.get("verdicts") or [],
                    "answer": final.get("answer", ""),
                    "citations": _citations(final),
                    **metrics,
                })
            else:
                yield _sse({
                    "event": "refuse",
                    "coverage_disclosure": final.get("coverage_disclosure"),
                    "plan": final.get("plan"),
                    "as_of_date": final.get("as_of_date"),
                    "failure_class": final.get("failure_class"),
                    # reason 保持前端既有契约（拒答横幅直接展示）；
                    # 有确定性归因时给出具体原因（D13 充分性守卫的三档），
                    # 前端零改动——只是文案从"一律证据不足"变成可解释的拒答
                    "reason": final.get("evidence_gap") or _refusal_text(
                        final.get("refusal_reason", "")
                    ),
                    "refusal_reason": final.get("refusal_reason", ""),
                    "verdicts": final.get("verdicts") or [],
                    "answer": final.get("answer", ""),
                    "citations": _citations(final),
                    **metrics,
                })
        except TimeoutError:
            final = {**final, "status": "timeout"}
            log.warning(
                "api.ask_timeout",
                extra={"context": {"timeout_s": SSE_TIMEOUT_S, "request_id": request_id}},
            )
            end_trace(trace, {"status": "timeout"}, "timeout")
            yield _sse({
                "event": "error",
                "detail": f"请求超时（>{int(SSE_TIMEOUT_S)}s），请缩小问题范围后重试",
            })
        except Exception:
            final = {**final, "status": "failed"}
            # FR-8：异常原文只进日志（可能带 DSN/路径/key），接口只给编号
            log.exception("api.ask_failed", extra={"context": {"request_id": request_id}})
            end_trace(trace, {"status": "failed"}, "failed")
            yield _sse({
                "event": "error",
                "detail": f"服务内部错误，请稍后重试（错误编号 {request_id}）",
            })
        finally:
            if final.get("status") == "running":
                final = {**final, "status": "failed"}
            metrics = metrics or _metrics(req, final, started)
            reset_usage_scope(token)
            schedule_query_trace(
                request_id=request_id, session_id=req.session_id, endpoint="/ask",
                question=req.question, document_id=req.document_id, final=final, **metrics,
            )

    return StreamingResponse(gen(), media_type="text/event-stream")


# 拒答归因码对应的用户可读文案。
_REFUSAL_TEXTS = {
    "retrieval_empty": "未检索到与问题相关的研报内容",
    "year_not_in_evidence": "问题所问年份在知识库中没有数据",
    "metric_not_in_evidence": "知识库不覆盖该指标，无法回答",
    "future_not_in_evidence": "问题涉及未来/预测数据，知识库只有历史数据",
    "answer_review_unavailable": "答案校验未完成，请稍后重试。",
    "answer_review_insufficient": "现有证据无法核实所问结论。",
}


def _refusal_text(reason: str) -> str:
    return _REFUSAL_TEXTS.get(reason, "证据不足或引用校验未通过")


def _citations(final: dict) -> list[dict]:
    return [
        {
            "citation_id": c["citation_id"],
            "source": c["source"],
            "section_path": c.get("section_path", ""),
            "text": c["text"],
            "score": round(c["score"], 4),
            **({"chunk_kind": c["kind"]} if c.get("kind") else {}),
            **{key: c[key] for key in (
                "document_id", "location", "original_url", "company", "period", "scope",
                "filing_date", "is_restated", "is_forecast", "fiscal_year_label",
                "parent_metric", "accounting_basis", "uncertainty_kind", "locations",
            ) if c.get(key) is not None},
        }
        for c in (final.get("retrieved") or [])
    ]


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}" + chr(10) + chr(10)
