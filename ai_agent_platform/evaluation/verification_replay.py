"""Read-only diagnostic over frozen observations. Never infer a strong pass."""
from collections import Counter

from ai_agent_platform.cogent.verification.evidence import classify
from ai_agent_platform.evaluation.trajectory import RunObservation, canonical_tool_name


def replay_verification(observation: RunObservation) -> dict:
    """Last explicit edit is a proxy only. Historical tool logs lack revision proofs."""
    attempts = Counter()
    edited = False
    for call in observation.executed_calls:
        tool = canonical_tool_name(call.name)
        if tool in {"sandbox.write_file", "sandbox.apply_patch"} and call.ok:
            attempts.clear()
            edited = True
        elif edited and tool == "sandbox.run_command":
            check = classify(
                {"ok": call.ok, "result": call.result, "error_code": call.error_code,
                 "output_truncated": call.result.get("output_truncated", False)},
                command=str(call.arguments.get("command") or ""),
            )
            if check.kind != "inspection":
                attempts[f"{check.kind}.{check.outcome}"] += 1
    return {"schema": 1, "edited": edited, "attempts": dict(attempts),
            "revision_verified": None}
