import json

import pytest

from ai_agent_platform.cogent.tool_results import ToolResultFiles
from ai_agent_platform.integrations.tools import ToolCall, ToolRegistry
from test_cogent_runtime import ScriptedClient, execute, response, runtime_for, start


def test_result_files_are_durable_scoped_and_hash_verified(tmp_path):
    refs = {}
    store = ToolResultFiles(str(tmp_path), refs, 'session_fixture')
    preview = store.persist('run_fixture', {'call_id': 'large', 'text': 'one\ntwo'})
    assert preview['path'].startswith('.cogent/sessions/session_fixture/runs/run_fixture/tool-results/')
    restored = ToolResultFiles(str(tmp_path), json.loads(json.dumps(refs)))
    assert 'two' in restored.read(preview['path'])['content']
    with pytest.raises(PermissionError):
        ToolResultFiles(str(tmp_path), {}).read(preview['path'])
    (tmp_path / preview['path']).write_text('changed')
    with pytest.raises(ValueError, match='changed'):
        restored.read(preview['path'])


def test_persisted_result_can_resume_inside_a_long_json_line(tmp_path):
    store = ToolResultFiles(str(tmp_path), {}, 'session_fixture')
    path = store.persist('run_fixture', {'call_id': 'long', 'message': '甲' * 70000})['path']
    first = store.read(path)
    second = store.read(path, char_offset=first['next_char_offset'])
    assert second['next_char_offset'] is None
    assert first['content'] + second['content'] == (tmp_path / path).read_text()


def test_model_can_finish_long_line_from_the_cursor_in_its_tool_message(tmp_path):
    from ai_agent_platform.tools import register_repository_tools

    text = 'a' * 51000 + '尾'
    (tmp_path / 'source.txt').write_text(text)
    registry = ToolRegistry()
    register_repository_tools(registry)
    pieces = []

    def next_page(messages, tools, kwargs):
        payload = messages[-1]['content']
        page = payload['result']
        pieces.append(page['content'])
        cursor = page['next_char_offset']
        if cursor is None:
            return response('Done.')
        assert cursor == len(''.join(pieces)) < 50000
        return response('', ToolCall('ReadFile', {'file_path': 'source.txt', 'char_offset': cursor}, 'second'))

    model = ScriptedClient(response('', ToolCall('ReadFile', {'file_path': 'source.txt'}, 'first')),
                           next_page, next_page)
    runtime = runtime_for(tmp_path, model, registry=registry)
    assert execute(runtime, tmp_path, start(runtime, tmp_path)).status == 'completed'
    assert ''.join(pieces) == text


@pytest.mark.parametrize('parent', [
    '.cogent',
    '.cogent/sessions/run_fixture',
    '.cogent/sessions/run_fixture/runs/run_fixture/tool-results',
])
def test_result_storage_never_follows_symlinked_parent(tmp_path, parent):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    other = tmp_path / 'outside'
    other.mkdir()
    marker = other / 'keep.txt'
    marker.write_bytes(b'unchanged')
    link = workspace / parent
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other, target_is_directory=True)
    references = {}

    # persist first reads for an existing result; ManagedFiles.read translates
    # the OS no-follow error into a validation error before any write occurs.
    with pytest.raises(ValueError, match='^Managed file path contains a symbolic link$') as exc:
        ToolResultFiles(str(workspace), references).persist('run_fixture', {'call_id': 'x'})

    assert isinstance(exc.value.__cause__, OSError)
    assert references == {}
    assert link.is_symlink()
    assert list(other.iterdir()) == [marker]
    assert marker.read_bytes() == b'unchanged'


def test_later_run_can_read_prior_result_without_repository_handler(tmp_path):
    registry = ToolRegistry()
    effects = []
    registry.register('repo.read_file', lambda **args: effects.append(args) or {'content': 'x' * 100_000}, max_output_chars=120_000)
    client = ScriptedClient(response('', ToolCall('ReadFile', {'file_path': 'a.py'}, 'read-large')), response('First answer.'))
    runtime = runtime_for(tmp_path, client, registry=registry)
    first = start(runtime, tmp_path)
    execute(runtime, tmp_path, first)
    state = runtime.get_run(first.run_id).runtime_state
    path = next(iter(state['tool_result_files']))
    assert (tmp_path / path).is_file()
    # Build a fresh runtime to exercise the persisted conversation reference, not an adapter cache.
    next_client = ScriptedClient(response('', ToolCall('ReadFile', {'file_path': path, 'limit': 3}, 'read-back')), response('Restored.'))
    resumed = runtime_for(tmp_path, next_client, registry=registry, store=runtime._run_store)
    second = start(resumed, tmp_path)
    assert execute(resumed, tmp_path, second).answer == 'Restored.'
    assert len(effects) == 1
    assert next_client.requests[-1][-1]['name'] == 'ReadFile'


def test_provider_summary_stream_is_visible_once_and_private_fields_never_leak(tmp_path):
    from ai_agent_platform.integrations.native_streaming import NativeStreamAccumulator

    runtime = None
    record = None

    def stream(messages, tools, kwargs):
        acc = NativeStreamAccumulator('openai', kwargs['on_delta'])
        acc.parse('', {'type': 'response.reasoning_summary_text.delta', 'delta': 'Public summary',
            'signature': 'DO_NOT_SHOW', 'obfuscation': 'DO_NOT_SHOW'})
        from time import monotonic, sleep
        deadline = monotonic() + 2
        while not any(e.type == 'thinking_delta' for e in runtime.list_events(record.run_id)) and monotonic() < deadline:
            sleep(0.005)
        assert any(e.type == 'thinking_delta' for e in runtime.list_events(record.run_id))
        acc.parse('', {'type': 'response.reasoning_text.delta', 'delta': 'PRIVATE_REASONING'})
        return response('Done.', provider_items=[{'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'Public summary'}], 'encrypted_content': 'DO_NOT_SHOW'}])

    runtime = runtime_for(tmp_path, ScriptedClient(stream))
    record = start(runtime, tmp_path)
    execute(runtime, tmp_path, record)
    events = runtime.list_events(record.run_id)
    assert len([e for e in events if e.type == 'thinking_delta']) == 1
    assert len([e for e in events if e.type == 'thinking_completed']) == 1
    assert 'DO_NOT_SHOW' not in str(events)
    assert 'PRIVATE_REASONING' not in str(events)
