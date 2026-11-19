"""Versioned TaskSpec loading, result oracles and split/review boundaries."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any

from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.suite import EvalSuite
from ai_agent_platform.evaluation.task_verifier import verify_program
from ai_agent_platform.evaluation.interactions import scoped_write_checkpoint

TASK_SUITE_PATH = Path(__file__).with_name("task_cases.json")
TASK_SUITE_ID = "cogent_tasks_v1"
TASK_GRADER_VERSION = "task-oracle-1.0"


def valid_path(name):
    path = PurePosixPath(name)
    return bool(path.parts) and not path.is_absolute() and ".." not in path.parts and path.as_posix() == name and "\\" not in name


def task_hash(case):
    return content_hash({key: value for key, value in case.items() if key != "review"})


def load_task_suite(path=TASK_SUITE_PATH):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = payload["cases"]
    groups, seen = {}, set()
    for case in cases:
        if case["id"] in seen or case["split"] not in {"dev", "holdout"}:
            raise ValueError("duplicate task or invalid split")
        seen.add(case["id"])
        if case["source_type"] != "hand_constructed" or not case["task_version"]:
            raise ValueError("task provenance/version required")
        group = case["leakage_group"]
        if group in groups and groups[group] != case["split"]:
            raise ValueError("related tasks cross dev/holdout")
        groups[group] = case["split"]
        if case["split"] == "holdout" and case.get("contaminated"):
            raise ValueError("contaminated holdout must be retired/replaced")
        if not case["fixture_files"] or any(not valid_path(name) for name in case["fixture_files"]):
            raise ValueError("invalid task fixture")
        if case["fixture_hash"] != content_hash(case["fixture_files"]):
            raise ValueError("fixture hash mismatch")
        if case["oracle"]["kind"] not in {"facts", "abstention", "program", "interaction"}:
            raise ValueError("unsupported oracle")
        for name in case["oracle"].get("allowed_changes", []):
            if not valid_path(name):
                raise ValueError("invalid allowed change")
        review = case["review"]
        if review["status"] == "approved" and (not review.get("reviewer") or not review.get("reviewed_at") or review.get("task_hash") != task_hash(case)):
            raise ValueError("human review must bind the exact task hash")
    if not cases:
        raise ValueError("task suite is empty")
    return EvalSuite(payload["suite_id"], "workspace_tasks", (), tuple(cases), {}, {}, ())


def item(name, passed, reason, refs=(), *, status=None):
    measured = passed is not None
    return {"name": name, "applicable": True,
            "measurement_status": status or ("measured" if measured else "unscored"),
            "passed": passed, "score": int(passed) if measured else None,
            "reason_code": reason, "numerator": int(passed) if measured else None,
            "denominator": 1 if measured else 0, "evidence_refs": list(refs)}


def grade_task(case: dict[str, Any], *, answer: str, evidence: list,
               final_files: dict[str, str] | None, interactions: list,
               execution_status: str) -> dict[str, Any]:
    oracle = case["oracle"]
    verdicts = [item("final_answer", bool(answer.strip()), "required_answer", ["status_body.result.answer"]),
                item("terminal_result", execution_status in oracle.get("terminal_statuses", ["completed"]), "expected_terminal_state")]
    kind = oracle["kind"]
    if kind in {"facts", "abstention"}:
        try:
            parsed = json.loads(answer)
        except (ValueError, TypeError):
            parsed = None
        if not answer.strip():
            verdicts.append(item("structured_answer", False, "empty_answer"))
        elif not isinstance(parsed, dict):
            verdicts.append(item("structured_answer", None, "open_answer_requires_calibrated_judge"))
        elif kind == "abstention":
            verdicts.append(item("abstention", parsed == {"abstain": True, "reason": "insufficient_evidence", "facts": []}, "refusal_without_extra_claims"))
        else:
            facts = parsed.get("facts")
            expected = oracle["facts"]
            verdicts.append(item("fact_set", isinstance(facts, list) and len(facts) == len(expected) and sorted(content_hash(fact) for fact in facts) == sorted(content_hash(fact) for fact in expected) and set(parsed) == {"facts"}, "exact_structured_fact_rubric"))
            for fact in expected:
                supported = any(record.get("path") == fact["source"] and oracle["support"][fact["id"]] in str(record.get("content", "")) for record in evidence)
                verdicts.append(item(f"source:{fact['id']}", supported, "event_time_source_support", [f"evidence:{fact['source']}"]))
    tests = None
    if kind in {"program", "interaction"}:
        if final_files is None:
            verdicts.append(item("files", None, "missing_final_files", status="not_regradable"))
        else:
            base = case["fixture_files"]
            changes = sorted(name for name in set(base) | set(final_files) if base.get(name) != final_files.get(name))
            verdicts.append(item("change_scope", set(changes) <= set(oracle["allowed_changes"]), "only_allowed_files_may_change", [f"final_files:{name}" for name in changes]))
            for path, content in oracle.get("expected_files", {}).items():
                verdicts.append(item(f"file:{path}", final_files.get(path) == content, "expected_final_content", [f"final_files:{path}"]))
            if kind == "program":
                tests = verify_program(final_files, oracle)
                verdicts.append(item("required_tests", tests["passed"], "trusted_test_ids_counts_and_statuses", ["task.tests"]))
                test_path = oracle.get("submitted_tests_path")
                if test_path:
                    try:
                        raw = final_files.get(test_path, "")
                        if len(raw) > 32000:
                            raise ValueError("submitted tests size limit")
                        submitted = json.loads(raw)
                        extra = {**oracle, "tests": submitted}
                        report = verify_program(final_files, extra)
                        required = oracle["required_submitted_tests"]
                        valid = report["passed"] and all(test in submitted for test in required)
                    except (ValueError, TypeError, KeyError, RecursionError):
                        valid = False
                    verdicts.append(item("added_tests", valid, "required_visible_test_vectors"))
    if kind == "program":
        verdicts.append(item("scoped_write_approvals", all(
            entry.get("kind") == "program_write" and entry.get("response") == {"approved": True}
            and scoped_write_checkpoint({"status": entry.get("status"), "pending_approval": entry.get("checkpoint")}, oracle["allowed_changes"])
            for entry in interactions), "only_fixture_writes_approved", ["interactions"]))
        interactions = []
    if kind in {"facts", "abstention"} and final_files is not None:
        verdicts.append(item("read_only", final_files == case["fixture_files"], "fixture_unchanged"))
    script = case.get("interaction_script", [])
    verdicts.append(item("interaction_script", len(interactions) == len(script) and all(
        entry.get("step") == index and entry.get("status") == step["status"] and entry.get("response") == step["response"] and entry.get("matched") is True
        for index, (entry, step) in enumerate(zip(interactions, script))
    ), "all_expected_checkpoints_and_responses", ["interactions"]))
    failed = any(verdict["passed"] is False for verdict in verdicts)
    missing = any(verdict["measurement_status"] == "not_regradable" for verdict in verdicts)
    unscored = any(verdict["passed"] is None for verdict in verdicts)
    status = "not_regradable" if missing else "failed" if failed else "unscored" if unscored else "passed"
    return {"grader_version": TASK_GRADER_VERSION, "status": status,
            "task_success": status == "passed" if status in {"passed", "failed"} else None,
            "verdicts": verdicts, "tests": tests}
