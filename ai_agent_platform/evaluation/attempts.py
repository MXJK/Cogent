"""Provider-attempt instrumentation scoped to an Eval Agent Run."""

from contextlib import contextmanager
from contextvars import ContextVar
import time
from typing import Any, Callable
from uuid import uuid4


EvaluationEvents = Callable[[str, dict[str, Any]], None]
_events: ContextVar[EvaluationEvents | None] = ContextVar("evaluation_model_events", default=None)
_check: ContextVar[Callable[[], None] | None] = ContextVar("evaluation_model_check", default=None)


@contextmanager
def evaluation_model_scope(events: EvaluationEvents, check: Callable[[], None]):
    event_token = _events.set(events)
    check_token = _check.set(check)
    try:
        yield
    finally:
        _events.reset(event_token)
        _check.reset(check_token)


def evaluation_active() -> bool:
    return _events.get() is not None


def check_evaluation_stop() -> None:
    check = _check.get()
    if check is not None:
        check()


class EvaluationStopped(RuntimeError):
    pass


def populate_attempt_usage(outcome: dict[str, Any], usage: Any) -> None:
    """Copy granular token usage fields onto an attempt record without inventing values."""
    if usage is None:
        return
    total = getattr(usage, "total_tokens", None)
    input_tokens = getattr(usage, "input_tokens", None)
    output_tokens = getattr(usage, "output_tokens", None)
    thoughts_tokens = getattr(usage, "thoughts_tokens", None)
    cached_input = getattr(usage, "cached_input_tokens", None)
    uncached_input = getattr(usage, "uncached_input_tokens", None)
    outcome["total_tokens"] = int(total) if total is not None else None
    outcome["input_tokens"] = int(input_tokens) if input_tokens is not None else None
    outcome["output_tokens"] = int(output_tokens) if output_tokens is not None else None
    outcome["thoughts_tokens"] = int(thoughts_tokens) if thoughts_tokens is not None else None
    outcome["cached_input_tokens"] = int(cached_input) if cached_input is not None else None
    outcome["uncached_input_tokens"] = int(uncached_input) if uncached_input is not None else None


@contextmanager
def evaluation_attempt(provider: str, model: str):
    events = _events.get()
    if events is None:
        yield None
        return
    check_evaluation_stop()
    started = time.perf_counter()
    attempt = {"attempt_id": uuid4().hex, "provider": provider, "model": model}
    events("eval_model_attempt_started", attempt.copy())
    outcome: dict[str, Any] = {
        "status": "failed",
        "total_tokens": None,
        "input_tokens": None,
        "output_tokens": None,
        "thoughts_tokens": None,
        "cached_input_tokens": None,
        "uncached_input_tokens": None,
        "ttft_ms": None,
        "latency_ms": None,
    }
    try:
        yield outcome
    except Exception as exc:
        usage = getattr(exc, "usage", None)
        if usage is not None:
            populate_attempt_usage(outcome, usage)
        outcome["error_code"] = getattr(exc, "code", type(exc).__name__)
        raise
    else:
        outcome["status"] = "completed"
    finally:
        outcome["latency_ms"] = round((time.perf_counter() - started) * 1000, 3)
        events("eval_model_attempt_finished", {**attempt, **outcome})
