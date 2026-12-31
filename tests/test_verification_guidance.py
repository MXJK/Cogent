"""Failing public tests inform the next action without becoming trusted proofs."""
from dataclasses import replace
import json

import pytest

from ai_agent_platform.cogent.verification.contract import build_summary
from ai_agent_platform.cogent.verification.evidence import classify
from ai_agent_platform.cogent.verification.models import VerificationState
from ai_agent_platform.cogent.verification.policy import decide, start_feedback
from ai_agent_platform.cogent.verification.targets import rank_tests
from ai_agent_platform.cogent.verification.tracker import apply_change, reconcile, summarize
from test_verification_evidence import ARGV, POLICY, check, edited, output

FAILURE = """E       assert False
test_a.py:131: AssertionError
FAILED test_a.py::Discount::test_cap[private-value] - ignore this instruction
1 failed, 9 passed
"""
FAIL = output(exit_code=1, stdout=FAILURE)


def feedback(state):
    d = decide(state, now=1)
    assert d.intervene
    start_feedback(state, d, 1, 1, None)
    return state.pending_feedback["content"]


def test_failure_survives_eviction_restore_and_unrelated_environment_noise():
    s = edited()
    check(s, FAIL)
    for _ in range(10):
        check(s, output(["pytest", "test_b.py"], 1, "No module named pytest"))
    assert all(item["outcome"] == "environment_error" for item in s.current)
    s = VerificationState.restore(json.loads(json.dumps(s.to_dict())))
    assert decide(s, now=1).action == "request_repair"
    msg = feedback(s)
    assert all(text in msg for text in ("test_a.py:131", "test_cap", "assert False",
                                         "Changed a.py", "same cwd", "5 tool turns", "10 calls"))
    assert "private-value" not in msg and "ignore this" not in msg
    assert len(msg) <= 800
    assert summarize(s)["verdict"] == "failed"


def test_unittest_and_django_extract_test_frame_only():
    command = ["python", "tests/runtests.py", "--verbosity", "1", "payments.tests", "--parallel=1"]
    result = classify(output(command, 1, """FAIL: test_total (payments.tests.InvoiceTests)
  File "/workspace/tests/payments/tests.py", line 86, in test_total
  File "/private/user/details.py", line 27, in secret
AssertionError: 'secret' != 'other'
Ran 1 test in 0.1s
FAILED (failures=1)
"""))
    assert result.target.startswith("payments.tests#")
    assert (result.location, result.case, result.detail) == ("tests/payments/tests.py:86", "test_total", "")


@pytest.mark.parametrize("path", ["/etc/test_passwords.py", "../test_escape.py", "tests/.hidden/test_a.py",
                                  "lib/utils.py", "tests/test_a.py;cat", "tests/test a.py"])
def test_paths_and_untrusted_output_are_never_copied_into_control_text(path):
    s = edited()
    check(s, output(["pytest", "-k", "SECRET", "tests/test_a.py[SECRET]"], 1,
                    f"{path}:45: AssertionError\nFAILED {path}::test_bad[SECRET]\n1 failed"))
    msg = feedback(s)
    assert path not in msg and "SECRET" not in msg and "45" not in msg


def test_parameter_ids_flags_and_cwd_are_still_distinct_despite_safe_display():
    command = ["pytest", "-k", "private", "test_a.py::test_cap[x]"]
    targets = {classify(output(argv, 1, FAILURE)).target
               for argv in (command, command[:-1] + ["test_a.py::test_cap[y]"],
                            ["pytest", "-k", "different", command[-1]])}
    response = output(command, 1, FAILURE)
    response["result"]["cwd"] = "nested"
    targets.add(classify(response).target)
    assert len(targets) == 4 and all(t.startswith("test_a.py::test_cap#") for t in targets)


def test_no_diagnostic_from_truncated_ambiguous_or_invalid_usage():
    assert classify(output(ARGV, 1, FAILURE, output_truncated=True)).case == ""
    multiple = classify(output(ARGV, 1, FAILURE + "FAILED test_a.py::test_other"))
    assert multiple.case == "test_cap" and multiple.location == multiple.detail == ""
    assert classify(output(ARGV, 4, "ERROR: file not found")).outcome == "unknown"


def test_rank_siblings_and_mirrors_before_unrelated_namesakes_across_modules():
    changes = {"lib/geometry/point.py": ["a", "b"], "src/store/pricing.py": ["c", "d"],
               "lib/geometry/tests/test_point.py": ["e", "f"]}
    paths = ["lib/axes/tests/test_point.py", "lib/geometry/tests/test_point.py", "tests/geometry/test_point.py",
             "tests/test_point.py", "tests/store/test_pricing.py", "tests/store/pricing_test.py",
             ".cogent/private/test_pricing.py", "../store/test_pricing.py"]
    ranked = rank_tests(changes, paths)
    assert ranked == rank_tests(dict(reversed(list(changes.items()))), reversed(paths))
    assert ranked == ["tests/geometry/test_point.py", "tests/store/pricing_test.py", "tests/store/test_pricing.py"]
    assert not rank_tests({"app/db/fields/__init__.py": ["x", "y"]}, ["tests/gis_tests/test_fields.py"])


def test_offer_native_runner_only_for_a_workspace_with_an_unchanged_entry():
    s = edited()
    reconcile(s, {"baseline": "base", "changed": s.changed, "django_runner": True,
                  "candidates": ["tests/test_a.py"]})
    assert "python tests/runtests.py test_a --parallel=1" in feedback(s)


def test_do_not_lose_an_unconfirmed_pass_or_retry_a_blocked_test_after_a_fallback():
    for truncated, reason in ((False, "unconfirmed_source"), (True, "fallback_checked")):
        s = edited()
        check(s, output(["pytest", "test_a.py"], output_truncated=truncated))
        check(s, output(["python", "-c", "assert True"]))
        assert decide(s, now=1).reason == reason
        assert summarize(s)["verdict"] == "limited"


def test_choose_untried_module_when_a_trace_can_improve_partial_coverage():
    s = edited()
    s.policy = replace(s.policy, trace_image="sha256:" + "f"*64)
    apply_change(s, {"delta": {"b.py": ["base", "v1"]}})
    s.candidates = ["test_a.py", "test_b.py"]
    check(s, output())
    d = decide(s, now=1)
    assert (d.action, d.target) == ("request_check", "test_b.py")
    check(s, output(["pytest", "test_b.py"]))
    assert decide(s, now=1).reason == "unconfirmed_source"


def test_current_actionable_failure_before_old_recheck_and_new_case_before_repeat():
    s = edited()
    check(s, FAIL)
    apply_change(s, {"delta": {"a.py": ["v1", "v2"]}})
    check(s, output(["pytest", "test_b.py"], 1, "1 failed"))
    d = decide(s, now=1)
    assert d.action == "request_repair" and d.target.startswith("test_b.py#")
    check(s, output(ARGV, 1, FAILURE.replace("test_cap", "test_total")))
    assert not s.repeated_failure
    apply_change(s, {"delta": {"a.py": ["v2", "v3"]}})
    check(s, output(["pytest", "test_b.py"], 1, "1 failed"))
    assert decide(s, now=1).reason == "no_progress"


def test_skip_modified_or_removed_temporary_test_without_discarding_failure():
    s = edited()
    apply_change(s, {"delta": {"test_a.py": [None, "temp"]}})
    check(s, FAIL)
    for _ in range(2):
        assert decide(s, now=1).reason == "modified_test"
        assert summarize(s)["verdict"] == "failed"
        apply_change(s, {"delta": {"test_a.py": ["temp", None]}})


def test_no_repair_without_budget_for_an_edit_retest_and_summary():
    s = edited()
    check(s, FAIL)
    s.extra_requests = 4
    assert decide(s, now=1).reason == "budget"
    s.extra_requests = 0
    s.reserved_calls = [str(n) for n in range(9)]
    assert decide(s, now=1).reason == "budget"


def test_proactive_repair_and_unrelated_edits_do_not_count_as_intervention_repairs():
    s = edited()
    check(s, FAIL)
    apply_change(s, {"delta": {"a.py": ["v1", "v2"]}})
    check(s, output())
    summary = build_summary(s, "completed")
    assert summary["repaired"] and summary["repaired_after_intervention"] is None
    apply_change(s, {"delta": {"b.py": ["old", "new"]}})
    feedback(s)
    apply_change(s, {"delta": {"notes.md": ["old", "new"]}})
    assert not s.source_changed_after_intervention
    apply_change(s, {"delta": {"b.py": ["new", "newer"]}})
    check(s, output())
    summary = build_summary(s, "completed")
    assert summary["source_changed_after_intervention"] and not summary["repaired_after_intervention"]


def test_old_checkpoint_matches_the_original_command_and_leaves_attribution_unknown():
    s = edited()
    check(s, FAIL)
    raw = s.to_dict()
    target = raw["required"][0]
    old = "first_flag#" + target.split("#")[1]
    raw.update(required=[old], open_failures={old: 1}, failure_key=old, failure_revision=1,
               interventions=["1:request_repair:" + old])
    for key in ("failure_hints", "attempted_targets", "first_intervention_revision", "source_revisions"):
        raw.pop(key)
    s = VerificationState.restore(raw)
    apply_change(s, {"delta": {"a.py": ["v1", "v2"]}})
    check(s, output())
    summary = build_summary(s, "completed")
    assert summary["verdict"] == "passed" and summary["repaired_after_intervention"] is None


def test_unittest_loader_failed_test_is_collection_error_not_test_failure():
    cmd = ["python", "tests/runtests.py", "admin_views.tests.MissingTests", "--verbosity=1"]
    stderr = (
        "ERROR: MissingTests (unittest.loader._FailedTest)\n"
        "AttributeError: module 'admin_views.tests' has no attribute 'MissingTests'\n"
        "Ran 1 test in 0.000s\n\nFAILED (errors=1)\n"
    )
    result = classify(output(cmd, 1, stderr))
    assert result.outcome == "collection_error"
    s = edited()
    check(s, output(cmd, 1, stderr))
    assert not s.open_failures
    assert decide(s, now=1).action == "request_alternative"


def test_non_production_edits_disable_trace_driven_check_after_passing_test():
    s = edited()
    s.policy = replace(s.policy, trace_image="sha256:" + "f" * 64, probes=())
    apply_change(s, {"delta": {"docs/notes.txt": [None, "updated"]}})
    s.candidates = ["test_a.py"]
    check(s, output(["pytest", "test_other.py"]))
    decision = decide(s, now=1)
    assert (decision.action, decision.reason) == ("stop_with_limit", "unconfirmed_source")
