"""Anonymous fixtures for replay, version tracking, scope and bounded feedback."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ai_agent_platform.cogent.state import CogentState
from ai_agent_platform.cogent.verification.evidence import classify
from ai_agent_platform.cogent.verification.models import Policy, SourceProbe, VerificationState
from ai_agent_platform.cogent.verification.policy import decide, start_feedback
from ai_agent_platform.cogent.verification.tracker import apply_change, observe, reconcile, summarize
from ai_agent_platform.evaluation.trajectory import ToolCallRecord
from ai_agent_platform.evaluation.verification_replay import replay_verification
from ai_agent_platform.integrations.tools import ToolCall


TARGET = "test_a.py::test_discount"
ARGV = ["python3", "-m", "pytest", TARGET]
PROBE = SourceProbe(tuple(ARGV), "test_a.py", "testhash", "a.py")
POLICY = Policy(mode="enforce", allow_execution=True, probes=(PROBE,))


def output(argv=ARGV, exit_code=0, stdout="1 passed in 0.03s", **kw):
    return {"ok": True, "result": dict(command=argv, exit_code=exit_code, stdout=stdout, cwd=".", **kw)}


@pytest.mark.parametrize("response,kind,outcome", [
    (output(["git", "status"]), "inspection", "ignored"),
    (output(["python3", "-c", "print(False)"]), "inspection", "ignored"),
    (output(["python", "-m", "py_compile", "a.py"], stdout=""), "static", "passed"),
    (output(["python", "-c", "assert 1 == 1"]), "reproduction", "passed"),
    (output(["python", "tests/runtests.py", "module"], 1, "ModuleNotFoundError: No module named 'asgiref'"), "targeted_test", "environment_error"),
    (output(["python", "-m", "pytest"], 1, "No module named pytest"), "targeted_test", "environment_error"),
    (output(exit_code=2, stdout="ModuleNotFoundError: No module named 'my_app'"), "targeted_test", "collection_error"),
    (output(exit_code=1, stdout="1 failed, 9 passed"), "targeted_test", "test_failed"),
    (output(exit_code=5, stdout="no tests ran"), "targeted_test", "no_tests"),
    (output(argv=ARGV+["--collect-only"]), "targeted_test", "no_tests"),
    (output(stdout="1 skipped"), "targeted_test", "no_tests"),
    (output(["python3", "-m", "unittest"], 0, "Ran 1 test in 0.2s\nOK (skipped=1)"), "targeted_test", "no_tests"),
    (output(stdout="1 failed and 1 passed"), "targeted_test", "unknown"),
    (output(exit_code=None), "targeted_test", "unknown"),
    (output(timed_out=True), "targeted_test", "timeout"),
    (output(output_truncated=True), "targeted_test", "unknown"),
    ({"ok": False, "error_code": "permission_denied"}, "unknown", "denied"),
])
def test_classification(response, kind, outcome):
    e = classify(response)
    assert (e.kind, e.outcome, e.sources) == (kind, outcome, ())


def test_replay_uses_actual_argv_and_retains_unknown_revision():
    def call(i, name, result=None):
        return ToolCallRecord(str(i), name, {}, "model", ok=True, result=result or {})
    obs = SimpleNamespace(executed_calls=[
        call(1, "EditFile"), call(2, "Bash", output()["result"]), call(3, "WriteFile"),
        call(4, "Bash", output(["python", "-c", "assert True"], 0, "passed 10")["result"]),
        call(5, "Bash", output(ARGV, 1, "No module named pytest")["result"]),
    ])
    assert replay_verification(obs) == {
        "schema": 1, "edited": True, "revision_verified": None,
        "attempts": {"reproduction.passed": 1, "targeted_test.environment_error": 1},
    }


def edited():
    s = VerificationState(POLICY)
    apply_change(s, {"delta": {"a.py": ["base", "v1"]}})
    return s


def check(s, response, *, testhash="testhash", delta=None):
    return observe(s, ToolCall("Bash", {"command": "echo"}, str(s.observed)), response,
                   {"probe_hashes": {"test_a.py": testhash, "a.py": "v1"}, "delta": delta or {}})


def test_failure_survives_edit_unrelated_filtered_and_modified_tests():
    s = edited()
    check(s, output(exit_code=1, stdout="AssertionError: 5 != 2"))
    d = decide(s, now=1)
    assert d.action == "request_repair"
    start_feedback(s, d, 3, 1, 121)
    assert "5 != 2" in s.pending_feedback["content"]
    assert s.deadline == 81
    apply_change(s, {"delta": {"a.py": ["v1", "v2"]}})
    for argv in (ARGV[:-1] + [TARGET + "[other]"], ARGV + ["-k", "filter"]):
        check(s, output(argv))
        assert decide(s, now=2).action == "request_recheck"
    check(s, output(), testhash="modified")
    assert summarize(s)["verdict"] == "failed"
    check(s, output())
    assert summarize(s)["verdict"] == "passed"
    assert decide(s, now=3).action == "accept"
    apply_change(s, {"delta": {"a.py": ["v2", "v3"]}})
    assert not s.proofs and decide(s, now=4).action == "request_recheck"
    apply_change(s, {"delta": {"a.py": ["v3", "base"]}})
    assert summarize(s)["verdict"] == "not_applicable"


def test_same_revision_success_after_failure_is_flaky():
    s = edited()
    check(s, output(exit_code=1, stdout="1 failed"))
    assert check(s, output())["outcome"] == "flaky_suspected"
    assert summarize(s)["verdict"] == "failed"


def test_bash_writes_invalidate_even_on_nonzero_and_external_drift():
    s = edited()
    check(s, output(), delta={"a.py": ["v1", "v2"]})
    assert not s.proofs and s.revision == 2 and s.recent[-1]["outcome"] == "mutated_during_check"
    check(s, output(exit_code=1), delta={"b.py": [None, "b"]})
    assert s.revision == 3
    check(s, output())
    assert summarize(s)["uncovered"] == ["b.py"]
    reconcile(s, {"baseline": "base", "changed": {"a.py": ["base", "external"]}})
    assert s.revision == 4 and not s.proofs
    reconcile(s, None)
    assert decide(s, now=1).action == "skip"


def test_state_roundtrip_replay_unknown_schema_and_deadline():
    assert CogentState.from_mapping({}).verification is None
    assert CogentState.from_mapping({"verification": {"schema": 88}}).verification is None
    s = edited()
    for budget in (40, 105):
        assert decide(s, now=10, hard_deadline=10 + budget).reason == "budget"
    assert decide(s, now=1, timeout=119).reason == "budget"
    assert decide(s, now=1, eligible=False).action == "skip"
    check(s, output(exit_code=1, stdout="No module named pytest"))
    d = decide(s, now=1)
    assert d.action == "request_alternative"
    start_feedback(s, d, 2, 1, None)
    assert decide(s, now=2).reason == "no_progress"
    check(s, output(exit_code=1, stdout="No module named pytest"))
    assert decide(s, now=2).reason == "alternative_exhausted"
    data = json.loads(json.dumps(CogentState(verification=s).to_dict()))
    restored = CogentState.from_mapping(data).verification
    assert restored.policy == POLICY and restored.pending_event == s.pending_event
    assert decide(restored, now=100).reason == "budget"


def test_pre_edit_repro_same_key_and_repeated_failure_stop():
    s = VerificationState(POLICY)
    failure = output(exit_code=1, stdout="1 failed")
    check(s, failure)
    assert s.required and not s.open_failures
    apply_change(s, {"delta": {"a.py": ["base", "v1"]}})
    check(s, failure)
    start_feedback(s, decide(s, now=1), 1, 1, None)
    check(s, failure)
    assert decide(s, now=2).reason == "already_requested"
    apply_change(s, {"delta": {"a.py": ["v1", "v2"]}})
    check(s, failure)
    assert decide(s, now=3).reason == "no_progress"
    s.policy = replace(POLICY, allow_execution=False)
    assert decide(s, now=4).action == "skip"
