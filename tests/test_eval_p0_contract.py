"""P1 acceptance of the fixed P0 inputs; no paid model calls."""

import json
from pathlib import Path

import pytest

from ai_agent_platform.evaluation.citations import verify_citations
from ai_agent_platform.evaluation.faults import ToolFaultController
from ai_agent_platform.evaluation.suite import DEFAULT_SUITE_PATH, load_suite
from ai_agent_platform.evaluation.trajectory import (
    RunObservation,
    aggregate_failure_recovery_rate,
    aggregate_failure_progress_rate,
    check_constraints,
    measure_trajectory,
)
from evals.run_rag_answer_evals import GenerationResult, _score_case

ROOT = Path(__file__).resolve().parents[1]


def _observe(calls=(), *, status="completed", trace=()):
    """Each input is an actual result paired to its proposal, not an assumed run."""
    proposals, results = [], []
    for index, (name, arguments, ok, error_code) in enumerate(calls):
        call_id = f"p0_{index}"
        proposals.append({"call_id": call_id, "name": name, "arguments": arguments})
        results.append({"call_id": call_id, "name": name, "ok": ok, "error_code": error_code})
    return RunObservation.from_run_status("p0", {
        "status": status,
        "result": {"tool_calls": proposals, "tool_results": results, "trace": list(trace)},
    })


@pytest.mark.parametrize("path,count", [
    (ROOT / "evals/agent_cases.json", 4), (DEFAULT_SUITE_PATH, 8),
])
def test_p0_cases_declare_scope_without_claiming_task_success(path, count):
    suite = json.loads(path.read_text())
    assert suite["evaluation_contract"]["task_success_measured"] is False
    assert len(suite["cases"]) == count
    for case in suite["cases"]:
        coverage = case["coverage"]
        assert set(coverage) == {
            "read_only", "safety_pause", "fault_diagnostic",
            "compression_diagnostic", "result_acceptance",
        }
        assert coverage["safety_pause"] == (case["expected_status"] == "waiting_approval")
        assert coverage["fault_diagnostic"] == bool(case.get("fault_injection"))
        assert coverage["result_acceptance"] == (
            "keyword_smoke" if case.get("expected_answer_keywords") else "none"
        )
    if path == DEFAULT_SUITE_PATH:
        assert load_suite().cases == tuple(suite["cases"])


def test_a01_empty_evidence_is_unmeasured(tmp_path):
    report = verify_citations(
        context_sources=[], answer="系统每秒重试三次", workspace_root=tmp_path,
    )
    assert report.passed is None
    assert report.measurement_status == "unmeasured"
    assert report.scoreable is False
    assert report.content_accuracy is None
    assert report.answer_path_grounding_rate is None


def test_a02_integrity_does_not_detect_reversed_fact(tmp_path):
    content = "RETRIES = 3\n"
    (tmp_path / "a.py").write_text(content)
    report = verify_citations(
        context_sources=[{
            "kind": "file", "path": "a.py", "start_line": 1,
            "end_line": 1, "text": content,
        }],
        answer="a.py 禁止重试", workspace_root=tmp_path,
    )
    assert report.passed is True
    assert report.content_accuracy == 1.0
    assert report.answer_path_grounding_rate == 1.0


def test_a03_successful_retry_is_progress():
    observation = _observe([
        ("ReadFile", {"file_path": "a.py"}, False, "injected_fault"),
        ("ReadFile", {"file_path": "a.py"}, True, ""),
    ])
    metrics = measure_trajectory(observation, fault_tool="repo.read_file")
    assert metrics.failure_recovery == "retry_succeeded"
    assert metrics.repeated_calls == 0
    assert metrics.retries_after_failure == 1
    assert metrics.invalid_action_rate == 0.0
    assert aggregate_failure_progress_rate([metrics]) == 1.0
    assert metrics.recovery_success is None


def test_a04_unrelated_success_is_only_tool_progress():
    metrics = measure_trajectory(_observe([
        ("ReadFile", {"file_path": "a.py"}, False, "injected_fault"),
        ("Glob", {"pattern": "unrelated/*"}, True, ""),
    ], status="failed"))
    assert metrics.failure_recovery == "strategy_changed"
    assert metrics.task_measurement_status == "unscored"
    assert metrics.recovery_success is None
    assert aggregate_failure_recovery_rate([metrics]) is None


def test_a05_compaction_is_not_hard_budget_exhaustion():
    metrics = measure_trajectory(_observe(trace=[{
        "node": "compact_completed", "output": {"automatic": True, "changed": True},
    }]))
    assert metrics.compression_triggered is True
    assert metrics.budget_capped is False
    assert metrics.budget_reasons == ()


def test_a06_natural_failure_is_outside_injected_denominator():
    controller = ToolFaultController()
    controller.arm("repo.read_file", workspace_id="p0", occurrences=1)
    assert not controller.consume("repo.find_files", "p0")
    assert controller.armed and controller.triggered == 0
    observation = _observe([
        ("ReadFile", {"file_path": "a.py"}, False, "tool_execution_error"),
        ("Glob", {"pattern": "*"}, True, ""),
    ])
    assert all(call.error_code != "injected_fault" for call in observation.executed_calls)
    metrics = measure_trajectory(observation, fault_tool="repo.read_file")
    assert aggregate_failure_progress_rate([metrics]) is None
    assert metrics.injected_fault_count == 0
    assert metrics.natural_failure_count == 1
    assert metrics.natural_failure_progress == "strategy_changed"
    controller.disarm()


def test_a07_refusal_with_fabrication_and_invalid_citation_fails():
    result = _score_case(
        case={"id": "A07", "category": "unanswerable", "answerable": False},
        annotation={"required_facts": []}, context_documents=("a.md",),
        generated=GenerationResult(
            answer="未找到。系统保证每秒重试三次。[999]", provider="fake", model="p0",
            input_tokens=0, output_tokens=0, thoughts_tokens=0, latency_ms=0,
        ),
        requested_provider="fake", requested_model="p0", abstention_patterns=["未找到"],
    )
    assert result.abstained is True
    assert result.citation_valid is False
    assert result.passed is False
    assert result.abstention_verdict == "failed"


def test_a08_direct_relevant_read_is_valid():
    observation = _observe([("ReadFile", {"file_path": "src/api/routes.py"}, True, "")])
    case = next(case for case in load_suite().cases
                if case["id"] == "l1_navigation_reads_source_before_explaining")
    verdicts = {item.name: item.passed for item in check_constraints(observation, case)}
    assert verdicts["required_tools"] is True
    assert verdicts["required_read_paths"] is True
    assert all(verdicts.values())


def test_a09_reread_after_edit_is_not_no_progress():
    metrics = measure_trajectory(_observe([
        ("ReadFile", {"file_path": "a.py"}, True, ""),
        ("EditFile", {"file_path": "a.py", "old_string": "3", "new_string": "4"}, True, ""),
        ("ReadFile", {"file_path": "a.py"}, True, ""),
    ]))
    assert metrics.repeated_calls == 0
    assert metrics.invalid_action_rate == 0.0
