"""Offline selection and preflight for host-pinned public Python test environments."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from ai_agent_platform.cogent.verification.evidence import classify
from ai_agent_platform.integrations.sandbox import SandboxRuntime
from ai_agent_platform.integrations.source_trace import SourceTrace
from ai_agent_platform.integrations.tools import ToolExecutionContext

from .artifacts import content_hash
from .pricing import load_price_table
from .swebench import SWEBenchInstance, build_swebench_report, materialize_git_repo

RECIPES = Path(__file__).resolve().parents[2] / "evals" / "swebench" / "environments"
SMOKE = {
    "django/django": (
        "django/utils/text.py",
        "python tests/runtests.py utils_tests.test_text.TestUtilsText.test_smart_split --parallel=1",
    ),
    "sympy/sympy": (
        "sympy/core/numbers.py",
        "python -m pytest -q --disable-warnings -p no:cacheprovider "
        "sympy/core/tests/test_args.py::test_sympy__core__numbers__Float",
    ),
}


@dataclass(frozen=True)
class VerificationEnvironment:
    repo: str
    split: str
    image: str
    platform: str
    lock_hash: str
    recipe_hash: str
    python: str
    smoke_source: str
    smoke_command: str

    def metadata(self):
        return asdict(self)


def _inspect(image: str) -> dict:
    result = subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=15)
    if result.returncode:
        raise ValueError("pinned image unavailable locally")
    return json.loads(result.stdout)[0]


def resolve_environment(images: Path, instance: SWEBenchInstance) -> VerificationEnvironment:
    """Only the operator's separate inventory can select local IDs. No pulls or mutable tags."""
    repo = instance.repo
    if repo not in SMOKE or instance.base_files is not None:
        raise ValueError("unsupported verification repository")
    baselines = json.loads((RECIPES / "baselines.json").read_text())[repo]
    splits = [name for name, commits in baselines.items() if instance.base_commit in commits]
    if len(splits) != 1:
        raise ValueError("unapproved baseline")
    name = repo.split("/")[0]
    image = json.loads(images.read_text()).get(name)
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("expected a pinned local image ID")
    meta = _inspect(image)
    lock = (RECIPES / f"{name}.lock").read_bytes()
    recipe = sha256((RECIPES / "Dockerfile").read_bytes() + lock + (RECIPES / "sitecustomize.py").read_bytes()).hexdigest()
    config = meta["Config"]
    platform = meta["Os"] + "/" + meta["Architecture"]
    if (meta["Id"] != image or (config.get("Labels") or {}).get("cogent.recipe") != recipe
            or config.get("Entrypoint") or config.get("Volumes") or platform not in {"linux/arm64", "linux/amd64"}):
        raise ValueError("image identity, platform or recipe mismatch")
    return VerificationEnvironment(repo, splits[0], image, platform, sha256(lock).hexdigest(), recipe,
                                   "3.9", *SMOKE[repo])


# Executed only during explicit, offline setup inside the same restricted Docker runner.
_INVENTORY = """
import hashlib, importlib, json, os, pathlib, socket, sys
name = sys.argv[1]
module = importlib.import_module(name)
origin = pathlib.Path(module.__file__).resolve()
assert origin == pathlib.Path('/workspace', name, '__init__.py')
assert sys.version_info[:2] == (3, 9)
assert all(n == 'lo' or not (int(pathlib.Path('/sys/class/net', n, 'flags').read_text(), 16) & 1)
           for _, n in socket.if_nameindex())
assert not pathlib.Path('/proc/net/route').read_text().splitlines()[1:]
assert not os.path.exists('/var/run/docker.sock') and not os.path.exists('/workspace/.git')
assert os.statvfs('/').f_flag & os.ST_RDONLY
print(json.dumps(dict(python=sys.version.split()[0], origin=str(origin),
    lock_hash=hashlib.sha256(pathlib.Path('/opt/verification/requirements.lock').read_bytes()).hexdigest())))
"""


def preflight(env: VerificationEnvironment, instance: SWEBenchInstance, mirrors: Path | None = None) -> dict:
    baselines = json.loads((RECIPES / "baselines.json").read_text())
    if (env.repo != instance.repo or instance.base_files is not None
            or instance.base_commit not in baselines.get(env.repo, {}).get(env.split, [])
            or (env.smoke_source, env.smoke_command) != SMOKE.get(env.repo)):
        raise ValueError("unapproved baseline or smoke command")
    started = time.monotonic()
    with TemporaryDirectory(prefix="cogent-smoke-") as folder:
        root = Path(folder)
        sha = materialize_git_repo(instance, root / "checkout", repo_mirrors_root=mirrors)
        if sha != instance.base_commit:
            raise ValueError("baseline mismatch")
        sandbox = SandboxRuntime(mode="docker", docker_image=env.image, workspace_parent=root / "sandbox")
        trace = SourceTrace(env.image, env.smoke_source)
        context = ToolExecutionContext("smoke", "smoke", str(root / "checkout"), run_id="smoke",
                                       execution_workspace_mode="patch_only", source_trace=trace)
        try:
            inventory = sandbox.run_command(command=["python", "-c", _INVENTORY, env.repo.split("/")[0]],
                                            context=context)
            if inventory["exit_code"] or inventory["output_truncated"]:
                raise ValueError("import or isolation check failed: " + inventory.get("stderr", "")[-500:])
            info = json.loads(inventory["stdout"])
            if info["lock_hash"] != env.lock_hash:
                raise ValueError("dependency lock mismatch")
            result = sandbox.run_command(command=env.smoke_command, context=context)
            check = classify({"ok": True, "result": result})
            if (check.outcome != "passed" or not trace.sources.get(env.smoke_source)
                    or sandbox.changed_files(context=context)):
                raise ValueError(f"smoke failed ({check.outcome}, {check.detail}, sources={trace.sources}): "
                                 + (result.get("stdout", "") + result.get("stderr", ""))[-700:])
            return {"base_commit": sha, **info, "called_from": trace.sources,
                    "setup_seconds": round(time.monotonic() - started, 3)}
        finally:
            sandbox.cleanup(context=context)


def public_case(instance: SWEBenchInstance) -> SWEBenchInstance:
    """Only the grading side needs real test IDs, oracle data or hints."""
    return replace(instance, fail_to_pass=("withheld_from_inference",), pass_to_pass=(),
                   patch="", test_patch="", hints_text="", pytest_args=(), environment_setup_commit="")


def group_instances(images, instances):
    groups = {}
    for instance in instances:
        env = resolve_environment(images, instance)
        groups.setdefault(env, []).append(public_case(instance))
    return groups


def docker_settings(settings, env: VerificationEnvironment, work_dir: Path):
    return replace(settings, sandbox_mode="docker", sandbox_docker_image=env.image,
                   sandbox_workspace_parent=str(work_dir / "sandbox"), live_workspace_writes_enabled=False,
                   agent_workspace_default_mode="patch_only", agent_workspace_allowed_modes=("patch_only",),
                   mcp_enabled=False, skills_enabled=False, cogent_user_memory_root=str(work_dir / "memory"),
                   cogent_hooks_path="", model_probe_interval_seconds=0)


def check_group(env, cases, output, mirrors=None):
    """Keep preparation latency and failure diagnostics out of the paired configuration."""
    path = Path(output) / "preflight.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    results = {}
    with path.open("x", encoding="utf-8") as stream:
        for case in cases:
            try:
                results[case.instance_id] = preflight(env, case, mirrors)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                results[case.instance_id] = {"error": str(exc)[:900]}
        json.dump({"environment": env.metadata(), "checks": results}, stream, indent=2)
    if any("error" in info for info in results.values()):
        raise ValueError(f"verification environment failed preflight. See {path}")
    return results


def merge_prepared_reports(reports: list[dict], *, planned_ids: list[str]) -> dict:
    """Pool trial grades for one split/arm while preserving each case's environment.

    Only the approved test environment and the corresponding trace image can vary
    by repository. In particular the inference code, grading input and budgets
    must be identical. Never average percentages from unequal groups.
    """
    if not reports or not planned_ids or len(planned_ids) != len(set(planned_ids)):
        raise ValueError("expected reports and unique planned IDs")
    common = None
    environments, smoke, metadata, datasets, grades = {}, {}, {}, {}, []
    price_table = load_price_table()
    for report in reports:
        if content_hash({k: v for k, v in report.items() if k != "report_hash"}) != report.get("report_hash"):
            raise ValueError("report hash mismatch")
        manifest = dict(report["manifest"])
        if content_hash(manifest) != report["manifest_hash"] or manifest["price_table_hash"] != price_table.table_hash:
            raise ValueError("manifest or price table mismatch")
        environment = dict(manifest["environment"])
        group = environment.pop("verification_environment")
        checks = environment.pop("smoke")
        policy = dict(manifest["verification_policy"])
        if (content_hash(policy) != manifest.pop("verification_policy_hash")
                or policy["mode"] != manifest["post_edit_verification"]
                or policy.pop("trace_image") != group["image"] or environment["sandbox_mode"] != "docker"):
            raise ValueError("inconsistent verification policy or image")
        ids = manifest.pop("instance_ids")
        cases = manifest.pop("instance_metadata")
        if (set(ids) != set(cases) or set(ids) != set(checks) or len(ids) != len(set(ids))
                or set(ids).intersection(metadata)):
            raise ValueError("overlapping or inconsistent instance groups")
        repo = group["repo"]
        if environments.setdefault(repo, group) != group:
            raise ValueError("environment drift within repository")
        for iid in ids:
            if cases[iid]["repo"] != repo or checks[iid]["base_commit"] != cases[iid]["base_commit"]:
                raise ValueError("preflight does not match the reported baseline")
        datasets[content_hash(sorted(ids))] = manifest.pop("dataset_hash")
        manifest.update(environment=environment, verification_policy=policy, split=group["split"])
        if common is not None and common != manifest:
            raise ValueError("cannot mix splits, modes or experiment configurations")
        common = manifest
        metadata.update(cases)
        smoke.update(checks)
        grades.extend(report["trials"])
    expected = {(iid, r) for iid in planned_ids for r in range(1, common["repetitions"] + 1)}
    if (set(metadata) != set(planned_ids) or len(grades) != len(expected)
            or {(t["instance_id"], t["repetition"]) for t in grades} != expected):
        raise ValueError("missing, duplicate or unplanned trials")
    common["environment"].update(verification_environments=environments, smoke=smoke)
    common.update(instance_ids=planned_ids, instance_metadata=metadata, dataset_hash=content_hash(datasets),
                  verification_policy_hash=content_hash(common["verification_policy"]))
    return build_swebench_report(run_id="grouped_" + content_hash(sorted(r["report_hash"] for r in reports))[:16],
                                 manifest=common, trial_grades=sorted(grades, key=lambda t: (t["instance_id"], t["repetition"])),
                                 price_table=price_table)
