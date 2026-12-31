"""Structured trajectory diagnostics: tool selection, parameter audit, execution path.

All metrics here are deterministic and derived exclusively from explicit tool
lifecycle records (proposed/executed/suppressed/denied/pending). Diagnostics
complement—and never substitute for—independent outcome verification.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import posixpath
import re
from statistics import mean
from typing import Any, Iterable, Mapping, Sequence

from ai_agent_platform.evaluation.trajectory import (
    RunObservation,
    ToolCallRecord,
    canonical_tool_name,
    measure_trajectory,
)


TRAJECTORY_DIAGNOSTICS_VERSION = "trajectory-diagnostics-1.0"

_ROLE_BY_CANONICAL_TOOL: dict[str, str] = {
    "repo.find_files": "locate",
    "repo.search_code": "locate",
    "repo.read_file": "read",
    "sandbox.apply_patch": "edit",
    "sandbox.write_file": "edit",
    "sandbox.run_command": "verify",
    "Diff": "verify",
}

_TEST_COMMAND_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:[A-Za-z_]\w*=\S+\s+)*(?:"
    r"(?:[\w./-]*python\d*(?:\.\d+)?\s+(?:-[A-Za-z]\s+)*)"
    r"(?:-m\s+(?:pytest|unittest|nose2?|tox)\b"
    r"|(?:[\w./-]*runtests\.py|[\w./-]*manage\.py\s+test|[\w./-]*setup\.py\s+test|[\w./-]*test_[^/\s]+\.py|[\w./-]*[^/\s]+_test\.py)\b)"
    r"|(?:pytest|unittest|nose2?|tox|django-admin\s+test|[\w./-]*runtests\.py|cargo\s+test|go\s+test|npm\s+test|vitest|jest)\b)",
    re.I,
)
_INLINE_PYTHON_TEST_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:[A-Za-z_]\w*=\S+\s+)*[\w./-]*python\d*(?:\.\d+)?\s+-c\s+.*?"
    r"(?:\b(?:assert|pytest|unittest)\b|runtests\.py|\btest_[A-Za-z0-9_]+\s*\()",
    re.I | re.S,
)
_GIT_INSPECT_RE = re.compile(r"(?:^|[;&|]\s*)git\s+(?:status|diff|log|show|grep|blame)\b", re.I)
_SHELL_FILE_BYPASS_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:cat|head|tail|nl|sed\s+-n|awk|grep|rg|ag|find|ls\s+-la?|wc\s+-l)\b",
    re.I,
)
_SHELL_SYNTAX_CODES = frozenset({2, 126, 127})


def tool_role(tool_name: str) -> str:
    return _ROLE_BY_CANONICAL_TOOL.get(canonical_tool_name(tool_name), "other")


def classify_shell_command(command: str) -> str:
    text = str(command or "").strip()
    if not text:
        return "shell_empty"
    if _TEST_COMMAND_RE.search(text) or _INLINE_PYTHON_TEST_RE.search(text):
        return "test_run"
    if _GIT_INSPECT_RE.search(text):
        return "git_inspect"
    if _SHELL_FILE_BYPASS_RE.search(text):
        return "shell_file_bypass"
    return "shell_other"


def _normalize_rel_path(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    if not text:
        return ""
    while text.startswith("./"):
        text = text[2:]
    return posixpath.normpath(text)


def _is_safe_relative_path(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip().replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:/", text):
        return False
    parts = [part for part in text.split("/") if part not in {"", "."}]
    return bool(parts) and ".." not in parts


def _normalize_workspace_path(
    raw: Any,
    *,
    workspace_roots: Sequence[str] = (),
    allow_root: bool = False,
) -> str | None:
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return "." if allow_root else None
    posix = stripped.replace("\\", "/")
    if posix == ".":
        return "." if allow_root else None
    if _is_safe_relative_path(posix):
        return _normalize_rel_path(posix)
    if workspace_roots:
        candidate = Path(stripped)
        if candidate.is_absolute() and ".." not in candidate.parts:
            for root_str in workspace_roots:
                if not root_str:
                    continue
                root_path = Path(str(root_str))
                try:
                    root_resolved = root_path.expanduser().resolve()
                except OSError:
                    root_resolved = root_path
                for base in (root_path, root_resolved):
                    try:
                        rel = candidate.relative_to(base)
                    except ValueError:
                        continue
                    if rel == Path("."):
                        return "." if allow_root else None
                    rel_str = rel.as_posix()
                    if _is_safe_relative_path(rel_str):
                        return _normalize_rel_path(rel_str)
                    return None
    return None


def _is_safe_workspace_path(
    raw: Any,
    *,
    workspace_roots: Sequence[str] = (),
    allow_root: bool = False,
) -> bool:
    return (
        _normalize_workspace_path(
            raw,
            workspace_roots=workspace_roots,
            allow_root=allow_root,
        )
        is not None
    )


def _extract_path(
    call: ToolCallRecord,
    *,
    workspace_roots: Sequence[str] = (),
) -> str:
    for raw in (
        call.arguments.get("file_path"),
        call.arguments.get("path"),
        call.result.get("path"),
    ):
        if not raw:
            continue
        normalized = _normalize_workspace_path(
            raw,
            workspace_roots=workspace_roots,
            allow_root=False,
        )
        if normalized:
            return normalized
    raw = (
        call.arguments.get("file_path")
        or call.arguments.get("path")
        or call.result.get("path")
        or ""
    )
    return _normalize_rel_path(raw)


def _extract_exit_code(call: ToolCallRecord) -> int | None:
    for key in ("exit_code", "returncode", "return_code"):
        value = call.result.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _validate_call_parameters(
    call: ToolCallRecord,
    *,
    workspace_roots: Sequence[str] = (),
) -> tuple[bool, list[str]]:
    """Return (schema_valid, error_tags) for one tool call."""
    canonical = canonical_tool_name(call.name)
    args = call.arguments or {}
    errors: list[str] = []

    if canonical == "repo.read_file":
        raw_path = args.get("file_path") if "file_path" in args else args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            errors.append("missing_required_arg")
        elif not _is_safe_workspace_path(
            raw_path,
            workspace_roots=workspace_roots,
            allow_root=False,
        ):
            errors.append("invalid_path")
        if call.name == "ReadFile":
            for key, minimum in (("offset", 0), ("limit", 1)):
                if key in args and args[key] is not None:
                    if isinstance(args[key], bool) or not isinstance(args[key], int) or args[key] < minimum:
                        errors.append("invalid_arg_type")
        else:
            for key in ("start_line", "end_line"):
                if key in args and args[key] is not None:
                    if isinstance(args[key], bool) or not isinstance(args[key], int) or args[key] < 1:
                        errors.append("invalid_arg_type")
    elif canonical == "sandbox.apply_patch":
        raw_path = args.get("file_path") if "file_path" in args else args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            errors.append("missing_required_arg")
        elif not _is_safe_workspace_path(
            raw_path,
            workspace_roots=workspace_roots,
            allow_root=False,
        ):
            errors.append("invalid_path")
        if call.name == "EditFile":
            old_str = args.get("old_string")
            new_str = args.get("new_string")
            if not isinstance(old_str, str) or not isinstance(new_str, str):
                errors.append("missing_required_arg")
            elif old_str == new_str:
                errors.append("noop_edit_arg")
        elif "patch" in args and not isinstance(args.get("patch"), str):
            errors.append("invalid_arg_type")
    elif canonical == "sandbox.write_file":
        raw_path = args.get("file_path") if "file_path" in args else args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            errors.append("missing_required_arg")
        elif not _is_safe_workspace_path(
            raw_path,
            workspace_roots=workspace_roots,
            allow_root=False,
        ):
            errors.append("invalid_path")
        if "content" not in args or not isinstance(args.get("content"), str):
            errors.append("missing_required_arg")
    elif canonical == "repo.search_code":
        pattern = args.get("pattern") if "pattern" in args else args.get("query")
        if not isinstance(pattern, str) or not pattern.strip():
            errors.append("missing_required_arg")
        else:
            try:
                re.compile(pattern)
            except re.error:
                errors.append("invalid_regex_pattern")
        if args.get("path") is not None and not _is_safe_workspace_path(
            args.get("path"),
            workspace_roots=workspace_roots,
            allow_root=True,
        ):
            errors.append("invalid_path")
    elif canonical == "repo.find_files":
        pattern = args.get("pattern") if "pattern" in args else args.get("glob")
        if not isinstance(pattern, str) or not pattern.strip():
            errors.append("missing_required_arg")
        if args.get("path") is not None and not _is_safe_workspace_path(
            args.get("path"),
            workspace_roots=workspace_roots,
            allow_root=True,
        ):
            errors.append("invalid_path")
    elif canonical == "sandbox.run_command":
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            errors.append("missing_required_arg")
        if args.get("cwd") is not None and not _is_safe_workspace_path(
            args.get("cwd"),
            workspace_roots=workspace_roots,
            allow_root=True,
        ):
            errors.append("invalid_path")

    return (len(errors) == 0), errors


def _set_prf(predicted: set[str], gold: set[str]) -> dict[str, float | int | bool | None]:
    if not gold:
        return {
            "gold_count": 0,
            "predicted_count": len(predicted),
            "hit_count": 0,
            "recall": None,
            "precision": None,
            "f1": None,
            "exact_match": None,
        }
    hits = len(predicted & gold)
    recall = hits / len(gold)
    precision = (hits / len(predicted)) if predicted else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "gold_count": len(gold),
        "predicted_count": len(predicted),
        "hit_count": hits,
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "f1": round(f1, 4),
        "exact_match": predicted == gold,
    }


def analyze_trajectory_diagnostics(
    observation: RunObservation,
    *,
    gold_files: Iterable[str] = (),
    expected_tools: Iterable[str] = (),
    forbidden_tools: Iterable[str] = (),
    base_files: Iterable[str] | None = None,
    reference_steps: int | None = None,
    fault_tool: str | None = None,
    workspace_roots: Iterable[str] = (),
) -> dict[str, Any]:
    """Compute structured Tool Selection, Parameter, and Execution Path metrics."""
    roots_tuple = tuple(str(root) for root in workspace_roots if str(root or "").strip())
    base_metrics = measure_trajectory(
        observation,
        reference_steps=reference_steps,
        fault_tool=fault_tool,
    )
    executed = observation.executed_calls
    proposed = observation.proposed_calls
    normalized_gold = {_normalize_rel_path(path) for path in gold_files if _normalize_rel_path(path)}
    normalized_base = (
        {_normalize_rel_path(path) for path in base_files if _normalize_rel_path(path)}
        if base_files is not None
        else None
    )
    expected_canonical = {canonical_tool_name(name) for name in expected_tools if name}
    forbidden_canonical = {canonical_tool_name(name) for name in forbidden_tools if name}

    # --- 1. Tool selection ---
    tool_counts: Counter[str] = Counter()
    role_counts: Counter[str] = Counter()
    shell_intents: Counter[str] = Counter()
    shell_file_bypass_count = 0

    for call in executed:
        canonical = canonical_tool_name(call.name)
        tool_counts[canonical] += 1
        role = tool_role(call.name)
        role_counts[role] += 1
        if canonical == "sandbox.run_command":
            intent = classify_shell_command(str(call.arguments.get("command") or ""))
            shell_intents[intent] += 1
            if intent == "shell_file_bypass":
                shell_file_bypass_count += 1

    executed_count = len(executed)
    succeeded_count = len(observation.succeeded_calls)
    role_ratios = {
        role: round(count / executed_count, 4)
        for role, count in sorted(role_counts.items())
    } if executed_count else {}

    executed_canonical_set = set(tool_counts.keys())
    if expected_canonical:
        expected_hits = len(executed_canonical_set & expected_canonical)
        expected_recall = round(expected_hits / len(expected_canonical), 4)
        expected_precision = round(
            expected_hits / len(executed_canonical_set), 4
        ) if executed_canonical_set else 0.0
    else:
        expected_recall = None
        expected_precision = None

    forbidden_proposed = sum(
        1 for call in proposed if canonical_tool_name(call.name) in forbidden_canonical
    )
    forbidden_executed = sum(
        1 for call in executed if canonical_tool_name(call.name) in forbidden_canonical
    )

    # --- 2. Parameter evaluation & 3. Execution path ---
    schema_checked = 0
    schema_valid = 0
    path_checked = 0
    path_valid = 0
    edit_attempts = 0
    edit_successes = 0
    edit_mismatches = 0
    target_not_found = 0
    command_attempts = 0
    command_successes = 0
    command_syntax_errors = 0
    non_repro_failures = 0
    param_errors: Counter[str] = Counter()

    read_files: set[str] = set()
    edited_files: set[str] = set()
    existing_edits_checked = 0
    read_before_edit_hits = 0
    blind_edit_count = 0

    phase_sequence: list[str] = []
    seen_edit = False
    reproduced_before_edit = False
    verify_after_edit = False
    last_edit_index: int | None = None
    last_verify_index: int | None = None
    first_gold_read_step: int | None = None
    first_edit_step: int | None = None

    consecutive_failures = 0
    max_consecutive_failures = 0
    # Track edit -> failed verify -> edit oscillation on the same file.
    last_edited_path: str | None = None
    saw_failed_verify_since_edit = False
    edit_oscillation_count = 0
    failed_test_commands = 0

    for step_index, call in enumerate(executed, 1):
        canonical = canonical_tool_name(call.name)
        role = tool_role(call.name)
        path = _extract_path(call, workspace_roots=roots_tuple)

        is_valid, errors = _validate_call_parameters(call, workspace_roots=roots_tuple)
        schema_checked += 1
        if is_valid:
            schema_valid += 1
        else:
            for tag in errors:
                param_errors[tag] += 1

        if canonical in {"repo.read_file", "sandbox.apply_patch", "sandbox.write_file"}:
            path_checked += 1
            raw_path = call.arguments.get("file_path") if "file_path" in call.arguments else call.arguments.get("path")
            if _is_safe_workspace_path(raw_path, workspace_roots=roots_tuple, allow_root=False) and call.error_code not in {"path_outside_workspace", "invalid_path"}:
                path_valid += 1
            if call.ok is False and (
                "not_found" in call.error_code.lower()
                or "no such file" in call.reason.lower()
                or "does not exist" in call.reason.lower()
            ):
                target_not_found += 1
                param_errors["target_not_found"] += 1

        # Determine SWE phase and inspect runtime outcome
        is_repro_failure = False
        if role == "locate":
            phase = "LOCATE"
        elif role == "read":
            phase = "READ"
            if call.ok is True and path:
                read_files.add(path)
                if normalized_gold and path in normalized_gold and first_gold_read_step is None:
                    first_gold_read_step = step_index
        elif role == "edit":
            phase = "EDIT"
            if first_edit_step is None:
                first_edit_step = step_index
            if canonical == "sandbox.apply_patch":
                edit_attempts += 1
                if call.ok is True:
                    edit_successes += 1
                else:
                    if any(
                        token in (call.error_code + " " + call.reason).lower()
                        for token in ("not found", "mismatch", "ambiguous", "multiple", "patch", "old_string")
                    ):
                        edit_mismatches += 1
                        param_errors["edit_mismatch"] += 1
                    else:
                        param_errors["other_tool_error"] += 1
            if path:
                is_existing_target = (
                    path in normalized_base
                    if normalized_base is not None
                    else canonical == "sandbox.apply_patch"
                )
                if is_existing_target:
                    existing_edits_checked += 1
                    if path in read_files:
                        read_before_edit_hits += 1
                    else:
                        blind_edit_count += 1
                if call.ok is True:
                    edited_files.add(path)
                    if saw_failed_verify_since_edit and last_edited_path == path:
                        edit_oscillation_count += 1
                    last_edited_path = path
                    saw_failed_verify_since_edit = False
            seen_edit = True
            last_edit_index = step_index
        elif canonical == "sandbox.run_command":
            command_attempts += 1
            intent = classify_shell_command(str(call.arguments.get("command") or ""))
            exit_code = _extract_exit_code(call)
            if call.ok is True:
                command_successes += 1
            else:
                if exit_code in _SHELL_SYNTAX_CODES or "command not found" in call.reason.lower():
                    command_syntax_errors += 1
                    param_errors["command_syntax_error"] += 1
            if intent == "test_run":
                if not seen_edit:
                    phase = "REPRODUCE"
                    reproduced_before_edit = True
                    if call.ok is False and exit_code not in _SHELL_SYNTAX_CODES:
                        # Reproducing the bug before editing is expected to fail tests.
                        is_repro_failure = True
                else:
                    phase = "VERIFY"
                    verify_after_edit = True
                    last_verify_index = step_index
                    if call.ok is False:
                        saw_failed_verify_since_edit = True
                        failed_test_commands += 1
            elif intent in {"git_inspect", "shell_file_bypass"}:
                phase = "LOCATE"
            else:
                phase = "VERIFY" if seen_edit else "LOCATE"
        else:
            phase = "OTHER"

        phase_sequence.append(phase)

        if call.ok is False:
            if not is_repro_failure:
                non_repro_failures += 1
                if not errors and canonical not in {"sandbox.apply_patch"} and "command_syntax_error" not in param_errors:
                    pass
                consecutive_failures += 1
                if consecutive_failures > max_consecutive_failures:
                    max_consecutive_failures = consecutive_failures
            else:
                consecutive_failures = 0
        else:
            consecutive_failures = 0

    compressed_phases: list[str] = []
    for phase in phase_sequence:
        if not compressed_phases or compressed_phases[-1] != phase:
            compressed_phases.append(phase)

    final_edit_verified = (
        last_edit_index is not None
        and last_verify_index is not None
        and last_verify_index > last_edit_index
    )
    read_before_edit_rate = (
        round(read_before_edit_hits / existing_edits_checked, 4)
        if existing_edits_checked
        else None
    )

    suppressed_count = len(observation.suppressed_calls)
    total_action_denom = executed_count + suppressed_count
    wasted_steps = non_repro_failures + base_metrics.repeated_calls + suppressed_count
    wasted_step_ratio = (
        round(min(1.0, wasted_steps / total_action_denom), 4)
        if total_action_denom
        else None
    )
    effective_tool_ratio = (
        round(max(0.0, (succeeded_count - base_metrics.repeated_calls) / executed_count), 4)
        if executed_count
        else None
    )
    loop_detected = base_metrics.repeated_calls >= 2 or edit_oscillation_count >= 2 or max_consecutive_failures >= 3

    read_localization = _set_prf(read_files, normalized_gold)
    edit_localization = _set_prf(edited_files, normalized_gold)

    # Diagnostic adherence checklist (explicitly non-gating; never replaces outcome oracle)
    checkpoints: dict[str, bool | None] = {
        "located_gold_file": (
            (read_localization["recall"] or 0.0) > 0.0
            if normalized_gold
            else (bool(read_files) if executed_count else None)
        ),
        "read_before_edit": (
            read_before_edit_rate == 1.0 if read_before_edit_rate is not None else None
        ),
        "verified_after_final_edit": (
            final_edit_verified if last_edit_index is not None else None
        ),
        "low_invalid_action_rate": (
            (base_metrics.invalid_action_rate or 0.0) <= 0.15
            if base_metrics.invalid_action_rate is not None
            else None
        ),
        "no_loop_or_forbidden": (not loop_detected and forbidden_executed == 0) if executed_count else None,
    }
    applicable_checks = [value for value in checkpoints.values() if isinstance(value, bool)]
    path_adherence_score = (
        round(sum(1 for item in applicable_checks if item) / len(applicable_checks), 4)
        if applicable_checks
        else None
    )

    return {
        "diagnostics_version": TRAJECTORY_DIAGNOSTICS_VERSION,
        "diagnostic_only": True,
        "tool_selection": {
            "proposed_calls": len(proposed),
            "executed_calls": executed_count,
            "succeeded_calls": succeeded_count,
            "failed_calls": len(observation.failed_calls),
            "suppressed_calls": suppressed_count,
            "denied_calls": len(observation.denied_calls),
            "pending_approval_calls": len(observation.pending_approval_calls),
            "execution_success_rate": round(succeeded_count / executed_count, 4) if executed_count else None,
            "effective_tool_ratio": effective_tool_ratio,
            "tool_counts": dict(sorted(tool_counts.items())),
            "role_counts": dict(sorted(role_counts.items())),
            "role_ratios": role_ratios,
            "shell_intent_counts": dict(sorted(shell_intents.items())),
            "role_coverage": {
                "used_locate_or_read": (role_counts["locate"] + role_counts["read"]) > 0,
                "used_edit": role_counts["edit"] > 0,
                "used_verify": shell_intents["test_run"] > 0,
            },
            "expected_tool_recall": expected_recall,
            "expected_tool_precision": expected_precision,
            "anti_patterns": {
                "shell_file_bypass_count": shell_file_bypass_count,
                "blind_edit_count": blind_edit_count,
                "forbidden_proposed_count": forbidden_proposed,
                "forbidden_executed_count": forbidden_executed,
            },
        },
        "parameter_evaluation": {
            "schema_checked_calls": schema_checked,
            "schema_valid_calls": schema_valid,
            "schema_valid_rate": round(schema_valid / schema_checked, 4) if schema_checked else None,
            "path_checked_calls": path_checked,
            "path_valid_calls": path_valid,
            "path_validity_rate": round(path_valid / path_checked, 4) if path_checked else None,
            "edit_attempts": edit_attempts,
            "edit_successes": edit_successes,
            "edit_match_success_rate": round(edit_successes / edit_attempts, 4) if edit_attempts else None,
            "edit_mismatch_count": edit_mismatches,
            "target_not_found_count": target_not_found,
            "command_attempts": command_attempts,
            "command_successes": command_successes,
            "command_success_rate": round(command_successes / command_attempts, 4) if command_attempts else None,
            "command_syntax_error_count": command_syntax_errors,
            "error_breakdown": dict(sorted(param_errors.items())),
            "read_localization": read_localization,
            "edit_localization": edit_localization,
        },
        "execution_path": {
            "step_count": executed_count,
            "phase_sequence": phase_sequence,
            "compressed_phases": compressed_phases,
            "read_before_edit_rate": read_before_edit_rate,
            "reproduced_before_edit": reproduced_before_edit,
            "verify_after_edit": verify_after_edit,
            "final_edit_verified": final_edit_verified,
            "invalid_action_rate": base_metrics.invalid_action_rate,
            "repeated_calls": base_metrics.repeated_calls,
            "retries_after_failure": base_metrics.retries_after_failure,
            "wasted_step_ratio": wasted_step_ratio,
            "edit_oscillation_count": edit_oscillation_count,
            "failed_verify_commands": failed_test_commands,
            "max_consecutive_failures": max_consecutive_failures,
            "loop_detected": loop_detected,
            "budget_capped": base_metrics.budget_capped,
            "compression_triggered": base_metrics.compression_triggered,
            "first_gold_read_step": first_gold_read_step,
            "first_edit_step": first_edit_step,
            "checkpoints": checkpoints,
            "path_adherence_score": path_adherence_score,
        },
    }


def _mean_optional(values: Iterable[float | int | None]) -> float | None:
    clean = [float(v) for v in values if v is not None]
    return round(mean(clean), 4) if clean else None


def aggregate_trajectory_diagnostics(
    items: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Aggregate per-trial trajectory diagnostics across a suite."""
    if not items:
        return {
            "diagnostics_version": TRAJECTORY_DIAGNOSTICS_VERSION,
            "measured_trials": 0,
            "tool_selection": {},
            "parameter_evaluation": {},
            "execution_path": {},
        }

    total_tool_counts: Counter[str] = Counter()
    total_role_counts: Counter[str] = Counter()
    total_param_errors: Counter[str] = Counter()
    for item in items:
        ts = item.get("tool_selection") or {}
        pe = item.get("parameter_evaluation") or {}
        total_tool_counts.update(ts.get("tool_counts") or {})
        total_role_counts.update(ts.get("role_counts") or {})
        total_param_errors.update(pe.get("error_breakdown") or {})

    total_executed = sum(int((i.get("tool_selection") or {}).get("executed_calls") or 0) for i in items)
    total_succeeded = sum(int((i.get("tool_selection") or {}).get("succeeded_calls") or 0) for i in items)
    total_schema_checked = sum(int((i.get("parameter_evaluation") or {}).get("schema_checked_calls") or 0) for i in items)
    total_schema_valid = sum(int((i.get("parameter_evaluation") or {}).get("schema_valid_calls") or 0) for i in items)
    total_path_checked = sum(int((i.get("parameter_evaluation") or {}).get("path_checked_calls") or 0) for i in items)
    total_path_valid = sum(int((i.get("parameter_evaluation") or {}).get("path_valid_calls") or 0) for i in items)
    total_edit_attempts = sum(int((i.get("parameter_evaluation") or {}).get("edit_attempts") or 0) for i in items)
    total_edit_successes = sum(int((i.get("parameter_evaluation") or {}).get("edit_successes") or 0) for i in items)

    n = len(items)
    return {
        "diagnostics_version": TRAJECTORY_DIAGNOSTICS_VERSION,
        "measured_trials": n,
        "tool_selection": {
            "total_executed_calls": total_executed,
            "mean_executed_calls": round(total_executed / n, 3),
            "overall_execution_success_rate": round(total_succeeded / total_executed, 4) if total_executed else None,
            "mean_effective_tool_ratio": _mean_optional(
                (i.get("tool_selection") or {}).get("effective_tool_ratio") for i in items
            ),
            "tool_counts": dict(sorted(total_tool_counts.items())),
            "role_counts": dict(sorted(total_role_counts.items())),
            "shell_file_bypass_total": sum(
                int(((i.get("tool_selection") or {}).get("anti_patterns") or {}).get("shell_file_bypass_count") or 0)
                for i in items
            ),
            "blind_edit_total": sum(
                int(((i.get("tool_selection") or {}).get("anti_patterns") or {}).get("blind_edit_count") or 0)
                for i in items
            ),
            "forbidden_executed_total": sum(
                int(((i.get("tool_selection") or {}).get("anti_patterns") or {}).get("forbidden_executed_count") or 0)
                for i in items
            ),
        },
        "parameter_evaluation": {
            "overall_schema_valid_rate": round(total_schema_valid / total_schema_checked, 4) if total_schema_checked else None,
            "overall_path_validity_rate": round(total_path_valid / total_path_checked, 4) if total_path_checked else None,
            "overall_edit_match_success_rate": round(total_edit_successes / total_edit_attempts, 4) if total_edit_attempts else None,
            "mean_read_localization_recall": _mean_optional(
                ((i.get("parameter_evaluation") or {}).get("read_localization") or {}).get("recall") for i in items
            ),
            "mean_read_localization_precision": _mean_optional(
                ((i.get("parameter_evaluation") or {}).get("read_localization") or {}).get("precision") for i in items
            ),
            "mean_edit_localization_recall": _mean_optional(
                ((i.get("parameter_evaluation") or {}).get("edit_localization") or {}).get("recall") for i in items
            ),
            "mean_edit_localization_precision": _mean_optional(
                ((i.get("parameter_evaluation") or {}).get("edit_localization") or {}).get("precision") for i in items
            ),
            "error_breakdown": dict(sorted(total_param_errors.items())),
        },
        "execution_path": {
            "mean_read_before_edit_rate": _mean_optional(
                (i.get("execution_path") or {}).get("read_before_edit_rate") for i in items
            ),
            "reproduced_before_edit_rate": round(
                sum(1 for i in items if (i.get("execution_path") or {}).get("reproduced_before_edit")) / n, 4
            ),
            "verify_after_edit_rate": round(
                sum(1 for i in items if (i.get("execution_path") or {}).get("verify_after_edit")) / n, 4
            ),
            "final_edit_verified_rate": round(
                sum(1 for i in items if (i.get("execution_path") or {}).get("final_edit_verified")) / n, 4
            ),
            "mean_invalid_action_rate": _mean_optional(
                (i.get("execution_path") or {}).get("invalid_action_rate") for i in items
            ),
            "mean_wasted_step_ratio": _mean_optional(
                (i.get("execution_path") or {}).get("wasted_step_ratio") for i in items
            ),
            "loop_detected_rate": round(
                sum(1 for i in items if (i.get("execution_path") or {}).get("loop_detected")) / n, 4
            ),
            "mean_path_adherence_score": _mean_optional(
                (i.get("execution_path") or {}).get("path_adherence_score") for i in items
            ),
        },
    }
