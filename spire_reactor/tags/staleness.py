"""
Per-feed state for the Real Time Desk.

The six words below are the only feed states. Status chips, derived cards,
the health file, and the desk query all read ``resolve_feed_state``. They do
not keep a second copy of the rules.

Age is measured from the newest stored sample, not from the last pull.
``ok`` is earned only while that sample is inside the feed's live cutoff
and the last pull succeeded.

Cutoffs (from WAL-2026-11-19-02):
  ERCOT      past the live window after 15 minutes
  Open-Meteo past the live window after 90 minutes
  EIA daily  past the live window after 3 business days
  PJM        stays not connected unless a key is later attached
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    QUALITY_SYNTHETIC,
    catalog,
    format_desk_clock,
    format_period_date,
)
from spire_reactor.tags.store import get_store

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

# The only feed-state vocabulary. Surfaces import these; they do not restate them.
FEED_OK = "ok"
FEED_STALE = "stale"
FEED_RETAINED = "retained"
FEED_UNAVAILABLE = "unavailable"
FEED_NOT_CONNECTED = "not connected"
FEED_SYNTHETIC = "synthetic"
FEED_STATES: tuple[str, ...] = (
    FEED_OK,
    FEED_STALE,
    FEED_RETAINED,
    FEED_UNAVAILABLE,
    FEED_NOT_CONNECTED,
    FEED_SYNTHETIC,
)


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
    """Canonical feed state for a chip. Older freshness words map onto it."""
    for key in ("state", "freshness"):
        token = _canonical_token(row.get(key))
        if token in FEED_STATES:
            return token
    freshness = str(row.get("freshness") or "")
    if freshness == "live":
        return FEED_OK
    if freshness == "not_connected":
        return FEED_NOT_CONNECTED
    if freshness in {"amber", "red"} and row.get("as_of") is not None:
        return FEED_STALE
    return FEED_UNAVAILABLE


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
    return format_desk_clock(moment)


# A sample stamped more than this far after "now" is a clock or feed fault, not
# a live reading. It is treated as past the red cutoff, so it never shows as ok.
FUTURE_TOLERANCE_SEC = 15 * 60

# Live-window cutoffs for connectors registered at run time, in seconds (amber, red).
_EXTRA_CUTOFFS: dict[str, tuple[float, float]] = {}


def register_cutoffs(source: str, amber_sec: float, red_sec: float) -> None:
    """Set the live window for a non-built-in source. Built-in feeds keep their rules."""
    if source in {"ercot", "open-meteo", "eia"}:
        raise ValueError(f"{source} cutoffs are fixed by WAL-2026-11-19-02")
    amber = max(1.0, float(amber_sec))
    _EXTRA_CUTOFFS[source] = (amber, max(amber, float(red_sec)))


def _cutoffs_for(source: str, as_of: datetime, now: datetime) -> tuple[str, float]:
    """Return (freshness, age_seconds) for a connected feed with a sample."""
    age = (now - as_of.astimezone(timezone.utc)).total_seconds()
    if age < -FUTURE_TOLERANCE_SEC:
        return "red", age
    if source in _EXTRA_CUTOFFS:
        amber, red = _EXTRA_CUTOFFS[source]
        if age > red:
            return "red", age
        if age > amber:
            return "amber", age
        return "live", age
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
        calendar_days = (now.date() - as_of.astimezone(timezone.utc).date()).days
        biz = business_days_after(as_of.astimezone(timezone.utc), now)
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


def _as_utc(now: datetime | None) -> datetime:
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _canonical_token(value: Any) -> str:
    token = str(value or "").strip().lower().replace("_", " ")
    if token == "not connected":
        return FEED_NOT_CONNECTED
    if token in FEED_STATES:
        return token
    return ""


def _pull_fact(health: dict[str, Any]) -> str:
    """What the last pull recorded, before age is applied.

    ``pull_state`` is that fact. Older rows stored it in ``state``.
    A raw ``stale`` pull means the refresh failed and the last good sample
    was kept. It is not yet the canonical state.
    """
    raw = health.get("pull_state")
    if raw is None or str(raw).strip() == "":
        raw = health.get("state")
    token = _canonical_token(raw)
    if token:
        return token
    return FEED_UNAVAILABLE


def freshness_for(source: str, as_of: datetime, now: datetime | None = None) -> tuple[str, float]:
    """(``live`` | ``amber`` | ``red``, age_seconds) for a sample. Public form of the cutoff rules."""
    return _cutoffs_for(source, as_of, _as_utc(now))


def sample_is_current(source: str, as_of: datetime, now: datetime | None = None) -> bool:
    """True when this sample is still inside the feed's live window."""
    freshness, _age = _cutoffs_for(source, as_of, _as_utc(now))
    return freshness == "live"


def resolve_feed_state(
    source: str,
    *,
    store: Any | None = None,
    now: datetime | None = None,
) -> str:
    """The one feed state for ``source``. Always one of ``FEED_STATES``."""
    store = store or get_store()
    moment = _as_utc(now)
    health = store.health_for(source) or {}
    pull = _pull_fact(health)
    if store.mode() == "synthetic" or pull == FEED_SYNTHETIC:
        return FEED_SYNTHETIC
    if pull == FEED_NOT_CONNECTED:
        return FEED_NOT_CONNECTED
    as_of = as_of_for_source(store, source, quality=QUALITY_GOOD)
    if as_of is None:
        return FEED_UNAVAILABLE
    current = sample_is_current(source, as_of, moment)
    # A successful pull is not a retain, even if an older flag is still on the row.
    refresh_failed = pull != FEED_OK and (
        pull in {FEED_STALE, FEED_RETAINED, FEED_UNAVAILABLE} or bool(health.get("retained"))
    )
    if refresh_failed:
        return FEED_STALE if not current else FEED_RETAINED
    if not current:
        return FEED_STALE
    return FEED_OK


def reading_state(
    source: str,
    as_of: datetime | None,
    *,
    store: Any | None = None,
    now: datetime | None = None,
) -> str:
    """State of one derived input. A feed that is not ok cannot contribute a number."""
    state = resolve_feed_state(source, store=store, now=now)
    if state != FEED_OK:
        return state
    if as_of is None:
        return FEED_UNAVAILABLE
    if not sample_is_current(source, as_of, now):
        return FEED_STALE
    return FEED_OK


def health_sources(store: Any, *, now: datetime | None = None) -> dict[str, str]:
    """Canonical state for every feed the health file and the chips report."""
    moment = _as_utc(now)
    ordered = [source for _name, source in FEED_ORDER]
    for row in store.health():
        source = str(row.get("source") or "")
        if source and source not in ordered:
            ordered.append(source)
    return {source: resolve_feed_state(source, store=store, now=moment) for source in ordered}


def publish_feed_states(store: Any, *, now: datetime | None = None) -> dict[str, str]:
    """Write the canonical state onto health rows. ``pull_state`` stays the pull fact."""
    moment = _as_utc(now)
    staged = [dict(row) for row in store.health()]
    for item in staged:
        if not str(item.get("pull_state") or "").strip():
            item["pull_state"] = item.get("state") or FEED_UNAVAILABLE
    store.set_health(staged)
    states = health_sources(store, now=moment)
    for item in staged:
        source = str(item.get("source") or "")
        if source:
            item["state"] = states.get(source, FEED_UNAVAILABLE)
    store.set_health(staged)
    return states


def as_of_for_source(store: Any, source: str, *, quality: str = QUALITY_GOOD) -> datetime | None:
    times: list[datetime] = []
    for spec in catalog().values():
        if spec.source != source or not spec.key:
            continue
        sample = store.latest(spec.tag, quality=quality)
        if sample is not None and sample.ts_utc is not None:
            times.append(sample.ts_utc)
    if not times:
        return None
    return max(times, key=lambda moment: moment if moment.tzinfo is None else moment.astimezone(timezone.utc))


def evaluate_source(
    source: str,
    *,
    store: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One public feed at display time. ``state`` is ``resolve_feed_state``."""
    store = store or get_store()
    moment = _as_utc(now)
    state = resolve_feed_state(source, store=store, now=moment)
    health = store.health_for(source) or {}
    names = {src: name for name, src in FEED_ORDER}
    message = str(health.get("message") or "")
    quality = QUALITY_SYNTHETIC if state == FEED_SYNTHETIC else QUALITY_GOOD
    as_of = None
    if state not in {FEED_UNAVAILABLE, FEED_NOT_CONNECTED}:
        as_of = as_of_for_source(store, source, quality=quality)
    daily = source == "eia"
    age = None if as_of is None else (moment - as_of.astimezone(timezone.utc)).total_seconds()
    return {
        "source": source,
        "name": names.get(source, source),
        "state": state,
        "freshness": state,
        "as_of": as_of,
        "as_of_label": "" if as_of is None else _as_of_label(as_of, daily=daily),
        "age_seconds": age,
        "age_label": "" if age is None else format_age(age, daily=daily),
        "daily": daily,
        "retained": state == FEED_RETAINED,
        "message": message,
    }


def evaluate_all(*, store: Any | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
    store = store or get_store()
    publish_feed_states(store, now=now)
    return [evaluate_source(source, store=store, now=now) for _label, source in FEED_ORDER]


def _tag_chip_name(tag: str, source: str) -> str:
    parts = tag.split(".")
    variable = parts[-1] if parts else tag
    entity = parts[1] if len(parts) > 1 else tag
    if source == "ercot" and variable == "LMP":
        name = entity.replace("HB_", "").replace("LZ_", "LZ ").replace("_", " ").title()
        return f"{name} LMP"
    if source == "eia":
        return "Henry Hub"
    return tag


def stale_key_rows(*, store: Any | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
    """Key tags that are stale while their feed is still ok.

    One old hub must not disappear behind a newer hub on the same feed.
    """
    store = store or get_store()
    moment = _as_utc(now)
    rows: list[dict[str, Any]] = []
    for spec in catalog().values():
        if not spec.key:
            continue
        feed = resolve_feed_state(spec.source, store=store, now=moment)
        if feed != FEED_OK:
            continue
        quality = QUALITY_GOOD
        sample = store.latest(spec.tag, quality=quality)
        as_of = None if sample is None else sample.ts_utc
        state = reading_state(spec.source, as_of, store=store, now=moment)
        if state != FEED_STALE:
            continue
        daily = spec.cadence == "daily"
        age = None if as_of is None else (moment - as_of.astimezone(timezone.utc)).total_seconds()
        rows.append(
            {
                "source": spec.source,
                "tag": spec.tag,
                "name": _tag_chip_name(spec.tag, spec.source),
                "state": state,
                "freshness": state,
                "as_of": as_of,
                "as_of_label": "" if as_of is None else _as_of_label(as_of, daily=daily),
                "age_seconds": age,
                "age_label": "" if age is None else format_age(age, daily=daily),
                "daily": daily,
                "retained": False,
                "message": "",
            }
        )
    return rows
