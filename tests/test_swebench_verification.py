from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_agent_platform.cogent.verification.contract import export_digest
from ai_agent_platform.cogent.verification.models import Policy
from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.swebench import (
    build_swebench_report, compare_swebench_reports, grade_swebench_trial, load_swebench_instances,
    render_swebench_markdown_report,
)
from ai_agent_platform.evaluation.swebench_runner import (
    _extract_patch_for_agent, _write_official_submissions, verify_swebench_run,
)
from evals.run_swebench_evals import build_parser

DATA = Path(__file__).resolve().parents[1] / "evals/swebench/sample_instances.json"
CASE = load_swebench_instances(DATA)[0]


def grade(rep, resolved, *, status="completed", route="matched", local=None):
    return grade_swebench_trial(
        trial_id=f"trial_{rep}", repetition=rep, instance=CASE, execution_status=status,
        route_status=route, profile="locked", model_patch=CASE.patch, status_body={},
        model_attempts=[{"total_tokens": 100 * rep, "status": "completed"}],
        end_to_end_ms=1000, billing_override_usd=0.1, verification_v1=local,
        outcome={"resolved": resolved, "measurement_status": "measured",
                 "verifier_mode": "official_swebench", "failure_bucket": "resolved" if resolved else "failed"},
    )


def report(mode, grades, reps=2):
    policy = asdict(Policy(mode, allow_execution=True))
    return build_swebench_report(
        run_id=mode, manifest={
            "model": "constant", "instance_ids": [CASE.instance_id], "repetitions": reps,
            "post_edit_verification": mode, "verification_policy": policy,
            "verification_policy_hash": content_hash(policy), "case_timeout_seconds": 480,
            "environment": {"source_hash": "a"},
        }, trial_grades=grades,
    )


def test_independent_results_pair_by_repetition_and_include_all_costs():
    v = dict(schema=1, verdict="passed", reason="matched", supported_change=True, had_post_edit_failure=True,
             repaired=True, interventions=1, extra_requests=3, extra_tools=2)
    b = report("observe", [grade(1, True), grade(2, False)])
    c = report("enforce", [grade(2, True, local=v), grade(1, False, local=v)])
    metrics = c["verification_v1"]
    assert metrics["false_pass_rate"] == 0.5
    assert metrics["false_pass_trials"] == ["trial_1"]
    assert metrics["repair_rate"] == 1 and metrics["repaired_official_passes"] == 1
    assert metrics["interventions"] == 2 and metrics["extra_requests"] == 6
    assert metrics["untracked_interventions"] == 2 and metrics["tracked_interventions"] == 0
    assert metrics["repair_after_intervention_rate"] is None
    assert metrics["agent_usd_per_delivery"] == 0.2
    assert b["verification_v1"]["effective_verification_rate"] is None
    assert "N/A" in render_swebench_markdown_report(b)
    comparison = compare_swebench_reports(c, b)
    assert comparison["status"] == "comparable"
    assert comparison["outcome_comparison"]["newly_resolved_ids"] == []
    delta = comparison["verification_v1"]
    assert delta["patch_scoring_complete"]
    assert delta["new_deliveries"][0]["repetition"] == 2
    assert delta["regressions"][0]["repetition"] == 1
    assert delta["current"]["total_tokens"] == 300 and delta["current"]["agent_usd"] == 0.2


def test_non_delivery_keeps_the_official_outcome_separate():
    results = report("observe", [grade(1, True, status="timed_out"), grade(2, True, status="partial"),
                                 grade(3, True, route="mismatch")], reps=3)
    v = results["verification_v1"]
    assert v["timed_out_official_passes"] == 1
    assert v["official_resolved"] == v["official_scored"] == 3
    assert v["delivery_rate"] == 0 and v["agent_usd_per_delivery"] is None


def test_missing_trial_and_config_drift_block_pairing():
    partial = report("observe", [grade(1, False)])
    complete = report("enforce", [grade(1, True), grade(2, True)])
    assert partial["verification_v1"]["patch_missing"] == {"missing_trial": 1}
    assert compare_swebench_reports(complete, partial)["status"] == "incomparable"
    for key, value in [("environment", {"source_hash": "b"}), ("case_timeout_seconds", 400), ("model", "changed"),
                       ("classifier_version", "verification-v2")]:
        changed = {**complete, "manifest": {**complete["manifest"], key: value}}
        assert compare_swebench_reports(complete, changed)["reason"] == key + "_mismatch"
    with pytest.raises(ValueError, match="duplicate"):
        report("observe", [grade(1, True), grade(1, True)])


def test_cli_default_and_modes():
    parser = build_parser()
    args = ["run", "--output", "/tmp/out"]
    assert parser.parse_args(args).post_edit_verification == "off"
    for mode in ("observe", "enforce"):
        assert parser.parse_args(args + ["--post-edit-verification", mode]).post_edit_verification == mode
    with pytest.raises(SystemExit):
        parser.parse_args(args + ["--post-edit-verification", "unsafe"])


def test_offline_regrade_never_rewrites_original_or_invents_new_proofs(tmp_path):
    manifest = {"instance_ids": [CASE.instance_id], "repetitions": 1, "verifier_mode": "official_swebench"}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "report.json").write_text("original")
    trials = tmp_path / "trials"
    trials.mkdir()
    artifact = dict(instance_id=CASE.instance_id, trial_id="t1", manifest_hash=content_hash(manifest),
                    profile="locked", route_status="matched", execution_status="timed_out", model_patch=CASE.patch)
    frozen = json.dumps({**artifact, "artifact_hash": content_hash(artifact)})
    path = trials / "t1.artifact.json"
    path.write_text(frozen)
    official = tmp_path / "official.json"
    official.write_text(json.dumps({"resolved_ids": [CASE.instance_id]}))
    graded = verify_swebench_run(run_dir=tmp_path, dataset_path=DATA, official_report_path=official,
                                 verifier_timeout_seconds=900)
    assert graded["manifest"]["verifier_timeout_seconds"] == 900
    assert graded["manifest"]["grading_source_hash"]
    assert graded["verification_v1"]["unknown"] == graded["verification_v1"]["timed_out_official_passes"] == 1
    assert path.read_text() == frozen and (tmp_path / "report.json").read_text() == "original"
    assert (tmp_path / "regrades" / graded["report_hash"] / "report.json").exists()
    (tmp_path / "manifest.json").write_text(json.dumps({**manifest, "model": "drift"}))
    with pytest.raises(ValueError, match="manifest integrity"):
        verify_swebench_run(run_dir=tmp_path, dataset_path=DATA, official_report_path=official)


def test_offline_capture_detects_export_drift(tmp_path):
    snapshot = {"baseline_digest": "base", "changed_files": []}
    digest = export_digest(snapshot)
    snapshot["changed_files"] = ["changed.py"]
    snapshot["patch"] = "diff"
    runtime = SimpleNamespace(_actor=lambda _: None, _base_tool_context=lambda *a, **kw: None,
                              _execution_workspace_runtime=SimpleNamespace(export_change_set=lambda _: snapshot))
    agent = SimpleNamespace(context_snapshot=SimpleNamespace(execution_workspace=SimpleNamespace()))
    patch, capture = _extract_patch_for_agent(query_service=SimpleNamespace(_runtime=runtime), agent=agent,
                                              repo_dir=tmp_path, base_sha="base", expected_digest=digest)
    assert (patch, capture) == ("diff", "stale_at_capture")


def test_official_repetitions_use_distinct_submissions_and_scores(tmp_path):
    iid = CASE.instance_id
    manifest = {"instance_ids": [iid], "repetitions": 2, "instance_metadata": {iid: CASE.public_metadata()}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "trials").mkdir()
    predictions = [dict(instance_id=iid, model_name_or_path="model", model_patch=p) for p in (CASE.patch, "")]
    _write_official_submissions(tmp_path, predictions, instance_ids=[iid], repetitions=2, dataset_name="subset",
                                run_id="bc", verifier_timeout_seconds=900)
    reports = []
    for rep, pred in enumerate(predictions, 1):
        folder = tmp_path / f"rep-{rep}"
        assert json.loads((folder / "predictions.jsonl").read_text()) == pred
        cmd = json.loads((folder / "official_harness_command.json").read_text())["command"]
        assert cmd[cmd.index("--timeout") + 1] == "900"
        assert cmd[cmd.index("--run_id") + 1] == f"bc_rep_{rep}"
        payload = dict(pred, repetition=rep, trial_id=f"t{rep}", manifest_hash=content_hash(manifest),
                       profile="locked", route_status="matched", execution_status="completed")
        artifact = tmp_path / "trials" / f"t{rep}.artifact.json"
        artifact.write_text(json.dumps({**payload, "artifact_hash": content_hash(payload)}))
        report_path = folder / "official.json"
        report_path.write_text(json.dumps({iid: {"resolved": rep == 1, "patch_is_None": rep == 2}}))
        reports.append(report_path)
    for invalid in (reports[:1], [reports[0], reports[0]]):
        with pytest.raises(ValueError, match="per repetition"):
            verify_swebench_run(run_dir=tmp_path, dataset_path=DATA, official_report_path=invalid)
    result = verify_swebench_run(run_dir=tmp_path, dataset_path=DATA, official_report_path=reports)
    assert {t["repetition"]: t["delivery_resolved"] for t in result["trials"]} == {1: True, 2: False}
    reports[0].write_text(json.dumps({iid: {"resolved": False, "infra_failure": True}}))
    partial = verify_swebench_run(run_dir=tmp_path, dataset_path=DATA, official_report_path=reports)
    assert partial["verification_v1"]["patch_missing"] == {"verifier_infra_error": 1}
    assert compare_swebench_reports(partial, result)["status"] == "incomparable"
