"""Provider-attempt instrumentation scoped to an Eval Agent Run."""

from contextlib import contextmanager
from contextvars import ContextVar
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


@contextmanager
def evaluation_attempt(provider: str, model: str):
    events = _events.get()
    if events is None:
        yield None
        return
    check_evaluation_stop()
    attempt = {"attempt_id": uuid4().hex, "provider": provider, "model": model}
    events("eval_model_attempt_started", attempt.copy())
    outcome: dict[str, Any] = {"status": "failed", "total_tokens": None}
    try:
        yield outcome
    except Exception as exc:
        usage = getattr(exc, "usage", None)
        if usage is not None:
            outcome["total_tokens"] = usage.total_tokens
        outcome["error_code"] = getattr(exc, "code", type(exc).__name__)
        raise
    else:
        outcome["status"] = "completed"
    finally:
        events("eval_model_attempt_finished", {**attempt, **outcome})
