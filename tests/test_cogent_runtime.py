from dataclasses import replace
from pathlib import Path

import pytest

from ai_agent_platform.agents.coding.store import InMemoryAgentRunStore
from ai_agent_platform.cogent.permissions import DangerousCommandDetector, PathSandbox, PermissionChecker, PermissionMode, RuleEngine
from ai_agent_platform.cogent.permissions.dangerous import is_safe_command
from ai_agent_platform.cogent.permissions.rules import Rule
from ai_agent_platform.cogent.runtime import CogentRuntime
from ai_agent_platform.cogent.state import CogentState
from ai_agent_platform.cogent.tools import CogentToolAdapter
from ai_agent_platform.cogent.tools.base import Tool
from ai_agent_platform.integrations.llm import LLMProviderError, LLMToolDecision, LLMUsage
from ai_agent_platform.integrations.permissions import PermissionResolver
from ai_agent_platform.integrations.tool_pool import ToolPoolBuilder
from ai_agent_platform.integrations.tools import ToolCall, ToolRegistry


class SimulatedCrash(BaseException):
    pass


class ScriptedClient:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests = []
        self.request_kwargs = []

    def decide_tools(self, messages, tools, **kwargs):
        self.requests.append(messages)
        self.request_kwargs.append(dict(kwargs))
        step = self.steps.pop(0)
        if callable(step):
            return step(messages, tools, kwargs)
        if step.text:
            kwargs["on_delta"](step.text)
        return step


def response(text="", *calls, **kwargs):
    return LLMToolDecision(
        text=text, tool_calls=list(calls), provider="test", model="test-model",
        stop_reason=kwargs.pop("stop_reason", "tool_use" if calls else "end_turn"),
        **kwargs,
    )


def runtime_for(root, client, *, store=None, registry=None, approval_policy="on_request"):
    registry = registry or ToolRegistry(PermissionResolver())
    runtime = CogentRuntime(
        llm_client=client, run_store=store or InMemoryAgentRunStore(),
        tool_registry=registry, tool_pool_builder=ToolPoolBuilder(registry),
        approval_policy=approval_policy,
    )
    return runtime


def start(runtime, root, permission_mode="default"):
    record = runtime.create_queued_run(
        conversation_id="conversation-test", workspace_id="workspace-test", workspace_root=str(root)
    )
    if permission_mode != "default":
        state = CogentState.from_mapping(record.runtime_state)
        state.permission_mode = permission_mode
        record = replace(record, runtime_state=state.to_dict())
        runtime._run_store.save(record)
    return record


def execute(runtime, root, record):
    return runtime.run(
        run_id=record.run_id, conversation_id=record.conversation_id,
        workspace_id=record.workspace_id, workspace_root=str(root),
        user_input="Update the selected files and verify the result.", history=[],
        focus_files=[], actor_user_id="owner",
    )


def register_read(registry, calls):
    registry.register("repo.read_file", lambda **args: calls.append("read") or {"text": "source"})


def register_write(registry, handler):
    registry.register("sandbox.write_file", handler, permission_level="write_safe", requires_approval=True)


def register_command(registry, handler):
    registry.register("sandbox.run_command", handler, permission_level="write_safe", requires_approval=True)


def test_multi_round_pairing_raw_usage_and_immutable_snapshots(tmp_path):
    calls = []
    registry = ToolRegistry(PermissionResolver())
    register_read(registry, calls)
    usage = LLMUsage(input_tokens=100, output_tokens=40, thoughts_tokens=12,
                     cached_input_tokens=60, reported_total_tokens=140)
    client = ScriptedClient(
        response("Reading.", ToolCall("ReadFile", {"file_path": "a.py"}, "read-1"), usage=usage),
        response("Done.", usage=usage),
    )
    runtime = runtime_for(tmp_path, client, registry=registry)
    record = start(runtime, tmp_path)
    result = execute(runtime, tmp_path, record)
    assert result.status == "completed"
    assert result.answer == "Done."
    assert calls == ["read"]
    assert result.metrics.input_tokens == 200
    assert result.metrics.output_tokens == 80
    assert result.metrics.thoughts_tokens == 24
    assert result.metrics.total_tokens == 280
    assert result.metrics.cached_input_tokens == 120
    transcript = client.requests[-1]
    assert transcript[-2]["tool_calls"][0]["call_id"] == "read-1"
    assert transcript[-1]["role"] == "tool"
    assert transcript[-1]["call_id"] == "read-1"
    snapshots = runtime._run_store.list_runtime_snapshots(record.run_id)
    assert len(snapshots[0].state["messages"]) == 2
    assert len(snapshots[-1].state["messages"]) == 5


def test_tool_round_resets_provisional_answer_without_removing_transcript(tmp_path):
    calls = []
    registry = ToolRegistry(PermissionResolver())
    register_read(registry, calls)
    client = ScriptedClient(
        response(
            "I found the file; I will inspect it next.",
            ToolCall("ReadFile", {"file_path": "a.py"}, "read-1"),
        ),
        response("Final answer."),
    )
    runtime = runtime_for(tmp_path, client, registry=registry)
    record = start(runtime, tmp_path)

    result = execute(runtime, tmp_path, record)

    assert result.status == "completed"
    assert result.answer == "Final answer."
    assert calls == ["read"]
    events = runtime.list_events(record.run_id)
    event_types = [event.type for event in events]
    provisional_index = next(
        index
        for index, event in enumerate(events)
        if event.type == "answer_delta"
        and event.output.get("text") == "I found the file; I will inspect it next."
    )
    reset_index = event_types.index("answer_reset")
    tool_index = event_types.index("tool_started")
    assert provisional_index < reset_index < tool_index
    reset = events[reset_index]
    assert reset.output == {
        "reason": "tool_calls",
        "request_index": 1,
        "tool_call_count": 1,
    }
    visible_answer = ""
    for event in events:
        if event.type == "answer_reset":
            visible_answer = ""
        elif event.type == "answer_delta":
            visible_answer += str(event.output.get("text") or "")
    assert visible_answer == "Final answer."
    assert client.requests[1][-2]["content"] == "I found the file; I will inspect it next."
    assert client.requests[1][-2]["tool_calls"][0]["call_id"] == "read-1"


def test_new_run_in_same_conversation_keeps_canonical_tool_pairs(tmp_path):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_read(registry, effects)
    client = ScriptedClient(response('', ToolCall('ReadFile', {'file_path': 'a.py'}, 'read-1')),
                            response('First answer.'), response('Second answer.'))
    runtime = runtime_for(tmp_path, client, registry=registry)
    first = start(runtime, tmp_path)
    execute(runtime, tmp_path, first)
    second = start(runtime, tmp_path)
    execute(runtime, tmp_path, second)
    messages = client.requests[-1]
    assert any(item.get('tool_calls') for item in messages)
    assert any(item.get('role') == 'tool' and item.get('call_id') == 'read-1' for item in messages)
    assert effects == ['read']


@pytest.mark.parametrize('terminal_status', ['completed', 'partial', 'blocked', 'cancelled', 'failed'])
def test_new_run_inherits_history_from_every_terminal_status(tmp_path, terminal_status):
    runtime = runtime_for(tmp_path, ScriptedClient())
    prior = start(runtime, tmp_path)
    state = CogentState.from_mapping(prior.runtime_state)
    state.messages = [
        {'role': 'user', 'content': 'keep this request'},
        {'role': 'assistant', 'content': 'keep this answer'},
    ]
    runtime._run_store.save(replace(
        prior, status=terminal_status, next_nodes=[], runtime_state=state.to_dict()))

    following = start(runtime, tmp_path)
    restored = CogentState.from_mapping(following.runtime_state)
    assert restored.messages == state.messages
    assert restored.approvals == []
    assert restored.pending_calls == []


def test_cancel_waiting_approval_is_immediately_terminal_without_side_effects(tmp_path):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_write(registry, lambda **args: effects.append('write') or {})
    runtime = runtime_for(tmp_path, ScriptedClient(response('', ToolCall('WriteFile', {'file_path': 'a.py', 'content': 'x'}, 'write-1'))), registry=registry)
    record = start(runtime, tmp_path)
    assert execute(runtime, tmp_path, record).status == 'waiting_approval'
    assert runtime.request_control(run_id=record.run_id, action='cancel').status == 'cancelled'
    assert effects == []


def test_entire_batch_waits_before_any_read_or_write(tmp_path):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_read(registry, effects)
    register_write(registry, lambda **args: effects.append("write") or {})
    client = ScriptedClient(
        response("", ToolCall("ReadFile", {"file_path": "a.py"}, "read-1"),
                 ToolCall("WriteFile", {"file_path": "b.py", "content": "new"}, "write-1")),
        response("Done."),
    )
    runtime = runtime_for(tmp_path, client, registry=registry)
    record = start(runtime, tmp_path)
    assert execute(runtime, tmp_path, record).status == "waiting_approval"
    assert effects == []
    assert not any(event.type == "tool_started" for event in runtime.list_events(record.run_id))
    result = runtime.resume(run_id=record.run_id, approved=True, approved_by="owner")
    assert result.status == "completed"
    assert effects == ["read", "write"]
    state = runtime.get_run(record.run_id).runtime_state
    assert state["approvals"] == []
    assert len(state["consumed_approvals"]) == 1


def test_rejected_batch_has_no_side_effect(tmp_path):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_write(registry, lambda **args: effects.append("write") or {})
    runtime = runtime_for(tmp_path, ScriptedClient(response("", ToolCall(
        "WriteFile", {"file_path": "a.py", "content": "new"}, "write-1"
    ))), registry=registry)
    record = start(runtime, tmp_path)
    execute(runtime, tmp_path, record)
    assert runtime.resume(run_id=record.run_id, approved=False, approved_by="owner").status == "blocked"
    assert effects == []


def test_writes_persist_before_the_next_write_starts(tmp_path):
    store = InMemoryAgentRunStore()
    registry = ToolRegistry(PermissionResolver())
    effects = []
    record = None

    def write(**arguments):
        if effects:
            assert store.get_tool_execution(record.run_id, "write-1").status == "completed"
            assert "write-1" in store.get(record.run_id).runtime_state["completed_call_ids"]
        effects.append(arguments["path"])
        return {}

    register_write(registry, write)
    runtime = runtime_for(tmp_path, ScriptedClient(response("", *[
        ToolCall("WriteFile", {"file_path": f"{n}.py", "content": "new"}, f"write-{n}")
        for n in (1, 2)
    ]), response("Done.")), registry=registry, store=store)
    record = start(runtime, tmp_path)
    execute(runtime, tmp_path, record)
    assert runtime.resume(run_id=record.run_id, approved=True, approved_by="owner").status == "completed"
    assert effects == ["1.py", "2.py"]


def test_interrupted_stream_restarts_from_complete_messages_only(tmp_path):
    def crash(messages, tools, kwargs):
        kwargs["on_delta"]("unfinished fragment")
        raise SimulatedCrash()

    client = ScriptedClient(crash, response("Complete answer."))
    runtime = runtime_for(tmp_path, client)
    record = start(runtime, tmp_path)
    with pytest.raises(SimulatedCrash):
        execute(runtime, tmp_path, record)
    assert runtime.get_run(record.run_id).runtime_state["retry_on_resume"]
    result = runtime.recover(record.run_id)
    assert result.answer == "Complete answer."
    assert client.requests[0] == client.requests[1]
    assert "unfinished fragment" not in str(runtime.get_run(record.run_id).runtime_state)
    assert any(event.type == "retry" and event.output["discard_partial_answer"] for event in runtime.list_events(record.run_id))
    resets = [event for event in runtime.list_events(record.run_id) if event.type == "answer_reset"]
    assert len(resets) == 1
    assert resets[0].output == {
        "reason": "incomplete_model_response",
        "request_index": 1,
    }
    runtime._reset_answer_stream(
        record.run_id,
        reason="incomplete_model_response",
        request_index=1,
    )
    assert len([
        event
        for event in runtime.list_events(record.run_id)
        if event.type == "answer_reset"
    ]) == 1


def test_completed_model_response_survives_crash_without_new_request(tmp_path):
    class CrashStore(InMemoryAgentRunStore):
        armed = True

        def save_runtime_snapshot(self, snapshot):
            super().save_runtime_snapshot(snapshot)
            if self.armed and snapshot.boundary == "model_response":
                self.armed = False
                raise SimulatedCrash()

    client = ScriptedClient(response("Durable answer."))
    runtime = runtime_for(tmp_path, client, store=CrashStore())
    record = start(runtime, tmp_path)
    with pytest.raises(SimulatedCrash):
        execute(runtime, tmp_path, record)
    assert runtime.recover(record.run_id).answer == "Durable answer."
    assert len(client.requests) == 1


def test_uncertain_write_is_not_replayed_after_restart(tmp_path, monkeypatch):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_write(registry, lambda **args: effects.append("write") or {})
    client = ScriptedClient(response("", ToolCall("WriteFile", {"file_path": "a.py", "content": "new"}, "write-1")))
    runtime = runtime_for(tmp_path, client, registry=registry)
    record = start(runtime, tmp_path)
    execute(runtime, tmp_path, record)
    original = CogentToolAdapter.execute

    def crash(self, item, context):
        original(self, item, context)
        raise SimulatedCrash()

    monkeypatch.setattr(CogentToolAdapter, "execute", crash)
    with pytest.raises(SimulatedCrash):
        runtime.resume(run_id=record.run_id, approved=True, approved_by="owner")
    monkeypatch.setattr(CogentToolAdapter, "execute", original)
    restarted = runtime_for(tmp_path, client, store=runtime._run_store, registry=registry)
    result = restarted.recover(record.run_id)
    assert result.status == "blocked"
    assert result.terminal_reason == "tool_execution_uncertain"
    assert effects == ["write"]


def test_output_recovery_preserves_answer_fragments(tmp_path):
    client = ScriptedClient(response("Part one.", stop_reason="max_tokens"), response("Part two."))
    runtime = runtime_for(tmp_path, client)
    result = execute(runtime, tmp_path, start(runtime, tmp_path))
    assert result.answer == "Part one.\nPart two."


@pytest.mark.parametrize(
    "error_code",
    ["tool_output_truncated", "tool_arguments_truncated"],
)
def test_truncated_tool_turn_uses_persisted_64k_recovery(tmp_path, error_code):
    usage = LLMUsage(
        input_tokens=41_654,
        output_tokens=4_096,
        thoughts_tokens=4_096,
        reported_total_tokens=45_750,
    )

    def truncated(messages, tools, kwargs):
        raise LLMProviderError(
            "model tool turn reached its output limit (finish_reason=length)",
            retryable=True,
            code=error_code,
            finish_reason="length",
            usage=usage,
        )

    client = ScriptedClient(truncated, response("Recovered."))
    runtime = runtime_for(tmp_path, client)
    record = start(runtime, tmp_path)
    result = execute(runtime, tmp_path, record)

    assert result.status == "completed"
    assert result.answer == "Recovered."
    assert client.request_kwargs[0]["max_output_tokens"] is None
    assert client.request_kwargs[1]["max_output_tokens"] == 64_000
    assert "exactly one tool call" in client.requests[1][-1]["content"]
    retries = [event for event in runtime.list_events(record.run_id) if event.type == "retry"]
    assert retries[-1].output == {
        "attempt": 1,
        "maximum": 4,
        "recoveries_after_escalation": 3,
        "finish_reason": "length",
        "next_max_output_tokens": 64_000,
    }
    restored = runtime.get_run(record.run_id)
    assert restored.runtime_state["recovery_count"] == 1
    assert restored.runtime_state["usage"]["output_tokens"] == 4_096


def test_truncated_tool_turn_exhaustion_returns_partial(tmp_path):
    def truncated(messages, tools, kwargs):
        raise LLMProviderError(
            "tool output exhausted",
            retryable=True,
            code="tool_output_truncated",
            finish_reason="length",
            usage=LLMUsage(input_tokens=10, output_tokens=8_192),
        )

    client = ScriptedClient(*([truncated] * 5))
    runtime = runtime_for(tmp_path, client)
    record = start(runtime, tmp_path)
    result = execute(runtime, tmp_path, record)

    assert result.status == "partial"
    assert result.terminal_reason == "output_limit_exhausted"
    assert len(client.requests) == 5
    assert client.request_kwargs[0]["max_output_tokens"] is None
    assert all(
        item["max_output_tokens"] == 64_000
        for item in client.request_kwargs[1:]
    )
    restored = runtime.get_run(record.run_id)
    assert restored.runtime_state["recovery_count"] == 4


def test_private_reasoning_is_never_emitted(tmp_path):
    runtime = runtime_for(tmp_path, ScriptedClient(replace(response("Done.", provider_items=[
        {"type": "thinking", "thinking": "private-analysis", "signature": "private-signature"},
        {"type": "reasoning", "encrypted_content": "private-cipher", "summary": [{"type": "summary_text", "text": "Visible summary."}]},
    ]), provider="openai")))
    record = start(runtime, tmp_path)
    execute(runtime, tmp_path, record)
    emitted = str(runtime.list_events(record.run_id))
    assert "Visible summary." in emitted
    assert "private-analysis" not in emitted
    assert "private-signature" not in emitted
    assert "private-cipher" not in emitted


def checker(root, mode=PermissionMode.DEFAULT, rules=()):
    engine = RuleEngine()
    engine.snapshot = lambda: list(rules)
    return PermissionChecker(DangerousCommandDetector(), PathSandbox(str(root)), engine, mode=mode)


@pytest.mark.parametrize(
    ("mode", "category", "effect"),
    [
        (PermissionMode.DEFAULT, "read", "allow"),
        (PermissionMode.DEFAULT, "write", "ask"),
        (PermissionMode.DEFAULT, "command", "ask"),
        (PermissionMode.ACCEPT_EDITS, "read", "allow"),
        (PermissionMode.ACCEPT_EDITS, "write", "allow"),
        (PermissionMode.ACCEPT_EDITS, "command", "ask"),
        (PermissionMode.PLAN, "read", "allow"),
        (PermissionMode.PLAN, "write", "ask"),
        (PermissionMode.PLAN, "command", "ask"),
        (PermissionMode.BYPASS, "read", "allow"),
        (PermissionMode.BYPASS, "write", "allow"),
        (PermissionMode.BYPASS, "command", "allow"),
    ],
)
def test_permission_mode_matrix_matches_reference(mode, category, effect):
    from ai_agent_platform.cogent.permissions import mode_decide

    assert mode_decide(mode, category) == effect


@pytest.mark.parametrize(
    ("mode", "tool_name", "arguments", "expected_status", "expected_effect"),
    [
        ("default", "WriteFile", {"file_path": "a.py", "content": "x"}, "waiting_approval", []),
        ("acceptEdits", "WriteFile", {"file_path": "a.py", "content": "x"}, "completed", ["write"]),
        ("acceptEdits", "Bash", {"command": "python -V"}, "waiting_approval", []),
        ("plan", "WriteFile", {"file_path": "a.py", "content": "x"}, "waiting_approval", []),
        ("plan", "WriteFile", {"file_path": ".cogent/plans/conversation-test.md", "content": "plan"}, "completed", ["write"]),
        ("plan", "Bash", {"command": "python -V"}, "waiting_approval", []),
        ("bypassPermissions", "WriteFile", {"file_path": "a.py", "content": "x"}, "completed", ["write"]),
        ("bypassPermissions", "Bash", {"command": "python -V"}, "completed", ["command"]),
    ],
)
def test_permission_modes_control_end_to_end_execution(
    tmp_path, mode, tool_name, arguments, expected_status, expected_effect
):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_write(registry, lambda **kwargs: effects.append("write") or {})
    register_command(registry, lambda **kwargs: effects.append("command") or {})
    runtime = runtime_for(
        tmp_path,
        ScriptedClient(
            response("", ToolCall(tool_name, arguments, "call-1")),
            response("Done."),
        ),
        registry=registry,
    )

    result = execute(runtime, tmp_path, start(runtime, tmp_path, mode))

    assert result.status == expected_status
    assert effects == expected_effect


@pytest.mark.parametrize(
    ("approval_policy", "expected_status"),
    [("always", "waiting_approval"), ("never", "completed")],
)
def test_permission_modes_do_not_weaken_strict_central_policy(
    tmp_path, approval_policy, expected_status
):
    effects = []
    registry = ToolRegistry(PermissionResolver())
    register_write(registry, lambda **kwargs: effects.append("write") or {})
    runtime = runtime_for(
        tmp_path,
        ScriptedClient(
            response("", ToolCall("WriteFile", {"file_path": "a.py", "content": "x"}, "write-1")),
            response("Done."),
        ),
        registry=registry,
        approval_policy=approval_policy,
    )

    result = execute(
        runtime,
        tmp_path,
        start(runtime, tmp_path, "bypassPermissions"),
    )

    assert result.status == expected_status
    assert effects == []
    if approval_policy == "never":
        assert result.tool_results[0]["error_code"] == "permission_denied"


def test_plan_mode_prompt_enforces_plan_first_workflow(tmp_path):
    client = ScriptedClient(response("Plan ready."))
    runtime = runtime_for(tmp_path, client)

    result = execute(runtime, tmp_path, start(runtime, tmp_path, "plan"))

    assert result.status == "completed"
    system_prompt = client.requests[0][0]["content"]
    assert "Plan mode is active" in system_prompt
    assert ".cogent/plans/conversation-test.md" in system_prompt
    assert "call ExitPlanMode" in system_prompt


@pytest.mark.parametrize("command", ["sed -i x a.py", "find . -exec touch x ;", "npx evil", "git diff --output=x", "pwd\ntouch x", "xargs sh", "tee x"])
def test_mutating_commands_are_not_in_read_only_allowlist(command):
    assert not is_safe_command(command)


def test_deny_rule_precedes_safe_command(tmp_path):
    permission = checker(tmp_path, rules=[Rule("Bash", "pwd", "deny")])
    assert permission.check(Tool("Bash", "command"), {"command": "pwd"}).effect == "deny"


def test_plan_automatically_allows_only_the_exact_plan_path(tmp_path):
    permission = checker(tmp_path, PermissionMode.PLAN, [Rule("WriteFile", "*", "allow")])
    permission.plan_file_path = str(tmp_path / ".cogent/plans/current.md")
    assert permission.check(Tool("WriteFile", "write"), {"file_path": ".cogent/plans/current.md"}).effect == "allow"
    permission = checker(tmp_path, PermissionMode.PLAN)
    permission.plan_file_path = str(tmp_path / ".cogent/plans/current.md")
    for path in ("current.md", ".cogent/plans/other.md", "nested/.cogent/plans/current.md"):
        assert permission.check(Tool("WriteFile", "write"), {"file_path": path}).effect == "ask"
    assert permission.check(Tool("WriteFile", "write"), {"file_path": "../current.md"}).effect == "deny"
    assert permission.check(Tool("Bash", "command"), {"command": "python -V"}).effect == "ask"
    assert permission.check(Tool("Bash", "command"), {"command": "pwd"}).effect == "allow"


def test_bypass_does_not_override_protected_paths_or_workspace_boundary(tmp_path):
    permission = checker(tmp_path, PermissionMode.BYPASS)
    assert permission.check(Tool("WriteFile", "write"), {"file_path": ".cogent/permissions.yaml"}).effect == "deny"
    assert permission.check(Tool("WriteFile", "write"), {"file_path": "../outside"}).effect == "deny"
    assert permission.check(Tool("Bash", "command"), {"command": "touch a.py"}).effect == "allow"


def test_mcp_permissions_match_identity_not_filesystem_path(tmp_path):
    permission = checker(tmp_path, rules=[Rule("mcp_call", "notes__write", "deny")])
    assert permission.check(Tool("mcp_call", "write"), {"server": "notes", "tool": "write", "arguments": {}}).effect == "deny"
    assert permission.check(Tool("mcp_call", "read"), {"server": "notes", "tool": "read", "arguments": {}}).effect == "allow"


def test_system_prompt_and_path_sandbox_align_on_execution_root_and_normalize_in_workspace_paths(tmp_path):
    import json
    import sys

    from ai_agent_platform.domain.run_context import (
        ExecutionWorkspaceContext,
        GitContext,
        GitDirtySummary,
        IdentityContext,
        InstructionContext,
        ModelSelectionSnapshot,
        ProjectContext,
        RunContextSnapshot,
        RunMetadata,
        SessionContext,
        ToolSelectionContext,
    )
    from ai_agent_platform.integrations.execution_workspace import ExecutionWorkspaceRuntime
    from ai_agent_platform.tools.repository import register_repository_tools
    from ai_agent_platform.tools.sandbox import register_sandbox_tools

    source_root = tmp_path / "source_repo"
    source_root.mkdir()
    (source_root / "src").mkdir()
    (source_root / "src" / "app.py").write_text("def greet():\n    return 'old'\n", encoding="utf-8")
    (source_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("do-not-read\n", encoding="utf-8")

    sandbox_parent = tmp_path / "sandbox_parent"
    exec_runtime = ExecutionWorkspaceRuntime(runtime_parent=sandbox_parent)
    registry = ToolRegistry(PermissionResolver())
    register_repository_tools(registry)
    register_sandbox_tools(
        registry,
        mode="local",
        workspace_parent=str(sandbox_parent),
        execution_workspace_runtime=exec_runtime,
    )

    store = InMemoryAgentRunStore()
    captured_prompt: list[str] = []

    def step_one(messages, tools, kwargs):
        captured_prompt.append(messages[0]["content"])
        env_block = messages[0]["content"].split("# Environment\n", 1)[1].split("\n\n# Tools", 1)[0]
        env_data = json.loads(env_block)
        ws = env_data["workspace"]
        return response(
            "",
            ToolCall("ReadFile", {"file_path": f"{ws}/src/app.py"}, "c_read_exec"),
            ToolCall("Glob", {"path": ws, "pattern": "**/*.py"}, "c_glob_exec"),
            ToolCall("Grep", {"path": ws, "pattern": "def greet", "include": "*.py"}, "c_grep_exec"),
            ToolCall("ReadFile", {"file_path": str(outside_file)}, "c_read_outside"),
            ToolCall("EditFile", {"file_path": f"{ws}/.cogent/permissions.yaml", "old_string": "a", "new_string": "b"}, "c_edit_protected"),
            ToolCall("ReadFile", {"file_path": f"{ws}/.env"}, "c_read_env"),
        )

    def step_two(messages, tools, kwargs):
        import shlex

        env_block = messages[0]["content"].split("# Environment\n", 1)[1].split("\n\n# Tools", 1)[0]
        ws = json.loads(env_block)["workspace"]
        return response(
            "",
            ToolCall("EditFile", {"file_path": f"{ws}/src/app.py", "old_string": "old", "new_string": "new"}, "c_edit_exec"),
            ToolCall("WriteFile", {"file_path": f"{source_root}/notes.txt", "content": "ok\n"}, "c_write_source_alias"),
            ToolCall("Bash", {"command": f"{shlex.quote(sys.executable)} -c \"print('aligned')\"", "cwd": ws}, "c_bash_exec"),
            ToolCall("Diff", {}, "c_diff_exec"),
        )

    client = ScriptedClient(step_one, step_two, response("Done."))
    runtime = CogentRuntime(
        llm_client=client,
        run_store=store,
        tool_registry=registry,
        tool_pool_builder=ToolPoolBuilder(registry),
        approval_policy="auto_approve",
        execution_workspace_runtime=exec_runtime,
    )

    record = runtime.create_queued_run(
        conversation_id="conv-aligned",
        workspace_id="ws-aligned",
        workspace_root=str(source_root),
    )
    exec_ws = exec_runtime.prepare(
        run_id=record.run_id,
        workspace_id="ws-aligned",
        source_root=source_root,
        mode="patch_only",
    )
    # Create an inside-sandbox symlink pointing outside to confirm symlink escape is still blocked.
    (exec_ws.execution_root / "escape_link.py").symlink_to(outside_file)

    from ai_agent_platform.integrations.permissions import ToolUseContext

    exec_ctx = ToolUseContext(
        run_id=record.run_id,
        conversation_id="conv-aligned",
        workspace_id="ws-aligned",
        workspace_root=str(source_root),
        authorized_workspace_root=str(source_root),
        execution_root=str(exec_ws.execution_root),
        approval_policy="auto_approve",
    )
    exec_dict = exec_ws.to_dict()
    pool = ToolPoolBuilder(registry).build(tool_use_context=exec_ctx)
    snapshot = RunContextSnapshot(
        identity=IdentityContext(actor_user_id="owner", auth_mode="single_user", workspace_role="admin"),
        session=SessionContext(
            conversation_id="conv-aligned",
            user_message="Inspect and update app.py.",
            controlled_history=(),
            summary=None,
            model_selection=ModelSelectionSnapshot(
                mode="auto",
                routing_policy="smart",
                preferred_model_id=None,
                preferred_provider=None,
                preferred_model=None,
                thinking_level=None,
                fallback_enabled=True,
            ),
        ),
        project=ProjectContext(
            workspace_id="ws-aligned",
            workspace_root=str(source_root),
            workspace_revision=1,
            cwd=str(exec_ws.execution_root),
            git=GitContext(
                available=False,
                is_repository=False,
                head=None,
                branch=None,
                dirty=GitDirtySummary(False, 0, 0, 0, 0, (), False),
                diagnostics=(),
            ),
            _project_config_json="{}",
        ),
        instructions=InstructionContext(sources=(), focus_files=(), max_chars=4000),
        additional_directories=(),
        tools=ToolSelectionContext(
            enabled_tools=pool.allowed_names,
            source="test",
            version=pool.pool_version,
            catalog_version=pool.catalog_version,
            catalog_hash=pool.catalog_hash,
            catalog_summary=pool.catalog_summary,
            pool_hash=pool.pool_hash,
            normalized_summary=pool.normalized_summary,
            selection_provenance=pool.selection_provenance,
            exclusions=tuple((item.name, item.reason) for item in pool.exclusions),
            diagnostics=pool.diagnostics,
        ),
        metadata=RunMetadata(
            run_id=record.run_id,
            created_at=str(exec_dict["created_at"]),
            entrypoint_type="test",
            config_version="sha256:44136fa355b3678a",
        ),
        execution_workspace=ExecutionWorkspaceContext(
            run_id=str(exec_dict["run_id"]),
            workspace_id=str(exec_dict["workspace_id"]),
            source_root=str(exec_dict["source_root"]),
            execution_root=str(exec_dict["execution_root"]),
            mode=str(exec_dict["mode"]),
            baseline=str(exec_dict["baseline"]),
            base_git_head=None,
            branch_name=None,
            worktree_path=None,
            cleanup_policy=str(exec_dict["cleanup_policy"]),
            created_at=str(exec_dict["created_at"]),
            status=str(exec_dict["status"]),
        ),
    )
    state = CogentState.from_mapping(record.runtime_state)
    state.permission_mode = "bypassPermissions"
    state.sandbox = {"enabled": False, "available": False, "status": "disabled", "network_enabled": False}
    record = replace(record, context_snapshot=snapshot, runtime_state=state.to_dict())
    store.save(record)

    # Also test symlink escape directly via adapter + checker.
    adapter = CogentToolAdapter(registry)
    link_prepared = adapter.prepare(
        ToolCall("ReadFile", {"file_path": f"{exec_ws.execution_root}/escape_link.py"}, "c_link"),
        context=exec_ctx,
    )
    link_res = adapter.execute(link_prepared, exec_ctx)
    assert link_res.ok is False

    result = runtime.run(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        workspace_id=record.workspace_id,
        workspace_root=str(source_root),
        user_input="Inspect and update app.py.",
        history=[],
        focus_files=[],
        actor_user_id="owner",
        run_context=snapshot,
    )

    assert result.status == "completed"
    env_block = captured_prompt[0].split("# Environment\n", 1)[1].split("\n\n# Tools", 1)[0]
    assert json.loads(env_block)["workspace"] == str(exec_ws.execution_root)

    by_id = {item["call_id"]: item for item in result.tool_results}
    assert by_id["c_read_exec"]["ok"] is True
    assert "return 'old'" in by_id["c_read_exec"]["result"]["content"]
    assert by_id["c_glob_exec"]["ok"] is True
    assert "src/app.py" in by_id["c_glob_exec"]["result"]["files"]
    assert by_id["c_grep_exec"]["ok"] is True
    assert by_id["c_grep_exec"]["result"]["matches"][0]["path"] == "src/app.py"
    assert by_id["c_read_outside"]["ok"] is False
    assert "超出沙箱范围" in str(by_id["c_read_outside"].get("error") or "")
    assert by_id["c_edit_protected"]["ok"] is False
    assert by_id["c_read_env"]["ok"] is False
    assert by_id["c_edit_exec"]["ok"] is True
    assert by_id["c_write_source_alias"]["ok"] is True
    assert by_id["c_bash_exec"]["ok"] is True
    assert "aligned" in by_id["c_bash_exec"]["result"]["stdout"]
    assert by_id["c_diff_exec"]["ok"] is True
    assert "+    return 'new'" in by_id["c_diff_exec"]["result"]["diff"]
    assert "notes.txt" in by_id["c_diff_exec"]["result"]["diff"]

    # Patch-only execution workspace recorded both changes and left host source_root untouched.
    assert set(by_id["c_diff_exec"]["result"]["changed_files"]) >= {"src/app.py", "notes.txt"}
    assert "return 'old'" in (source_root / "src" / "app.py").read_text(encoding="utf-8")
    assert not (source_root / "notes.txt").exists()


def test_unavailable_os_sandbox_requires_and_honors_exact_approval_for_safe_commands(tmp_path, monkeypatch):
    from ai_agent_platform.cogent.filehistory import FileHistory
    from ai_agent_platform.domain.run_context import (
        ExecutionWorkspaceContext,
        GitContext,
        GitDirtySummary,
        IdentityContext,
        InstructionContext,
        ModelSelectionSnapshot,
        ProjectContext,
        RunContextSnapshot,
        RunMetadata,
        SessionContext,
        ToolSelectionContext,
    )
    from ai_agent_platform.integrations.execution_workspace import ExecutionWorkspaceRuntime
    from ai_agent_platform.integrations.permissions import ToolUseContext
    from ai_agent_platform.tools.repository import register_repository_tools
    from ai_agent_platform.tools.sandbox import register_sandbox_tools

    source_root = tmp_path / "repo"
    source_root.mkdir()
    for idx in range(25):
        (source_root / f"mod_{idx:02d}.py").write_text(f"VAL = {idx}\n", encoding="utf-8")

    # Simulate Linux container without bwrap (OS sandbox backend unavailable).
    monkeypatch.setattr("ai_agent_platform.cogent.runtime.create_sandbox", lambda: None)
    monkeypatch.setattr("ai_agent_platform.cogent.sandbox.create_sandbox", lambda: None)

    sandbox_parent = tmp_path / "sandboxes"
    exec_runtime = ExecutionWorkspaceRuntime(runtime_parent=sandbox_parent)
    registry = ToolRegistry(PermissionResolver())
    register_repository_tools(registry)
    register_sandbox_tools(
        registry,
        mode="local",
        workspace_parent=str(sandbox_parent),
        allowed_commands=("python", "python3"),
        execution_workspace_runtime=exec_runtime,
    )

    store = InMemoryAgentRunStore()
    client = ScriptedClient(
        response(
            "",
            ToolCall("Bash", {"command": "python3 --version"}, "c_safe_py"),
            ToolCall("Bash", {"command": "python3 -c \"print('hello-sandbox')\""}, "c_py_expr"),
        ),
        response(
            "",
            ToolCall("ReadFile", {"file_path": "mod_00.py"}, "c_read_one"),
        ),
        response(
            "",
            ToolCall(
                "WriteFile",
                {"file_path": "mod_00.py", "content": "VAL = 999\n"},
                "c_write_one",
            ),
        ),
        response("All done."),
    )
    runtime = CogentRuntime(
        llm_client=client,
        run_store=store,
        tool_registry=registry,
        tool_pool_builder=ToolPoolBuilder(registry),
        approval_policy="on_request",
        execution_workspace_runtime=exec_runtime,
    )

    record = runtime.create_queued_run(
        conversation_id="conv-os-sandbox",
        workspace_id="ws-os-sandbox",
        workspace_root=str(source_root),
    )
    exec_ws = exec_runtime.prepare(
        run_id=record.run_id,
        workspace_id=record.workspace_id,
        source_root=source_root,
        mode="patch_only",
    )
    exec_ctx = ToolUseContext(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        workspace_id=record.workspace_id,
        workspace_root=str(source_root),
        authorized_workspace_root=str(source_root),
        execution_root=str(exec_ws.execution_root),
        approval_policy="on_request",
    )
    exec_dict = exec_ws.to_dict()
    pool = ToolPoolBuilder(registry).build(tool_use_context=exec_ctx)
    snapshot = RunContextSnapshot(
        identity=IdentityContext(actor_user_id="owner", auth_mode="single_user", workspace_role="admin"),
        session=SessionContext(
            conversation_id=record.conversation_id,
            user_message="Check python and update mod_00.py",
            controlled_history=(),
            summary=None,
            model_selection=ModelSelectionSnapshot(
                mode="auto",
                routing_policy="smart",
                preferred_model_id=None,
                preferred_provider=None,
                preferred_model=None,
                thinking_level=None,
                fallback_enabled=True,
            ),
        ),
        project=ProjectContext(
            workspace_id=record.workspace_id,
            workspace_root=str(source_root),
            workspace_revision=1,
            cwd=str(exec_ws.execution_root),
            git=GitContext(
                available=False,
                is_repository=False,
                head=None,
                branch=None,
                dirty=GitDirtySummary(False, 0, 0, 0, 0, (), False),
                diagnostics=(),
            ),
            _project_config_json="{}",
        ),
        instructions=InstructionContext(sources=(), focus_files=(), max_chars=4000),
        additional_directories=(),
        tools=ToolSelectionContext(
            enabled_tools=pool.allowed_names,
            source="test",
            version=pool.pool_version,
            catalog_version=pool.catalog_version,
            catalog_hash=pool.catalog_hash,
            catalog_summary=pool.catalog_summary,
            pool_hash=pool.pool_hash,
            normalized_summary=pool.normalized_summary,
            selection_provenance=pool.selection_provenance,
            exclusions=tuple((item.name, item.reason) for item in pool.exclusions),
            diagnostics=pool.diagnostics,
        ),
        metadata=RunMetadata(
            run_id=record.run_id,
            created_at=str(exec_dict["created_at"]),
            entrypoint_type="test",
            config_version="sha256:44136fa355b3678a",
        ),
        execution_workspace=ExecutionWorkspaceContext(
            run_id=str(exec_dict["run_id"]),
            workspace_id=str(exec_dict["workspace_id"]),
            source_root=str(exec_dict["source_root"]),
            execution_root=str(exec_dict["execution_root"]),
            mode=str(exec_dict["mode"]),
            baseline=str(exec_dict["baseline"]),
            base_git_head=None,
            branch_name=None,
            worktree_path=None,
            cleanup_policy=str(exec_dict["cleanup_policy"]),
            created_at=str(exec_dict["created_at"]),
            status=str(exec_dict["status"]),
        ),
    )
    state = CogentState.from_mapping(record.runtime_state)
    state.permission_mode = "default"
    state.sandbox = {"enabled": True, "available": False, "status": "unavailable", "network_enabled": False}
    record = replace(record, context_snapshot=snapshot, runtime_state=state.to_dict())
    store.save(record)

    # First pause: BOTH the safe read-only `python3 --version` AND `python3 -c` must enter approval_required_tools.
    waiting = runtime.run(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        workspace_id=record.workspace_id,
        workspace_root=str(source_root),
        user_input="Check python and update mod_00.py",
        history=[],
        focus_files=[],
        actor_user_id="owner",
        run_context=snapshot,
    )
    assert waiting.status == "waiting_approval"
    paused_record = runtime.get_run(record.run_id)
    required = paused_record.pending_approval["approval_required_tools"]
    required_by_id = {item["call_id"]: item for item in required}
    assert set(required_by_id) == {"c_safe_py", "c_py_expr"}
    assert "OS sandbox unavailable" in required_by_id["c_safe_py"]["reason"]

    # Approving executes both Bash calls cleanly (no PermissionError), reads mod_00.py, and pauses for WriteFile.
    waiting2 = runtime.resume(
        run_id=record.run_id,
        approved=True,
        approved_by="owner",
    )
    assert waiting2.status == "waiting_approval"
    by_id = {item["call_id"]: item for item in waiting2.tool_results}
    assert by_id["c_safe_py"]["ok"] is True
    assert by_id["c_safe_py"]["result"]["os_sandbox"] == "unavailable_explicitly_approved"
    assert by_id["c_py_expr"]["ok"] is True
    assert "hello-sandbox" in by_id["c_py_expr"]["result"]["stdout"]

    # Read-only Bash commands wrote zero FileHistory blobs.
    history = FileHistory(str(source_root), record.conversation_id)
    blobs_dir = history.files.root / "blobs"
    assert not blobs_dir.exists()

    # Approving WriteFile completes and writes blobs ONLY for mod_00.py (2 blobs, not 25).
    final = runtime.resume(
        run_id=record.run_id,
        approved=True,
        approved_by="owner",
    )
    assert final.status == "completed"
    blobs = list(blobs_dir.iterdir())
    assert len(blobs) == 2
    snapshots = history.get_snapshots()
    assert len(snapshots) == 1
    assert list(snapshots[0].backups) == ["mod_00.py"]
