from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
from typing import Any, Iterable

from ai_agent_platform.text_paging import read_text_page
from ai_agent_platform.integrations.tools import ToolExecutionContext, ToolRegistry


IGNORED_DIRECTORIES = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "target",
    "vendor",
    "venv",
}
IGNORED_DIRECTORY_PREFIXES = (".venv-", "venv-")
SENSITIVE_FILENAMES = {
    ".env",
    ".env.local",
    ".env.production",
    "credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
}
SENSITIVE_SUFFIXES = {".key", ".p12", ".pfx", ".pem"}
MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024


class RepositoryToolKit:
    """Read the server-selected execution workspace captured for this run."""

    def list_files(
        self,
        path: str = "",
        max_results: int = 100,
        max_depth: int | None = None,
        pattern: str | None = None,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        root = _workspace_root(context)
        base_path = _resolve_path(root, path or ".")
        if not base_path.is_dir():
            raise ValueError(f"path is not an existing directory: {path or '.'}")
        limit = max(1, max_results)
        base_rel = "." if base_path == root else _relative_to(base_path, root)
        normalized_pattern = str(pattern).strip() if pattern is not None else ""
        discovered: list[str] = []
        for candidate in _iter_files(
            base_path,
            max_depth=_validated_max_depth(max_depth),
        ):
            relative = _safe_relative_to(candidate, root)
            if relative is None:
                continue
            if normalized_pattern and not match_workspace_glob(
                relative,
                normalized_pattern,
                base_rel=base_rel,
                basename_when_no_slash=False,
            ):
                continue
            discovered.append(relative)
            if len(discovered) > limit:
                break
        files = discovered[:limit]
        return {
            "path": path or ".",
            "files": files,
            "count": len(files),
            "truncated": len(discovered) > limit,
        }

    def find_files(
        self,
        query: str,
        path: str = "",
        max_results: int = 40,
        max_depth: int | None = None,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        root = _workspace_root(context)
        base_path = _resolve_path(root, path or ".")
        if not base_path.is_dir():
            raise ValueError(f"path is not an existing directory: {path or '.'}")
        terms = [term.lower() for term in _query_terms(query)]
        if not terms:
            raise ValueError("query did not contain searchable terms")
        ranked: list[tuple[int, str]] = []
        for candidate in _iter_files(
            base_path,
            max_depth=_validated_max_depth(max_depth),
        ):
            relative = _relative_to(candidate, root)
            lowered = relative.lower()
            name = candidate.name.lower()
            if not any(term in lowered for term in terms):
                continue
            score = sum(3 if term in name else 1 for term in terms)
            ranked.append((-score, relative))
        matches = [item[1] for item in sorted(ranked)[: max(1, max_results)]]
        return {
            "query": query,
            "path": path or ".",
            "matches": matches,
            "count": len(matches),
            "truncated": len(ranked) > len(matches),
        }

    def read_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
        max_chars: int = 8000,
        context: ToolExecutionContext | None = None,
        *,
        char_offset: int | None = None,
    ) -> dict[str, Any]:
        root = _workspace_root(context)
        file_path = _resolve_path(root, path)
        _validate_readable_file(file_path, root)
        if start_line < 1:
            raise ValueError("start_line must be at least 1")
        if end_line is not None and end_line < start_line:
            raise ValueError("end_line must be greater than or equal to start_line")
        raw = file_path.read_bytes()
        text = _decode_text(raw, path)
        page = read_text_page(
            text, offset=start_line - 1,
            limit=None if end_line is None else end_line - start_line + 1,
            max_chars=max_chars, char_offset=char_offset,
        )
        return {
            "path": _relative_to(file_path, root),
            "content_hash": hashlib.sha256(raw).hexdigest(),
            **page,
        }

    def search_code(
        self,
        query: str,
        path: str = "",
        max_results: int = 20,
        context_lines: int = 0,
        max_depth: int | None = None,
        include: str | None = None,
        regex: bool = False,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        root = _workspace_root(context)
        base_path = _resolve_path(root, path or ".")
        if not base_path.exists():
            raise ValueError(f"path does not exist: {path or '.'}")
        include_str = str(include).strip() if include is not None else ""
        include_base_rel = (
            "."
            if base_path.is_file() or base_path == root
            else _relative_to(base_path, root)
        )
        compiled_re: re.Pattern[str] | None = None
        if regex:
            raw_query = str(query or "")
            if not raw_query.strip():
                raise ValueError("query must not be empty")
            case_sensitive = any(ch.isupper() for ch in raw_query)
            flags = 0 if case_sensitive else re.IGNORECASE
            try:
                compiled_re = re.compile(raw_query, flags)
                rg_pattern = raw_query
            except re.error:
                escaped = re.escape(raw_query)
                compiled_re = re.compile(escaped, flags)
                rg_pattern = escaped
            terms = [raw_query]
        else:
            terms = _query_terms(query)
            if not terms:
                raise ValueError("query did not contain searchable terms")
            case_sensitive = False
            rg_pattern = "|".join(re.escape(term) for term in terms)
        limit = max(1, max_results)
        internal_limit = limit + 1
        raw_matches = _search_with_rg(
            root=root,
            base_path=base_path,
            pattern=rg_pattern,
            max_results=internal_limit,
            context_lines=max(0, context_lines),
            max_depth=_validated_max_depth(max_depth),
            case_sensitive=case_sensitive,
            include=include_str,
            include_base_rel=include_base_rel,
        )
        engine = "rg"
        if raw_matches is None:
            raw_matches = _search_with_python(
                root=root,
                base_path=base_path,
                terms=terms,
                compiled_re=compiled_re,
                max_results=internal_limit,
                context_lines=max(0, context_lines),
                max_depth=_validated_max_depth(max_depth),
                include=include_str,
                include_base_rel=include_base_rel,
            )
            engine = "python"
        matches = raw_matches[:limit]
        return {
            "query": query,
            "path": path or ".",
            "terms": terms,
            "matches": matches,
            "count": len(matches),
            "truncated": len(raw_matches) > limit,
            "engine": engine,
        }


def register_repository_tools(registry: ToolRegistry) -> None:
    toolkit = RepositoryToolKit()
    shared = {
        "provider": "local",
        "permission_level": "read_only",
        "accepts_context": True,
    }
    registry.register(
        "repo.list_files",
        toolkit.list_files,
        description="List files under the current Run execution workspace.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_results": {"type": "integer"},
                "max_depth": {"type": "integer", "minimum": 0},
                "pattern": {"type": "string"},
            },
        },
        risk_summary="Lists paths inside the server-selected execution root.",
        max_output_chars=32000,
        **shared,
    )
    registry.register(
        "repo.find_files",
        toolkit.find_files,
        description="Find files by filename or relative path fragment.",
        input_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "path": {"type": "string"},
                "max_results": {"type": "integer"},
                "max_depth": {"type": "integer", "minimum": 0},
            },
        },
        risk_summary="Finds paths inside the captured workspace root.",
        **shared,
    )
    registry.register(
        "repo.read_file",
        toolkit.read_file,
        description="Read a UTF-8 line range from an execution-workspace file.",
        input_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer"},
                "char_offset": {"type": "integer", "minimum": 0,
                                "description": "Resume at this absolute Unicode character offset; the requested line count still applies."},
                "end_line": {"type": "integer"},
                "max_chars": {"type": "integer"},
            },
        },
        risk_summary="Reads a non-sensitive UTF-8 file inside the workspace.",
        max_output_chars=64000,
        **shared,
    )
    registry.register(
        "repo.search_code",
        toolkit.search_code,
        description="Search execution-workspace text using ripgrep with a Python fallback.",
        input_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "path": {"type": "string"},
                "max_results": {"type": "integer"},
                "context_lines": {"type": "integer"},
                "max_depth": {"type": "integer", "minimum": 0},
                "include": {"type": "string"},
                "regex": {"type": "boolean"},
            },
        },
        risk_summary="Searches non-sensitive text files inside the workspace.",
        max_output_chars=32000,
        **shared,
    )


def _workspace_root(context: ToolExecutionContext | None) -> Path:
    if context is None or not context.workspace_root:
        raise ValueError("workspace context is required")
    root = Path(context.execution_root or context.workspace_root).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError("workspace_unavailable: captured workspace root is inaccessible")
    return root


def _resolve_path(root: Path, path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        raise ValueError("workspace paths must be relative")
    resolved = (root / candidate).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"path escapes workspace root: {path}")
    return resolved


def _iter_files(
    base_path: Path,
    *,
    max_depth: int | None = None,
) -> Iterable[Path]:
    if base_path.is_file():
        if not base_path.is_symlink() and not _is_ignored(base_path):
            yield base_path
        return
    for current_root, directory_names, filenames in os.walk(base_path):
        current = Path(current_root)
        current_depth = len(current.relative_to(base_path).parts)
        directory_names[:] = (
            []
            if max_depth is not None and current_depth >= max_depth
            else sorted(
                name
                for name in directory_names
                if not _is_ignored_directory_name(name)
                and not (current / name).is_symlink()
            )
        )
        for filename in sorted(filenames):
            candidate = current / filename
            if not candidate.is_symlink() and not _is_ignored(candidate):
                yield candidate


def _validate_readable_file(path: Path, root: Path) -> None:
    if not path.exists() or not path.is_file():
        raise ValueError(f"file does not exist: {_relative_to(path, root)}")
    if _is_sensitive(path):
        raise ValueError(f"sensitive file is not readable: {_relative_to(path, root)}")
    if path.stat().st_size > MAX_TEXT_FILE_BYTES:
        raise ValueError(f"file exceeds {MAX_TEXT_FILE_BYTES} bytes")


def _decode_text(raw: bytes, path: str) -> str:
    if b"\x00" in raw[:8192]:
        raise ValueError(f"binary file is not readable: {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"file is not valid UTF-8 text: {path}") from exc


def _expand_braces(pattern: str, *, max_expansions: int = 64) -> list[str]:
    """Expand top-level ``{a,b,c}`` brace alternatives in glob patterns."""
    results: list[str] = [pattern]
    while len(results) < max_expansions:
        next_results: list[str] = []
        expanded_any = False
        for item in results:
            span = _find_expandable_brace_span(item)
            if span is None:
                next_results.append(item)
                continue
            start, end, options = span
            prefix = item[:start]
            suffix = item[end + 1 :]
            expanded_any = True
            for option in options:
                next_results.append(f"{prefix}{option}{suffix}")
                if len(next_results) >= max_expansions:
                    break
            if len(next_results) >= max_expansions:
                break
        results = next_results[:max_expansions]
        if not expanded_any:
            break
    return results


def _find_expandable_brace_span(text: str) -> tuple[int, int, list[str]] | None:
    """Locate the first innermost ``{a,b}`` brace group outside ``[...]``."""
    in_class = False
    stack: list[int] = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            continue
        if ch == "{":
            stack.append(i)
        elif ch == "}" and stack:
            start = stack.pop()
            body = text[start + 1 : i]
            if "," in body and "{" not in body and "}" not in body:
                return start, i, body.split(",")
        i += 1
    return None


@lru_cache(maxsize=512)
def _compile_glob_branch(pat: str) -> tuple[re.Pattern[str], bool, bool]:
    normalized = pat.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = re.sub(r"/{2,}", "/", normalized)
    has_slash = "/" in normalized
    starts_with_star = normalized.startswith("*")

    out: list[str] = ["^"]
    i = 0
    length = len(normalized)
    while i < length:
        if normalized.startswith("**/", i) and (i == 0 or normalized[i - 1] == "/"):
            out.append("(?:.+/)?")
            i += 3
            continue
        if normalized.startswith("/**", i) and i + 3 == length:
            out.append("(?:/.*)?")
            i += 3
            continue
        if normalized.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        ch = normalized[i]
        if ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < length and normalized[j] in ("!", "^"):
                j += 1
            if j < length and normalized[j] == "]":
                j += 1
            while j < length and normalized[j] != "]":
                j += 1
            if j >= length:
                out.append(re.escape("["))
                i += 1
            else:
                stuff = normalized[i + 1 : j].replace("\\", "\\\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                elif stuff.startswith("^"):
                    stuff = "\\" + stuff
                out.append(f"[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out)), has_slash, starts_with_star


def match_workspace_glob(
    rel_path: str,
    pattern: str,
    *,
    base_rel: str = ".",
    basename_when_no_slash: bool = False,
) -> bool:
    """Match a workspace-relative POSIX path against a globstar/brace pattern."""
    rel = str(rel_path or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    if not rel:
        return False

    base = posixpath.normpath(str(base_rel or ".").replace("\\", "/"))
    base = base.strip("/")
    if base and base != "." and rel.startswith(base + "/"):
        rel_to_base = rel[len(base) + 1 :]
    else:
        rel_to_base = rel
    basename = posixpath.basename(rel_to_base)

    for branch in _expand_braces(str(pattern or "*")):
        compiled, has_slash, starts_with_star = _compile_glob_branch(branch)
        if compiled.match(rel_to_base) or compiled.match(rel):
            return True
        if not has_slash and (basename_when_no_slash or starts_with_star):
            if compiled.match(basename):
                return True
    return False


def _search_with_rg(
    *,
    root: Path,
    base_path: Path,
    pattern: str,
    max_results: int,
    context_lines: int,
    max_depth: int | None,
    case_sensitive: bool = False,
    include: str = "",
    include_base_rel: str = ".",
) -> list[dict[str, Any]] | None:
    executable = shutil.which("rg")
    if executable is None:
        return None
    command = [
        executable,
        "--json",
        "--case-sensitive" if case_sensitive else "--ignore-case",
        "--line-number",
        "--max-filesize",
        str(MAX_TEXT_FILE_BYTES),
    ]
    if include:
        for branch in _expand_braces(include):
            glob = posixpath.normpath(branch.replace("\\", "/"))
            command.extend(["--glob", f"**/{glob}"])
    # rg gives the last matching rule precedence. Exclusions must win.
    command.extend(["--glob", "!.env", "--glob", "!*.pem", "--glob", "!*.key"])
    for directory in sorted(IGNORED_DIRECTORIES):
        command.extend(["--glob", f"!**/{directory}/**"])
    for prefix in IGNORED_DIRECTORY_PREFIXES:
        command.extend(["--glob", f"!**/{prefix}*/**"])
    if max_depth is not None:
        command.extend(["--max-depth", str(max_depth)])
    command.extend(["-e", pattern, str(base_path)])
    result = subprocess.run(
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in {0, 1}:
        return None
    matches: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        data = event["data"]
        file_path = Path(data["path"]["text"]).resolve()
        if _is_sensitive(file_path) or _is_ignored(file_path.relative_to(root)):
            continue
        rel_path = _relative_to(file_path, root)
        if include and not match_workspace_glob(
            rel_path,
            include,
            base_rel=include_base_rel,
            basename_when_no_slash=True,
        ):
            continue
        line_number = int(data["line_number"])
        text = data["lines"]["text"].rstrip("\r\n")
        matches.append(
            {
                "path": rel_path,
                "line": line_number,
                "text": text,
                "start_line": max(1, line_number - context_lines),
                "end_line": line_number + context_lines,
            }
        )
        if len(matches) >= max_results:
            break
    return matches


def _search_with_python(
    *,
    root: Path,
    base_path: Path,
    terms: list[str],
    compiled_re: re.Pattern[str] | None,
    max_results: int,
    context_lines: int,
    max_depth: int | None,
    include: str = "",
    include_base_rel: str = ".",
) -> list[dict[str, Any]]:
    lowered_terms = [term.lower() for term in terms]
    matches: list[dict[str, Any]] = []
    for candidate in _iter_files(base_path, max_depth=max_depth):
        if _is_sensitive(candidate) or candidate.stat().st_size > MAX_TEXT_FILE_BYTES:
            continue
        rel_path = _relative_to(candidate.resolve(), root)
        if include and not match_workspace_glob(
            rel_path,
            include,
            base_rel=include_base_rel,
            basename_when_no_slash=True,
        ):
            continue
        try:
            lines = _decode_text(candidate.read_bytes(), str(candidate)).splitlines()
        except ValueError:
            continue
        for index, line in enumerate(lines):
            if compiled_re is not None:
                if compiled_re.search(line) is None:
                    continue
            elif not any(term in line.lower() for term in lowered_terms):
                continue
            matches.append(
                {
                    "path": rel_path,
                    "line": index + 1,
                    "text": line,
                    "start_line": max(1, index + 1 - context_lines),
                    "end_line": min(len(lines), index + 1 + context_lines),
                }
            )
            if len(matches) >= max_results:
                return matches
    return matches


def _query_terms(query: str) -> list[str]:
    terms = re.findall(r"[A-Za-z_][A-Za-z0-9_./-]{1,}|[\u4e00-\u9fff]{2,}", query)
    cleaned: list[str] = []
    seen: set[str] = set()
    for term in terms:
        normalized = term.strip("`'\".,:;()[]{}").lower()
        if not normalized or normalized in seen:
            continue
        if normalized in {"def", "class", "return", "the", "this", "that"}:
            continue
        seen.add(normalized)
        cleaned.append(term.strip("`'\".,:;()[]{}"))
    return cleaned[:8]


def _validated_max_depth(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("max_depth must be a non-negative integer")
    return value


def _is_ignored(path: Path) -> bool:
    return any(_is_ignored_directory_name(part) for part in path.parts)


def _is_ignored_directory_name(name: str) -> bool:
    return name in IGNORED_DIRECTORIES or name.startswith(
        IGNORED_DIRECTORY_PREFIXES
    )


def _is_sensitive(path: Path) -> bool:
    lowered = path.name.lower()
    safe_env_examples = {".env.example", ".env.sample", ".env.template"}
    return (
        lowered in SENSITIVE_FILENAMES
        or path.suffix.lower() in SENSITIVE_SUFFIXES
        or (
            lowered.startswith(".env.")
            and lowered not in safe_env_examples
        )
    )


def _relative_to(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root).as_posix()


def _safe_relative_to(path: Path, root: Path) -> str | None:
    try:
        resolved = path.resolve()
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None
