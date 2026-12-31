"""JSON-compatible state. A policy is supplied by the host, never by a tool."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any

SCHEMA = 1
CLASSIFIER_VERSION = "verification-v2"
MAX_FILES = 128
MAX_TARGETS = 16


@dataclass(frozen=True)
class SourceProbe:
    """Host-audited test that asserts an import comes from this workspace.

    Pin the actual invocation and the unchanged test bytes. Ordinary command
    output (including a printed 'PASS') cannot register a probe.
    """

    argv: tuple[str, ...]
    test_path: str
    test_sha256: str
    source_path: str


@dataclass(frozen=True)
class Policy:
    mode: str = "off"
    allow_execution: bool = False
    max_interventions: int = 2
    max_requests: int = 6
    max_tools: int = 10
    seconds: float = 90
    probes: tuple[SourceProbe, ...] = ()
    trace_image: str = ""

    def __post_init__(self):
        if self.trace_image and not re.fullmatch(r"sha256:[0-9a-f]{64}", self.trace_image):
            raise ValueError("a full Docker image ID is required")
        if self.mode not in {"off", "observe", "enforce"}:
            raise ValueError("unknown verification mode")
        if not (0 < self.seconds <= 90 and 0 < self.max_interventions <= 2
                and 0 < self.max_requests <= 6 and 0 < self.max_tools <= 10):
            raise ValueError("invalid verification budget")

    @classmethod
    def restore(cls, raw):
        probes = tuple(SourceProbe(**{**p, "argv": tuple(p["argv"])}) for p in raw["probes"])
        return cls(**{**raw, "probes": probes})


@dataclass(frozen=True)
class Evidence:
    kind: str
    outcome: str
    target: str = ""
    exit_code: int | None = None
    # Only a pinned invocation can attest these paths.
    sources: tuple[str, ...] = ()
    detail: str = ""
    location: str = ""
    case: str = ""


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    target: str = ""

    @property
    def intervene(self):
        return self.action.startswith("request_")


@dataclass
class VerificationState:
    policy: Policy
    schema: int = SCHEMA
    baseline: str = ""
    revision: int = 0
    changed: dict[str, list] = field(default_factory=dict)
    candidates: list[str] = field(default_factory=list)
    django_runner: bool = False
    incomplete: bool = False
    recent: list[dict] = field(default_factory=list)
    required: list[str] = field(default_factory=list)
    open_failures: dict[str, int] = field(default_factory=dict)
    failure_hints: dict[str, dict] = field(default_factory=dict)
    attempted_targets: dict[str, str] = field(default_factory=dict)
    source_revisions: dict[str, int] = field(default_factory=dict)
    first_intervention_revision: int | None = None
    source_changed_after_intervention: bool = False
    repaired_after_intervention: bool = False
    proofs: dict[str, list[str]] = field(default_factory=dict)
    repeated_failure: bool = False
    observed: int = 0
    checks_attempted: int = 0
    checks_passed: int = 0
    had_post_edit_failure: bool = False
    repaired: bool = False
    had_environment_error: bool = False
    had_repeated_failure: bool = False
    interventions: list[str] = field(default_factory=list)
    used_alternative: bool = False
    last_progress: list[int] = field(default_factory=list)
    deadline: float | None = None
    extra_requests: int = 0
    reserved_calls: list[str] = field(default_factory=list)
    disabled_reason: str = ""
    pending_feedback: dict | None = None
    pending_event: dict | None = None
    last_decision: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def restore(cls, raw):
        if not raw or raw.get("schema") != SCHEMA:
            return None
        # v1 tracked only the most recent failure globally.
        values = {k: v for k, v in raw.items() if k not in {"failure_key", "failure_revision"}}
        return cls(**{**values, "policy": Policy.restore(raw["policy"])})

    @property
    def active(self):
        return self.deadline is not None and self.disabled_reason != "steered"

    @property
    def current(self):
        return [item for item in self.recent if item["revision"] == self.revision]

    def stop(self, reason: str):
        self.disabled_reason = reason
        self.pending_feedback = None
