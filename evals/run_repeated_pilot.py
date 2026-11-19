#!/usr/bin/env python3
"""Offline plumbing pilot: two dev runs, three trials/task, existing EvalService."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from ai_agent_platform.core import Settings
from ai_agent_platform.main import create_app
from ai_agent_platform.schemas.evals import EvalRunDetailResponse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="eval-p4-") as directory:
        app = create_app(settings=Settings(
            llm_provider="fake", embedding_provider="local", rag_vector_store="memory",
            workspace_allowed_roots=(directory,), eval_workspace_root=str(Path(directory) / "trials"),
            eval_fault_injection_enabled=True,
        ))
        with TestClient(app):
            service = app.state.runtime.eval_service
            runs = []
            for arm in ("reference", "current"):
                run = service.start_run(provider="fake", suite_id="cogent_tasks_v1", repetitions=3, blocking=True)
                runs.append(run)
                root = args.output / arm
                root.mkdir()
                (root / "report.json").write_text(json.dumps(EvalRunDetailResponse.from_domain(run).model_dump(), ensure_ascii=False, indent=2) + "\n")
                for trial in run.cases:
                    (root / f"{trial.trial_id}.json").write_text(json.dumps({
                        "artifact": service.get_artifact(run.run_id, trial.trial_id),
                        "grades": service.list_grades(run.run_id, trial.trial_id),
                    }, ensure_ascii=False) + "\n")
            comparison = service.compare(runs[1].run_id, runs[0].run_id)
            (args.output / "comparison.json").write_text(json.dumps(comparison, ensure_ascii=False, indent=2) + "\n")
            summary = {"purpose": "offline_fake_plumbing_not_model_quality", "split": "dev", "repetitions": 3,
                       "comparison_status": comparison["status"], "reason": comparison["reason"],
                       "runs": [{"run_id": run.run_id, "status": run.status, "completed": run.completed_cases,
                                 "planned": run.total_cases, "task_success_rate": run.metrics.task_success_rate,
                                 "coverage": run.metrics.task_scoring_coverage} for run in runs]}
            (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
            print(json.dumps(summary, indent=2))
            return 0 if all(run.completed_cases == run.total_cases for run in runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
