"""Call-local, host-only provenance for the pinned Python test images."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import PurePosixPath
import re
from uuid import uuid4

from ai_agent_platform.cogent.verification.targets import production_module as _production_module


def _test_entry(args: list[str]) -> bool:
    if not args:
        return False
    if args[0] == "pytest":
        return True
    if args[0] not in {"python", "python3"} or len(args) < 2:
        return False
    return (args[1] in {"tests/runtests.py", "runtests.py"}
            or args[1:3] in (["-m", "unittest"], ["-m", "pytest"]))


@dataclass
class SourceTrace:
    """One use per approved Bash call. Never accepted from ToolResult or model arguments."""

    image: str
    smoke_source: str = ""
    sources: dict[str, str] = field(default_factory=dict, init=False)
    _marker: str = field(default="", init=False)
    _targets: set[str] = field(default_factory=set, init=False)

    def flags(self, args, workspace) -> list[str]:
        self._marker = ""
        self.sources.clear()
        self._targets.clear()
        if not _test_entry(args):
            return []
        before = workspace.command_before_hashes
        if before is None:
            return []
        changed = {p for p in before.keys() | workspace.baseline_hashes.keys()
                   if before.get(p) != workspace.baseline_hashes.get(p)}
        if any(not _production_module(p) for p in changed):
            return []
        self._targets = {self.smoke_source} if self.smoke_source else changed.intersection(before)
        if not 0 < len(self._targets) <= 16:
            return []
        self._marker = "COGENT_" + uuid4().hex + ":"
        return ["--env", "COGENT_TRACE_ID=" + self._marker,
                "--env", "COGENT_TARGETS=" + json.dumps(sorted(self._targets))]

    def consume(self, result, workspace) -> str:
        stderr = result.stderr
        if not self._marker or self._marker not in stderr:
            return stderr
        clean, _, data = stderr.partition("\n" + self._marker)
        if (result.timed_out or result.output_truncated or result.returncode != 0
                or stderr.count(self._marker) != 1 or not data or len(data) > 8192):
            return clean
        try:
            observations = json.loads(data)
        except (ValueError, RecursionError):
            return clean
        if not isinstance(observations, dict):
            return clean
        for path, entry in observations.items():
            if (path not in self._targets or not isinstance(entry, list) or len(entry) != 3
                    or not all(isinstance(value, str) for value in entry)):
                continue
            source_hash, test, test_hash = entry
            if (workspace.command_before_hashes.get(path) == source_hash
                    and re.fullmatch(r"[\w./-]{1,240}\.py", test)
                    and PurePosixPath(test).name.startswith("test") and test != path
                    and workspace.baseline_hashes.get(test) == test_hash
                    and workspace.command_before_hashes.get(test) == test_hash):
                self.sources[path] = test
        return clean
