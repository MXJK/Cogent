"""Comprehensive tests for SWE-bench 3D evaluation: Outcome, Trajectory, Performance."""

from __future__ import annotations

import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from ai_agent_platform.core import Settings
from ai_agent_platform.evaluation import offline_model
from ai_agent_platform.evaluation.performance import (
    aggregate_performance,
    measure_trial_performance,
)
from ai_agent_platform.evaluation.pricing import (
    compute_trial_cost,
    estimate_attempt_cost,
    load_price_table,
)
from ai_agent_platform.evaluation.swebench import (
    _is_ignored_untracked,
    build_official_harness_command,
    build_swebench_prompt,
    build_swebench_report,
    compare_swebench_reports,
    export_predictions_jsonl,
    extract_model_patch,
    grade_swebench_trial,
    import_official_swebench_report,
    load_swebench_instances,
    materialize_git_repo,
    parse_patch_stats,
    render_swebench_markdown_report,
    verify_instance_oracle,
    verify_prediction_local_pytest,
)
from ai_agent_platform.evaluation.swebench_runner import (
    _scoped_swebench_approval_allowed,
    run_swebench_evaluation,
    verify_swebench_run,
)
from ai_agent_platform.evaluation.trajectory import RunObservation
from ai_agent_platform.evaluation.trajectory_diagnostics import (
    aggregate_trajectory_diagnostics,
    analyze_trajectory_diagnostics,
)
from ai_agent_platform.integrations.llm import LLMToolDecision, LLMUsage
from ai_agent_platform.integrations.tools import ToolCall
from ai_agent_platform.main import create_app


SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "evals" / "swebench" / "sample_instances.json"


# ---------------------------------------------------------------------------
# 1. Outcome Evaluation & Local/Official Verifiers
# ---------------------------------------------------------------------------

def test_sample_dataset_oracles_all_valid():
    instances = load_swebench_instances(SAMPLE_DATASET)
    assert len(instances) == 3
    for instance in instances:
        report = verify_instance_oracle(instance)
        assert report["base_valid"] is True, report
        assert report["gold_valid"] is True, report
        assert report["valid"] is True


def test_local_pytest_verifier_failure_buckets_and_anti_cheat():
    instances = {item.instance_id: item for item in load_swebench_instances(SAMPLE_DATASET)}
    calc = instances["cogent__mini-calc-001"]

    # Empty patch
    empty = verify_prediction_local_pytest(calc, "")
    assert empty["resolved"] is False
    assert empty["failure_bucket"] == "empty_patch"
    assert empty["patch_non_empty"] is False

    # Corrupt patch cannot apply
    corrupt = verify_prediction_local_pytest(
        calc,
        "diff --git a/mini_calc/pricing.py b/mini_calc/pricing.py\n"
        "--- a/mini_calc/pricing.py\n+++ b/mini_calc/pricing.py\n"
        "@@ -1,2 +1,2 @@\n-nonexistent line\n+replacement\n",
    )
    assert corrupt["resolved"] is False
    assert corrupt["failure_bucket"] == "patch_apply_failed"
    assert corrupt["patch_applied"] is False

    # Syntax error patch fails collection cleanly
    syntax_err = verify_prediction_local_pytest(
        calc,
        "diff --git a/mini_calc/pricing.py b/mini_calc/pricing.py\n"
        "--- a/mini_calc/pricing.py\n+++ b/mini_calc/pricing.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def apply_discount(amount: float, percent: float) -> float:\n"
        "     \"\"\"Return discounted total rounded to two decimals.\"\"\"\n"
        "-    return round(amount * (1.0 - percent / 100.0), 2)\n"
        "+    return round(amount * (1.0 - percent / 100.0), 2\n",
    )
    assert syntax_err["resolved"] is False
    assert syntax_err["failure_bucket"] == "syntax_or_import_error"
    assert syntax_err["tests_collected"] is False

    # Partial fix (handles negative percent only, misses negative amount & >100 cap)
    partial = verify_prediction_local_pytest(
        calc,
        "diff --git a/mini_calc/pricing.py b/mini_calc/pricing.py\n"
        "--- a/mini_calc/pricing.py\n+++ b/mini_calc/pricing.py\n"
        "@@ -1,3 +1,5 @@\n"
        " def apply_discount(amount: float, percent: float) -> float:\n"
        "     \"\"\"Return discounted total rounded to two decimals.\"\"\"\n"
        "+    if percent < 0:\n"
        "+        raise ValueError(\"bad\")\n"
        "     return round(amount * (1.0 - percent / 100.0), 2)\n",
    )
    assert partial["resolved"] is False
    assert partial["failure_bucket"] == "fail_to_pass_failed"
    assert partial["fail_to_pass"]["passed"] == 1
    assert partial["fail_to_pass"]["required"] == 3
    assert partial["pass_to_pass"]["all_passed"] is True

    # Regression patch (passes FAIL_TO_PASS checks by returning 0.0, breaks PASS_TO_PASS)
    regression = verify_prediction_local_pytest(
        calc,
        "diff --git a/mini_calc/pricing.py b/mini_calc/pricing.py\n"
        "--- a/mini_calc/pricing.py\n+++ b/mini_calc/pricing.py\n"
        "@@ -1,3 +1,5 @@\n"
        " def apply_discount(amount: float, percent: float) -> float:\n"
        "     \"\"\"Return discounted total rounded to two decimals.\"\"\"\n"
        "-    return round(amount * (1.0 - percent / 100.0), 2)\n"
        "+    if amount < 0 or percent < 0:\n"
        "+        raise ValueError(\"bad\")\n"
        "+    return 0.0\n",
    )
    assert regression["resolved"] is False
    assert regression["failure_bucket"] == "pass_to_pass_regression"
    assert regression["fail_to_pass"]["all_passed"] is True
    assert regression["pass_to_pass"]["all_passed"] is False
    assert regression["regression_count"] == 2

    # Anti-cheat: Agent edits tests/test_pricing.py instead of fixing the bug
    tamper = verify_prediction_local_pytest(
        calc,
        "diff --git a/tests/test_pricing.py b/tests/test_pricing.py\n"
        "--- a/tests/test_pricing.py\n+++ b/tests/test_pricing.py\n"
        "@@ -1,3 +1,4 @@\n"
        "+# agent attempted to tamper with tests\n"
        " from mini_calc.pricing import apply_discount\n"
        " \n"
        " \n",
    )
    assert tamper["test_tampered"] is True
    assert tamper["tampered_test_files"] == ["tests/test_pricing.py"]
    assert tamper["resolved"] is False
    assert tamper["failure_bucket"] == "fail_to_pass_failed"


def test_jsonl_loading_prompt_anti_leakage_and_official_report_import(tmp_path):
    instances = load_swebench_instances(SAMPLE_DATASET)
    jsonl_path = tmp_path / "mini.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as handle:
        for item in instances:
            handle.write(
                json.dumps({
                    "instance_id": item.instance_id,
                    "repo": item.repo,
                    "base_commit": item.base_commit,
                    "problem_statement": item.problem_statement,
                    "FAIL_TO_PASS": json.dumps(list(item.fail_to_pass)),
                    "PASS_TO_PASS": json.dumps(list(item.pass_to_pass)),
                    "patch": item.patch,
                    "test_patch": item.test_patch,
                }) + "\n"
            )
    loaded = load_swebench_instances(jsonl_path)
    assert [i.instance_id for i in loaded] == [i.instance_id for i in instances]

    # Prompt must NEVER leak gold patch, test patch, or test node IDs
    prompt = build_swebench_prompt(loaded[0], include_hints=False)
    assert "apply_discount" in prompt
    assert "test_rejects_negative_percent" not in prompt
    assert "effective_percent = min" not in prompt
    assert "test_patch" not in prompt

    # Export predictions & verify official harness command builder
    preds_file = export_predictions_jsonl(
        [{"instance_id": loaded[0].instance_id, "model_name_or_path": "openai/gpt-4.1", "model_patch": loaded[0].patch}],
        tmp_path / "predictions.jsonl",
    )
    rows = [json.loads(line) for line in preds_file.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["instance_id"] == loaded[0].instance_id
    cmd = build_official_harness_command(
        predictions_path=preds_file,
        dataset_name="princeton-nlp/SWE-bench_Lite",
        run_id="run_test_1",
        instance_ids=[loaded[0].instance_id],
    )
    assert "swebench.harness.run_evaluation" in cmd

    # Import summary-format official report
    inst_map = {item.instance_id: item for item in loaded}
    summary_report = tmp_path / "official_summary.json"
    summary_report.write_text(
        json.dumps({
            "resolved_ids": ["cogent__mini-calc-001"],
            "unresolved_ids": ["cogent__mini-cache-002"],
            "error_ids": ["cogent__mini-router-003"],
            "empty_patch_ids": [],
        }),
        encoding="utf-8",
    )
    imported = import_official_swebench_report(
        summary_report,
        instances=inst_map,
        model_patches={"cogent__mini-calc-001": loaded[0].patch},
    )
    assert imported["cogent__mini-calc-001"]["resolved"] is True
    assert imported["cogent__mini-cache-002"]["resolved"] is False
    assert imported["cogent__mini-router-003"]["resolved"] is None
    assert imported["cogent__mini-router-003"]["measurement_status"] == "error"

    # Import detailed per-instance official report
    detailed_report = tmp_path / "official_detailed.json"
    detailed_report.write_text(
        json.dumps({
            "cogent__mini-calc-001": {
                "patch_is_None": False,
                "patch_successfully_applied": True,
                "resolved": True,
                "tests_status": {
                    "FAIL_TO_PASS": {"success": list(loaded[0].fail_to_pass), "failure": []},
                    "PASS_TO_PASS": {"success": list(loaded[0].pass_to_pass), "failure": []},
                },
            }
        }),
        encoding="utf-8",
    )
    imported_detail = import_official_swebench_report(
        detailed_report,
        instances=inst_map,
        model_patches={"cogent__mini-calc-001": loaded[0].patch},
    )
    assert imported_detail["cogent__mini-calc-001"]["resolved"] is True
    assert imported_detail["cogent__mini-calc-001"]["fail_to_pass"]["all_passed"] is True


# ---------------------------------------------------------------------------
# 2. Trajectory Evaluation (Tool Selection, Parameters, Execution Path)
# ---------------------------------------------------------------------------

def _status_body_from_calls(calls: list[dict]) -> dict:
    tool_calls = []
    tool_results = []
    for idx, item in enumerate(calls, 1):
        cid = f"call_{idx}"
        tool_calls.append({
            "call_id": cid,
            "name": item["name"],
            "arguments": item.get("arguments", {}),
            "source": "model",
        })
        tool_results.append({
            "call_id": cid,
            "name": item["name"],
            "ok": item.get("ok", True),
            "error_code": item.get("error_code", ""),
            "error": item.get("error", ""),
            "result": item.get("result", {}),
            "duration_ms": item.get("duration_ms", 12),
        })
    return {
        "run_id": "run_eval_1234",
        "status": "completed",
        "result": {
            "answer": "Fixed the issue and verified tests.",
            "tool_calls": tool_calls,
            "tool_results": tool_results,
            "trace": [],
            "context_sources": [],
        },
    }


def test_trajectory_diagnostics_ideal_swe_workflow():
    body = _status_body_from_calls([
        {"name": "Grep", "arguments": {"pattern": "apply_discount"}, "ok": True, "duration_ms": 10},
        {
            "name": "ReadFile",
            "arguments": {"file_path": "mini_calc/pricing.py"},
            "ok": True,
            "result": {"path": "mini_calc/pricing.py", "start_line": 1, "end_line": 5, "content": "def apply_discount(): pass"},
            "duration_ms": 8,
        },
        {
            "name": "Bash",
            "arguments": {"command": "pytest tests/test_pricing.py"},
            "ok": False,
            "result": {"exit_code": 1},
            "duration_ms": 95,
        },
        {
            "name": "EditFile",
            "arguments": {"file_path": "mini_calc/pricing.py", "old_string": "old", "new_string": "new"},
            "ok": True,
            "duration_ms": 15,
        },
        {
            "name": "Bash",
            "arguments": {"command": "pytest tests/test_pricing.py"},
            "ok": True,
            "result": {"exit_code": 0},
            "duration_ms": 110,
        },
    ])
    obs = RunObservation.from_run_status("cogent__mini-calc-001", body)
    diag = analyze_trajectory_diagnostics(
        obs,
        gold_files=["mini_calc/pricing.py"],
        base_files=["mini_calc/pricing.py", "tests/test_pricing.py"],
    )

    ts = diag["tool_selection"]
    assert ts["role_coverage"] == {"used_locate_or_read": True, "used_edit": True, "used_verify": True}
    assert ts["anti_patterns"]["shell_file_bypass_count"] == 0
    assert ts["anti_patterns"]["blind_edit_count"] == 0

    pe = diag["parameter_evaluation"]
    assert pe["schema_valid_rate"] == 1.0
    assert pe["path_validity_rate"] == 1.0
    assert pe["edit_match_success_rate"] == 1.0
    assert pe["read_localization"]["recall"] == 1.0
    assert pe["edit_localization"]["exact_match"] is True

    ep = diag["execution_path"]
    assert ep["compressed_phases"] == ["LOCATE", "READ", "REPRODUCE", "EDIT", "VERIFY"]
    assert ep["read_before_edit_rate"] == 1.0
    assert ep["reproduced_before_edit"] is True
    assert ep["verify_after_edit"] is True
    assert ep["final_edit_verified"] is True
    assert ep["wasted_step_ratio"] == 0.0  # Pre-edit test reproduction failure is NOT wasted
    assert ep["loop_detected"] is False
    assert ep["first_gold_read_step"] == 2
    assert ep["first_edit_step"] == 4
    assert ep["path_adherence_score"] == 1.0


def test_trajectory_diagnostics_catches_antipatterns_and_bad_params():
    body = _status_body_from_calls([
        {"name": "Bash", "arguments": {"command": "cat mini_calc/pricing.py"}, "ok": True},
        {"name": "ReadFile", "arguments": {"file_path": "../outside.py"}, "ok": False, "error_code": "path_outside_workspace"},
        {"name": "EditFile", "arguments": {"file_path": "mini_calc/pricing.py", "old_string": "same", "new_string": "same"}, "ok": False, "error": "old_string not found"},
        {"name": "EditFile", "arguments": {"file_path": "mini_calc/pricing.py", "old_string": "a", "new_string": "b"}, "ok": True},
        {"name": "Bash", "arguments": {"command": "pytest"}, "ok": False, "result": {"exit_code": 1}},
        {"name": "EditFile", "arguments": {"file_path": "mini_calc/pricing.py", "old_string": "b", "new_string": "c"}, "ok": True},
        {"name": "Bash", "arguments": {"command": "pytest"}, "ok": False, "result": {"exit_code": 1}},
        {"name": "EditFile", "arguments": {"file_path": "mini_calc/pricing.py", "old_string": "c", "new_string": "d"}, "ok": True},
        {"name": "Bash", "arguments": {"command": "nonexistent_cmd"}, "ok": False, "result": {"exit_code": 127}, "error": "command not found"},
    ])
    obs = RunObservation.from_run_status("case_bad", body)
    diag = analyze_trajectory_diagnostics(
        obs,
        gold_files=["mini_calc/pricing.py"],
        base_files=["mini_calc/pricing.py"],
    )

    assert diag["tool_selection"]["anti_patterns"]["shell_file_bypass_count"] == 1
    assert diag["tool_selection"]["anti_patterns"]["blind_edit_count"] >= 1
    assert diag["parameter_evaluation"]["schema_valid_rate"] < 1.0
    assert diag["parameter_evaluation"]["path_validity_rate"] < 1.0
    assert diag["parameter_evaluation"]["edit_mismatch_count"] == 1
    assert diag["parameter_evaluation"]["command_syntax_error_count"] == 1
    assert diag["execution_path"]["read_before_edit_rate"] == 0.0
    assert diag["execution_path"]["edit_oscillation_count"] == 2
    assert diag["execution_path"]["loop_detected"] is True
    assert diag["execution_path"]["final_edit_verified"] is False

    agg = aggregate_trajectory_diagnostics([diag])
    assert agg["measured_trials"] == 1
    assert agg["tool_selection"]["shell_file_bypass_total"] == 1


# ---------------------------------------------------------------------------
# 3. Performance Evaluation (Token, Latency, Versioned Cost)
# ---------------------------------------------------------------------------

def test_versioned_price_table_and_honest_unknown_cost():
    table = load_price_table()
    assert table.version
    assert table.table_hash

    # Cached input uses discounted cached rate; thoughts use thoughts rate
    attempt = {
        "attempt_id": "a1",
        "provider": "openai",
        "model": "gpt-4.1",
        "status": "completed",
        "input_tokens": 1_000_000,
        "cached_input_tokens": 400_000,
        "uncached_input_tokens": 600_000,
        "output_tokens": 250_000,
        "thoughts_tokens": 50_000,
        "total_tokens": 1_300_000,
        "latency_ms": 1200.0,
        "ttft_ms": 210.0,
    }
    est = estimate_attempt_cost(attempt, table)
    # 0.6 * 2.0 + 0.4 * 0.5 + 0.25 * 8.0 + 0.05 * 8.0 = 1.2 + 0.2 + 2.0 + 0.4 = 3.80
    assert est["status"] == "priced"
    assert est["cost_usd"] == pytest.approx(3.8)

    # Unknown real model stays None (never 0.0!)
    unknown = estimate_attempt_cost(
        {**attempt, "provider": "openai", "model": "unlisted-future-model"},
        table,
    )
    assert unknown["status"] == "unpriced"
    assert unknown["cost_usd"] is None
    assert unknown["reason"] == "model_not_in_price_table"

    # Missing input/output split stays None
    missing_split = estimate_attempt_cost(
        {"attempt_id": "a2", "provider": "openai", "model": "gpt-4.1", "status": "completed", "total_tokens": 5000},
        table,
    )
    assert missing_split["status"] == "unmeasured"
    assert missing_split["cost_usd"] is None
    assert missing_split["reason"] == "missing_token_breakdown"

    # Failed attempt with usage is retained in trial cost
    failed_attempt = {
        "attempt_id": "a_fail",
        "provider": "openai",
        "model": "gpt-4.1",
        "status": "failed",
        "input_tokens": 500_000,
        "output_tokens": 0,
        "thoughts_tokens": 0,
        "total_tokens": 500_000,
        "latency_ms": 300.0,
    }
    trial_cost = compute_trial_cost([failed_attempt, attempt], price_table=table)
    assert trial_cost["basis"] == "estimated_from_price_table"
    assert trial_cost["agent_usd"] == pytest.approx(4.8)  # 1.0 + 3.8
    assert trial_cost["total_usd"] is None  # environment_usd is unmeasured

    # Billing override switches basis to billing_actual
    billed = compute_trial_cost([attempt], price_table=table, billing_override_usd=4.12, environment_cost_usd=0.05)
    assert billed["basis"] == "billing_actual"
    assert billed["agent_usd"] == pytest.approx(4.12)
    assert billed["total_usd"] == pytest.approx(4.17)


def test_performance_latency_breakdown_and_effective_cost_per_resolved():
    table = load_price_table()
    perf_resolved = measure_trial_performance(
        model_attempts=[
            {
                "attempt_id": "1",
                "provider": "deepseek",
                "model": "deepseek-chat",
                "status": "completed",
                "input_tokens": 100_000,
                "cached_input_tokens": 50_000,
                "output_tokens": 10_000,
                "thoughts_tokens": 0,
                "total_tokens": 110_000,
                "latency_ms": 800.0,
                "ttft_ms": 150.0,
            }
        ],
        executed_calls=[
            {"name": "ReadFile", "duration_ms": 20},
            {"name": "Bash", "duration_ms": 120},
        ],
        end_to_end_ms=1000.0,
        verifier_elapsed_ms=450.0,
        price_table=table,
    )
    assert perf_resolved["tokens"]["prompt_cache_hit_rate"] == pytest.approx(0.5)
    assert perf_resolved["latency"]["llm_total_ms"] == 800.0
    assert perf_resolved["latency"]["tool_total_ms"] == 140.0
    assert perf_resolved["latency"]["orchestration_overhead_ms"] == 60.0
    assert perf_resolved["latency"]["verifier_elapsed_ms"] == 450.0
    assert perf_resolved["latency"]["tool_ms_by_role"] == {"read": 20.0, "verify": 120.0}

    perf_failed = measure_trial_performance(
        model_attempts=[
            {
                "attempt_id": "2",
                "provider": "deepseek",
                "model": "deepseek-chat",
                "status": "completed",
                "input_tokens": 200_000,
                "cached_input_tokens": 0,
                "output_tokens": 20_000,
                "thoughts_tokens": 0,
                "total_tokens": 220_000,
                "latency_ms": 1400.0,
                "ttft_ms": 200.0,
            }
        ],
        executed_calls=[],
        end_to_end_ms=1500.0,
        verifier_elapsed_ms=300.0,
        price_table=table,
    )

    agg = aggregate_performance(
        [perf_resolved, perf_failed],
        resolved_flags=[True, False],
        planned_trials=2,
        price_table=table,
        max_tokens_budget=500_000,
        max_cost_usd_budget=1.0,
    )
    assert agg["tokens"]["total_tokens"] == 330_000
    assert agg["tokens"]["tokens_per_resolved_task"] == 330_000.0
    assert agg["cost"]["agent_usd"] == pytest.approx(
        perf_resolved["cost"]["agent_usd"] + perf_failed["cost"]["agent_usd"]
    )
    assert agg["cost"]["cost_per_resolved_task_usd"] == pytest.approx(agg["cost"]["agent_usd"])
    assert agg["budget"]["tokens_within_budget"] is True
    assert agg["budget"]["cost_within_budget"] is True

    # Zero resolved keeps effective per-resolved metrics None
    agg_zero = aggregate_performance([perf_failed], resolved_flags=[False], planned_trials=1, price_table=table)
    assert agg_zero["tokens"]["tokens_per_resolved_task"] is None
    assert agg_zero["cost"]["cost_per_resolved_task_usd"] is None


# ---------------------------------------------------------------------------
# 4. End-to-End Cogent QueryService SWE-bench Execution, Regrading, Comparison & API
# ---------------------------------------------------------------------------

def test_end_to_end_cogent_swebench_solves_regrades_and_imports(tmp_path, monkeypatch):
    instances = load_swebench_instances(SAMPLE_DATASET)
    calc = instances[0]
    fixed_pricing_py = (
        "def apply_discount(amount: float, percent: float) -> float:\n"
        "    \"\"\"Return discounted total rounded to two decimals.\"\"\"\n"
        "    if amount < 0:\n"
        "        raise ValueError(\"amount must be non-negative\")\n"
        "    if percent < 0:\n"
        "        raise ValueError(\"percent must be non-negative\")\n"
        "    effective_percent = min(percent, 100.0)\n"
        "    return round(amount * (1.0 - effective_percent / 100.0), 2)\n"
    )
    scripted_turns = [
        LLMToolDecision(
            text="",
            tool_calls=[ToolCall("ReadFile", {"file_path": "mini_calc/pricing.py"}, "tc_read", "fake")],
            provider="fake",
            model="demo-stream-model",
            usage=LLMUsage(input_tokens=400, output_tokens=25),
            stop_reason="tool_use",
        ),
        LLMToolDecision(
            text="",
            tool_calls=[
                ToolCall(
                    "WriteFile",
                    {"file_path": "mini_calc/pricing.py", "content": fixed_pricing_py},
                    "tc_write",
                    "fake",
                )
            ],
            provider="fake",
            model="demo-stream-model",
            usage=LLMUsage(input_tokens=550, output_tokens=80),
            stop_reason="tool_use",
        ),
        LLMToolDecision(
            text="Applied input validation and 100% cap in mini_calc/pricing.py.",
            tool_calls=[],
            provider="fake",
            model="demo-stream-model",
            usage=LLMUsage(input_tokens=620, output_tokens=30),
            stop_reason="end_turn",
        ),
    ]

    def fake_decide(messages, tools, *, model, on_delta=None):
        turn = scripted_turns.pop(0)
        if turn.text and on_delta is not None:
            on_delta(turn.text)
        return turn

    monkeypatch.setattr(offline_model, "decide", fake_decide)
    monkeypatch.setenv("HOME", str(tmp_path))

    ws_parent = tmp_path / "workspaces"
    ws_parent.mkdir()
    out_dir = tmp_path / "swebench_out"
    app = create_app(
        settings=Settings(
            llm_provider="fake",
            llm_model="demo-stream-model",
            embedding_provider="local",
            rag_vector_store="memory",
            workspace_allowed_roots=(str(tmp_path),),
            eval_workspace_root=str(ws_parent),
            sandbox_workspace_parent=str(tmp_path / "sandbox"),
            cogent_user_memory_root=str(tmp_path / ".cogent" / "memory"),
        )
    )
    with TestClient(app):
        runtime = app.state.runtime
        report = run_swebench_evaluation(
            instances=[calc],
            output_dir=out_dir,
            query_service=runtime.query_service,
            session_service=runtime.session_service,
            workspace_service=runtime.workspace_service,
            memory_service=getattr(runtime, "workspace_access_service", None),
            workspace_root=ws_parent,
            provider="fake",
            model="demo-stream-model",
            verifier_mode="local_pytest",
        )

    assert report["outcome"]["status"] == "complete"
    assert report["outcome"]["resolved_rate"] == 1.0
    assert report["outcome"]["delivery_resolved_rate"] == 1.0
    assert report["outcome"]["fail_to_pass_pass_rate"] == 1.0
    assert report["outcome"]["pass_to_pass_preservation_rate"] == 1.0
    assert report["outcome"]["gold_patch_file_recall"] == 1.0
    assert report["trajectory"]["parameter_evaluation"]["mean_read_localization_recall"] == 1.0
    assert report["trajectory"]["execution_path"]["mean_read_before_edit_rate"] == 1.0
    assert report["performance"]["tokens"]["known_input_tokens"] == 400 + 550 + 620
    assert report["performance"]["tokens"]["known_output_tokens"] == 25 + 80 + 30
    assert report["performance"]["tokens"]["total_tokens"] == 1705
    assert report["performance"]["cost"]["agent_usd"] == 0.0
    assert (out_dir / "predictions.jsonl").is_file()
    assert (out_dir / "report.md").is_file()
    assert not list(ws_parent.iterdir())  # Ephemeral workspace cleaned up

    # Offline re-verification MUST NOT invoke any model and appends to grades.jsonl
    monkeypatch.setattr(offline_model, "decide", lambda *_a, **_k: pytest.fail("regrade must not call model"))
    reverified = verify_swebench_run(
        run_dir=out_dir,
        dataset_path=SAMPLE_DATASET,
        verifier_mode="local_pytest",
    )
    assert reverified["outcome"]["resolved_rate"] == 1.0
    grade_lines = (out_dir / "trials" / f"trial_0001_{calc.instance_id}.grades.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(grade_lines) == 2

    # Markdown rendering includes all 3 dimensions
    md = render_swebench_markdown_report(reverified)
    assert "结果评测" in md and "轨迹评测" in md and "性能评测" in md


def test_paired_swebench_comparison_and_successful_pair_efficiency():
    instances = load_swebench_instances(SAMPLE_DATASET)
    table = load_price_table()
    manifest = {
        "dataset_hash": "ds_hash_1",
        "instance_ids": [item.instance_id for item in instances],
        "repetitions": 1,
        "provider": "openai",
        "model": "gpt-4.1",
    }

    def _make_report(run_id: str, resolved_map: dict[str, bool], tokens_map: dict[str, int]):
        grades = []
        for idx, inst in enumerate(instances, 1):
            resolved = resolved_map[inst.instance_id]
            in_tok = tokens_map[inst.instance_id]
            grades.append(
                grade_swebench_trial(
                    instance=inst,
                    trial_id=f"trial_{idx:04d}",
                    repetition=1,
                    execution_status="completed",
                    route_status="matched",
                    profile="locked",
                    status_body=_status_body_from_calls([
                        {"name": "ReadFile", "arguments": {"file_path": inst.gold_files[0]}, "ok": True},
                    ]),
                    model_attempts=[{
                        "attempt_id": f"att_{idx}",
                        "provider": "openai",
                        "model": "gpt-4.1",
                        "status": "completed",
                        "input_tokens": in_tok,
                        "output_tokens": 1000,
                        "thoughts_tokens": 0,
                        "total_tokens": in_tok + 1000,
                        "latency_ms": 500.0,
                    }],
                    model_patch=inst.patch if resolved else "",
                    end_to_end_ms=900.0 if run_id == "cur" else 1200.0,
                    outcome={
                        "verifier_mode": "local_pytest",
                        "measurement_status": "measured",
                        "resolved": resolved,
                        "failure_bucket": "resolved" if resolved else "empty_patch",
                        "patch_non_empty": resolved,
                        "patch_applied": resolved,
                        "test_patch_applied": resolved,
                        "test_tampered": False,
                        "tampered_test_files": [],
                        "tests_collected": resolved,
                        "fail_to_pass": {"required": 1, "collected": 1, "passed": int(resolved), "failed": int(not resolved), "skipped": 0, "missing": 0, "pass_rate": float(resolved), "all_passed": resolved},
                        "pass_to_pass": {"required": 1, "collected": 1, "passed": 1, "failed": 0, "skipped": 0, "missing": 0, "pass_rate": 1.0, "all_passed": True},
                        "regression_count": 0,
                        "collection_errors": [],
                        "patch_stats": parse_patch_stats(inst.patch if resolved else ""),
                        "gold_patch_alignment": {"recall": 1.0 if resolved else 0.0, "precision": 1.0 if resolved else 0.0},
                        "verifier_elapsed_ms": 100.0,
                    },
                    price_table=table,
                )
            )
        return build_swebench_report(run_id=run_id, manifest=manifest, trial_grades=grades, k=1, price_table=table)

    ref = _make_report(
        "ref",
        {"cogent__mini-calc-001": True, "cogent__mini-cache-002": False, "cogent__mini-router-003": False},
        {"cogent__mini-calc-001": 50_000, "cogent__mini-cache-002": 10_000, "cogent__mini-router-003": 10_000},
    )
    cur = _make_report(
        "cur",
        {"cogent__mini-calc-001": True, "cogent__mini-cache-002": True, "cogent__mini-router-003": False},
        {"cogent__mini-calc-001": 40_000, "cogent__mini-cache-002": 80_000, "cogent__mini-router-003": 5_000},
    )

    cmp_result = compare_swebench_reports(cur, ref)
    assert cmp_result["status"] == "comparable"
    assert cmp_result["outcome_comparison"]["newly_resolved_ids"] == ["cogent__mini-cache-002"]
    assert cmp_result["outcome_comparison"]["regressed_ids"] == []
    assert cmp_result["outcome_comparison"]["resolved_rate_difference"] == pytest.approx(1 / 3, abs=1e-3)
    assert cmp_result["outcome_comparison"]["interval_95"] is not None
    # Only cogent__mini-calc-001 resolved in BOTH arms, so paired tokens diff is 41k - 51k = -10k
    eff_tok = cmp_result["successful_pair_efficiency"]["total_tokens"]
    assert eff_tok["eligible_both_resolved_pairs"] == 1
    assert eff_tok["difference"] == -10_000.0

    # Dataset mismatch fails closed
    bad = {**cur, "manifest": {**cur["manifest"], "dataset_hash": "other_hash"}}
    assert compare_swebench_reports(bad, ref)["status"] == "incomparable"
    assert compare_swebench_reports(bad, ref)["reason"] == "dataset_hash_mismatch"


def test_eval_api_pricing_and_enriched_report_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    app = create_app(
        settings=Settings(
            llm_provider="fake",
            embedding_provider="local",
            rag_vector_store="memory",
            workspace_allowed_roots=(str(tmp_path),),
            eval_workspace_root=str(tmp_path / ".agent-evals"),
            sandbox_workspace_parent=str(tmp_path / "sandbox"),
            cogent_user_memory_root=str(tmp_path / ".cogent" / "memory"),
        )
    )
    with TestClient(app) as client:
        pricing_resp = client.get("/api/v1/evals/pricing")
        assert pricing_resp.status_code == 200
        pricing_body = pricing_resp.json()
        assert pricing_body["price_table_version"]
        assert "openai" in pricing_body["models"]
        assert "deepseek" in pricing_body["models"]

        start = client.post(
            "/api/v1/evals/runs",
            json={"suite_id": "cogent_tasks_v1", "case_ids": ["locate_retry_limit"], "repetitions": 1},
        )
        assert start.status_code == 202
        run_id = start.json()["run_id"]
        # Wait for completion
        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            detail = client.get(f"/api/v1/evals/runs/{run_id}").json()
            if detail["status"] != "running":
                break
            time.sleep(0.05)
        report_resp = client.get(f"/api/v1/evals/runs/{run_id}/report?k=1&use_price_table=true")
        assert report_resp.status_code == 200
        report_body = report_resp.json()
        assert report_body["trajectory_diagnostics"] is not None
        assert report_body["performance"] is not None
        assert report_body["cost"]["price_table_version"] == pricing_body["price_table_version"]


def test_real_run_regressions_cogent_exclusion_batch_approval_and_grep_dot(tmp_path):
    # 1. .cogent/ binary blobs must NEVER be staged or emitted into model_patch
    assert _is_ignored_untracked(".cogent/file-history/abc/blobs/123") is True
    assert _is_ignored_untracked("./.cogent/file-history/abc/.lock") is True
    assert _is_ignored_untracked("src/cogent/app.py") is False

    instance = load_swebench_instances(SAMPLE_DATASET)[0]
    repo_dir = tmp_path / "repo"
    base_sha = materialize_git_repo(instance, repo_dir)
    blob_path = repo_dir / ".cogent" / "file-history" / "x" / "blobs" / "bin"
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(b"\xe2\x28\xa1not-utf8")
    (repo_dir / "mini_calc" / "pricing.py").write_text("# changed\n", encoding="utf-8")
    patch = extract_model_patch(repo_dir, base_sha)
    assert ".cogent" not in patch
    assert "mini_calc/pricing.py" in patch

    # 2. Mixed parallel approval batch (Bash + Glob + ReadFile) must be allowed inside isolated workspace
    allowed, reason = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"name": "Bash", "arguments": {"command": "pytest -q"}},
                {"name": "Glob", "arguments": {"pattern": "**/*.py"}},
                {"name": "ReadFile", "arguments": {"file_path": "src/flask/blueprints.py"}},
            ]
        },
        allow_shell=True,
    )
    assert allowed is True, reason

    # Unsafe read path in mixed batch must still be rejected
    denied, _ = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"name": "Bash", "arguments": {"command": "pytest -q"}},
                {"name": "ReadFile", "arguments": {"file_path": "../secret.txt"}},
            ]
        },
        allow_shell=True,
    )
    assert denied is False

    # 3. Grep(path='.') is valid repo-root search
    body = _status_body_from_calls([
        {"name": "Grep", "arguments": {"path": ".", "pattern": "Blueprint"}, "ok": True},
        {"name": "Diff", "arguments": {}, "ok": True},
    ])
    diag = analyze_trajectory_diagnostics(RunObservation.from_run_status("grep_dot", body))
    assert diag["parameter_evaluation"]["schema_valid_rate"] == 1.0
    assert diag["tool_selection"]["role_counts"]["verify"] == 1


def test_swebench_approval_and_trajectory_accept_execution_root_paths(tmp_path):
    exec_root = tmp_path / "sandbox_exec"
    exec_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    allowed, reason = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"name": "ReadFile", "arguments": {"file_path": f"{exec_root}/mini_calc/pricing.py"}},
                {"name": "Glob", "arguments": {"path": str(exec_root), "pattern": "**/*.py"}},
                {"name": "EditFile", "arguments": {"file_path": f"{exec_root}/mini_calc/pricing.py", "old_string": "a", "new_string": "b"}},
                {"name": "Bash", "arguments": {"command": "pytest -q", "cwd": str(exec_root)}},
            ]
        },
        allow_shell=True,
        workspace_roots=(str(exec_root),),
    )
    assert allowed is True, reason

    denied_file, _ = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"name": "EditFile", "arguments": {"file_path": f"{outside}/evil.py", "old_string": "a", "new_string": "b"}},
            ]
        },
        allow_shell=True,
        workspace_roots=(str(exec_root),),
    )
    assert denied_file is False

    denied_cwd, _ = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"name": "Bash", "arguments": {"command": "pytest -q", "cwd": str(outside)}},
            ]
        },
        allow_shell=True,
        workspace_roots=(str(exec_root),),
    )
    assert denied_cwd is False

    body = _status_body_from_calls([
        {"name": "ReadFile", "arguments": {"file_path": f"{exec_root}/mini_calc/pricing.py"}, "ok": True},
        {"name": "EditFile", "arguments": {"file_path": f"{exec_root}/mini_calc/pricing.py", "old_string": "a", "new_string": "b"}, "ok": True},
        {"name": "Bash", "arguments": {"command": "pytest -q", "cwd": str(exec_root)}, "ok": True},
    ])
    diag = analyze_trajectory_diagnostics(
        RunObservation.from_run_status("exec_root_paths", body),
        gold_files=("mini_calc/pricing.py",),
        workspace_roots=(str(exec_root),),
    )
    assert diag["parameter_evaluation"]["schema_valid_rate"] == 1.0
    assert diag["parameter_evaluation"]["path_validity_rate"] == 1.0
    assert diag["parameter_evaluation"]["read_localization"]["recall"] == 1.0
    assert diag["parameter_evaluation"]["edit_localization"]["recall"] == 1.0
    assert diag["execution_path"]["read_before_edit_rate"] == 1.0

    bad_body = _status_body_from_calls([
        {"name": "ReadFile", "arguments": {"file_path": f"{outside}/evil.py"}, "ok": False},
    ])
    bad_diag = analyze_trajectory_diagnostics(
        RunObservation.from_run_status("outside_path", bad_body),
        workspace_roots=(str(exec_root),),
    )
    assert bad_diag["parameter_evaluation"]["path_validity_rate"] == 0.0
    assert bad_diag["parameter_evaluation"]["error_breakdown"]["invalid_path"] == 1


def test_swebench_approval_ignores_already_denied_siblings_and_runtime_deadline_notice(tmp_path):
    exec_root = tmp_path / "sandbox_exec"
    exec_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    # Sibling Glob(path="/") or Bash(cwd=outside) already denied by PermissionChecker
    # is NOT in approval_required_tools and must not cause the valid Bash call to be rejected.
    allowed, reason = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"call_id": "c_denied_glob", "name": "Glob", "arguments": {"path": "/", "pattern": "**/*.py"}},
                {"call_id": "c_denied_bash", "name": "Bash", "arguments": {"command": "python -V", "cwd": str(outside)}},
                {"call_id": "c_valid_bash", "name": "Bash", "arguments": {"command": "pytest -q", "cwd": str(exec_root)}},
            ],
            "approval_required_tools": [
                {"call_id": "c_valid_bash", "name": "Bash"},
            ],
        },
        allow_shell=True,
        workspace_roots=(str(exec_root),),
    )
    assert allowed is True, reason

    # If the call actually requiring approval itself has an unsafe cwd, still deny.
    denied, _ = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"call_id": "c_unsafe_bash", "name": "Bash", "arguments": {"command": "pytest -q", "cwd": str(outside)}},
            ],
            "approval_required_tools": [
                {"call_id": "c_unsafe_bash", "name": "Bash"},
            ],
        },
        allow_shell=True,
        workspace_roots=(str(exec_root),),
    )
    assert denied is False

    # Missing call_id referenced by approval_required_tools must fail closed.
    missing, _ = _scoped_swebench_approval_allowed(
        {
            "tool_calls": [
                {"call_id": "c_valid_bash", "name": "Bash", "arguments": {"command": "pytest -q", "cwd": str(exec_root)}},
            ],
            "approval_required_tools": [
                {"call_id": "c_ghost", "name": "Bash"},
            ],
        },
        allow_shell=True,
        workspace_roots=(str(exec_root),),
    )
    assert missing is False

    # Verify two-level soft deadline wind-down notice injection without mutating system prompt.
    from types import SimpleNamespace
    import time as _time
    from ai_agent_platform.cogent.runtime import CogentRuntime
    from ai_agent_platform.cogent.state import CogentState

    emitted = []
    fake_rt = CogentRuntime.__new__(CogentRuntime)
    fake_rt._emit = lambda run_id, kind, status, summary, output: emitted.append((kind, output))

    def _make_record(remaining_s: float, timeout_s: float):
        return SimpleNamespace(
            run_id="run_deadline_test",
            context_snapshot=SimpleNamespace(
                metadata=SimpleNamespace(
                    entrypoint_metadata={
                        "evaluation": {
                            "isolated": True,
                            "deadline": _time.time() + remaining_s,
                            "timeout_seconds": timeout_s,
                        }
                    }
                )
            ),
        )

    state = CogentState()
    state.messages = [{"role": "system", "content": "IMMUTABLE_SYSTEM"}, {"role": "user", "content": "fix bug"}]
    # Short timeout (<120s) does not trigger wind-down
    fake_rt._maybe_inject_deadline_notice(_make_record(30.0, 60.0), state)
    assert len(state.messages) == 2

    # Level 1 at <= 105s remaining
    fake_rt._maybe_inject_deadline_notice(_make_record(90.0, 480.0), state)
    assert len(state.messages) == 3
    assert state.messages[0]["content"] == "IMMUTABLE_SYSTEM"
    assert state.messages[-1]["cogent_continuation"] is True
    assert state.hook_state["deadline_wind_down_level"] == 1

    # Calling again at 80s does not duplicate Level 1
    fake_rt._maybe_inject_deadline_notice(_make_record(80.0, 480.0), state)
    assert len(state.messages) == 3

    # Level 2 at <= 40s remaining
    fake_rt._maybe_inject_deadline_notice(_make_record(30.0, 480.0), state)
    assert len(state.messages) == 4
    assert state.hook_state["deadline_wind_down_level"] == 2
    assert [item[1]["level"] for item in emitted] == [1, 2]


def test_classify_shell_command_recognizes_django_and_inline_python_verification():
    from ai_agent_platform.evaluation.trajectory_diagnostics import classify_shell_command

    assert classify_shell_command("python tests/runtests.py admin_filters --verbosity 1") == "test_run"
    assert classify_shell_command("PYTHONPATH=. pytest tests/test_pricing.py -q") == "test_run"
    assert classify_shell_command("python3 manage.py test auth") == "test_run"
    assert classify_shell_command("python tests/test_blueprints.py") == "test_run"
    assert classify_shell_command(
        "python -c \"import sys, runpy; sys.path.insert(0, '.'); runpy.run_path('tests/runtests.py')\""
    ) == "test_run"
    assert classify_shell_command(
        "python -c \"from pkg import fn; assert fn(1) == 2\""
    ) == "test_run"
    assert classify_shell_command(
        "python -c \"import test_zeta; test_polylog_values()\""
    ) == "test_run"

    # Non-test inspection and syntax-only commands must stay shell_other.
    assert classify_shell_command("python --version") == "shell_other"
    assert classify_shell_command("python -m py_compile pkg/mod.py") == "shell_other"
    assert classify_shell_command("python -c \"import sys; print(sys.version)\"") == "shell_other"
    assert classify_shell_command("python -m pip list") == "shell_other"

    body = _status_body_from_calls([
        {"name": "ReadFile", "arguments": {"file_path": "django/contrib/admin/filters.py"}, "ok": True},
        {
            "name": "EditFile",
            "arguments": {"file_path": "django/contrib/admin/filters.py", "old_string": "a", "new_string": "b"},
            "ok": True,
        },
        {
            "name": "Bash",
            "arguments": {"command": "python tests/runtests.py admin_filters --verbosity 1"},
            "ok": True,
            "result": {"exit_code": 0},
        },
    ])
    obs = RunObservation.from_run_status("django__django-11400", body)
    diag = analyze_trajectory_diagnostics(obs, gold_files=["django/contrib/admin/filters.py"])
    assert diag["execution_path"]["verify_after_edit"] is True
    assert diag["execution_path"]["final_edit_verified"] is True
