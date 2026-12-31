"""Track exact content changes, separately from attempts to edit or run tests."""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import PurePosixPath

from .evidence import classify
from .models import MAX_FILES, MAX_TARGETS, VerificationState
from .targets import matches, safe_path, source_path

INTERNAL = "_cogent_verification"


def delta(before, after):
    return {p: [before.get(p), after.get(p)] for p in sorted(before.keys() | after.keys())
            if before.get(p) != after.get(p)}


def digest(state: VerificationState) -> str:
    return change_digest(state.baseline, state.changed)


def change_digest(baseline, changed):
    raw = json.dumps([baseline, changed], sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


def _advance(state, changes):
    if changes == state.changed:
        return
    state.revision += 1
    for path in changes.keys() | state.changed.keys():
        if not source_path(path) or changes.get(path) == state.changed.get(path):
            continue
        if state.first_intervention_revision is not None:
            state.source_changed_after_intervention = True
        if path in changes and changes[path][1]:
            state.source_revisions[path] = state.revision
        else:
            state.source_revisions.pop(path, None)
    state.checks_attempted = state.checks_passed = 0
    state.attempted_targets.clear()
    state.candidates.clear()
    state.repeated_failure = False
    state.proofs.clear()
    state.changed = changes
    if not changes:
        state.open_failures.clear()
        state.required.clear()
        state.failure_hints.clear()


def reconcile(state, snapshot):
    if not snapshot or snapshot.get("overflow"):
        state.incomplete = True
        return
    if state.baseline and state.baseline != snapshot["baseline"]:
        state.incomplete = True
    state.baseline = snapshot["baseline"]
    if snapshot.get("shared"):
        state.stop("shared_workspace")
    _advance(state, snapshot["changed"])
    if "candidates" in snapshot:
        state.candidates = [path for path in snapshot["candidates"]
                            if safe_path(path) and path not in state.changed][:3]
        state.django_runner = bool(snapshot.get("django_runner"))


def apply_change(state, effect):
    if not effect or effect.get("overflow"):
        state.incomplete = True
        return
    if "before" in effect:
        reconcile(state, effect["before"])
    changes = state.changed.copy()
    for path, (before, after) in effect["delta"].items():
        base, expected = changes.get(path, [before, before])
        if before != expected:
            state.incomplete = True
        if after == base:
            changes.pop(path, None)
        else:
            changes[path] = [base, after]
    if len(changes) > MAX_FILES:
        state.incomplete = True
        return
    _advance(state, changes)


def code_paths(state):
    return {p for p in state.changed if PurePosixPath(p).suffix in {".py", ".pyi"}
            or PurePosixPath(p).name in {"pyproject.toml", "requirements.txt", "setup.cfg", "pytest.ini"}}


def observe(state: VerificationState, call, response: dict, effect: dict | None) -> dict | None:
    """Called exactly once per accepted call ID by CogentRuntime."""
    if call.name not in {"Bash", "WriteFile", "EditFile"}:
        return None
    if effect is not None:
        apply_change(state, effect)
    elif response.get("ok"):
        state.incomplete = True
    if response.get("error_code") in {"permission_denied", "hook_rejected"}:
        state.stop("denied")
    if call.name != "Bash":
        return None
    called_from = (effect or {}).get("called_from", {}) if state.policy.trace_image else {}
    traced = tuple(source for source, test in called_from.items()
                   if state.changed.get(source, [None, None])[1] and test not in state.changed)
    check = classify(response, command=str(call.arguments.get("command", "")), traced=traced,
                     probes=state.policy.probes, hashes=(effect or {}).get("probe_hashes"))
    if check.kind == "inspection" and check.outcome != "denied":
        return None

    # Older checkpoints may have displayed a flag value or a parameter ID.
    # The digest still identifies the complete cwd and argv.
    target = check.target
    if target:
        identity = target.partition("#")[2]
        target = next((t for t in state.required if t.endswith("#" + identity)), target)
    item = {**asdict(check), "target": target, "sources": list(check.sources), "call_id": call.call_id,
            "revision": state.revision, "digest": digest(state)}
    if called_from and not (effect or {}).get("delta"):
        item["called_from"] = {p: called_from[p] for p in check.sources if p in called_from}
    if (effect or {}).get("delta"):
        item.update(outcome="mutated_during_check", sources=[])
    elif check.outcome == "test_failed":
        if target not in state.required:
            if len(state.required) >= MAX_TARGETS:
                state.incomplete = True
            else:
                state.required.append(target)
        if target in state.required:
            previous = state.failure_hints.get(target, {})
            hint = {k: item[k] for k in ("case", "location", "detail")}
            if (check.location.partition(":")[0] in state.changed
                    or any(matches(p, target) for p in state.changed)):
                hint["modified"] = True
            state.failure_hints[target] = hint
            if state.changed:
                state.had_post_edit_failure = True
                earlier = state.open_failures.get(target)
                if earlier is not None and earlier < state.revision and previous == hint:
                    state.repeated_failure = state.had_repeated_failure = True
                state.open_failures[target] = state.revision
                state.proofs.pop(target, None)
    elif check.outcome == "passed" and check.sources and state.changed:
        if state.open_failures.get(target) == state.revision:
            item["outcome"] = "flaky_suspected"
        elif len(state.proofs) < MAX_TARGETS or target in state.proofs:
            failed_at = state.open_failures.pop(target, None)
            if failed_at is not None:
                state.repaired = True
                first = state.first_intervention_revision
                if first is not None and any(state.source_revisions.get(p, 0) > max(first, failed_at)
                                             for p in check.sources):
                    state.repaired_after_intervention = True
            state.failure_hints.pop(target, None)
            state.proofs[target] = list(check.sources)
        else:
            state.incomplete = True
    elif target and (check.outcome != "passed" or state.policy.trace_image):
        state.proofs.pop(target, None)

    if state.changed:
        if target and not (effect or {}).get("delta"):
            if target not in state.attempted_targets and len(state.attempted_targets) >= MAX_TARGETS:
                state.attempted_targets.pop(next(iter(state.attempted_targets)))
            outcome = "truncated" if check.detail == "truncated" else item["outcome"]
            state.attempted_targets[target] = outcome
        state.checks_attempted += 1
        state.checks_passed += int(item["outcome"] == "passed")
        state.had_environment_error |= item["outcome"] == "environment_error"
    state.recent = (state.recent + [item])[-8:]
    state.observed += 1
    return item


def summarize(state: VerificationState) -> dict:
    paths = code_paths(state)
    covered = {p for proof in state.proofs.values() for p in proof}
    missing = paths - covered
    if state.incomplete:
        verdict, reason = "unverified", "unknown_revision"
    elif not state.changed or (not paths and all(
            PurePosixPath(p).suffix in {".md", ".rst", ".txt"} for p in state.changed)):
        verdict, reason = "not_applicable", "no_code_change"
    elif not paths:
        verdict, reason = "unverified", "unsupported_scope"
    elif state.open_failures:
        verdict, reason = "failed", "open_failure"
    elif not missing and not set(state.required).difference(state.proofs):
        verdict, reason = "passed", "matched"
    elif state.current:
        # The bounded event window need not contain every check on this revision.
        any_pass = state.checks_passed or any(e["outcome"] == "passed" for e in state.current)
        verdict = "limited" if any_pass else "unverified"
        reason = state.current[-1]["outcome"]
        if reason == "passed":
            reason = "insufficient_scope"
    else:
        verdict, reason = "unverified", "missing_check"
    return dict(verdict=verdict, reason=reason, revision=state.revision,
                digest=digest(state), uncovered=sorted(missing),
                strong_passes=len(state.proofs), interventions=len(state.interventions),
                extra_requests=state.extra_requests, extra_tools=len(state.reserved_calls))
