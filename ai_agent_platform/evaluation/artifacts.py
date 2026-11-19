"""Versioned, content-addressed execution evidence and offline grades."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
from typing import Any


def content_hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_SECRET_FIELD = re.compile(
    r"^(?:authorization|cookie|set-cookie|(?:.*_)?(?:api[_-]?key|password|credential|secret|access_token|refresh_token))$",
    re.I,
)
_SECRET_TEXT = re.compile(
    r"""(?i)(\b(?:api[_-]?key|password|secret|access_token|refresh_token|authorization)\b["']?\s*[:=]\s*["']?)(?:Bearer\s+)?[^\s"',;}]+"""
    r"|(?<=\bBearer )[A-Za-z0-9._~+/=-]{8,}"
    r"|(?<=://)[^\s/:]+:[^\s/@]+(?=@)"
    r"|\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AKIA[A-Z0-9]{16})\b",
)


def redact(value: Any, secrets: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _SECRET_FIELD.fullmatch(key) else redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return _SECRET_TEXT.sub(lambda match: (match[1] or "") + "[REDACTED]", value)
    return value


@dataclass(frozen=True)
class ExperimentManifest:
    suite_id: str
    dataset_hash: str
    fixture_hash: str
    case_ids: tuple[str, ...]
    repetitions: int
    profile: str
    provider: str
    model: str
    case_timeout_seconds: float
    suite_timeout_seconds: float
    fault_injection: bool
    evaluator_version: str
    regression_tolerance: dict[str, float]
    environment: dict[str, Any]
    schema_version: int = 1

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TrialArtifact:
    trial_id: str
    run_id: str
    agent_run_id: str
    case: dict[str, Any]
    manifest_hash: str
    profile: str
    execution_status: str
    termination_reason: str
    status_body: dict[str, Any]
    events: list[dict[str, Any]]
    evidence: list[dict[str, Any]]
    fixture_files: dict[str, str]
    workspace_changes: dict[str, Any] | None
    model_attempts: list[dict[str, Any]]
    routes: list[dict[str, Any]]
    route_status: str
    runtime_identity: dict[str, Any]
    regrade_reason: str = ""
    interactions: list[dict[str, Any]] = field(default_factory=list)
    final_files: dict[str, str] | None = None
    schema_version: int = 2

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        return {**payload, "artifact_hash": content_hash(payload)}


@dataclass(frozen=True)
class GradeReport:
    artifact_hash: str
    grader_version: str
    status: str
    reason: str
    result: dict[str, Any] | None
    original: bool = False

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        return {**payload, "grade_id": content_hash(payload)}
