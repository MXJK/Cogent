import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from ai_agent_platform.cogent.client import RegistryClient
from ai_agent_platform.core import Settings
from ai_agent_platform.integrations.llm import LLMClient, LLMProviderError
from ai_agent_platform.integrations.maas_transport import GatewayRun, GatewayRunCancelled, Publication
from ai_agent_platform.integrations.tools import ToolSpec
from ai_agent_platform.repositories.memory import InMemorySessionRepository
from ai_agent_platform.usage_ledger import UsageLedgerService, model_usage_scope

INTERNAL_SECRET = "internal-gateway-secret"


def frame(delta, finish=None):
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"


def client_for(monkeypatch, handler, *, granted=True, gateway_url="http://gateway"):
    transport = httpx.MockTransport(handler)
    client_cls = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_cls(transport=transport, **kw))
    settings = Settings(
        llm_provider="openai",
        llm_model="internal",
        llm_max_retries=3,
        maas_gateway_url=gateway_url,
        maas_internal_secret=INTERNAL_SECRET,
        model_registry_store="postgres",
    )
    client = LLMClient(settings)
    client.set_model_registry(SimpleNamespace(
        maas_publications=lambda tenant_id=None, *, is_admin=True: {
            ("openai", "internal"): Publication("public", 2, granted)
        },
        is_model_granted_for_tenant=lambda provider, model, tenant_id, *, is_admin=False: granted,
        is_model_available=lambda *args: True,
        credential_for_provider=lambda _: pytest.fail("published model resolved a direct provider credential"),
    ))
    return RegistryClient(client)


MESSAGES = [{"role": "user", "content": "read"}]
TOOL = ToolSpec(
    name="demo.read",
    description="read",
    input_schema={"type": "object"},
    permission_level="read_only",
    output_schema={},
    provider="builtin",
)


def test_workbench_stream_tool_round_trip_uses_internal_tenant_headers(monkeypatch):
    calls, traces, text = [], [], []

    def handler(request):
        assert request.url.path == "/internal/v1/chat/completions"
        assert request.headers["X-Maas-Internal-Secret"] == INTERNAL_SECRET
        assert request.headers["X-Cogent-Tenant-ID"] == "tenant-alpha"
        assert "Authorization" not in request.headers
        assert request.headers["X-Cogent-Run-ID"] == "run_123" and request.headers["X-Maas-Revision"] == "2"
        calls.append(json.loads(request.content))
        assert calls[-1]["model"] == "public" and calls[-1]["stream"]
        if len(calls) == 1:
            body = frame({"tool_calls": [{"index": 0, "id": "call42", "function": {"name": "demo_read", "arguments": '{"n":'}}]})
            body += frame({"tool_calls": [{"index": 0, "function": {"arguments": "42}"}}]}, "tool_calls")
        else:
            assistant, result = calls[-1]["messages"][-2:]
            assert assistant["tool_calls"][0]["function"]["name"] == "demo_read"
            assert assistant["tool_calls"][0]["id"] == result["tool_call_id"] == "call42"
            assert result["role"] == "tool" and json.loads(result["content"]) == {"ok": True}
            body = frame({"content": "OK"}, "stop")
        return httpx.Response(200, text=body + "data: [DONE]\n\n", headers={
            "X-Request-ID": str(len(calls)), "X-Maas-Instance": "2", "X-Maas-Attempt": "2",
        })

    client = client_for(monkeypatch, handler)
    run = GatewayRun("run_123", lambda: False, traces.append)
    with model_usage_scope(tenant_id="tenant-alpha", is_admin=False):
        first = client.decide_tools(MESSAGES, [TOOL], gateway_run=run, on_delta=text.append)
        call, = first.tool_calls
        assert (call.name, call.call_id, call.arguments) == ("demo.read", "call42", {"n": 42})
        messages = [
            *MESSAGES,
            {"role": "assistant", "tool_calls": [vars(call)]},
            {"role": "tool", "call_id": call.call_id, "content": {"ok": True}},
        ]
        last = client.decide_tools(messages, [TOOL], gateway_run=run, on_delta=text.append)
    assert last.text == "OK" and text == ["OK"] and last.model == "internal"
    assert [(t["request_id"], t["instance"], t["tenant_id"]) for t in traces] == [
        ("1", "2", "tenant-alpha"),
        ("2", "2", "tenant-alpha"),
    ]


def test_multi_gateway_failover_on_dead_replica_before_headers(monkeypatch):
    seen_hosts = []

    def handler(request):
        seen_hosts.append(request.url.host)
        if request.url.host == "gw-dead":
            raise httpx.ConnectError("replica offline", request=request)
        body = frame({"content": "Survived"}, "stop") + "data: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"X-Request-ID": "req_survive"})

    client = client_for(monkeypatch, handler, gateway_url="http://gw-dead:8080,http://gw-alive:8080")
    with model_usage_scope(tenant_id="tenant-alpha", is_admin=False):
        first = client.decide_tools(MESSAGES, [TOOL])
        second = client.decide_tools(MESSAGES, [TOOL])
    assert first.text == "Survived" and second.text == "Survived"
    assert "gw-alive" in seen_hosts


@pytest.mark.parametrize("status,body", [
    (503, ""), (403, ""),
    (200, frame({"role": "assistant"})),
    (200, frame({"tool_calls": [{"index": 0, "id": "c", "function": {"name": "demo_read", "arguments": "{}"}}]}, "tool_calls")),
    (200, frame({"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}, "tool_calls") + "data: [DONE]\n\n"),
])
def test_workbench_does_not_retry_or_execute_incomplete_call(monkeypatch, status, body):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, text=body)

    client = client_for(monkeypatch, handler)
    with pytest.raises(LLMProviderError) as error:
        client.decide_tools(MESSAGES, [TOOL])
    assert len(requests) == 1 and not error.value.retryable


def test_cancel_interrupts_request_before_response_headers(monkeypatch):
    states = []

    async def handler(request):
        states.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            states.append("closed")

    client = client_for(monkeypatch, handler)
    with pytest.raises(GatewayRunCancelled):
        client.decide_tools(MESSAGES, [TOOL], gateway_run=GatewayRun("r", lambda: bool(states), lambda _: None))
    assert states == ["started", "closed"]


def test_ungranted_publication_cannot_use_a_direct_provider_key(monkeypatch):
    client = client_for(monkeypatch, lambda _: pytest.fail("ungranted model was contacted"), granted=False)
    with model_usage_scope(tenant_id="tenant-alpha", is_admin=False):
        with pytest.raises(LLMProviderError, match="no healthy model") as err:
            client.decide_tools(MESSAGES, [TOOL], provider="openai", model="internal")
    assert "maas_model_not_granted" in str(err.value.route_trace)


def test_interleaved_calls_are_reassembled_by_index(monkeypatch):
    def handler(_):
        body = ""
        for index, ident, args in [(1, "b", '{"n":'), (0, "a", '{"n":'), (1, "", '2}'), (0, "", '1}')]:
            part = {"index": index, "function": {"arguments": args}}
            if ident:
                part.update(id=ident)
                part["function"]["name"] = "demo_read"
            body += frame({"tool_calls": [part]})
        return httpx.Response(200, text=body + frame({}, "tool_calls") + "data: [DONE]\n\n")

    client = client_for(monkeypatch, handler)
    decision = client.decide_tools(MESSAGES, [TOOL])
    assert [(call.call_id, call.arguments) for call in decision.tool_calls] == [("a", {"n": 1}), ("b", {"n": 2})]


def test_workbench_correlates_session_usage_with_maas_request_id(monkeypatch):
    seen_headers = []
    usage_chunk = "data: " + json.dumps({
        "choices": [],
        "usage": {"prompt_tokens": 18, "completion_tokens": 7, "total_tokens": 25},
    }) + "\n\n"

    def handler(request):
        seen_headers.append(dict(request.headers))
        body = frame({"content": "Done"}, "stop")
        if len(seen_headers) == 1:
            body += usage_chunk
        return httpx.Response(200, text=body + "data: [DONE]\n\n", headers={
            "X-Request-ID": f"req{len(seen_headers):016x}",
            "X-Maas-Gateway-ID": "maas-gateway-2",
            "X-Maas-Instance": "1",
            "X-Maas-Attempt": "1",
        })

    registry_client = client_for(monkeypatch, handler)
    repo = InMemorySessionRepository()
    session = repo.create_session(user_id="tenant:alpha")
    ledger = UsageLedgerService(repo, Settings())
    registry_client.client.set_usage_ledger(ledger)

    traces = []
    run = GatewayRun("run_corr", lambda: False, traces.append)
    with model_usage_scope(
        session_id=session.id,
        workspace_id="ws-1",
        operation="agent",
        resource_id="run_corr",
        tenant_id="alpha",
        is_admin=False,
    ):
        first = registry_client.decide_tools(MESSAGES, [TOOL], gateway_run=run)
        second = registry_client.decide_tools(MESSAGES, [TOOL], gateway_run=run)

    assert seen_headers[0]["x-cogent-session-id"] == session.id
    assert seen_headers[0]["x-cogent-workspace-id"] == "ws-1"
    assert seen_headers[0]["x-cogent-tenant-id"] == "alpha"
    assert traces[0]["gateway_id"] == "maas-gateway-2"
    assert first.maas_request_id == "req0000000000000001"
    assert second.maas_request_id == "req0000000000000002"

    records = repo.list_token_usage(session.id)
    assert len(records) == 1
    assert records[0].id == "maas_req0000000000000001"
    assert records[0].maas_request_id == "req0000000000000001"
    assert records[0].input_count_method == "maas_gateway_usage"
    assert (records[0].input_tokens, records[0].output_tokens, records[0].total_tokens) == (18, 7, 25)


def test_workbench_surfaces_429_as_non_retryable_rate_limit(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"code": "rpm_limit_exceeded"}})

    client = client_for(monkeypatch, handler)
    with pytest.raises(LLMProviderError) as err:
        client.decide_tools(MESSAGES, [TOOL])
    assert len(calls) == 1 and err.value.code == "maas_rate_limited" and not err.value.retryable
