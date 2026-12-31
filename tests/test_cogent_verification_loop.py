"""Fake decisions, real tool approvals, temporary Git repo, Python and independent verifier."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_agent_platform.cogent.verification.models import Policy, SourceProbe
from ai_agent_platform.core import Settings
from ai_agent_platform.evaluation import offline_model
from ai_agent_platform.evaluation.swebench import load_swebench_instances
from ai_agent_platform.evaluation.swebench_runner import run_swebench_evaluation
from ai_agent_platform.integrations.llm import LLMToolDecision, LLMUsage
from ai_agent_platform.integrations.tools import ToolCall
from ai_agent_platform.main import create_app


SOURCE = "mini_calc/pricing.py"
PROBE = """from pathlib import Path
import unittest
from mini_calc import pricing

class Pricing(unittest.TestCase):
    def test_cap(self):
        self.assertEqual(Path(pricing.__file__).resolve(), Path(__file__).resolve().parent / "mini_calc/pricing.py")
        self.assertEqual(pricing.apply_discount(10, 150), 0)
"""
COMMAND = "python3 -m unittest test_probe.Pricing.test_cap"
PIN = SourceProbe(tuple(COMMAND.split()), "test_probe.py", sha256(PROBE.encode()).hexdigest(), SOURCE)
ORIGINAL = "    return round(amount * (1.0 - percent / 100.0), 2)"
BROKEN = """    if amount < 0 or percent < 0:
        raise ValueError("negative input")
""" + ORIGINAL
FIXED = BROKEN.replace("percent / 100.0", "min(percent, 100) / 100.0")


def run_case(tmp_path, monkeypatch, *, mode="enforce", probes=(PIN,), proactive=False,
             quit_after_failure=False, **limits):
    sample = Path(__file__).resolve().parents[1] / "evals/swebench/sample_instances.json"
    calc = load_swebench_instances(sample)[0]
    calc = replace(calc, base_files={**calc.base_files, "test_probe.py": PROBE})
    requests = []

    def fake_decide(messages, tools, *, model, on_delta=None):
        requests.append(messages)
        last = messages[-1]
        calls, text = [], ""
        if len(requests) == 1:
            calls.append(ToolCall("ReadFile", {"file_path": SOURCE}, "read", "fake"))
        elif last.get("call_id") == "read":
            calls.append(ToolCall("EditFile", {"file_path": SOURCE, "old_string": ORIGINAL,
                                               "new_string": FIXED if proactive else BROKEN}, "edit1", "fake"))
        elif last.get("call_id") == "edit1":
            if proactive:
                calls.append(ToolCall("Bash", {"command": COMMAND}, "test2", "fake"))
            else:
                text = "Premature answer."
        elif last.get("cogent_verification_feedback"):
            if "test_failed" in last["content"]:
                assert "test_failed" in last["content"] and "-5.0 != 0" in last["content"]
                assert "test_cap" in last["content"] and SOURCE in last["content"]
                assert "same cwd, targets and filters" in last["content"]
                calls.append(ToolCall("EditFile", {"file_path": SOURCE, "old_string": BROKEN,
                                                   "new_string": FIXED}, "edit2", "fake"))
            else:
                assert "Run a focused" in last["content"] and "tests/test_pricing.py" in last["content"]
                calls.append(ToolCall("Bash", {"command": COMMAND}, "test1", "fake"))
        elif last.get("call_id") == "test1":
            output = str(last["content"])
            assert "AssertionError" in output and "-5.0 != 0" in output, output
            if quit_after_failure:
                text = "Stopped after the failed check."
            else:
                calls.append(ToolCall("EditFile", {"file_path": SOURCE, "old_string": BROKEN,
                                                   "new_string": FIXED}, "edit2", "fake"))
        elif last.get("call_id") == "edit2":
            calls.append(ToolCall("Bash", {"command": COMMAND}, "test2", "fake"))
        elif last.get("call_id") == "test2":
            assert "Ran 1 test" in str(last["content"]) and "OK" in str(last["content"])
            text = "Fixed and retested."
        else:
            raise AssertionError(str(last)[:500])
        if text and on_delta:
            on_delta(text)
        return LLMToolDecision(text=text, tool_calls=calls, provider="fake", model=model,
                               usage=LLMUsage(input_tokens=100, output_tokens=15),
                               stop_reason="tool_use" if calls else "end_turn")

    monkeypatch.setattr(offline_model, "decide", fake_decide)
    monkeypatch.setenv("HOME", str(tmp_path))
    root, out = tmp_path / "workspaces", tmp_path / "out"
    root.mkdir()
    app = create_app(settings=Settings(
        llm_provider="fake", llm_model="demo-stream-model", embedding_provider="local",
        rag_vector_store="memory", workspace_allowed_roots=(str(tmp_path),),
        eval_workspace_root=str(root), sandbox_workspace_parent=str(tmp_path / "sandbox"),
        cogent_user_memory_root=str(tmp_path / ".cogent" / "memory"),
    ))
    with TestClient(app):
        runtime = app.state.runtime
        report = run_swebench_evaluation(
            post_edit_verification=Policy(mode=mode, allow_execution=True, probes=probes, **limits),
            instances=[calc], output_dir=out, query_service=runtime.query_service,
            session_service=runtime.session_service, workspace_service=runtime.workspace_service,
            memory_service=runtime.workspace_access_service, workspace_root=root, provider="fake",
            model="demo-stream-model", verifier_mode="local_pytest", case_timeout_seconds=480,
        )
    artifact = json.loads(next((out / "trials").glob("*.artifact.json")).read_text())
    assert artifact["execution_status"] == "completed", artifact["termination_reason"]
    return requests, artifact, report


@pytest.mark.parametrize("mode", ["off", "observe", "enforce"])
def test_post_edit_real_git_repository(tmp_path, monkeypatch, mode):
    requests, artifact, report = run_case(tmp_path, monkeypatch, mode=mode)
    events = artifact["events"]
    result = artifact["status_body"]["result"]
    feedback = [e for e in events if e["type"] == "answer_reset" and e["output"]["reason"] == "verification"]
    summaries = [e["output"] for e in events if e["type"] == "verification_summary"]
    assert "_cogent_verification" not in json.dumps(artifact)
    assert "test_probe.py" not in artifact["model_patch"]
    assert len({messages[0]["content"] for messages in requests}) == 1
    if mode != "enforce":
        assert len(requests) == 3 and not feedback
        assert result["answer"] == "Premature answer."
        assert report["outcome"]["resolved_rate"] == 0
        if mode == "observe":
            assert summaries[0]["decision"]["action"] == "request_check"
            assert summaries[0]["interventions"] == 0
        else:
            assert not summaries
        return
    assert len(feedback) == 1 and len(requests) == 7
    assert result["answer"] == "Fixed and retested."
    assert report["outcome"]["delivery_resolved_rate"] == 1
    assert report["outcome"]["fail_to_pass_pass_rate"] == 1
    assert report["outcome"]["pass_to_pass_preservation_rate"] == 1
    assert "min(percent, 100)" in artifact["model_patch"]
    observed = [e["output"] for e in events if e["type"] == "verification_observed"]
    assert [(e["revision"], e["exit_code"], e["outcome"]) for e in observed] == [
        (1, 1, "test_failed"), (2, 0, "passed")
    ]
    assert summaries[0]["verdict"] == "passed"
    assert artifact["patch_capture"] == "matched"
    assert summaries[0] == artifact["verification_v1"] == result["completion_contract"]["verification"]
    assert summaries[0]["extra_requests"] == 4 and summaries[0]["extra_tools"] == 3
    assert summaries[0]["strong_passes"] == 1 and summaries[0]["interventions"] == 1
    assert summaries[0]["first_intervention_revision"] == 1
    assert summaries[0]["source_changed_after_intervention"] is True
    assert summaries[0]["repaired_after_intervention"] is True
    metrics = report["verification_v1"]
    assert metrics["tracked_interventions"] == metrics["repairs_after_intervention"] == 1
    assert metrics["repair_after_intervention_rate"] == 1.0


@pytest.mark.parametrize("probes, verdict", [((PIN,), "passed"), ((), "limited")])
def test_proactive_check_needs_no_extra_requests(tmp_path, monkeypatch, probes, verdict):
    requests, artifact, report = run_case(tmp_path, monkeypatch, probes=probes, proactive=True)
    summary = next(e["output"] for e in artifact["events"] if e["type"] == "verification_summary")
    assert len(requests) == 4 and summary["extra_requests"] == summary["interventions"] == 0
    assert summary["source_changed_after_intervention"] is None
    assert report["verification_v1"]["repair_after_intervention_rate"] is None
    assert summary["verdict"] == verdict
    assert report["outcome"]["delivery_resolved_rate"] == 1


def test_second_intervention_uses_failure_from_real_process(tmp_path, monkeypatch):
    requests, artifact, report = run_case(tmp_path, monkeypatch, quit_after_failure=True)
    decisions = [e["output"]["action"] for e in artifact["events"] if e["type"] == "verification_decision"]
    assert decisions == ["request_check", "request_repair", "accept"]
    assert artifact["status_body"]["result"]["answer"] == "Fixed and retested."
    assert report["outcome"]["delivery_resolved_rate"] == 1 and len(requests) == 8
