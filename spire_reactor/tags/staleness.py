"""
Per-feed freshness for the Real Time Desk.

Age is measured from the newest stored sample, not from the last pull.
'Live' is earned only while the sample is inside the feed's amber cutoff.

Cutoffs (from WAL-2026-11-19-02):
  ERCOT      amber after 15 minutes, red after 60 minutes
  Open-Meteo amber after 90 minutes, red after 6 hours
  EIA daily  amber if the period is older than 3 business days, red after 7 calendar days
  PJM        stays not connected unless a key is later attached
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    QUALITY_SYNTHETIC,
    catalog,
    desk_timezone,
    format_period_date,
)

# Instant feeds, seconds.
ERCOT_AMBER_SEC = 15 * 60
ERCOT_RED_SEC = 60 * 60
WEATHER_AMBER_SEC = 90 * 60
WEATHER_RED_SEC = 6 * 60 * 60

# Daily EIA: business-day and calendar-day cutoffs.
EIA_AMBER_BUSINESS_DAYS = 3
EIA_RED_CALENDAR_DAYS = 7

FEED_ORDER: tuple[tuple[str, str], ...] = (
    ("Weather", "open-meteo"),
    ("ERCOT", "ercot"),
    ("EIA", "eia"),
    ("PJM", "pjm"),
)


class FeedState(str, Enum):
    """Canonical feed states shared by chips, cards, tag reads, and desk.health.json."""

    OK = "ok"
    STALE = "stale"
    RETAINED = "retained"
    UNAVAILABLE = "unavailable"
    NOT_CONNECTED = "not connected"
    SYNTHETIC = "synthetic"


FEED_STATES: tuple[str, ...] = tuple(state.value for state in FeedState)

_STATE_ALIASES: dict[str, FeedState] = {
    "ok": FeedState.OK,
    "live": FeedState.OK,
    "stale": FeedState.STALE,
    "retained": FeedState.RETAINED,
    "unavailable": FeedState.UNAVAILABLE,
    "not connected": FeedState.NOT_CONNECTED,
    "not_connected": FeedState.NOT_CONNECTED,
    "synthetic": FeedState.SYNTHETIC,
}

_STATE_WORD: dict[FeedState, str] = {
    FeedState.OK: "live",
    FeedState.STALE: "stale",
    FeedState.RETAINED: "retained",
    FeedState.UNAVAILABLE: "unavailable",
    FeedState.NOT_CONNECTED: "not connected",
    FeedState.SYNTHETIC: "synthetic",
}


def normalize_state(raw: str | FeedState | None) -> FeedState:
    """Map any stored or legacy feed-state label onto the canonical six-state enum."""
    if isinstance(raw, FeedState):
        return raw
    key = str(raw or "").strip().lower()
    return _STATE_ALIASES.get(key, FeedState.UNAVAILABLE)


def is_live(state: str | FeedState | dict[str, Any] | None) -> bool:
    """True only when a feed or evaluation row is in the live (ok) state."""
    if isinstance(state, dict):
        if "state" in state and state.get("state") is not None:
            return normalize_state(state.get("state")) == FeedState.OK
        return str(state.get("freshness") or "") == "live"
    return normalize_state(state) == FeedState.OK


def state_word(state: str | FeedState | None) -> str:
    """Operator display word for a canonical feed state."""
    return _STATE_WORD[normalize_state(state)]


def _utc_moment(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def business_days_after(start: datetime, end: datetime) -> int:
    """Count weekdays in (start.date, end.date]. Weekends only; no holiday calendar."""
    if end < start:
        return 0
    day = start.date()
    last = end.date()
    counted = 0
    while day < last:
        day = day + timedelta(days=1)
        if day.weekday() < 5:
            counted += 1
    return counted


def freshness_word(row: dict[str, Any]) -> str:
    """Operator word for a feed chip: live, stale, retained, unavailable, not connected, or synthetic."""
    if "state" in row and row.get("state") is not None:
        return state_word(row.get("state"))
    freshness = str(row.get("freshness") or "unavailable")
    if freshness == "live":
        return "live"
    if freshness == "synthetic":
        return "synthetic"
    if freshness in {"not_connected", "not connected"}:
        return "not connected"
    if freshness in {"amber", "red"} and row.get("retained"):
        return "retained"
    if freshness in {"amber", "red"} and row.get("as_of") is not None:
        return "stale"
    return "unavailable"


def format_age(seconds: float | None, *, daily: bool = False) -> str:
    if seconds is None:
        return ""
    sec = max(0, int(seconds))
    if daily or sec >= 36 * 3600:
        days = sec // 86400
        if days <= 0:
            return f"{sec // 3600}h"
        return f"{days}d"
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60} min"
    hours = sec // 3600
    minutes = (sec % 3600) // 60
    if minutes and hours < 6:
        return f"{hours}h {minutes:02d}m"
    return f"{hours}h"


def _as_of_label(moment: datetime, *, daily: bool) -> str:
    if daily:
        iso = format_period_date(moment)
        try:
            _year, month, day = iso.split("-")
            months = (
                "Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
            )
            return f"{months[int(month) - 1]} {int(day)}"
        except (ValueError, IndexError):
            return iso
    return moment.astimezone(desk_timezone()).strftime("%H:%M %Z")


def _cutoffs_for(source: str, as_of: datetime, now: datetime) -> tuple[str, float]:
    """Return (freshness, age_seconds) for a connected feed with a sample."""
    as_of_utc = _utc_moment(as_of)
    now_utc = _utc_moment(now)
    age = (now_utc - as_of_utc).total_seconds()
    if source == "ercot":
        if age > ERCOT_RED_SEC:
            return "red", age
        if age > ERCOT_AMBER_SEC:
            return "amber", age
        return "live", age
    if source == "open-meteo":
        if age > WEATHER_RED_SEC:
            return "red", age
        if age > WEATHER_AMBER_SEC:
            return "amber", age
        return "live", age
    if source == "eia":
        calendar_days = (now_utc.date() - as_of_utc.date()).days
        biz = business_days_after(as_of_utc, now_utc)
        if calendar_days > EIA_RED_CALENDAR_DAYS:
            return "red", age
        if biz > EIA_AMBER_BUSINESS_DAYS:
            return "amber", age
        return "live", age
    # Default: treat like weather.
    if age > WEATHER_RED_SEC:
        return "red", age
    if age > WEATHER_AMBER_SEC:
        return "amber", age
    return "live", age


def sample_freshness(
    source: str,
    as_of: datetime,
    now: datetime | None = None,
) -> tuple[str, float]:
    """Freshness tier ('live', 'amber', 'red') and age in seconds for one sample timestamp."""
    return _cutoffs_for(source, as_of, _utc_moment(now))


def evaluate_sample(
    source: str,
    as_of: datetime,
    *,
    now: datetime | None = None,
) -> FeedState:
    """Canonical freshness state (ok or stale) for a single good sample timestamp."""
    tier, _age = sample_freshness(source, as_of, now)
    return FeedState.OK if tier == "live" else FeedState.STALE


def as_of_for_source(store: Any, source: str, *, quality: str = QUALITY_GOOD) -> datetime | None:
    times: list[datetime] = []
    for spec in catalog().values():
        if spec.source != source or not spec.key:
            continue
        sample = store.latest(spec.tag, quality=quality)
        if sample is not None and sample.ts_utc is not None:
            times.append(_utc_moment(sample.ts_utc))
    if not times:
        return None
    return max(times)


def _raw_health(store: Any, source: str) -> dict[str, Any] | None:
    raw_reader = getattr(store, "_raw_health_for", None)
    if callable(raw_reader):
        return raw_reader(source)
    return store.health_for(source)


def _build_row(
    *,
    source: str,
    name: str,
    state: FeedState,
    freshness: str,
    as_of: datetime | None,
    age: float | None,
    daily: bool,
    message: str,
) -> dict[str, Any]:
    return {
        "source": source,
        "name": name,
        "state": state.value,
        "is_live": state == FeedState.OK,
        "freshness": freshness,
        "word": _STATE_WORD[state],
        "as_of": as_of,
        "as_of_label": _as_of_label(as_of, daily=daily) if as_of is not None else "",
        "age_seconds": age,
        "age_label": format_age(age, daily=daily) if age is not None else "",
        "daily": daily,
        "retained": state == FeedState.RETAINED,
        "message": message,
    }


def evaluate_source(
    source: str,
    *,
    store: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Canonical feed state and freshness for one public feed, computed at display time."""
    if store is None:
        from spire_reactor.tags.store import get_store

        store = get_store()
    now_utc = _utc_moment(now)

    raw_health = _raw_health(store, source)
    has_health = raw_health is not None
    health = raw_health or {}
    raw_text = str(health.get("state") or "").strip()
    raw_state = normalize_state(raw_text) if raw_text else FeedState.UNAVAILABLE
    retained_flag = bool(health.get("retained"))
    message = str(health.get("message") or "")
    names = {src: name for name, src in FEED_ORDER}
    name = names.get(source, source)
    daily = source == "eia"

    if raw_state == FeedState.NOT_CONNECTED:
        return _build_row(
            source=source,
            name=name,
            state=FeedState.NOT_CONNECTED,
            freshness="not_connected",
            as_of=None,
            age=None,
            daily=False,
            message=message or "not connected",
        )
    if source == "pjm" and (
        not has_health
        or (
            raw_state == FeedState.UNAVAILABLE
            and (
                "PJM_API_KEY not set" in message
                or "not connected" in message.lower()
                or not message
            )
        )
    ):
        return _build_row(
            source=source,
            name=name,
            state=FeedState.NOT_CONNECTED,
            freshness="not_connected",
            as_of=None,
            age=None,
            daily=False,
            message=message or "not connected",
        )

    if raw_state == FeedState.SYNTHETIC:
        as_of = as_of_for_source(store, source, quality=QUALITY_SYNTHETIC)
        age = (now_utc - _utc_moment(as_of)).total_seconds() if as_of is not None else None
        return _build_row(
            source=source,
            name=name,
            state=FeedState.SYNTHETIC,
            freshness="synthetic",
            as_of=as_of,
            age=age,
            daily=daily,
            message=message,
        )

    as_of = as_of_for_source(store, source, quality=QUALITY_GOOD)
    if as_of is None:
        return _build_row(
            source=source,
            name=name,
            state=FeedState.UNAVAILABLE,
            freshness="unavailable",
            as_of=None,
            age=None,
            daily=daily,
            message=message,
        )

    tier, age = _cutoffs_for(source, as_of, now_utc)
    failed_refresh = (
        raw_state == FeedState.RETAINED
        or retained_flag
        or raw_state == FeedState.UNAVAILABLE
        or (health.get("ok") is False and raw_state == FeedState.OK)
        or (raw_state == FeedState.STALE and "refresh failed" in message.lower())
    )
    if failed_refresh:
        if "refresh failed" not in message.lower():
            message = "refresh failed, showing last good"
        return _build_row(
            source=source,
            name=name,
            state=FeedState.RETAINED,
            freshness="red" if tier == "red" else "amber",
            as_of=as_of,
            age=age,
            daily=daily,
            message=message,
        )

    if tier in {"amber", "red"} or raw_state == FeedState.STALE:
        return _build_row(
            source=source,
            name=name,
            state=FeedState.STALE,
            freshness=tier if tier in {"amber", "red"} else "amber",
            as_of=as_of,
            age=age,
            daily=daily,
            message=message,
        )

    return _build_row(
        source=source,
        name=name,
        state=FeedState.OK,
        freshness="live",
        as_of=as_of,
        age=age,
        daily=daily,
        message=message,
    )


def evaluate_all(*, store: Any | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
    if store is None:
        from spire_reactor.tags.store import get_store

        store = get_store()
    return [evaluate_source(source, store=store, now=now) for _label, source in FEED_ORDER]
