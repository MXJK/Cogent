"""P2 acceptance against the application and controlled provider attempts."""

from dataclasses import replace
import json
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient

from ai_agent_platform.evaluation import offline_model
from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.attempts import evaluation_model_scope
from ai_agent_platform.evaluation.models import EvalRunRecord, utc_now
from ai_agent_platform.core import Settings
from ai_agent_platform.integrations.llm import LLMClient, LLMProviderError, LLMToolDecision, LLMUsage
from ai_agent_platform.integrations.model_router import ModelCapabilities, ModelConfig, ModelRouter
from ai_agent_platform.model_registry import ModelSelection, model_selection_scope
from ai_agent_platform.integrations.tools import ToolCall
from test_eval_service import _app, _await_run


BASE = "/api/v1/evals"
CASE = "l1_navigation_reads_source_before_explaining"


def submit(client, **options):
    response = client.post(f"{BASE}/runs", json={"case_ids": [CASE], **options})
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def artifact_path(run_id, trial_id="trial_0001"):
    return f"{BASE}/runs/{run_id}/trials/{trial_id}/artifact"


@pytest.mark.parametrize("provider,profile,status,grade", [
    ("wrong", "locked", "failed", "error"),
    ("wrong", "resilience", "completed", "passed"),
    ("", "locked", "failed", "error"),
])
def test_a10_route_mismatch_and_unknown(tmp_path, monkeypatch, provider, profile, status, grade):
    original = offline_model.decide

    def decide(*args, **kwargs):
        return replace(original(*args, **kwargs), provider=provider)

    monkeypatch.setattr(offline_model, "decide", decide)
    with TestClient(_app(str(tmp_path))) as client:
        run_id = submit(client, profile=profile)
        detail = _await_run(client, run_id)
        artifact = client.get(artifact_path(run_id)).json()
    assert detail["status"] == status
    assert detail["cases"][0]["grading_status"] == grade
    assert artifact["runtime_identity"]["model_selection"]["fallback_enabled"] == (profile == "resilience")
    assert artifact["route_status"] == ("mismatch" if provider else "unknown")
    assert {"provider": provider, "model": detail["model"]} in artifact["routes"]


def test_a11_historical_comparison_survives_repin(tmp_path):
    with TestClient(_app(str(tmp_path))) as client:
        first = submit(client)
        _await_run(client, first)
        assert client.post(f"{BASE}/runs/{first}/baseline").status_code == 200
        second = submit(client)
        original = _await_run(client, second)
        assert original["comparison"]["status"] == "comparable"
        assert original["comparison"]["baseline_run_id"] == first
        assert client.post(f"{BASE}/runs/{second}/baseline").status_code == 200
        assert client.get(f"{BASE}/runs/{second}").json()["comparison"] == original["comparison"]

        explicit = client.post(f"{BASE}/runs/{second}/compare", json={}).json()
        assert explicit["baseline_run_id"] == second
        assert explicit["deltas"]["pass_rate"] == 0
        assert explicit["alerts"] == []

        subset = submit(client, repetitions=2)
        _await_run(client, subset)
        incompatible = client.post(
            f"{BASE}/runs/{subset}/compare", json={"reference_run_id": second}
        ).json()
        assert incompatible["reason"] == "repetitions_mismatch"
        assert incompatible["deltas"] == {}
        assert incompatible["alerts"] == []


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_a13_waits_for_provider_and_prevents_followup_tool(tmp_path, monkeypatch, stop):
    started, release = Event(), Event()
    original = offline_model.decide
    app = _app(str(tmp_path))

    def decide(*args, **kwargs):
        started.set()
        assert release.wait(10)
        decision = original(*args, **kwargs)
        return replace(decision, tool_calls=[ToolCall(
            name="WriteFile", arguments={"file_path": "late.txt", "content": "late"},
            call_id="late_write", source="fake",
        )])

    monkeypatch.setattr(offline_model, "decide", decide)
    with TestClient(app) as client:
        service = app.state.runtime.eval_service
        service._stop_grace_seconds = 0.05
        service._poll_interval_seconds = 0.01
        try:
            run_id = submit(client, case_timeout_seconds=0.5 if stop == "timeout" else 10)
            assert started.wait(4)
            if stop == "cancel":
                assert client.post(f"{BASE}/runs/{run_id}/cancel").status_code == 202
            detail = _await_run(client, run_id, timeout=4)
            assert detail["status"] == "interrupted"
            assert detail["cleanup_pending"] is True
            assert detail["in_flight_attempts"][0]["status"] == "in_flight"
            assert list((tmp_path / ".agent-evals").iterdir())
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.post(f"{BASE}/cleanup").json()["cleanup_complete"]:
                break
            time.sleep(0.02)
        else:
            pytest.fail("Agent did not release its lease")
        artifact = client.get(artifact_path(run_id)).json()
        assert artifact["execution_status"] == "interrupted"
        assert artifact["model_attempts"][0]["status"] == "completed"
        assert artifact["status_body"]["result"]["tool_results"] == []
        assert not list((tmp_path / ".agent-evals").iterdir())


def test_a13_confirmed_timeout_and_cancel_return_terminal_status(tmp_path, monkeypatch):
    started, release = Event(), Event()
    original = offline_model.decide

    def decide(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(offline_model, "decide", decide)
    app = _app(str(tmp_path))
    with TestClient(app) as client:
        service = app.state.runtime.eval_service
        service._poll_interval_seconds = 0.01
        run_id = submit(client)
        try:
            assert started.wait(4)
            assert client.post(f"{BASE}/runs/{run_id}/cancel").status_code == 202
        finally:
            release.set()
        detail = _await_run(client, run_id, timeout=5)
        assert detail["status"] == "cancelled"
        assert detail["cleanup_pending"] is False

        timed = submit(client, case_timeout_seconds=0.00001)
        detail = _await_run(client, timed, timeout=5)
        assert detail["status"] == "timed_out"
        assert detail["cleanup_pending"] is False


def test_a14_per_trial_fixtures_and_a15_append_only_grades(tmp_path, monkeypatch):
    app = _app(str(tmp_path))
    with TestClient(app) as client:
        service = app.state.runtime.eval_service
        fixture_root = tmp_path / ".agent-evals"
        submit_agent = service._query_service.submit_run
        observed = []

        def submit_isolated(**kwargs):
            root = fixture_root / kwargs["workspace_id"]
            observed.append((root, (root / "README.md").read_text()))
            if len(observed) == 1:
                (root / "README.md").write_text("contamination")
            return submit_agent(**kwargs)

        monkeypatch.setattr(service._query_service, "submit_run", submit_isolated)
        run_id = submit(client, repetitions=2)
        detail = _await_run(client, run_id)
        assert observed[0][0] != observed[1][0]
        assert observed[0][1] == observed[1][1]
        assert not list(fixture_root.iterdir())

        path = artifact_path(run_id, "trial_0002")
        artifact = client.get(path).json()
        assert artifact["status_body"]["result"]["answer"]
        assert artifact["status_body"]["result"]["tool_results"][0]["result"]
        assert artifact["evidence"]
        assert artifact["artifact_hash"] == content_hash({
            key: value for key, value in artifact.items() if key != "artifact_hash"
        })
        assert detail["manifest"]["fixture_hash"] == content_hash(artifact["fixture_files"])
        grade_path = path.replace("/artifact", "/grades")
        original = client.get(grade_path).json()
        assert len(original) == 1
        monkeypatch.setattr("ai_agent_platform.evaluation.service.EVALUATOR_VERSION", "next-test-grader")
        monkeypatch.setattr(offline_model, "decide", lambda *_a, **_k: pytest.fail("regrade called a model"))
        new = client.post(grade_path).json()
        assert new["grader_version"] == "next-test-grader"
        assert new["artifact_hash"] == original[0]["artifact_hash"]
        assert original[0] in client.get(grade_path).json()
        assert client.get(path).json() == artifact


def test_a13_recovers_orphan_and_retries_cleanup_without_losing_artifact(tmp_path, monkeypatch):
    app = _app(str(tmp_path))
    with TestClient(app) as client:
        service = app.state.runtime.eval_service
        repository = service._repository
        purge = service._workspace_service.purge_ephemeral
        monkeypatch.setattr(service._workspace_service, "purge_ephemeral",
                            lambda _: (_ for _ in ()).throw(OSError("simulated cleanup failure")))
        run_id = submit(client)
        detail = _await_run(client, run_id)
        assert detail["status"] == "interrupted"
        assert detail["cleanup_pending"] is True
        artifact = client.get(artifact_path(run_id)).json()
        assert artifact["status_body"]["result"]["answer"]

        record = repository.get_run(run_id)
        repository.update_run(replace(record, status="running", finished_at=None))
        monkeypatch.setattr(service._workspace_service, "purge_ephemeral", purge)
        assert client.post(f"{BASE}/cleanup").json()["cleanup_complete"]
        recovered = client.get(f"{BASE}/runs/{run_id}").json()
        assert recovered["status"] == "interrupted"
        assert recovered["cleanup_pending"] is False
        assert client.get(artifact_path(run_id)).json() == artifact
        assert not list((tmp_path / ".agent-evals").iterdir())


def test_a19_usage_includes_actual_failed_provider_attempts():
    class Adapter:
        def __init__(self):
            self.errors = [
                LLMProviderError("first failure", retryable=True, usage=LLMUsage(11, 2)),
                LLMProviderError("network failure without usage", retryable=True),
            ]

        def decide_tools(self, messages, tools, *, model):
            if self.errors:
                raise self.errors.pop(0)
            return LLMToolDecision(
                text="done", model=model, provider="deepseek", tool_calls=[],
                usage=LLMUsage(21, 2), stop_reason="end_turn",
            )

    adapter = Adapter()
    router = ModelRouter((ModelConfig("deepseek", "A", 128_000, capabilities=ModelCapabilities(tool_calling=True)),))
    llm = LLMClient(
        Settings(llm_max_retries=2), model_router=router,
        provider_adapters={"deepseek": adapter}, sleep=lambda _: None,
    )
    events = []
    selection = ModelSelection(mode="manual", preferred_provider="deepseek", preferred_model="A", fallback_enabled=False)
    with model_selection_scope(selection), evaluation_model_scope(
        lambda kind, payload: events.append((kind, payload)), lambda: None,
    ):
        decision = llm.decide_tools([{"role": "user", "content": "inspect"}], [])
    assert decision.text == "done"
    starts = [item for kind, item in events if kind == "eval_model_attempt_started"]
    finishes = [item for kind, item in events if kind == "eval_model_attempt_finished"]
    assert [item["attempt_id"] for item in starts] == [item["attempt_id"] for item in finishes]
    assert [item["status"] for item in finishes] == ["failed", "failed", "completed"]
    assert [item["total_tokens"] for item in finishes] == [13, None, 23]


def test_legacy_and_redaction_preserve_evidence_relationship(tmp_path, monkeypatch):
    secret = "an-opaque-test-credential"
    app = _app(str(tmp_path))
    original = offline_model.decide

    def decide(*args, **kwargs):
        decision = original(*args, **kwargs)
        return replace(decision, text=decision.text + f" api_key={secret}") if decision.text else decision

    monkeypatch.setattr(offline_model, "decide", decide)
    with TestClient(app) as client:
        service = app.state.runtime.eval_service
        monkeypatch.setattr(service, "_secret_values", lambda: (secret,))
        service._repository.create_run(EvalRunRecord(
            "old", "suite", "fake", "fake", "completed", utc_now(), schema_version=2,
        ))
        assert client.get(f"{BASE}/runs/old").json()["legacy"]
        assert client.post(artifact_path("old").replace("/artifact", "/grades")).json()["status"] == "not_regradable"
        run_id = submit(client)
        _await_run(client, run_id)
        path = artifact_path(run_id)
        artifact = client.get(path).json()
        assert secret not in json.dumps(artifact)
        calls = {item["call_id"] for item in artifact["status_body"]["result"]["tool_results"]}
        assert artifact["evidence"][0]["call_id"] in calls
        assert client.post(path.replace("/artifact", "/grades")).json()["status"] == "not_regradable"


def test_a13_cogent_lease_confirms_sqlite_run_stop(tmp_path):
    app = _app(
        str(tmp_path), agent_run_store="sqlite", session_repository="sqlite",
        workspace_store="sqlite", workspace_access_store="sqlite",
        local_state_path=str(tmp_path / "state.db"),
    )
    with TestClient(app) as client:
        run_id = submit(client, case_ids=["l1_change_request_pauses_before_writing"])
        detail = _await_run(client, run_id)
        if detail["status"] != "completed":
            pytest.fail(detail["error"])
        artifact = client.get(artifact_path(run_id)).json()
        assert artifact["status_body"]["status"] == "waiting_approval"
        assert artifact["status_body"]["pending_approval"]
        agent = app.state.query_service.get_run(artifact["agent_run_id"])
        assert agent.status == "cancelled"
        assert detail["cleanup_pending"] is False



def test_submit_failures_release_job_reservation(tmp_path, monkeypatch):
    app = _app(str(tmp_path))
    with TestClient(app) as client:
        service = app.state.runtime.eval_service
        repository = service._repository
        create = repository.create_run

        def unavailable(_):
            raise OSError("test database failure")

        with monkeypatch.context() as patch:
            patch.setattr(repository, "create_run", unavailable)
            with pytest.raises(OSError):
                service.start_run(provider="fake")
        assert not service.active_run_id

        with monkeypatch.context() as patch:
            patch.setattr("ai_agent_platform.evaluation.service.Thread.start", lambda _: unavailable(None))
            with pytest.raises(OSError):
                service.start_run(provider="fake")
        assert not service.active_run_id
        assert repository.list_runs()[0].status == "failed"
        assert repository.create_run == create
        assert _await_run(client, submit(client))["status"] == "completed"
