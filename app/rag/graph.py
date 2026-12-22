"""FinRAG 问答图。自由生成的草稿经过发布前审核，结构化证据直接生成可核对的答案。"""
from __future__ import annotations

import asyncio
import operator
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from typing import Annotated, Any, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from typing_extensions import TypedDict

from app.core.config import get_settings
from app.core.logging import get_logger
from app.rag import store
from app.rag.aggregate import (
    AggregateSpec,
    answer_aggregate,
    detect_aggregate,
)
from app.rag.answer_review import DraftReview, MissingSlot, finalize_answer
from app.rag.as_of import split_cutoff
from app.rag.documents.assistance import english_search_terms, is_authorized, narrative_intent
from app.rag.documents.tables import scope_of
from app.rag.evidence import chunk_identity, model_allowed
from app.rag.llm import get_llm
from app.rag.planner import (
    build_execution_plan,
    execute_plan,
    should_use_planner,
    update_plan_step,
)
from app.rag.retrieve import (
    fusion_strategy,
    hybrid_search,
    mentioned,
    prose_first,
    query_years,
    retrieval_details,
)
from app.rag.verdicts import structured_verdicts

log = get_logger("graph")


class RAGState(TypedDict, total=False):
    question: str
    document_id: str | None
    as_of_date: str | None
    disclosure_documents: list[dict]
    narrative: bool
    hybrid_narrative: bool
    scope_mismatch: bool
    numeric_result: dict | None
    evidence_gap: str
    fallback_eligible: bool
    fallback_block_reason: str
    fallback_document_id: str | None
    allowed_document_ids: list[str]
    session_id: str
    industry: str | None
    industries: list[str]
    coverage_disclosure: dict | None
    aggregate: dict | None     # 行业极值查询的解析结果（FR-10）；None 走普通 RAG
    use_planner: bool
    plan: dict | None
    planner_notes: list[str]
    retrieved: list[dict]
    draft: str
    answer: str
    verdicts: list[dict]
    failure_class: str | None
    review_unavailable_reason: str | None
    review_retries: int
    pending_review: DraftReview | None
    partial_result: dict | None
    re_retrieve_count: int
    new_evidence_count: int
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
    q, cutoff = split_cutoff(state["question"], state.get("as_of_date"))
    vocabulary = await store.industry_names()
    industries = mentioned(q, vocabulary)
    industry = industries[0] if len(industries) == 1 else None
    entities = [t for t in re.findall(r"[一-龥A-Za-z0-9]{2,}", q)][:6]
    spec = detect_aggregate(q, vocabulary)
    from app.rag.documents.catalog import select_documents

    cutoff_options = {"as_of_date": date.fromisoformat(cutoff)} if cutoff else {}
    documents = await select_documents(q, state.get("document_id"), **cutoff_options)
    issuers = tuple(dict.fromkeys(d["company"] for d in documents if d["company"]))
    if len(issuers) > 1 and re.search(r"对比|比较|分别|更高|更低", q):
        spec = detect_aggregate(q, vocabulary, companies=issuers)
    from app.rag.documents.query import _requests_self_forecast

    intent = (narrative_intent(q) if len(documents) == 1 and not spec
              and not _requests_self_forecast(q) else "")
    narrative = intent == "pure"
    scope_mismatch = bool(
        len(documents) == 1 and scope_of(q) in {"合并", "母公司"} and
        (documents[0].get("parsed_scope") or documents[0].get("metadata", {}).get("scope")) == "single_entity"
    )
    use_planner = should_use_planner(
        q,
        document_id=state.get("document_id"),
        industries=industries,
        aggregate_spec=spec,
        disclosure_documents=documents,
    )
    if scope_mismatch or intent or (state.get("document_id") and spec):
        use_planner = False
    route = route_after_understand({
        "document_id": state.get("document_id"),
        "aggregate": spec.__dict__ if spec else None,
        "disclosure_documents": documents, "narrative": narrative,
        "hybrid_narrative": intent == "hybrid", "scope_mismatch": scope_mismatch,
        "use_planner": use_planner,
    })
    log.info(
        "graph.understand",
        extra={"context": {"industry": industry, "aggregate": bool(spec), "planner": use_planner}},
    )
    return {
        "question": q, "as_of_date": cutoff,
        "industry": industry, "industries": industries,
        "aggregate": spec.__dict__ if spec else None,
        "use_planner": use_planner,
        "disclosure_documents": documents, "narrative": narrative,
        "hybrid_narrative": intent == "hybrid", "scope_mismatch": scope_mismatch,
        "trace": [_step("understand_query", started, industry=industry,
                        entities=entities, aggregate=bool(spec),
                        route="disclosure" if route == "disclosure_fallback_rag" else route,
                        as_of_date=cutoff)],
    }


async def aggregate_node(state: RAGState) -> dict:
    """行业极值：SQL 聚合取赢家，零 LLM 调用（FR-10）。

    这类题问的是"40 家公司里哪家最高"，检索只能捞到个别文档，argmax
    本来就该走结构化事实表。拿不到数据就拒答，不拿别家数字凑。
    """
    started = time.perf_counter()
    raw = state.get("aggregate") or {}
    spec = AggregateSpec(**raw)
    cutoff = state.get("as_of_date")
    options = {"as_of_date": date.fromisoformat(cutoff)} if cutoff else {}
    result = await answer_aggregate(spec, **options)
    accepted = bool(result and not result.get("refusal_reason"))
    outcome = {
        **(result or {}), "status": "done" if accepted else "insufficient",
        "refusal_reason": (result or {}).get("refusal_reason", "" if accepted else "aggregate_empty"),
        "answer": (result or {}).get("answer", ""),
    }
    detail = {"company": result["company"], "value": result["value"]} if accepted and result else {}
    evidence = structured_verdicts(outcome, state["question"])
    for key in ("company", "value", "winner_claims"):
        outcome.pop(key, None)
    return {
        **outcome, **evidence,
        "trace": [_step("aggregate", started, found=accepted, **detail)],
    }


_TABLE_CHUNK_KINDS = frozenset({"table", "raw_table"})


def _inspect_items(rows: list[dict]) -> list[dict]:
    return [{
        "citation_id": row["citation_id"],
        "kind": row.get("kind", "text"),
        "source": row.get("source", ""),
        "section_path": row.get("section_path", ""),
        "score": float(row.get("score", 0)),
        "via": list(row.get("via", [])),
        "anchor_hit": bool(row.get("anchor_hit")),
        **({"rerank_score": float(row["rerank_score"])} if "rerank_score" in row else {}),
    } for row in rows]


async def retrieve(state: RAGState) -> dict:
    """混合检索：向量 + 关键词并集，融合重排，挂引用编号。"""
    started = time.perf_counter()
    cutoff = state.get("as_of_date")
    options = {"as_of_date": date.fromisoformat(cutoff)} if cutoff else {}
    detail: dict = {}
    rows = await hybrid_search(
        state["question"], industry=state.get("industry"), industries=state.get("industries"),
        document_id=state.get("document_id"), detail=detail, **options,
    )
    hit_count = len(rows)
    rows = [row for row in rows if model_allowed(row)]
    if hit_count != len(rows) and "per_entity_counts" in detail:
        detail["per_entity_counts"] = {
            name: sum(row.get("company") == name for row in rows)
            for name in detail["per_entity_counts"]
        }
    first = rows[0] if rows else {}
    items = _inspect_items(rows)
    detail.update(retrieval_details(items))
    out: dict = {
        "retrieved": rows, "re_retrieve_count": 0, "new_evidence_count": 0,
        "trace": [_step(
            "retrieve", started, n=len(rows),
            strategy=first.get("retrieval_strategy", fusion_strategy()),
            anchor=first.get("anchor"),
            items=items, **detail,
        )],
    }
    if hit_count and not rows:
        out.update(
            status="insufficient", refusal_reason="text_review_not_authorized",
            failure_class="unanswerable", answer="", verdicts=[],
            evidence_gap="相关原件未授权外部文本处理，可改用本地精确查数。",
        )
    elif not rows:
        out.update(
            status="insufficient",
            refusal_reason="retrieval_empty",
            failure_class="evidence_gap",
            answer="",
            verdicts=[],
        )
    return out


def _filters(state: RAGState) -> dict:
    for step in state.get("trace", []):
        if (step["node"] in {"retrieve", "plan", "disclosure_fallback_rag"}
                and step["detail"].get("filters_applied")):
            return step["detail"]["filters_applied"]
    return {}


_SENTENCE_END = re.compile(r"[。！？!?.\"]\s*$")
_MDA_SECTION = re.compile(
    r"管理层讨论|管理層討論|经营情况讨论|經營情況討論|业务回顾|業務回顧|财务回顾|財務回顧|"
    r"业绩回顾|業績回顧|management'?s?\s+discussion|md&a|results\s+of\s+operations|"
    r"segment\s+results|operating\s+review|financial\s+review",
    re.IGNORECASE,
)


async def _stitch_narrative_neighbors(rows: list[dict]) -> list[dict]:
    """Heal legacy prose splits. Parser v11 windows already overlap within a section."""
    if not rows:
        return rows
    by_source: dict[str, set[int]] = {}
    for row in rows:
        if row.get("locations") or row.get("kind") in _TABLE_CHUNK_KINDS:
            continue
        idx = row.get("chunk_index")
        src = row.get("source")
        if not src or type(idx) is not int:
            continue
        text = (row.get("text") or "").strip()
        if len(text) < 260 or not _SENTENCE_END.search(text):
            by_source.setdefault(src, set()).update({idx - 1, idx + 1, idx + 2})
    if not by_source:
        return rows
    neighbors: dict[str, dict[int, dict]] = {}
    for src, wanted in by_source.items():
        try:
            neighbors[src] = await store.fetch_adjacent_chunks(src, sorted(wanted))
        except (OSError, RuntimeError, LookupError):
            neighbors[src] = {}
    out: list[dict] = []
    for row in rows:
        if row.get("locations") or row.get("kind") in _TABLE_CHUNK_KINDS:
            out.append(row)
            continue
        idx = row.get("chunk_index")
        src = row.get("source")
        sibs = neighbors.get(src or "", {})
        if type(idx) is not int or not sibs:
            out.append(row)
            continue
        text = (row.get("text") or "").strip()
        parts = [text]
        prev = sibs.get(idx - 1)
        if prev and prev.get("kind") not in _TABLE_CHUNK_KINDS:
            prev_text = (prev.get("text") or "").strip()
            if prev_text and not _SENTENCE_END.search(prev_text):
                parts.insert(0, prev_text)
        for nxt_idx in (idx + 1, idx + 2):
            if len(" ".join(parts)) >= 900 or _SENTENCE_END.search(parts[-1]):
                break
            nxt = sibs.get(nxt_idx)
            if not nxt or nxt.get("kind") in _TABLE_CHUNK_KINDS:
                break
            nxt_text = (nxt.get("text") or "").strip()
            if nxt_text and nxt_text not in parts[-1]:
                parts.append(nxt_text)
        merged = "\n".join(parts)[:1200]
        out.append({**row, "text": merged} if merged != text else row)
    return out


async def _search_scoped_documents(
    query: str,
    allowed_doc_ids: list[str],
    *,
    as_of_date: date | None,
    top_k: int,
    detail: dict,
    narrative: bool = False,
) -> list[dict]:
    """Run hybrid retrieval strictly scoped to selected authorized document IDs."""
    terms = english_search_terms(query) if get_settings().lexical_mode == "bm25" else []
    if terms:
        detail["english_search_terms"] = terms
    if len(allowed_doc_ids) == 1:
        doc_id = allowed_doc_ids[0]
        options = {"document_id": doc_id, "english_terms": terms, "industries": [], "as_of_date": as_of_date}
        narrative_k = max(top_k, 12) if narrative else top_k
        rows = await hybrid_search(
            query, **options, top_k=narrative_k * 3 if narrative else top_k, detail=detail,
        )
        if not narrative:
            return rows
        rows = [r for r in rows if r.get("document_id") == doc_id
                and r.get("external_text_review") is True]
        # If even a wider candidate set is table-dominated, constrain both
        # vector and lexical SQL before their LIMIT, retaining the document pin.
        if sum(r.get("kind") not in _TABLE_CHUNK_KINDS for r in rows) < narrative_k - narrative_k // 4 and any(
            r.get("kind") in _TABLE_CHUNK_KINDS for r in rows
        ):
            more = await hybrid_search(query, **options, top_k=narrative_k, prose_only=True)
            seen = {chunk_identity(r) for r in rows}
            rows.extend(r for r in more if r.get("document_id") == doc_id
                        and r.get("external_text_review") is True
                        and chunk_identity(r) not in seen)
        for row in rows:
            if row.get("kind") not in _TABLE_CHUNK_KINDS and _MDA_SECTION.search(
                f"{row.get('section_path', '')} {row.get('text', '')[:180]}"
            ):
                row["score"] = float(row.get("score", 0.0)) * 1.25
        if not any("rerank_score" in r for r in rows):
            rows.sort(key=lambda r: float(r.get("score", 0.0)), reverse=True)
        selected = prose_first(rows, narrative_k, detail)
        return await _stitch_narrative_neighbors(selected)
    sub_details: list[dict] = [{} for _ in allowed_doc_ids]
    groups = await asyncio.gather(*(
        hybrid_search(
            query,
            document_id=doc_id,
            english_terms=terms,
            industries=[],
            top_k=top_k,
            as_of_date=as_of_date,
            detail=sub_detail,
        )
        for doc_id, sub_detail in zip(allowed_doc_ids, sub_details, strict=True)
    ))
    merged: list[dict] = []
    seen: set[tuple] = set()
    for group in groups:
        for row in group:
            key = chunk_identity(row)
            if key not in seen:
                seen.add(key)
                merged.append(row)
    merged.sort(key=lambda r: (
        "rerank_score" in r, float(r.get("rerank_score", r.get("score", 0.0))),
    ), reverse=True)
    rows = merged[:top_k]
    for i, item in enumerate(rows, 1):
        item["citation_id"] = f"c{i}"
    levels = {d.get("fallback_level") for d in sub_details if d.get("fallback_level")}
    level = "relaxed_year" if "relaxed_year" in levels else "none"
    detail.update(
        filters_applied={
            "companies": list(dict.fromkeys(
                c for d in sub_details for c in (d.get("filters_applied") or {}).get("companies", [])
            )),
            "industries": [],
            "years": query_years(query),
            "as_of_date": as_of_date.isoformat() if as_of_date else None,
        },
        fallback_level=level,
        per_entity_counts={},
    )
    return rows


async def plan_node(state: RAGState) -> dict:
    """复合多跳规划：白名单 <=3 步 DAG，确定性 SQL/Decimal + 并行扇出检索。"""
    started = time.perf_counter()
    vocabulary = await store.industry_names()
    raw_agg = state.get("aggregate")
    agg_spec = AggregateSpec(**raw_agg) if raw_agg else None
    spec = await build_execution_plan(
        state["question"],
        industries=state.get("industries") or [],
        disclosure_documents=state.get("disclosure_documents") or [],
        aggregate_spec=agg_spec,
    )
    outcome = await execute_plan(
        spec,
        question=state["question"],
        industries=state.get("industries") or [],
        industry_vocabulary=vocabulary,
        disclosure_documents=state.get("disclosure_documents") or [],
        document_id=state.get("document_id"),
        as_of_date=state.get("as_of_date"),
    )
    plan_payload = outcome["plan"]
    chunks = outcome["retrieved"]
    plan_refusal = outcome.get("refusal_reason") or ""
    plan_gap = outcome.get("evidence_gap") or ""
    if plan_refusal or not chunks:
        plan_payload = update_plan_step(plan_payload, "synthesize", status="skipped")
        reason = plan_refusal or "retrieval_empty"
        failure_class = "unanswerable" if reason in {
            "cross_currency_incomparable", "text_review_not_authorized", "document_scope_conflict",
        } else "evidence_gap"
        detail = {
            "mode": plan_payload["mode"],
            "steps": plan_payload["steps"],
            **(outcome.get("retrieval_detail") or {}),
        }
        return {
            "plan": plan_payload,
            "retrieved": chunks if plan_refusal else [],
            "planner_notes": [],
            "coverage_disclosure": outcome.get("coverage_disclosure"),
            "status": "insufficient",
            "refusal_reason": reason,
            "evidence_gap": plan_gap,
            "failure_class": failure_class,
            "answer": "",
            "verdicts": [],
            "trace": [_step("plan", started, **detail)],
        }
    detail = {
        "mode": plan_payload["mode"],
        "steps": plan_payload["steps"],
        **(outcome.get("retrieval_detail") or {}),
    }
    return {
        "plan": plan_payload,
        "retrieved": chunks,
        "planner_notes": outcome.get("planner_notes") or [],
        "coverage_disclosure": outcome.get("coverage_disclosure"),
        "re_retrieve_count": 0,
        "new_evidence_count": 0,
        "trace": [_step("plan", started, **detail)],
    }


async def re_retrieve(state: RAGState) -> dict:
    """One additional constrained search. A citation renumbering is not new evidence."""
    started = time.perf_counter()
    pending = state["pending_review"]
    assert pending is not None and not state.get("re_retrieve_count")
    slot = pending.missing_slot or MissingSlot()
    filters = _filters(state)
    companies = filters.get("companies") or []
    years = filters.get("years") or query_years(state["question"])
    requested = slot.company
    if companies and requested and requested.casefold() not in {c.casefold() for c in companies}:
        requested = None
    company = requested or " ".join(companies)
    period = f"{slot.year}年" if slot.year else " ".join(f"{year}年" for year in years)
    cues = [company, period, slot.scope, slot.metric, "原因 归因 驱动因素" if slot.need_cause else ""]
    if not slot.metric or not company:
        cues.append(state["question"])
    target = " ".join(cue for cue in cues if cue)
    cutoff = state.get("as_of_date")
    as_of = date.fromisoformat(cutoff) if cutoff else None
    detail = {
        "filters_applied": {"companies": [requested] if requested else companies,
                            "years": [slot.year] if slot.year else years,
                            "industries": state.get("industries", []), "as_of_date": cutoff},
        "fallback_level": "none", "per_entity_counts": {},
    }
    pinned_doc_id = state.get("document_id") or state.get("fallback_document_id")
    allowed_doc_ids = state.get("allowed_document_ids") or ([pinned_doc_id] if pinned_doc_id else [])
    if state.get("fallback_document_id") or len(state.get("allowed_document_ids") or []) > 1:
        rows = await _search_scoped_documents(
            target, allowed_doc_ids, as_of_date=as_of, top_k=get_settings().retrieve_top_k, detail=detail,
            narrative=state.get("narrative", False),
        )
    else:
        rows = await hybrid_search(
            target, document_id=pinned_doc_id, industries=state.get("industries"),
            as_of_date=as_of, detail=detail,
        )
    allowed_set = set(allowed_doc_ids)
    chunks = state["retrieved"]
    seen = {chunk_identity(c) for c in chunks}
    additions = []
    next_id = max(int(c["citation_id"][1:]) for c in chunks) + 1
    for row in rows:
        if allowed_set and row.get("document_id") not in allowed_set:
            continue
        if not model_allowed(row):
            continue
        if state.get("allowed_document_ids") and row.get("external_text_review", True) is False:
            continue
        key = chunk_identity(row)
        if key not in seen and row["text"].strip():
            seen.add(key)
            additions.append({**row, "citation_id": f"c{next_id + len(additions)}"})
    merged = [*additions, *chunks] if additions else chunks
    step_detail = {
        **detail,
        "new_evidence_count": len(additions),
        "raw_table_hits": sum(r.get("kind") == "raw_table" for r in merged),
        "items": _inspect_items(merged),
    }
    result = {
        "trace": [_step("re_retrieve", started, **step_detail)],
        "re_retrieve_count": 1, "new_evidence_count": len(additions), "partial_result": None,
    }
    if additions:
        # Put new evidence first so the generation context budget cannot discard all of it.
        return {**result, "retrieved": [*additions, *chunks]}
    return {
        **(state.get("partial_result") or {}), **result, "pending_review": None,
        "evidence_gap": "补检未发现新的可核验证据，所问结论仍无法核实。",
    }


def route_after_understand(
    state: RAGState,
) -> Literal["aggregate", "retrieve", "disclosure", "planner", "disclosure_fallback_rag"]:
    """复合多跳走 planner；其余单意图直达 Fast Path（零额外 LLM 规划开销）。"""
    if state.get("use_planner"):
        return "planner"
    if state.get("scope_mismatch"):
        return "disclosure"
    if state.get("narrative"):
        if is_authorized(state.get("disclosure_documents", [])):
            return "disclosure_fallback_rag"
        return "disclosure"
    if state.get("document_id"):
        return "disclosure"
    if state.get("aggregate"):
        return "aggregate"
    return "disclosure" if state.get("disclosure_documents") and not state.get("narrative") else "retrieve"


def route_after_disclosure(
    state: RAGState,
) -> Literal["disclosure_fallback_rag", "__end__"]:
    """仅当已授权原件的结构化查表未命中且未被前置规则拦截时，进入单文档 RAG 回退。"""
    if (state.get("status") == "insufficient"
            and state.get("fallback_eligible") is True):
        return "disclosure_fallback_rag"
    return END


async def disclosure(state: RAGState) -> dict:
    """依据导入的原件作答，计算值和引用均来自已核实的操作数。"""
    from app.rag.documents.query import answer_disclosure

    started = time.perf_counter()
    if state.get("scope_mismatch"):
        return {
            "status": "insufficient", "refusal_reason": "disclosure_evidence_missing",
            "failure_class": "unanswerable", "answer": "", "retrieved": [], "verdicts": [],
            "evidence_gap": "原件仅披露单主体口径，无法核实所问口径。",
            "fallback_eligible": False, "fallback_block_reason": "scope_mismatch",
            "trace": [_step("disclosure", started, accepted=False, fallback_eligible=False,
                            fallback_block_reason="scope_mismatch")],
        }
    if state.get("narrative"):
        return {
            "status": "insufficient", "refusal_reason": "text_review_not_authorized",
            "failure_class": "unanswerable", "answer": "", "retrieved": [], "verdicts": [],
            "evidence_gap": "相关原件未授权外部文本处理，可改用本地精确查数。",
            "fallback_eligible": False, "fallback_block_reason": "unauthorized",
            "trace": [_step("disclosure", started, accepted=False,
                            fallback_eligible=False, fallback_block_reason="unauthorized")],
        }
    if state.get("document_id") and state.get("aggregate"):
        return {
            "status": "insufficient", "refusal_reason": "document_scope_conflict",
            "failure_class": "unanswerable", "answer": "", "retrieved": [], "verdicts": [],
            "evidence_gap": "指定原件无法支持跨报告聚合，请取消原件限定后再查询。",
            "fallback_eligible": False, "fallback_block_reason": "document_scope_conflict",
            "trace": [_step("disclosure", started, accepted=False,
                            fallback_eligible=False,
                            fallback_block_reason="document_scope_conflict")],
        }
    options = {"as_of_date": state["as_of_date"]} if state.get("as_of_date") else {}
    docs = state.get("disclosure_documents", [])
    hybrid = state.get("hybrid_narrative") and is_authorized(docs)
    if hybrid:
        options["separate_narrative"] = True
    result = await answer_disclosure(state["question"], docs, **options)
    result.update(structured_verdicts(result, state["question"]))
    if hybrid and result.get("fallback_block_reason", "") in {
        "", "period_ambiguous", "uncertain_reading", "disclosure_conflict",
        "missing_unit_or_scope", "scope_or_version_ambiguous",
    }:
        result = {**result, "numeric_result": result, "fallback_eligible": True,
                  "status": "insufficient", "refusal_reason": "disclosure_evidence_missing"}
        if result["numeric_result"]["status"] == "done":
            result["evidence_gap"] = "所引材料未说明原因"
            result["answer"] += "所引材料未说明原因。"
    return {**result,
            "trace": [*result.get("trace", []), _step(
        "disclosure", started, accepted=result["status"] == "done",
        gap=result["evidence_gap"],
        fallback_eligible=bool(result.get("fallback_eligible")),
        fallback_block_reason=result.get("fallback_block_reason", ""),
    )]}


async def disclosure_fallback_rag(state: RAGState) -> dict:
    """已授权披露原件的条件式单文档 RAG 回退（严禁跨文档召回与未授权外发）。"""
    started = time.perf_counter()
    docs = state.get("disclosure_documents") or []
    pinned = state.get("document_id")
    authorized_docs = [
        d for d in docs
        if d.get("id") and d.get("metadata", {}).get("external_text_review") is True
    ]
    all_authorized = bool(docs) and len(authorized_docs) == len(docs)
    if pinned:
        pinned_authorized = all_authorized and any(d["id"] == pinned for d in authorized_docs)
        allowed_doc_ids = [pinned] if pinned_authorized else []
    else:
        allowed_doc_ids = (
            list(dict.fromkeys(d["id"] for d in authorized_docs)) if all_authorized else []
        )
    direct = state.get("narrative", False)
    trigger_reason = "narrative_attribution" if direct else (
        state.get("refusal_reason") or "disclosure_evidence_missing"
    )
    evidence_gap = state.get("evidence_gap") or ""
    if not all_authorized or not allowed_doc_ids:
        return {
            "status": "insufficient",
            "refusal_reason": "text_review_not_authorized",
            "failure_class": "unanswerable",
            "answer": "",
            "retrieved": [],
            "verdicts": [],
            "evidence_gap": "相关原件未授权外部文本处理，可改用本地精确查数。",
            "fallback_eligible": False,
            "fallback_block_reason": "unauthorized",
            "trace": [_step(
                "disclosure_fallback_rag", started,
                status="blocked",
                trigger_reason=trigger_reason,
                refusal_reason=trigger_reason,
                evidence_gap=evidence_gap,
                document_id=pinned,
                document_ids=allowed_doc_ids,
                n=0,
            )],
        }
    cutoff = state.get("as_of_date")
    as_of = date.fromisoformat(cutoff) if cutoff else None
    top_k = get_settings().retrieve_top_k
    detail: dict = {}
    rows = await _search_scoped_documents(
        state["question"], allowed_doc_ids, as_of_date=as_of, top_k=top_k, detail=detail,
        narrative=direct or bool(state.get("hybrid_narrative")),
    )
    allowed_set = set(allowed_doc_ids)
    scoped_rows = [row for row in rows if row.get("document_id") in allowed_set]
    hit_count = len(scoped_rows)
    safe_rows = [
        row for row in scoped_rows
        if model_allowed(row) and row.get("external_text_review", True) is not False
    ]
    scoped_doc_id = allowed_doc_ids[0] if len(allowed_doc_ids) == 1 else None
    if hit_count and not safe_rows:
        return {
            "status": "insufficient",
            "refusal_reason": "text_review_not_authorized",
            "failure_class": "unanswerable",
            "answer": "",
            "retrieved": [],
            "verdicts": [],
            "evidence_gap": "相关原件未授权外部文本处理，可改用本地精确查数。",
            "fallback_eligible": False,
            "fallback_block_reason": "unauthorized",
            "trace": [_step(
                "disclosure_fallback_rag", started,
                status="blocked",
                trigger_reason=trigger_reason,
                refusal_reason=trigger_reason,
                evidence_gap=evidence_gap,
                document_id=scoped_doc_id,
                document_ids=allowed_doc_ids,
                n=0,
                **detail,
            )],
        }
    if not safe_rows:
        # Preserve the structured disclosure refusal or verified partial answer when 0 chunks match.
        return {
            "fallback_eligible": False,
            "fallback_block_reason": "fallback_retrieval_empty",
            **({"status": "insufficient", "answer": "", "retrieved": [], "verdicts": [],
                "refusal_reason": "retrieval_empty", "failure_class": "evidence_gap",
                "evidence_gap": "未找到可核实的正文依据。"} if direct else {}),
            "trace": [_step(
                "disclosure_fallback_rag", started,
                status="empty",
                trigger_reason=trigger_reason,
                refusal_reason=trigger_reason,
                evidence_gap=evidence_gap,
                document_id=scoped_doc_id,
                document_ids=allowed_doc_ids,
                n=0,
                strategy=fusion_strategy(),
                **detail,
            )],
        }
    numeric = state.get("numeric_result") or {}
    offset = len(numeric.get("retrieved", [])) if numeric.get("status") == "done" else 0
    for i, item in enumerate(safe_rows, 1 + offset):
        item["citation_id"] = f"c{i}"
    first = safe_rows[0]
    items = _inspect_items(safe_rows)
    detail.update(retrieval_details(items))
    return {
        "status": "running",
        "refusal_reason": "",
        "evidence_gap": "",
        "failure_class": None,
        "answer": "",
        "verdicts": [],
        "retrieved": safe_rows,
        "planner_notes": [],
        "re_retrieve_count": 0,
        "new_evidence_count": 0,
        "fallback_document_id": scoped_doc_id,
        "allowed_document_ids": allowed_doc_ids,
        "trace": [_step(
            "disclosure_fallback_rag", started,
            status="retrieved",
            trigger_reason=trigger_reason,
            refusal_reason=trigger_reason,
            evidence_gap=evidence_gap,
            document_id=scoped_doc_id,
            document_ids=allowed_doc_ids,
            n=len(safe_rows),
            retrieval_strategy=first.get("retrieval_strategy", fusion_strategy()),
            strategy=first.get("retrieval_strategy", fusion_strategy()),
            items=items,
            **detail,
        )],
    }


async def generate(state: RAGState) -> dict:
    """带引用生成：按排名和字符预算选择证据，要求答案带 [cN] 引用编号。"""
    started = time.perf_counter()
    chunks = state.get("retrieved") or []
    if not all(map(model_allowed, chunks)):
        return {
            "status": "insufficient", "refusal_reason": "text_review_not_authorized",
            "failure_class": "unanswerable", "answer": "", "retrieved": [], "verdicts": [],
            "evidence_gap": "相关原件未授权外部文本处理，可改用本地精确查数。",
            "trace": [_step("generate", started, status="skipped")],
        }
    prompt, stats = _build_prompt_with_stats(
        state["question"], chunks, planner_notes=state.get("planner_notes") or [],
        prose_only=bool(state.get("numeric_result")),
    )
    # asyncio.to_thread：OpenAI SDK 是同步阻塞调用，直接 await 会冻结
    # 整个事件循环（真实模式下一次挂起 = 所有并发请求排队至多 60s）。
    answer = await asyncio.to_thread(get_llm().generate, prompt)
    gen_ms = round((time.perf_counter() - started) * 1000, 1)
    out: dict = {
        "draft": answer,
        "trace": [_step("generate", started, answer_len=len(answer), **stats)],
    }
    if plan := state.get("plan"):
        out["plan"] = update_plan_step(plan, "synthesize", status="done", latency_ms=gen_ms)
    return out


async def review_answer(state: RAGState) -> dict:
    chunks = state.get("retrieved") or []
    question = state["question"]
    result = await finalize_answer(
        question,
        state.get("draft", ""),
        chunks,
        _build_prompt(question, chunks, planner_notes=state.get("planner_notes") or [],
                      prose_only=bool(state.get("numeric_result"))),
        previous=state.get("pending_review"),
        prose_only=bool(state.get("numeric_result")),
        allow_retrieve=not state.get("re_retrieve_count") and not state.get("numeric_result"),
        new_evidence_count=state.get("new_evidence_count", 0),
    )
    if pending := result.pop("pending_review", None):
        trace = result.pop("trace")
        trace[0]["detail"].update(status="running", re_retrieved=True)
        return {"pending_review": pending, "partial_result": result, "trace": trace}
    if numeric := state.get("numeric_result"):
        if numeric["status"] == "done":
            result["answer"] = numeric["answer"] + "\n" + result["answer"]
            result["retrieved"] = numeric["retrieved"] + result["retrieved"]
            result["verdicts"] = numeric["verdicts"] + result["verdicts"]
        elif result["refusal_reason"] != "answer_review_unavailable":
            result["verdicts"].extend(v for v in numeric["verdicts"] if not v["supported"])
            gap = numeric.get("evidence_gap") or "所问数值无法核实"
            result.update(status="insufficient", failure_class="evidence_gap", evidence_gap=gap,
                          refusal_reason="disclosure_evidence_missing", answer=result["answer"] + "\n" + gap)
        for i, verdict in enumerate(result["verdicts"], 1):
            verdict["claim_id"] = f"clm-{i}"
    if (result["retrieved"] and all(c.get("scope") == "single_entity" for c in result["retrieved"])
            and "单主体口径" not in result["answer"]):
        result["answer"] = "单主体口径下，" + result["answer"]
    out = {**result, "pending_review": None}
    if result.get("status") != "done" and (plan := state.get("plan")):
        out["plan"] = update_plan_step(plan, "synthesize", status="failed")
    return out


def _build_prompt(
    question: str, chunks: list[dict], *, planner_notes: list[str] | None = None,
    prose_only: bool = False,
) -> str:
    """构造带引用的生成 prompt。证据区用 [cN] 编号，与答案引用约定一致。"""
    return _build_prompt_with_stats(question, chunks, planner_notes=planner_notes, prose_only=prose_only)[0]


def _build_prompt_with_stats(
    question: str, chunks: list[dict], *, planner_notes: list[str] | None = None,
    prose_only: bool = False,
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
    ]
    if prose_only or narrative_intent(question) == "pure":
        lines[2] = ("请用原文明确披露的驱动因素、政策或业务描述回答，每句附上 [cN] 引用。"
                    "不得用数字变化代替原因，不得推断未披露的因果关系。")
        if prose_only:
            lines[2] += "数字部分由查表单独核验，本段只回答文字部分，不要输出金额或百分比。"
    if planner_notes:
        lines.append("已由确定性 SQL/Decimal 步骤核实的中间结果（请严格沿用数值与引用）：")
        lines.extend(f"- {note}" for note in planner_notes)
        lines.append("")
    lines.append("证据（回答必须引用编号，数字仅可直接引用或由引证的操作数复算）：")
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


def build_rag_graph() -> CompiledStateGraph:
    """组装问答状态机。"""
    builder = StateGraph(RAGState)
    builder.add_node("understand_query", understand_query)
    builder.add_node("plan", plan_node)
    builder.add_node("aggregate", aggregate_node)
    builder.add_node("disclosure", disclosure)
    builder.add_node("disclosure_fallback_rag", disclosure_fallback_rag)
    builder.add_node("retrieve", retrieve)
    builder.add_node("re_retrieve", re_retrieve)
    builder.add_node("generate", generate)
    builder.add_node("review_answer", review_answer)

    builder.add_edge(START, "understand_query")
    builder.add_conditional_edges(
        "understand_query",
        route_after_understand,
        {
            "aggregate": "aggregate",
            "retrieve": "retrieve",
            "disclosure": "disclosure",
            "planner": "plan",
            "disclosure_fallback_rag": "disclosure_fallback_rag",
        },
    )
    builder.add_conditional_edges(
        "disclosure",
        route_after_disclosure,
        ["disclosure_fallback_rag", END],
    )
    builder.add_conditional_edges(
        "disclosure_fallback_rag",
        lambda s: "generate" if s.get("status") == "running" and s.get("retrieved") else END,
        ["generate", END],
    )
    builder.add_edge("aggregate", END)
    builder.add_conditional_edges(
        "plan", lambda s: END if s.get("status") == "insufficient" else "generate",
        [END, "generate"],
    )
    builder.add_conditional_edges(
        "retrieve", lambda s: END if s.get("status") == "insufficient" else "generate",
        [END, "generate"],
    )
    builder.add_conditional_edges(
        "generate", lambda s: END if s.get("status") == "insufficient" else "review_answer",
        [END, "review_answer"],
    )
    builder.add_conditional_edges(
        "review_answer", lambda s: "re_retrieve" if s.get("pending_review") else END,
        ["re_retrieve", END],
    )
    builder.add_conditional_edges(
        "re_retrieve", lambda s: "generate" if s.get("new_evidence_count") else END,
        ["generate", END],
    )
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


async def ask(question: str, session_id: str = "default", document_id: str | None = None,
              as_of_date: str | None = None) -> dict:
    """问一次：驱动状态机跑到底，返回最终状态（含拒答）。"""
    graph = get_rag_graph()
    final = await graph.ainvoke(
        {
            "question": question,
            "document_id": document_id,
            "as_of_date": as_of_date,
            "session_id": session_id,
            "status": "running",
            "retry_count": 0,
        }
    )
    return final
