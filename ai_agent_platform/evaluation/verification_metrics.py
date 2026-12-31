"""Post-edit diagnostics. Local evidence never determines independent outcomes."""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

from .artifacts import content_hash


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def patch_result(outcome: Mapping[str, Any] | None) -> dict:
    raw = outcome or {}
    measured = raw.get("measurement_status") == "measured" and type(raw.get("resolved")) is bool
    return {
        "verifier_mode": raw.get("verifier_mode", "none"),
        "resolved": raw["resolved"] if measured else None,
        "failure_bucket": raw.get("failure_bucket") or "unscored",
    }


def rollup(grades: Sequence[Mapping[str, Any]], planned: int, performance: Mapping[str, Any]) -> dict:
    known = [g for g in grades if (g.get("verification_v1") or {}).get("schema") == 1]
    observations = [g["verification_v1"] for g in known]
    supported = [v for v in observations if v.get("supported_change")]
    failed = [g for g in known if g["verification_v1"].get("had_post_edit_failure")]
    fixed = [g for g in failed if g["verification_v1"].get("repaired")]
    official = [g for g in grades if g["patch_outcome"]["verifier_mode"] == "official_swebench"
                and g["patch_outcome"]["resolved"] is not None]
    local_pass = [g for g in official if (g.get("verification_v1") or {}).get("verdict") == "passed"]
    false_pass = [g for g in local_pass if g["patch_outcome"]["resolved"] is False]
    delivery = sum(g["delivery_resolved"] for g in grades)
    scored = [g for g in grades if g["patch_outcome"]["resolved"] is not None]
    missing = Counter(g["patch_outcome"]["failure_bucket"] for g in grades
                      if g["patch_outcome"]["resolved"] is None)
    if len(grades) < planned:
        missing["missing_trial"] = planned - len(grades)
    interventions = sum(bool(v.get("interventions")) for v in observations)
    tracked = [v for v in observations if v.get("interventions")
               and type(v.get("source_changed_after_intervention")) is bool
               and type(v.get("repaired_after_intervention")) is bool]
    changed = sum(v["source_changed_after_intervention"] for v in tracked)
    repaired = sum(v["repaired_after_intervention"] for v in tracked)
    cost = performance["cost"]["agent_usd"]
    return {
        "planned": planned, "known": len(known), "unknown": planned - len(known),
        "verdicts": dict(Counter(v["verdict"] for v in observations)),
        "capture": dict(Counter(g["patch_capture"] for g in grades)),
        "supported_changes": len(supported),
        "effective_verification_rate": _rate(sum(v["verdict"] == "passed" for v in supported), len(supported)),
        "unsupported": sum(v["reason"] == "unsupported_scope" for v in observations),
        "no_code_change": sum(v["reason"] == "no_code_change" for v in observations),
        "environment_errors": sum(bool(v.get("environment_error")) for v in observations),
        "post_edit_failures": len(failed), "repaired": len(fixed),
        "repair_rate": _rate(len(fixed), len(failed)),
        "repaired_official_passes": sum(g["patch_outcome"]["verifier_mode"] == "official_swebench"
                                        and g["patch_outcome"]["resolved"] is True for g in fixed),
        "official_local_passes": len(local_pass), "false_passes": len(false_pass),
        "false_pass_rate": _rate(len(false_pass), len(local_pass)),
        "false_pass_trials": [g["trial_id"] for g in false_pass],
        "intervened_trials": interventions, "intervention_rate": _rate(interventions, len(known)),
        "tracked_interventions": len(tracked),
        "untracked_interventions": interventions - len(tracked),
        "source_changes_after_intervention": changed,
        "repairs_after_intervention": repaired,
        "source_change_after_intervention_rate": _rate(changed, len(tracked)),
        "repair_after_intervention_rate": _rate(repaired, len(tracked)),
        "repeated_failures": sum(bool(v.get("repeated_failure")) for v in observations),
        **{k: sum(v.get(k, 0) for v in observations) for k in ("interventions", "extra_requests", "extra_tools")},
        "timeouts": sum(g["execution_status"] == "timed_out" for g in grades),
        "patch_scored": len(scored), "patch_missing": dict(missing),
        "patch_resolved": sum(g["patch_outcome"]["resolved"] for g in scored),
        "official_scored": len(official),
        "official_resolved": sum(g["patch_outcome"]["resolved"] for g in official),
        "timed_out_official_passes": sum(g["execution_status"] == "timed_out" and g["patch_outcome"]["resolved"]
                                          for g in official),
        "delivery_resolved": delivery, "delivery_rate": _rate(delivery, planned),
        "agent_usd_per_delivery": round(cost / delivery, 8)
            if delivery and cost is not None and len(grades) == planned else None,
    }


def configuration_error(a: Mapping, b: Mapping) -> str:
    for key in ("dataset_hash", "instance_ids", "repetitions", "provider", "model", "profile",
                "dataset_name", "case_timeout_seconds", "verifier_timeout_seconds", "verifier_mode",
                "include_hints", "batch_concurrency", "allow_shell_approvals", "price_table_hash",
                "classifier_version", "environment", "verifier_identity", "grading_source_hash",
                "grading_dataset_hash"):
        if a.get(key) != b.get(key):
            return f"{key}_mismatch"
    policies = []
    for m in (a, b):
        policy = dict(m.get("verification_policy") or {})
        if policy or "post_edit_verification" in m:
            if (content_hash(policy) != m.get("verification_policy_hash")
                    or policy.pop("mode", None) != m.get("post_edit_verification")):
                return "invalid_verification_policy"
        policies.append(policy)
    return "" if policies[0] == policies[1] else "verification_policy_mismatch"


def all_trials(report: Mapping) -> dict:
    performance = report["performance"]
    latency = performance["latency"]["end_to_end_ms"]
    return {
        "mode": report["manifest"].get("post_edit_verification", "unknown"),
        **report["verification_v1"],
        "total_tokens": performance["tokens"]["total_tokens"],
        "known_total_tokens": performance["tokens"]["known_total_tokens"],
        "agent_usd": performance["cost"]["agent_usd"],
        "p50_ms": latency["p50"], "p95_ms": latency["p95"],
    }


def delivery_comparison(current: Mapping, reference: Mapping) -> dict:
    refs = {(t["instance_id"], t["repetition"]): t for t in reference["trials"]}
    pairs = []
    for trial in current["trials"]:
        key = (trial["instance_id"], trial["repetition"])
        ref = refs[key]
        pairs.append({
            "instance_id": key[0], "repetition": key[1],
            "current": trial["delivery_resolved"], "reference": ref["delivery_resolved"],
            "current_patch": trial["patch_outcome"]["resolved"], "reference_patch": ref["patch_outcome"]["resolved"],
            "current_status": trial["execution_status"], "reference_status": ref["execution_status"],
            "interventions": (trial.get("verification_v1") or {}).get("interventions"),
        })
    diffs = [int(p["current"]) - int(p["reference"]) for p in pairs]
    return {
        "current": all_trials(current), "reference": all_trials(reference),
        "patch_scoring_complete": all(
            report["verification_v1"]["patch_scored"] == len(pairs)
            for report in (current, reference)
        ),
        "delivery_rate_difference": _rate(sum(diffs), len(diffs)),
        "new_deliveries": [p for p, d in zip(pairs, diffs) if d > 0],
        "regressions": [p for p, d in zip(pairs, diffs) if d < 0],
        "new_timeouts": [p for p in pairs if p["current_status"] == "timed_out" and p["reference_status"] != "timed_out"],
        "pairs": pairs,
    }
