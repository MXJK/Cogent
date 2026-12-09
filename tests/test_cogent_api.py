import time
from dataclasses import replace

from fastapi.testclient import TestClient

from ai_agent_platform.core import Settings
from ai_agent_platform.main import create_app


def app_for(root):
    return create_app(settings=Settings(
        runtime_profile='custom', llm_provider='fake', auth_mode='disabled',
        model_secret_backend='memory', model_registry_store='memory',
        session_repository='memory', agent_run_store='memory', change_set_store='memory',
        document_store='memory', workspace_store='memory',
        rag_reranker_provider='none', rag_vector_store='memory',
        workspace_allowed_roots=(str(root),), native_directory_picker_mode='disabled',
        skills_directory_path=str(root / 'user-skills'),
    ))


def ready(client, root):
    session = client.post('/api/v1/sessions', json={'user_id': 'tester'}).json()['id']
    client.put('/api/v1/workspaces/workspace', json={'root_path': str(root)}).raise_for_status()
    return session


def finish(client, run_id):
    for _ in range(100):
        body = client.get(f'/api/v1/agent/runs/{run_id}').json()
        if body['status'] not in {'queued', 'running'}:
            return body
        time.sleep(0.01)
    raise AssertionError('Cogent Run did not reach a terminal or suspended state')


def test_default_api_uses_cogent_and_fast_chat_is_removed(tmp_path):
    app = app_for(tmp_path)
    with TestClient(app) as client:
        session = ready(client, tmp_path)
        assert client.post('/api/v1/chat/stream', json={}).status_code == 404
        response = client.post('/api/v1/agent/runs', json={
            'conversation_id': session, 'workspace_id': 'workspace', 'message': 'Hello Cogent',
            'permission_mode': 'plan', 'sandbox_enabled': True,
        })
        response.raise_for_status()
        body = finish(client, response.json()['run_id'])
        assert body['runtime_engine'] == 'cogent-v1'
        assert body['status'] == 'completed'
        record = app.state.query_service._runtime.get_run(body['run_id'])
        assert record.runtime_state['permission_mode'] == 'plan'
        assert 'Plan mode is active' in record.runtime_state['system_prompt']
        assert body['result']['metrics']['input_tokens'] > 0
        assert not {'context_route', 'selected_knowledge_base_ids', 'context_sources'} & body['result'].keys()
        events = client.get(f"/api/v1/agent/runs/{body['run_id']}/events").json()['events']
        assert {'answer_delta', 'usage', 'turn_completed'} <= {item['type'] for item in events}
        assert not any(item['type'] in {'memory_context', 'rag_context'} for item in events)
        for field in ('knowledge_base_ids', 'evaluation_knowledge_base_ids', 'context_route'):
            rejected = client.post('/api/v1/agent/runs', json={
                'conversation_id': session, 'workspace_id': 'workspace', 'message': 'Hello', field: [],
            })
            assert rejected.status_code == 422


def test_legacy_run_remains_readable_and_cannot_resume(tmp_path):
    app = app_for(tmp_path)
    with TestClient(app) as client:
        session = ready(client, tmp_path)
        runtime = app.state.query_service._runtime
        record = runtime.create_queued_run(conversation_id=session, workspace_id='workspace', workspace_root=str(tmp_path))
        runtime._run_store.save(replace(record, runtime_engine='langgraph-v1', runtime_state={}))
        body = client.get(f'/api/v1/agent/runs/{record.run_id}').json()
        assert body['status'] == 'blocked'
        assert body['legacy_read_only']
        assert body['error'] == 'legacy_runtime_retired'
        denied = client.post(f'/api/v1/agent/runs/{record.run_id}/resume', json={'approved': True})
        assert denied.status_code == 409
        assert denied.json()['detail'] == 'legacy_run_read_only'


def test_inflight_steering_reaches_next_model_request_in_order(tmp_path):
    from threading import Event
    from test_cogent_runtime import ScriptedClient, response

    started, release = Event(), Event()

    def first_turn(*_):
        started.set()
        assert release.wait(5)
        return response("Original answer")

    model = ScriptedClient(first_turn, response("Updated answer"))
    app = app_for(tmp_path)
    with TestClient(app) as client:
        session = ready(client, tmp_path)
        app.state.query_service._runtime._llm = model
        body = client.post('/api/v1/agent/runs', json={
            'conversation_id': session, 'workspace_id': 'workspace', 'message': 'Start',
        }).json()
        url = f"/api/v1/agent/runs/{body['run_id']}"
        instructions = ["Use the second file", "Focus on tests"]
        try:
            assert started.wait(5)
            for instruction in instructions:
                accepted = client.post(f'{url}/steer', json={'message': instruction})
                accepted.raise_for_status()
                assert accepted.json()['status'] == 'running'
        finally:
            release.set()
        assert finish(client, body['run_id'])['result']['answer'] == "Updated answer"
        assert [m['content'] for m in model.requests[1][-2:]] == instructions
        assert len(model.requests) == 2
        assert client.post(f'{url}/steer', json={'message': 'Too late'}).status_code == 409
        history = client.get(f'/api/v1/sessions/{session}/messages').json()['messages']
        assert [m['content'] for m in history if m['role'] == 'user'] == ['Start', *instructions]


def test_pause_interrupts_silent_native_stream_and_can_continue(tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    import httpx
    from ai_agent_platform.integrations.llm import LLMClient
    from test_cogent_runtime import ScriptedClient, response

    started, closed = Event(), Event()

    async def silent_provider(request):
        started.set()
        try:
            await asyncio.sleep(10)
            raise AssertionError('provider should have been interrupted')
        finally:
            closed.set()

    http_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: http_client(
        transport=httpx.MockTransport(silent_provider), **kw))
    llm = LLMClient(Settings(llm_provider='fake'))
    def silent_turn(messages, tools, kwargs):
        llm._native_tool_response('deepseek', 'https://fixture.invalid/chat',
                                  headers={}, payload={}, on_delta=kwargs['on_delta'])
        raise AssertionError('the unfinished response must be discarded')

    model = ScriptedClient(silent_turn, response('Resumed'))
    model.workbench_transport = llm.workbench_transport
    app = app_for(tmp_path)
    with TestClient(app) as client:
        session = ready(client, tmp_path)
        app.state.query_service._runtime._llm = model
        body = client.post('/api/v1/agent/runs', json={
            'conversation_id': session, 'workspace_id': 'workspace', 'message': 'Start',
        }).json()
        url = f"/api/v1/agent/runs/{body['run_id']}"
        assert started.wait(5)
        client.post(f'{url}/steer', json={'message': 'First constraint'}).raise_for_status()
        client.post(f'{url}/pause', json={}).raise_for_status()
        assert finish(client, body['run_id'])['status'] == 'paused'
        assert closed.is_set() and len(model.requests) == 1
        client.post(f'{url}/continue', json={'message': 'New direction'}).raise_for_status()
        assert finish(client, body['run_id'])['result']['answer'] == 'Resumed'
        assert [m['content'] for m in model.requests[1][-2:]] == ['First constraint', 'New direction']
