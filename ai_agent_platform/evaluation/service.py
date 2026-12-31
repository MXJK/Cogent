"""Run the L1 trajectory suite inside the app, against a configured model.

Running in-process is what makes a real-model eval possible at all: the
registered provider credential lives in the app's secret store, and the model
registry lives behind the app's database. It also means every case travels the
same `QueryService.submit_run` path a user's request travels, so the eval
measures the real system rather than a parallel one.
"""

from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
import logging
import math
import platform
from pathlib import Path
import shutil
from threading import Lock, Thread
import time
from typing import Any, Callable
import uuid

from ai_agent_platform.agents.coding.models import AgentRunNotFoundError
from ai_agent_platform.cogent.leases import RunLeaseUnavailable
from ai_agent_platform.cogent.prompts import PROMPT_VERSION
from ai_agent_platform.evaluation.artifacts import (
    ExperimentManifest, GradeReport, TrialArtifact, content_hash, redact,
)
from ai_agent_platform.evaluation.comparison import compare_metrics
from ai_agent_platform.evaluation.statistics import repetition_report
from ai_agent_platform.evaluation.evidence import build_read_evidence_ledger
from ai_agent_platform.evaluation.faults import ToolFaultController
from ai_agent_platform.evaluation.grader import grade_artifact
from ai_agent_platform.evaluation.tasks import TASK_SUITE_ID, load_task_suite
from ai_agent_platform.evaluation.interactions import resume_checkpoint, resume_scoped_write, scoped_write_checkpoint
from ai_agent_platform.evaluation.models import (
    ALERT_CASE,
    ALERT_THRESHOLD,
    EVAL_STATUS_COMPLETED,
    EVAL_STATUS_FAILED,
    EVAL_STATUS_RUNNING,
    EVALUATOR_VERSION,
    EVAL_SCHEMA_VERSION,
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    EvalAlert,
    EvalBaseline,
    EvalCaseRecord,
    EvalRunRecord,
    EvalSuiteMetrics,
    utc_now,
)
from ai_agent_platform.evaluation.suite import EvalSuite, load_suite
from ai_agent_platform.evaluation.trajectory import (
    FAILURE_RECOVERY_NOT_TRIGGERED,
    RunObservation,
    aggregate_failure_progress_rate,
    aggregate_budget_cap_rate,
    aggregate_invalid_action_rate,
    aggregate_step_efficiency,
)
from ai_agent_platform.repositories.evals import EvalRepository


logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "waiting_approval",
        "waiting_input",
        "blocked",
        "partial",
        "cancelled",
    }
)

# Correctness invariants that hold for every provider. Performance numbers are
# compared against the provider's own baseline instead, because a real model and
# the fake provider are not comparable on step counts.
ALWAYS_ENFORCED_METRICS = (
    "citation_content_accuracy",
    "answer_path_grounding_rate",
    "fully_grounded_case_rate",
)
class EvalRunInProgressError(RuntimeError):
    """Raised when a second eval run is started while one is active."""


class EvalRunNotFoundError(KeyError):
    pass


class EvalProviderUnavailableError(ValueError):
    """Raised when the requested provider has no usable registered model.

    Without this the run still executes, but the tool selection narrows to
    nothing and every case fails with a permission denial that looks like a bug
    in the agent rather than a missing model registration.
    """


class EvalService:
    def __init__(
        self,
        *,
        repository: EvalRepository,
        query_service: Any,
        session_service: Any,
        workspace_service: Any,
        workspace_root: str,
        memory_service: Any = None,
        model_registry: Any = None,
        actor_user_id: str = "",
        suite: EvalSuite | None = None,
        fault_controller: ToolFaultController | None = None,
        run_timeout_seconds: float = 600.0,
        poll_interval_seconds: float = 0.2,
        stop_grace_seconds: float = 5.0,
        manifest_environment: dict[str, Any] | None = None,
        secret_values: Callable[[], tuple[str, ...]] | None = None,
        status_serializer: Callable[[Any], dict[str, Any]] | None = None,
    ) -> None:
        self._repository = repository
        self._query_service = query_service
        self._session_service = session_service
        self._workspace_service = workspace_service
        self._memory_service = memory_service
        self._model_registry = model_registry
        self._workspace_root = Path(workspace_root)
        self._actor_user_id = actor_user_id
        self._suite = suite or load_suite()
        self._fault_controller = fault_controller
        self._run_timeout_seconds = run_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._stop_grace_seconds = stop_grace_seconds
        self._manifest_environment = manifest_environment or {}
        self._source_identity: dict[str, str | None] | None = None
        self._secret_values = secret_values or tuple
        self._status_serializer = status_serializer or _default_status_serializer
        self._lock = Lock()
        self._active_run_id = ""
        self._thread: Thread | None = None
        self._closing = False

    @property
    def suite(self) -> EvalSuite:
        return self._suite

    @property
    def fault_injection_enabled(self) -> bool:
        return self._fault_controller is not None

    @property
    def active_run_id(self) -> str:
        with self._lock:
            return self._active_run_id or self._repository.active_run_id()

    def _resolve_suite(self, suite_id=""):
        if not suite_id or suite_id == self._suite.suite_id:
            return self._suite
        if suite_id == TASK_SUITE_ID:
            return load_task_suite()
        raise ValueError("unknown evaluation suite")

    def catalogue(self, suite_id="") -> dict[str, Any]:
        """What the page needs to describe the suite before anything has run."""

        suite = self._resolve_suite(suite_id)
        return {
            "available_suites": [self._suite.suite_id, TASK_SUITE_ID],
            "suite_id": suite.suite_id,
            "evaluator_version": EVALUATOR_VERSION,
            "schema_version": EVAL_SCHEMA_VERSION,
            "fault_injection_enabled": self.fault_injection_enabled,
            "metric_thresholds": dict(suite.metric_thresholds),
            "regression_tolerance": dict(suite.regression_tolerance),
            "cases": [
                {
                    "id": str(case.get("id") or ""),
                    "message": str(case.get("message") or ""),
                    "split": case.get("split", "regression"),
                    "category": case.get("category", "trajectory"),
                    "review_status": (case.get("review") or {}).get("status", "not_applicable"),
                    "required_tools": list(case.get("required_tools") or ()),
                    "forbidden_tools": list(case.get("forbidden_tools") or ()),
                    "order_constraints": [
                        dict(item) if isinstance(item, dict) else list(item)
                        for item in (case.get("order_constraints") or ())
                    ],
                    "max_steps": (case.get("performance_profile") or {}).get("max_steps", case.get("max_steps")),
                    "performance_profile": dict(case.get("performance_profile") or {}),
                    "required_read_paths": list(case.get("required_read_paths") or []),
                    "reference_steps": case.get("reference_steps"),
                    "verify_citations": bool(case.get("verify_citations")),
                    "injects_fault": bool(case.get("fault_injection")),
                }
                for case in suite.cases
            ],
        }

    def start_run(
        self,
        *,
        provider: str,
        model: str = "",
        blocking: bool = False,
        suite_id: str = "",
        profile: str = "locked",
        case_ids: list[str] | None = None,
        repetitions: int = 1,
        case_timeout_seconds: float | None = None,
        suite_timeout_seconds: float | None = None,
        split: str = "dev",
    ) -> EvalRunRecord:
        suite = self._resolve_suite(suite_id)
        if split not in {"dev", "holdout"}:
            raise ValueError("split must be dev or holdout")
        if profile not in {"locked", "resilience"}:
            raise ValueError("unknown evaluation profile")
        if not 1 <= repetitions <= 10:
            raise ValueError("repetitions must be between 1 and 10")
        task_suite = suite.suite_id == TASK_SUITE_ID
        eligible = [case["id"] for case in suite.cases if not task_suite or case["split"] == split]
        selected = eligible if case_ids is None else case_ids
        if not selected or len(set(selected)) != len(selected) or set(selected) - set(eligible):
            raise ValueError("case_ids must be a nonempty list of unique suite case IDs")
        if suite.fixture_knowledge_base_ids:
            raise ValueError("trajectory trials require local fixtures, with no shared knowledge bases")
        if task_suite and provider != "fake" and any(case["review"]["status"] != "approved" for case in suite.cases if case["id"] in selected):
            raise ValueError("task suite requires human review of the exact TaskSpec before real-model execution")
        model = self._resolve_model(provider, model)
        case_timeout = self._run_timeout_seconds if case_timeout_seconds is None else case_timeout_seconds
        suite_timeout = case_timeout * len(selected) * repetitions if suite_timeout_seconds is None else suite_timeout_seconds
        if any(not math.isfinite(value) or value <= 0 for value in (case_timeout, suite_timeout)):
            raise ValueError("evaluation time budgets must be finite and positive")
        secrets = self._secret_values()
        fixture_files = suite.fixture_files()
        if redact(fixture_files, secrets) != fixture_files:
            raise ValueError("eval fixtures contain credential material")
        cases = {item["id"]: item for item in suite.cases}
        if any(redact(cases[case_id], secrets) != cases[case_id] for case_id in selected):
            raise ValueError("eval task contains credential material")
        if self._source_identity is None:
            self._source_identity = _source_identity()
        manifest = redact(ExperimentManifest(
            suite_id=suite.suite_id,
            dataset_hash=content_hash(suite.cases),
            fixture_hash=content_hash({case["id"]: case["fixture_hash"] for case in suite.cases} if task_suite else fixture_files),
            case_ids=tuple(selected),
            repetitions=repetitions,
            profile=profile,
            provider=provider,
            model=model,
            case_timeout_seconds=case_timeout,
            suite_timeout_seconds=suite_timeout,
            fault_injection=self.fault_injection_enabled,
            evaluator_version=EVALUATOR_VERSION,
            regression_tolerance=suite.regression_tolerance,
            environment={
                **self._manifest_environment,
                **self._source_identity,
                "python": platform.python_version(),
                "task_split": split if task_suite else "regression",
                "platform": platform.system(),
                "prompt_version": PROMPT_VERSION,
                "permission_mode": "default",
                "sandbox_network_enabled": False,
                "temperature": "provider_default",
                "model_revision": "unknown",
                "fallback_enabled": profile == "resilience",
                "suite_token_limit": None,
                "suite_cost_limit_usd": None,
            },
        ).as_dict(), secrets)
        manifest.update(
            schema_version=2,
            analysis_version="paired_tasks_v1",
            judge_mode="disabled",
            task_metadata={case_id: {
                "category": cases[case_id].get("category", "trajectory"),
                "split": cases[case_id].get("split", "regression"),
                "review_status": cases[case_id].get("review", {}).get("status", "not_applicable"),
            } for case_id in selected},
        )
        run_id = f"eval_{uuid.uuid4().hex[:12]}"
        with self._lock:
            if self._closing or self._active_run_id:
                raise EvalRunInProgressError("an eval job is already active or shutting down")
            self._active_run_id = run_id

        lease = None
        leased = False
        record = None
        try:
            lease = self._repository.job_lease()
            lease.__enter__()
            leased = True
            if not self._recover_jobs():
                raise EvalRunInProgressError("a prior eval still has cleanup pending")
            baseline = self.get_baseline(provider, model, suite.suite_id)
            snapshot = _baseline_payload(baseline) if baseline else None
            record = EvalRunRecord(
                run_id=run_id, suite_id=suite.suite_id, provider=provider, model=model,
                status=EVAL_STATUS_RUNNING, started_at=utc_now(),
                total_cases=len(selected) * repetitions,
                fault_injection_enabled=self.fault_injection_enabled,
                manifest=manifest, baseline_snapshot=snapshot,
                baseline_run_id=baseline.run_id if baseline else "",
            )
            self._repository.create_run(record)
            if not blocking:
                thread = Thread(
                    target=self._execute_owned, args=(record, lease, cases, fixture_files),
                    name=f"eval-{run_id}", daemon=True,
                )
                with self._lock:
                    self._thread = thread
                    thread.start()
        except BaseException as exc:
            try:
                if record is not None and self._repository.get_run(run_id) is not None:
                    self._repository.update_run(replace(
                        record, status=EVAL_STATUS_FAILED, finished_at=utc_now(),
                        error=f"evaluation could not start ({type(exc).__name__})",
                    ))
            finally:
                self._release_job(run_id, lease if leased else None)
            if isinstance(exc, RunLeaseUnavailable):
                raise EvalRunInProgressError(str(exc)) from exc
            raise
        if blocking:
            self._execute_owned(record, lease, cases, fixture_files)
            return self.get_run(run_id)
        return record

    def _release_job(self, run_id, lease) -> None:
        try:
            if lease is not None:
                lease.__exit__(None, None, None)
        finally:
            with self._lock:
                if self._active_run_id == run_id:
                    self._active_run_id = ""
                    self._thread = None

    def _execute_owned(self, record, lease, cases, fixture_files) -> None:
        try:
            self._execute(record, cases, fixture_files)
        finally:
            self._release_job(record.run_id, lease)

    def close(self) -> None:
        with self._lock:
            self._closing = True
            run_id, thread = self._active_run_id, self._thread
        if run_id and self._repository.get_run(run_id) is not None:
            self._repository.request_cancel(run_id)
        if thread is not None:
            thread.join(timeout=self._stop_grace_seconds + 1)

    def cancel(self, run_id: str) -> EvalRunRecord:
        record = self.get_run(run_id)
        if record.status == EVAL_STATUS_RUNNING:
            self._repository.request_cancel(run_id)
        return record

    def recover(self) -> bool:
        try:
            with self._repository.job_lease():
                return self._recover_jobs()
        except RunLeaseUnavailable:
            return False

    def _recover_jobs(self) -> bool:
        clean = True
        for record in self._repository.recoverable_runs():
            if record.status == EVAL_STATUS_RUNNING:
                record = replace(record, status="interrupted", finished_at=utc_now(),
                                 error="evaluation worker exited before completing the suite")
                self._repository.update_run(record)
            if not record.cleanup_pending:
                continue
            pending = record.cleanup_pending
            try:
                if not self._stopped(pending, stop=True, orphaned=True):
                    clean = False
                    continue
                # An artifact may have been committed just before the worker exited.
                artifact = self._repository.get_artifact(record.run_id, pending["trial_id"])
                if artifact is None:
                    body = self._read_status(pending)
                    if body and record.manifest:
                        agent_status = body.get("status")
                        status = agent_status if agent_status in TERMINAL_STATUSES - {"cancelled"} else "interrupted"
                        self._record_trial(
                            record, pending, body, status, record.error if status == "interrupted" else "",
                            pending["case"], pending["fixture_files"],
                        )
                        artifact = self._repository.get_artifact(record.run_id, pending["trial_id"])
                if artifact and not any(item.trial_id == pending["trial_id"] for item in record.cases):
                    result = self._original_grade(record, pending["trial_id"], artifact)
                    updated = (*record.cases, result)
                    elapsed_ms = record.elapsed_ms or max(0, int(
                        ((record.finished_at or utc_now()) - record.started_at).total_seconds() * 1000
                    ))
                    metrics = self._aggregate(list(updated), elapsed_ms=elapsed_ms, planned=record.total_cases, task_suite=record.suite_id == TASK_SUITE_ID)
                    record = replace(
                        record, cases=updated, completed_cases=len(updated),
                        passed_cases=sum(item.passed for item in updated), metrics=metrics,
                        total_tokens=metrics.total_tokens, elapsed_ms=elapsed_ms,
                    )
                    self._repository.update_run(record)
                self._cleanup(pending)
                self._repository.update_run(replace(record, cleanup_pending=None))
            except Exception:
                logger.warning("Eval cleanup remains pending for %s", record.run_id)
                clean = False
        return clean

    def _original_grade(self, record, trial_id, artifact):
        grades = self._repository.list_grades(record.run_id, trial_id)
        original = next((item["result"] for item in grades if item.get("original") and item["result"]), None)
        if original is not None:
            return EvalCaseRecord.from_dict(original)
        result = grade_artifact(artifact)
        self._save_original_grade(record.run_id, result)
        return result

    def _save_original_grade(self, run_id, result):
        grade = GradeReport(
            result.artifact_hash, EVALUATOR_VERSION, result.grading_status,
            result.error, result.as_dict(), original=True,
        )
        self._repository.save_grade(run_id, result.trial_id, grade.as_dict())

    def get_artifact(self, run_id: str, trial_id: str) -> dict[str, Any]:
        record = self.get_run(run_id)
        artifact = self._repository.get_artifact(run_id, trial_id)
        if artifact is None:
            reason = "legacy eval has no frozen evidence" if record.manifest is None else "trial artifact unavailable"
            return {"status": "not_regradable", "reason": reason}
        return artifact

    def list_grades(self, run_id: str, trial_id: str) -> list[dict[str, Any]]:
        self.get_run(run_id)
        return self._repository.list_grades(run_id, trial_id)

    def regrade(self, run_id: str, trial_id: str) -> dict[str, Any]:
        artifact = self.get_artifact(run_id, trial_id)
        digest = artifact.get("artifact_hash")
        if not digest:
            return artifact
        if content_hash({key: value for key, value in artifact.items() if key != "artifact_hash"}) != digest:
            raise ValueError("trial artifact failed integrity verification")
        reason = artifact["regrade_reason"]
        if reason:
            grade = GradeReport(digest, EVALUATOR_VERSION, "not_regradable", reason, None)
        else:
            result = grade_artifact(artifact)
            grade = GradeReport(digest, EVALUATOR_VERSION, result.grading_status, result.error, result.as_dict())
        payload = grade.as_dict()
        self._repository.save_grade(run_id, trial_id, payload)
        return payload

    def compare(self, run_id: str, reference_id: str = "", variable: str = "none") -> dict[str, Any]:
        record = self.get_run(run_id)
        if reference_id:
            other = self.get_run(reference_id)
            if other.status != EVAL_STATUS_COMPLETED or other.metrics is None:
                return {"status": "incomparable", "reason": "reference_incomplete",
                        "baseline_run_id": reference_id, "deltas": {}, "alerts": []}
            snapshot = _baseline_payload(EvalBaseline(
                other.provider, other.model, other.suite_id, other.evaluator_version,
                other.schema_version, other.run_id, other.metrics, other.finished_at or other.started_at,
            ))
        else:
            baseline = self.get_baseline(record.provider, record.model, record.suite_id,
                                         record.evaluator_version, record.schema_version)
            snapshot = _baseline_payload(baseline) if baseline else None
        return self._compare_snapshot(record, snapshot, variable=variable)

    def report(self, run_id: str, *, k: int = 3, use_price_table: bool = False):
        price_table = None
        if use_price_table:
            from ai_agent_platform.evaluation.pricing import load_price_table
            price_table = load_price_table()
        return repetition_report(self.get_run(run_id), k=k, price_table=price_table)

    def _compare_snapshot(self, record, snapshot, *, variable="none"):
        reference = self._repository.get_run(snapshot["run_id"]) if snapshot else None
        return compare_metrics(record, snapshot, reference, variable=variable)

    def available_providers(self) -> list[dict[str, str]]:
        """Providers the in-app eval can actually drive, from the registry."""

        if self._model_registry is None:
            return []
        seen: dict[tuple[str, str], dict[str, str]] = {}
        for item in self._model_registry.list_models():
            if not item.get("enabled"):
                continue
            provider = str(item.get("provider") or "")
            model = str(item.get("model") or "")
            key = (provider, model)
            if not provider or not model or key in seen:
                continue
            seen[key] = {
                "provider": provider,
                "model": model,
                "display_name": str(item.get("display_name") or provider),
            }
        return [seen[key] for key in sorted(seen)]

    def _resolve_model(self, provider: str, model: str) -> str:
        if self._model_registry is None:
            return model
        candidates = [
            item
            for item in self._model_registry.list_models()
            if item.get("provider") == provider and item.get("enabled")
        ]
        if not candidates:
            raise EvalProviderUnavailableError(
                f"no enabled model is registered for provider {provider!r}; "
                "register one on the models page before running an eval"
            )
        if model:
            if any(item.get("model") == model for item in candidates):
                return model
            raise EvalProviderUnavailableError(
                f"model {model!r} is not registered for provider {provider!r}"
            )
        return str(candidates[0].get("model") or "")

    def get_run(self, run_id: str) -> EvalRunRecord:
        record = self._repository.get_run(run_id)
        if record is None:
            raise EvalRunNotFoundError(run_id)
        return self._with_baseline_state(record)

    def list_runs(
        self,
        *,
        provider: str | None = None,
        limit: int = 20,
    ) -> list[EvalRunRecord]:
        return [
            self._with_baseline_state(item)
            for item in self._repository.list_runs(provider=provider, limit=limit)
        ]

    def get_baseline(
        self,
        provider: str,
        model: str = "",
        suite_id: str = "",
        evaluator_version: str = EVALUATOR_VERSION,
        schema_version: int | None = EVAL_SCHEMA_VERSION,
    ) -> EvalBaseline | None:
        baseline = self._repository.get_baseline(
            provider,
            model,
            suite_id or self._suite.suite_id,
            evaluator_version,
        )
        if (
            baseline is not None
            and schema_version is not None
            and baseline.schema_version != schema_version
        ):
            return None
        return baseline

    def _with_baseline_state(self, record: EvalRunRecord) -> EvalRunRecord:
        baseline = self.get_baseline(
            record.provider,
            record.model,
            record.suite_id,
            record.evaluator_version,
            record.schema_version,
        )
        baseline_run_id = baseline.run_id if baseline is not None else ""
        return replace(
            record, current_baseline_run_id=baseline_run_id,
            is_baseline=baseline_run_id == record.run_id,
        )

    def pin_baseline(self, run_id: str, *, force: bool = False) -> EvalBaseline:
        record = self.get_run(run_id)
        if record.manifest and record.manifest["profile"] != "locked":
            raise ValueError("only locked-model runs can become baselines")
        if record.manifest and any(item.grading_status not in {"passed", "failed"} for item in record.cases):
            raise ValueError("every trial needs a valid grade before pinning")
        if record.status != EVAL_STATUS_COMPLETED or record.metrics is None:
            raise ValueError("only a completed eval run can become a baseline")
        if (
            record.completed_cases != record.total_cases
            or len(record.cases) != record.total_cases
            or record.total_cases <= 0
        ):
            raise ValueError("an incomplete eval run cannot become a baseline")
        has_critical = any(
            item.severity == SEVERITY_CRITICAL for item in record.alerts
        )
        if has_critical and not force:
            raise ValueError(
                "a run with critical alerts requires force=true to become a baseline"
            )
        baseline = self._repository.set_baseline(
            EvalBaseline(
                provider=record.provider,
                model=record.model,
                suite_id=record.suite_id,
                evaluator_version=record.evaluator_version,
                schema_version=record.schema_version,
                run_id=record.run_id,
                metrics=record.metrics,
                pinned_at=utc_now(),
                forced=has_critical and force,
            )
        )
        return baseline

    def _execute(self, record, cases_by_id, fixture_files) -> None:
        started = time.monotonic()
        manifest = record.manifest
        deadline = started + manifest["suite_timeout_seconds"]
        cases: list[EvalCaseRecord] = []
        final_status = EVAL_STATUS_COMPLETED
        error = ""
        try:
            for index, case_id in enumerate(manifest["case_ids"] * manifest["repetitions"], 1):
                reason = self._stop_reason(record.run_id, deadline)
                if reason:
                    final_status, error = reason
                    break
                case = cases_by_id[case_id]
                trial_files = case.get("fixture_files", fixture_files)
                trial_deadline = time.monotonic() + manifest["case_timeout_seconds"]
                trial_id = f"trial_{index:04d}"
                token = f"{record.run_id.removeprefix('eval_')}{index:04x}"
                workspace_id = f"eval_{record.run_id}" if index == 1 else f"eval_{record.run_id}_{index}"
                pending = {
                    "trial_id": trial_id, "workspace_id": workspace_id,
                    "actor_user_id": f"eval-principal:{token}", "session_id": f"sess_eval_{token}",
                    "agent_run_id": f"run_eval_{token}", "case": case,
                    "fixture_files": trial_files, "interactions": [],
                }
                record = replace(record, cleanup_pending=pending)
                self._repository.update_run(record)
                workspace_root = self._workspace_root / workspace_id
                body = {}
                case_status, case_error = "failed", ""
                stopped = True
                try:
                    workspace_root.mkdir(parents=True, mode=0o700)
                    self._suite.materialize(workspace_root, files=trial_files)
                    self._arm_fault(case, workspace_id)
                    self._workspace_service.register(workspace_id=workspace_id, root_path=str(workspace_root))
                    if self._memory_service is not None:
                        self._memory_service.ensure_workspace_admin(
                            workspace_id=workspace_id, actor_user_id=pending["actor_user_id"],
                        )
                    create_session = getattr(self._session_service, "create_eval_session", None)
                    if create_session is None:
                        session = self._session_service.create_session(pending["actor_user_id"])
                    else:
                        session = create_session(actor_user_id=pending["actor_user_id"], session_id=pending["session_id"])
                    pending = {**pending, "session_id": session.id}
                    record = replace(record, cleanup_pending=pending)
                    self._repository.update_run(record)
                    case_deadline = min(deadline, trial_deadline)
                    reason = self._stop_reason(record.run_id, deadline)
                    if reason is None and time.monotonic() >= case_deadline:
                        reason = "timed_out", "evaluation case time budget exceeded during setup"
                    if reason:
                        case_status, case_error = reason
                    else:
                        submitted = self._query_service.submit_run(
                            conversation_id=session.id, message=str(case["message"]),
                            workspace_id=workspace_id, actor_user_id=pending["actor_user_id"],
                            provider=record.provider or None, model=record.model or None, evaluation=True,
                            evaluation_options={
                                "agent_run_id": pending["agent_run_id"],
                                "allow_fallback": manifest["profile"] == "resilience",
                                "deadline": time.time() + max(0.0, case_deadline - time.monotonic()),
                            },
                        )
                        pending = {**pending, "agent_run_id": submitted.run_id}
                        record = replace(record, cleanup_pending=pending)
                        self._repository.update_run(record)
                        body, case_status, case_error, stopped = self._await_trial(
                            record.run_id, pending, case_deadline, deadline,
                        )
                except Exception as exc:
                    case_error = f"trial execution failed ({type(exc).__name__})"
                    stopped = self._stopped(pending, stop=True)
                    body = self._read_status(pending) or {}
                if not stopped:
                    pending = {
                        **pending, "stop_reason": case_status,
                        "in_flight": redact(self._attempt_evidence(pending, body)[1], self._secret_values()),
                    }
                    record = replace(record, cleanup_pending=pending)
                    final_status, error = "interrupted", case_error or "Agent stop is unconfirmed"
                    break
                cases.append(self._record_trial(record, pending, body, case_status, case_error, case, trial_files))
                record = replace(record, cases=tuple(cases), completed_cases=len(cases),
                                 passed_cases=sum(item.passed for item in cases))
                self._repository.update_run(record)
                try:
                    self._cleanup(pending)
                except Exception as exc:
                    final_status, error = "interrupted", f"trial cleanup pending ({type(exc).__name__})"
                    break
                record = replace(record, cleanup_pending=None)
                self._repository.update_run(record)
                reason = self._stop_reason(record.run_id, deadline)
                if reason:
                    final_status, error = reason
                    break
            if final_status == EVAL_STATUS_COMPLETED and any(item.status == "timed_out" for item in cases):
                final_status, error = "timed_out", "one or more trials exceeded their time budget"
            if final_status == EVAL_STATUS_COMPLETED and any(item.grading_status == "error" for item in cases):
                final_status, error = EVAL_STATUS_FAILED, "one or more trials have invalid or unconfirmed execution evidence"
        except Exception as exc:
            logger.error("Eval job %s interrupted (%s)", record.run_id, type(exc).__name__)
            final_status = "interrupted" if record.cleanup_pending else EVAL_STATUS_FAILED
            error = f"evaluation stopped ({type(exc).__name__})"
        self._finalize(record, cases, started, status=final_status, error=error)

    def _stop_reason(self, run_id, deadline):
        if self._repository.cancel_requested(run_id):
            return "cancelled", "evaluation cancellation requested"
        if time.monotonic() >= deadline:
            return "timed_out", "evaluation suite time budget exceeded"
        return None

    def _stopped(self, pending, *, stop=False, orphaned=False):
        check = getattr(self._query_service, "evaluation_run_stopped", None)
        if check is not None:
            return check(pending["agent_run_id"], stop=stop, orphaned=orphaned)
        body = self._read_status(pending)
        return body is None or body.get("status") in TERMINAL_STATUSES

    def _read_status(self, pending):
        try:
            return self._status_serializer(self._query_service.get_run(pending["agent_run_id"]))
        except (AgentRunNotFoundError, KeyError):
            return None

    def _await_trial(self, run_id, pending, case_deadline, suite_deadline):
        reason = None
        grace = None
        checkpoint = None
        handled_checkpoints = set()
        script = pending["case"].get("interaction_script", [])
        while True:
            now = time.monotonic()
            body = self._read_status(pending) or {}
            if reason is None:
                reason = self._stop_reason(run_id, suite_deadline)
                if reason is None and now >= case_deadline:
                    reason = "timed_out", "evaluation case time budget exceeded"
            agent_status = body.get("status")
            if agent_status in {"waiting_approval", "waiting_input"} and reason is None:
                index = len(pending.get("interactions", []))
                checkpoint_id = content_hash(body.get("pending_approval"))
                if checkpoint_id in handled_checkpoints:
                    time.sleep(self._poll_interval_seconds)
                    continue
                if pending["case"].get("oracle", {}).get("kind") == "program" and scoped_write_checkpoint(body, pending["case"]["oracle"]["allowed_changes"]):
                    entry = resume_scoped_write(self._query_service, pending, body)
                    pending.setdefault("interactions", []).append(entry)
                    handled_checkpoints.add(checkpoint_id)
                    current = self._repository.get_run(run_id)
                    self._repository.update_run(replace(current, cleanup_pending=dict(pending)))
                    continue
                if index < len(script):
                    entry = resume_checkpoint(self._query_service, pending, body, script[index], index)
                    pending.setdefault("interactions", []).append(entry)
                    handled_checkpoints.add(checkpoint_id)
                    current = self._repository.get_run(run_id)
                    self._repository.update_run(replace(current, cleanup_pending=dict(pending)))
                    continue
                checkpoint = body
            stop = reason is not None or checkpoint is not None or agent_status == "paused"
            if (stop or agent_status in TERMINAL_STATUSES) and self._stopped(pending, stop=stop):
                final = checkpoint or self._read_status(pending) or body
                if reason:
                    return final, *reason, True
                status = str(final.get("status") or "failed")
                if status == "cancelled" and (final.get("result") or {}).get("terminal_reason") == "eval_deadline":
                    return final, "timed_out", "evaluation case time budget exceeded", True
                return final, status, "", True
            if stop:
                grace = grace if grace is not None else now + self._stop_grace_seconds
                if now >= grace:
                    status = reason[0] if reason else "interrupted"
                    return body, status, "Agent stop is unconfirmed; cleanup pending", False
            time.sleep(self._poll_interval_seconds)

    def _attempt_evidence(self, pending, body):
        agent_id = pending["agent_run_id"]
        get_events = getattr(self._query_service, "evaluation_events", None)
        events = [
            {"sequence": item.sequence, "type": item.type, "status": item.status,
             "node": item.node, "summary": item.summary, "output": item.output}
            for item in get_events(agent_id)
        ] if get_events is not None and body else []
        attempts = {}
        routes = []
        for event in events:
            output = event["output"]
            if event["type"] == "eval_model_attempt_started":
                attempts[output["attempt_id"]] = {**output, "status": "in_flight", "total_tokens": None}
            elif event["type"] == "eval_model_attempt_finished":
                attempts[output["attempt_id"]] = output
            elif event["type"] == "route" and output.get("final_model"):
                routes.append(output["final_model"])
        routes = [
            {"provider": attempt["provider"], "model": attempt["model"],
             "reported_model": attempt.get("reported_model"), "attempt_id": attempt["attempt_id"]}
            for attempt in attempts.values()
        ] + routes
        return events, list(attempts.values()), routes

    def _record_trial(self, record, pending, body, status, error, case, fixture_files):
        trial_id = pending["trial_id"]
        agent_id = pending["agent_run_id"]
        events, attempts, routes = self._attempt_evidence(pending, body)
        expected = (record.provider, record.model)
        known_routes = [(item.get("provider"), item.get("model")) for item in routes]
        if (
            any(provider and model and (provider, model) != expected for provider, model in known_routes)
            or any(item.get("reported_provider") not in (None, "", record.provider) for item in attempts)
            or any(item.get("reported_model") not in (None, "", record.model) for item in attempts)
        ):
            route_status = "mismatch"
        elif known_routes and all(provider and model for provider, model in known_routes) and all(
            item["status"] != "in_flight" for item in attempts
        ):
            route_status = "matched"
        else:
            route_status = "unknown"
        result = body.get("result") or {}
        root = self._workspace_root / pending["workspace_id"]
        observation = RunObservation.from_run_status(str(case["id"]), body)
        evidence = [item.as_dict() for item in build_read_evidence_ledger(
            observation=observation, workspace_root=root,
        )]
        agent = self._query_service.get_run(agent_id) if body else None
        snapshot = getattr(agent, "context_snapshot", None)
        runtime_state = getattr(agent, "runtime_state", {})
        exec_ws = getattr(snapshot, "execution_workspace", None) if snapshot is not None else None
        trial_paths = {
            str(root),
            str(Path(root)),
            str(getattr(agent, "workspace_root", root)),
        }
        for extra_path in (
            getattr(exec_ws, "execution_root", None),
            getattr(exec_ws, "worktree_path", None),
            getattr(exec_ws, "source_root", None),
            body.get("execution_root"),
            body.get("worktree_path"),
            result.get("execution_root"),
        ):
            if extra_path:
                trial_paths.add(str(extra_path))
                trial_paths.add(str(Path(str(extra_path))))
        normalized_prompt = runtime_state.get("system_prompt") or ""
        for path in sorted((item for item in trial_paths if item), key=len, reverse=True):
            normalized_prompt = normalized_prompt.replace(path, "<TRIAL_WORKSPACE>")
        for key in ("workspace_id", "session_id", "agent_run_id", "actor_user_id"):
            normalized_prompt = normalized_prompt.replace(pending[key], f"<{key.upper()}>")
        runtime_identity = {
            "normalized_prompt_hash": content_hash(normalized_prompt) if normalized_prompt else None,
            "prompt_hash": content_hash(runtime_state["system_prompt"]) if runtime_state.get("system_prompt") else None,
            "tool_schema_hash": runtime_state.get("eval_tool_schema_hash"),
            "tool_pool_hash": snapshot.tools.pool_hash if snapshot else None,
            "config_version": snapshot.metadata.config_version if snapshot else None,
            "model_selection": snapshot.session.model_selection.to_dict() if snapshot else None,
        }
        get_changes = getattr(self._query_service, "evaluation_workspace_changes", None)
        changes = None
        if get_changes is not None and agent is not None:
            try:
                changes = get_changes(agent)
            except (OSError, RuntimeError, ValueError):
                logger.warning("Eval execution workspace snapshot unavailable for %s", agent_id)
        has_mutation = bool((changes or {}).get("changed_files")) or any(
            call.ok and call.name in {"WriteFile", "EditFile", "Bash", "sandbox.write_file",
                                      "sandbox.apply_patch", "sandbox.run_command"}
            for call in observation.executed_calls
        )
        regrade_reason = ""
        if not result or status in {"interrupted", "cancelled", "timed_out"}:
            regrade_reason = "incomplete_agent_result"
        elif case.get("verify_citations") and case.get("requires_evidence") and not evidence:
            regrade_reason = "missing_required_evidence"
        elif has_mutation and not case.get("oracle"):
            regrade_reason = "missing_mutation_oracle_and_event_time_file_state"
        trial = TrialArtifact(
            trial_id=trial_id, run_id=record.run_id, agent_run_id=agent_id if body else "",
            case=case, manifest_hash=content_hash(record.manifest), profile=record.manifest["profile"],
            execution_status=status,
            termination_reason=error or str(result.get("terminal_reason") or ""),
            status_body=body, events=events, evidence=evidence, fixture_files=fixture_files,
            workspace_changes=changes,
            model_attempts=attempts, routes=routes, route_status=route_status,
            runtime_identity=runtime_identity, regrade_reason=regrade_reason,
            interactions=list(pending.get("interactions", [])),
            final_files=(changes or {}).get("final_files") if case.get("oracle") else None,
        )
        original = trial.as_dict()
        payload = redact(original, self._secret_values())
        if any(payload[key] != original[key] for key in ("case", "status_body", "evidence", "workspace_changes", "final_files", "interactions")):
            payload["regrade_reason"] = "evidence_redacted"
            for item in payload["evidence"]:
                item["content_hash"] = sha256(item["content"].encode()).hexdigest()
        payload["artifact_hash"] = content_hash({key: value for key, value in payload.items() if key != "artifact_hash"})
        self._repository.save_artifact(record.run_id, trial_id, payload)
        grade_result = grade_artifact(payload)
        self._save_original_grade(record.run_id, grade_result)
        return grade_result

    def _arm_fault(self, case, workspace_id):
        fault = case.get("fault_injection")
        if self._fault_controller is not None and isinstance(fault, dict):
            self._fault_controller.arm(str(fault["tool"]), workspace_id=workspace_id,
                                       occurrences=int(fault.get("occurrences") or 1))

    def _finalize(self, record, cases, started, *, status, error) -> EvalRunRecord:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        metrics = self._aggregate(cases, elapsed_ms=elapsed_ms, planned=record.total_cases, task_suite=record.suite_id == TASK_SUITE_ID)
        finished = replace(
            record, status=status, finished_at=utc_now(), error=error,
            cases=tuple(cases), completed_cases=len(cases), passed_cases=sum(item.passed for item in cases),
            metrics=metrics, total_tokens=metrics.total_tokens, elapsed_ms=elapsed_ms,
        )
        comparison = self._compare_snapshot(finished, record.baseline_snapshot)
        alerts = self._alerts(record.provider, metrics, cases, suite_id=record.suite_id)
        alerts.extend(EvalAlert.from_dict(item) for item in comparison["alerts"])
        finished = replace(finished, alerts=tuple(alerts), comparison=comparison)
        self._repository.update_run(finished)
        return finished

    def _aggregate(
        self,
        cases: list[EvalCaseRecord],
        *,
        elapsed_ms: int,
        planned: int | None = None,
        task_suite: bool = False,
    ) -> EvalSuiteMetrics:
        measured = [_MetricsView(item.metrics) for item in cases if "executed_calls" in item.metrics]
        scored = sum(
            int((item.citations or {}).get("scored") or 0)
            for item in cases
            if item.citations
        )
        verified = sum(
            int((item.citations or {}).get("verified") or 0)
            for item in cases
            if item.citations
        )
        answer_paths = sum(
            int((item.citations or {}).get("answer_path_count") or 0)
            for item in cases
            if item.citations
        )
        grounded_paths = sum(
            int((item.citations or {}).get("grounded_answer_paths") or 0)
            for item in cases
            if item.citations
        )
        grounded_cases = [
            item
            for item in cases
            if item.citations and (item.citations or {}).get("scoreable")
        ]
        case_count = len(cases)
        denominator = planned if planned is not None else case_count
        usage = [item.metrics.get("total_tokens") for item in cases]
        total_tokens = sum(usage) if case_count == denominator and usage and None not in usage else None
        task_scores = [item.metrics["task_success"] for item in cases
                       if item.grading_status in {"passed", "failed"} and item.metrics.get("task_success") is not None]
        recovery_scores = [item.metrics["recovery_success"] for item in cases
                           if item.grading_status in {"passed", "failed"} and item.metrics.get("recovery_success") is not None]
        has_tasks = task_suite or any("task_oracle" in item.metrics for item in cases)
        return EvalSuiteMetrics(
            task_success_rate=sum(task_scores) / len(task_scores) if task_scores else None,
            delivery_success_rate=sum(item.passed and item.metrics.get("task_success") is True for item in cases) / denominator if has_tasks and denominator else None,
            task_scoring_coverage=len(task_scores) / denominator if has_tasks and denominator else None,
            recovery_success_rate=sum(recovery_scores) / len(recovery_scores) if recovery_scores else None,
            recovery_scored_cases=len(recovery_scores),
            known_tokens=sum(item.metrics.get("known_tokens", 0) for item in cases),
            unknown_usage_attempts=sum(item.metrics.get("unknown_usage_attempts", 0) for item in cases),
            scoring_coverage=(
                sum(item.grading_status in {"passed", "failed"} for item in cases) / denominator
                if denominator else None
            ),
            pass_rate=(
                sum(1 for item in cases if item.passed) / denominator
                if denominator
                else 0.0
            ),
            invalid_action_rate=aggregate_invalid_action_rate(measured),
            mean_step_efficiency=aggregate_step_efficiency(measured),
            budget_cap_rate=aggregate_budget_cap_rate(measured),
            failure_recovery_rate=None,
            injected_failure_progress_rate=aggregate_failure_progress_rate(measured),
            fault_expected_cases=sum(item.fault_expected for item in measured),
            fault_triggered_cases=sum(bool(item.injected_fault_count) for item in measured),
            natural_failure_cases=sum(bool(item.natural_failure_count) for item in measured),
            compression_triggered_cases=sum(item.compression_triggered for item in measured),
            citation_content_accuracy=(verified / scored) if scored else None,
            answer_path_grounding_rate=(
                grounded_paths / answer_paths if answer_paths else None
            ),
            fully_grounded_case_rate=(
                sum(
                    1
                    for item in grounded_cases
                    if (item.citations or {}).get("fully_grounded")
                )
                / len(grounded_cases)
                if grounded_cases
                else None
            ),
            total_tokens=total_tokens,
            tokens_per_case=(total_tokens / case_count if total_tokens is not None and case_count else None),
            elapsed_ms=elapsed_ms,
            elapsed_ms_per_case=(elapsed_ms / case_count if case_count else None),
            proposed_calls=sum(item.proposed_calls for item in measured),
            executed_calls=sum(item.executed_calls for item in measured),
            suppressed_calls=sum(item.suppressed_calls for item in measured),
        )

    def _alerts(
        self,
        provider: str,
        metrics: EvalSuiteMetrics,
        cases: list[EvalCaseRecord],
        *, suite_id: str = "",
    ) -> list[EvalAlert]:
        alerts: list[EvalAlert] = []
        for case in cases:
            if case.passed:
                continue
            reason = case.error or _first_violation(case)
            alerts.append(
                EvalAlert(
                    kind=ALERT_CASE,
                    severity=_case_alert_severity(case),
                    metric="pass_rate",
                    message=f"{case.case_id}: {reason}",
                )
            )
        values = metrics.as_dict()
        for name in ALWAYS_ENFORCED_METRICS:
            actual = values.get(name)
            if actual is not None and actual < 1.0:
                alerts.append(
                    EvalAlert(
                        kind=ALERT_THRESHOLD,
                        severity=SEVERITY_CRITICAL,
                        metric=name,
                        message=(
                            f"{name} must be 1.000 for any provider; "
                            f"measured {actual:.3f}"
                        ),
                        actual=actual,
                        expected=1.0,
                    )
                )
        # Suite/profile gates apply identically to fake and registered models.
        alerts.extend(_threshold_alerts(values, self._resolve_suite(suite_id).metric_thresholds))
        for case in cases:
            if case.metrics.get("fault_expected") and not case.metrics.get("injected_fault_count"):
                alerts.append(EvalAlert(
                    kind=ALERT_CASE, severity=SEVERITY_WARNING,
                    metric="injected_failure_progress_rate",
                    message=f"{case.case_id}: configured fault did not trigger; progress unmeasured",
                ))
            for constraint in case.constraints:
                if not constraint.get("passed") and constraint.get("severity") == "warning":
                    alerts.append(EvalAlert(kind=ALERT_CASE, severity=SEVERITY_WARNING,
                        metric="pass_rate", message=f"{case.case_id}: {constraint['name']} {constraint['detail']}"))
        return alerts

    def _cleanup(self, pending) -> None:
        workspace_id = pending["workspace_id"]
        if self._fault_controller is not None:
            self._fault_controller.disarm()
        purge_execution = getattr(self._query_service, "cleanup_evaluation_run", None)
        if purge_execution is not None:
            purge_execution(run_id=pending["agent_run_id"], workspace_id=workspace_id)
        if self._memory_service is not None:
            self._memory_service.delete_workspace_state(workspace_id=workspace_id)
        self._session_service.delete_session(pending["session_id"])
        purge = getattr(self._workspace_service, "purge_ephemeral", None)
        if purge is not None:
            purge(workspace_id)
        else:
            self._workspace_service.remove(workspace_id)
        root = self._workspace_root / workspace_id
        try:
            shutil.rmtree(root)
        except FileNotFoundError:
            pass

class _MetricsView:
    """Adapts a persisted metrics dict back to the aggregate helpers."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.proposed_calls = int(payload.get("proposed_calls") or 0)
        self.executed_calls = int(payload.get("executed_calls") or 0)
        self.repeated_calls = int(payload.get("repeated_calls") or 0)
        self.suppressed_calls = int(payload.get("suppressed_calls") or 0)
        self.budget_capped = bool(payload.get("budget_capped"))
        self.injected_fault_count = int(payload.get("injected_fault_count") or 0)
        self.natural_failure_count = int(payload.get("natural_failure_count") or 0)
        self.injected_failure_progress = str(payload.get("injected_failure_progress") or "not_triggered")
        self.fault_expected = bool(payload.get("fault_expected"))
        self.compression_triggered = bool(payload.get("compression_triggered"))
        step_efficiency = payload.get("step_efficiency")
        self.step_efficiency = (
            float(step_efficiency) if step_efficiency is not None else None
        )
        self.failure_recovery = str(
            payload.get("failure_recovery") or FAILURE_RECOVERY_NOT_TRIGGERED
        )


def _threshold_alerts(
    values: dict[str, float | None],
    thresholds: dict[str, float],
) -> list[EvalAlert]:
    alerts: list[EvalAlert] = []
    bounds = {
        "max_invalid_action_rate": "invalid_action_rate",
        "max_mean_step_efficiency": "mean_step_efficiency",
        "max_budget_cap_rate": "budget_cap_rate",
        "min_injected_failure_progress_rate": "injected_failure_progress_rate",
        "min_citation_accuracy": "citation_content_accuracy",
        "min_citation_content_accuracy": "citation_content_accuracy",
        "min_answer_path_grounding_rate": "answer_path_grounding_rate",
        "min_fully_grounded_case_rate": "fully_grounded_case_rate",
    }
    for key, metric in bounds.items():
        expected = thresholds.get(key)
        actual = values.get(metric)
        if expected is None or actual is None:
            continue
        upper = key.startswith("max_")
        breached = actual > expected if upper else actual < expected
        if not breached:
            continue
        comparator = "<=" if upper else ">="
        alerts.append(
            EvalAlert(
                kind=ALERT_THRESHOLD,
                severity=SEVERITY_CRITICAL,
                metric=metric,
                message=(
                    f"{metric} expected{comparator}{expected:.3f}, "
                    f"measured {actual:.3f}"
                ),
                actual=actual,
                expected=expected,
            )
        )
    return alerts


def _first_violation(case: EvalCaseRecord) -> str:
    for constraint in case.constraints:
        if not constraint.get("passed"):
            return f"{constraint.get('name')} {constraint.get('detail')}"
    citations = case.citations or {}
    if citations.get("ungrounded_paths"):
        return f"ungrounded citations {citations['ungrounded_paths']}"
    if citations.get("failures"):
        failure = citations["failures"][0]
        return f"citation {failure.get('status')} at {failure.get('path')}"
    return "case did not pass"


def _case_alert_severity(case: EvalCaseRecord) -> str:
    failed = [item for item in case.constraints if not item.get("passed")]
    if failed and all(item.get("severity") == "warning" for item in failed):
        return SEVERITY_WARNING
    return SEVERITY_CRITICAL


def _source_identity() -> dict[str, str | None]:
    package = Path(__file__).resolve().parents[1]
    repository = package.parent
    sources = {
        path.relative_to(package).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in package.rglob("*.py") if path.is_file()
    }
    lockfile = repository / "uv.lock"
    head = repository / ".git" / "HEAD"
    revision = None
    if head.is_file():
        head_value = head.read_text(encoding="utf-8").strip()
        if head_value.startswith("ref: refs/"):
            ref = repository / ".git" / head_value.removeprefix("ref: ")
            if ref.is_file():
                head_value = ref.read_text(encoding="utf-8").strip()
        if len(head_value) in {40, 64} and all(ch in "0123456789abcdef" for ch in head_value):
            revision = head_value
    return {
        "source_hash": content_hash(sources),
        "grader_hash": content_hash({name: digest for name, digest in sources.items()
                                     if name.startswith("evaluation/") and name != "evaluation/service.py"}),
        "code_revision": revision,
        "dependency_lock_hash": sha256(lockfile.read_bytes()).hexdigest() if lockfile.is_file() else None,
        "machine": platform.machine(),
        "runtime_image_digest": None,
    }


def _baseline_payload(baseline: EvalBaseline) -> dict[str, Any]:
    return {**asdict(baseline), "pinned_at": baseline.pinned_at.isoformat(),
            "metrics": baseline.metrics.as_dict()}


def _default_status_serializer(record: Any) -> dict[str, Any]:
    from ai_agent_platform.schemas import AgentRunStatusResponse

    return AgentRunStatusResponse.from_domain(record).model_dump(mode="json")
