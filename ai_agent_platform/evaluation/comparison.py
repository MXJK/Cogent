"""Evaluate deltas and regression alerts against one frozen reference."""

from typing import Any

from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.statistics import paired_task_report, repetition_report

from ai_agent_platform.evaluation.models import (
    ALERT_REGRESSION, METRIC_DIRECTIONS, SEVERITY_WARNING, EvalAlert, EvalRunRecord,
)


def metric_deltas(values, baseline) -> dict[str, float]:
    deltas = {}
    for metric, direction in METRIC_DIRECTIONS.items():
        if direction == "diagnostic" or values.get(metric) is None or baseline.get(metric) is None:
            continue
        difference = values[metric] - baseline[metric]
        deltas[metric] = difference if direction == "lower_is_better" else -difference
    return deltas


def _regression_alerts(values, baseline, tolerance) -> list[EvalAlert]:
    return _alerts_from_deltas(metric_deltas(values, baseline), values, baseline, tolerance)


def _alerts_from_deltas(deltas, values, baseline, tolerance) -> list[EvalAlert]:
    alerts = []
    for metric, delta in deltas.items():
        allowed = float(tolerance.get(metric, 0.0))
        if delta > allowed:
            alerts.append(EvalAlert(
                kind=ALERT_REGRESSION,
                severity=SEVERITY_WARNING,
                metric=metric,
                message=f"{metric} regressed by {delta:.3f} against the reference (tolerance {allowed:.3f})",
                actual=values[metric],
                expected=baseline[metric],
            ))
    return alerts


def compare_metrics(
    record: EvalRunRecord,
    baseline: dict[str, Any] | None,
    reference: EvalRunRecord | None,
    *, variable: str = "none",
) -> dict[str, Any]:
    report = {
        "status": "incomparable", "reason": "", "baseline_run_id": baseline["run_id"] if baseline else "",
        "deltas": {}, "alerts": [], "variable": variable,
        "current_run_id": record.run_id, "grader_version": record.evaluator_version,
        "current_manifest_hash": content_hash(record.manifest) if record.manifest else None,
        "reference_manifest_hash": content_hash(reference.manifest) if reference and reference.manifest else None,
    }
    allowed = {"none", "model", "environment.source_hash", "environment.llm_max_output_tokens",
               "environment.llm_max_retries", "environment.llm_timeout_seconds", "environment.llm_context_input_token_ratio"}
    if variable not in allowed:
        return {**report, "reason": "unsupported_variable"}
    if baseline is None:
        return {**report, "reason": "no_reference"}
    if record.status != "completed" or record.metrics is None:
        return {**report, "reason": "run_incomplete"}
    for key in ("suite_id", "provider", "model", "evaluator_version", "schema_version"):
        if variable == "model" and key in {"provider", "model"}:
            continue
        if getattr(record, key) != baseline.get(key):
            return {**report, "reason": f"{key}_mismatch"}
    if record.manifest is None or reference is None or reference.manifest is None:
        return {**report, "reason": "legacy_or_missing_manifest"}
    if record.manifest.get("profile") != "locked":
        return {**report, "reason": "resilience_profile"}
    if variable != "none" and (record.manifest.get("schema_version", 1) < 2 or reference.manifest.get("schema_version", 1) < 2):
        return {**report, "reason": "legacy_experiment_controls"}
    for key in ("schema_version", "analysis_version", "judge_mode", "task_metadata", "dataset_hash", "fixture_hash", "case_ids", "repetitions", "profile",
                "case_timeout_seconds", "suite_timeout_seconds", "fault_injection",
                "regression_tolerance"):
        if record.manifest.get(key) != reference.manifest.get(key):
            return {**report, "reason": f"{key}_mismatch"}
    current_env, reference_env = record.manifest.get("environment", {}), reference.manifest.get("environment", {})
    for key in sorted(set(current_env) | set(reference_env)):
        if variable == f"environment.{key}":
            continue
        if current_env.get(key) != reference_env.get(key):
            return {**report, "reason": f"environment.{key}_mismatch"}
    if variable == "model":
        changed = (record.provider, record.model) != (reference.provider, reference.model)
    elif variable.startswith("environment."):
        key = variable.split(".", 1)[1]
        changed = key in current_env and key in reference_env and current_env[key] != reference_env[key]
    else:
        changed = True
    if not changed:
        return {**report, "reason": "declared_variable_unchanged_or_missing"}
    if (
        reference.status != "completed"
        or record.completed_cases != record.total_cases
        or reference.completed_cases != reference.total_cases
        or any(item.grading_status not in {"passed", "failed"} for item in (*record.cases, *reference.cases))
    ):
        return {**report, "reason": "ungraded_trials"}
    paired = None
    if record.manifest.get("schema_version", 1) >= 2:
        for run in (record, reference):
            expected = run.manifest["case_ids"] * run.manifest["repetitions"]
            trial_ids = [item.trial_id for item in run.cases]
            if ([item.case_id for item in run.cases] != expected or run.total_cases != len(expected)
                    or not all(trial_ids) or len(trial_ids) != len(set(trial_ids))
                    or any(not item.artifact_hash for item in run.cases)):
                return {**report, "reason": "trial_plan_mismatch"}
        for current_trial, reference_trial in zip(record.cases, reference.cases):
            a, b = current_trial.metrics.get("execution_contract"), reference_trial.metrics.get("execution_contract")
            if not a or not b or any(not identity.get(key) for identity in (a, b) for key in ("normalized_prompt_hash", "tool_schema_hash")):
                return {**report, "reason": "missing_execution_contract"}
            # Source experiments may intentionally change prompts/tools; all other
            # experiments conservatively require the final normalized contract too.
            keys = ("thinking_level",) if variable == "environment.source_hash" else ("normalized_prompt_hash", "tool_schema_hash", "thinking_level")
            for key in keys:
                if a.get(key) != b.get(key):
                    return {**report, "reason": f"execution_contract.{key}_mismatch", "trial_id": current_trial.trial_id}
        if record.suite_id == "cogent_tasks_v1":
            if any(repetition_report(run)["status"] != "complete" for run in (record, reference)):
                return {**report, "reason": "task_scoring_incomplete"}
            paired = paired_task_report(record, reference)
    values = record.metrics.as_dict()
    reference_values = baseline["metrics"]
    deltas = metric_deltas(values, reference_values)
    if not deltas:
        return {**report, "reason": "no_measured_metrics"}
    result = {**report, "status": "comparable", "deltas": deltas, "paired": paired,
              "limitations": ["exploratory; model revision may be unknown", "cost and tokens never imply overall improvement"],
              "alerts": [
        item.as_dict() for item in _alerts_from_deltas(
            deltas, values, reference_values, record.manifest["regression_tolerance"],
        )
    ]}
    return {**result, "comparison_hash": content_hash(result)}
