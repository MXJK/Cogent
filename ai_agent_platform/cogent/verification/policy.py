"""Feedback stays within a single Run. No command execution or permission grants."""
from __future__ import annotations

from dataclasses import asdict

from .models import Decision, VerificationState
from .targets import django_label, display, matches, rank_tests, source_path, traceable_change
from .tracker import summarize

_BLOCKED = {"environment_error", "collection_error", "timeout", "no_tests", "truncated"}


def _fresh_test(state, uncovered):
    available = rank_tests({p: state.changed[p] for p in uncovered}, state.candidates)
    return next((path for path in available
                 if not any(matches(path, t) for t in state.attempted_targets)), "")


def _modified(state, target):
    location = state.failure_hints.get(target, {}).get("location", "").partition(":")[0]
    return (state.failure_hints.get(target, {}).get("modified")
            or location in state.changed or any(matches(p, target) for p in state.changed))


def decide(state: VerificationState, *, now: float, hard_deadline: float | None = None,
           timeout: float | None = None, eligible: bool = True) -> Decision:
    decision = _candidate(state, now, hard_deadline, timeout, eligible)
    if decision.intervene and key(state, decision) in state.interventions:
        return Decision("stop_with_limit", "already_requested")
    return decision


def _candidate(state, now, hard_deadline, timeout, eligible):
    result = summarize(state)
    if result["verdict"] in {"passed", "not_applicable"}:
        return Decision("accept", result["reason"])
    if state.disabled_reason or not eligible or not state.policy.allow_execution or state.policy.mode == "off":
        return Decision("skip", state.disabled_reason or "ineligible")
    if state.incomplete or result["reason"] == "unsupported_scope":
        return Decision("skip", result["reason"])
    if ((hard_deadline is not None and hard_deadline - now <= 105)
            or (timeout is not None and timeout < 120)
            or (state.deadline is not None and now >= state.deadline)
            or state.extra_requests >= state.policy.max_requests - 1
            or len(state.reserved_calls) >= state.policy.max_tools
            or len(state.interventions) >= state.policy.max_interventions):
        return Decision("stop_with_limit", "budget")
    if state.repeated_failure or state.last_progress == [state.revision, state.observed]:
        return Decision("stop_with_limit", "no_progress")

    # A later unrelated command cannot turn a known failure into an
    # environment problem. Pick a fresh failure before an older recheck.
    current = [t for t, rev in state.open_failures.items() if rev == state.revision]
    needed = [t for t in state.required if t not in state.proofs]
    for targets, repair in ((current, True), (needed, False)):
        if not targets:
            continue
        target = next((t for t in targets if not _modified(state, t)), "")
        if not target:
            return Decision("stop_with_limit", "modified_test")
        attempt = state.attempted_targets.get(target)
        if attempt in {"flaky_suspected", "passed"}:
            return Decision("stop_with_limit", "flaky_suspected" if repair else "unconfirmed_source")
        if repair:
            if (state.policy.max_tools - len(state.reserved_calls) < 2
                    or state.policy.max_requests - state.extra_requests < 3):
                return Decision("stop_with_limit", "budget")
            return Decision("request_repair", "test_failed", target)
        if attempt in _BLOCKED:
            return _alternative(state, attempt, target)
        return Decision("request_recheck", "recheck_required", target)

    if not any(source_path(p) and state.changed[p][1] for p in result["uncovered"]):
        return Decision("stop_with_limit", "no_source_target")
    candidate = _fresh_test(state, result["uncovered"])
    # Retain target outcomes for this revision even after the short evidence
    # window rolls over or the model follows a test with an inline script.
    attempts = state.attempted_targets.values()
    can_trace = (
        (bool(state.policy.trace_image) and traceable_change(state.changed))
        or any(p.test_path == candidate for p in state.policy.probes)
    )
    if "passed" in attempts and not (candidate and can_trace):
        return Decision("stop_with_limit", "unconfirmed_source")
    blocked = next((outcome for outcome in reversed(state.attempted_targets.values())
                    if outcome in _BLOCKED), "")
    if blocked:
        if not candidate and any(e["kind"] == "reproduction" and e["outcome"] == "passed"
                                 for e in state.current):
            return Decision("stop_with_limit", "fallback_checked")
        return _alternative(state, blocked, candidate)
    if state.used_alternative:
        return Decision("stop_with_limit", "alternative_exhausted")
    return Decision("request_check", result["reason"], candidate)


def _alternative(state, reason, target):
    if state.used_alternative:
        return Decision("stop_with_limit", "alternative_exhausted")
    return Decision("request_alternative", reason, target)


def key(state, decision):
    return f"{state.revision}:{decision.action}:{decision.target}"


def start_feedback(state, decision, request_index, now, hard_deadline):
    if state.deadline is None:
        state.deadline = now + state.policy.seconds
        if hard_deadline is not None:
            state.deadline = min(state.deadline, hard_deadline - 40)
    if not state.interventions:
        state.first_intervention_revision = state.revision
    state.interventions.append(key(state, decision))
    state.used_alternative |= decision.action == "request_alternative"
    state.last_progress = [state.revision, state.observed]
    state.last_decision = asdict(decision)
    feedback = _feedback(state, decision, now)
    state.pending_feedback = {"role": "user", "cogent_verification_feedback": request_index,
                              "content": feedback}
    state.pending_event = {"request_index": request_index, "revision": state.revision, **asdict(decision)}


def _feedback(state, decision, now):
    instructions = {
        "request_check": "Run a focused existing test of the changed code. If it fails, diagnose, fix and retest.",
        "request_recheck": "Repeat the original command with the same cwd, targets and filters.",
        "request_repair": ("Inspect the indicated assertion once. If the change is responsible, make a minimal "
                           "source fix. Repeat the original command with the same cwd, targets and filters."),
        "request_alternative": ("Try one different lightweight check of the changed code. "
                                "Do not repeat the blocked check or install dependencies."),
    }
    remaining = state.policy.max_requests - state.extra_requests - 1
    tools = state.policy.max_tools - len(state.reserved_calls)
    seconds = max(0, int(state.deadline - now))
    header = f"[Verification r{state.revision}: {decision.reason}] {instructions[decision.action]} "
    footer = (f" Reserve the final request for reporting. {remaining} tool turns, {tools} calls, {seconds}s left. "
              "Do not weaken tests or bypass permissions. Report incomplete checks.")
    hint = state.failure_hints.get(decision.target, {})
    facts = []
    if hint:
        facts.extend(hint.get(k, "") for k in ("case", "location", "detail"))
    target = display(decision.target)
    if target:
        label = django_label(target) if state.django_runner and "#" not in decision.target else ""
        if label:
            facts.append(f"Suggested test via python tests/runtests.py {label} --parallel=1")
        else:
            facts.append(f"Target {target}")
    elif decision.action == "request_check":
        facts.append("Find a nearby public test or assert against the real module")
    for path in summarize(state)["uncovered"]:
        if source_path(path) and state.changed[path][1]:
            facts.append(f"Changed {path}")
    # Drop whole low-priority fields before clipping a path or a safety rule.
    body = ""
    for fact in facts:
        if fact and len(header + body + fact + ". " + footer) <= 800:
            body += fact + ". "
    return header + body.rstrip() + footer
