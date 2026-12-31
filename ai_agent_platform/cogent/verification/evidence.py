"""Pure, conservative classification of actual sandbox results."""
from __future__ import annotations

from hashlib import sha256
from pathlib import PurePosixPath
import re
import shlex

from .models import Evidence, SourceProbe
from .targets import safe_path, test_path

_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_NUMBER = r"-?\d{1,12}(?:\.\d{1,12})?"
_ASSERTION = re.compile(rf"\bAssertionError:\s*({_NUMBER})\s*!=\s*({_NUMBER})(?![\w.])")
_PYTEST_ASSERT = re.compile(rf"^E\s+assert ({_NUMBER}|True|False)(?: (==|!=|<=?|>=?) ({_NUMBER}|True|False))?\s*$", re.M)
_PYTEST_FAILURE = re.compile(r"^FAILED ([\w./-]{1,160}\.py)(?:::\w{1,96})*?::(test\w{0,95})(?=\[|\s|$)", re.M)
_PYTEST_LINE = re.compile(r"^([\w./-]{1,160}\.py):([1-9]\d{0,5}): (?:AssertionError|\w+Error)\b", re.M)
_UNITTEST_FAILURE = re.compile(r"^(?:FAIL|ERROR): (test\w{0,95}) \(", re.M)
_UNITTEST_LINE = re.compile(r'^\s*File "(?:/workspace/)?([\w./-]{1,160}\.py)", line ([1-9]\d{0,5}), in (test\w{0,95})\s*$', re.M)
_VALUE_OPTIONS = {"-k", "-m", "--verbosity", "--parallel", "--settings", "--maxfail", "--tb",
                  "--ignore", "--deselect", "--rootdir", "-c", "-n", "-s", "-p", "-t"}
_ENV_ERRORS = ("no module named 'pytest'", "no module named pytest",
               "no module named 'asgiref'", "no module named 'numpy'",
               "no module named 'matplotlib'", "no module named 'pandas'",
               "cannot open shared object file", "failed to import test module: pytest")


def _intent(argv: list[str]) -> tuple[str, list[str]]:
    if not argv:
        return "unknown", []
    exe = PurePosixPath(argv[0]).name
    args = argv[1:]
    if _PYTHON.fullmatch(exe):
        if args[:1] == ["-m"] and len(args) > 1:
            exe, args = args[1], args[2:]
        elif args[:1] == ["-c"]:
            # Inspect only. A version query or arbitrary print is not a test.
            script = args[1] if len(args) > 1 else ""
            if re.search(r"\b(?:assert|pytest|unittest|test_\w*)\b|runtests\.py", script):
                return "reproduction", []
            return "inspection", []
        elif args and PurePosixPath(args[0]).name == "runtests.py":
            return "django", args[1:]
        elif args and args[0].endswith("manage.py") and args[1:2] == ["test"]:
            return "django", args[2:]
        else:
            return "inspection", []
    if exe in {"pytest", "unittest"}:
        return exe, args
    if exe in {"py_compile", "compileall", "ruff", "mypy", "flake8"}:
        return "static", []
    return "inspection", []


def _target(runner: str, args: list[str], cwd: str, argv: list[str]) -> str:
    # Preserve selection flags, parametrization and cwd without persisting raw
    # expressions, scripts or arbitrary argument values in control messages.
    display = runner
    tokens = iter(args)
    for token in tokens:
        if token in _VALUE_OPTIONS and not (runner == "pytest" and token == "-s"):
            next(tokens, None)
        elif not token.startswith("-") and token != "discover":
            # Parameter IDs and selection expressions can contain arbitrary data.
            name = token.partition("[")[0]
            path, *parts = name.split("::")
            if len(name) <= 160 and safe_path(path) and all(p.isidentifier() for p in parts):
                display = name
            break
    identity = "\0".join([cwd, *argv])
    return display + "#" + sha256(identity.encode()).hexdigest()[:16]


def _failure(out: str, runner: str) -> tuple[str, str, str]:
    """Extract one bounded locator. Only pair facts from a single failure."""
    pytest = runner == "pytest"
    failures = list((_PYTEST_FAILURE if pytest else _UNITTEST_FAILURE).finditer(out))
    case = location = detail = ""
    if failures:
        first = failures[0]
        case = first[2] if pytest else first[1]
        if len(failures) > 1:
            return case, "", ""
        for match in (_PYTEST_LINE if pytest else _UNITTEST_LINE).finditer(out):
            if (match[1] == first[1] if pytest else match[3] == case) and safe_path(match[1]) and test_path(match[1]):
                location = f"{match[1]}:{match[2]}"
                break
    match = _ASSERTION.search(out)
    if match:
        detail = f"{match[1]} != {match[2]}"
    elif pytest and (match := _PYTEST_ASSERT.search(out)):
        detail = "assert " + " ".join(s for s in match.groups() if s)
    return case, location, detail


def classify(response: dict, *, command: str = "", probes: tuple[SourceProbe, ...] = (),
             hashes: dict[str, str] | None = None, traced: tuple[str, ...] = ()) -> Evidence:
    result = response.get("result") or {}
    if not isinstance(result, dict):
        return Evidence("unknown", "unknown")
    argv = result.get("command")
    actual = isinstance(argv, list) and all(isinstance(x, str) for x in argv) and bool(argv)
    if not actual:
        try:
            argv = shlex.split(command)
        except ValueError:
            argv = []
    runner, args = _intent(argv)
    test = runner in {"unittest", "pytest", "django"}
    kind = "targeted_test" if test else runner
    cwd = str(result.get("cwd", "."))
    target = _target(runner, args, cwd, argv) if test else ""
    code = result.get("exit_code")
    if type(code) is not int:
        code = None

    def evidence(outcome, *, sources=(), detail=""):
        return Evidence(kind, outcome, target, code, sources, detail)

    if response.get("error_code") in {"permission_denied", "hook_rejected"}:
        return evidence("denied")
    if result.get("timed_out") or code == 124:
        return evidence("timeout")
    if not response.get("ok") or code is None or not actual:
        return evidence("unknown")
    if kind == "inspection":
        return evidence("ignored")
    if response.get("output_truncated") or result.get("output_truncated"):
        return evidence("unknown", detail="truncated")
    out = "\n".join(str(result.get(k) or "") for k in ("stdout", "stderr"))
    lower = out.lower()
    if code and any(s in lower for s in _ENV_ERRORS):
        return evidence("environment_error")
    if (
        "modulenotfounderror" in lower
        or "error collecting" in lower
        or "importerror:" in lower
        or (code and "unittest.loader._failedtest" in lower)
    ):
        return evidence("collection_error")
    if not test:
        return evidence("passed" if code == 0 else "check_failed")
    if (code == 5 and runner == "pytest") or "--collect-only" in args or "--co" in args:
        return evidence("no_tests")
    if code != 0:
        if runner == "pytest" and code != 1:
            return evidence("unknown")
        if (re.search(r"\b[1-9]\d* failed\b|^FAILED\b|^FAIL: |^ERROR: test\w* \(|AssertionError", out, re.M)
                and "no tests ran" not in lower):
            case, location, detail = _failure(out, runner)
            return Evidence(kind, "test_failed", target, code, detail=detail, case=case, location=location)
        return evidence("unknown")
    if re.search(r"\b[1-9]\d* (failed|errors?)\b|^FAIL(?:ED)?[: (]|^ERROR: |AssertionError", out, re.M):
        return evidence("unknown")
    if runner == "pytest":
        if not re.search(r"\b[1-9]\d* passed\b", out):
            return evidence("no_tests" if re.search(r"no tests ran|\d+ (skipped|xfailed|deselected)", lower)
                            else "unknown")
    else:
        ran = re.search(r"^Ran (\d{1,9}) tests?\b", out, re.M)
        summary = re.search(r"^OK(?: \(([^)]*)\))?\s*$", out, re.M)
        if not ran or not summary:
            return evidence("unknown")
        skipped = sum(int(x) for x in re.findall(r"(?:skipped|expected failures)=(\d{1,9})", summary[1] or ""))
        if int(ran[1]) <= skipped:
            return evidence("no_tests")
    # A zero exit and a summary establish a command result, not provenance.
    sources = tuple(
        p.source_path for p in probes
        if cwd == "." and tuple(argv) == p.argv and (hashes or {}).get(p.test_path) == p.test_sha256
        and p.source_path in (hashes or {})
        and not any(a.startswith(("-k", "-m", "--deselect", "--ignore")) for a in args)
    )
    # A skipped/expected failure can run application code before skipping.
    # Without per-case attribution it cannot contribute a passing trace.
    if (traced and result.get("mode") == "docker" and result.get("workspace_mode") == "patch_only"
            and not re.search(r"\b(?:skipped|xfailed|xpassed|expected failures)\b", lower)):
        sources = tuple(sorted(set(sources).union(traced)))
    return evidence("passed", sources=sources)
