"""Display-only derived desk values. Never invent a number or mix stale inputs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    eia_price_tag,
    ercot_lmp_tag,
    format_period_date,
    utc_now,
)
from spire_reactor.tags.staleness import (
    FeedState,
    evaluate_sample,
    evaluate_source,
    is_live,
    normalize_state,
)
from spire_reactor.tags.store import TagSample, get_store

HOUSTON_ENTITY = "HB_HOUSTON"
NORTH_ENTITY = "HB_NORTH"


def houston_lmp_tag() -> str:
    return ercot_lmp_tag(HOUSTON_ENTITY)


def north_lmp_tag() -> str:
    return ercot_lmp_tag(NORTH_ENTITY)


def _utc_or_now(now: datetime | None) -> datetime:
    if now is None:
        return utc_now()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def gas_period_label(moment: datetime | None) -> str:
    """Short visible EIA period for the heat-rate label (month, day, year)."""
    if moment is None:
        return "no period"
    # Use the UTC calendar date of the EIA period, not a zoned clock time.
    iso = format_period_date(moment)
    year, month, day = iso.split("-")
    months = (
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    )
    return f"{months[int(month) - 1]} {int(day)}, {year}"


def _sample(store: Any, tag: str, *, quality: str = QUALITY_GOOD) -> TagSample | None:
    sample = store.latest(tag, quality=quality)
    if sample is None or sample.value is None:
        return None
    return sample


def latest_eia_gas(
    store: Any,
    *,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> TagSample | None:
    """Newest stored EIA period. The history series wins over an older clock timestamp."""
    tag = eia_price_tag()
    sample = _sample(store, tag, quality=quality)
    end = _utc_or_now(now)
    points = store.series(tag, end - timedelta(days=120), end, quality=quality)
    if not points:
        return sample
    newest = max(points, key=lambda row: (format_period_date(row.ts_utc), row.ts_utc))
    if sample is None:
        return newest
    if format_period_date(newest.ts_utc) >= format_period_date(sample.ts_utc):
        return newest
    return sample


def _input_state(
    source: str,
    sample: TagSample | None,
    source_state: FeedState,
    *,
    quality: str,
    now: datetime,
) -> FeedState:
    if quality != QUALITY_GOOD:
        return FeedState.SYNTHETIC
    if source_state != FeedState.OK:
        return source_state
    if sample is None or sample.value is None:
        return FeedState.UNAVAILABLE
    return evaluate_sample(source, sample.ts_utc, now=now)


def _describe_input_problem(
    name: str,
    state: FeedState,
    *,
    detail: str | None = None,
) -> str:
    if detail and state in {FeedState.STALE, FeedState.RETAINED}:
        return f"{name} {state.value} ({detail})"
    return f"{name} {state.value}"


def implied_heat_rate(
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Houston LMP (USD/MWh) / the newest live Henry Hub period (USD/MMBtu) → MMBtu/MWh."""
    store = store or get_store()
    moment = _utc_or_now(now)
    ercot_eval = evaluate_source("ercot", store=store, now=moment)
    eia_eval = evaluate_source("eia", store=store, now=moment)
    ercot_source_state = normalize_state(ercot_eval.get("state"))
    eia_source_state = normalize_state(eia_eval.get("state"))

    houston = _sample(store, houston_lmp_tag(), quality=quality)
    henry = latest_eia_gas(store, quality=quality, now=moment)
    gas_date = gas_period_label(henry.ts_utc if henry else None)
    label = f"Houston LMP ÷ Henry Hub (EIA, {gas_date})"

    houston_state = _input_state("ercot", houston, ercot_source_state, quality=quality, now=moment)
    henry_state = _input_state("eia", henry, eia_source_state, quality=quality, now=moment)
    states = {"ercot": houston_state.value, "eia": henry_state.value}

    missing: list[str] = []
    stale: list[str] = []
    reasons: list[str] = []
    if not is_live(houston_state):
        if houston is None or houston_state in {FeedState.UNAVAILABLE, FeedState.NOT_CONNECTED}:
            missing.append("Houston LMP")
        else:
            stale.append("Houston LMP")
        reasons.append(_describe_input_problem("Houston LMP", houston_state))
    if not is_live(henry_state):
        if henry is None or henry_state in {FeedState.UNAVAILABLE, FeedState.NOT_CONNECTED}:
            missing.append("Henry Hub")
        else:
            stale.append("Henry Hub")
        detail = gas_date if henry is not None else None
        reasons.append(_describe_input_problem("Henry Hub", henry_state, detail=detail))

    if missing or stale:
        return {
            "ok": False,
            "value": None,
            "unit": "MMBtu/MWh",
            "label": label,
            "gas_date": gas_date,
            "houston": houston,
            "henry": henry,
            "missing": missing,
            "stale": stale,
            "states": states,
            "reason": ", ".join(reasons),
        }

    assert houston is not None and henry is not None
    henry_value = float(henry.value)
    if henry_value == 0:
        return {
            "ok": False,
            "value": None,
            "unit": "MMBtu/MWh",
            "label": label,
            "gas_date": gas_date,
            "houston": houston,
            "henry": henry,
            "missing": ["Henry Hub is zero"],
            "stale": [],
            "states": states,
            "reason": "Henry Hub is zero",
        }
    return {
        "ok": True,
        "value": float(houston.value) / henry_value,
        "unit": "MMBtu/MWh",
        "label": label,
        "gas_date": gas_date,
        "houston": houston,
        "henry": henry,
        "missing": [],
        "stale": [],
        "states": states,
        "reason": "",
    }


def houston_north_spread(
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> dict[str, Any]:
    """HB_HOUSTON minus HB_NORTH, USD/MWh. Requires both hubs to be live."""
    store = store or get_store()
    moment = _utc_or_now(now)
    ercot_eval = evaluate_source("ercot", store=store, now=moment)
    ercot_source_state = normalize_state(ercot_eval.get("state"))

    houston = _sample(store, houston_lmp_tag(), quality=quality)
    north = _sample(store, north_lmp_tag(), quality=quality)
    houston_state = _input_state("ercot", houston, ercot_source_state, quality=quality, now=moment)
    north_state = _input_state("ercot", north, ercot_source_state, quality=quality, now=moment)
    states = {
        "ercot": ercot_source_state.value,
        "houston": houston_state.value,
        "north": north_state.value,
    }
    label = "Houston–North hub spread"

    missing: list[str] = []
    stale: list[str] = []
    reasons: list[str] = []
    if not is_live(houston_state):
        if houston is None or houston_state in {FeedState.UNAVAILABLE, FeedState.NOT_CONNECTED}:
            missing.append("Houston LMP")
        else:
            stale.append("Houston LMP")
        reasons.append(_describe_input_problem("Houston LMP", houston_state))
    if not is_live(north_state):
        if north is None or north_state in {FeedState.UNAVAILABLE, FeedState.NOT_CONNECTED}:
            missing.append("North LMP")
        else:
            stale.append("North LMP")
        reasons.append(_describe_input_problem("North LMP", north_state))

    if missing or stale:
        return {
            "ok": False,
            "value": None,
            "unit": "USD/MWh",
            "label": label,
            "houston": houston,
            "north": north,
            "missing": missing,
            "stale": stale,
            "states": states,
            "reason": ", ".join(reasons),
        }

    assert houston is not None and north is not None
    return {
        "ok": True,
        "value": float(houston.value) - float(north.value),
        "unit": "USD/MWh",
        "label": label,
        "houston": houston,
        "north": north,
        "missing": [],
        "stale": [],
        "states": states,
        "reason": "",
    }


def _value_at(store: Any, tag: str, at: datetime, *, quality: str = QUALITY_GOOD) -> TagSample | None:
    sample = store.latest_at(tag, at, quality=quality)
    if sample is None or sample.value is None:
        return None
    return sample


def implied_heat_rate_at(
    at: datetime,
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
) -> float | None:
    if quality != QUALITY_GOOD:
        return None
    store = store or get_store()
    moment = _utc_or_now(at)
    houston = _value_at(store, houston_lmp_tag(), moment, quality=quality)
    henry = _value_at(store, eia_price_tag(), moment, quality=quality)
    if houston is None or henry is None or float(henry.value) == 0:
        return None
    if evaluate_sample("ercot", houston.ts_utc, now=moment) != FeedState.OK:
        return None
    if evaluate_sample("eia", henry.ts_utc, now=moment) != FeedState.OK:
        return None
    return float(houston.value) / float(henry.value)


def houston_north_spread_at(
    at: datetime,
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
) -> float | None:
    if quality != QUALITY_GOOD:
        return None
    store = store or get_store()
    moment = _utc_or_now(at)
    houston = _value_at(store, houston_lmp_tag(), moment, quality=quality)
    north = _value_at(store, north_lmp_tag(), moment, quality=quality)
    if houston is None or north is None:
        return None
    if evaluate_sample("ercot", houston.ts_utc, now=moment) != FeedState.OK:
        return None
    if evaluate_sample("ercot", north.ts_utc, now=moment) != FeedState.OK:
        return None
    return float(houston.value) - float(north.value)

