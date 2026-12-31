"""SWE-bench evaluation subsystem: dataset protocol, dual-mode verifiers, 3D grading.

Architecture:
- Stage 1 (Inference): isolate each trial in a fresh Git checkout at ``base_commit``,
  run the Agent via ``QueryService`` / ``CogentRuntime`` without exposing gold or
  test patches, extract a unified diff ``model_patch``, emit ``predictions.jsonl``,
  and freeze an immutable ``TrialArtifact``.
- Stage 2 (Verification & 3D Grading):
  * Mode A (``official_swebench``): export standard ``predictions.jsonl``, generate
    official ``swebench.harness.run_evaluation`` invocations, and import official
    evaluation reports into the same unified schema.
  * Mode B (``local_pytest``): apply ``model_patch`` + trusted ``test_patch`` in a
    fresh isolated Git checkout, guard against test tampering, and structurally
    verify every ``FAIL_TO_PASS`` and ``PASS_TO_PASS`` test ID via pytest + JUnit XML.
  * Grade all three dimensions: Outcome, Trajectory (tool selection, parameters,
    execution path), and Performance (tokens, latency, versioned/billed cost).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
import json
from math import comb
import os
from pathlib import Path, PurePosixPath
import posixpath
from random import Random
import re
from statistics import mean
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any, Iterable, Mapping, Sequence
import xml.etree.ElementTree as ET

from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation import verification_metrics
from ai_agent_platform.evaluation.performance import (
    aggregate_performance,
    measure_trial_performance,
)
from ai_agent_platform.evaluation.pricing import PriceTable
from ai_agent_platform.evaluation.trajectory import RunObservation
from ai_agent_platform.evaluation.trajectory_diagnostics import (
    aggregate_trajectory_diagnostics,
    analyze_trajectory_diagnostics,
)


SWEBENCH_SUITE_ID = "swebench_v1"
SWEBENCH_GRADER_VERSION = "swebench-grader-1.1"
SWEBENCH_ANALYSIS_VERSION = "swebench_3d_v1"
SWEBENCH_BOOTSTRAP_SEED = 20261207
SWEBENCH_BOOTSTRAP_SAMPLES = 2000

_IGNORED_UNTRACKED_PREFIXES = (
    ".cogent/",
    ".git/",
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".sandbox-",
    ".venv",
)
_PYTEST_STATUS_LINE_RE = re.compile(
    r"^(?P<nodeid>\S+::\S+)\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"
)
_DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")
_PLUS_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(.+)$")
_MINUS_FILE_RE = re.compile(r"^--- (?:a/)?(.+)$")
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:tests?/|test_[^/]+\.py$|[^/]+_test\.py$)", re.I)


@dataclass(frozen=True)
class SWEBenchInstance:
    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...] = ()
    hints_text: str = ""
    patch: str = ""
    test_patch: str = ""
    version: str = ""
    environment_setup_commit: str = ""
    created_at: str = ""
    base_files: dict[str, str] | None = None
    repo_path: str | None = None
    pytest_args: tuple[str, ...] = ()

    @property
    def gold_files(self) -> tuple[str, ...]:
        return tuple(parse_patch_stats(self.patch)["touched_files"])

    @property
    def test_patch_files(self) -> tuple[str, ...]:
        return tuple(parse_patch_stats(self.test_patch)["touched_files"])

    def public_metadata(self) -> dict[str, Any]:
        """Metadata safe to store in public manifests without leaking gold solutions."""
        return {
            "instance_id": self.instance_id,
            "repo": self.repo,
            "base_commit": self.base_commit,
            "version": self.version,
            "fail_to_pass_count": len(self.fail_to_pass),
            "pass_to_pass_count": len(self.pass_to_pass),
            "has_base_files": self.base_files is not None,
        }

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_test_list(raw: Any, *, field_name: str) -> tuple[str, ...]:
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return ()
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field_name} string is not valid JSON list") from exc
        raw = parsed
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of test IDs")
    result: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text:
            result.append(text)
    return tuple(result)


def _validate_rel_path(name: str) -> str:
    normalized = name.replace("\\", "/").strip()
    path = PurePosixPath(normalized)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != normalized
    ):
        raise ValueError(f"invalid relative path in SWE-bench fixture: {name!r}")
    return normalized


def parse_swebench_instance(raw: Mapping[str, Any]) -> SWEBenchInstance:
    instance_id = str(raw.get("instance_id") or "").strip()
    if not instance_id:
        raise ValueError("SWE-bench instance requires a non-empty instance_id")
    repo = str(raw.get("repo") or "").strip()
    if not repo:
        raise ValueError(f"{instance_id}: missing repo")
    problem_statement = str(raw.get("problem_statement") or "").strip()
    if not problem_statement:
        raise ValueError(f"{instance_id}: missing problem_statement")
    base_commit = str(raw.get("base_commit") or "").strip()
    base_files_raw = raw.get("base_files")
    base_files: dict[str, str] | None = None
    if base_files_raw is not None:
        if not isinstance(base_files_raw, Mapping) or not base_files_raw:
            raise ValueError(f"{instance_id}: base_files must be a non-empty mapping")
        base_files = {
            _validate_rel_path(str(k)): str(v)
            for k, v in base_files_raw.items()
        }
    if not base_commit and base_files is None:
        raise ValueError(f"{instance_id}: requires base_commit or base_files")
    fail_to_pass = _parse_test_list(
        raw.get("FAIL_TO_PASS", raw.get("fail_to_pass")),
        field_name="FAIL_TO_PASS",
    )
    pass_to_pass = _parse_test_list(
        raw.get("PASS_TO_PASS", raw.get("pass_to_pass")),
        field_name="PASS_TO_PASS",
    )
    if not fail_to_pass:
        raise ValueError(f"{instance_id}: requires at least one FAIL_TO_PASS test ID")
    pytest_args = tuple(str(x) for x in (raw.get("pytest_args") or ()) if str(x).strip())
    return SWEBenchInstance(
        instance_id=instance_id,
        repo=repo,
        base_commit=base_commit or "base",
        problem_statement=problem_statement,
        fail_to_pass=fail_to_pass,
        pass_to_pass=pass_to_pass,
        hints_text=str(raw.get("hints_text") or ""),
        patch=str(raw.get("patch") or ""),
        test_patch=str(raw.get("test_patch") or ""),
        version=str(raw.get("version") or ""),
        environment_setup_commit=str(raw.get("environment_setup_commit") or ""),
        created_at=str(raw.get("created_at") or ""),
        base_files=base_files,
        repo_path=str(raw["repo_path"]) if raw.get("repo_path") else None,
        pytest_args=pytest_args,
    )


def load_swebench_instances(path: Path | str) -> list[SWEBenchInstance]:
    """Load SWE-bench instances from standard .jsonl or .json files."""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    raw_items: list[Mapping[str, Any]]
    if file_path.suffix.lower() == ".jsonl":
        raw_items = [
            json.loads(line)
            for line in text.splitlines()
            if line.strip()
        ]
    else:
        payload = json.loads(text)
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, Mapping) and isinstance(payload.get("instances"), list):
            raw_items = payload["instances"]
        else:
            raise ValueError("SWE-bench JSON must be a list or an object with 'instances'")
    if not raw_items:
        raise ValueError("SWE-bench dataset contains no instances")
    instances: list[SWEBenchInstance] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise ValueError("every SWE-bench instance entry must be a JSON object")
        instance = parse_swebench_instance(item)
        if instance.instance_id in seen:
            raise ValueError(f"duplicate SWE-bench instance_id: {instance.instance_id}")
        seen.add(instance.instance_id)
        instances.append(instance)
    return instances


def build_swebench_prompt(
    instance: SWEBenchInstance,
    *,
    include_hints: bool = False,
) -> str:
    """Build the Agent prompt without leaking gold patch or hidden evaluation tests."""
    sections = [
        f"You are solving a software engineering issue in repository `{instance.repo}` "
        f"(instance `{instance.instance_id}`).",
        "## Problem Statement\n" + instance.problem_statement.strip(),
    ]
    if include_hints and instance.hints_text.strip():
        sections.append("## Hints\n" + instance.hints_text.strip())
    sections.append(
        "## Instructions\n"
        "1. Explore the repository and read the relevant source files before editing.\n"
        "2. Check what Python runtime and dependencies are already available before running tests. "
        "Do not spend significant time running `pip install`, downloading wheels, or building missing "
        "heavy third-party packages in this isolated environment; if repository dependencies are "
        "unavailable, rely on careful static code inspection and lightweight self-contained verification "
        "scripts (and delete any temporary scripts before finishing).\n"
        "3. Apply a clean, minimal code fix in the workspace. When comparing behavior, never leave "
        "a temporary revert or debugging break in place.\n"
        "4. Run targeted tests when feasible to verify the fix and ensure no regressions. Once verified "
        "and `Diff` looks clean, stop exploring and summarize your fix promptly.\n"
        "5. Do not delete or weaken existing tests to make them pass, and leave no untracked temporary "
        "or environment files in the workspace."
    )
    return "\n\n".join(sections)


def parse_patch_stats(patch_text: str) -> dict[str, Any]:
    """Extract structural diff stats and touched files from a unified git diff."""
    text = str(patch_text or "")
    if not text.strip():
        return {
            "non_empty": False,
            "files_changed": 0,
            "lines_added": 0,
            "lines_deleted": 0,
            "hunks": 0,
            "touched_files": [],
            "test_files_modified": [],
        }

    touched: list[str] = []
    seen: set[str] = set()
    lines_added = 0
    lines_deleted = 0
    hunks = 0

    def _add_file(raw_name: str) -> None:
        cleaned = raw_name.strip()
        if not cleaned or cleaned == "/dev/null":
            return
        if cleaned.startswith(("a/", "b/")):
            cleaned = cleaned[2:]
        normalized = posixpath.normpath(cleaned.replace("\\", "/"))
        if normalized and normalized != "." and normalized not in seen:
            seen.add(normalized)
            touched.append(normalized)

    for line in text.splitlines():
        m_diff = _DIFF_FILE_RE.match(line)
        if m_diff:
            _add_file(m_diff.group(2))
            continue
        if line.startswith("+++ "):
            m_plus = _PLUS_FILE_RE.match(line)
            if m_plus and m_plus.group(1).strip() != "/dev/null":
                _add_file(m_plus.group(1))
            continue
        if line.startswith("--- "):
            m_minus = _MINUS_FILE_RE.match(line)
            if m_minus and m_minus.group(1).strip() != "/dev/null":
                # Keeps track of deleted files when +++ is /dev/null
                pass
            continue
        if line.startswith("@@ "):
            hunks += 1
        elif line.startswith("+") and not line.startswith("+++"):
            lines_added += 1
        elif line.startswith("-") and not line.startswith("---"):
            lines_deleted += 1

    test_files = [path for path in touched if _TEST_FILE_RE.search(path)]
    return {
        "non_empty": bool(touched or lines_added or lines_deleted),
        "files_changed": len(touched),
        "lines_added": lines_added,
        "lines_deleted": lines_deleted,
        "hunks": hunks,
        "touched_files": touched,
        "test_files_modified": test_files,
    }


def _git(args: Sequence[str], *, cwd: Path, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
    )


def materialize_git_repo(
    instance: SWEBenchInstance,
    destination: Path,
    *,
    repo_mirrors_root: Path | None = None,
) -> str:
    """Create an isolated Git repository checked out at ``base_commit``."""
    destination.mkdir(parents=True, exist_ok=True)
    if instance.base_files is not None:
        for rel_path, content in instance.base_files.items():
            target = destination / _validate_rel_path(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        init = _git(["init", "-q"], cwd=destination)
        if init.returncode != 0:
            raise RuntimeError(f"git init failed: {init.stderr.strip()}")
        add = _git(["add", "-A"], cwd=destination)
        if add.returncode != 0:
            raise RuntimeError(f"git add failed: {add.stderr.strip()}")
        commit = _git(
            [
                "-c", "user.name=Cogent Eval",
                "-c", "user.email=eval@cogent.local",
                "-c", "commit.gpgsign=false",
                "commit", "-q", "-m", f"base fixture for {instance.instance_id}",
            ],
            cwd=destination,
        )
        if commit.returncode != 0:
            raise RuntimeError(f"git commit failed: {commit.stderr.strip()}")
        rev = _git(["rev-parse", "HEAD"], cwd=destination)
        if rev.returncode != 0:
            raise RuntimeError(f"git rev-parse failed: {rev.stderr.strip()}")
        return rev.stdout.strip()

    source_repo: Path | None = None
    if instance.repo_path:
        candidate = Path(instance.repo_path)
        if candidate.is_dir():
            source_repo = candidate
    if source_repo is None and repo_mirrors_root is not None:
        slug = instance.repo.replace("/", "__")
        for candidate in (
            repo_mirrors_root / slug,
            repo_mirrors_root / f"{slug}.git",
            repo_mirrors_root / instance.repo,
        ):
            if candidate.is_dir():
                source_repo = candidate
                break
    if source_repo is None:
        raise FileNotFoundError(
            f"local git mirror for {instance.repo!r} not found; supply base_files, "
            "repo_path, or --repo-mirrors-root"
        )
    clone = _git(["clone", "-q", str(source_repo.resolve()), str(destination.resolve())], cwd=destination.parent)
    if clone.returncode != 0:
        raise RuntimeError(f"git clone failed: {clone.stderr.strip()}")
    checkout = _git(["checkout", "-q", "--detach", instance.base_commit], cwd=destination)
    if checkout.returncode != 0:
        raise RuntimeError(f"git checkout {instance.base_commit} failed: {checkout.stderr.strip()}")
    rev = _git(["rev-parse", "HEAD"], cwd=destination)
    return rev.stdout.strip()


def _is_ignored_untracked(path: str) -> bool:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if any(
        normalized == prefix.rstrip("/")
        or normalized.startswith(prefix)
        or f"/{prefix}" in normalized
        for prefix in _IGNORED_UNTRACKED_PREFIXES
    ):
        return True
    if normalized.endswith((".pyc", ".pyo")):
        return True
    return False


def extract_model_patch(repo_dir: Path, base_commit: str = "HEAD") -> str:
    """Extract a clean unified diff (tracked + new source files) against base_commit."""
    status = _git(["status", "--porcelain", "--untracked-files=all"], cwd=repo_dir)
    if status.returncode != 0:
        raise RuntimeError(f"git status failed: {status.stderr.strip()}")
    untracked: list[str] = []
    for line in status.stdout.splitlines():
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            if rel and not _is_ignored_untracked(rel):
                untracked.append(rel)
    if untracked:
        _git(["add", "-N", "--", *untracked], cwd=repo_dir)
    diff = _git(
        [
            "diff",
            "--no-color",
            base_commit,
            "--",
            ".",
            ":(exclude).cogent",
            ":(exclude)__pycache__",
            ":(exclude).pytest_cache",
        ],
        cwd=repo_dir,
    )
    if diff.returncode != 0:
        raise RuntimeError(f"git diff failed: {diff.stderr.strip()}")
    return diff.stdout


def export_predictions_jsonl(
    predictions: Sequence[Mapping[str, Any]],
    output_path: Path | str,
) -> Path:
    """Write standard SWE-bench predictions.jsonl file."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for item in predictions:
        record = {
            "instance_id": str(item["instance_id"]),
            "model_name_or_path": str(item["model_name_or_path"]),
            "model_patch": str(item.get("model_patch") or ""),
        }
        lines.append(json.dumps(record, ensure_ascii=False))
    target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return target


def build_official_harness_command(
    *,
    predictions_path: Path | str,
    dataset_name: str,
    run_id: str,
    split: str = "test",
    max_workers: int = 4,
    instance_ids: Sequence[str] = (),
    timeout_seconds: int | None = None,
) -> list[str]:
    """Build the reproducible CLI invocation for official SWE-bench Docker harness."""
    cmd = [
        sys.executable,
        "-m",
        "swebench.harness.run_evaluation",
        "--dataset_name",
        dataset_name,
        "--split",
        split,
        "--predictions_path",
        str(predictions_path),
        "--max_workers",
        str(max_workers),
        "--run_id",
        run_id,
    ]
    if timeout_seconds is not None:
        cmd.extend(["--timeout", str(timeout_seconds)])
    if instance_ids:
        cmd.extend(["--instance_ids", *instance_ids])
    return cmd


def _parse_junit_xml(junit_path: Path) -> tuple[dict[str, str], list[str]]:
    """Parse JUnit XML for per-test statuses and collection/import errors."""
    if not junit_path.is_file():
        return {}, ["missing_junit_report"]
    try:
        tree = ET.parse(junit_path)
    except ET.ParseError:
        return {}, ["malformed_junit_report"]
    root = tree.getroot()
    statuses: dict[str, str] = {}
    collection_errors: list[str] = []
    for testcase in root.iter("testcase"):
        classname = str(testcase.attrib.get("classname") or "")
        name = str(testcase.attrib.get("name") or "")
        failure = testcase.find("failure")
        error = testcase.find("error")
        skipped = testcase.find("skipped")
        if error is not None:
            status = "error"
            if not name or "collection" in (classname + " " + str(error.attrib.get("message") or "")).lower():
                collection_errors.append(str(error.attrib.get("message") or "collection_error"))
        elif failure is not None:
            status = "failed"
        elif skipped is not None:
            status = "skipped"
        else:
            status = "passed"
        if classname and name:
            statuses[f"{classname}::{name}"] = status
    return statuses, collection_errors


def _parse_pytest_stdout(stdout: str) -> dict[str, str]:
    """Extract canonical pytest nodeid -> lowercase status from `pytest -vv` output."""
    statuses: dict[str, str] = {}
    for line in stdout.splitlines():
        match = _PYTEST_STATUS_LINE_RE.match(line.strip())
        if match:
            statuses[match.group("nodeid")] = match.group("status").lower()
    return statuses


def _evaluate_test_group(
    required_ids: Sequence[str],
    observed_statuses: Mapping[str, str],
    *,
    require_nonempty: bool,
) -> dict[str, Any]:
    required = list(required_ids)
    passed: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    missing: list[str] = []

    for test_id in required:
        status = observed_statuses.get(test_id)
        if status is None:
            missing.append(test_id)
        elif status == "passed":
            passed.append(test_id)
        elif status in {"skipped", "xfail"}:
            skipped.append(test_id)
        else:
            failed.append(test_id)

    collected = len(required) - len(missing)
    if not required:
        all_passed = not require_nonempty
        pass_rate = 1.0 if not require_nonempty else 0.0
    else:
        all_passed = (
            len(passed) == len(required)
            and not failed
            and not skipped
            and not missing
        )
        pass_rate = round(len(passed) / len(required), 4)

    return {
        "required": len(required),
        "collected": collected,
        "passed": len(passed),
        "failed": len(failed),
        "skipped": len(skipped),
        "missing": len(missing),
        "passed_ids": passed,
        "failed_ids": failed,
        "skipped_ids": skipped,
        "missing_ids": missing,
        "pass_rate": pass_rate,
        "all_passed": all_passed,
    }


def _gold_alignment(model_patch_stats: Mapping[str, Any], gold_files: Sequence[str]) -> dict[str, Any]:
    predicted = set(model_patch_stats.get("touched_files") or ())
    gold = set(gold_files)
    if not gold:
        return {
            "gold_files": [],
            "predicted_files": sorted(predicted),
            "recall": None,
            "precision": None,
            "f1": None,
            "exact_file_match": None,
        }
    hits = len(predicted & gold)
    recall = hits / len(gold)
    precision = (hits / len(predicted)) if predicted else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "gold_files": sorted(gold),
        "predicted_files": sorted(predicted),
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "f1": round(f1, 4),
        "exact_file_match": predicted == gold,
    }


def verify_prediction_local_pytest(
    instance: SWEBenchInstance,
    model_patch: str,
    *,
    repo_mirrors_root: Path | None = None,
    timeout_seconds: float = 120.0,
    allow_empty_patch: bool = False,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Verify one prediction in a completely isolated Git checkout using pytest + JUnit XML.

    Guarantees:
    - Never reuses the Agent's workspace.
    - Detects and neutralizes tampering with evaluation test files covered by ``test_patch``.
    - Structurally checks every ``FAIL_TO_PASS`` and ``PASS_TO_PASS`` test ID (no exit-code-only trust).
    """
    started = time.perf_counter()
    patch_stats = parse_patch_stats(model_patch)
    gold_align = _gold_alignment(patch_stats, instance.gold_files)
    test_patch_files = set(instance.test_patch_files)
    tampered_files = sorted(set(patch_stats["touched_files"]) & test_patch_files)
    test_tampered = bool(tampered_files)

    def _result(
        *,
        measurement_status: str,
        resolved: bool | None,
        failure_bucket: str,
        patch_applied: bool,
        test_patch_applied: bool,
        tests_collected: bool,
        fail_to_pass: dict[str, Any] | None = None,
        pass_to_pass: dict[str, Any] | None = None,
        collection_errors: Sequence[str] = (),
        detail: str = "",
    ) -> dict[str, Any]:
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        return {
            "verifier_mode": "local_pytest",
            "measurement_status": measurement_status,
            "resolved": resolved,
            "failure_bucket": failure_bucket,
            "patch_non_empty": patch_stats["non_empty"],
            "patch_applied": patch_applied,
            "test_patch_applied": test_patch_applied,
            "test_tampered": test_tampered,
            "tampered_test_files": tampered_files,
            "tests_collected": tests_collected,
            "fail_to_pass": fail_to_pass,
            "pass_to_pass": pass_to_pass,
            "regression_count": (pass_to_pass["failed"] + pass_to_pass["missing"] + pass_to_pass["skipped"]) if pass_to_pass else 0,
            "collection_errors": list(collection_errors),
            "patch_stats": patch_stats,
            "gold_patch_alignment": gold_align,
            "verifier_elapsed_ms": elapsed,
            "detail": detail,
        }

    if not patch_stats["non_empty"] and not allow_empty_patch:
        return _result(
            measurement_status="measured",
            resolved=False,
            failure_bucket="empty_patch",
            patch_applied=False,
            test_patch_applied=False,
            tests_collected=False,
            detail="model_patch is empty",
        )

    try:
        with TemporaryDirectory(prefix="swebench-verify-") as tmpdir:
            root = Path(tmpdir)
            repo_dir = root / "repo"
            base_sha = materialize_git_repo(
                instance,
                repo_dir,
                repo_mirrors_root=repo_mirrors_root,
            )

            # 1. Apply model_patch (when non-empty)
            if patch_stats["non_empty"]:
                patch_file = root / "model.patch"
                patch_file.write_text(model_patch, encoding="utf-8")
                check = _git(["apply", "--check", str(patch_file)], cwd=repo_dir)
                if check.returncode != 0:
                    return _result(
                        measurement_status="measured",
                        resolved=False,
                        failure_bucket="patch_apply_failed",
                        patch_applied=False,
                        test_patch_applied=False,
                        tests_collected=False,
                        detail=check.stderr.strip()[:500],
                    )
                applied = _git(["apply", str(patch_file)], cwd=repo_dir)
                if applied.returncode != 0:
                    return _result(
                        measurement_status="measured",
                        resolved=False,
                        failure_bucket="patch_apply_failed",
                        patch_applied=False,
                        test_patch_applied=False,
                        tests_collected=False,
                        detail=applied.stderr.strip()[:500],
                    )

            # 2. Neutralize any Agent edits to trusted test_patch paths before applying test_patch
            if tampered_files:
                for rel in tampered_files:
                    in_base = _git(["cat-file", "-e", f"{base_sha}:{rel}"], cwd=repo_dir).returncode == 0
                    if in_base:
                        _git(["checkout", base_sha, "--", rel], cwd=repo_dir)
                    else:
                        target = repo_dir / rel
                        if target.exists():
                            target.unlink()

            # 3. Apply trusted evaluation test_patch
            if instance.test_patch.strip():
                test_patch_file = root / "test.patch"
                test_patch_file.write_text(instance.test_patch, encoding="utf-8")
                t_apply = _git(["apply", str(test_patch_file)], cwd=repo_dir)
                if t_apply.returncode != 0:
                    return _result(
                        measurement_status="error",
                        resolved=None,
                        failure_bucket="verifier_infra_error",
                        patch_applied=True,
                        test_patch_applied=False,
                        tests_collected=False,
                        detail=f"test_patch apply failed: {t_apply.stderr.strip()[:500]}",
                    )

            # 4. Run isolated pytest with JUnit XML and verbose canonical node IDs
            junit_path = root / "junit.xml"
            test_targets = list(instance.pytest_args)
            if not test_targets:
                # Derive file targets from required node IDs (stable order, deduplicated)
                derived: list[str] = []
                for node_id in (*instance.fail_to_pass, *instance.pass_to_pass):
                    file_part = node_id.split("::", 1)[0]
                    if file_part and file_part not in derived:
                        derived.append(file_part)
                test_targets = derived or ["tests"]

            py = python_executable or sys.executable
            cmd = [
                py,
                "-m",
                "pytest",
                "-vv",
                "--tb=short",
                "-o",
                "addopts=",
                f"--junitxml={junit_path}",
                *test_targets,
            ]
            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "home"),
                "TMPDIR": str(root),
                "PYTHONPATH": str(repo_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            (root / "home").mkdir(exist_ok=True)
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(repo_dir),
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    env=clean_env,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return _result(
                    measurement_status="measured",
                    resolved=False,
                    failure_bucket="test_timeout",
                    patch_applied=True,
                    test_patch_applied=True,
                    tests_collected=False,
                    detail=f"pytest exceeded {timeout_seconds}s timeout",
                )

            stdout_statuses = _parse_pytest_stdout(proc.stdout)
            _junit_statuses, collection_errors = _parse_junit_xml(junit_path)
            if proc.returncode == 2 and not stdout_statuses:
                collection_errors.append("pytest_interrupted_or_syntax_error")

            f2p = _evaluate_test_group(instance.fail_to_pass, stdout_statuses, require_nonempty=True)
            p2p = _evaluate_test_group(instance.pass_to_pass, stdout_statuses, require_nonempty=False)

            all_required_collected = (
                f2p["missing"] == 0
                and p2p["missing"] == 0
                and f2p["collected"] > 0
                and not collection_errors
            )
            has_syntax_or_import = bool(collection_errors) or any(
                marker in (proc.stdout + "\n" + proc.stderr)
                for marker in ("SyntaxError:", "IndentationError:", "ImportError:", "ModuleNotFoundError:")
            )

            if not all_required_collected:
                bucket = "syntax_or_import_error" if has_syntax_or_import else "test_collection_incomplete"
                return _result(
                    measurement_status="measured",
                    resolved=False,
                    failure_bucket=bucket,
                    patch_applied=True,
                    test_patch_applied=True,
                    tests_collected=False,
                    fail_to_pass=f2p,
                    pass_to_pass=p2p,
                    collection_errors=collection_errors,
                    detail=(proc.stdout + "\n" + proc.stderr)[-800:].strip(),
                )

            if not f2p["all_passed"]:
                return _result(
                    measurement_status="measured",
                    resolved=False,
                    failure_bucket="fail_to_pass_failed",
                    patch_applied=True,
                    test_patch_applied=True,
                    tests_collected=True,
                    fail_to_pass=f2p,
                    pass_to_pass=p2p,
                    detail=f"failed={f2p['failed_ids']} skipped={f2p['skipped_ids']}",
                )

            if not p2p["all_passed"]:
                return _result(
                    measurement_status="measured",
                    resolved=False,
                    failure_bucket="pass_to_pass_regression",
                    patch_applied=True,
                    test_patch_applied=True,
                    tests_collected=True,
                    fail_to_pass=f2p,
                    pass_to_pass=p2p,
                    detail=f"regressed={p2p['failed_ids']} skipped={p2p['skipped_ids']}",
                )

            return _result(
                measurement_status="measured",
                resolved=True,
                failure_bucket="resolved",
                patch_applied=True,
                test_patch_applied=True,
                tests_collected=True,
                fail_to_pass=f2p,
                pass_to_pass=p2p,
            )
    except Exception as exc:
        return _result(
            measurement_status="error",
            resolved=None,
            failure_bucket="verifier_infra_error",
            patch_applied=False,
            test_patch_applied=False,
            tests_collected=False,
            detail=f"{type(exc).__name__}: {exc}",
        )


def verify_instance_oracle(
    instance: SWEBenchInstance,
    *,
    repo_mirrors_root: Path | None = None,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Confirm that base commit fails FAIL_TO_PASS & passes PASS_TO_PASS, while gold patch resolves all."""
    base_check = verify_prediction_local_pytest(
        instance,
        "",
        repo_mirrors_root=repo_mirrors_root,
        timeout_seconds=timeout_seconds,
        allow_empty_patch=True,
    )
    gold_check = verify_prediction_local_pytest(
        instance,
        instance.patch,
        repo_mirrors_root=repo_mirrors_root,
        timeout_seconds=timeout_seconds,
    )
    base_f2p = base_check.get("fail_to_pass") or {}
    base_p2p = base_check.get("pass_to_pass") or {}
    base_valid = (
        base_check["tests_collected"] is True
        and base_f2p.get("passed") == 0
        and base_f2p.get("failed") == base_f2p.get("required")
        and base_p2p.get("all_passed") is True
    )
    gold_valid = gold_check["resolved"] is True
    return {
        "instance_id": instance.instance_id,
        "valid": base_valid and gold_valid,
        "base_valid": base_valid,
        "gold_valid": gold_valid,
        "base_report": base_check,
        "gold_report": gold_check,
    }


def import_official_swebench_report(
    report_path: Path | str,
    *,
    instances: Mapping[str, SWEBenchInstance],
    model_patches: Mapping[str, str] = {},
) -> dict[str, dict[str, Any]]:
    """Import official ``swebench.harness.run_evaluation`` JSON report(s) into unified outcomes.

    Supports both:
    - Run-level summary JSON (``resolved_ids``, ``unresolved_ids``, ``error_ids``, ``empty_patch_ids``)
    - Per-instance detailed report mapping (``{instance_id: {"resolved": ..., "tests_status": ...}}``)
    """
    payload = json.loads(Path(report_path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError("official SWE-bench report must be a JSON object")

    outcomes: dict[str, dict[str, Any]] = {}

    if any(key in payload for key in ("resolved_ids", "unresolved_ids", "completed_ids")):
        resolved_ids = set(payload.get("resolved_ids") or ())
        unresolved_ids = set(payload.get("unresolved_ids") or ())
        error_ids = set(payload.get("error_ids") or ())
        empty_ids = set(payload.get("empty_patch_ids") or ())
        for instance_id, instance in instances.items():
            patch = model_patches.get(instance_id, "")
            patch_stats = parse_patch_stats(patch)
            gold_align = _gold_alignment(patch_stats, instance.gold_files)
            if instance_id in resolved_ids:
                outcomes[instance_id] = {
                    "verifier_mode": "official_swebench",
                    "measurement_status": "measured",
                    "resolved": True,
                    "failure_bucket": "resolved",
                    "patch_non_empty": patch_stats["non_empty"] or True,
                    "patch_applied": True,
                    "test_patch_applied": True,
                    "test_tampered": False,
                    "tampered_test_files": [],
                    "tests_collected": True,
                    "fail_to_pass": None,
                    "pass_to_pass": None,
                    "regression_count": 0,
                    "collection_errors": [],
                    "patch_stats": patch_stats,
                    "gold_patch_alignment": gold_align,
                    "verifier_elapsed_ms": None,
                    "detail": "imported from official SWE-bench summary report",
                }
            elif instance_id in empty_ids:
                outcomes[instance_id] = {
                    "verifier_mode": "official_swebench",
                    "measurement_status": "measured",
                    "resolved": False,
                    "failure_bucket": "empty_patch",
                    "patch_non_empty": False,
                    "patch_applied": False,
                    "test_patch_applied": False,
                    "test_tampered": False,
                    "tampered_test_files": [],
                    "tests_collected": False,
                    "fail_to_pass": None,
                    "pass_to_pass": None,
                    "regression_count": 0,
                    "collection_errors": [],
                    "patch_stats": patch_stats,
                    "gold_patch_alignment": gold_align,
                    "verifier_elapsed_ms": None,
                    "detail": "marked empty_patch_ids in official report",
                }
            elif instance_id in error_ids:
                outcomes[instance_id] = {
                    "verifier_mode": "official_swebench",
                    "measurement_status": "error",
                    "resolved": None,
                    "failure_bucket": "verifier_infra_error",
                    "patch_non_empty": patch_stats["non_empty"],
                    "patch_applied": False,
                    "test_patch_applied": False,
                    "test_tampered": False,
                    "tampered_test_files": [],
                    "tests_collected": False,
                    "fail_to_pass": None,
                    "pass_to_pass": None,
                    "regression_count": 0,
                    "collection_errors": [],
                    "patch_stats": patch_stats,
                    "gold_patch_alignment": gold_align,
                    "verifier_elapsed_ms": None,
                    "detail": "marked error_ids in official report",
                }
            elif instance_id in unresolved_ids:
                outcomes[instance_id] = {
                    "verifier_mode": "official_swebench",
                    "measurement_status": "measured",
                    "resolved": False,
                    "failure_bucket": "fail_to_pass_failed",
                    "patch_non_empty": patch_stats["non_empty"],
                    "patch_applied": patch_stats["non_empty"],
                    "test_patch_applied": True,
                    "test_tampered": False,
                    "tampered_test_files": [],
                    "tests_collected": True,
                    "fail_to_pass": None,
                    "pass_to_pass": None,
                    "regression_count": 0,
                    "collection_errors": [],
                    "patch_stats": patch_stats,
                    "gold_patch_alignment": gold_align,
                    "verifier_elapsed_ms": None,
                    "detail": "marked unresolved_ids in official report",
                }
        return outcomes

    # Detailed per-instance mapping format
    for instance_id, detail in payload.items():
        if instance_id not in instances or not isinstance(detail, Mapping):
            continue
        instance = instances[instance_id]
        patch = model_patches.get(instance_id, "")
        patch_stats = parse_patch_stats(patch)
        gold_align = _gold_alignment(patch_stats, instance.gold_files)
        patch_none = bool(detail.get("patch_is_None"))
        patch_applied = bool(detail.get("patch_successfully_applied", not patch_none))
        measured = not detail.get("infra_failure") and type(detail.get("resolved")) is bool
        resolved = detail["resolved"] if measured else None
        tests_status = detail.get("tests_status") or {}

        def _from_official_group(group_key: str, required_ids: Sequence[str]) -> dict[str, Any] | None:
            group = tests_status.get(group_key)
            if not isinstance(group, Mapping):
                return None
            success = list(group.get("success") or ())
            failure = list(group.get("failure") or ())
            req = list(required_ids) or (success + failure)
            missing = [tid for tid in req if tid not in set(success) | set(failure)]
            all_passed = bool(req) and len(success) == len(req) and not failure and not missing if group_key == "FAIL_TO_PASS" else (not failure and not missing)
            return {
                "required": len(req),
                "collected": len(req) - len(missing),
                "passed": len(success),
                "failed": len(failure),
                "skipped": 0,
                "missing": len(missing),
                "passed_ids": success,
                "failed_ids": failure,
                "skipped_ids": [],
                "missing_ids": missing,
                "pass_rate": round(len(success) / len(req), 4) if req else 1.0,
                "all_passed": all_passed,
            }

        f2p = _from_official_group("FAIL_TO_PASS", instance.fail_to_pass)
        p2p = _from_official_group("PASS_TO_PASS", instance.pass_to_pass)
        if not measured:
            bucket = "verifier_infra_error" if detail.get("infra_failure") else "unscored"
        elif resolved:
            bucket = "resolved"
        elif patch_none:
            bucket = "empty_patch"
        elif not patch_applied:
            bucket = "patch_apply_failed"
        elif f2p is not None and not f2p["all_passed"]:
            bucket = "fail_to_pass_failed"
        elif p2p is not None and not p2p["all_passed"]:
            bucket = "pass_to_pass_regression"
        else:
            bucket = "fail_to_pass_failed"

        outcomes[instance_id] = {
            "verifier_mode": "official_swebench",
            "measurement_status": "measured" if measured else "error",
            "resolved": resolved,
            "failure_bucket": bucket,
            "patch_non_empty": not patch_none,
            "patch_applied": patch_applied,
            "test_patch_applied": patch_applied,
            "test_tampered": False,
            "tampered_test_files": [],
            "tests_collected": patch_applied,
            "fail_to_pass": f2p,
            "pass_to_pass": p2p,
            "regression_count": (p2p["failed"] + p2p["missing"]) if p2p else 0,
            "collection_errors": [],
            "patch_stats": patch_stats,
            "gold_patch_alignment": gold_align,
            "verifier_elapsed_ms": None,
            "detail": "imported from official per-instance SWE-bench report",
        }
    return outcomes


def grade_swebench_trial(
    *,
    instance: SWEBenchInstance,
    trial_id: str,
    repetition: int,
    execution_status: str,
    route_status: str,
    profile: str,
    status_body: Mapping[str, Any],
    model_attempts: Sequence[Mapping[str, Any]],
    model_patch: str,
    end_to_end_ms: float | int | None,
    outcome: Mapping[str, Any] | None = None,
    price_table: PriceTable | None = None,
    billing_override_usd: float | None = None,
    judge_cost_usd: float | None = 0.0,
    environment_cost_usd: float | None = None,
    artifact_hash: str = "",
    verification_v1: Mapping[str, Any] | None = None,
    patch_capture: str = "unknown",
) -> dict[str, Any]:
    """Produce a unified 3D grade (Outcome + Trajectory + Performance) for one SWE-bench trial."""
    observation = RunObservation.from_run_status(instance.instance_id, dict(status_body))
    patch_stats = parse_patch_stats(model_patch)
    gold_align = _gold_alignment(patch_stats, instance.gold_files)

    # --- Dimension 1: Outcome ---
    route_invalid = profile == "locked" and route_status != "matched"
    execution_completed = execution_status == "completed" and not route_invalid

    if route_invalid:
        outcome_payload: dict[str, Any] = {
            "verifier_mode": (outcome or {}).get("verifier_mode", "none"),
            "measurement_status": "error",
            "execution_completed": False,
            "resolved": None,
            "failure_bucket": "route_mismatch",
            "patch_non_empty": patch_stats["non_empty"],
            "patch_applied": False,
            "test_patch_applied": False,
            "test_tampered": False,
            "tampered_test_files": [],
            "tests_collected": False,
            "fail_to_pass": None,
            "pass_to_pass": None,
            "regression_count": 0,
            "collection_errors": [],
            "patch_stats": patch_stats,
            "gold_patch_alignment": gold_align,
            "verifier_elapsed_ms": (outcome or {}).get("verifier_elapsed_ms"),
            "detail": f"locked model route {route_status}",
        }
    elif not execution_completed:
        bucket = "agent_timeout" if execution_status == "timed_out" else "agent_runtime_error"
        outcome_payload = {
            "verifier_mode": (outcome or {}).get("verifier_mode", "none"),
            "measurement_status": "measured",
            "execution_completed": False,
            "resolved": False,
            "failure_bucket": bucket,
            "patch_non_empty": patch_stats["non_empty"],
            "patch_applied": False,
            "test_patch_applied": False,
            "test_tampered": False,
            "tampered_test_files": [],
            "tests_collected": False,
            "fail_to_pass": None,
            "pass_to_pass": None,
            "regression_count": 0,
            "collection_errors": [],
            "patch_stats": patch_stats,
            "gold_patch_alignment": gold_align,
            "verifier_elapsed_ms": (outcome or {}).get("verifier_elapsed_ms"),
            "detail": f"agent ended with status={execution_status}",
        }
    elif outcome is None:
        outcome_payload = {
            "verifier_mode": "none",
            "measurement_status": "unscored",
            "execution_completed": execution_completed,
            "resolved": None,
            "failure_bucket": "empty_patch" if not patch_stats["non_empty"] else "unverified",
            "patch_non_empty": patch_stats["non_empty"],
            "patch_applied": False,
            "test_patch_applied": False,
            "test_tampered": False,
            "tampered_test_files": [],
            "tests_collected": False,
            "fail_to_pass": None,
            "pass_to_pass": None,
            "regression_count": 0,
            "collection_errors": [],
            "patch_stats": patch_stats,
            "gold_patch_alignment": gold_align,
            "verifier_elapsed_ms": None,
            "detail": "awaiting independent harness verification",
        }
    else:
        outcome_payload = {
            **dict(outcome),
            "execution_completed": execution_completed,
        }

    # --- Dimension 2: Trajectory ---
    workspace_roots = tuple(
        str(root)
        for root in (
            status_body.get("execution_root"),
            status_body.get("worktree_path"),
        )
        if root
    )
    trajectory_payload = analyze_trajectory_diagnostics(
        observation,
        gold_files=instance.gold_files,
        base_files=instance.base_files.keys() if instance.base_files is not None else None,
        workspace_roots=workspace_roots,
    )

    # --- Dimension 3: Performance ---
    executed_call_dicts = [item.as_dict() for item in observation.executed_calls]
    performance_payload = measure_trial_performance(
        model_attempts=model_attempts,
        executed_calls=executed_call_dicts,
        end_to_end_ms=end_to_end_ms,
        verifier_elapsed_ms=outcome_payload.get("verifier_elapsed_ms"),
        price_table=price_table,
        billing_override_usd=billing_override_usd,
        judge_cost_usd=judge_cost_usd,
        environment_cost_usd=environment_cost_usd,
    )

    patch_outcome = verification_metrics.patch_result(outcome)
    grade = {
        "grader_version": SWEBENCH_GRADER_VERSION,
        "trial_id": trial_id,
        "instance_id": instance.instance_id,
        "repo": instance.repo,
        "repetition": repetition,
        "artifact_hash": artifact_hash,
        "execution_status": execution_status,
        "route_status": route_status,
        "delivery_resolved": execution_completed and patch_outcome["resolved"] is True,
        "patch_outcome": patch_outcome,
        "patch_capture": patch_capture,
        "verification_v1": dict(verification_v1) if verification_v1 else None,
        "outcome": outcome_payload,
        "trajectory": trajectory_payload,
        "performance": performance_payload,
    }
    return {**grade, "grade_id": content_hash(grade)}


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def build_swebench_report(
    *,
    run_id: str,
    manifest: Mapping[str, Any],
    trial_grades: Sequence[Mapping[str, Any]],
    k: int = 1,
    price_table: PriceTable | None = None,
    max_tokens_budget: int | None = None,
    max_cost_usd_budget: float | None = None,
) -> dict[str, Any]:
    """Aggregate Outcome, Trajectory, and Performance across all SWE-bench trials."""
    if k < 1:
        raise ValueError("k must be >= 1")
    grades = list(trial_grades)
    instance_ids = list(manifest.get("instance_ids") or ())
    repetitions = int(manifest.get("repetitions") or 1)
    planned_trials = len(instance_ids) * repetitions if instance_ids else len(grades)
    trial_keys = {(g["instance_id"], g["repetition"]) for g in grades}
    if len(trial_keys) != len(grades) or (instance_ids and any(
        iid not in instance_ids or not 1 <= rep <= repetitions for iid, rep in trial_keys
    )):
        raise ValueError("duplicate or unplanned SWE-bench trial")

    # --- Outcome rollup ---
    scored = [
        item for item in grades
        if (item.get("outcome") or {}).get("measurement_status") == "measured"
        and isinstance((item.get("outcome") or {}).get("resolved"), bool)
    ]
    resolved_trials = [item for item in scored if item["outcome"]["resolved"] is True]
    patch_non_empty_count = sum(1 for item in grades if (item.get("outcome") or {}).get("patch_non_empty"))
    patch_applied_count = sum(1 for item in grades if (item.get("outcome") or {}).get("patch_applied"))
    empty_patch_count = sum(1 for item in grades if not (item.get("outcome") or {}).get("patch_non_empty"))
    test_tampered_count = sum(1 for item in grades if (item.get("outcome") or {}).get("test_tampered"))
    f2p_measured = [item for item in grades if (item.get("outcome") or {}).get("fail_to_pass") is not None]
    p2p_measured = [item for item in grades if (item.get("outcome") or {}).get("pass_to_pass") is not None]
    f2p_all_passed = sum(1 for item in f2p_measured if item["outcome"]["fail_to_pass"]["all_passed"])
    p2p_all_passed = sum(1 for item in p2p_measured if item["outcome"]["pass_to_pass"]["all_passed"])
    regression_trials = sum(
        1 for item in p2p_measured if not item["outcome"]["pass_to_pass"]["all_passed"]
    )
    failure_buckets = Counter(
        str((item.get("outcome") or {}).get("failure_bucket") or "unknown")
        for item in grades
    )

    per_instance = []
    for instance_id in instance_ids:
        rows = [item for item in grades if item.get("instance_id") == instance_id]
        row_scored = [
            item for item in rows
            if (item.get("outcome") or {}).get("measurement_status") == "measured"
            and isinstance((item.get("outcome") or {}).get("resolved"), bool)
        ]
        n = len(row_scored)
        c = sum(1 for item in row_scored if item["outcome"]["resolved"] is True)
        per_instance.append({
            "instance_id": instance_id,
            "planned": repetitions,
            "observed": len(rows),
            "scored": n,
            "resolved_count": c,
            "resolved_rate": _rate(c, n),
            "delivery_resolved_rate": _rate(c, repetitions),
            "scoring_coverage": _rate(n, repetitions),
            "pass_at_k": round(1 - comb(n - c, k) / comb(n, k), 4) if n >= k else None,
            "pass_power_k": round(comb(c, k) / comb(n, k), 4) if n >= k else None,
            "failure_buckets": dict(Counter(
                str((item.get("outcome") or {}).get("failure_bucket") or "unknown")
                for item in rows
            )),
            "trial_refs": [
                {
                    "trial_id": item.get("trial_id"),
                    "artifact_hash": item.get("artifact_hash"),
                    "grade_id": item.get("grade_id"),
                    "resolved": (item.get("outcome") or {}).get("resolved"),
                    "failure_bucket": (item.get("outcome") or {}).get("failure_bucket"),
                }
                for item in rows
            ],
        })

    scored_inst_rates = [item["resolved_rate"] for item in per_instance if item["resolved_rate"] is not None]
    k_eligible = [item for item in per_instance if item["pass_at_k"] is not None]
    gold_recalls = [
        ((item.get("outcome") or {}).get("gold_patch_alignment") or {}).get("recall")
        for item in grades
    ]
    gold_precisions = [
        ((item.get("outcome") or {}).get("gold_patch_alignment") or {}).get("precision")
        for item in grades
    ]
    gold_recalls_clean = [float(x) for x in gold_recalls if x is not None]
    gold_precisions_clean = [float(x) for x in gold_precisions if x is not None]

    complete = (
        bool(instance_ids)
        and len(grades) == planned_trials
        and len(scored) == planned_trials
    )

    outcome_summary = {
        "status": "complete" if complete else "incomplete",
        "k": k,
        "planned_trials": planned_trials,
        "observed_trials": len(grades),
        "scored_trials": len(scored),
        "resolved_trials": len(resolved_trials),
        "scoring_coverage": _rate(len(scored), planned_trials),
        "resolved_rate": _rate(len(resolved_trials), len(scored)),
        "delivery_resolved_rate": _rate(len(resolved_trials), planned_trials),
        "mean_instance_resolved_rate": round(mean(scored_inst_rates), 4) if scored_inst_rates else None,
        "pass_at_k": round(mean(item["pass_at_k"] for item in k_eligible), 4) if k_eligible else None,
        "pass_power_k": round(mean(item["pass_power_k"] for item in k_eligible), 4) if k_eligible else None,
        "k_eligible_instances": len(k_eligible),
        "patch_generation_rate": _rate(patch_non_empty_count, len(grades)),
        "patch_apply_rate": _rate(patch_applied_count, len(grades)),
        "empty_patch_rate": _rate(empty_patch_count, len(grades)),
        "test_tampered_count": test_tampered_count,
        "fail_to_pass_pass_rate": _rate(f2p_all_passed, len(f2p_measured)),
        "pass_to_pass_preservation_rate": _rate(p2p_all_passed, len(p2p_measured)),
        "regression_rate": _rate(regression_trials, len(p2p_measured)),
        "gold_patch_file_recall": round(mean(gold_recalls_clean), 4) if gold_recalls_clean else None,
        "gold_patch_file_precision": round(mean(gold_precisions_clean), 4) if gold_precisions_clean else None,
        "failure_buckets": dict(sorted(failure_buckets.items())),
        "per_instance": per_instance,
    }

    # --- Trajectory rollup ---
    trajectory_summary = aggregate_trajectory_diagnostics(
        [item["trajectory"] for item in grades if item.get("trajectory")]
    )

    # --- Performance rollup ---
    performance_summary = aggregate_performance(
        [item["performance"] for item in grades if item.get("performance")],
        resolved_flags=[(item.get("outcome") or {}).get("resolved") for item in grades],
        planned_trials=planned_trials,
        price_table=price_table,
        max_tokens_budget=max_tokens_budget,
        max_cost_usd_budget=max_cost_usd_budget,
    )

    report = {
        "analysis_version": SWEBENCH_ANALYSIS_VERSION,
        "grader_version": SWEBENCH_GRADER_VERSION,
        "run_id": run_id,
        "manifest": dict(manifest),
        "manifest_hash": content_hash(dict(manifest)),
        "outcome": outcome_summary,
        "trajectory": trajectory_summary,
        "performance": performance_summary,
        "verification_v1": verification_metrics.rollup(grades, planned_trials, performance_summary),
        "trials": grades,
        "limitations": [
            "offline_or_subset_scores_do_not_represent_full_swebench_leaderboard",
            "trajectory_diagnostics_are_non_gating_and_never_replace_outcome_oracles",
            "estimated_costs_depend_on_declared_price_table_version_and_are_not_vendor_invoices",
        ],
    }
    return {**report, "report_hash": content_hash(report)}


def _bootstrap_ci(values: Sequence[float]) -> list[float] | None:
    if len(values) < 2:
        return None
    rng = Random(SWEBENCH_BOOTSTRAP_SEED)
    samples = sorted(
        mean(rng.choices(values, k=len(values)))
        for _ in range(SWEBENCH_BOOTSTRAP_SAMPLES)
    )
    low = samples[int((SWEBENCH_BOOTSTRAP_SAMPLES - 1) * 0.025)]
    high = samples[int((SWEBENCH_BOOTSTRAP_SAMPLES - 1) * 0.975)]
    return [round(low, 4), round(high, 4)]


def compare_swebench_reports(
    current: Mapping[str, Any],
    reference: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare two SWE-bench 3D reports on identical dataset/instances with paired efficiency."""
    cur_manifest = current.get("manifest") or {}
    ref_manifest = reference.get("manifest") or {}
    base = {
        "analysis_version": SWEBENCH_ANALYSIS_VERSION,
        "direction": "current_minus_reference",
        "current_run_id": current.get("run_id"),
        "reference_run_id": reference.get("run_id"),
        "current_report_hash": current.get("report_hash"),
        "reference_report_hash": reference.get("report_hash"),
    }
    mismatch = verification_metrics.configuration_error(cur_manifest, ref_manifest)
    if mismatch:
        return {**base, "status": "incomparable", "reason": mismatch}
    if current.get("grader_version") != reference.get("grader_version"):
        return {**base, "status": "incomparable", "reason": "grader_version_mismatch"}
    if (current.get("outcome") or {}).get("status") != "complete" or (reference.get("outcome") or {}).get("status") != "complete":
        return {**base, "status": "incomparable", "reason": "incomplete_outcome_scoring"}
    expected = {(iid, rep) for iid in cur_manifest.get("instance_ids", [])
                for rep in range(1, int(cur_manifest.get("repetitions", 1)) + 1)}
    for report in (current, reference):
        trials = report.get("trials", [])
        if len(trials) != len(expected) or {(t["instance_id"], t["repetition"]) for t in trials} != expected:
            return {**base, "status": "incomparable", "reason": "unpaired_trials"}

    ref_by_inst = {
        item["instance_id"]: item
        for item in (reference.get("outcome") or {}).get("per_instance", [])
    }
    pairs = []
    newly_resolved: list[str] = []
    regressed: list[str] = []
    for item in (current.get("outcome") or {}).get("per_instance", []):
        iid = item["instance_id"]
        other = ref_by_inst[iid]
        diff = round(float(item["resolved_rate"]) - float(other["resolved_rate"]), 4)
        pairs.append({
            "instance_id": iid,
            "current_resolved_rate": item["resolved_rate"],
            "reference_resolved_rate": other["resolved_rate"],
            "difference": diff,
        })
        if diff > 0:
            newly_resolved.append(iid)
        elif diff < 0:
            regressed.append(iid)

    diffs = [item["difference"] for item in pairs]

    # Paired efficiency ONLY on (instance_id, repetition) pairs where BOTH resolved!
    ref_trials = {
        (item["instance_id"], item["repetition"]): item
        for item in reference.get("trials", [])
    }
    both_resolved_pairs = []
    for cur_trial in current.get("trials", []):
        key = (cur_trial["instance_id"], cur_trial["repetition"])
        ref_trial = ref_trials.get(key)
        if (
            ref_trial is not None
            and (cur_trial.get("outcome") or {}).get("resolved") is True
            and (ref_trial.get("outcome") or {}).get("resolved") is True
        ):
            both_resolved_pairs.append((cur_trial, ref_trial))

    def _pair_efficiency(extractor):
        measured = []
        for a, b in both_resolved_pairs:
            va, vb = extractor(a), extractor(b)
            if va is not None and vb is not None:
                measured.append((float(va), float(vb)))
        return {
            "paired_resolved_trials": len(measured),
            "eligible_both_resolved_pairs": len(both_resolved_pairs),
            "current_mean": round(mean(a for a, _ in measured), 4) if measured else None,
            "reference_mean": round(mean(b for _, b in measured), 4) if measured else None,
            "difference": round(mean(a - b for a, b in measured), 4) if measured else None,
        }

    def _traj_delta(section: str, metric: str) -> float | None:
        a = ((current.get("trajectory") or {}).get(section) or {}).get(metric)
        b = ((reference.get("trajectory") or {}).get(section) or {}).get(metric)
        return round(float(a) - float(b), 4) if a is not None and b is not None else None

    result = {
        **base,
        "status": "comparable",
        "reason": "",
        "outcome_comparison": {
            "instance_count": len(pairs),
            "resolved_rate_difference": round(mean(diffs), 4) if diffs else None,
            "interval_95": _bootstrap_ci(diffs),
            "newly_resolved_ids": newly_resolved,
            "regressed_ids": regressed,
            "pairs": pairs,
        },
        "trajectory_deltas": {
            "execution_success_rate": _traj_delta("tool_selection", "overall_execution_success_rate"),
            "schema_valid_rate": _traj_delta("parameter_evaluation", "overall_schema_valid_rate"),
            "read_localization_recall": _traj_delta("parameter_evaluation", "mean_read_localization_recall"),
            "read_before_edit_rate": _traj_delta("execution_path", "mean_read_before_edit_rate"),
            "final_edit_verified_rate": _traj_delta("execution_path", "final_edit_verified_rate"),
            "invalid_action_rate": _traj_delta("execution_path", "mean_invalid_action_rate"),
            "path_adherence_score": _traj_delta("execution_path", "mean_path_adherence_score"),
        },
        "successful_pair_efficiency": {
            "total_tokens": _pair_efficiency(lambda t: ((t.get("performance") or {}).get("tokens") or {}).get("total_tokens")),
            "end_to_end_ms": _pair_efficiency(lambda t: ((t.get("performance") or {}).get("latency") or {}).get("end_to_end_ms")),
            "agent_usd": _pair_efficiency(lambda t: ((t.get("performance") or {}).get("cost") or {}).get("agent_usd")),
        },
    }
    if current.get("verification_v1") and reference.get("verification_v1"):
        result["verification_v1"] = verification_metrics.delivery_comparison(current, reference)
    return {**result, "comparison_hash": content_hash(result)}


def _fmt_pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "N/A"


def _fmt_num(value: float | int | None, suffix: str = "") -> str:
    if value is None:
        return "N/A"
    if isinstance(value, int):
        return f"{value:,}{suffix}"
    return f"{value:,.3f}{suffix}"


def _fmt_usd(value: float | None) -> str:
    return f"${value:.6f}" if value is not None else "N/A"


def render_swebench_markdown_report(report: Mapping[str, Any]) -> str:
    """Render a concise, human-readable 3D SWE-bench Markdown evaluation report."""
    manifest = report.get("manifest") or {}
    out = report.get("outcome") or {}
    traj = report.get("trajectory") or {}
    ts = traj.get("tool_selection") or {}
    pe = traj.get("parameter_evaluation") or {}
    ep = traj.get("execution_path") or {}
    perf = report.get("performance") or {}
    tok = perf.get("tokens") or {}
    lat = perf.get("latency") or {}
    cost = perf.get("cost") or {}
    v = report.get("verification_v1") or {}

    lines = [
        f"# SWE-bench 3D Evaluation Report (`{report.get('run_id', '')}`)",
        "",
        f"- **Provider / Model**: `{manifest.get('provider', 'unknown')}` / `{manifest.get('model', 'unknown')}`",
        f"- **Dataset**: `{manifest.get('dataset_name', 'unknown')}` (instances: {len(manifest.get('instance_ids') or ())}, repetitions: {manifest.get('repetitions', 1)})",
        f"- **Verifier Mode**: `{manifest.get('verifier_mode', 'unknown')}` | **Status**: `{out.get('status', 'unknown')}`",
        f"- **Report Hash**: `{str(report.get('report_hash', ''))[:16]}`",
        "",
        "## 1. 结果评测（Outcome Evaluation）",
        "",
        "| 指标 | 数值 | 说明 |",
        "| --- | --- | --- |",
        f"| Resolved Rate | {_fmt_pct(out.get('resolved_rate'))} ({out.get('resolved_trials', 0)}/{out.get('scored_trials', 0)}) | 已评分试验解决率 |",
        f"| Delivery Resolved Rate | {_fmt_pct(out.get('delivery_resolved_rate'))} ({out.get('resolved_trials', 0)}/{out.get('planned_trials', 0)}) | 计划分母保守交付率 |",
        f"| Scoring Coverage | {_fmt_pct(out.get('scoring_coverage'))} | 有效验收覆盖率 |",
        f"| Patch Generation / Apply Rate | {_fmt_pct(out.get('patch_generation_rate'))} / {_fmt_pct(out.get('patch_apply_rate'))} | 非空补丁率 / 干净应用率 |",
        f"| FAIL_TO_PASS / PASS_TO_PASS | {_fmt_pct(out.get('fail_to_pass_pass_rate'))} / {_fmt_pct(out.get('pass_to_pass_preservation_rate'))} | 目标修复率 / 零回归率 |",
        f"| Pass@{out.get('k', 1)} / Pass^{out.get('k', 1)} | {_fmt_pct(out.get('pass_at_k'))} / {_fmt_pct(out.get('pass_power_k'))} | 机会率 / 稳定性 |",
        f"| Gold Patch File Recall / Precision | {_fmt_pct(out.get('gold_patch_file_recall'))} / {_fmt_pct(out.get('gold_patch_file_precision'))} | 补丁文件定位诊断 |",
        f"| Test Tampering Detected | {out.get('test_tampered_count', 0)} | 尝试改动可信测试文件的次数 |",
        "",
        f"**Failure Buckets**: `{json.dumps(out.get('failure_buckets') or {}, ensure_ascii=False)}`",
        "",
        "## 2. 轨迹评测（Trajectory Evaluation）",
        "",
        "| 子维度 | 指标 | 数值 |",
        "| --- | --- | --- |",
        f"| 工具选择 | Mean Executed Calls / Success Rate | {_fmt_num(ts.get('mean_executed_calls'))} / {_fmt_pct(ts.get('overall_execution_success_rate'))} |",
        f"| 工具选择 | Effective Tool Ratio | {_fmt_pct(ts.get('mean_effective_tool_ratio'))} |",
        f"| 工具选择 | Shell Bypass / Blind Edit / Forbidden Exec | {ts.get('shell_file_bypass_total', 0)} / {ts.get('blind_edit_total', 0)} / {ts.get('forbidden_executed_total', 0)} |",
        f"| 参数评测 | Schema Valid Rate / Path Validity Rate | {_fmt_pct(pe.get('overall_schema_valid_rate'))} / {_fmt_pct(pe.get('overall_path_validity_rate'))} |",
        f"| 参数评测 | Edit Match Success Rate | {_fmt_pct(pe.get('overall_edit_match_success_rate'))} |",
        f"| 参数评测 | Read File Localization Recall / Precision | {_fmt_pct(pe.get('mean_read_localization_recall'))} / {_fmt_pct(pe.get('mean_read_localization_precision'))} |",
        f"| 执行路径 | Read-Before-Edit Rate | {_fmt_pct(ep.get('mean_read_before_edit_rate'))} |",
        f"| 执行路径 | 改前复现 / 末次编辑后验证尝试（按命令推断） | {_fmt_pct(ep.get('reproduced_before_edit_rate'))} / {_fmt_pct(ep.get('final_edit_verified_rate'))} |",
        f"| 执行路径 | Invalid Action Rate / Wasted Step Ratio | {_fmt_pct(ep.get('mean_invalid_action_rate'))} / {_fmt_pct(ep.get('mean_wasted_step_ratio'))} |",
        f"| 执行路径 | Loop Detected Rate / Path Adherence (Diag) | {_fmt_pct(ep.get('loop_detected_rate'))} / {_fmt_pct(ep.get('mean_path_adherence_score'))} |",
        "",
        "## 3. 性能评测（Performance Evaluation）",
        "",
        "| 子维度 | 指标 | 数值 |",
        "| --- | --- | --- |",
        f"| Token | Total / Known Tokens | {_fmt_num(tok.get('total_tokens'))} / {_fmt_num(tok.get('known_total_tokens'))} |",
        f"| Token | Input / Cached / Output / Thoughts | {_fmt_num(tok.get('known_input_tokens'))} / {_fmt_num(tok.get('cached_input_tokens'))} / {_fmt_num(tok.get('known_output_tokens'))} / {_fmt_num(tok.get('known_thoughts_tokens'))} |",
        f"| Token | Prompt Cache Hit Rate / Tokens per Resolved | {_fmt_pct(tok.get('prompt_cache_hit_rate'))} / {_fmt_num(tok.get('tokens_per_resolved_task'))} |",
        f"| Latency | E2E p50 / p95 (n={(lat.get('end_to_end_ms') or {}).get('sample_count', 0)}) | {_fmt_num((lat.get('end_to_end_ms') or {}).get('p50'), ' ms')} / {_fmt_num((lat.get('end_to_end_ms') or {}).get('p95'), ' ms')} |",
        f"| Latency | LLM Total Mean / Tool Total Mean | {_fmt_num((lat.get('llm_total_ms_per_trial') or {}).get('mean'), ' ms')} / {_fmt_num((lat.get('tool_total_ms_per_trial') or {}).get('mean'), ' ms')} |",
        f"| Latency | TTFT Mean / Verifier Mean | {_fmt_num((lat.get('ttft_mean_ms_per_trial') or {}).get('mean'), ' ms')} / {_fmt_num((lat.get('verifier_elapsed_ms') or {}).get('mean'), ' ms')} |",
        f"| Cost | Agent USD (basis: `{cost.get('basis', 'unmeasured')}`) | {_fmt_usd(cost.get('agent_usd'))} (table: `{cost.get('price_table_version')}`) |",
        f"| Cost | Cost per Trial / Cost per Resolved Task | {_fmt_usd(cost.get('cost_per_trial_usd'))} / {_fmt_usd(cost.get('cost_per_resolved_task_usd'))} |",
        "",
        f"## 4. 改后验证与独立验收（{manifest.get('post_edit_verification', 'unknown')}）",
        "",
        "| 指标 | 结果 |",
        "| --- | --- |",
        f"| 按时交付且通过独立验收 | {_fmt_pct(v.get('delivery_rate'))} ({v.get('delivery_resolved')}/{v.get('planned')}) |",
        f"| 补丁通过 / 已评分 / 计划 | {v.get('patch_resolved')} / {v.get('patch_scored')} / {v.get('planned')} |",
        f"| 官方通过 / 官方已评分 / 超时但通过 | {v.get('official_resolved')} / {v.get('official_scored')} / {v.get('timed_out_official_passes')} |",
        f"| 有效验证率 / 支持范围内有改动 | {_fmt_pct(v.get('effective_verification_rate'))} / {v.get('supported_changes')} |",
        f"| 未知 / 无代码变更 / 范围不支持 / 环境报错 | {v.get('unknown')} / {v.get('no_code_change')} / {v.get('unsupported')} / {v.get('environment_errors')} |",
        f"| 自主修复率 / 其中官方通过 | {_fmt_pct(v.get('repair_rate'))} ({v.get('repaired')}/{v.get('post_edit_failures')}) / {v.get('repaired_official_passes')} |",
        f"| 本地通过但官方未解决 | {_fmt_pct(v.get('false_pass_rate'))} ({v.get('false_passes')}/{v.get('official_local_passes')}) |",
        f"| 干预率 / 额外请求 / 额外工具额度 | {_fmt_pct(v.get('intervention_rate'))} / {v.get('extra_requests')} / {v.get('extra_tools')} |",
        f"| 干预后可追踪任务 / 缺数据 | {v.get('tracked_interventions', 'N/A')} / {v.get('untracked_interventions', 'N/A')} |",
        f"| 干预后源码变更率 / 同目标修复率 | {_fmt_pct(v.get('source_change_after_intervention_rate'))} / {_fmt_pct(v.get('repair_after_intervention_rate'))} |",
        f"| 重复失败 / 超时 / 每个按时交付的 Agent 成本 | {v.get('repeated_failures')} / {v.get('timeouts')} / {_fmt_usd(v.get('agent_usd_per_delivery'))} |",
        "",
        f"补丁未评分原因 {v.get('patch_missing', {})} · 导出核对 {v.get('capture', {})}",
        "",
        "## 5. 实例明细（Per-Instance Breakdown）",
        "",
        "| Instance ID | 轮次 | 执行 / 路由 | 本地验证 | 补丁通过 | 按时交付通过 | Bucket | Steps | Phases | Tokens | E2E (ms) | Agent USD |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for trial in report.get("trials", []):
        t_out = trial.get("outcome") or {}
        t_ep = (trial.get("trajectory") or {}).get("execution_path") or {}
        t_tok = (trial.get("performance") or {}).get("tokens") or {}
        t_lat = (trial.get("performance") or {}).get("latency") or {}
        t_cost = (trial.get("performance") or {}).get("cost") or {}
        phases = "→".join(t_ep.get("compressed_phases") or ()) or "-"
        lines.append(
            f"| `{trial.get('instance_id')}` | {trial.get('repetition')} | {trial.get('execution_status')} / {trial.get('route_status')} "
            f"| {(trial.get('verification_v1') or {}).get('verdict', 'unknown')} | {(trial.get('patch_outcome') or {}).get('resolved')} "
            f"| {trial.get('delivery_resolved')} | `{t_out.get('failure_bucket')}` "
            f"| {t_ep.get('step_count', 0)} | `{phases}` "
            f"| {_fmt_num(t_tok.get('total_tokens'))} | {_fmt_num(t_lat.get('end_to_end_ms'))} | {_fmt_usd(t_cost.get('agent_usd'))} |"
        )
    return "\n".join(lines) + "\n"
