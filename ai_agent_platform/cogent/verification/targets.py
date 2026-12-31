"""Rank advisory test paths from a workspace snapshot. Never execute a suggestion."""
from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import Iterable, Mapping


def safe_path(path: str) -> bool:
    return bool(re.fullmatch(r"[\w][\w./-]{0,159}", path)
                and all(part and not part.startswith((".", "-")) for part in path.split("/")))


def test_path(path: str) -> bool:
    file = PurePosixPath(path)
    return (bool({"tests", "test", "testing"}.intersection(file.parts[:-1]))
            or file.name.startswith("test_") or file.name.endswith("_test.py")
            or file.name in {"tests.py", "test.py", "runtests.py", "conftest.py"})


def source_path(path: str) -> bool:
    return path.endswith((".py", ".pyi")) and safe_path(path) and not test_path(path)


def production_module(path: str) -> bool:
    file = PurePosixPath(path)
    return (bool(re.fullmatch(r"[\w./-]{1,240}\.py", path)) and not file.is_absolute()
            and ".." not in file.parts and "tests" not in file.parts
            and not file.name.startswith("test") and not file.name.endswith("_test.py")
            and file.name not in {"runtests.py", "conftest.py", "setup.py", "sitecustomize.py"})


def traceable_change(changed: Mapping) -> bool:
    live = sum(bool(after) for _, after in changed.values())
    return bool(changed) and 0 < live <= 16 and all(production_module(path) for path in changed)


def _package(path: PurePosixPath) -> tuple[str, ...]:
    return tuple(p.removesuffix("_tests") for p in path.parts[:-1]
                 if p not in {"tests", "test", "testing", "src", "lib"})


def _rank(file: PurePosixPath, package: tuple[str, ...]) -> tuple[int, int, int]:
    test_package = _package(file)
    shared = len(set(package).intersection(test_package))
    suffix = 0
    for left, right in zip(reversed(package), reversed(test_package)):
        if left != right:
            break
        suffix += 1
    return (int(test_package == package), suffix, shared)


def rank_tests(changed: Mapping, paths: Iterable[str]) -> list[str]:
    """Prefer a sibling test or mirrored package over a distant namesake.

    Only look up matching filenames in the existing snapshot. Give each edited
    module a first choice before spending more slots on a single module.
    """
    by_name: dict[str, list[str]] = {}
    for path, (_, after) in changed.items():
        if not after or not source_path(path):
            continue
        file = PurePosixPath(path)
        stem = file.parent.name if file.stem == "__init__" else file.stem
        if stem:
            for name in (f"test_{stem}.py", f"{stem}_test.py"):
                by_name.setdefault(name, []).append(path)
    if not by_name:
        return []
    matches: dict[str, list] = {}
    for path in paths:
        sources = by_name.get(path.rsplit("/", 1)[-1])
        if not sources or path in changed or not safe_path(path):
            continue
        file = PurePosixPath(path)
        for source in sources:
            module = PurePosixPath(source)
            score = _rank(file, _package(module))
            if not any(score) and _package(file) and module.stem == "__init__":
                continue
            matches.setdefault(source, []).append((score, path))
    options = []
    for source, items in matches.items():
        best = max(score for score, _ in items)
        # A different package with the same filename is a poor fallback.
        for index, path in enumerate(sorted(p for score, p in items if score == best)[:3]):
            options.append((index, tuple(-v for v in best), source, path))
    return list(dict.fromkeys(item[-1] for item in sorted(options)))[:3]


def django_label(path: str) -> str:
    if path.startswith("tests/") and path.endswith(".py") and safe_path(path):
        label = path[6:-3].replace("/", ".")
        if all(part.isidentifier() for part in label.split(".")):
            return label
    return ""


def display(target: str) -> str:
    name = target.partition("#")[0].partition("[")[0]
    path, *nodes = name.split("::")
    if len(name) <= 160 and safe_path(path) and all(n.isidentifier() for n in nodes):
        return name
    return ""


def matches(path: str, target: str) -> bool:
    name = display(target).partition("::")[0]
    if name == path:
        return True
    if not path.endswith(".py") or not safe_path(path):
        return False
    labels = (django_label(path), path[:-3].replace("/", "."))
    return any(label and (name == label or name.startswith(label + ".")) for label in labels)
