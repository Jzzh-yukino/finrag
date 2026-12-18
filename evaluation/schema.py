"""Golden Dataset Schema and structured evaluation result models (Pydantic v2).

Enforces strict provenance and annotation-source tracking so synthetic,
archived-model-adjudicated, and human-blind-annotated datasets are never conflated.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

RouteLabel = Literal["disclosure", "aggregate", "retrieve", "multi_intent_unsupported"]
AnnotationSource = Literal[
    "programmatic_ground_truth",
    "synthetic_corpus_registry",
    "human_verified_source",
    "archived_llm_adjudicated",
]
AnomalyCategory = Literal[
    "normal",
    "time_point_in_time",
    "time_period_mismatch",
    "unit_currency",
    "metric_definition",
    "version_restatement",
    "forecast_vs_actual",
    "missing_evidence",
    "multi_intent_multihop",
    "index_truncation",
    "sse_and_state",
]
ErrorAttribution = Literal[
    "data_parsing_error",
    "data_missing",
    "routing_error",
    "parameter_extraction_error",
    "recall_error",
    "rerank_error",
    "generation_error",
    "review_error",
    "publication_error",
]


class ExpectedNumericValue(BaseModel):
    """Normalized gold numeric assertion with explicit sign, scale, and currency."""

    value: float = Field(description="Signed numeric value in canonical base unit")
    unit: str = Field(description="Original disclosed unit, e.g. 亿元, 万元, 百万美元, %, 倍")
    currency: Literal["CNY", "USD", "EUR", "HKD", "JPY", "PERCENT", "RATIO", "SHARES", "NONE"]
    canonical_value: float = Field(
        description="Signed value normalized to canonical unit (元/USD/EUR/%/ratio)"
    )
    tolerance_rel: float = Field(default=1e-4, ge=0.0)
    tolerance_abs: float = Field(default=1e-4, ge=0.0)
    must_preserve_sign: bool = Field(default=True)


class ExpectedEvidence(BaseModel):
    """Gold evidence provenance requirement."""

    source: str = Field(description="Document source id or filename")
    section_path: str | None = None
    page: int | None = None
    sheet: str | None = None
    cell: str | None = None
    must_contain_terms: list[str] = Field(default_factory=list)
    relevance_grade: int = Field(
        default=2, ge=0, le=3, description="Graded relevance for nDCG (0..3)"
    )


class GoldenQuery(BaseModel):
    """Canonical schema for one evaluation test item."""

    qid: str = Field(min_length=1)
    question: str = Field(min_length=2)
    document_id: str | None = None
    as_of_date: str | None = Field(
        default=None,
        description="Optional ISO-8601 point-in-time cutoff (YYYY-MM-DD)",
    )
    expected_route: RouteLabel
    expected_answerable: bool
    expected_status: Literal["done", "insufficient"]
    anomaly_category: AnomalyCategory = "normal"
    annotation_source: AnnotationSource
    human_blind_verified: bool = Field(
        default=False,
        description="True only if independently verified by human annotators against primary filings",
    )
    expected_company: str | None = None
    expected_year: int | None = None
    expected_period: str | None = None
    expected_scope: Literal["合并", "母公司", ""] = ""
    expected_metric: str | None = None
    expected_numerics: list[ExpectedNumericValue] = Field(default_factory=list)
    expected_text_contains: list[str] = Field(default_factory=list)
    expected_evidence: list[ExpectedEvidence] = Field(default_factory=list)
    expected_citations: list[str] = Field(default_factory=list)
    expected_refusal_reason: str | None = None
    notes: str = ""

    @model_validator(mode="after")
    def _validate_consistency(self) -> GoldenQuery:
        if self.expected_answerable and self.expected_status != "done":
            raise ValueError(f"{self.qid}: answerable query must expect status='done'")
        if not self.expected_answerable and self.expected_status != "insufficient":
            raise ValueError(f"{self.qid}: unanswerable query must expect status='insufficient'")
        return self


class GoldenDataset(BaseModel):
    """Versioned collection of golden queries with explicit provenance metadata."""

    dataset_id: str
    version: str = "1.0.0"
    description: str
    annotation_source: AnnotationSource
    human_blind_verified: bool = False
    items: list[GoldenQuery] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_qids(self) -> GoldenDataset:
        qids = [item.qid for item in self.items]
        if len(qids) != len(set(qids)):
            raise ValueError("Duplicate qid detected in GoldenDataset")
        return self


class ReviewerEvalItem(BaseModel):
    """Schema for controlled Reviewer ablation items."""

    case_id: str
    cohort: Literal["controlled", "natural", "adversarial"]
    category: str
    question: str
    draft: str
    draft_correct: bool
    answerable: bool
    annotation_source: AnnotationSource
    human_blind_verified: bool = False
    evidence: list[dict[str, Any]]
    expected_citations: list[str] = Field(default_factory=list)
    fault_type: str = ""


class FailureRecord(BaseModel):
    """Structured error attribution record for Phase 6 root-cause analysis."""

    sample_id: str
    suite: str
    question: str
    expected: str
    actual: str
    attribution: ErrorAttribution
    secondary_attribution: ErrorAttribution | None = None
    code_location: str
    root_cause: str


def export_json_schema(output_path: Path) -> dict[str, Any]:
    """Export JSON Schema (draft 2020-12 compatible) for GoldenDataset."""
    schema = GoldenDataset.model_json_schema()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return schema
