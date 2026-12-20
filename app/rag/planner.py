"""Lightweight Pydantic DAG Planner for multi-intent and multi-hop financial queries.

Simple single-intent queries stay on the zero-LLM Fast Path (disclosure / aggregate / retrieve).
Only composite or multi-hop queries enter this module, where a strict whitelist DAG
(<= 3 steps, operators in {fact_lookup, sql_aggregate, financial_calc, hybrid_retrieve,
synthesize}) orchestrates deterministic SQL/Decimal steps and parallel fan-out retrieval
before handing off to the unified generator + Reviewer.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from app.core.config import get_settings
from app.core.logging import get_logger
from app.rag.aggregate import (
    AGG_OPERATIONS,
    METRIC_PATTERNS,
    RANK_MAP,
    TOP_N_RE,
    YEAR_RE,
    AggregateSpec,
    answer_aggregate,
    detect_aggregate,
)
from app.rag.documents.query import answer_disclosure
from app.rag.evidence import chunk_identity, model_allowed
from app.rag.llm import get_llm
from app.rag.retrieve import hybrid_search, mentioned, query_years
from app.rag.units import MONEY_CODES, converted_value, normalize_fact

log = get_logger("planner")

PlanOp = Literal[
    "fact_lookup", "sql_aggregate", "financial_calc", "hybrid_retrieve", "synthesize",
]

_AGG_CUE = re.compile(
    "|".join([*AGG_OPERATIONS.values(), TOP_N_RE.pattern]),
    re.IGNORECASE,
)
_CAUSE_OR_QUAL = re.compile(
    r"为什么|为何|原因|归因|领先|分析|总结|竞争格局|主要风险|风险提示|经营策略|业务模式|优势"
)
_OPEN_SUMMARY = re.compile(
    r"(?:同时|并且|并|以及).*(?:总结|分析|格局|主要风险|风险提示|竞争优势|经营策略)"
    r"|竞争格局.*风险|主要风险"
)
_COMPARE = re.compile(r"对比|比较|谁更高|谁更低|哪个更高|更高|更低")
_SEGMENT_SHARE = re.compile(r"业务.*(?:占比|比例|比重)|(?:占比|比例|比重).*业务")
_STEP_ID_RE = re.compile(r"^s[1-3]$")
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")
_CIT_TOKEN_RE = re.compile(r"\[(c\d+)\]")


class PlanStepSpec(BaseModel):
    step_id: str = Field(pattern=r"^s[1-3]$")
    op: PlanOp
    description: str = Field(min_length=1, max_length=200)
    depends_on: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)


class ExecutionPlanSpec(BaseModel):
    mode: Literal["planner"] = "planner"
    steps: list[PlanStepSpec] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def validate_dag(self) -> ExecutionPlanSpec:
        seen: dict[str, PlanOp] = {}
        for step in self.steps:
            if step.step_id in seen:
                raise ValueError(f"duplicate step_id: {step.step_id}")
            for dep in step.depends_on:
                if dep not in seen:
                    raise ValueError(f"step {step.step_id} depends on unknown/forward step {dep}")
            if step.op == "financial_calc":
                ref = step.params.get("operands")
                if not isinstance(ref, str) or not re.fullmatch(r"\$s[1-3]\.operands", ref):
                    raise ValueError("financial_calc requires an upstream operands reference")
                producer = ref[1:3]
                if (producer not in step.depends_on
                        or seen.get(producer) not in {"fact_lookup", "sql_aggregate"}):
                    raise ValueError("operands must come from a declared financial dependency")
            seen[step.step_id] = step.op
        return self


@dataclass(frozen=True)
class QuerySignals:
    """Extracted query features shared between routing gate and deterministic planner."""

    question: str
    document_id: str | None
    industries: tuple[str, ...]
    aggregate_spec: AggregateSpec | None
    disclosure_documents: tuple[dict[str, Any], ...]
    years: tuple[int, ...]
    metrics: tuple[str, ...]
    doc_companies: tuple[str, ...]
    has_agg_cue: bool
    has_industry_scope: bool


def _metrics_in(question: str) -> list[str]:
    """Return canonical metric names ordered by earliest appearance in the question."""
    q = question.casefold()
    found: list[tuple[int, str]] = []
    for canonical, aliases in METRIC_PATTERNS:
        positions = [pos for alias in aliases if (pos := q.find(alias)) >= 0]
        if positions:
            found.append((min(positions), canonical))
    found.sort(key=lambda item: item[0])
    return [canonical for _, canonical in found]


def _mentions_other_entity(question: str, matched_companies: tuple[str, ...]) -> bool:
    """Return True if a comparison query names another entity beyond matched disclosures."""
    stripped = question
    for name in sorted(matched_companies, key=len, reverse=True):
        stripped = re.sub(re.escape(name), " ", stripped, flags=re.IGNORECASE)
    return bool(
        re.search(
            r"(?:和|与)\s*[一-龥A-Za-z]{2,8}(?:(?:19|20)\d{2}年|的?(?:营收|营业收入|净利润|毛利率))",
            stripped,
        )
    )


def _analyze_query(
    question: str,
    *,
    document_id: str | None = None,
    industries: list[str] | None = None,
    aggregate_spec: AggregateSpec | None = None,
    disclosure_documents: list[dict[str, Any]] | None = None,
) -> QuerySignals:
    q = question.strip()
    docs = tuple(disclosure_documents or ())
    inds = tuple(industries or ())
    years = tuple(dict.fromkeys(int(y) for y in YEAR_RE.findall(q)))
    metrics = tuple(_metrics_in(q))
    doc_companies = tuple(dict.fromkeys(d["company"] for d in docs if d.get("company")))
    return QuerySignals(
        question=q,
        document_id=document_id,
        industries=inds,
        aggregate_spec=aggregate_spec,
        disclosure_documents=docs,
        years=years,
        metrics=metrics,
        doc_companies=doc_companies,
        has_agg_cue=bool(_AGG_CUE.search(q)),
        has_industry_scope=bool(inds or re.search(r"行业", q)),
    )


def should_use_planner(
    question: str,
    *,
    document_id: str | None = None,
    industries: list[str] | None = None,
    aggregate_spec: AggregateSpec | None = None,
    disclosure_documents: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True only for genuinely composite / multi-hop queries.

    Simple single-intent queries return False to stay on the zero-LLM Fast Path.
    """
    sig = _analyze_query(
        question,
        document_id=document_id,
        industries=industries,
        aggregate_spec=aggregate_spec,
        disclosure_documents=disclosure_documents,
    )
    q = sig.question

    if sig.document_id:
        return bool(_OPEN_SUMMARY.search(q) and sig.metrics)

    # 1. Multi-hop / multi-dimensional industry aggregate
    if sig.has_agg_cue and sig.has_industry_scope and (
        len(sig.years) > 1
        or len(sig.metrics) > 1
        or len(sig.industries) > 1
        or bool(_CAUSE_OR_QUAL.search(q))
        or bool(_SEGMENT_SHARE.search(q))
        or bool(sig.doc_companies)
        or (sig.aggregate_spec is None and bool(re.search(r"哪个行业", q)))
    ):
        return True

    # 2. Multi-company disclosure or cross-stack (disclosure vs corpus) comparison
    if len(sig.doc_companies) >= 2 and _COMPARE.search(q):
        return True
    if (
        len(sig.doc_companies) == 1
        and _COMPARE.search(q)
        and _mentions_other_entity(q, sig.doc_companies)
    ):
        return True

    # 3. Hybrid disclosure numeric + open qualitative summary / multi-clause query
    if sig.doc_companies and sig.metrics:
        if _OPEN_SUMMARY.search(q):
            return True
        if "各是多少" in q and (sig.has_agg_cue or re.search(r"哪个行业", q)):
            return True

    return False


def _deterministic_plan(sig: QuerySignals) -> ExecutionPlanSpec:
    """Build a valid <=3-step whitelist DAG deterministically without LLM calls."""
    q = sig.question
    industries = list(sig.industries)
    years = list(sig.years)
    metrics = list(sig.metrics)
    doc_companies = list(sig.doc_companies)

    # Case A: Disclosure + separate industry aggregate or open qualitative summary
    if doc_companies and (_OPEN_SUMMARY.search(q) or (sig.has_agg_cue and sig.has_industry_scope)):
        s1_desc = f"查询{doc_companies[0]}的精确披露指标"
        if sig.has_agg_cue and sig.has_industry_scope:
            s2 = PlanStepSpec(
                step_id="s2",
                op="sql_aggregate",
                description="执行行业聚合统计以核对排名位置",
                depends_on=[],
                params={"question": q, "industries": industries, "years": years, "metrics": metrics},
            )
        else:
            s2 = PlanStepSpec(
                step_id="s2",
                op="hybrid_retrieve",
                description=f"检索{doc_companies[0]}竞争格局与风险等定性描述",
                depends_on=[],
                params={"query": q, "companies": doc_companies},
            )
        return ExecutionPlanSpec(
            mode="planner",
            steps=[
                PlanStepSpec(
                    step_id="s1",
                    op="fact_lookup",
                    description=s1_desc,
                    depends_on=[],
                    params={"question": q, "companies": doc_companies[:1]},
                ),
                s2,
                PlanStepSpec(
                    step_id="s3",
                    op="synthesize",
                    description="综合披露精确值与补充证据并进入统一审核",
                    depends_on=["s1", "s2"],
                    params={},
                ),
            ],
        )

    # Case B: Multi-company disclosure or cross-stack comparison
    if doc_companies and _COMPARE.search(q):
        agg = sig.aggregate_spec
        if agg and agg.direction == "compare" and len(doc_companies) >= 2:
            s1 = PlanStepSpec(
                step_id="s1",
                op="sql_aggregate",
                description="执行多主体规范 SQL 对比查询并校验覆盖率",
                depends_on=[],
                params={
                    "question": q,
                    "companies": list(agg.companies),
                    "direction": "compare",
                    "years": [agg.year],
                    "metrics": [agg.metric],
                    "scope": agg.scope,
                    "currency": agg.currency,
                },
            )
        else:
            s1 = PlanStepSpec(
                step_id="s1",
                op="fact_lookup",
                description="并行获取多主体可比财务披露与研报事实",
                depends_on=[],
                params={"question": q, "companies": doc_companies, "cross_stack": True},
            )
        return ExecutionPlanSpec(
            mode="planner",
            steps=[
                s1,
                PlanStepSpec(
                    step_id="s2",
                    op="financial_calc",
                    description="按同币种 Decimal 规则对比各主体数值与差额",
                    depends_on=["s1"],
                    params={"operands": "$s1.operands"},
                ),
                PlanStepSpec(
                    step_id="s3",
                    op="synthesize",
                    description="合并确定性对比结果与原文引用并审核",
                    depends_on=["s1", "s2"],
                    params={},
                ),
            ],
        )

    # Case C: Multi-dimensional aggregate (multi-year / multi-metric / multi-industry)
    if sig.has_agg_cue and sig.has_industry_scope:
        needs_followup_retrieve = bool(
            _CAUSE_OR_QUAL.search(q)
            or _SEGMENT_SHARE.search(q)
            or (len(metrics) > 1 and not re.search(r"分别是哪家|各是哪家", q))
        )
        if needs_followup_retrieve:
            return ExecutionPlanSpec(
                mode="planner",
                steps=[
                    PlanStepSpec(
                        step_id="s1",
                        op="sql_aggregate",
                        description="执行规范 SQL 聚合定位目标排名公司",
                        depends_on=[],
                        params={
                            "question": q,
                            "industries": industries,
                            "years": years[:1],
                            "metrics": metrics[:1],
                        },
                    ),
                    PlanStepSpec(
                        step_id="s2",
                        op="hybrid_retrieve",
                        description="按首步赢家并行检索归因、次级指标或分部明细",
                        depends_on=["s1"],
                        params={"companies": "$s1.companies", "query": q, "years": years},
                    ),
                    PlanStepSpec(
                        step_id="s3",
                        op="synthesize",
                        description="合并结构化排名与原文归因并统一审核",
                        depends_on=["s1", "s2"],
                        params={},
                    ),
                ],
            )
        return ExecutionPlanSpec(
            mode="planner",
            steps=[
                PlanStepSpec(
                    step_id="s1",
                    op="sql_aggregate",
                    description="并行执行多年份/多指标/多行业规范 SQL 聚合",
                    depends_on=[],
                    params={
                        "question": q,
                        "industries": industries,
                        "years": years,
                        "metrics": metrics,
                        "fanout": True,
                    },
                ),
                PlanStepSpec(
                    step_id="s2",
                    op="synthesize",
                    description="汇总各维度确定性排名与覆盖率披露并审核",
                    depends_on=["s1"],
                    params={},
                ),
            ],
        )

    # Fallback safe 2-step plan: constrained hybrid retrieve -> synthesize
    return ExecutionPlanSpec(
        mode="planner",
        steps=[
            PlanStepSpec(
                step_id="s1",
                op="hybrid_retrieve",
                description="执行受约束混合检索收集全部关联证据",
                depends_on=[],
                params={"query": q, "companies": doc_companies, "years": years},
            ),
            PlanStepSpec(
                step_id="s2",
                op="synthesize",
                description="基于核验片段综合回答并进入审核",
                depends_on=["s1"],
                params={},
            ),
        ],
    )


def _planner_prompt(question: str, industries: list[str], companies: list[str]) -> str:
    return (
        "你是金融问答执行规划器。仅输出合法 JSON 对象，字段如下：\n"
        '{"mode":"planner","steps":[{"step_id":"s1","op":"sql_aggregate|fact_lookup|'
        'financial_calc|hybrid_retrieve|synthesize","description":"中文步骤描述",'
        '"depends_on":[],"params":{}}]}\n'
        "各算子支持的 params 键：\n"
        '- sql_aggregate: {"industries":[str],"years":[int],"metrics":[str],'
        '"companies":[str],"direction":"max|min|top|avg|sum|count|compare","fanout":bool}\n'
        '- fact_lookup: {"companies":[str],"question":str,"cross_stack":bool}\n'
        '- financial_calc: {"operands":"$s1.operands"}\n'
        '- hybrid_retrieve: {"companies":"$s1.companies"|[str],"query":str,"years":[int]}\n'
        "- synthesize: {}\n"
        "约束：mode 必须为 planner；最多 3 步；禁止生成 SQL 或代码；数值聚合/排序/计算必须使用 "
        "sql_aggregate / fact_lookup / financial_calc；最后一步必须是 synthesize。\n"
        f"已知行业：{industries or ['未指定']}；已知披露公司：{companies or ['未指定']}\n"
        f"问题：{question}"
    )


async def build_execution_plan(
    question: str,
    *,
    industries: list[str],
    disclosure_documents: list[dict[str, Any]],
    aggregate_spec: AggregateSpec | None = None,
) -> ExecutionPlanSpec:
    """Create a strictly validated <=3-step ExecutionPlanSpec.

    In real LLM mode, asks the lightweight planner LLM for structured JSON and validates
    it with Pydantic; falls back to the deterministic planner on any schema violation.
    """
    sig = _analyze_query(
        question,
        industries=industries,
        aggregate_spec=aggregate_spec,
        disclosure_documents=disclosure_documents,
    )
    fallback = _deterministic_plan(sig)
    if get_settings().llm_mode != "real":
        return fallback

    prompt = _planner_prompt(question, list(sig.industries), list(sig.doc_companies))
    try:
        raw = await asyncio.to_thread(
            get_llm().generate, prompt, response_format={"type": "json_object"},
        )
        cleaned = _FENCE_RE.sub("", raw.strip())
        parsed = ExecutionPlanSpec.model_validate_json(cleaned)
        if parsed.mode != "planner" or parsed.steps[-1].op != "synthesize":
            return fallback
        # fact_lookup 只查已选披露原件。没有原件时由确定性计划按 SQL 赢家检索研报。
        if not disclosure_documents and any(
            step.op == "fact_lookup" and not step.params.get("cross_stack")
            for step in parsed.steps
        ):
            return fallback
        return parsed
    except (ValidationError, ValueError, TypeError, RuntimeError) as exc:
        log.warning("planner.llm_fallback", extra={"context": {"error": type(exc).__name__}})
        return fallback


def update_plan_step(
    plan: dict[str, Any] | None,
    op: PlanOp,
    *,
    status: Literal["pending", "running", "done", "failed", "skipped"],
    latency_ms: float | None = None,
) -> dict[str, Any] | None:
    """Return a shallow-copied plan payload with matching step op updated."""
    if not plan:
        return plan
    updated_steps: list[dict[str, Any]] = []
    for step in plan.get("steps", []):
        if step.get("op") == op:
            patch: dict[str, Any] = {**step, "status": status}
            if latency_ms is not None:
                patch["latency_ms"] = latency_ms
            updated_steps.append(patch)
        else:
            updated_steps.append(step)
    return {**plan, "steps": updated_steps}


def _build_agg_specs(
    params: dict[str, Any], question: str, vocabulary: tuple[str, ...],
) -> list[AggregateSpec]:
    """Expand multi-year / multi-metric / multi-industry params into AggregateSpecs."""
    companies = tuple(params.get("companies") or ())
    years = [int(y) for y in (params.get("years") or query_years(question))]
    metrics = list(params.get("metrics") or _metrics_in(question))
    inds = list(params.get("industries") or mentioned(question, vocabulary))
    if not inds and companies:
        inds = ["指定公司"]
    elif not inds and re.search(r"所有行业|全行业|全部行业|各个?行业|哪个行业", question):
        inds = ["所有行业"]
    if not years or not metrics or not inds:
        single = detect_aggregate(question, vocabulary, companies=companies)
        return [single] if single else []

    base_spec = detect_aggregate(question, vocabulary, companies=companies)
    direction = str(params.get("direction") or "") or (
        base_spec.direction
        if base_spec
        else next(
            (key for key, pat in AGG_OPERATIONS.items() if re.search(pat, question, re.IGNORECASE)),
            "max",
        )
    )
    top_match = TOP_N_RE.search(question)
    top_n = 1
    if top_match and direction not in {"compare", "avg", "sum", "count"}:
        top_n = int(top_match[1]) if top_match[1].isdigit() else RANK_MAP[top_match[1]]
        if direction != "min":
            direction = "top"
    scope = str(params.get("scope") or (base_spec.scope if base_spec else "合并"))
    currency = params.get("currency", base_spec.currency if base_spec else None)

    specs: list[AggregateSpec] = []
    if params.get("fanout"):
        for ind in inds[:3]:
            for yr in years[:2]:
                for met in metrics[:2]:
                    specs.append(AggregateSpec(
                        industry=ind, year=yr, metric=met, direction=direction, top_n=top_n,
                        scope=scope, period_kind="point" if met == "总资产" else "annual",
                        currency=currency, companies=companies,
                    ))
    else:
        specs.append(AggregateSpec(
            industry=inds[0], year=years[0], metric=metrics[0], direction=direction, top_n=top_n,
            scope=scope, period_kind="point" if metrics[0] == "总资产" else "annual",
            currency=currency, companies=companies,
        ))
    return specs[:4]


def _is_step_ref(value: Any) -> bool:
    if not (isinstance(value, str) and value.startswith("$") and "." in value):
        return False
    step_id, _, _ = value[1:].partition(".")
    return bool(_STEP_ID_RE.match(step_id))


def _resolve_ref(value: Any, outputs: dict[str, dict[str, Any]]) -> Any:
    """Resolve `$s1.companies` / `$s1.operands` references from completed steps."""
    if _is_step_ref(value):
        step_id, _, field = value[1:].partition(".")
        if step_id in outputs:
            return outputs[step_id].get(field, [])
        return []
    return value


def _compare_operands_decimal(operands: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic Decimal comparison across verified operands of the same currency."""
    if len(operands) < 2:
        return {"summary": "", "comparable": False, "conflict": "insufficient_operands"}
    normalized: list[tuple[str, Decimal, str, str, str]] = []
    currencies: set[str] = set()
    for op in operands:
        try:
            code, val = normalize_fact({"value": op["value"], "unit": op["unit"]})
        except ValueError:
            return {"summary": "", "comparable": False, "conflict": "invalid_operand"}
        if code is None or val is None:
            return {"summary": "", "comparable": False, "conflict": "invalid_operand"}
        currencies.add(code)
        normalized.append((op["label"], val, code, str(op["value"]), str(op["unit"])))
    if len(currencies) != 1:
        return {
            "summary": "涉及不同币种披露，禁止无汇率直接跨币种比较。",
            "comparable": False,
            "conflict": "cross_currency",
        }
    ranked = sorted(normalized, key=lambda item: item[1], reverse=True)
    top_label, top_val, code, top_raw, top_unit = ranked[0]
    bot_label, bot_val, _, bot_raw, bot_unit = ranked[-1]
    if top_val == bot_val:
        return {
            "summary": f"{top_label}（{top_raw}{top_unit}）与{bot_label}（{bot_raw}{bot_unit}）数值相同。",
            "comparable": True,
            "conflict": None,
        }
    diff_text = ""
    if code in MONEY_CODES:
        bot_in_top = converted_value({"value": bot_raw, "unit": bot_unit}, top_unit)
        diff = Decimal(top_raw) - bot_in_top
        diff_str = format(diff.normalize(), "f")
        diff_text = f"，高出 {diff_str}{top_unit}"
    return {
        "summary": (
            f"经同币种确定性比较，{top_label}（{top_raw}{top_unit}）高于"
            f"{bot_label}（{bot_raw}{bot_unit}）{diff_text}。"
        ),
        "comparable": True,
        "conflict": None,
    }


def effective_operand_chunk(chunks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the unique effective (restated-preferred) operand chunk; fail closed on conflict."""
    valid: list[tuple[dict[str, Any], str, Decimal]] = []
    for chunk in chunks:
        op = chunk.get("operand")
        if not op:
            continue
        try:
            code, val = normalize_fact({"value": op["value"], "unit": op["unit"]})
        except ValueError:
            return None
        if code is None or val is None:
            return None
        valid.append((chunk, code, val))
    if not valid:
        return None

    originals = [item for item in valid if not item[0].get("is_restated")]
    changes = [item for item in valid if item[0].get("is_restated")]

    # Equal-rank un-superseded conflicts among original disclosures must fail closed.
    if len({(code, val) for _, code, val in originals}) > 1:
        return None
    if not changes:
        return originals[0][0]

    def filed(item: tuple[dict[str, Any], str, Decimal]) -> str:
        return str(item[0].get("filing_date") or "")

    # Cross-document restatement without date against a dated original is ambiguous.
    if any(
        orig[0].get("document_id") != chg[0].get("document_id")
        for orig in originals if filed(orig)
        for chg in changes if not filed(chg)
    ):
        return None
    if len({(code, val) for _, code, val in changes}) > 1 and not all(map(filed, changes)):
        return None
    latest_change = max(map(filed, changes))
    latest_orig = max(map(filed, originals), default="")
    if latest_change and latest_orig and latest_change < latest_orig:
        return None
    winners = [item for item in changes if filed(item) == latest_change]
    if len({(code, val) for _, code, val in winners}) != 1:
        return None
    return winners[0][0]


def _dedupe_and_renumber(
    chunks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[tuple, str]]:
    key_to_cid: dict[tuple, str] = {}
    out: list[dict[str, Any]] = []
    for chunk in chunks:
        key = chunk_identity(chunk)
        if key in key_to_cid:
            continue
        cid = f"c{len(out) + 1}"
        key_to_cid[key] = cid
        out.append({**chunk, "citation_id": cid})
    return out, key_to_cid


def _single_company_lookup_query(
    company: str, lookup_q: str, all_companies: list[str],
) -> str:
    """Strip cross-company comparison cues so single-company disclosure lookup succeeds."""
    if len(all_companies) <= 1 and not _COMPARE.search(lookup_q):
        return lookup_q
    q = _COMPARE.sub(" ", lookup_q)
    for other in sorted(all_companies, key=len, reverse=True):
        if other and other.casefold() != company.casefold():
            q = re.sub(re.escape(other), " ", q, flags=re.IGNORECASE)
    return " ".join(q.split())


def _remap_note_citations(
    note: str,
    local_chunks: list[dict[str, Any]],
    key_to_cid: dict[tuple, str],
) -> str:
    if not local_chunks or "[" not in note:
        return note
    local_to_global = {
        str(c["citation_id"]): key_to_cid[chunk_identity(c)]
        for c in local_chunks
        if c.get("citation_id") and chunk_identity(c) in key_to_cid
    }
    if not local_to_global:
        return note
    return _CIT_TOKEN_RE.sub(
        lambda m: f"[{local_to_global.get(m[1], m[1])}]",
        note,
    )


async def execute_plan(
    plan: ExecutionPlanSpec,
    *,
    question: str,
    industries: list[str],
    industry_vocabulary: tuple[str, ...],
    disclosure_documents: list[dict[str, Any]],
    document_id: str | None = None,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Execute all non-synthesize DAG steps with parallel fan-out and deterministic math."""
    cutoff_date = date.fromisoformat(as_of_date) if as_of_date else None
    outputs: dict[str, dict[str, Any]] = {}
    failed_steps: set[str] = set()
    step_records: dict[str, dict[str, Any]] = {
        s.step_id: {
            "step_id": s.step_id,
            "op": s.op,
            "description": s.description,
            "status": "pending",
        }
        for s in plan.steps
    }
    collected_chunks: list[dict[str, Any]] = []
    raw_notes: list[tuple[str, list[dict[str, Any]]]] = []
    coverage_disclosure: dict[str, Any] | None = None
    retrieval_detail: dict[str, Any] = {}
    plan_refusal_reason: str = ""
    plan_evidence_gap: str = ""
    if document_id:
        disclosure_documents = [d for d in disclosure_documents if d["id"] == document_id]
        if any(s.op == "sql_aggregate" for s in plan.steps):
            for record in step_records.values():
                record["status"] = "skipped"
            return {
                "plan": {"mode": plan.mode, "steps": list(step_records.values())},
                "retrieved": [], "planner_notes": [], "coverage_disclosure": None,
                "retrieval_detail": {}, "refusal_reason": "document_scope_conflict",
                "evidence_gap": "指定原件无法支持跨报告聚合，请取消原件限定后再查询。",
            }
    search_slots = asyncio.Semaphore(4)

    async def run_one(step: PlanStepSpec) -> None:
        nonlocal coverage_disclosure, plan_refusal_reason, plan_evidence_gap
        if any(dep in failed_steps for dep in step.depends_on):
            step_records[step.step_id]["status"] = "skipped"
            failed_steps.add(step.step_id)
            outputs[step.step_id] = {}
            return

        started = time.perf_counter()
        step_records[step.step_id]["status"] = "running"
        try:
            if step.op == "sql_aggregate":
                specs = _build_agg_specs(step.params, question, industry_vocabulary)
                agg_results = await asyncio.gather(*(
                    answer_aggregate(s, as_of_date=cutoff_date) for s in specs
                ))
                companies_found: list[str] = []
                step_operands: list[dict[str, Any]] = []
                step_hits = 0
                for res in agg_results:
                    if not res:
                        continue
                    if res.get("coverage_disclosure") and coverage_disclosure is None:
                        coverage_disclosure = res["coverage_disclosure"]
                    if res.get("refusal_reason"):
                        if not plan_refusal_reason:
                            plan_refusal_reason = str(res["refusal_reason"])
                            plan_evidence_gap = str(res.get("evidence_gap") or res.get("answer") or "")
                        continue
                    sub_chunks = list(res.get("retrieved") or [])
                    if res.get("answer") and sub_chunks:
                        raw_notes.append((str(res["answer"]), sub_chunks))
                        step_hits += 1
                    for chunk in sub_chunks:
                        collected_chunks.append(chunk)
                        if chunk.get("company") and chunk["company"] not in companies_found:
                            companies_found.append(chunk["company"])
                        if op := chunk.get("operand"):
                            step_operands.append(op)
                outputs[step.step_id] = {
                    "companies": companies_found,
                    "operands": step_operands,
                }
                if step_hits > 0:
                    step_records[step.step_id]["status"] = "done"
                else:
                    step_records[step.step_id]["status"] = "failed"
                    failed_steps.add(step.step_id)

            elif step.op == "fact_lookup":
                raw_target = step.params.get("companies", [])
                target_companies = _resolve_ref(raw_target, outputs)
                lookup_q = str(step.params.get("question") or question)
                by_company: dict[str, list[dict[str, Any]]] = {}
                for doc in disclosure_documents:
                    if doc.get("company"):
                        by_company.setdefault(doc["company"], []).append(doc)
                lookup_tasks = []
                lookup_labels: list[str] = []
                selected_companies = list(target_companies or by_company.keys())
                for comp in selected_companies:
                    if comp in by_company:
                        opts = {"as_of_date": as_of_date} if as_of_date else {}
                        sub_q = _single_company_lookup_query(comp, lookup_q, selected_companies)
                        lookup_tasks.append(answer_disclosure(sub_q, by_company[comp], **opts))
                        lookup_labels.append(comp)
                results = await asyncio.gather(*lookup_tasks) if lookup_tasks else []
                step_operands = []
                found_companies: list[str] = []
                step_added_chunks = 0
                for comp, res in zip(lookup_labels, results, strict=True):
                    if res.get("status") != "done":
                        continue
                    chunks_for_comp = list(res.get("retrieved") or [])
                    if res.get("answer") and chunks_for_comp:
                        raw_notes.append((str(res["answer"]), chunks_for_comp))
                        found_companies.append(comp)
                    collected_chunks.extend(chunks_for_comp)
                    step_added_chunks += len(chunks_for_comp)
                    if best := effective_operand_chunk(chunks_for_comp):
                        op = best["operand"]
                        label = str(op.get("label", ""))
                        if comp and comp not in label:
                            op = {**op, "label": f"{comp}{label}"}
                        step_operands.append(op)
                if step.params.get("cross_stack"):
                    detail: dict[str, Any] = {}
                    extra = await hybrid_search(
                        lookup_q,
                        industries=industries or None,
                        document_id=document_id,
                        as_of_date=cutoff_date,
                        detail=detail,
                    )
                    retrieval_detail.update(detail)
                    collected_chunks.extend(extra)
                    step_added_chunks += len(extra)
                outputs[step.step_id] = {
                    "companies": found_companies,
                    "operands": step_operands,
                }
                if found_companies or step_added_chunks:
                    step_records[step.step_id]["status"] = "done"
                else:
                    step_records[step.step_id]["status"] = "failed"
                    failed_steps.add(step.step_id)

            elif step.op == "financial_calc":
                producer = step.params["operands"][1:3]
                operands = outputs[producer]["operands"]
                calc = _compare_operands_decimal(operands if isinstance(operands, list) else [])
                outputs[step.step_id] = calc
                if calc["conflict"] == "cross_currency":
                    step_records[step.step_id]["status"] = "failed"
                    failed_steps.add(step.step_id)
                    plan_refusal_reason = "cross_currency_incomparable"
                    plan_evidence_gap = str(calc["summary"])
                elif calc["comparable"]:
                    raw_notes.append((str(calc["summary"]), []))
                    step_records[step.step_id]["status"] = "done"
                else:
                    step_records[step.step_id]["status"] = "skipped"

            elif step.op == "hybrid_retrieve":
                raw_companies = step.params.get("companies", [])
                is_ref = _is_step_ref(raw_companies)
                resolved = _resolve_ref(raw_companies, outputs)
                target_companies = resolved if isinstance(resolved, list) else []
                query_text = str(step.params.get("query") or question)

                # Fail closed: if a step explicitly depends on $sN.companies and resolved empty,
                # never silently broaden into an unfiltered full-corpus search.
                if is_ref and not target_companies:
                    step_records[step.step_id]["status"] = "failed"
                    failed_steps.add(step.step_id)
                    outputs[step.step_id] = {"chunk_count": 0}
                    return

                step_added = 0
                if target_companies:
                    targets = list(dict.fromkeys(target_companies))
                    per_details: dict[str, dict] = {company: {} for company in targets}

                    async def search_company(company: str) -> list[dict]:
                        async with search_slots:
                            return await hybrid_search(
                                f"{company} {query_text}", industries=industries or None,
                                document_id=document_id, as_of_date=cutoff_date,
                                detail=per_details[company], target_company=company,
                            )

                    batches = await asyncio.gather(*(search_company(c) for c in targets))
                    per_counts: dict[str, int] = {}
                    for comp, batch in zip(targets, batches, strict=True):
                        per_counts[comp] = len(batch)
                        collected_chunks.extend(batch)
                        step_added += len(batch)
                    retrieval_detail.update({
                        "filters_applied": {
                            "companies": targets,
                            "industries": industries,
                            "years": query_years(query_text),
                            "as_of_date": as_of_date,
                        },
                        "fallback_level": "relaxed_year" if any(
                            d.get("fallback_level") == "relaxed_year" for d in per_details.values()
                        ) else "none",
                        "per_entity_counts": per_counts,
                    })
                else:
                    detail = {}
                    batch = await hybrid_search(
                        query_text,
                        industries=industries or None,
                        document_id=document_id,
                        as_of_date=cutoff_date,
                        detail=detail,
                    )
                    retrieval_detail.update(detail)
                    collected_chunks.extend(batch)
                    step_added += len(batch)
                outputs[step.step_id] = {"chunk_count": step_added}
                if step_added > 0:
                    step_records[step.step_id]["status"] = "done"
                else:
                    step_records[step.step_id]["status"] = "failed"
                    failed_steps.add(step.step_id)

            else:
                step_records[step.step_id]["status"] = "pending"
        except Exception as exc:  # noqa: BLE001 - step failure must surface cleanly in plan state
            log.warning(
                "planner.step_failed",
                extra={"context": {"step_id": step.step_id, "op": step.op, "error": type(exc).__name__}},
            )
            step_records[step.step_id]["status"] = "failed"
            failed_steps.add(step.step_id)
            outputs[step.step_id] = {}
        finally:
            if step.op != "synthesize":
                step_records[step.step_id]["latency_ms"] = round(
                    (time.perf_counter() - started) * 1000, 1,
                )

    # Wave-based topological execution: independent steps run in parallel via asyncio.gather
    visited: set[str] = set()
    remaining = [s for s in plan.steps if s.op != "synthesize"]
    while remaining:
        ready = [s for s in remaining if all(dep in visited for dep in s.depends_on)]
        if not ready:
            break
        await asyncio.gather(*(run_one(s) for s in ready))
        for s in ready:
            visited.add(s.step_id)
        remaining = [s for s in remaining if s.step_id not in visited]

    # Notes can combine multiple sources. Reject the whole synthesis before
    # deduplication if even one of its inputs is restricted.
    if not all(map(model_allowed, collected_chunks)):
        plan_refusal_reason = "text_review_not_authorized"
        plan_evidence_gap = "相关原件未授权外部文本处理，可改用本地精确查数。"
        collected_chunks.clear()
    chunks, key_to_cid = _dedupe_and_renumber(collected_chunks)
    if plan_refusal_reason or not chunks:
        verified_notes: list[str] = []
    else:
        verified_notes = [
            _remap_note_citations(note, sub_chunks, key_to_cid)
            for note, sub_chunks in raw_notes
        ]

    plan_payload = {
        "mode": plan.mode,
        "steps": [step_records[s.step_id] for s in plan.steps],
    }
    return {
        "plan": plan_payload,
        "retrieved": chunks,
        "planner_notes": verified_notes,
        "coverage_disclosure": coverage_disclosure,
        "retrieval_detail": retrieval_detail,
        "refusal_reason": plan_refusal_reason,
        "evidence_gap": plan_evidence_gap,
    }


__all__ = [
    "ExecutionPlanSpec",
    "PlanOp",
    "PlanStepSpec",
    "QuerySignals",
    "build_execution_plan",
    "effective_operand_chunk",
    "execute_plan",
    "should_use_planner",
    "update_plan_step",
]
