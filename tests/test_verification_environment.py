"""PR5 unit tests plus opt-in tests of the actual, locally built Docker images."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from ai_agent_platform.cogent.verification.models import Policy, VerificationState
from ai_agent_platform.cogent.verification.tracker import observe, summarize
from ai_agent_platform.core import Settings
from ai_agent_platform.evaluation import offline_model, verification_environment as ve
from ai_agent_platform.evaluation.swebench import SWEBenchInstance
from ai_agent_platform.evaluation.swebench_runner import run_swebench_evaluation
from ai_agent_platform.integrations import sandbox
from ai_agent_platform.integrations.llm import LLMToolDecision, LLMUsage
from ai_agent_platform.integrations.source_trace import SourceTrace
from ai_agent_platform.integrations.tools import ToolCall, ToolExecutionContext
from ai_agent_platform.main import create_app

IMAGE = "sha256:" + "b" * 64
IMAGES = os.environ.get("COGENT_TEST_VERIFICATION_IMAGES")
MIRROR = os.environ.get("COGENT_TEST_DJANGO_MIRROR")
BASE = json.loads((ve.RECIPES / "baselines.json").read_text())
CASE = SWEBenchInstance("fixture", "django/django", BASE["django/django"]["dev"][0], "Check a utility.",
                        ("hidden",), ("hidden",), "hint", "gold", "test_patch", repo_path=MIRROR)


def _images(tmp_path, monkeypatch):
    path = tmp_path / "images.json"
    path.write_text(json.dumps({"django": IMAGE, "sympy": IMAGE.replace("b", "a")}))
    def inspect(image):
        repo = "django" if image == IMAGE else "sympy"
        recipe = sha256(b"".join((ve.RECIPES / p).read_bytes()
                                  for p in ("Dockerfile", f"{repo}.lock", "sitecustomize.py"))).hexdigest()
        return {"Id": image, "Os": "linux", "Architecture": "arm64",
                "Config": {"Labels": {"cogent.recipe": recipe}}}
    monkeypatch.setattr(ve, "_inspect", inspect)
    return path


def test_group_by_pinned_image_and_split_without_oracles(tmp_path, monkeypatch):
    images = _images(tmp_path, monkeypatch)
    held = replace(CASE, instance_id="held", base_commit=BASE[CASE.repo]["holdout"][0])
    sym = replace(CASE, instance_id="sym", repo="sympy/sympy", base_commit=BASE["sympy/sympy"]["dev"][0])
    groups = ve.group_instances(images, [CASE, held, sym])
    assert len(groups) == 3
    assert {env.split for env in groups} == {"dev", "holdout"}
    settings = Settings()
    for env, cases in groups.items():
        assert len(cases) == 1
        assert not any(x in json.dumps(cases[0].as_dict()) for x in ('"gold"', '"hidden"', '"hint"', '"test_patch": "test_patch"'))
        assert cases[0].fail_to_pass == ("withheld_from_inference",)
        frozen = ve.docker_settings(settings, env, tmp_path)
        assert frozen.sandbox_docker_image == env.image and frozen.sandbox_mode == "docker"
        assert frozen.agent_workspace_allowed_modes == ("patch_only",)
    assert settings.sandbox_mode == "local"
    for case in (replace(CASE, base_commit="HEAD"), replace(CASE, base_files={"x": ""}),
                 replace(CASE, repo="other/other")):
        with pytest.raises(ValueError):
            ve.resolve_environment(images, case)
    images.write_text('{"django":"python:latest"}')
    with pytest.raises(ValueError, match="pinned"):
        ve.resolve_environment(images, CASE)


def test_wrong_image_and_failed_smoke_prevent_inference(tmp_path, monkeypatch):
    images = _images(tmp_path, monkeypatch)
    env = ve.resolve_environment(images, CASE)
    monkeypatch.setattr(ve, "_inspect", lambda image: {"Id": image, "Os": "linux", "Architecture": "amd64", "Config": {}})
    with pytest.raises(ValueError, match="mismatch"):
        ve.resolve_environment(images, CASE)
    def unavailable(*args):
        raise ValueError("wrong origin")
    monkeypatch.setattr(ve, "preflight", unavailable)
    with pytest.raises(ValueError, match="failed preflight"):
        run_swebench_evaluation(instances=[CASE], output_dir=tmp_path, workspace_root=tmp_path,
                               query_service=None, session_service=None, workspace_service=None,
                               provider="fake", model="fake", verification_environment=env, sandbox_mode="docker",
                               post_edit_verification="observe", verifier_mode="none")
    assert "wrong origin" in (tmp_path / "preflight.json").read_text()
    assert not (tmp_path / "manifest.json").exists()


def test_only_private_trace_can_upgrade_a_successful_check():
    policy = Policy(mode="observe", trace_image=IMAGE)
    assert Policy.restore(VerificationState(policy).to_dict()["policy"]) == policy
    response = {"ok": True, "result": {"mode": "docker", "workspace_mode": "patch_only",
                "command": ["pytest", "test_x.py"], "stdout": "1 passed", "exit_code": 0,
                "called_from": {"x.py": "test_x.py"}}}
    effect = {"before": {"baseline": "abc", "changed": {"x.py": ["old", "new"]}}, "delta": {}}
    state = VerificationState(policy)
    call = ToolCall("Bash", {"command": "pytest test_x.py"}, "1")
    observe(state, call, response, effect)
    assert summarize(state)["verdict"] == "limited"
    traced = {**effect, "called_from": {"x.py": "test_x.py"}}
    item = observe(state, replace(call, call_id="2"), response, traced)
    assert item["called_from"] == traced["called_from"] and summarize(state)["verdict"] == "passed"
    state = VerificationState.restore(state.to_dict())
    observe(state, replace(call, call_id="3"), response, effect)
    assert summarize(state)["verdict"] == "limited"
    for extra in ({"output_truncated": True}, {"stdout": "1 skipped, 1 passed"}, {"mode": "local"},
                  {"workspace_mode": "direct"}, {"exit_code": 1}, {"timed_out": True}):
        state = VerificationState(policy)
        observe(state, call, {"ok": True, "result": {**response["result"], **extra}}, traced)
        assert summarize(state)["verdict"] != "passed"
    observe(state, call, response, {**traced, "delta": {"x.py": ["new", "changed"]}})
    assert state.recent[-1]["outcome"] == "mutated_during_check" and not state.proofs


def test_trace_checks_hashes_test_integrity_and_command():
    ws = SimpleNamespace(command_before_hashes={"x.py": "new", "test_x.py": "original"},
                         baseline_hashes={"x.py": "old", "test_x.py": "original"})
    for entry in (["new", "test_x.py", "original"], ["stale", "test_x.py", "original"],
                  ["new", "test_x.py", "changed"], ["new", "test_added.py", "original"]):
        trace = SourceTrace(IMAGE)
        flags = trace.flags(["pytest", "test_x.py"], ws)
        marker = flags[1].split("=")[1]
        result = sandbox.BoundedProcessResult(0, "", "ok\n" + marker + json.dumps({"x.py": entry}) + "\n", False, False)
        assert trace.consume(result, ws) == "ok"
        assert bool(trace.sources) == (entry == ["new", "test_x.py", "original"])
    for args in (["python", "-c", "print('1 passed')"], ["./pytest"], ["/tmp/python", "-m", "pytest"]):
        assert not SourceTrace(IMAGE).flags(args, ws)
    ws.command_before_hashes["test_x.py"] = "changed"
    assert not SourceTrace(IMAGE).flags(["pytest"], ws)


def _sandbox(tmp_path, image=IMAGE):
    repo = tmp_path / "src"
    repo.mkdir()
    (repo / "app.py").write_text("a=1")
    ctx = ToolExecutionContext("test", "test", str(repo), run_id="test",
                               execution_workspace_mode="patch_only", source_trace=SourceTrace(image))
    runtime = sandbox.SandboxRuntime(mode="docker", docker_image=image, workspace_parent=tmp_path / "work")
    return runtime, ctx


@pytest.mark.parametrize("interrupted", [False, True])
def test_docker_cancel_propagates_and_cleans_up(tmp_path, interrupted):
    runtime, ctx = _sandbox(tmp_path)
    ctx = replace(ctx, cancel_check=lambda: False)
    result = sandbox.BoundedProcessResult(124, "", "", False, True)
    with patch.object(sandbox, "_run_bounded_process", return_value=result,
                      side_effect=RuntimeError("cancel") if interrupted else None) as run, \
            patch.object(sandbox, "_remove_timed_out_container") as remove:
        if interrupted:
            with pytest.raises(RuntimeError, match="cancel"):
                runtime.run_command(command="python --version", context=ctx)
        else:
            assert runtime.run_command(command="python --version", context=ctx)["timed_out"]
        args = run.call_args.args[0]
        assert run.call_args.kwargs["cancel_check"] is ctx.cancel_check
        assert "--pull=never" in args and args[args.index("--network")+1] == "none"
        assert args.count("-v") == 1 and "--read-only" in args
        remove.assert_called_once_with(args[args.index("--name")+1])
        with pytest.raises(PermissionError, match="pinned"):
            runtime.run_command(command="python --version", context=replace(ctx, source_trace=SourceTrace("wrong")))
        run.assert_called_once()


def test_restored_mtime_cannot_hide_an_edit_during_a_check(tmp_path):
    runtime, ctx = _sandbox(tmp_path)
    work = runtime.execution_workspace_runtime
    path = work.for_context(ctx).path / "app.py"
    old = time.time_ns() - 10**10
    os.utime(path, ns=(old, old))
    work.history_snapshot(ctx)
    work.prepare_command(ctx)
    path.write_text("b=2")
    os.utime(path, ns=(old, old))
    work.complete_command(ctx)
    assert work.verification_snapshot(ctx, limit=2)["changed"]["app.py"][1] == sha256(b"b=2").hexdigest()
    assert work.export_change_set(ctx)["changed_files"] == ["app.py"]


@pytest.mark.skipif(not IMAGES, reason="requires locally built verification images")
def test_live_docker_cancel_after_launch(tmp_path, monkeypatch):
    image = json.loads(Path(IMAGES).read_text())["django"]
    runtime, ctx = _sandbox(tmp_path, image)
    path = runtime.execution_workspace_runtime.for_context(ctx).path
    started = time.monotonic()
    ctx = replace(ctx, cancel_check=lambda: (path / "started").exists())
    with patch.object(sandbox, "_run_bounded_process", wraps=sandbox._run_bounded_process) as run:
        result = runtime.run_command(context=ctx, command=["python", "-c",
            "from pathlib import Path; import time; Path('started').touch(); time.sleep(30)"])
        args = run.call_args.args[0]
    assert (path / "started").exists() and result["timed_out"] and result["exit_code"] == 124
    assert time.monotonic() - started < 12
    name = args[args.index("--name")+1]
    assert not subprocess.check_output(["docker", "ps", "-aq", "--filter", f"name=^/{name}$"]).strip()
    assert not (Path(ctx.workspace_root) / "started").exists()


@pytest.mark.skipif(not (IMAGES and MIRROR), reason="requires local Docker images and public Django mirror")
@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_real_django_test_after_fake_edit(mode, tmp_path, monkeypatch):
    [(env, cases)] = ve.group_instances(Path(IMAGES), [CASE]).items()
    source = "django/utils/text.py"
    original = "return str(list_[0])"
    wrong = "return 'wrong'"
    fixed = "return str(list_[0])  # checked"
    command = "python tests/runtests.py utils_tests.test_text.TestUtilsText.test_get_text_list --parallel=1"
    def decide(messages, tools, *, model, on_delta=None):
        last = messages[-1]
        calls, answer = [], ""
        if last.get("cogent_verification_feedback"):
            assert "python tests/runtests.py utils_tests.test_text --parallel=1" in last["content"]
            calls = [ToolCall("Bash", {"command": command}, "failed", "fake")]
        elif last.get("call_id") == "read":
            calls = [ToolCall("EditFile", dict(file_path=source, old_string=original, new_string=wrong), "edit", "fake")]
        elif last.get("call_id") == "failed":
            assert "AssertionError" in str(last["content"])
            calls = [ToolCall("EditFile", dict(file_path=source, old_string=wrong, new_string=fixed), "repair", "fake")]
        elif last.get("call_id") == "repair":
            calls = [ToolCall("Bash", {"command": command}, "recheck", "fake")]
        elif last.get("call_id") in {"edit", "recheck"}:
            answer = "Done"
        else:
            calls = [ToolCall("ReadFile", {"file_path": source}, "read", "fake")]
        return LLMToolDecision(text=answer, tool_calls=calls, provider="fake", model=model,
                               usage=LLMUsage(input_tokens=100, output_tokens=15),
                               stop_reason="tool_use" if calls else "end_turn")
    monkeypatch.setattr(offline_model, "decide", decide)
    ws = tmp_path / "ws"
    settings = ve.docker_settings(Settings(model_secret_backend="memory", workspace_allowed_roots=(str(tmp_path),),
                                           eval_workspace_root=str(ws)), env, tmp_path)
    app = create_app(settings=settings)
    with TestClient(app):
        rt = app.state.runtime
        report = run_swebench_evaluation(instances=cases, output_dir=tmp_path / "out", workspace_root=ws,
            query_service=rt.query_service, session_service=rt.session_service, workspace_service=rt.workspace_service,
            memory_service=rt.workspace_access_service, provider="fake", model=settings.llm_model,
            verification_environment=env, sandbox_mode="docker", post_edit_verification=mode, verifier_mode="none")
    trial = report["trials"][0]
    assert trial["execution_status"] == "completed" and trial["patch_capture"] == "matched"
    verdict = trial["verification_v1"]
    if mode == "observe":
        assert verdict["verdict"] == "unverified" and not verdict["interventions"]
    else:
        assert verdict["verdict"] == "passed" and verdict["repaired"] and verdict["interventions"] == 1
        assert verdict["source_changed_after_intervention"] and verdict["repaired_after_intervention"]
        assert verdict["evidence"][-1]["called_from"] == {source: "tests/utils_tests/test_text.py"}
    artifact = next((tmp_path / "out" / "trials").glob("*.artifact.json")).read_text()
    assert "COGENT_TRACE_ID" not in artifact and "_cogent_verification" not in artifact


def test_merge_requires_one_arm_and_split_and_preserves_each_image(tmp_path, monkeypatch):
    from dataclasses import asdict

    from ai_agent_platform.evaluation.artifacts import content_hash
    from ai_agent_platform.evaluation.pricing import load_price_table
    from ai_agent_platform.evaluation.swebench import (
        build_swebench_report, compare_swebench_reports, grade_swebench_trial,
    )

    images = _images(tmp_path, monkeypatch)
    sym = replace(CASE, instance_id="second", repo="sympy/sympy", base_commit=BASE["sympy/sympy"]["dev"][0])
    held = replace(CASE, instance_id="held", base_commit=BASE[CASE.repo]["holdout"][0])

    def group(case, mode):
        env = ve.resolve_environment(images, case)
        iid = case.instance_id
        policy = asdict(Policy(mode=mode, trace_image=env.image))
        manifest = dict(instance_ids=[iid], instance_metadata={iid: case.public_metadata()}, repetitions=1,
                        verification_policy=policy, verification_policy_hash=content_hash(policy),
                        post_edit_verification=mode, price_table_hash=load_price_table().table_hash,
                        dataset_hash=content_hash([case.as_dict()]), environment={
                            "sandbox_mode": "docker", "verification_environment": env.metadata(),
                            "smoke": {iid: {"base_commit": case.base_commit}}})
        trial = grade_swebench_trial(
            trial_id=iid, instance=case, repetition=1, model_patch="", profile="locked", status_body={},
            execution_status="completed", route_status="matched", end_to_end_ms=100, model_attempts=[],
            outcome=dict(resolved=case == CASE, measurement_status="measured", verifier_mode="official_swebench"))
        return build_swebench_report(run_id=iid, manifest=manifest, trial_grades=[trial])

    def merge(*reports):
        return ve.merge_prepared_reports(list(reports), planned_ids=["fixture", "second"])
    d = group(CASE, "observe")
    e = group(sym, "enforce")
    ref = merge(d, group(sym, "observe"))
    cur = merge(e, group(CASE, "enforce"))
    assert compare_swebench_reports(cur, ref)["status"] == "comparable"
    assert len(cur["manifest"]["environment"]["verification_environments"]) == 2
    assert cur["verification_v1"]["planned"] == 2 and cur["verification_v1"]["delivery_resolved"] == 1
    for reports in ((d,), (d, d), (d, e), (d, group(held, "observe")), ({**d, "run_id": "tampered"},)):
        with pytest.raises(ValueError):
            merge(*reports)


def test_cli_dispatches_each_environment_in_its_own_process(tmp_path, monkeypatch):
    from evals import run_swebench_evals as cli
    images = _images(tmp_path, monkeypatch)
    held = replace(CASE, instance_id="held", base_commit=BASE[CASE.repo]["holdout"][0])
    monkeypatch.setattr(cli, "load_swebench_instances", lambda path: [CASE, held])
    with patch.object(cli.subprocess, "run") as launch:
        assert cli.main(["run", "--verification-images", str(images), "--post-edit-verification", "observe",
                         "--verifier", "none", "--output", str(tmp_path)]) == 0
    assert launch.call_count == 2
    assert {call.args[0][-1] for call in launch.call_args_list} == {"fixture", "held"}
    assert {call.args[0][-3] for call in launch.call_args_list} == {
        str(tmp_path / split / "django") for split in ("dev", "holdout")}


@pytest.mark.skipif(not IMAGES, reason="requires locally built verification images")
def test_passing_test_importing_another_copy_has_no_source_proof(tmp_path):
    image = json.loads(Path(IMAGES).read_text())["sympy"]
    runtime, ctx = _sandbox(tmp_path, image)
    (Path(ctx.workspace_root) / "test_shadow.py").write_text("""
from pathlib import Path
import sys
Path('/tmp/app.py').write_text('def value(): return 1')
sys.path.insert(0, '/tmp')
import app

def test_value():
    assert app.__file__ == '/tmp/app.py'
    assert app.value() == 1
""")
    runtime.write_file(context=ctx, path="app.py", content="def value(): return 2",
                       expected_sha256=sha256(b"a=1").hexdigest())
    result = runtime.run_command(context=ctx, command="python -m pytest -q test_shadow.py")
    assert result["exit_code"] == 0 and "1 passed" in result["stdout"]
    assert not ctx.source_trace.sources and "COGENT_" not in result["stderr"]
    assert runtime.changed_files(context=ctx) == ["app.py"]
