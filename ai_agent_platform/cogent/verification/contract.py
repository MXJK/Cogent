"""One bounded, public verdict for the Run, its ChangeSet and its exported patch."""
from __future__ import annotations

from typing import Any, Mapping

from .models import SCHEMA, VerificationState
from .tracker import change_digest, code_paths, summarize


def export_digest(snapshot: Mapping[str, Any]) -> str | None:
    baseline = snapshot.get("baseline_digest")
    paths = snapshot.get("changed_files")
    before = snapshot.get("baseline_file_hashes") or {}
    after = snapshot.get("post_write_file_hashes") or {}
    if not baseline or paths is None or set(paths) != set(before) or set(paths) != set(after):
        return None
    return change_digest(baseline, {p: [before[p], after[p]] for p in paths})


def _message(summary: dict) -> str:
    verdict = summary["verdict"]
    if verdict == "passed":
        description = f"{summary['strong_passes']} targeted checks passed"
        targets = summary["verified_targets"]
    elif verdict == "failed":
        description = "Failing tests still need a successful recheck"
        targets = summary["open_failures"]
    else:
        description = {
            "limited": "Limited evidence",
            "unverified": "Unverified",
            "not_applicable": "No code check needed",
        }[verdict]
        targets = []
    scope = " · " + ", ".join(t.split("#")[0] for t in targets[:3]) if targets else ""
    reason = summary["reason"].replace("_", " ")
    return f"Verification r{summary['revision']} · {description} ({reason}){scope}"


def downgrade(summary: dict, reason: str) -> dict:
    result = {**summary, "verdict": "unverified", "reason": reason,
              "strong_passes": 0, "verified_targets": []}
    result["message"] = _message(result)
    return result


def build_summary(state: VerificationState, status: str, *, stale: bool = False) -> dict:
    decision = state.last_decision
    tracked = state.first_intervention_revision is not None
    result = {
        **summarize(state),
        "schema": SCHEMA,
        "mode": state.policy.mode,
        "run_status": status,
        "decision": dict(decision),
        "stop_reason": state.disabled_reason or (
            decision.get("reason", "") if decision.get("action") in {"skip", "stop_with_limit"} else ""
        ),
        "checks_attempted": state.checks_attempted,
        "checks_passed": state.checks_passed,
        "verified_targets": sorted(state.proofs),
        "open_failures": sorted(state.open_failures),
        "supported_change": bool(code_paths(state)),
        "had_post_edit_failure": state.had_post_edit_failure,
        "repaired": state.repaired,
        "first_intervention_revision": state.first_intervention_revision,
        "source_changed_after_intervention": state.source_changed_after_intervention if tracked else None,
        "repaired_after_intervention": state.repaired_after_intervention if tracked else None,
        "repeated_failure": state.had_repeated_failure,
        "environment_error": state.had_environment_error,
        "evidence": [
            {k: item[k] for k in ("call_id", "revision", "kind", "target", "outcome", "exit_code",
                                  "called_from", "case", "location") if item.get(k) or k in {"exit_code", "target", "revision"}}
            for item in state.recent
        ],
    }
    if stale:
        return downgrade(result, "stale_at_capture")
    if status != "completed" and result["verdict"] == "passed":
        return downgrade(result, "incomplete_run")
    result["message"] = _message(result)
    return result
