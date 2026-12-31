"""Cogent-backed SWE-bench execution runner and offline re-verification engine.

Stage 1 executes each SWE-bench instance through the real ``QueryService`` /
``CogentRuntime`` path inside an isolated Git checkout, freezes immutable
redacted trial artifacts, and writes standard ``predictions.jsonl``.
Stage 2 verifies predictions either via the built-in isolated ``local_pytest``
verifier or by importing an official ``swebench.harness.run_evaluation`` report,
producing versioned append-only grades and unified 3D reports (Outcome,
Trajectory, Performance).
"""

from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
import json
import logging
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from ai_agent_platform.agents.coding.models import AgentRunNotFoundError
from ai_agent_platform.cogent.prompts import PROMPT_VERSION
from ai_agent_platform.cogent.verification.contract import downgrade, export_digest
from ai_agent_platform.cogent.verification.models import CLASSIFIER_VERSION, Policy
from ai_agent_platform.evaluation.artifacts import content_hash, redact
from ai_agent_platform.evaluation.pricing import (
    PriceTable,
    load_billing_overrides,
    load_price_table,
)
from ai_agent_platform.evaluation.service import TERMINAL_STATUSES, _default_status_serializer, _source_identity
from ai_agent_platform.evaluation.swebench import (
    SWEBENCH_GRADER_VERSION,
    SWEBENCH_SUITE_ID,
    SWEBenchInstance,
    build_official_harness_command,
    build_swebench_prompt,
    build_swebench_report,
    export_predictions_jsonl,
    extract_model_patch,
    grade_swebench_trial,
    import_official_swebench_report,
    load_swebench_instances,
    materialize_git_repo,
    parse_patch_stats,
    render_swebench_markdown_report,
    verify_prediction_local_pytest,
)
from ai_agent_platform.evaluation.verification_environment import VerificationEnvironment, check_group, public_case
from ai_agent_platform.evaluation.trajectory_diagnostics import (
    _is_safe_relative_path,
    _is_safe_workspace_path,
)


logger = logging.getLogger(__name__)

VERIFIER_MODES = frozenset({"local_pytest", "official_swebench", "none"})


_READ_ONLY_BATCH_TOOLS = frozenset({
    "ReadFile",
    "Grep",
    "Glob",
    "Diff",
    "repo.read_file",
    "repo.search_code",
    "repo.find_files",
})


def _scoped_swebench_approval_allowed(
    pending_approval: Mapping[str, Any],
    *,
    allow_shell: bool,
    workspace_roots: Sequence[str] = (),
) -> tuple[bool, str]:
    all_calls = pending_approval.get("tool_calls") or []
    if not all_calls:
        return False, "empty_pending_tool_calls"
    required_tools = pending_approval.get("approval_required_tools")
    if isinstance(required_tools, Sequence) and not isinstance(required_tools, (str, bytes)) and required_tools:
        required_ids = {
            str(item.get("call_id") or "")
            for item in required_tools
            if isinstance(item, Mapping) and str(item.get("call_id") or "")
        }
        calls_by_id = {
            str(call.get("call_id") or ""): call
            for call in all_calls
            if isinstance(call, Mapping) and str(call.get("call_id") or "")
        }
        if not required_ids or any(cid not in calls_by_id for cid in required_ids):
            return False, "missing_approval_required_call"
        # Only evaluate calls actually awaiting approval; calls already denied by
        # PermissionChecker in the same batch are never executed and return a
        # permission_denied ToolResult so the model can self-correct.
        calls = [calls_by_id[cid] for cid in required_ids]
    else:
        calls = list(all_calls)
    for call in calls:
        name = str(call.get("name") or "")
        args = call.get("arguments") or {}
        if name in _READ_ONLY_BATCH_TOOLS:
            # Read-only tools may share a parallel approval batch with Bash/EditFile.
            raw_path = args.get("file_path") if "file_path" in args else args.get("path")
            allow_root = name in {"Glob", "Grep", "repo.find_files", "repo.search_code"}
            if raw_path is not None and str(raw_path).strip() not in {"", "."}:
                if not _is_safe_workspace_path(
                    raw_path,
                    workspace_roots=workspace_roots,
                    allow_root=allow_root,
                ):
                    return False, f"unsafe_path:{raw_path!r}"
        elif name in {"WriteFile", "EditFile", "sandbox.write_file", "sandbox.apply_patch"}:
            raw_path = args.get("file_path") if "file_path" in args else args.get("path")
            if not _is_safe_workspace_path(
                raw_path,
                workspace_roots=workspace_roots,
                allow_root=False,
            ):
                return False, f"unsafe_path:{raw_path!r}"
        elif name in {"Bash", "sandbox.run_command"}:
            if not allow_shell:
                return False, "shell_approval_disabled"
            cmd = str(args.get("command") or "").strip()
            if not cmd:
                return False, "empty_shell_command"
            raw_cwd = args.get("cwd")
            if raw_cwd is not None and str(raw_cwd).strip() not in {"", "."}:
                if not _is_safe_workspace_path(
                    raw_cwd,
                    workspace_roots=workspace_roots,
                    allow_root=True,
                ):
                    return False, f"unsafe_cwd:{raw_cwd!r}"
        else:
            return False, f"unsupported_auto_approval_tool:{name}"
    return True, "scoped_swebench_trial_workspace"


def _extract_patch_for_agent(
    *,
    query_service: Any,
    agent: Any,
    repo_dir: Path,
    base_sha: str,
    expected_digest: str | None = None,
) -> tuple[str, str]:
    """Extract an authentic git unified diff from the isolated evaluation workspace.

    Avoids the 2MB ``final_files`` cap on large real repositories and avoids phantom
    deletions from directories excluded during ``patch_only`` copy (e.g. ``build/``)
    by syncing only genuinely changed files back into the ephemeral Git checkout and
    running ``git diff``.
    """
    snapshot = getattr(agent, "context_snapshot", None) if agent is not None else None
    exec_ws = getattr(snapshot, "execution_workspace", None) if snapshot is not None else None
    exec_root_str = getattr(exec_ws, "execution_root", None) if exec_ws is not None else None
    exec_root = Path(exec_root_str) if exec_root_str else None

    changed_files: list[str] | None = None
    fallback_patch: str | None = None
    capture = "unavailable" if expected_digest else "not_requested"
    exported = None

    # 1. Try export_change_set directly via runtime (no 2MB final_files cap)
    runtime = getattr(query_service, "_runtime", None)
    exec_runtime = getattr(runtime, "_execution_workspace_runtime", None)
    if exec_runtime is not None and agent is not None and snapshot is not None and exec_ws is not None:
        try:
            base_ctx = runtime._base_tool_context(agent, snapshot, actor_user_id=runtime._actor(agent))
            exported = exec_runtime.export_change_set(base_ctx)
            if isinstance(exported, Mapping):
                if expected_digest:
                    capture = "matched" if export_digest(exported) == expected_digest else "stale_at_capture"
                changed_files = [str(p) for p in (exported.get("changed_files") or ())]
                if isinstance(exported.get("patch"), str):
                    fallback_patch = exported["patch"]
        except (OSError, RuntimeError, ValueError, AttributeError):
            pass

    # 2. Fallback to query_service.evaluation_workspace_changes (for small repos / custom mocks)
    if changed_files is None:
        get_changes = getattr(query_service, "evaluation_workspace_changes", None)
        if get_changes is not None and agent is not None:
            try:
                changes = get_changes(agent)
                if isinstance(changes, Mapping):
                    changed_files = [str(p) for p in (changes.get("changed_files") or ())]
                    if isinstance(changes.get("patch"), str):
                        fallback_patch = changes["patch"]
            except (OSError, RuntimeError, ValueError):
                pass

    # 3. Sync genuinely changed files into the ephemeral trial repo_dir and run git diff
    if changed_files is not None:
        if not changed_files:
            return "", capture
        if exec_root is not None and exec_root.is_dir():
            for rel in changed_files:
                if not _is_safe_relative_path(rel) or rel.startswith(".cogent/"):
                    if expected_digest:
                        capture = "stale_at_capture"
                    continue
                src = exec_root / rel
                dst = repo_dir / rel
                if capture == "matched":
                    base = sha256(dst.read_bytes()).hexdigest() if dst.is_file() else None
                    if base != exported["baseline_file_hashes"][rel]:
                        capture = "stale_at_capture"
                if src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                elif dst.is_file():
                    dst.unlink()
                if capture == "matched":
                    copied = sha256(dst.read_bytes()).hexdigest() if dst.is_file() else None
                    if copied != exported["post_write_file_hashes"][rel]:
                        capture = "stale_at_capture"
            patch = extract_model_patch(repo_dir, base_sha)
            if capture == "matched" and set(parse_patch_stats(patch)["touched_files"]) != set(changed_files):
                capture = "stale_at_capture"
            return patch, capture

    if capture == "matched":
        # No execution root to check the exported patch against the final bytes.
        capture = "unavailable"
    if fallback_patch is not None:
        return fallback_patch, capture
    return extract_model_patch(repo_dir, base_sha), capture


def _attempt_evidence(query_service: Any, agent_run_id: str, body: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    get_events = getattr(query_service, "evaluation_events", None)
    events = [
        {
            "sequence": item.sequence,
            "type": item.type,
            "status": item.status,
            "node": item.node,
            "summary": item.summary,
            "output": item.output,
        }
        for item in get_events(agent_run_id)
    ] if get_events is not None and body else []
    attempts: dict[str, dict[str, Any]] = {}
    routes: list[dict[str, Any]] = []
    for event in events:
        output = event.get("output") or {}
        if event["type"] == "eval_model_attempt_started":
            attempts[output["attempt_id"]] = {**output, "status": "in_flight", "total_tokens": None}
        elif event["type"] == "eval_model_attempt_finished":
            attempts[output["attempt_id"]] = output
        elif event["type"] == "route" and output.get("final_model"):
            routes.append(output["final_model"])
    all_routes = [
        {
            "provider": attempt.get("provider"),
            "model": attempt.get("model"),
            "reported_model": attempt.get("reported_model"),
            "attempt_id": attempt.get("attempt_id"),
        }
        for attempt in attempts.values()
    ] + routes
    return events, list(attempts.values()), all_routes


def _resolve_route_status(
    *,
    expected_provider: str,
    expected_model: str,
    attempts: Sequence[Mapping[str, Any]],
    routes: Sequence[Mapping[str, Any]],
) -> str:
    expected = (expected_provider, expected_model)
    known_routes = [(item.get("provider"), item.get("model")) for item in routes]
    if (
        any(p and m and (p, m) != expected for p, m in known_routes)
        or any(item.get("reported_provider") not in (None, "", expected_provider) for item in attempts)
        or any(item.get("reported_model") not in (None, "", expected_model) for item in attempts)
    ):
        return "mismatch"
    if (
        known_routes
        and all(p and m for p, m in known_routes)
        and all(item.get("status") != "in_flight" for item in attempts)
    ):
        return "matched"
    return "unknown"


def run_swebench_evaluation(
    *,
    instances: Sequence[SWEBenchInstance],
    output_dir: Path | str,
    query_service: Any,
    session_service: Any,
    workspace_service: Any,
    workspace_root: Path | str,
    provider: str,
    model: str,
    dataset_name: str = SWEBENCH_SUITE_ID,
    memory_service: Any = None,
    profile: str = "locked",
    repetitions: int = 1,
    verifier_mode: str = "local_pytest",
    include_hints: bool = False,
    allow_shell_approvals: bool = True,
    post_edit_verification: str | Policy = "off",
    sandbox_mode: str = "local",
    runtime_image_digest: str | None = None,
    verification_environment: VerificationEnvironment | None = None,
    batch_concurrency: int = 1,
    case_timeout_seconds: float = 600.0,
    verifier_timeout_seconds: float = 120.0,
    poll_interval_seconds: float = 0.05,
    stop_grace_seconds: float = 5.0,
    repo_mirrors_root: Path | None = None,
    price_table: PriceTable | None = None,
    billing_overrides: Mapping[str, float] | None = None,
    environment_cost_usd_per_trial: float | None = None,
    max_tokens_budget: int | None = None,
    max_cost_usd_budget: float | None = None,
    k: int = 1,
    secret_values: Callable[[], tuple[str, ...]] | None = None,
    status_serializer: Callable[[Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run Stage 1 inference + Stage 2 verification and persist immutable SWE-bench artifacts."""
    if not instances:
        raise ValueError("instances must be non-empty")
    if profile not in {"locked", "resilience"}:
        raise ValueError("profile must be locked or resilience")
    if verifier_mode not in VERIFIER_MODES:
        raise ValueError(f"verifier_mode must be one of {sorted(VERIFIER_MODES)}")
    if not 1 <= repetitions <= 10:
        raise ValueError("repetitions must be between 1 and 10")
    if verifier_mode == "official_swebench" and (
        verifier_timeout_seconds <= 0 or not float(verifier_timeout_seconds).is_integer()
    ):
        raise ValueError("official SWE-bench requires a positive whole-second verifier timeout")

    policy = (post_edit_verification if isinstance(post_edit_verification, Policy)
              else Policy(mode=post_edit_verification, allow_execution=allow_shell_approvals))
    if not allow_shell_approvals:
        policy = replace(policy, allow_execution=False)
    if verification_environment:
        if (sandbox_mode != "docker" or policy.mode == "off" or include_hints
                or verifier_mode == "local_pytest" or policy.probes):
            raise ValueError("prepared environments require isolated Docker observe/enforce and separate grading")
        instances = [public_case(case) for case in instances]
        policy = replace(policy, trace_image=verification_environment.image)
    elif policy.trace_image:
        raise ValueError("source tracing requires a preflighted environment")
    frozen_policy = asdict(policy)
    if batch_concurrency < 1:
        raise ValueError("batch_concurrency must be positive")
    out_root = Path(output_dir)
    if (out_root / "manifest.json").exists() or (out_root / "trials").exists():
        raise ValueError("use a fresh directory for each SWE-bench run")
    if verification_environment:
        checks = check_group(verification_environment, instances, out_root, repo_mirrors_root)
        inventory = {key: {k: v for k, v in check.items() if k != "setup_seconds"}
                     for key, check in checks.items()}
    out_root.mkdir(parents=True, exist_ok=True)
    trials_dir = out_root / "trials"
    trials_dir.mkdir(parents=True, exist_ok=True)

    ws_root = Path(workspace_root)
    ws_root.mkdir(parents=True, exist_ok=True)
    serialize = status_serializer or _default_status_serializer
    secrets = secret_values() if secret_values is not None else ()
    active_price_table = price_table if price_table is not None else load_price_table()
    run_id = f"swebench_{uuid.uuid4().hex[:12]}"
    source_id = _source_identity()

    manifest = {
        "schema_version": 1,
        "suite_id": SWEBENCH_SUITE_ID,
        "dataset_name": dataset_name,
        "dataset_hash": content_hash([inst.as_dict() for inst in instances]),
        "instance_ids": [inst.instance_id for inst in instances],
        "instance_metadata": {inst.instance_id: inst.public_metadata() for inst in instances},
        "repetitions": repetitions,
        "profile": profile,
        "verifier_mode": verifier_mode,
        "include_hints": include_hints,
        "allow_shell_approvals": allow_shell_approvals,
        "batch_concurrency": batch_concurrency,
        "post_edit_verification": policy.mode,
        "verification_policy": frozen_policy,
        "verification_policy_hash": content_hash(frozen_policy),
        "classifier_version": CLASSIFIER_VERSION,
        "provider": provider,
        "model": model,
        "case_timeout_seconds": case_timeout_seconds,
        "verifier_timeout_seconds": verifier_timeout_seconds,
        "grader_version": SWEBENCH_GRADER_VERSION,
        "price_table_version": active_price_table.version if active_price_table else None,
        "price_table_hash": active_price_table.table_hash if active_price_table else None,
        "environment": {
            **source_id,
            "sandbox_mode": sandbox_mode,
            **({"verification_environment": verification_environment.metadata(),
                "smoke": inventory} if verification_environment else {}),
            "runtime_image_digest": runtime_image_digest,
            "python": platform.python_version(),
            "platform": platform.system(),
            "prompt_version": PROMPT_VERSION,
            "sandbox_network_enabled": False,
            "fallback_enabled": profile == "resilience",
        },
    }
    manifest = redact(manifest, secrets)
    manifest_hash = content_hash(manifest)
    (out_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    trial_grades: list[dict[str, Any]] = []
    predictions: list[dict[str, Any]] = []
    trial_counter = 0

    for rep in range(1, repetitions + 1):
        for instance in instances:
            trial_counter += 1
            trial_id = f"trial_{trial_counter:04d}_{instance.instance_id}"
            print(
                f"[SWE-bench] ({trial_counter}/{len(instances) * repetitions}) "
                f"Starting {instance.instance_id} ({instance.repo}@{instance.base_commit[:8]})...",
                file=sys.stderr,
                flush=True,
            )
            token = f"{run_id.removeprefix('swebench_')}{trial_counter:04x}"
            workspace_id = f"eval_eval_{token}"
            actor_user_id = f"eval-principal:{token}"
            session_id = f"sess_eval_{token}"
            agent_run_id = f"run_eval_{token}"
            repo_dir = ws_root / workspace_id
            interactions: list[dict[str, Any]] = []
            body: dict[str, Any] = {}
            execution_status = "failed"
            termination_reason = ""
            model_patch = ""
            capture = "extraction_failed"
            summary = None
            base_sha = instance.base_commit
            trial_started = time.perf_counter()

            try:
                base_sha = materialize_git_repo(
                    instance,
                    repo_dir,
                    repo_mirrors_root=repo_mirrors_root,
                )
                if verification_environment and base_sha != instance.base_commit:
                    raise ValueError("post-preflight baseline mismatch")
                workspace_service.register(workspace_id=workspace_id, root_path=str(repo_dir))
                if memory_service is not None:
                    memory_service.ensure_workspace_admin(
                        workspace_id=workspace_id,
                        actor_user_id=actor_user_id,
                    )
                create_eval_session = getattr(session_service, "create_eval_session", None)
                if create_eval_session is not None:
                    session = create_eval_session(actor_user_id=actor_user_id, session_id=session_id)
                else:
                    session = session_service.create_session(actor_user_id)
                session_id = session.id

                deadline_mono = time.monotonic() + case_timeout_seconds
                submitted = query_service.submit_run(
                    conversation_id=session_id,
                    message=build_swebench_prompt(instance, include_hints=include_hints),
                    workspace_id=workspace_id,
                    actor_user_id=actor_user_id,
                    provider=provider or None,
                    model=model or None,
                    evaluation=True,
                    evaluation_options={
                        "agent_run_id": agent_run_id,
                        "allow_fallback": profile == "resilience",
                        "deadline": time.time() + max(0.0, case_timeout_seconds),
                        "timeout_seconds": case_timeout_seconds,
                        "post_edit_verification": frozen_policy,
                    },
                )
                agent_run_id = submitted.run_id

                handled_checkpoints: set[str] = set()
                stop_requested = False
                grace_deadline: float | None = None
                while True:
                    now = time.monotonic()
                    try:
                        raw_record = query_service.get_run(agent_run_id)
                        body = serialize(raw_record)
                    except (AgentRunNotFoundError, KeyError):
                        body = {}
                    agent_status = str(body.get("status") or "")

                    if agent_status == "waiting_approval" and now < deadline_mono:
                        pending_approval = body.get("pending_approval") or {}
                        cp_hash = content_hash(pending_approval)
                        if cp_hash not in handled_checkpoints:
                            allowed, decision_reason = _scoped_swebench_approval_allowed(
                                pending_approval,
                                allow_shell=allow_shell_approvals,
                                workspace_roots=tuple(
                                    str(root)
                                    for root in (
                                        body.get("execution_root"),
                                        str(repo_dir),
                                    )
                                    if root
                                ),
                            )
                            interactions.append({
                                "step": len(interactions),
                                "status": agent_status,
                                "checkpoint_hash": cp_hash,
                                "approved": allowed,
                                "reason": decision_reason,
                                "tool_calls": list(pending_approval.get("tool_calls") or ()),
                            })
                            query_service.resume_run(
                                run_id=agent_run_id,
                                approved=allowed,
                                actor_user_id=actor_user_id,
                            )
                            handled_checkpoints.add(cp_hash)
                            continue

                    if agent_status == "waiting_input" and now < deadline_mono:
                        pending_input = body.get("pending_approval") or {}
                        cp_hash = content_hash({"waiting_input": pending_input})
                        if cp_hash not in handled_checkpoints:
                            interactions.append({
                                "step": len(interactions),
                                "status": agent_status,
                                "checkpoint_hash": cp_hash,
                                "approved": None,
                                "reason": "autonomous_swebench_continue",
                            })
                            query_service.continue_run(
                                run_id=agent_run_id,
                                message="Proceed autonomously without asking user questions. Locate the bug, implement the minimal fix in the workspace, and run tests to verify.",
                                actor_user_id=actor_user_id,
                            )
                            handled_checkpoints.add(cp_hash)
                            continue

                    timed_out = now >= deadline_mono
                    if timed_out:
                        stop_requested = True
                        execution_status = "timed_out"
                        termination_reason = "swebench case timeout exceeded"

                    is_terminal = agent_status in TERMINAL_STATUSES - {"waiting_approval", "waiting_input"}
                    stopped_fn = getattr(query_service, "evaluation_run_stopped", None)
                    if stop_requested or is_terminal:
                        stopped = (
                            stopped_fn(agent_run_id, stop=stop_requested)
                            if stopped_fn is not None
                            else True
                        )
                        if stopped:
                            try:
                                body = serialize(query_service.get_run(agent_run_id))
                            except (AgentRunNotFoundError, KeyError):
                                pass
                            if not timed_out:
                                execution_status = str(body.get("status") or "failed")
                                if (
                                    execution_status == "cancelled"
                                    and (body.get("result") or {}).get("terminal_reason") == "eval_deadline"
                                ):
                                    execution_status = "timed_out"
                                    termination_reason = "swebench case timeout exceeded"
                                else:
                                    termination_reason = str((body.get("result") or {}).get("terminal_reason") or "")
                            break
                        grace_deadline = grace_deadline or (now + stop_grace_seconds)
                        if now >= grace_deadline:
                            execution_status = "interrupted"
                            termination_reason = "agent stop unconfirmed within grace period"
                            break
                    time.sleep(poll_interval_seconds)

                agent_obj = None
                try:
                    agent_obj = query_service.get_run(agent_run_id)
                except (AgentRunNotFoundError, KeyError):
                    agent_obj = None
                summary = ((body.get("result") or {}).get("completion_contract") or {}).get("verification")
                model_patch, capture = _extract_patch_for_agent(
                    query_service=query_service,
                    agent=agent_obj,
                    repo_dir=repo_dir,
                    base_sha=base_sha,
                    expected_digest=(summary or {}).get("digest"),
                )
            except Exception as exc:
                execution_status = "failed"
                termination_reason = f"{type(exc).__name__}: {exc}"
                logger.warning("SWE-bench trial %s failed: %s", trial_id, termination_reason)
            finally:
                end_to_end_ms = round((time.perf_counter() - trial_started) * 1000, 3)

            events, attempts, routes = _attempt_evidence(query_service, agent_run_id, body)
            route_status = _resolve_route_status(
                expected_provider=provider,
                expected_model=model,
                attempts=attempts,
                routes=routes,
            )

            if summary and capture != "matched":
                summary = downgrade(summary, capture if capture != "unavailable" else "capture_unavailable")
            if summary and execution_status != "completed" and summary["verdict"] == "passed":
                summary = downgrade(summary, "incomplete_run")
            artifact_body = {
                "schema_version": 1,
                "trial_id": trial_id,
                "run_id": run_id,
                "instance_id": instance.instance_id,
                "repo": instance.repo,
                "base_commit_sha": base_sha,
                "repetition": rep,
                "manifest_hash": manifest_hash,
                "profile": profile,
                "provider": provider,
                "model": model,
                "agent_run_id": agent_run_id if body else "",
                "execution_status": execution_status,
                "termination_reason": termination_reason,
                "route_status": route_status,
                "end_to_end_ms": end_to_end_ms,
                "model_patch": model_patch,
                "patch_capture": capture,
                "verification_v1": summary,
                "status_body": body,
                "events": events,
                "model_attempts": attempts,
                "routes": routes,
                "interactions": interactions,
            }
            redacted_artifact = redact(artifact_body, secrets)
            artifact_hash = content_hash(redacted_artifact)
            frozen_artifact = {**redacted_artifact, "artifact_hash": artifact_hash}
            (trials_dir / f"{trial_id}.artifact.json").write_text(
                json.dumps(frozen_artifact, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            # Cleanup isolated trial workspace only AFTER freezing artifact + patch
            try:
                purge_exec = getattr(query_service, "cleanup_evaluation_run", None)
                if purge_exec is not None:
                    purge_exec(run_id=agent_run_id, workspace_id=workspace_id)
                if memory_service is not None:
                    memory_service.delete_workspace_state(workspace_id=workspace_id)
                session_service.delete_session(session_id)
                purge_ws = getattr(workspace_service, "purge_ephemeral", None)
                if purge_ws is not None:
                    purge_ws(workspace_id)
                else:
                    workspace_service.remove(workspace_id)
            except Exception as exc:
                logger.warning("Cleanup warning for SWE-bench trial %s: %s", trial_id, exc)
            finally:
                shutil.rmtree(repo_dir, ignore_errors=True)

            predictions.append({
                "instance_id": instance.instance_id,
                "model_name_or_path": f"{provider}/{model}" if provider else model,
                "model_patch": model_patch,
            })

            # Stage 2: Independent Verification
            outcome: dict[str, Any] | None = None
            if verifier_mode == "local_pytest" and execution_status == "completed" and (profile != "locked" or route_status == "matched"):
                outcome = verify_prediction_local_pytest(
                    instance,
                    model_patch,
                    repo_mirrors_root=repo_mirrors_root,
                    timeout_seconds=verifier_timeout_seconds,
                )

            billing_usd = None
            if billing_overrides:
                billing_usd = billing_overrides.get(trial_id, billing_overrides.get(instance.instance_id))

            grade = grade_swebench_trial(
                instance=instance,
                trial_id=trial_id,
                repetition=rep,
                execution_status=execution_status,
                route_status=route_status,
                profile=profile,
                status_body=body,
                model_attempts=attempts,
                model_patch=model_patch,
                end_to_end_ms=end_to_end_ms,
                outcome=outcome,
                price_table=active_price_table,
                billing_override_usd=billing_usd,
                environment_cost_usd=environment_cost_usd_per_trial,
                artifact_hash=artifact_hash,
                verification_v1=frozen_artifact["verification_v1"],
                patch_capture=capture,
            )
            with (trials_dir / f"{trial_id}.grades.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(grade, ensure_ascii=False) + "\n")
            trial_grades.append(grade)
            print(
                f"[SWE-bench] ({trial_counter}/{len(instances) * repetitions}) "
                f"Finished {instance.instance_id}: status={execution_status} route={route_status} "
                f"patch_chars={len(model_patch)} bucket={grade['outcome']['failure_bucket']} "
                f"tokens={grade['performance']['tokens']['known_total_tokens']} "
                f"e2e_ms={grade['performance']['latency']['end_to_end_ms']} "
                f"usd={grade['performance']['cost']['agent_usd']}",
                file=sys.stderr,
                flush=True,
            )

    if verifier_mode == "official_swebench":
        _write_official_submissions(
            out_root, predictions, instance_ids=[inst.instance_id for inst in instances],
            repetitions=repetitions, dataset_name=dataset_name, run_id=run_id,
            verifier_timeout_seconds=int(verifier_timeout_seconds),
        )
    else:
        export_predictions_jsonl(predictions, out_root / "predictions.jsonl")

    report = build_swebench_report(
        run_id=run_id,
        manifest=manifest,
        trial_grades=trial_grades,
        k=min(k, repetitions),
        price_table=active_price_table,
        max_tokens_budget=max_tokens_budget,
        max_cost_usd_budget=max_cost_usd_budget,
    )
    (out_root / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (out_root / "report.md").write_text(
        render_swebench_markdown_report(report),
        encoding="utf-8",
    )
    return report


def _write_official_submissions(
    out_root: Path,
    predictions: Sequence[Mapping[str, Any]],
    *,
    instance_ids: Sequence[str],
    repetitions: int,
    dataset_name: str,
    run_id: str,
    verifier_timeout_seconds: int,
) -> None:
    # The official harness indexes predictions by instance_id, so keep each
    # repetition in a distinct submission, with its own harness run ID.
    for rep in range(1, repetitions + 1):
        folder = out_root if repetitions == 1 else out_root / f"rep-{rep}"
        submission_id = run_id if repetitions == 1 else f"{run_id}_rep_{rep}"
        preds_path = export_predictions_jsonl(
            predictions[(rep - 1) * len(instance_ids):rep * len(instance_ids)], folder / "predictions.jsonl"
        )
        harness_cmd = build_official_harness_command(
            predictions_path=preds_path,
            dataset_name=dataset_name,
            run_id=submission_id,
            timeout_seconds=verifier_timeout_seconds,
            instance_ids=instance_ids,
        )
        (folder / "official_harness_command.json").write_text(
            json.dumps(
                {
                    "run_id": submission_id,
                    "predictions_path": str(preds_path),
                    "command": harness_cmd,
                    "shell": shlex.join(harness_cmd),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


def verify_swebench_run(
    *,
    run_dir: Path | str,
    dataset_path: Path | str,
    verifier_mode: str = "local_pytest",
    official_report_path: Path | str | Sequence[Path | str] | None = None,
    repo_mirrors_root: Path | None = None,
    verifier_timeout_seconds: float = 120.0,
    price_table_path: Path | str | None = None,
    billing_overrides_path: Path | str | None = None,
    environment_cost_usd_per_trial: float | None = None,
    k: int = 1,
) -> dict[str, Any]:
    """Offline re-verification & append-only regrading over frozen SWE-bench artifacts."""
    root = Path(run_dir)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    instances = {inst.instance_id: inst for inst in load_swebench_instances(dataset_path)}
    price_table = load_price_table(price_table_path) if price_table_path else load_price_table()
    billing_overrides = load_billing_overrides(billing_overrides_path) if billing_overrides_path else {}

    trials_dir = root / "trials"
    artifact_paths = sorted(trials_dir.glob("*.artifact.json"))
    if not artifact_paths:
        raise ValueError(f"no trial artifacts found in {trials_dir}")

    artifacts: list[dict[str, Any]] = []
    submissions: dict[int, dict[str, str]] = {}
    for path in artifact_paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        digest = payload.get("artifact_hash")
        expected = content_hash({key: val for key, val in payload.items() if key != "artifact_hash"})
        if not digest or digest != expected:
            raise ValueError(f"trial artifact integrity check failed: {path.name}")
        if payload.get("manifest_hash") != content_hash(manifest):
            raise ValueError(f"trial manifest integrity check failed: {path.name}")
        iid = payload["instance_id"]
        expected_meta = (manifest.get("instance_metadata") or {}).get(iid, {})
        if iid not in instances:
            raise ValueError(f"artifact instance_id {iid!r} not found in dataset {dataset_path}")
        if any(expected_meta[key] != getattr(instances[iid], key)
               for key in ("repo", "base_commit") if key in expected_meta):
            raise ValueError(f"regrade dataset baseline mismatch for {iid}")
        patches = submissions.setdefault(int(payload.get("repetition") or 1), {})
        if iid in patches:
            raise ValueError("duplicate trial in SWE-bench submission")
        artifacts.append(payload)
        patches[iid] = str(payload.get("model_patch") or "")

    official_outcomes: dict[int, dict[str, dict[str, Any]]] = {}
    if official_report_path is not None:
        paths = ([official_report_path] if isinstance(official_report_path, (Path, str))
                 else list(official_report_path))
        if (len(paths) != int(manifest.get("repetitions", 1))
                or len({Path(path).resolve() for path in paths}) != len(paths)):
            raise ValueError("supply one distinct official report per repetition, in order")
        for rep, path in enumerate(paths, 1):
            official_outcomes[rep] = import_official_swebench_report(
                path, instances=instances, model_patches=submissions.get(rep, {}),
            )
        verifier_mode = "official_swebench"

    grades: list[dict[str, Any]] = []
    for artifact in artifacts:
        iid = artifact["instance_id"]
        instance = instances[iid]
        outcome: dict[str, Any] | None = None
        if verifier_mode == "official_swebench":
            outcome = official_outcomes.get(int(artifact.get("repetition") or 1), {}).get(iid)
        elif verifier_mode == "local_pytest":
            if artifact["execution_status"] == "completed" and (
                artifact["profile"] != "locked" or artifact["route_status"] == "matched"
            ):
                outcome = verify_prediction_local_pytest(
                    instance,
                    str(artifact.get("model_patch") or ""),
                    repo_mirrors_root=repo_mirrors_root,
                    timeout_seconds=verifier_timeout_seconds,
                )

        trial_id = artifact["trial_id"]
        billing_usd = billing_overrides.get(trial_id, billing_overrides.get(iid))
        grade = grade_swebench_trial(
            instance=instance,
            trial_id=trial_id,
            repetition=int(artifact.get("repetition") or 1),
            execution_status=str(artifact["execution_status"]),
            route_status=str(artifact["route_status"]),
            profile=str(artifact["profile"]),
            status_body=artifact.get("status_body") or {},
            model_attempts=artifact.get("model_attempts") or [],
            model_patch=str(artifact.get("model_patch") or ""),
            end_to_end_ms=artifact.get("end_to_end_ms"),
            outcome=outcome,
            price_table=price_table,
            billing_override_usd=billing_usd,
            environment_cost_usd=environment_cost_usd_per_trial,
            artifact_hash=str(artifact["artifact_hash"]),
            verification_v1=artifact.get("verification_v1"),
            patch_capture=artifact.get("patch_capture", "unknown"),
        )
        with (trials_dir / f"{trial_id}.grades.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(grade, ensure_ascii=False) + "\n")
        grades.append(grade)

    updated_manifest = {
        **manifest,
        "verifier_mode": verifier_mode,
        "verifier_timeout_seconds": verifier_timeout_seconds,
        "grading_source_hash": _source_identity()["grader_hash"],
        "grading_dataset_hash": content_hash([instances[i].as_dict() for i in sorted(instances)]),
        "price_table_version": price_table.version,
        "price_table_hash": price_table.table_hash,
    }
    run_id = str(artifacts[0].get("run_id") or root.name)
    report = build_swebench_report(
        run_id=run_id,
        manifest=updated_manifest,
        trial_grades=grades,
        k=min(k, int(manifest.get("repetitions") or 1)),
        price_table=price_table,
    )
    # Do not replace the report that accompanied the original frozen inference.
    output = root / "regrades" / report["report_hash"]
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (output / "report.md").write_text(
        render_swebench_markdown_report(report),
        encoding="utf-8",
    )
    return report
