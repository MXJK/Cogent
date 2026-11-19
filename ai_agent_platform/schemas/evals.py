"""Response and request shapes for the trajectory eval API."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from ai_agent_platform.evaluation.models import (
    EvalBaseline,
    EvalRunRecord,
)


class EvalRunStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(default="fake", max_length=64)
    model: str = Field(default="", max_length=200)
    suite_id: str = Field(default="", max_length=100)
    profile: str = Field(default="locked", max_length=32)
    split: str = Field(default="dev", max_length=16)
    case_ids: list[str] | None = Field(default=None, max_length=100)
    repetitions: int = Field(default=1, ge=1, le=10)
    case_timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    suite_timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class EvalCompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference_run_id: str = Field(default="", max_length=100)
    variable: Literal["none", "model", "environment.source_hash", "environment.llm_max_output_tokens",
                      "environment.llm_max_retries", "environment.llm_timeout_seconds",
                      "environment.llm_context_input_token_ratio"] = "none"


class EvalMetricsResponse(BaseModel):
    task_success_rate: float | None = None
    delivery_success_rate: float | None = None
    task_scoring_coverage: float | None = None
    recovery_success_rate: float | None = None
    recovery_scored_cases: int = 0
    injected_failure_progress_rate: float | None = None
    fault_expected_cases: int = 0
    fault_triggered_cases: int = 0
    natural_failure_cases: int = 0
    compression_triggered_cases: int = 0

    pass_rate: float
    known_tokens: int = 0
    unknown_usage_attempts: int = 0
    scoring_coverage: float | None = None
    invalid_action_rate: Optional[float]
    mean_step_efficiency: Optional[float]
    budget_cap_rate: Optional[float]
    failure_recovery_rate: Optional[float]
    citation_content_accuracy: Optional[float]
    answer_path_grounding_rate: Optional[float]
    fully_grounded_case_rate: Optional[float]
    total_tokens: int | None
    tokens_per_case: Optional[float]
    elapsed_ms: int
    elapsed_ms_per_case: Optional[float]
    proposed_calls: int
    executed_calls: int
    suppressed_calls: int


class EvalAlertResponse(BaseModel):
    kind: str
    severity: str
    metric: str
    message: str
    actual: Optional[float]
    expected: Optional[float]


class EvalCaseResponse(BaseModel):
    case_id: str
    passed: bool
    status: str
    agent_run_id: str
    trial_id: str
    artifact_hash: str
    grading_status: str
    constraints: list[dict[str, Any]]
    metrics: dict[str, Any]
    citations: Optional[dict[str, Any]]
    trace_nodes: list[str]
    read_evidence: list[dict[str, Any]]
    agent_errors: list[dict[str, Any]]
    error: str


class EvalBaselineResponse(BaseModel):
    provider: str
    model: str
    suite_id: str
    evaluator_version: str
    schema_version: int
    run_id: str
    metrics: EvalMetricsResponse
    pinned_at: str
    forced: bool

    @classmethod
    def from_domain(cls, baseline: EvalBaseline) -> "EvalBaselineResponse":
        return cls(
            provider=baseline.provider,
            model=baseline.model,
            suite_id=baseline.suite_id,
            evaluator_version=baseline.evaluator_version,
            schema_version=baseline.schema_version,
            run_id=baseline.run_id,
            metrics=EvalMetricsResponse(**baseline.metrics.as_dict()),
            pinned_at=baseline.pinned_at.isoformat(),
            forced=baseline.forced,
        )


class EvalRunSummaryResponse(BaseModel):
    run_id: str
    suite_id: str
    provider: str
    model: str
    evaluator_version: str
    schema_version: int
    status: str
    started_at: str
    finished_at: Optional[str]
    total_cases: int
    completed_cases: int
    passed_cases: int
    progress: float
    metrics: Optional[EvalMetricsResponse]
    alert_count: int
    critical_alert_count: int
    baseline_run_id: str
    current_baseline_run_id: str
    profile: str
    legacy: bool
    cleanup_pending: bool
    active_trial_id: str
    in_flight_attempts: list[dict[str, Any]]
    is_baseline: bool
    fault_injection_enabled: bool
    total_tokens: int | None
    elapsed_ms: int
    error: str

    @classmethod
    def from_domain(cls, record: EvalRunRecord) -> "EvalRunSummaryResponse":
        return cls(
            run_id=record.run_id,
            suite_id=record.suite_id,
            provider=record.provider,
            model=record.model,
            evaluator_version=record.evaluator_version,
            schema_version=record.schema_version,
            status=record.status,
            started_at=record.started_at.isoformat(),
            finished_at=(
                record.finished_at.isoformat() if record.finished_at else None
            ),
            total_cases=record.total_cases,
            completed_cases=record.completed_cases,
            passed_cases=record.passed_cases,
            progress=record.progress,
            metrics=(
                EvalMetricsResponse(**record.metrics.as_dict())
                if record.metrics
                else None
            ),
            alert_count=len(record.alerts),
            critical_alert_count=sum(
                1 for item in record.alerts if item.severity == "critical"
            ),
            baseline_run_id=record.baseline_run_id,
            current_baseline_run_id=record.current_baseline_run_id,
            profile=(record.manifest or {}).get("profile", "legacy"),
            legacy=record.manifest is None,
            cleanup_pending=record.cleanup_pending is not None and record.status != "running",
            active_trial_id=(record.cleanup_pending or {}).get("trial_id", ""),
            in_flight_attempts=[
                item for item in (record.cleanup_pending or {}).get("in_flight", [])
                if item["status"] == "in_flight"
            ],
            is_baseline=record.is_baseline,
            fault_injection_enabled=record.fault_injection_enabled,
            total_tokens=record.total_tokens,
            elapsed_ms=record.elapsed_ms,
            error=record.error,
        )


class EvalRunDetailResponse(EvalRunSummaryResponse):
    alerts: list[EvalAlertResponse]
    cases: list[EvalCaseResponse]
    baseline: Optional[EvalBaselineResponse]
    deltas: dict[str, float]

    manifest: dict[str, Any] | None
    comparison: dict[str, Any] | None
    experiment_report: dict[str, Any]

    @classmethod
    def from_domain(
        cls,
        record: EvalRunRecord,
        baseline: EvalBaseline | None = None,
    ) -> "EvalRunDetailResponse":
        from ai_agent_platform.evaluation.statistics import repetition_report
        # Historical records have no frozen comparison; their stored alerts are retained.
        summary = EvalRunSummaryResponse.from_domain(record).model_dump()
        return cls(
            **summary,
            alerts=[EvalAlertResponse(**item.as_dict()) for item in record.alerts],
            cases=[EvalCaseResponse(**item.as_dict()) for item in record.cases],
            baseline=EvalBaselineResponse(**record.baseline_snapshot) if record.baseline_snapshot else None,
            deltas=(record.comparison or {}).get("deltas", {}),
            manifest=record.manifest,
            comparison=record.comparison,
            experiment_report=repetition_report(record),
        )


class EvalRunListResponse(BaseModel):
    runs: list[EvalRunSummaryResponse]
    active_run_id: str


class EvalCaseDefinitionResponse(BaseModel):
    split: str = "regression"
    category: str = "trajectory"
    review_status: str = "not_applicable"
    id: str
    message: str
    required_tools: list[str]
    forbidden_tools: list[str]
    order_constraints: list[list[str] | dict[str, Any]]
    max_steps: Optional[int]
    reference_steps: Optional[int]
    verify_citations: bool
    injects_fault: bool
    required_read_paths: list[str] = []
    performance_profile: dict[str, Any] = {}


class EvalProviderResponse(BaseModel):
    provider: str
    model: str
    display_name: str


class EvalCatalogueResponse(BaseModel):
    available_suites: list[str] = []
    suite_id: str
    evaluator_version: str
    schema_version: int
    fault_injection_enabled: bool
    metric_thresholds: dict[str, float]
    regression_tolerance: dict[str, float]
    metric_directions: dict[str, str]
    cases: list[EvalCaseDefinitionResponse]
    active_run_id: str
    baselines: list[EvalBaselineResponse]
    providers: list[EvalProviderResponse]
