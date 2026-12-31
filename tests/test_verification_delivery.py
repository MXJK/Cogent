"""End-to-end contract and reconnect checks with controlled process observations."""
from dataclasses import replace
from hashlib import sha256
import json

import pytest
from fastapi.testclient import TestClient

from ai_agent_platform.cogent.verification.contract import build_summary
from ai_agent_platform.cogent.verification.models import Policy, SourceProbe, VerificationState
from ai_agent_platform.core import Settings
from ai_agent_platform.core.config_resolver import ConfigResolver, ConfigSecurityError
from ai_agent_platform.integrations.sandbox import SandboxRuntime
from ai_agent_platform.integrations.tools import ToolCall
from test_cogent_api import app_for, finish, ready
from test_cogent_runtime import ScriptedClient, response


@pytest.mark.parametrize("mode,case,expected", [
    ("off", "inspection", "passed"),
    ("observe", "inspection", "passed"),
    ("enforce", "inspection", "unverified"),
    ("enforce", "static", "limited"),
    ("enforce", "failure", "failed"),
    ("enforce", "retested", "passed"),
    ("enforce", "drift", "unverified"),
])
def test_status_sse_and_change_set_share_terminal_capture(tmp_path, monkeypatch, mode, case, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "test_a.py").write_text("pass\n")
    (tmp_path / "a.py").write_text("x = 0\n")
    command = {"inspection": "git status", "static": "python3 -m py_compile a.py"}.get(
        case, "python3 -m unittest test_a"
    )
    probe = SourceProbe(tuple(command.split()), "test_a.py", sha256(b"pass\n").hexdigest(), "a.py")
    calls = []

    def run_command(self, **kwargs):
        calls.append(kwargs["command"])
        failure = case == "failure" or (case == "retested" and len(calls) == 1)
        return dict(command=command.split(), cwd=".", exit_code=int(failure),
                    stdout="FAIL: test_a\nAssertionError: 1 != 0" if failure else "Ran 1 test\nOK")

    monkeypatch.setattr(SandboxRuntime, "run_command", run_command)
    check = ToolCall("Bash", {"command": command}, "after")
    steps = [
        response("", ToolCall("WriteFile", {"file_path": "a.py", "content": "x = 1\n"}, "edit")),
        response("", check), response("Final answer."),
    ]
    if case == "retested":
        steps.insert(0, response("", replace(check, call_id="before")))
    app = app_for(tmp_path)
    with TestClient(app) as client:
        session = ready(client, tmp_path)
        runtime = app.state.query_service._runtime
        runtime._llm = ScriptedClient(*steps)
        runtime._post_edit_policy = Policy(mode=mode, allow_execution=False, probes=(probe,))
        if case == "drift":
            ws = runtime._execution_workspace_runtime
            export = ws.export_change_set

            def stale(context):
                snapshot = export(context)
                snapshot["post_write_file_hashes"]["a.py"] = "b" * 64
                return snapshot

            monkeypatch.setattr(ws, "export_change_set", stale)
        run_id = client.post("/api/v1/agent/runs", json={
            "conversation_id": session, "workspace_id": "workspace", "message": "Edit and check.",
        }).json()["run_id"]
        url = f"/api/v1/agent/runs/{run_id}"
        for _ in range(5):
            body = finish(client, run_id)
            if body["status"] != "waiting_approval":
                break
            client.post(url + "/resume", json={"approved": True}).raise_for_status()
        assert body["status"] == "completed", body.get("error")
        record = client.get(url + "/changes").json()
        assert record["status"] == "ready"
        assert record["validation_summary"]["command_count"] == len(calls) == (2 if case == "retested" else 1)
        assert record["validation_status"] == ("passed" if expected == "passed" else "changes_ready")
        assert record["validation_summary"]["passed"] is (expected == "passed")
        result = body["result"]
        assert result["answer"] == "Final answer."
        if mode != "enforce":
            assert "verification" not in record["validation_summary"]
        if mode == "off":
            assert not result["completion_contract"]
            return
        v = result["completion_contract"]["verification"]
        assert v["verdict"] == ("unverified" if mode == "observe" else expected)
        if case == "drift":
            assert v["reason"] == "stale_at_capture" and v["strong_passes"] == 0
        if mode == "enforce":
            assert v == record["validation_summary"]["verification"]
        assert app.state.query_service.get_result(run_id).output_dict()["completion_contract"]["verification"] == v
        events = client.get(url + "/events").json()["events"]
        [event] = [e for e in events if e["type"] == "verification_summary"]
        assert event["output"] == v
        stream = client.get(url + "/events/stream", headers={"Last-Event-ID": str(event["sequence"] - 1)})
        outputs = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        assert [e["output"] for e in outputs if e["type"] == "verification_summary"] == [v]
        assert "verification_summary" not in client.get(url + f"/events/stream?cursor={event['sequence']}").text


@pytest.mark.parametrize("status", ["partial", "blocked", "cancelled", "failed"])
def test_incomplete_run_cannot_claim_pass(status):
    state = VerificationState(Policy("enforce"), changed={"a.py": ["a", "b"]}, proofs={"test": ["a.py"]})
    summary = build_summary(state, status)
    assert (summary["verdict"], summary["reason"], summary["strong_passes"]) == ("unverified", "incomplete_run", 0)


def test_server_policy_is_opt_in_and_validated():
    assert Settings().cogent_post_edit_verification == "off"
    resolved = ConfigResolver(env={"COGENT_POST_EDIT_VERIFICATION": "observe"}).resolve_process()
    assert resolved.settings.cogent_post_edit_verification == "observe"
    with pytest.raises(ConfigSecurityError):
        ConfigResolver(env={}, project_config={"process_security": {"cogent_post_edit_verification": "enforce"}}).resolve()
    with pytest.raises(ValueError, match="cogent_post_edit_verification"):
        Settings(cogent_post_edit_verification="invalid")
