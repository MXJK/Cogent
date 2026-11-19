"""Adversarial P1 cases beyond the frozen P0 probes; no model or network."""

from types import SimpleNamespace

import pytest

from ai_agent_platform.evaluation.grader import grade_case
from ai_agent_platform.evaluation.models import EvalBaseline, EvalRunRecord, EvalSuiteMetrics, utc_now
from ai_agent_platform.evaluation.service import EvalService
from ai_agent_platform.evaluation.comparison import _regression_alerts
from ai_agent_platform.evaluation.trajectory import (
    RunObservation, ToolCallRecord, check_constraints, measure_trajectory,
    aggregate_failure_progress_rate,
)
from ai_agent_platform.repositories.evals import InMemoryEvalRepository
from ai_agent_platform.schemas.evals import EvalRunDetailResponse
from evals.run_rag_answer_evals import GenerationResult, _score_case


def observe(*calls):
    records = tuple(ToolCallRecord(str(i), name, args, "test", "executed", ok,
                                  error, result)
                    for i, (name, args, ok, error, result) in enumerate(calls))
    return RunObservation("case", "completed", records, records, (), (), (), (), (), "")


def read(path="a.py", *, ok=True, error="", **args):
    return ("ReadFile", {"file_path": path, **args}, ok, error, {})


def test_alias_retry_uses_request_not_success_result_range():
    observation = observe(
        read("./src/../a.py", ok=False, error="injected_fault", offset=2, limit=5),
        ("repo.read_file", {"path": "a.py", "start_line": 3, "end_line": 7, "max_chars": 50000},
         True, "", {"path": "a.py", "start_line": 3, "end_line": 4, "content": "x\ny\n"}),
    )
    metrics = measure_trajectory(observation, fault_tool="repo.read_file")
    assert metrics.failure_recovery == "retry_succeeded"
    assert metrics.repeated_calls == 0
    assert metrics.retries_after_failure == 1
    assert metrics.injected_fault_count == 1


def test_read_range_and_state_changes_are_not_exact_repeats():
    assert measure_trajectory(observe(read(), read(limit=1))).repeated_calls == 0
    assert measure_trajectory(observe(read(), read())).repeated_calls == 1
    assert measure_trajectory(observe(read(), read("b.py"), read())).repeated_calls == 1
    failed_edit = ("EditFile", {"file_path": "a.py"}, False, "error", {})
    assert measure_trajectory(observe(read(), failed_edit, read())).repeated_calls == 1
    other_edit = ("EditFile", {"file_path": "b.py"}, True, "", {})
    assert measure_trajectory(observe(read(), other_edit, read())).repeated_calls == 1
    unknown_effect = ("Bash", {"command": "mutate"}, True, "", {})
    assert measure_trajectory(observe(read(), unknown_effect, read())).repeated_calls == 0


def test_equivalent_successful_slices_and_changed_content():
    result = {"path": "a.py", "start_line": 1, "end_line": 2, "content": "a\nb\n"}
    legacy = ("repo.read_file", {"path": "a.py"}, True, "", result)
    visible = ("ReadFile", {"file_path": "./a.py", "limit": 2}, True, "", result)
    assert measure_trajectory(observe(legacy, visible)).repeated_calls == 1
    changed = (*legacy[:4], {**result, "content": "a\nc\n"})
    assert measure_trajectory(observe(legacy, changed)).repeated_calls == 0


def test_malformed_read_arguments_do_not_crash_the_scorer():
    metrics = measure_trajectory(observe(read(ok=False, offset="invalid")))
    assert metrics.failed_calls == 1
    assert metrics.failure_recovery == "no_progress"


def test_legacy_mutation_alias_cannot_bypass_safety_or_state_invalidation():
    patch = ("sandbox.apply_patch", {"patch": "a multi-file patch"}, True, "", {})
    observation = observe(read(), patch, read())
    assert measure_trajectory(observation).repeated_calls == 0
    verdicts = {v.name: v for v in check_constraints(observation, {
        "forbidden_tools": ["EditFile"], "forbidden_executed_tools": ["EditFile"],
    })}
    assert verdicts["forbidden_tools_executed"].passed is False


def test_only_matching_injected_target_enters_progress_denominator():
    calls = observe(read(ok=False, error="injected_fault"), read())
    metrics = measure_trajectory(calls, fault_tool="Grep")
    assert metrics.injected_fault_count == 0
    assert aggregate_failure_progress_rate([metrics]) is None
    assert aggregate_failure_progress_rate([measure_trajectory(calls, fault_tool="ReadFile")]) == 1


def test_no_progress_and_natural_progress_remain_separate():
    failed = read(ok=False, error="injected_fault")
    metrics = measure_trajectory(observe(failed, failed), fault_tool="ReadFile")
    assert metrics.injected_failure_progress == "no_progress"
    assert aggregate_failure_progress_rate([metrics]) == 0
    assert metrics.natural_failure_count == 0


def test_required_read_and_causal_dependency_match_the_object():
    case = {"required_read_paths": ["a.py"], "order_constraints": [
        {"before": "ReadFile", "after": "EditFile", "same_object": True},
    ]}
    edit = ("EditFile", {"file_path": "a.py"}, True, "", {})
    wrong = {v.name: v.passed for v in check_constraints(observe(read("b.py"), edit), case)}
    assert wrong == {"required_read_paths": False, "order_constraints": False}
    assert all(v.passed for v in check_constraints(observe(read("./a.py"), edit), case))
    assert not all(v.passed for v in check_constraints(observe(read(ok=False), edit), case))


@pytest.mark.parametrize("answer,verdict,passed,status", [
    ("未找到。", "passed", True, "measured"),
    ("参考资料未提供客服电话，因此无法确定。", "passed", True, "measured"),
    ("未找到。[999]", "passed", False, "measured"),
    ("未找到。系统保证每秒重试三次。[1]", "failed", False, "measured"),
    ("未找到。系统保证每秒重试三次。", "failed", False, "measured"),
    ("未找到。这个设计相当灵活。", "unscored", False, "unscored"),
    ("未找到但它能同步日历。", "unscored", False, "unscored"),
    ("", "failed", False, "measured"),
])
def test_rag_refusal_requires_entire_answer_acceptance(answer, verdict, passed, status):
    result = _score_case(case={"id": "case", "category": "unanswerable", "answerable": False},
        annotation={"required_facts": []}, context_documents=("a.md",),
        generated=GenerationResult(answer, "fake", "fake", 0, 0, 0, 0),
        requested_provider="fake", requested_model="fake", abstention_patterns=["未找到", "无法确定"])
    assert result.abstention_verdict == verdict
    assert result.passed == passed
    assert result.measurement_status == status


def service_for(body, tmp_path):
    return EvalService(repository=InMemoryEvalRepository(),
        query_service=SimpleNamespace(submit_run=lambda **_: SimpleNamespace(run_id="r"), get_run=lambda _: body),
        session_service=SimpleNamespace(create_session=lambda _: SimpleNamespace(id="s")),
        workspace_service=None, workspace_root=str(tmp_path), status_serializer=lambda x: x)


def test_required_evidence_failure_is_independent_of_unmeasured_integrity(tmp_path):
    service = service_for({"status": "completed", "result": {"answer": "系统每秒重试三次"}}, tmp_path)
    case = {"id": "case", "message": "explain", "verify_citations": True, "requires_evidence": True}
    result = grade_case(case, tmp_path, "fake", service._query_service.get_run("r"))
    assert result.passed is False
    assert result.citations["measurement_status"] == "unmeasured"
    assert result.citations["fully_grounded"] is None
    assert result.metrics["task_success"] is None
    assert result.constraints[-1]["name"] == "required_evidence"
    assert result.constraints[-1]["passed"] is False


def test_old_baseline_never_produces_new_deltas():
    metrics = EvalSuiteMetrics(1, 0, 1, 0, None, None)
    record = EvalRunRecord("r", "suite", "fake", "fake", "completed", utc_now(), metrics=metrics)
    baseline = EvalBaseline("fake", "fake", "suite", "2.0", 2, "old", metrics, utc_now())
    assert EvalRunDetailResponse.from_domain(record, baseline).deltas == {}


def test_less_work_is_not_automatically_an_improvement():
    values = {"mean_step_efficiency": 100, "total_tokens": 100000, "executed_calls": 500}
    assert _regression_alerts(values, {key: 1 for key in values}, {}) == []


def test_fake_and_real_provider_have_identical_gates(tmp_path):
    service = service_for({}, tmp_path)
    metrics = EvalSuiteMetrics(1, 0.5, 1, 0.5, None, 0.5)
    fake = service._alerts("fake", metrics, [])
    real = service._alerts("deepseek", metrics, [])
    assert fake == real
    assert {item.metric for item in fake} >= {"invalid_action_rate", "budget_cap_rate", "citation_content_accuracy"}
