"""Crash and control boundaries for the opt-in post-edit loop."""
import json

import pytest

from ai_agent_platform.cogent.runtime import CogentRuntime
from ai_agent_platform.cogent.tool_transcript import ordered_tool_messages
from ai_agent_platform.cogent.tools import CogentToolAdapter
from ai_agent_platform.cogent.verification.models import Policy
from ai_agent_platform.integrations.execution_workspace import ExecutionWorkspaceRuntime
from ai_agent_platform.integrations.permissions import PermissionResolver
from ai_agent_platform.integrations.tool_pool import ToolPoolBuilder
from ai_agent_platform.integrations.tools import ToolCall, ToolRegistry
from ai_agent_platform.local_state import LocalStateDatabase
from ai_agent_platform.repositories.sqlite import SQLiteAgentRunRepository
from ai_agent_platform.tools.sandbox import register_sandbox_tools
from test_cogent_runtime import ScriptedClient, SimulatedCrash, execute, response, start

WRITE = ToolCall("WriteFile", {"file_path": "a.py", "content": "a = 1\n"}, "write")
CHECK = ToolCall("Bash", {"command": "python3 -m unittest"}, "check")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    workspaces = ExecutionWorkspaceRuntime(runtime_parent=tmp_path / "copies")
    registry = ToolRegistry(PermissionResolver())
    register_sandbox_tools(registry, workspace_parent=str(tmp_path / "copies"),
                           execution_workspace_runtime=workspaces)

    def new(client, **limits):
        return CogentRuntime(
            llm_client=client, tool_registry=registry, tool_pool_builder=ToolPoolBuilder(registry),
            run_store=SQLiteAgentRunRepository(database=LocalStateDatabase(str(tmp_path / "runs.db"))),
            execution_workspace_runtime=workspaces,
            post_edit_policy=Policy(mode="enforce", allow_execution=True, **limits),
        )

    return repo, new


def waiting(rig, *steps, **limits):
    root, new = rig
    client = ScriptedClient(response("", WRITE), response("Draft."), *steps)
    runtime = new(client, **limits)
    record = start(runtime, root)
    result = execute(runtime, root, record)
    assert result.status == "waiting_approval"
    return runtime, record.run_id, client


def test_failure_after_feedback_keeps_intervention_and_emits_summary_once(rig):
    runtime, run_id, _ = waiting(rig, response("", CHECK))
    assert runtime.resume(run_id=run_id, approved=True).status == "waiting_approval"
    failed = runtime.mark_run_failed(run_id=run_id, error="provider unavailable")
    summary = failed.result.completion_contract["verification"]
    assert summary["interventions"] == 1
    assert summary["run_status"] == "failed"
    assert (summary["verdict"], summary["reason"]) == ("unverified", "incomplete_run")
    runtime.mark_run_failed(run_id=run_id, error="again")
    assert [e.output for e in runtime.list_events(run_id) if e.type == "verification_summary"] == [summary]


@pytest.mark.parametrize("boundary", ["durable_result", "verification_feedback", "after_reset"])
def test_sqlite_restart_reuses_write_and_feedback_once(rig, monkeypatch, boundary):
    root, restart = rig
    runtime, run_id, client = waiting(rig, response("Final."))
    original = runtime._persist
    original_event = runtime._verification_event
    original_execute = CogentToolAdapter.execute
    executions = []

    def count(self, prepared, context):
        executions.append(prepared.visible_call.call_id)
        return original_execute(self, prepared, context)

    def persist(record, state, **kw):
        if boundary == "durable_result" and kw["boundary"] == "tool_result:write":
            raise SimulatedCrash()
        stored = original(record, state, **kw)
        if boundary == kw["boundary"]:
            raise SimulatedCrash()
        return stored

    def event(record, kind, key, payload):
        if boundary == "after_reset" and kind == "decision":
            raise SimulatedCrash()
        original_event(record, kind, key, payload)

    monkeypatch.setattr(CogentToolAdapter, "execute", count)
    monkeypatch.setattr(runtime, "_persist", persist)
    monkeypatch.setattr(runtime, "_verification_event", event)
    with pytest.raises(SimulatedCrash):
        runtime.resume(run_id=run_id, approved=True)
    runtime = restart(client, max_tools=1)
    result = runtime.recover(run_id)
    assert result.answer == "Final." and result.status == "completed"
    assert executions == ["write"] and not (root / "a.py").exists()
    state = runtime.get_run(run_id).runtime_state
    assert state["verification"]["revision"] == 1
    assert state["verification"]["policy"]["max_tools"] == 10
    assert len(state["verification"]["interventions"]) == 1
    assert len([m for m in state["messages"] if m.get("cogent_verification_feedback")]) == 1
    assert len([e for e in runtime.list_events(run_id)
                if e.type == "answer_reset" and e.output["reason"] == "verification"]) == 1
    assert len(client.requests) == 3
    assert "_cogent_verification" not in json.dumps(client.requests)
    ordered_tool_messages(state["messages"])


def test_unknown_write_outcome_blocks_instead_of_retry(rig, monkeypatch):
    runtime, run_id, client = waiting(rig)
    execute_one = CogentToolAdapter.execute

    def crash_after_effect(self, prepared, context):
        execute_one(self, prepared, context)
        raise SimulatedCrash()

    monkeypatch.setattr(CogentToolAdapter, "execute", crash_after_effect)
    with pytest.raises(SimulatedCrash):
        runtime.resume(run_id=run_id, approved=True)
    result = rig[1](client).recover(run_id)
    assert result.status == "blocked" and result.terminal_reason == "tool_execution_uncertain"


def test_second_approval_rejected(rig):
    runtime, run_id, client = waiting(rig, response("", CHECK))
    result = runtime.resume(run_id=run_id, approved=True)
    assert result.status == "waiting_approval"
    assert result.pending_approval["approval_required_tools"][0]["call_id"] == "check"
    result = runtime.resume(run_id=run_id, approved=False)
    assert result.status == "blocked" and result.terminal_reason == "permission_rejected"
    assert len(client.requests) == 3
    assert not any(e.type == "tool_started" and e.output["call_id"] == "check" for e in runtime.list_events(run_id))


def test_budget_rejects_entire_batch_without_approval(rig):
    second = ToolCall("WriteFile", {"file_path": "b.py", "content": "b = 2"}, "edit")
    runtime, run_id, client = waiting(rig, response("", CHECK, second), response("Stopped."), max_tools=1)
    result = runtime.resume(run_id=run_id, approved=True)
    assert result.answer == "Stopped."
    assert [item.get("error_code") for item in result.tool_results[1:]] == ["verification_budget_exhausted"] * 2
    assert [e.output["call_id"] for e in runtime.list_events(run_id) if e.type == "tool_started"] == ["write"]
    ordered_tool_messages(runtime.get_run(run_id).runtime_state["messages"])


def test_last_summary_request_rejects_more_tools(rig):
    first = response("", CHECK, ToolCall("Bash", {"command": "python3 --version"}, "other"))
    last = response("", ToolCall("Bash", {"command": "python3 -m unittest"}, "another"))
    runtime, run_id, client = waiting(rig, first, last, max_requests=2, max_tools=1)
    result = runtime.resume(run_id=run_id, approved=True)
    assert result.status == "partial" and result.terminal_reason == "verification_budget_exhausted"
    assert len(client.requests) == 4
    assert all(not item["ok"] for item in result.tool_results[1:])


def test_deadline_while_waiting_prevents_launch(rig, monkeypatch):
    runtime, run_id, client = waiting(rig, response("", CHECK))
    result = runtime.resume(run_id=run_id, approved=True)
    assert result.status == "waiting_approval"
    deadline = runtime.get_run(run_id).runtime_state["verification"]["deadline"]
    monkeypatch.setattr("ai_agent_platform.cogent.runtime.time", lambda: deadline + 1)
    result = runtime.resume(run_id=run_id, approved=True)
    assert result.status == "partial" and result.terminal_reason == "verification_budget_exhausted"
    assert len(client.requests) == 3
    assert [e.output["call_id"] for e in runtime.list_events(run_id) if e.type == "tool_started"] == ["write"]
    assert result.tool_results[-1]["error_code"] == "verification_budget_exhausted"


def test_no_changes_do_not_trigger_and_no_state_inheritance(rig):
    repo, new = rig
    client = ScriptedClient(response("Explanation only."))
    runtime = new(client)
    record = start(runtime, repo)
    result = execute(runtime, repo, record)
    assert result.answer == "Explanation only."
    assert len(client.requests) == 1
    assert next(e.output["verdict"] for e in runtime.list_events(record.run_id)
                if e.type == "verification_summary") == "not_applicable"
    next_run = start(runtime, repo)
    assert next_run.runtime_state["verification"]["last_decision"] == {}


@pytest.mark.parametrize("action", ["cancel", "steer", "pause"])
def test_control_before_feedback_takes_priority(rig, monkeypatch, action):
    runtime, run_id, client = waiting(rig, response("User instruction handled."))
    persist = runtime._persist
    armed = True

    def race(record, state, **kwargs):
        nonlocal armed
        if kwargs["boundary"] == "verification_feedback" and armed:
            armed = False
            runtime.request_control(run_id=run_id, action=action, message="Stop testing.")
        return persist(record, state, **kwargs)

    monkeypatch.setattr(runtime, "_persist", race)
    result = runtime.resume(run_id=run_id, approved=True)
    assert result.status == {"cancel": "cancelled", "steer": "completed", "pause": "paused"}[action]
    assert not runtime.get_run(run_id).runtime_state["verification"]["interventions"]
    if action == "steer":
        assert client.requests[-1][-1]["content"] == "Stop testing."
        assert result.answer == "User instruction handled."
