"""Performance evaluation metrics: granular Tokens, Latency breakdown, and Cost.

Follows the platform's strict accounting rules:
- Failed and retried attempts remain in totals.
- Missing attempt usage keeps exact totals as ``None`` while exposing observed lower bounds.
- Quantiles always declare ``sample_count`` so small samples are never overstated.
- Cost separates agent, judge, and environment USD and preserves ``basis`` and
  ``price_table_version``.
"""

from __future__ import annotations

from collections import defaultdict
import math
from statistics import mean
from typing import Any, Mapping, Sequence

from ai_agent_platform.evaluation.pricing import PriceTable, compute_trial_cost
from ai_agent_platform.evaluation.trajectory_diagnostics import tool_role


PERFORMANCE_METRICS_VERSION = "performance-1.0"


def _percentile(values: Sequence[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(item) for item in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    index = (len(ordered) - 1) * quantile
    low = math.floor(index)
    high = math.ceil(index)
    if low == high:
        return round(ordered[low], 3)
    weight = index - low
    return round(ordered[low] * (1.0 - weight) + ordered[high] * weight, 3)


def summarize_distribution(values: Sequence[float | int]) -> dict[str, Any]:
    clean = [float(item) for item in values if item is not None]
    if not clean:
        return {
            "sample_count": 0,
            "mean": None,
            "p50": None,
            "p90": None,
            "p95": None,
            "min": None,
            "max": None,
            "small_sample_warning": True,
        }
    return {
        "sample_count": len(clean),
        "mean": round(mean(clean), 3),
        "p50": _percentile(clean, 0.50),
        "p90": _percentile(clean, 0.90),
        "p95": _percentile(clean, 0.95),
        "min": round(min(clean), 3),
        "max": round(max(clean), 3),
        "small_sample_warning": len(clean) < 20,
    }


def measure_trial_performance(
    *,
    model_attempts: Sequence[Mapping[str, Any]],
    executed_calls: Sequence[Mapping[str, Any]] = (),
    end_to_end_ms: float | int | None = None,
    verifier_elapsed_ms: float | int | None = None,
    price_table: PriceTable | None = None,
    billing_override_usd: float | None = None,
    judge_cost_usd: float | None = 0.0,
    environment_cost_usd: float | None = None,
) -> dict[str, Any]:
    """Compute trial-level Token, Latency, and Cost metrics."""
    attempts = list(model_attempts)
    attempts_complete = bool(attempts) and all(item.get("status") != "in_flight" for item in attempts)

    # --- Token breakdown ---
    def _sum_exact(field: str) -> int | None:
        if not attempts_complete:
            return None
        vals = [item.get(field) for item in attempts]
        if any(value is None for value in vals):
            return None
        return sum(int(value) for value in vals)

    def _sum_known(field: str) -> int:
        return sum(int(item[field]) for item in attempts if item.get(field) is not None)

    total_tokens = _sum_exact("total_tokens")
    known_total_tokens = _sum_known("total_tokens")
    input_tokens = _sum_exact("input_tokens")
    output_tokens = _sum_exact("output_tokens")
    thoughts_tokens = _sum_exact("thoughts_tokens")
    known_input_tokens = _sum_known("input_tokens")
    known_output_tokens = _sum_known("output_tokens")
    known_thoughts_tokens = _sum_known("thoughts_tokens")

    cached_vals = [item.get("cached_input_tokens") for item in attempts if item.get("cached_input_tokens") is not None]
    cached_input_tokens = sum(int(v) for v in cached_vals) if cached_vals else None
    uncached_vals = [item.get("uncached_input_tokens") for item in attempts if item.get("uncached_input_tokens") is not None]
    uncached_input_tokens = sum(int(v) for v in uncached_vals) if uncached_vals else None

    unknown_usage_attempts = sum(1 for item in attempts if item.get("total_tokens") is None)
    failed_attempts = [item for item in attempts if item.get("status") == "failed"]
    failed_attempt_tokens = sum(int(item["total_tokens"]) for item in failed_attempts if item.get("total_tokens") is not None)

    prompt_cache_hit_rate = (
        round(min(1.0, cached_input_tokens / known_input_tokens), 4)
        if cached_input_tokens is not None and known_input_tokens > 0
        else None
    )
    output_to_input_ratio = (
        round(known_output_tokens / known_input_tokens, 4)
        if known_input_tokens > 0 and any(item.get("output_tokens") is not None for item in attempts)
        else None
    )
    failed_attempt_token_ratio = (
        round(failed_attempt_tokens / known_total_tokens, 4)
        if known_total_tokens > 0
        else (0.0 if attempts and not failed_attempts else None)
    )
    attempt_inputs = [int(item["input_tokens"]) for item in attempts if item.get("input_tokens") is not None]

    tokens_section = {
        "total_tokens": total_tokens,
        "known_total_tokens": known_total_tokens,
        "input_tokens": input_tokens,
        "known_input_tokens": known_input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "uncached_input_tokens": uncached_input_tokens,
        "output_tokens": output_tokens,
        "known_output_tokens": known_output_tokens,
        "thoughts_tokens": thoughts_tokens,
        "known_thoughts_tokens": known_thoughts_tokens,
        "attempt_count": len(attempts),
        "failed_attempt_count": len(failed_attempts),
        "unknown_usage_attempts": unknown_usage_attempts,
        "failed_attempt_tokens": failed_attempt_tokens,
        "failed_attempt_token_ratio": failed_attempt_token_ratio,
        "prompt_cache_hit_rate": prompt_cache_hit_rate,
        "output_to_input_ratio": output_to_input_ratio,
        "peak_attempt_input_tokens": max(attempt_inputs) if attempt_inputs else None,
        "mean_attempt_input_tokens": round(mean(attempt_inputs), 2) if attempt_inputs else None,
    }

    # --- Latency breakdown ---
    llm_latencies = [float(item["latency_ms"]) for item in attempts if item.get("latency_ms") is not None]
    ttft_values = [float(item["ttft_ms"]) for item in attempts if item.get("ttft_ms") is not None]
    llm_total_ms = round(sum(llm_latencies), 3) if llm_latencies else None

    tool_latencies: list[float] = []
    tool_ms_by_role: dict[str, float] = defaultdict(float)
    for call in executed_calls:
        raw_dur = call.get("duration_ms")
        if raw_dur is not None:
            dur = max(0.0, float(raw_dur))
            tool_latencies.append(dur)
            tool_ms_by_role[tool_role(str(call.get("name") or ""))] += dur
    tool_total_ms = round(sum(tool_latencies), 3) if tool_latencies else (0.0 if not executed_calls else None)

    e2e = round(max(0.0, float(end_to_end_ms)), 3) if end_to_end_ms is not None else None
    if e2e is not None and llm_total_ms is not None and tool_total_ms is not None:
        overhead_ms = round(max(0.0, e2e - llm_total_ms - tool_total_ms), 3)
        denom = e2e if e2e > 0 else (llm_total_ms + tool_total_ms + overhead_ms)
        time_breakdown_ratio = (
            {
                "llm": round(min(1.0, llm_total_ms / denom), 4),
                "tool": round(min(1.0, tool_total_ms / denom), 4),
                "overhead": round(min(1.0, overhead_ms / denom), 4),
            }
            if denom > 0
            else None
        )
    else:
        overhead_ms = None
        time_breakdown_ratio = None

    latency_section = {
        "end_to_end_ms": e2e,
        "llm_total_ms": llm_total_ms,
        "llm_call_ms": summarize_distribution(llm_latencies),
        "ttft_ms": summarize_distribution(ttft_values),
        "tool_total_ms": tool_total_ms,
        "tool_call_ms": summarize_distribution(tool_latencies),
        "tool_ms_by_role": {key: round(val, 3) for key, val in sorted(tool_ms_by_role.items())},
        "orchestration_overhead_ms": overhead_ms,
        "time_breakdown_ratio": time_breakdown_ratio,
        "verifier_elapsed_ms": round(max(0.0, float(verifier_elapsed_ms)), 3) if verifier_elapsed_ms is not None else None,
    }

    # --- Cost accounting ---
    cost_section = compute_trial_cost(
        attempts,
        price_table=price_table,
        billing_override_usd=billing_override_usd,
        judge_cost_usd=judge_cost_usd,
        environment_cost_usd=environment_cost_usd,
    )

    return {
        "performance_version": PERFORMANCE_METRICS_VERSION,
        "tokens": tokens_section,
        "latency": latency_section,
        "cost": cost_section,
    }


def aggregate_performance(
    trial_performances: Sequence[Mapping[str, Any]],
    *,
    resolved_flags: Sequence[bool | None] | None = None,
    planned_trials: int | None = None,
    price_table: PriceTable | None = None,
    max_tokens_budget: int | None = None,
    max_cost_usd_budget: float | None = None,
) -> dict[str, Any]:
    """Aggregate Token, Latency, and Cost across a benchmark run."""
    items = list(trial_performances)
    observed = len(items)
    planned = planned_trials if planned_trials is not None else observed
    flags = list(resolved_flags) if resolved_flags is not None else [None] * observed
    resolved_count = sum(1 for flag in flags if flag is True)

    # --- Tokens rollup ---
    all_complete = observed == planned and observed > 0
    exact_totals = [(item.get("tokens") or {}).get("total_tokens") for item in items]
    suite_total_tokens = (
        sum(int(v) for v in exact_totals)
        if all_complete and all(v is not None for v in exact_totals)
        else None
    )
    known_total_tokens = sum(int((item.get("tokens") or {}).get("known_total_tokens") or 0) for item in items)
    known_input_tokens = sum(int((item.get("tokens") or {}).get("known_input_tokens") or 0) for item in items)
    known_output_tokens = sum(int((item.get("tokens") or {}).get("known_output_tokens") or 0) for item in items)
    known_thoughts_tokens = sum(int((item.get("tokens") or {}).get("known_thoughts_tokens") or 0) for item in items)
    cached_items = [
        int((item.get("tokens") or {})["cached_input_tokens"])
        for item in items
        if (item.get("tokens") or {}).get("cached_input_tokens") is not None
    ]
    cached_total = sum(cached_items) if cached_items else None
    failed_attempt_tokens = sum(int((item.get("tokens") or {}).get("failed_attempt_tokens") or 0) for item in items)
    unknown_usage_attempts = sum(int((item.get("tokens") or {}).get("unknown_usage_attempts") or 0) for item in items)

    trial_token_samples = [
        int((item.get("tokens") or {})["total_tokens"])
        for item in items
        if (item.get("tokens") or {}).get("total_tokens") is not None
    ]
    resolved_token_samples = [
        int((item.get("tokens") or {})["total_tokens"])
        for item, flag in zip(items, flags)
        if flag is True and (item.get("tokens") or {}).get("total_tokens") is not None
    ]
    unresolved_token_samples = [
        int((item.get("tokens") or {})["total_tokens"])
        for item, flag in zip(items, flags)
        if flag is False and (item.get("tokens") or {}).get("total_tokens") is not None
    ]

    # --- Latency rollup ---
    e2e_samples = [
        float((item.get("latency") or {})["end_to_end_ms"])
        for item in items
        if (item.get("latency") or {}).get("end_to_end_ms") is not None
    ]
    llm_totals = [
        float((item.get("latency") or {})["llm_total_ms"])
        for item in items
        if (item.get("latency") or {}).get("llm_total_ms") is not None
    ]
    tool_totals = [
        float((item.get("latency") or {})["tool_total_ms"])
        for item in items
        if (item.get("latency") or {}).get("tool_total_ms") is not None
    ]
    verifier_samples = [
        float((item.get("latency") or {})["verifier_elapsed_ms"])
        for item in items
        if (item.get("latency") or {}).get("verifier_elapsed_ms") is not None
    ]
    ttft_means = [
        float(((item.get("latency") or {}).get("ttft_ms") or {})["mean"])
        for item in items
        if ((item.get("latency") or {}).get("ttft_ms") or {}).get("mean") is not None
    ]
    total_e2e_ms = round(sum(e2e_samples), 3) if e2e_samples else None

    # --- Cost rollup ---
    agent_costs = [(item.get("cost") or {}).get("agent_usd") for item in items]
    known_agent_costs = [
        float((item.get("cost") or {})["known_estimated_agent_usd"])
        for item in items
        if (item.get("cost") or {}).get("known_estimated_agent_usd") is not None
    ]
    suite_agent_usd = (
        round(sum(float(v) for v in agent_costs), 8)
        if all_complete and all(v is not None for v in agent_costs)
        else None
    )
    known_estimated_agent_usd = round(sum(known_agent_costs), 8) if known_agent_costs else None
    judge_costs = [(item.get("cost") or {}).get("judge_usd") for item in items]
    env_costs = [(item.get("cost") or {}).get("environment_usd") for item in items]
    suite_judge_usd = (
        round(sum(float(v) for v in judge_costs), 8)
        if all_complete and all(v is not None for v in judge_costs)
        else None
    )
    suite_env_usd = (
        round(sum(float(v) for v in env_costs), 8)
        if all_complete and all(v is not None for v in env_costs)
        else None
    )
    suite_total_usd = (
        round(suite_agent_usd + suite_judge_usd + suite_env_usd, 8)
        if suite_agent_usd is not None and suite_judge_usd is not None and suite_env_usd is not None
        else None
    )
    bases = {str((item.get("cost") or {}).get("basis") or "unmeasured") for item in items}
    if not items:
        suite_basis = "unmeasured"
    elif len(bases) == 1:
        suite_basis = next(iter(bases))
    elif suite_agent_usd is not None:
        suite_basis = "mixed_measured"
    else:
        suite_basis = "partial_estimate" if known_estimated_agent_usd is not None else "unmeasured"

    cost_per_trial_usd = round(suite_agent_usd / observed, 8) if suite_agent_usd is not None and observed else None
    cost_per_resolved_usd = (
        round(suite_agent_usd / resolved_count, 8)
        if suite_agent_usd is not None and resolved_count > 0
        else None
    )
    tokens_per_resolved = (
        round((suite_total_tokens if suite_total_tokens is not None else known_total_tokens) / resolved_count, 2)
        if resolved_count > 0 and (suite_total_tokens is not None or known_total_tokens > 0)
        else None
    )
    latency_per_resolved_ms = (
        round(total_e2e_ms / resolved_count, 3)
        if total_e2e_ms is not None and resolved_count > 0
        else None
    )

    budget_status: dict[str, Any] = {
        "max_tokens_budget": max_tokens_budget,
        "tokens_within_budget": (
            known_total_tokens <= max_tokens_budget if max_tokens_budget is not None else None
        ),
        "max_cost_usd_budget": max_cost_usd_budget,
        "cost_within_budget": (
            suite_agent_usd <= max_cost_usd_budget
            if max_cost_usd_budget is not None and suite_agent_usd is not None
            else None
        ),
    }

    return {
        "performance_version": PERFORMANCE_METRICS_VERSION,
        "observed_trials": observed,
        "planned_trials": planned,
        "resolved_trials": resolved_count,
        "tokens": {
            "total_tokens": suite_total_tokens,
            "known_total_tokens": known_total_tokens,
            "known_input_tokens": known_input_tokens,
            "cached_input_tokens": cached_total,
            "known_output_tokens": known_output_tokens,
            "known_thoughts_tokens": known_thoughts_tokens,
            "prompt_cache_hit_rate": (
                round(min(1.0, cached_total / known_input_tokens), 4)
                if cached_total is not None and known_input_tokens > 0
                else None
            ),
            "failed_attempt_tokens": failed_attempt_tokens,
            "failed_attempt_token_ratio": (
                round(failed_attempt_tokens / known_total_tokens, 4)
                if known_total_tokens > 0
                else None
            ),
            "unknown_usage_attempts": unknown_usage_attempts,
            "per_trial": summarize_distribution(trial_token_samples),
            "resolved_trials_distribution": summarize_distribution(resolved_token_samples),
            "unresolved_trials_distribution": summarize_distribution(unresolved_token_samples),
            "tokens_per_resolved_task": tokens_per_resolved,
        },
        "latency": {
            "total_end_to_end_ms": total_e2e_ms,
            "end_to_end_ms": summarize_distribution(e2e_samples),
            "llm_total_ms_per_trial": summarize_distribution(llm_totals),
            "tool_total_ms_per_trial": summarize_distribution(tool_totals),
            "ttft_mean_ms_per_trial": summarize_distribution(ttft_means),
            "verifier_elapsed_ms": summarize_distribution(verifier_samples),
            "latency_per_resolved_ms": latency_per_resolved_ms,
        },
        "cost": {
            "currency": "USD",
            "agent_usd": suite_agent_usd,
            "known_estimated_agent_usd": known_estimated_agent_usd,
            "judge_usd": suite_judge_usd,
            "environment_usd": suite_env_usd,
            "total_usd": suite_total_usd,
            "cost_per_trial_usd": cost_per_trial_usd,
            "cost_per_resolved_task_usd": cost_per_resolved_usd,
            "basis": suite_basis,
            "price_table_version": price_table.version if price_table else None,
            "price_table_hash": price_table.table_hash if price_table else None,
            "unpriced_attempts": sum(int((item.get("cost") or {}).get("unpriced_attempts") or 0) for item in items),
            "unknown_usage_attempts": sum(int((item.get("cost") or {}).get("unknown_usage_attempts") or 0) for item in items),
        },
        "budget": budget_status,
    }
