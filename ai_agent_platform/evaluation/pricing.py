"""Versioned token price tables and honest evaluation cost estimation.

Cost estimation is deliberately strict:
- Fake provider runs are explicitly charged $0.00 (``fake_provider_no_charge``).
- Imported invoices take precedence (``billing_actual``).
- Versioned price tables estimate cost from granular token counts
  (input, cached input, output, thoughts) with an explicit
  ``price_table_version`` and ``price_table_hash``.
- Unknown provider/model entries or missing token breakdowns keep exact
  ``agent_usd`` as ``None`` rather than inventing zero or guessing splits.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from ai_agent_platform.evaluation.artifacts import content_hash


DEFAULT_PRICE_TABLE_PATH = Path(__file__).with_name("price_table.json")


@dataclass(frozen=True)
class ModelPrice:
    provider: str
    model: str
    input_per_million_usd: float
    output_per_million_usd: float
    cached_input_per_million_usd: float | None = None
    thoughts_per_million_usd: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "input_per_million_usd": self.input_per_million_usd,
            "cached_input_per_million_usd": self.cached_input_per_million_usd,
            "output_per_million_usd": self.output_per_million_usd,
            "thoughts_per_million_usd": self.thoughts_per_million_usd,
        }


@dataclass(frozen=True)
class PriceTable:
    version: str
    currency: str
    effective_date: str
    notes: str
    entries: Mapping[tuple[str, str], ModelPrice]
    table_hash: str

    def lookup(self, provider: str, model: str) -> ModelPrice | None:
        normalized_provider = str(provider or "").strip().lower()
        normalized_model = str(model or "").strip()
        if not normalized_provider:
            return None
        exact = self.entries.get((normalized_provider, normalized_model))
        if exact is not None:
            return exact
        # Only explicit wildcards (such as fake/*) are allowed; unknown real
        # models stay unpriced so we never silently invent costs.
        return self.entries.get((normalized_provider, "*"))

    def as_dict(self) -> dict[str, Any]:
        grouped: dict[str, dict[str, dict[str, Any]]] = {}
        for (provider, model), price in sorted(self.entries.items()):
            grouped.setdefault(provider, {})[model] = {
                "input_per_million_usd": price.input_per_million_usd,
                "cached_input_per_million_usd": price.cached_input_per_million_usd,
                "output_per_million_usd": price.output_per_million_usd,
                "thoughts_per_million_usd": price.thoughts_per_million_usd,
            }
        return {
            "price_table_version": self.version,
            "price_table_hash": self.table_hash,
            "currency": self.currency,
            "effective_date": self.effective_date,
            "notes": self.notes,
            "model_count": len(self.entries),
            "models": grouped,
        }


def _validate_rate(value: Any, *, field: str, allow_none: bool = False) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"price table entry missing required rate: {field}")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"price table rate must be numeric: {field}")
    rate = float(value)
    if not math.isfinite(rate) or rate < 0:
        raise ValueError(f"price table rate must be finite and non-negative: {field}")
    return rate


def load_price_table(path: Path | str = DEFAULT_PRICE_TABLE_PATH) -> PriceTable:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_price_table(raw)


def parse_price_table(payload: Mapping[str, Any]) -> PriceTable:
    version = str(payload.get("price_table_version") or "").strip()
    if not version:
        raise ValueError("price table requires a non-empty price_table_version")
    currency = str(payload.get("currency") or "USD").strip().upper()
    if currency != "USD":
        raise ValueError(f"unsupported price table currency: {currency}")
    effective_date = str(payload.get("effective_date") or "").strip()
    notes = str(payload.get("notes") or "").strip()
    models_raw = payload.get("models")
    if not isinstance(models_raw, Mapping) or not models_raw:
        raise ValueError("price table requires a non-empty models mapping")

    entries: dict[tuple[str, str], ModelPrice] = {}
    for provider_key, provider_models in models_raw.items():
        provider = str(provider_key or "").strip().lower()
        if not provider or not isinstance(provider_models, Mapping):
            raise ValueError(f"invalid provider section in price table: {provider_key!r}")
        for model_key, rates in provider_models.items():
            model = str(model_key or "").strip()
            if not model or not isinstance(rates, Mapping):
                raise ValueError(f"invalid model section in price table: {provider}/{model_key!r}")
            input_rate = _validate_rate(rates.get("input_per_million_usd"), field="input_per_million_usd")
            output_rate = _validate_rate(rates.get("output_per_million_usd"), field="output_per_million_usd")
            cached_rate = _validate_rate(
                rates.get("cached_input_per_million_usd"),
                field="cached_input_per_million_usd",
                allow_none=True,
            )
            thoughts_rate = _validate_rate(
                rates.get("thoughts_per_million_usd"),
                field="thoughts_per_million_usd",
                allow_none=True,
            )
            entries[(provider, model)] = ModelPrice(
                provider=provider,
                model=model,
                input_per_million_usd=input_rate if input_rate is not None else 0.0,
                cached_input_per_million_usd=cached_rate,
                output_per_million_usd=output_rate if output_rate is not None else 0.0,
                thoughts_per_million_usd=thoughts_rate,
            )
    canonical = {
        "price_table_version": version,
        "currency": currency,
        "effective_date": effective_date,
        "models": {
            f"{provider}/{model}": price.as_dict()
            for (provider, model), price in sorted(entries.items())
        },
    }
    return PriceTable(
        version=version,
        currency=currency,
        effective_date=effective_date,
        notes=notes,
        entries=entries,
        table_hash=content_hash(canonical),
    )


def estimate_attempt_cost(
    attempt: Mapping[str, Any],
    price_table: PriceTable | None,
) -> dict[str, Any]:
    """Estimate one model attempt's USD cost from granular tokens."""
    provider = str(attempt.get("reported_provider") or attempt.get("provider") or "").strip().lower()
    model = str(attempt.get("reported_model") or attempt.get("model") or "").strip()
    status = str(attempt.get("status") or "")
    if status == "in_flight":
        return {
            "attempt_id": str(attempt.get("attempt_id") or ""),
            "provider": provider,
            "model": model,
            "status": "in_flight",
            "basis": "unmeasured",
            "reason": "attempt_in_flight",
            "cost_usd": None,
            "input_usd": None,
            "cached_input_usd": None,
            "output_usd": None,
            "thoughts_usd": None,
        }
    if provider == "fake":
        return {
            "attempt_id": str(attempt.get("attempt_id") or ""),
            "provider": provider,
            "model": model,
            "status": "priced",
            "basis": "fake_provider_no_charge",
            "reason": "",
            "cost_usd": 0.0,
            "input_usd": 0.0,
            "cached_input_usd": 0.0,
            "output_usd": 0.0,
            "thoughts_usd": 0.0,
        }
    if price_table is None:
        return {
            "attempt_id": str(attempt.get("attempt_id") or ""),
            "provider": provider,
            "model": model,
            "status": "unpriced",
            "basis": "unmeasured",
            "reason": "no_price_table",
            "cost_usd": None,
            "input_usd": None,
            "cached_input_usd": None,
            "output_usd": None,
            "thoughts_usd": None,
        }
    price = price_table.lookup(provider, model)
    if price is None:
        return {
            "attempt_id": str(attempt.get("attempt_id") or ""),
            "provider": provider,
            "model": model,
            "status": "unpriced",
            "basis": "unmeasured",
            "reason": "model_not_in_price_table",
            "cost_usd": None,
            "input_usd": None,
            "cached_input_usd": None,
            "output_usd": None,
            "thoughts_usd": None,
        }

    input_tokens = attempt.get("input_tokens")
    output_tokens = attempt.get("output_tokens")
    if input_tokens is None or output_tokens is None:
        return {
            "attempt_id": str(attempt.get("attempt_id") or ""),
            "provider": provider,
            "model": model,
            "status": "unmeasured",
            "basis": "unmeasured",
            "reason": "missing_token_breakdown",
            "cost_usd": None,
            "input_usd": None,
            "cached_input_usd": None,
            "output_usd": None,
            "thoughts_usd": None,
        }

    total_input = max(0, int(input_tokens))
    total_output = max(0, int(output_tokens))
    raw_cached = attempt.get("cached_input_tokens")
    raw_uncached = attempt.get("uncached_input_tokens")
    thoughts_tokens = max(0, int(attempt.get("thoughts_tokens") or 0))

    if raw_cached is not None and int(raw_cached) > 0:
        cached_tokens = min(total_input, max(0, int(raw_cached)))
        if raw_uncached is not None and int(raw_uncached) >= 0:
            uncached_tokens = int(raw_uncached)
        else:
            uncached_tokens = max(0, total_input - cached_tokens)
    else:
        cached_tokens = 0
        uncached_tokens = total_input

    cached_rate = (
        price.cached_input_per_million_usd
        if price.cached_input_per_million_usd is not None
        else price.input_per_million_usd
    )
    thoughts_rate = (
        price.thoughts_per_million_usd
        if price.thoughts_per_million_usd is not None
        else price.output_per_million_usd
    )

    input_usd = round(uncached_tokens * price.input_per_million_usd / 1_000_000.0, 8)
    cached_input_usd = round(cached_tokens * cached_rate / 1_000_000.0, 8)
    output_usd = round(total_output * price.output_per_million_usd / 1_000_000.0, 8)
    thoughts_usd = round(thoughts_tokens * thoughts_rate / 1_000_000.0, 8)
    total_usd = round(input_usd + cached_input_usd + output_usd + thoughts_usd, 8)
    return {
        "attempt_id": str(attempt.get("attempt_id") or ""),
        "provider": provider,
        "model": model,
        "status": "priced",
        "basis": "estimated_from_price_table",
        "reason": "",
        "cost_usd": total_usd,
        "input_usd": input_usd,
        "cached_input_usd": cached_input_usd,
        "output_usd": output_usd,
        "thoughts_usd": thoughts_usd,
    }


def compute_trial_cost(
    attempts: Sequence[Mapping[str, Any]],
    *,
    price_table: PriceTable | None = None,
    billing_override_usd: float | None = None,
    judge_cost_usd: float | None = 0.0,
    environment_cost_usd: float | None = None,
) -> dict[str, Any]:
    """Aggregate trial-level cost across all model attempts (including failures)."""
    if billing_override_usd is not None:
        agent_usd = round(float(billing_override_usd), 8)
        total_usd = (
            round(agent_usd + judge_cost_usd + environment_cost_usd, 8)
            if judge_cost_usd is not None and environment_cost_usd is not None
            else None
        )
        return {
            "currency": "USD",
            "agent_usd": agent_usd,
            "known_estimated_agent_usd": agent_usd,
            "judge_usd": judge_cost_usd,
            "environment_usd": environment_cost_usd,
            "total_usd": total_usd,
            "basis": "billing_actual",
            "price_table_version": price_table.version if price_table else None,
            "price_table_hash": price_table.table_hash if price_table else None,
            "priced_attempts": len(attempts),
            "unpriced_attempts": 0,
            "unknown_usage_attempts": 0,
            "in_flight_attempts": 0,
            "breakdown_usd": None,
            "reason": "" if total_usd is not None else "environment_or_judge_cost_unmeasured",
        }

    estimates = [estimate_attempt_cost(item, price_table) for item in attempts]
    priced = [item for item in estimates if item["status"] == "priced"]
    unpriced = [item for item in estimates if item["status"] == "unpriced"]
    unknown_usage = [item for item in estimates if item["status"] == "unmeasured"]
    in_flight = [item for item in estimates if item["status"] == "in_flight"]

    known_agent = round(sum(float(item["cost_usd"] or 0.0) for item in priced), 8) if priced else 0.0
    complete = bool(estimates) and not unpriced and not unknown_usage and not in_flight
    agent_usd = known_agent if complete else None

    if complete and all(item["basis"] == "fake_provider_no_charge" for item in priced):
        basis = "fake_provider_no_charge"
        reason = "" if environment_cost_usd is not None and judge_cost_usd is not None else "environment_cost_unmeasured"
    elif complete:
        basis = "estimated_from_price_table"
        reason = "" if environment_cost_usd is not None and judge_cost_usd is not None else "environment_cost_unmeasured"
    elif priced:
        basis = "partial_estimate"
        reason = _missing_reason(unpriced, unknown_usage, in_flight)
    else:
        basis = "unmeasured"
        reason = _missing_reason(unpriced, unknown_usage, in_flight) if estimates else "no_model_attempts"

    breakdown = (
        {
            "input_usd": round(sum(float(item["input_usd"] or 0.0) for item in priced), 8),
            "cached_input_usd": round(sum(float(item["cached_input_usd"] or 0.0) for item in priced), 8),
            "output_usd": round(sum(float(item["output_usd"] or 0.0) for item in priced), 8),
            "thoughts_usd": round(sum(float(item["thoughts_usd"] or 0.0) for item in priced), 8),
        }
        if priced
        else None
    )
    total_usd = (
        round(agent_usd + judge_cost_usd + environment_cost_usd, 8)
        if agent_usd is not None and judge_cost_usd is not None and environment_cost_usd is not None
        else None
    )
    return {
        "currency": "USD",
        "agent_usd": agent_usd,
        "known_estimated_agent_usd": known_agent if priced else None,
        "judge_usd": judge_cost_usd,
        "environment_usd": environment_cost_usd,
        "total_usd": total_usd,
        "basis": basis,
        "price_table_version": price_table.version if price_table else None,
        "price_table_hash": price_table.table_hash if price_table else None,
        "priced_attempts": len(priced),
        "unpriced_attempts": len(unpriced),
        "unknown_usage_attempts": len(unknown_usage),
        "in_flight_attempts": len(in_flight),
        "breakdown_usd": breakdown,
        "reason": reason,
    }


def _missing_reason(
    unpriced: Sequence[Mapping[str, Any]],
    unknown_usage: Sequence[Mapping[str, Any]],
    in_flight: Sequence[Mapping[str, Any]],
) -> str:
    reasons: list[str] = []
    if in_flight:
        reasons.append("attempt_in_flight")
    if unpriced:
        first = str(unpriced[0].get("reason") or "unpriced_model")
        if first not in reasons:
            reasons.append(first)
    if unknown_usage:
        reasons.append("missing_token_breakdown")
    return "; ".join(reasons) or "unmeasured"


def load_billing_overrides(path: Path | str) -> dict[str, float]:
    """Load optional external billing overrides keyed by instance_id or trial_id."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("billing overrides must be a JSON object mapping id -> USD")
    overrides: dict[str, float] = {}
    for key, value in raw.items():
        if isinstance(value, Mapping):
            amount = value.get("agent_usd", value.get("cost_usd"))
        else:
            amount = value
        validated = _validate_rate(amount, field=str(key))
        assert validated is not None
        overrides[str(key)] = validated
    return overrides
