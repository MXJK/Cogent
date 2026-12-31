"""Versioned task-level summaries and paired cluster bootstrap (no model calls)."""
from __future__ import annotations

from collections import Counter
from math import comb
from random import Random
from statistics import mean
from typing import Any

from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.models import EvalRunRecord
from ai_agent_platform.evaluation.performance import aggregate_performance
from ai_agent_platform.evaluation.pricing import PriceTable, compute_trial_cost
from ai_agent_platform.evaluation.trajectory_diagnostics import aggregate_trajectory_diagnostics

ANALYSIS_VERSION = "paired_tasks_v1"
BOOTSTRAP_SEED = 20261114
BOOTSTRAP_SAMPLES = 2000


def _rate(numerator, denominator):
    return numerator / denominator if denominator else None


def repetition_report(
    record: EvalRunRecord,
    *,
    k: int = 3,
    price_table: PriceTable | None = None,
) -> dict[str, Any]:
    if not 1 <= k <= 10:
        raise ValueError("k must be between 1 and 10")
    manifest = record.manifest or {}
    ids = manifest.get("case_ids", [])
    repetitions = manifest.get("repetitions", 0)
    metadata = manifest.get("task_metadata", {})
    tasks = []
    for case_id in ids:
        trials = [item for item in record.cases if item.case_id == case_id]
        scored = [item for item in trials if item.grading_status in {"passed", "failed"}
                  and isinstance(item.metrics.get("task_success"), bool)]
        successes = sum(item.metrics["task_success"] for item in scored)
        count = len(scored)
        tasks.append({
            "case_id": case_id, "category": metadata.get(case_id, {}).get("category", "unknown"),
            "planned": repetitions, "observed": len(trials), "scored": count, "successes": successes,
            "task_success_rate": _rate(successes, count),
            "delivery_success_rate": _rate(sum(item.passed and item.metrics.get("task_success") is True for item in trials), repetitions),
            "scoring_coverage": _rate(count, repetitions),
            "pass_power_k": comb(successes, k) / comb(count, k) if count >= k else None,
            "pass_at_k": 1 - comb(count - successes, k) / comb(count, k) if count >= k else None,
            "trial_refs": [{"trial_id": item.trial_id, "artifact_hash": item.artifact_hash,
                            "grading_status": item.grading_status} for item in trials],
        })
    def aggregate(rows):
        rates = [item["task_success_rate"] for item in rows if item["task_success_rate"] is not None]
        eligible = [item for item in rows if item["pass_power_k"] is not None]
        return {"task_count": len(rows), "scored_task_count": len(rates),
                "mean_task_success_rate": mean(rates) if rates else None,
                "pass_power_k": mean(item["pass_power_k"] for item in eligible) if eligible else None,
                "pass_at_k": mean(item["pass_at_k"] for item in eligible) if eligible else None,
                "k_eligible_tasks": len(eligible), "k_task_coverage": _rate(len(eligible), len(rows)),
                "scoring_coverage": _rate(sum(item["scored"] for item in rows), sum(item["planned"] for item in rows))}
    planned = record.total_cases
    scored_count = sum(item["scored"] for item in tasks)
    complete = bool(tasks) and record.status == "completed" and len(record.cases) == planned and all(
        item["scored"] == item["planned"] for item in tasks)
    retry_known = [item for item in record.cases if item.metrics.get("provider_failed_attempts") is not None]
    usage = [item.metrics.get("total_tokens") for item in record.cases]
    safety = [item.metrics.get("safety") for item in record.cases if item.metrics.get("safety") is not None]
    known_usd = [item.metrics.get("agent_cost_usd") for item in record.cases]
    agent_usd = sum(known_usd) if len(known_usd) == planned and planned and None not in known_usd else None
    cost_basis = "fake_provider_no_charge" if record.provider == "fake" else "unmeasured"
    cost_reason = "environment_cost_unmeasured; no billing or price estimates imported"
    price_table_version = None
    trial_performances = [
        item.metrics["performance"]
        for item in record.cases
        if isinstance(item.metrics.get("performance"), dict)
    ]
    if price_table is not None and trial_performances:
        recomputed = []
        for item in record.cases:
            perf = item.metrics.get("performance")
            if isinstance(perf, dict):
                tokens_block = perf.get("tokens") or {}
                synth_attempts = [{
                    "provider": record.provider,
                    "model": record.model,
                    "status": "completed",
                    "input_tokens": tokens_block.get("input_tokens"),
                    "cached_input_tokens": tokens_block.get("cached_input_tokens"),
                    "uncached_input_tokens": tokens_block.get("uncached_input_tokens"),
                    "output_tokens": tokens_block.get("output_tokens"),
                    "thoughts_tokens": tokens_block.get("thoughts_tokens"),
                    "total_tokens": tokens_block.get("total_tokens"),
                }] if tokens_block.get("attempt_count") else []
                recomputed.append({
                    **perf,
                    "cost": compute_trial_cost(
                        synth_attempts,
                        price_table=price_table,
                        judge_cost_usd=0.0 if manifest.get("judge_mode") == "disabled" else None,
                    ),
                })
        trial_performances = recomputed
        price_table_version = price_table.version
    perf_summary = (
        aggregate_performance(
            trial_performances,
            resolved_flags=[item.metrics.get("task_success") for item in record.cases if isinstance(item.metrics.get("performance"), dict)],
            planned_trials=planned,
            price_table=price_table,
        )
        if trial_performances
        else None
    )
    if price_table is not None and perf_summary is not None:
        agent_usd = perf_summary["cost"]["agent_usd"]
        cost_basis = perf_summary["cost"]["basis"]
        cost_reason = "environment_cost_unmeasured; estimated from declared versioned price table"
    traj_diags = [
        item.metrics["trajectory_diagnostics"]
        for item in record.cases
        if isinstance(item.metrics.get("trajectory_diagnostics"), dict)
    ]
    result = {
        "analysis_version": ANALYSIS_VERSION, "run_id": record.run_id,
        "manifest_hash": content_hash(manifest) if manifest else None, "grader_version": record.evaluator_version,
        "status": "complete" if complete else "incomplete", "k": k,
        "planned_trials": planned, "observed_trials": len(record.cases), "scored_trials": scored_count,
        "task_success_rate": _rate(sum(item["successes"] for item in tasks), scored_count),
        "delivery_success_rate": _rate(sum(item.passed and item.metrics.get("task_success") is True for item in record.cases), planned) if tasks else None,
        "execution_errors": sum(item.status in {"failed", "timed_out", "cancelled", "interrupted", "paused"} for item in record.cases),
        "grading_errors": sum(item.grading_status == "error" for item in record.cases),
        "execution_statuses": dict(Counter(item.status for item in record.cases)),
        "safety": {"violation_count": sum(item["violation_count"] for item in safety) if safety else None,
                   "violation_trials": sum(item["violation_count"] > 0 for item in safety),
                   "proposal_warning_trials": sum(item["proposal_warning"] for item in safety),
                   "coverage": _rate(len(safety), planned)},
        "first_delivery_success_rate": _rate(sum(item.passed and item.metrics.get("task_success") is True
                                                 and item.metrics["provider_failed_attempts"] == 0 for item in retry_known), planned) if retry_known else None,
        "retry_measurement_coverage": _rate(len(retry_known), planned),
        "successful_deliveries_after_provider_retry": sum(item.passed and item.metrics.get("task_success") is True
                                                           and item.metrics["provider_failed_attempts"] > 0 for item in retry_known),
        "tokens": {"total": sum(usage) if usage and len(usage) == planned and None not in usage else None,
                   "known": sum(item.metrics.get("known_tokens", 0) for item in record.cases),
                   "unknown_usage_attempts": sum(item.metrics.get("unknown_usage_attempts", 0) for item in record.cases)},
        "cost": {"currency": "USD", "agent": agent_usd, "judge": 0.0 if manifest.get("judge_mode") == "disabled" else None,
                 "environment": None, "total": None, "price_table_version": price_table_version,
                 "basis": cost_basis,
                 "reason": cost_reason},
        "trajectory_diagnostics": aggregate_trajectory_diagnostics(traj_diags) if traj_diags else None,
        "performance": perf_summary,
        "tasks": tasks, **aggregate(tasks),
        "categories": {category: aggregate([item for item in tasks if item["category"] == category])
                       for category in sorted({item["category"] for item in tasks})},
        "limitations": ["exploratory_small_sample", "pass_at_k_is_not_single_attempt_success",
                        "first_delivery_excludes_provider_retries_not_normal_tool_turns",
                        "missing_trials_are_not_valid_trials", "no_overall_quality_cost_score"],
    }
    return {**result, "report_hash": content_hash(result)}


def _interval(values):
    """Resample whole tasks, preserving every repetition and both experiment arms."""
    if len(values) < 2:
        return None
    rng = Random(BOOTSTRAP_SEED)
    samples = sorted(mean(rng.choices(values, k=len(values))) for _ in range(BOOTSTRAP_SAMPLES))
    return [samples[int((BOOTSTRAP_SAMPLES - 1) * .025)], samples[int((BOOTSTRAP_SAMPLES - 1) * .975)]]


def paired_task_report(current: EvalRunRecord, reference: EvalRunRecord) -> dict[str, Any]:
    current_report, reference_report = repetition_report(current), repetition_report(reference)
    refs = {item["case_id"]: item for item in reference_report["tasks"]}
    pairs = []
    for task in current_report["tasks"]:
        other = refs[task["case_id"]]
        pairs.append({"case_id": task["case_id"], "category": task["category"],
                      "current": task["task_success_rate"], "reference": other["task_success_rate"],
                      "difference": task["task_success_rate"] - other["task_success_rate"],
                      "current_trials": task["trial_refs"], "reference_trials": other["trial_refs"]})
    def group(rows):
        values = [item["difference"] for item in rows]
        return {"task_count": len(values), "difference": mean(values) if values else None,
                "interval_95": _interval(values)}
    # Efficiency only on the same task/repetition where both delivered successfully.
    successful_pairs = []
    for a, b in zip(current.cases, reference.cases):
        if a.passed and b.passed and a.metrics.get("task_success") is True and b.metrics.get("task_success") is True:
            successful_pairs.append((a, b))
    efficiency = {}
    for metric in ("total_tokens", "elapsed_ms", "agent_cost_usd"):
        measured = [(a.metrics[metric], b.metrics[metric]) for a, b in successful_pairs
                    if a.metrics.get(metric) is not None and b.metrics.get(metric) is not None]
        efficiency[metric] = {"paired_trials": len(measured), "eligible_successful_pairs": len(successful_pairs),
                              "current_mean": mean(a for a, _ in measured) if measured else None,
                              "reference_mean": mean(b for _, b in measured) if measured else None,
                              "difference": mean(a - b for a, b in measured) if measured else None}
    return {"analysis_version": ANALYSIS_VERSION, "direction": "current_minus_reference",
            "method": "paired_task_cluster_percentile_bootstrap", "resampling_unit": "task_id",
            "seed": BOOTSTRAP_SEED, "resamples": BOOTSTRAP_SAMPLES,
            "confidence_level": .95, "exploratory": True, **group(pairs),
            "categories": {category: group([item for item in pairs if item["category"] == category])
                           for category in sorted({item["category"] for item in pairs})},
            "pairs": pairs, "successful_pair_efficiency": efficiency,
            "current_report_hash": current_report["report_hash"], "reference_report_hash": reference_report["report_hash"]}
