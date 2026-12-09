"""Display-only derived desk values. Never invent a number when an input is missing."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    eia_price_tag,
    ercot_lmp_tag,
    format_period_date,
    utc_now,
)
from spire_reactor.tags.staleness import (
    FEED_OK,
    reading_state,
    resolve_feed_state,
    sample_is_current,
)
from spire_reactor.tags.store import TagSample, get_store

HOUSTON_ENTITY = "HB_HOUSTON"
NORTH_ENTITY = "HB_NORTH"


def houston_lmp_tag() -> str:
    return ercot_lmp_tag(HOUSTON_ENTITY)


def north_lmp_tag() -> str:
    return ercot_lmp_tag(NORTH_ENTITY)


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
    end = now or utc_now()
    points = store.series(tag, end - timedelta(days=120), end, quality=quality)
    if not points:
        return sample
    newest = max(points, key=lambda row: (format_period_date(row.ts_utc), row.ts_utc))
    if sample is None:
        return newest
    if format_period_date(newest.ts_utc) >= format_period_date(sample.ts_utc):
        return newest
    return sample


def _blocked(name: str, source: str, sample: TagSample | None, store: Any, now: datetime | None) -> str | None:
    """Name and state when this input must not contribute a number. None when it is ok."""
    state = reading_state(source, None if sample is None else sample.ts_utc, store=store, now=now)
    if state == FEED_OK:
        return None
    return f"{name} {state}"


def implied_heat_rate(
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Houston LMP (USD/MWh) / the newest Henry Hub period (USD/MMBtu) → MMBtu/MWh."""
    store = store or get_store()
    houston = _sample(store, houston_lmp_tag(), quality=quality)
    henry = latest_eia_gas(store, quality=quality, now=now)
    gas_date = gas_period_label(henry.ts_utc if henry else None)
    label = f"Houston LMP ÷ Henry Hub (EIA, {gas_date})"
    missing = [
        item
        for item in (
            _blocked("Houston LMP", "ercot", houston, store, now),
            _blocked("Henry Hub", "eia", henry, store, now),
        )
        if item
    ]
    if missing:
        return {
            "ok": False,
            "value": None,
            "unit": "MMBtu/MWh",
            "label": label,
            "gas_date": gas_date,
            "houston": houston,
            "henry": henry,
            "missing": missing,
        }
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
    }


def houston_north_spread(
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> dict[str, Any]:
    """HB_HOUSTON minus HB_NORTH, USD/MWh."""
    store = store or get_store()
    houston = _sample(store, houston_lmp_tag(), quality=quality)
    north = _sample(store, north_lmp_tag(), quality=quality)
    missing = [
        item
        for item in (
            _blocked("Houston LMP", "ercot", houston, store, now),
            _blocked("North LMP", "ercot", north, store, now),
        )
        if item
    ]
    label = "Houston–North hub spread"
    if missing:
        return {
            "ok": False,
            "value": None,
            "unit": "USD/MWh",
            "label": label,
            "houston": houston,
            "north": north,
            "missing": missing,
        }
    return {
        "ok": True,
        "value": float(houston.value) - float(north.value),
        "unit": "USD/MWh",
        "label": label,
        "houston": houston,
        "north": north,
        "missing": [],
    }


def _value_at(store: Any, tag: str, at: datetime, *, quality: str = QUALITY_GOOD) -> TagSample | None:
    sample = store.latest_at(tag, at, quality=quality)
    if sample is None or sample.value is None:
        return None
    return sample


def _feeds_ok(store: Any, sources: tuple[str, ...], now: datetime | None) -> bool:
    return all(resolve_feed_state(source, store=store, now=now) == FEED_OK for source in sources)


def _fresh_sample(source: str, sample: TagSample | None, at: datetime) -> bool:
    """True when this input was still inside the live window at ``at``."""
    if sample is None or sample.value is None or sample.ts_utc is None:
        return False
    return sample_is_current(source, sample.ts_utc, at)


def implied_heat_rate_at(
    at: datetime,
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> float | None:
    store = store or get_store()
    if not _feeds_ok(store, ("ercot", "eia"), now):
        return None
    houston = _value_at(store, houston_lmp_tag(), at, quality=quality)
    henry = _value_at(store, eia_price_tag(), at, quality=quality)
    if not _fresh_sample("ercot", houston, at) or not _fresh_sample("eia", henry, at):
        return None
    if float(henry.value) == 0:
        return None
    return float(houston.value) / float(henry.value)


def houston_north_spread_at(
    at: datetime,
    *,
    store: Any | None = None,
    quality: str = QUALITY_GOOD,
    now: datetime | None = None,
) -> float | None:
    store = store or get_store()
    if not _feeds_ok(store, ("ercot",), now):
        return None
    houston = _value_at(store, houston_lmp_tag(), at, quality=quality)
    north = _value_at(store, north_lmp_tag(), at, quality=quality)
    if not _fresh_sample("ercot", houston, at) or not _fresh_sample("ercot", north, at):
        return None
    return float(houston.value) - float(north.value)

