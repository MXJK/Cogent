#!/usr/bin/env python3
"""SWE-bench 3D evaluation CLI: Outcome, Trajectory, and Performance.

Subcommands:
- ``verify-oracles``: verify base fails FAIL_TO_PASS / passes PASS_TO_PASS and gold resolves all.
- ``run``: run isolated Cogent Agent inference + optional local_pytest / official_swebench verification.
- ``verify``: offline re-verification & append-only regrading (local_pytest or --official-report).
- ``compare``: paired 3D comparison of two SWE-bench evaluation reports.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from ai_agent_platform.core import Settings
from ai_agent_platform.evaluation.pricing import load_billing_overrides, load_price_table
from ai_agent_platform.evaluation.swebench import (
    compare_swebench_reports,
    load_swebench_instances,
    render_swebench_markdown_report,
    verify_instance_oracle,
)
from ai_agent_platform.evaluation.swebench_runner import (
    run_swebench_evaluation,
    verify_swebench_run,
)
from ai_agent_platform.evaluation.verification_environment import (
    check_group, docker_settings, group_instances, merge_prepared_reports,
)
from ai_agent_platform.main import create_app


DEFAULT_SAMPLE_DATASET = Path(__file__).resolve().parent / "swebench" / "sample_instances.json"


def _cmd_verify_oracles(args: argparse.Namespace) -> int:
    instances = load_swebench_instances(args.dataset)
    if args.instance_ids:
        wanted = set(args.instance_ids)
        instances = [item for item in instances if item.instance_id in wanted]
    results = [
        verify_instance_oracle(
            inst,
            repo_mirrors_root=args.repo_mirrors_root,
            timeout_seconds=args.timeout,
        )
        for inst in instances
    ]
    summary = {
        "dataset": str(args.dataset),
        "total": len(results),
        "valid": sum(1 for item in results if item["valid"]),
        "all_valid": bool(results) and all(item["valid"] for item in results),
        "instances": [
            {
                "instance_id": item["instance_id"],
                "valid": item["valid"],
                "base_valid": item["base_valid"],
                "gold_valid": item["gold_valid"],
                "base_bucket": item["base_report"]["failure_bucket"],
                "gold_bucket": item["gold_report"]["failure_bucket"],
            }
            for item in results
        ],
    }
    if args.json_output:
        args.json_output.parent.mkdir(parents=True, exist_ok=True)
        args.json_output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["all_valid"] else 1


def _build_runtime_settings(args: argparse.Namespace, work_dir: Path) -> Settings:
    trials_ws_root = work_dir / "workspaces"
    trials_ws_root.mkdir(parents=True, exist_ok=True)
    use_env = args.from_env or (args.provider != "fake" and not args.no_from_env)
    if use_env:
        from dataclasses import replace as dc_replace
        base = Settings.from_env()
        allowed = tuple(dict.fromkeys((*base.workspace_allowed_roots, str(work_dir), str(trials_ws_root))))
        return dc_replace(
            base,
            llm_provider=args.provider or base.llm_provider,
            llm_model=args.model or base.llm_model,
            workspace_allowed_roots=allowed,
            eval_workspace_root=str(trials_ws_root),
            model_probe_interval_seconds=0,
            mcp_enabled=False,
            skills_enabled=False,
        )
    return Settings(
        llm_provider=args.provider,
        llm_model=args.model,
        embedding_provider="local",
        rag_vector_store="memory",
        workspace_allowed_roots=(str(work_dir), str(trials_ws_root)),
        eval_workspace_root=str(trials_ws_root),
    )


def _cmd_run(args: argparse.Namespace) -> int:
    instances = load_swebench_instances(args.dataset)
    if args.instance_ids:
        wanted = set(args.instance_ids)
        instances = [item for item in instances if item.instance_id in wanted]
    if not instances:
        raise SystemExit("no matching SWE-bench instances selected")

    env = None
    if args.verification_images:
        groups = group_instances(args.verification_images, instances)
        if args.preflight_only:
            failed = False
            for group, cases in groups.items():
                folder = args.output / group.split / group.repo.split("/")[0]
                try:
                    check_group(group, cases, folder, args.repo_mirrors_root)
                    print(group.repo, group.split, len(cases), "passed")
                except ValueError as exc:
                    print(str(exc), file=sys.stderr)
                    failed = True
            return int(failed)
        if len(groups) > 1:
            # A child sees only its selected IDs. Never switch a shared SandboxRuntime's image.
            for group, cases in groups.items():
                key = Path(group.split) / group.repo.split("/")[0]
                command = [sys.executable, str(Path(__file__).resolve()), *args.original_argv,
                           "--output", str(args.output / key), "--instance-ids",
                           *(item.instance_id for item in cases)]
                if args.work_dir:
                    command.extend(["--work-dir", str(args.work_dir / key)])
                subprocess.run(command, check=True)
            return 0
        env, instances = next(iter(groups.items()))
    elif args.preflight_only:
        raise SystemExit("--preflight-only requires --verification-images")
    price_table = load_price_table(args.price_table) if args.price_table else load_price_table()
    billing_overrides = load_billing_overrides(args.billing_overrides) if args.billing_overrides else None

    if args.work_dir:
        args.work_dir.mkdir(parents=True, exist_ok=True)
        work_ctx = None
        work_path = args.work_dir
    else:
        work_ctx = TemporaryDirectory(prefix="cogent-swebench-")
        work_path = Path(work_ctx.name)

    try:
        settings = _build_runtime_settings(args, work_path)
        if env:
            settings = docker_settings(settings, env, work_path)
        trials_ws_root = work_path / "workspaces"
        app = create_app(settings=settings)
        with TestClient(app):
            runtime = app.state.runtime
            registry = getattr(runtime, "model_registry", None)

            def _secrets() -> tuple[str, ...]:
                if registry is None:
                    return ()
                cred = registry.credential_for_provider(args.provider)
                return (cred,) if cred else ()

            print(
                f"[SWE-bench] Starting run: provider={args.provider} model={args.model} "
                f"instances={len(instances)} verifier={args.verifier} timeout={args.case_timeout}s",
                file=sys.stderr,
                flush=True,
            )
            report = run_swebench_evaluation(
                instances=instances,
                output_dir=args.output,
                query_service=runtime.query_service,
                session_service=runtime.session_service,
                workspace_service=runtime.workspace_service,
                memory_service=getattr(runtime, "workspace_access_service", None),
                workspace_root=trials_ws_root,
                provider=args.provider,
                model=args.model,
                dataset_name=args.dataset_name or Path(args.dataset).stem,
                profile=args.profile,
                repetitions=args.repetitions,
                verifier_mode=args.verifier,
                include_hints=args.include_hints,
                allow_shell_approvals=not args.no_shell_approvals,
                post_edit_verification=args.post_edit_verification,
                sandbox_mode=settings.sandbox_mode,
                verification_environment=env,
                runtime_image_digest=args.runtime_image_digest,
                batch_concurrency=args.batch_concurrency,
                case_timeout_seconds=args.case_timeout,
                verifier_timeout_seconds=args.verifier_timeout,
                repo_mirrors_root=args.repo_mirrors_root,
                price_table=price_table,
                billing_overrides=billing_overrides,
                environment_cost_usd_per_trial=args.env_cost_per_trial,
                max_tokens_budget=args.max_tokens_budget,
                max_cost_usd_budget=args.max_cost_usd_budget,
                k=args.k,
                secret_values=_secrets,
            )
    finally:
        if work_ctx is not None:
            work_ctx.cleanup()

    summary = {
        "run_id": report["run_id"],
        "output_dir": str(args.output),
        "verification_v1": report["verification_v1"],
        "outcome": {
            "status": report["outcome"]["status"],
            "resolved_rate": report["outcome"]["resolved_rate"],
            "delivery_resolved_rate": report["outcome"]["delivery_resolved_rate"],
            "scoring_coverage": report["outcome"]["scoring_coverage"],
            "failure_buckets": report["outcome"]["failure_buckets"],
        },
        "trajectory": {
            "mean_executed_calls": report["trajectory"]["tool_selection"].get("mean_executed_calls"),
            "schema_valid_rate": report["trajectory"]["parameter_evaluation"].get("overall_schema_valid_rate"),
            "read_localization_recall": report["trajectory"]["parameter_evaluation"].get("mean_read_localization_recall"),
            "read_before_edit_rate": report["trajectory"]["execution_path"].get("mean_read_before_edit_rate"),
            "final_edit_verified_rate": report["trajectory"]["execution_path"].get("final_edit_verified_rate"),
        },
        "performance": {
            "total_tokens": report["performance"]["tokens"]["total_tokens"],
            "known_total_tokens": report["performance"]["tokens"]["known_total_tokens"],
            "e2e_p50_ms": report["performance"]["latency"]["end_to_end_ms"]["p50"],
            "agent_usd": report["performance"]["cost"]["agent_usd"],
            "cost_basis": report["performance"]["cost"]["basis"],
            "price_table_version": report["performance"]["cost"]["price_table_version"],
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = verify_swebench_run(
        run_dir=args.run_dir,
        dataset_path=args.dataset,
        verifier_mode=args.verifier,
        official_report_path=args.official_report,
        repo_mirrors_root=args.repo_mirrors_root,
        verifier_timeout_seconds=args.verifier_timeout,
        price_table_path=args.price_table,
        billing_overrides_path=args.billing_overrides,
        environment_cost_usd_per_trial=args.env_cost_per_trial,
        k=args.k,
    )
    print(json.dumps({
        "run_id": report["run_id"],
        "status": report["outcome"]["status"],
        "verification_v1": report["verification_v1"],
        "report_path": str(args.run_dir / "regrades" / report["report_hash"] / "report.json"),
        "resolved_rate": report["outcome"]["resolved_rate"],
        "delivery_resolved_rate": report["outcome"]["delivery_resolved_rate"],
        "failure_buckets": report["outcome"]["failure_buckets"],
        "agent_usd": report["performance"]["cost"]["agent_usd"],
        "report_hash": report["report_hash"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_merge(args: argparse.Namespace) -> int:
    reports = [json.loads(path.read_text(encoding="utf-8")) for path in args.reports]
    report = merge_prepared_reports(reports, planned_ids=args.instance_ids)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output / "report.md").write_text(render_swebench_markdown_report(report), encoding="utf-8")
    print(args.output / "report.json")
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    current = json.loads(Path(args.current).read_text(encoding="utf-8"))
    reference = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    comparison = compare_swebench_reports(current, reference)
    if args.json_output:
        args.json_output.parent.mkdir(parents=True, exist_ok=True)
        args.json_output.write_text(json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(comparison, ensure_ascii=False, indent=2))
    return 0 if comparison["status"] == "comparable" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_oracle = sub.add_parser("verify-oracles", help="Validate base/gold test oracles for a dataset.")
    p_oracle.add_argument("--dataset", type=Path, default=DEFAULT_SAMPLE_DATASET)
    p_oracle.add_argument("--instance-ids", nargs="*", default=None)
    p_oracle.add_argument("--repo-mirrors-root", type=Path, default=None)
    p_oracle.add_argument("--timeout", type=float, default=120.0)
    p_oracle.add_argument("--json-output", type=Path, default=None)
    p_oracle.set_defaults(func=_cmd_verify_oracles)

    p_run = sub.add_parser("run", help="Run SWE-bench inference and optional verification.")
    p_run.add_argument("--dataset", type=Path, default=DEFAULT_SAMPLE_DATASET)
    p_run.add_argument("--dataset-name", type=str, default="")
    p_run.add_argument("--instance-ids", nargs="*", default=None)
    p_run.add_argument("--output", type=Path, required=True)
    p_run.add_argument("--provider", type=str, default="fake")
    p_run.add_argument("--model", type=str, default="demo-stream-model")
    p_run.add_argument("--from-env", action="store_true", help="Load Settings.from_env() to use registered DB/Secret Store models.")
    p_run.add_argument("--no-from-env", action="store_true", help="Force isolated in-memory Settings.")
    p_run.add_argument("--work-dir", type=Path, default=None, help="Optional workspace staging root.")
    p_run.add_argument("--profile", choices=("locked", "resilience"), default="locked")
    p_run.add_argument("--repetitions", type=int, default=1)
    p_run.add_argument("--k", type=int, default=1)
    p_run.add_argument("--verifier", choices=("local_pytest", "official_swebench", "none"), default="local_pytest")
    p_run.add_argument("--include-hints", action="store_true")
    p_run.add_argument("--no-shell-approvals", action="store_true")
    p_run.add_argument("--post-edit-verification", choices=("off", "observe", "enforce"), default="off")
    p_run.add_argument("--verification-images", type=Path, help="Operator inventory for prepared Docker environments.")
    p_run.add_argument("--preflight-only", action="store_true", help="Run only public import and smoke checks.")
    p_run.add_argument("--runtime-image-digest", help="Record the pinned inference image digest.")
    p_run.add_argument("--batch-concurrency", type=int, default=1, help="Record external worker concurrency.")
    p_run.add_argument("--case-timeout", type=float, default=600.0)
    p_run.add_argument("--verifier-timeout", type=float, default=120.0)
    p_run.add_argument("--repo-mirrors-root", type=Path, default=None)
    p_run.add_argument("--price-table", type=Path, default=None)
    p_run.add_argument("--billing-overrides", type=Path, default=None)
    p_run.add_argument("--env-cost-per-trial", type=float, default=None)
    p_run.add_argument("--max-tokens-budget", type=int, default=None)
    p_run.add_argument("--max-cost-usd-budget", type=float, default=None)
    p_run.set_defaults(func=_cmd_run)

    p_verify = sub.add_parser("verify", help="Re-verify frozen SWE-bench trial artifacts offline.")
    p_verify.add_argument("--run-dir", type=Path, required=True)
    p_verify.add_argument("--dataset", type=Path, default=DEFAULT_SAMPLE_DATASET)
    p_verify.add_argument("--verifier", choices=("local_pytest", "official_swebench"), default="local_pytest")
    p_verify.add_argument("--official-report", type=Path, action="append",
                          help="Supply one official report per repetition in order.")
    p_verify.add_argument("--repo-mirrors-root", type=Path, default=None)
    p_verify.add_argument("--verifier-timeout", type=float, default=120.0)
    p_verify.add_argument("--price-table", type=Path, default=None)
    p_verify.add_argument("--billing-overrides", type=Path, default=None)
    p_verify.add_argument("--env-cost-per-trial", type=float, default=None)
    p_verify.add_argument("--k", type=int, default=1)
    p_verify.set_defaults(func=_cmd_verify)

    p_merge = sub.add_parser("merge-prepared", help="Pool prepared reports from one split and policy mode.")
    p_merge.add_argument("--reports", nargs="+", type=Path, required=True)
    p_merge.add_argument("--instance-ids", nargs="+", required=True)
    p_merge.add_argument("--output", type=Path, required=True)
    p_merge.set_defaults(func=_cmd_merge)

    p_cmp = sub.add_parser("compare", help="Compare two SWE-bench 3D evaluation reports.")
    p_cmp.add_argument("--current", type=Path, required=True)
    p_cmp.add_argument("--reference", type=Path, required=True)
    p_cmp.add_argument("--json-output", type=Path, default=None)
    p_cmp.set_defaults(func=_cmd_compare)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.original_argv = sys.argv[1:] if argv is None else argv
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
