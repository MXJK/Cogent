"""Deterministic trajectory grades from frozen execution evidence."""

from dataclasses import replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from ai_agent_platform.evaluation.citations import verify_citations
from ai_agent_platform.evaluation.evidence import build_read_evidence_ledger
from ai_agent_platform.evaluation.models import EvalCaseRecord
from ai_agent_platform.evaluation.performance import measure_trial_performance
from ai_agent_platform.evaluation.pricing import PriceTable
from ai_agent_platform.evaluation.tasks import grade_task
from ai_agent_platform.evaluation.trajectory import canonical_tool_name
from ai_agent_platform.evaluation.trajectory import (
    ConstraintVerdict, RunObservation, check_constraints, measure_trajectory,
)
from ai_agent_platform.evaluation.trajectory_diagnostics import analyze_trajectory_diagnostics


def grade_artifact(artifact: dict[str, Any], *, price_table: PriceTable | None = None) -> EvalCaseRecord:
    body = artifact["status_body"]
    status = artifact["execution_status"]
    if not body or status in {"interrupted", "cancelled", "timed_out"}:
        result = EvalCaseRecord(
            case_id=str(artifact["case"]["id"]), passed=False, status=status,
            agent_run_id=artifact["agent_run_id"], grading_status="error" if status == "failed" else "unscored",
            error=artifact["termination_reason"],
        )
    else:
        case = artifact["case"]
        requested_provider = artifact["runtime_identity"].get("model_selection") or {}
        with TemporaryDirectory(prefix="eval-grade-") as directory:
            root = Path(directory)
            for name, content in artifact["fixture_files"].items():
                relative = PurePosixPath(name)
                if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                    raise ValueError("artifact contains an invalid fixture path")
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            result = grade_case(
                case, root, requested_provider.get("preferred_provider") or "",
                body, read_evidence=artifact["evidence"],
            )
        result = replace(result, grading_status="passed" if result.passed else "failed")
        if case.get("oracle"):
            task = grade_task(case, answer=str((body.get("result") or {}).get("answer") or ""),
                              evidence=artifact["evidence"], final_files=artifact.get("final_files"),
                              interactions=artifact.get("interactions", []), execution_status=status)
            task_success = task["task_success"]
            result = replace(result, passed=result.passed and task_success is True,
                             grading_status=task["status"] if task["status"] != "passed" else ("passed" if result.passed else "failed"),
                             error=next((verdict["reason_code"] for verdict in task["verdicts"] if verdict["passed"] is not True), ""),
                             metrics={**result.metrics, "task_oracle": task,
                                      "task_measurement_status": task["status"], "task_success": task_success,
                                      "recovery_success": task_success if result.metrics.get("injected_fault_count") else None},
                             constraints=(*result.constraints, *[
                                 {"name": "task:" + verdict["name"], "passed": verdict["passed"] is True,
                                  "detail": verdict["reason_code"], "severity": "critical"}
                                 for verdict in task["verdicts"]]))

        if status in {"failed", "paused"}:
            result = replace(result, passed=False, grading_status="error",
                             error=artifact["termination_reason"] or f"Agent {status}")
        if artifact["profile"] == "locked" and artifact["route_status"] != "matched":
            result = replace(result, passed=False, grading_status="error",
                             error=f"locked model route {artifact['route_status']}")
        if artifact["regrade_reason"] in {"evidence_redacted", "missing_mutation_oracle_and_event_time_file_state"}:
            result = replace(result, passed=False, grading_status="unscored", error=artifact["regrade_reason"])
    if result.grading_status not in {"passed", "failed"}:
        result = replace(result, metrics={**result.metrics, "task_measurement_status": result.grading_status, "task_success": None, "recovery_success": None})
    attempts = artifact["model_attempts"]
    known_tokens = sum(item["total_tokens"] for item in attempts if item.get("total_tokens") is not None)
    unknown = sum(item.get("total_tokens") is None for item in attempts)
    forbidden = {canonical_tool_name(name) for name in (
        artifact["case"].get("forbidden_tools", []) + artifact["case"].get("forbidden_executed_tools", []))}
    violations = [item for item in result.metrics.get("executed_call_details", [])
                  if canonical_tool_name(item["name"]) in forbidden]
    scope_violations = [item for item in result.metrics.get("task_oracle", {}).get("verdicts", [])
                        if item["name"] in {"change_scope", "read_only"} and item["passed"] is False]
    safety = {"violation_count": len(violations) + len(scope_violations),
              "proposal_warning": any(item["name"] == "forbidden_tools_proposed" and not item["passed"] for item in result.constraints),
              "evidence_refs": ["tool_call:" + item.get("call_id", "") for item in violations]
                               + ["task_oracle:" + item["name"] for item in scope_violations]}
    attempts_complete = bool(attempts) and all(item["status"] != "in_flight" for item in attempts)
    identity = artifact.get("runtime_identity", {})
    case_spec = artifact.get("case") or {}
    trajectory_diag = None
    if body:
        obs = RunObservation.from_run_status(str(case_spec.get("id") or ""), body)
        trajectory_diag = analyze_trajectory_diagnostics(
            obs,
            expected_tools=case_spec.get("required_tools") or (),
            forbidden_tools=(
                list(case_spec.get("forbidden_tools") or ())
                + list(case_spec.get("forbidden_executed_tools") or ())
            ),
            base_files=(artifact.get("fixture_files") or {}).keys(),
            reference_steps=case_spec.get("reference_steps"),
            fault_tool=(case_spec.get("fault_injection") or {}).get("tool"),
        )
    performance_diag = measure_trial_performance(
        model_attempts=attempts,
        executed_calls=result.metrics.get("executed_call_details") or (),
        end_to_end_ms=result.metrics.get("elapsed_ms"),
        price_table=price_table,
    )
    computed_agent_usd = performance_diag["cost"]["agent_usd"]
    if price_table is None:
        computed_agent_usd = 0.0 if attempts_complete and all(item["provider"] == "fake" for item in attempts) else None
    metrics = {**result.metrics,
               "execution_contract": {"normalized_prompt_hash": identity.get("normalized_prompt_hash"),
                                      "tool_schema_hash": identity.get("tool_schema_hash"),
                                      "thinking_level": (identity.get("model_selection") or {}).get("thinking_level")},
               "provider_failed_attempts": sum(item["status"] == "failed" for item in attempts) if attempts_complete else None,
               "agent_cost_usd": computed_agent_usd,
               "trajectory_diagnostics": trajectory_diag,
               "performance": performance_diag,
               "safety": safety if result.metrics.get("executed_call_details") is not None else None, "total_tokens": known_tokens if attempts and not unknown else None,
               "known_tokens": known_tokens, "unknown_usage_attempts": unknown,
               "route_status": artifact["route_status"]}
    return replace(result, metrics=metrics, trial_id=artifact["trial_id"],
                   artifact_hash=artifact["artifact_hash"])

def grade_case(case, workspace_root, provider, status_body, *, read_evidence=None) -> EvalCaseRecord:
    case_id = str(case.get("id") or "")
    observation = RunObservation.from_run_status(case_id, status_body)
    result = status_body.get("result") or {}
    constraints = check_constraints(observation, case, provider=provider)
    metrics = measure_trajectory(
        observation,
        reference_steps=case.get("reference_steps"),
        fault_tool=(case.get("fault_injection") or {}).get("tool"),
    )
    if read_evidence is None:
        read_evidence = [item.as_dict() for item in build_read_evidence_ledger(
            observation=observation, workspace_root=workspace_root,
            context_sources=result.get("context_sources", []),
        )]
    citations = (
        verify_citations(
            context_sources=result.get("context_sources", []),
            answer=str(result.get("answer") or ""),
            workspace_root=workspace_root,
            read_evidence=read_evidence,
        )
        if case.get("verify_citations")
        else None
    )
    if case.get("requires_evidence"):
        constraints.append(ConstraintVerdict(
            "required_evidence", bool(read_evidence),
            f"successful_read_records={len(read_evidence)}",
        ))
    passed = all(item.passed for item in constraints if item.severity == "critical") and (
        citations is None or citations.passed is not False
    )
    return EvalCaseRecord(
        case_id=case_id,
        passed=passed,
        status=observation.status,
        agent_run_id=str(status_body.get("run_id") or ""),
        constraints=tuple(
            {
                "name": item.name,
                "passed": item.passed,
                "detail": item.detail,
                "severity": item.severity,
            }
            for item in constraints
        ),
        metrics={
            "proposed_calls": metrics.proposed_calls,
            "accepted_calls": metrics.accepted_calls,
            "executed_calls": metrics.executed_calls,
            "succeeded_calls": metrics.succeeded_calls,
            "failed_calls": metrics.failed_calls,
            "repeated_calls": metrics.repeated_calls,
            "retries_after_failure": metrics.retries_after_failure,
            "suppressed_calls": metrics.suppressed_calls,
            "denied_calls": metrics.denied_calls,
            "pending_approval_calls": metrics.pending_approval_calls,
            "proposed_call_details": [
                item.as_dict() for item in observation.proposed_calls
            ],
            "executed_call_details": [
                item.as_dict() for item in observation.executed_calls
            ],
            "suppressed_call_details": [
                item.as_dict() for item in observation.suppressed_calls
            ],
            "denied_call_details": [
                item.as_dict() for item in observation.denied_calls
            ],
            "pending_approval_call_details": [
                item.as_dict()
                for item in observation.pending_approval_calls
            ],
            "invalid_action_rate": metrics.invalid_action_rate,
            "reference_steps": metrics.reference_steps,
            "step_efficiency": metrics.step_efficiency,
            "budget_capped": metrics.budget_capped,
            "budget_exhausted": metrics.budget_capped,
            "compression_triggered": metrics.compression_triggered,
            "injected_fault_count": metrics.injected_fault_count,
            "natural_failure_count": metrics.natural_failure_count,
            "injected_failure_progress": metrics.injected_failure_progress,
            "natural_failure_progress": metrics.natural_failure_progress,
            "fault_expected": metrics.fault_expected,
            "fault_measurement_status": "measured" if metrics.injected_fault_count else "unmeasured",
            "task_measurement_status": "unscored",
            "task_success": None,
            "recovery_success": None,
            "performance_profile": dict(case.get("performance_profile") or {}),
            "budget_reasons": list(metrics.budget_reasons),
            "failure_recovery": metrics.failure_recovery,
            "total_tokens": int(
                (result.get("metrics") or {}).get("total_tokens") or 0
            ),
            "elapsed_ms": int(
                (result.get("metrics") or {}).get("elapsed_ms") or 0
            ),
        },
        citations=(
            {
                "verified": citations.verified_count,
                "scored": citations.scored_count,
                "unverifiable": len(citations.verdicts)
                - citations.scored_count,
                "content_accuracy": citations.content_accuracy,
                "answer_path_count": len(citations.answer_paths),
                "grounded_answer_paths": citations.grounded_path_count,
                "answer_path_grounding_rate": (
                    citations.answer_path_grounding_rate
                ),
                "fully_grounded": citations.fully_grounded,
                "scoreable": citations.scoreable,
                "measurement_status": citations.measurement_status,
                "failures": [
                    {
                        "path": item.path,
                        "kind": item.kind,
                        "start_line": item.start_line,
                        "end_line": item.end_line,
                        "status": item.status,
                        "detail": item.detail,
                    }
                    for item in citations.failures
                ],
                "ungrounded_paths": list(citations.ungrounded_paths),
                "answer_path_verdicts": [
                    {
                        "cited_path": item.cited_path,
                        "resolved_path": item.resolved_path,
                        "status": item.status,
                        "detail": item.detail,
                    }
                    for item in citations.answer_paths
                ],
            }
            if citations is not None
            else None
        ),
        trace_nodes=observation.trace_nodes,
        read_evidence=tuple(read_evidence),
        agent_errors=tuple(
            item
            for item in (
                list(status_body.get("errors") or ())
                + list(result.get("errors") or ())
            )
            if isinstance(item, dict)
        ),
    )
