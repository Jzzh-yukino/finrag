"""FinRAG 问答图。自由生成的草稿经过发布前审核，结构化证据直接生成可核对的答案。"""
from __future__ import annotations

import asyncio
import operator
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, Any, Literal

from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from app.core.config import get_settings
from app.core.logging import get_logger
from app.rag.aggregate import (
    AggregateSpec,
    answer_aggregate,
    detect_aggregate,
    industry_words,
)
from app.rag.answer_review import finalize_answer
from app.rag.llm import get_llm
from app.rag.retrieve import fusion_strategy, hybrid_search

log = get_logger("graph")


class RAGState(TypedDict, total=False):
    question: str
    document_id: str | None
    disclosure_documents: list[dict]
    evidence_gap: str
    session_id: str
    industry: str | None
    aggregate: dict | None     # 行业极值查询的解析结果（FR-10）；None 走普通 RAG
    retrieved: list[dict]
    draft: str
    answer: str
    verdicts: list[dict]
    status: str                 # running | insufficient | done | failed
    refusal_reason: str
    retry_count: int
    # Annotated + operator.add：trace 是累积 channel，否则每个节点的
    # trace 增量会互相覆盖，最终只剩最后一步（排查询链路时抓瞎）
    trace: Annotated[list[dict], operator.add]


_partial_steps: ContextVar[list[dict] | None] = ContextVar("partial_steps", default=None)


@contextmanager
def capture_partial_steps(steps: list[dict]) -> Iterator[None]:
    """同步 ainvoke 失败时没有终态，暂存已完成节点以保留实际路由和耗时。"""
    token = _partial_steps.set(steps)
    try:
        yield
    finally:
        _partial_steps.reset(token)


def _step(node: str, started: float, **detail: Any) -> dict:
    step = {
        "node": node,
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "detail": detail,
    }
    if (partial := _partial_steps.get()) is not None:
        partial.append(step)
    return step


async def understand_query(state: RAGState) -> dict:
    """查询理解：识别行业过滤条件 + 抽取关键实体词 + 聚合意图。"""
    started = time.perf_counter()
    q = state["question"]
    industry = next((w for w in industry_words() if w in q), None)
    entities = [t for t in re.findall(r"[一-龥A-Za-z0-9]{2,}", q)][:6]
    spec = detect_aggregate(q)
    from app.rag.documents.catalog import select_documents

    documents = await select_documents(q, state.get("document_id"))
    route = route_after_understand({
        "document_id": state.get("document_id"),
        "aggregate": spec.__dict__ if spec else None,
        "disclosure_documents": documents,
    })
    log.info(
        "graph.understand",
        extra={"context": {"industry": industry, "aggregate": bool(spec)}},
    )
    return {
        "industry": industry,
        "aggregate": spec.__dict__ if spec else None,
        "disclosure_documents": documents,
        "trace": [_step("understand_query", started, industry=industry,
                        entities=entities, aggregate=bool(spec), route=route)],
    }


async def aggregate_node(state: RAGState) -> dict:
    """行业极值：SQL 聚合取赢家，零 LLM 调用（FR-10）。

    这类题问的是"40 家公司里哪家最高"，检索只能捞到个别文档，argmax
    本来就该走结构化事实表。拿不到数据就拒答，不拿别家数字凑。
    """
    started = time.perf_counter()
    raw = state.get("aggregate") or {}
    spec = AggregateSpec(
        industry=raw["industry"], year=raw["year"], metric=raw["metric"]
    )
    result = await answer_aggregate(spec)
    if result is None:
        return {
            "verdicts": [],
            "status": "insufficient",
            "refusal_reason": "aggregate_empty",
            "trace": [_step("aggregate", started, found=False)],
        }
    return {
        "status": "done",
        "answer": result["answer"],
        "retrieved": result["retrieved"],
        "trace": [_step("aggregate", started, found=True,
                        company=result["company"], value=result["value"])],
    }


async def retrieve(state: RAGState) -> dict:
    """混合检索：向量 + 关键词并集，融合重排，挂引用编号。"""
    started = time.perf_counter()
    rows = await hybrid_search(state["question"], industry=state.get("industry"))
    first = rows[0] if rows else {}
    items = [{
        "citation_id": row["citation_id"],
        "source": row["source"],
        "section_path": row.get("section_path", ""),
        "score": float(row.get("score", 0)),
        "via": list(row.get("via", [])),
        "anchor_hit": bool(row.get("anchor_hit")),
    } for row in rows]
    return {
        "retrieved": rows,
        "trace": [_step(
            "retrieve", started, n=len(rows),
            strategy=first.get("retrieval_strategy", fusion_strategy()),
            anchor=first.get("anchor"),
            vector_hits=sum("vector" in item["via"] for item in items),
            keyword_hits=sum("keyword" in item["via"] for item in items),
            both_hits=sum({"vector", "keyword"}.issubset(item["via"]) for item in items),
            items=items,
        )],
    }


def route_after_retrieve(state: RAGState) -> Literal["generate", "review_answer"]:
    return "generate" if state.get("retrieved") else "review_answer"


def route_after_understand(state: RAGState) -> Literal["aggregate", "retrieve", "disclosure"]:
    """行业极值走聚合节点；其余走普通检索。"""
    if state.get("document_id"):
        return "disclosure"
    if state.get("aggregate"):
        return "aggregate"
    return "disclosure" if state.get("disclosure_documents") else "retrieve"


async def disclosure(state: RAGState) -> dict:
    """依据导入的原件作答，计算值和引用均来自已核实的操作数。"""
    from app.rag.documents.query import answer_disclosure

    started = time.perf_counter()
    result = await answer_disclosure(state["question"], state.get("disclosure_documents", []))
    return {**result, "trace": [*result.get("trace", []), _step(
        "disclosure", started, accepted=result["status"] == "done",
        gap=result["evidence_gap"],
    )]}


async def generate(state: RAGState) -> dict:
    """带引用生成：按排名和字符预算选择证据，要求答案带 [cN] 引用编号。"""
    started = time.perf_counter()
    chunks = state.get("retrieved") or []
    prompt, stats = _build_prompt_with_stats(state["question"], chunks)
    # asyncio.to_thread：OpenAI SDK 是同步阻塞调用，直接 await 会冻结
    # 整个事件循环（真实模式下一次挂起 = 所有并发请求排队至多 60s）。
    answer = await asyncio.to_thread(get_llm().generate, prompt)
    return {
        "draft": answer,
        "trace": [_step("generate", started, answer_len=len(answer), **stats)],
    }


async def review_answer(state: RAGState) -> dict:
    chunks = state.get("retrieved") or []
    question = state["question"]
    return await finalize_answer(
        question, state.get("draft", ""), chunks, _build_prompt(question, chunks),
    )


def _build_prompt(question: str, chunks: list[dict]) -> str:
    """构造带引用的生成 prompt。证据区用 [cN] 编号，与答案引用约定一致。"""
    return _build_prompt_with_stats(question, chunks)[0]


def _build_prompt_with_stats(
    question: str, chunks: list[dict],
) -> tuple[str, dict[str, int | bool]]:
    """预算按原文字符计，不含标题、提示指令和截断标记。首块只受单块上限约束。"""
    settings = get_settings()
    cap = settings.max_chunk_chars_in_prompt
    chars = kept = 0
    truncated = False
    lines = [
        f"问题：{question}",
        "",
        (
            "回答要求：先复述公司、年份和指标，再给数字与 [cN] 引用；"
            "每个事实、比较和计算句末尾都附上对应的 [cN] 引用。"
            "差额须给出证据中的操作数及计算结果。证据不支持的问题请说明缺项。"
        ),
        "",
        "证据（回答必须引用编号，数字仅可直接引用或由引证的操作数复算）：",
    ]
    for c in chunks:
        text = c["text"][:cap]
        if kept and chars + len(text) > settings.max_context_chars:
            truncated = True
            break
        chars += len(text)
        kept += 1
        if len(c["text"]) > cap:
            truncated = True
            text += "…（已截断）"
        lines.append(f"[{c['citation_id']}] {c['source']} / {c['section_path']}")
        lines.append(text)
        lines.append("")
    return chr(10).join(lines), {
        "context_chars": chars, "context_truncated": truncated,
        "kept_chunks": kept, "dropped_chunks": len(chunks) - kept,
    }


def build_rag_graph():
    """组装问答状态机。"""
    builder = StateGraph(RAGState)
    builder.add_node("understand_query", understand_query)
    builder.add_node("aggregate", aggregate_node)
    builder.add_node("disclosure", disclosure)
    builder.add_node("retrieve", retrieve)
    builder.add_node("generate", generate)
    builder.add_node("review_answer", review_answer)

    builder.add_edge(START, "understand_query")
    builder.add_conditional_edges(
        "understand_query", route_after_understand, ["aggregate", "retrieve", "disclosure"]
    )
    builder.add_edge("disclosure", END)
    builder.add_edge("aggregate", END)
    builder.add_conditional_edges("retrieve", route_after_retrieve, ["generate", "review_answer"])
    builder.add_edge("generate", "review_answer")
    builder.add_edge("review_answer", END)
    return builder.compile()


_graph = None


def get_rag_graph():
    """进程级单例图（FR-5）：/ask 每个请求 build 一次是纯浪费——
    构图（add_node/add_edge/compile）虽不慢，但并发下每请求一份对象 +
    每次 compile 都重新绑定节点，没有任何收益。图无状态（无 checkpointer），
    单例复用是安全的；测试要新图时直接调 build_rag_graph()。
    """
    global _graph
    if _graph is None:
        _graph = build_rag_graph()
    return _graph


async def ask(question: str, session_id: str = "default", document_id: str | None = None) -> dict:
    """问一次：驱动状态机跑到底，返回最终状态（含拒答）。"""
    graph = get_rag_graph()
    final = await graph.ainvoke(
        {
            "question": question,
            "document_id": document_id,
            "session_id": session_id,
            "status": "running",
            "retry_count": 0,
        }
    )
    return final
