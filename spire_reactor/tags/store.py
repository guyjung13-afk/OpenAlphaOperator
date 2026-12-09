"""In-process history for public tags. Query results come only from recorded samples."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    TagSpec,
    catalog,
    format_utc,
    spec_for,
    utc_now,
)
from spire_reactor.tags.staleness import (
    FeedState,
    evaluate_sample,
    evaluate_source,
    is_live,
    normalize_state,
)

_MAX_POINTS = 800
# An empty window shorter than this can miss a 15-minute LMP tick.
_NARROW_WINDOW = timedelta(minutes=30)
_LAST = re.compile(
    r"^last\s+(\d+(?:\.\d+)?)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)$",
    re.IGNORECASE,
)
_REL = re.compile(r"^-(\d+(?:\.\d+)?)(m|min|h|hr|d)$", re.IGNORECASE)
_AGGS = frozenset({"raw", "avg", "min", "max", "last"})


@dataclass
class TagSample:
    tag: str
    ts_utc: datetime
    value: float | None
    unit: str
    quality: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        moment = self.ts_utc.astimezone(timezone.utc)
        return {
            "tag": self.tag,
            "ts_utc": moment.isoformat(),
            "value": self.value,
            "unit": self.unit,
            "quality": self.quality,
            "source": self.source,
        }


def _delta(amount: str, unit: str) -> timedelta:
    n = float(amount)
    u = unit.lower()
    if u.startswith("m"):
        return timedelta(minutes=n)
    if u.startswith("h"):
        return timedelta(hours=n)
    return timedelta(days=n)


def _blank(text: str | None) -> bool:
    return text is None or str(text).strip() == ""


def resolve_query_window(
    start: str | None,
    end: str | None,
    now: datetime,
) -> dict[str, Any]:
    """
    Clamp a model-supplied window.

    A missing window or a zero-width window (including start=now, end=now)
    is a latest-value read. Instants in the future are pulled back to ``now``.
    """
    start_missing = _blank(start)
    end_missing = _blank(end)
    if start_missing and end_missing:
        return {
            "mode": "latest",
            "start": now,
            "end": now,
            "clamped": False,
            "note": "missing window; latest stored sample",
        }
    end_dt = parse_time(None if end_missing else end, now=now, default=now)
    if start_missing:
        start_dt = end_dt - timedelta(hours=6)
    else:
        start_dt = parse_time(start, now=now, default=end_dt - timedelta(hours=6))
    clamped = False
    if end_dt > now:
        end_dt = now
        clamped = True
    if start_dt > now:
        start_dt = now
        clamped = True
    if start_dt > end_dt:
        start_dt, end_dt = end_dt, start_dt
        clamped = True
    if end_dt <= start_dt:
        return {
            "mode": "latest",
            "start": start_dt,
            "end": end_dt,
            "clamped": clamped,
            "note": "zero-width window; latest stored sample at or before the requested time",
        }
    note = "end clamped to now" if clamped else None
    return {
        "mode": "range",
        "start": start_dt,
        "end": end_dt,
        "clamped": clamped,
        "note": note,
    }


def parse_time(text: str | None, *, now: datetime, default: datetime) -> datetime:
    """
    Parse a tool timestamp.

    Accepts UTC ISO-8601 (Z or offset), 'now', '-1h' / '-15m' / '-1d',
    and 'last 1 hour'. Naive values are UTC. Relative forms use ``now``.
    """
    if text is None or str(text).strip() == "":
        return default
    raw = str(text).strip()
    low = raw.lower()
    if low in {"now", "current"}:
        return now
    matched = _LAST.match(low)
    if matched:
        return now - _delta(matched.group(1), matched.group(2))
    matched = _REL.match(low)
    if matched:
        return now - _delta(matched.group(1), matched.group(2))
    cleaned = raw.replace("Z", "+00:00")
    upper = cleaned.upper()
    for suffix, offset in ((" CDT", "-05:00"), (" CST", "-06:00"), (" UTC", "+00:00")):
        if upper.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip() + offset
            break
    if len(cleaned) >= 5 and cleaned[-5] in "+-" and cleaned[-3] != ":":
        cleaned = cleaned[:-2] + ":" + cleaned[-2:]
    if " " in cleaned and "T" not in cleaned:
        cleaned = cleaned.replace(" ", "T", 1)
    try:
        moment = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"unrecognized time {raw!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _utc_or_now(now: datetime | None) -> datetime:
    if now is None:
        return utc_now()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _normalize_health_row(row: dict[str, Any]) -> dict[str, Any]:
    copied = dict(row)
    state = normalize_state(copied.get("state"))
    copied["state"] = state.value
    if state == FeedState.RETAINED:
        copied["retained"] = True
    return copied


class TagStore:
    """Process-local samples and source health. Safe to call from the desk and tools."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._points: dict[str, dict[str, TagSample]] = {}
        self._health: list[dict[str, Any]] = []
        self._mode = "live"
        self._fetched_at: datetime | None = None

    def mode(self) -> str:
        with self._lock:
            return self._mode

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self._mode = mode
        self._persist()

    def fetched_at(self) -> datetime | None:
        with self._lock:
            return self._fetched_at

    def mark_fetched(self, moment: datetime | None = None) -> None:
        with self._lock:
            self._fetched_at = moment or utc_now()
        self._persist()

    def set_health(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._health = [_normalize_health_row(row) for row in rows if isinstance(row, dict)]
        self._persist()

    def _raw_health_for(self, source: str) -> dict[str, Any] | None:
        with self._lock:
            for row in self._health:
                if row.get("source") == source:
                    return dict(row)
        return None

    def _evaluated_health_row(
        self,
        raw: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        source = str(raw.get("source") or "")
        merged = dict(raw)
        if not source:
            merged["state"] = normalize_state(merged.get("state")).value
            return merged
        evaluated = evaluate_source(source, store=self, now=now)
        merged["state"] = evaluated["state"]
        merged["ok"] = evaluated["is_live"]
        merged["freshness"] = evaluated["freshness"]
        merged["retained"] = evaluated["retained"]
        merged["as_of"] = None if evaluated["as_of"] is None else evaluated["as_of"].isoformat()
        if evaluated.get("message"):
            merged["message"] = evaluated["message"]
        return merged

    def health(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(row) for row in self._health]
        return [self._evaluated_health_row(row, now=now) for row in rows]

    def health_for(self, source: str, *, now: datetime | None = None) -> dict[str, Any] | None:
        raw = self._raw_health_for(source)
        if raw is None:
            return None
        return self._evaluated_health_row(raw, now=now)

    def upsert(self, samples: list[TagSample]) -> None:
        with self._lock:
            for sample in samples:
                if sample.value is None:
                    continue
                ts_utc = _utc_or_now(sample.ts_utc)
                normalized = TagSample(
                    tag=sample.tag,
                    ts_utc=ts_utc,
                    value=sample.value,
                    unit=sample.unit,
                    quality=sample.quality,
                    source=sample.source,
                )
                bucket = self._points.setdefault(normalized.tag, {})
                key = ts_utc.isoformat()
                bucket[key] = normalized
                if len(bucket) > _MAX_POINTS:
                    for old in sorted(bucket)[: len(bucket) - _MAX_POINTS]:
                        del bucket[old]
        self._persist()

    def replace_quality(self, quality: str, samples: list[TagSample]) -> None:
        with self._lock:
            for bucket in self._points.values():
                for key in [k for k, sample in bucket.items() if sample.quality == quality]:
                    del bucket[key]
        self.upsert(samples)

    def series(
        self,
        tag: str,
        start: datetime,
        end: datetime,
        *,
        quality: str = QUALITY_GOOD,
    ) -> list[TagSample]:
        spec = spec_for(tag)
        canonical = spec.tag if spec else tag
        with self._lock:
            bucket = list(self._points.get(canonical, {}).values())
        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        picked = [
            sample
            for sample in bucket
            if sample.quality == quality
            and start_utc <= sample.ts_utc.astimezone(timezone.utc) <= end_utc
        ]
        picked.sort(key=lambda sample: sample.ts_utc.astimezone(timezone.utc))
        return picked

    def latest(self, tag: str, *, quality: str = QUALITY_GOOD) -> TagSample | None:
        spec = spec_for(tag)
        canonical = spec.tag if spec else tag
        with self._lock:
            bucket = list(self._points.get(canonical, {}).values())
        picked = [sample for sample in bucket if sample.quality == quality and sample.value is not None]
        if not picked:
            return None
        return max(picked, key=lambda sample: sample.ts_utc.astimezone(timezone.utc))

    def latest_at(
        self,
        tag: str,
        at: datetime,
        *,
        quality: str = QUALITY_GOOD,
    ) -> TagSample | None:
        """Newest stored sample at or before ``at``. Does not invent a value."""
        spec = spec_for(tag)
        canonical = spec.tag if spec else tag
        moment = at.astimezone(timezone.utc)
        with self._lock:
            bucket = list(self._points.get(canonical, {}).values())
        picked = [
            sample
            for sample in bucket
            if sample.quality == quality
            and sample.value is not None
            and sample.ts_utc.astimezone(timezone.utc) <= moment
        ]
        if not picked:
            return None
        return max(picked, key=lambda sample: sample.ts_utc.astimezone(timezone.utc))

    def list_tags(
        self,
        filter_text: str | None = None,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        needle = (filter_text or "").strip().lower()
        moment = _utc_or_now(now)
        rows: list[dict[str, Any]] = []
        for spec in catalog().values():
            blob = " ".join((spec.tag, spec.source, spec.unit, spec.description)).lower()
            if needle and needle not in blob:
                continue
            rows.append(self._tag_row(spec, now=moment))
        return rows

    def _tag_state(
        self,
        spec: TagSpec,
        *,
        now: datetime,
        quality: str = QUALITY_GOOD,
    ) -> tuple[FeedState, dict[str, Any]]:
        evaluated = evaluate_source(spec.source, store=self, now=now)
        state = normalize_state(evaluated.get("state"))
        if state == FeedState.OK:
            if quality != QUALITY_GOOD:
                return FeedState.SYNTHETIC, evaluated
            sample = self.latest(spec.tag, quality=quality)
            if sample is None or sample.value is None:
                return FeedState.UNAVAILABLE, evaluated
            if evaluate_sample(spec.source, sample.ts_utc, now=now) != FeedState.OK:
                return FeedState.STALE, evaluated
        return state, evaluated

    def _tag_row(self, spec: TagSpec, *, now: datetime | None = None) -> dict[str, Any]:
        moment = _utc_or_now(now)
        state, _evaluated = self._tag_state(spec, now=moment, quality=QUALITY_GOOD)
        latest = self.latest(spec.tag, quality=QUALITY_GOOD) if is_live(state) else None
        value = latest.value if latest is not None else None
        ts = format_utc(latest.ts_utc) if latest is not None and value is not None else None
        return {
            "tag": spec.tag,
            "source": spec.source,
            "unit": spec.unit,
            "description": spec.description,
            "cadence": spec.cadence,
            "key": spec.key,
            "source_state": state.value,
            "latest_value": value,
            "latest_ts_utc": None if latest is None or value is None else latest.ts_utc.isoformat(),
            "latest_display": ts,
            "quality": QUALITY_GOOD if value is not None else None,
        }

    def _non_live_payload(
        self,
        spec: TagSpec,
        state: FeedState,
        evaluated: dict[str, Any],
        start: datetime,
        end: datetime,
        agg: str,
    ) -> dict[str, Any]:
        error = f"source {state.value}"
        detail = str(evaluated.get("message") or "").strip()
        as_of_label = str(evaluated.get("as_of_label") or "").strip()
        if state in {FeedState.STALE, FeedState.RETAINED}:
            parts = [f"{spec.source} is {state.value} (not live)"]
            if as_of_label:
                parts.append(f"last good as of {as_of_label}")
            message = "; ".join(parts)
        else:
            message = detail or error
        return {
            "tag": spec.tag,
            "unit": spec.unit,
            "source": spec.source,
            "source_state": state.value,
            "cadence": spec.cadence,
            "agg": agg,
            "resolved": "latest" if agg == "last" else "range",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "aggregate_value": None,
            "points": [],
            "error": error,
            "message": message,
        }

    def _latest_payload(
        self,
        spec: TagSpec,
        at: datetime,
        *,
        quality: str,
        state: str,
        note: str,
        clamped: bool,
    ) -> dict[str, Any]:
        """One stored sample at or before ``at``. Empty when the store has none."""
        sample = self.latest_at(spec.tag, at, quality=quality)
        if sample is None or sample.value is None:
            return {
                "tag": spec.tag,
                "unit": spec.unit,
                "source": spec.source,
                "source_state": state,
                "cadence": spec.cadence,
                "agg": "last",
                "resolved": "latest",
                "clamped": clamped,
                "start": at.isoformat(),
                "end": at.isoformat(),
                "aggregate_value": None,
                "points": [],
                "error": "no stored sample",
                "message": note,
            }
        return {
            "tag": spec.tag,
            "unit": spec.unit,
            "source": spec.source,
            "source_state": state,
            "cadence": spec.cadence,
            "agg": "last",
            "resolved": "latest",
            "clamped": clamped,
            "start": sample.ts_utc.isoformat(),
            "end": at.isoformat(),
            "aggregate_value": round(float(sample.value), 4),
            "points": [sample.to_dict()],
            "error": None,
            "message": note,
        }

    def latest_pi_tag(
        self,
        tag: str,
        *,
        quality: str = QUALITY_GOOD,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Most recent live sample. Non-live feeds return empty points and their canonical state."""
        spec = spec_for(tag)
        if spec is None:
            return {
                "tag": tag,
                "error": "unknown tag",
                "points": [],
                "aggregate_value": None,
                "source_state": FeedState.UNAVAILABLE.value,
            }
        moment = _utc_or_now(now)
        state, evaluated = self._tag_state(spec, now=moment, quality=quality)
        if not is_live(state):
            return self._non_live_payload(spec, state, evaluated, moment, moment, "last")
        return self._latest_payload(
            spec,
            moment,
            quality=quality,
            state=state.value,
            note="latest stored sample",
            clamped=False,
        )

    def query_pi_tag(
        self,
        tag: str,
        start: str | None = None,
        end: str | None = None,
        agg: str | None = None,
        *,
        quality: str = QUALITY_GOOD,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Read stored samples for one live catalog tag.

        Non-live feeds (stale, retained, unavailable, not connected, synthetic)
        never contribute numbers. For live feeds, a missing window, a zero-width
        window, or an empty window shorter than 30 minutes returns the latest
        fresh sample at or before the requested time. Values are never filled in.
        """
        spec = spec_for(tag)
        if spec is None:
            return {
                "tag": tag,
                "error": "unknown tag",
                "points": [],
                "source_state": FeedState.UNAVAILABLE.value,
            }
        moment = _utc_or_now(now)
        state, evaluated = self._tag_state(spec, now=moment, quality=quality)
        try:
            window = resolve_query_window(start, end, moment)
        except ValueError as exc:
            return {
                "tag": spec.tag,
                "unit": spec.unit,
                "error": str(exc),
                "points": [],
                "source_state": state.value,
            }
        start_dt = window["start"]
        end_dt = window["end"]
        agg_name = (agg or "raw").strip().lower() or "raw"
        if agg_name not in _AGGS:
            return {
                "tag": spec.tag,
                "unit": spec.unit,
                "error": f"unknown agg {agg_name!r}",
                "points": [],
                "source_state": state.value,
            }
        if not is_live(state):
            return self._non_live_payload(
                spec,
                state,
                evaluated,
                start_dt,
                end_dt,
                "last" if window["mode"] == "latest" else agg_name,
            )
        if window["mode"] == "latest":
            sample = self.latest_at(spec.tag, end_dt, quality=quality)
            if sample is not None and evaluate_sample(spec.source, sample.ts_utc, now=end_dt) != FeedState.OK:
                return self._non_live_payload(spec, FeedState.STALE, evaluated, start_dt, end_dt, "last")
            base_note = str(window["note"] or "latest stored sample")
            return self._latest_payload(
                spec,
                end_dt,
                quality=quality,
                state=state.value,
                note=base_note,
                clamped=bool(window["clamped"]),
            )
        samples = self.series(spec.tag, start_dt, end_dt, quality=quality)
        if not samples and (end_dt - start_dt) < _NARROW_WINDOW:
            sample = self.latest_at(spec.tag, end_dt, quality=quality)
            if sample is not None and evaluate_sample(spec.source, sample.ts_utc, now=end_dt) != FeedState.OK:
                return self._non_live_payload(spec, FeedState.STALE, evaluated, start_dt, end_dt, "last")
            return self._latest_payload(
                spec,
                end_dt,
                quality=quality,
                state=state.value,
                note="window narrower than 30 minutes and empty; latest stored sample",
                clamped=bool(window["clamped"]),
            )
        values = [sample.value for sample in samples if sample.value is not None]
        aggregate: float | None = None
        if values and agg_name == "avg":
            aggregate = sum(values) / len(values)
        elif values and agg_name == "min":
            aggregate = min(values)
        elif values and agg_name == "max":
            aggregate = max(values)
        elif values and agg_name == "last":
            aggregate = values[-1]
        return {
            "tag": spec.tag,
            "unit": spec.unit,
            "source": spec.source,
            "source_state": state.value,
            "cadence": spec.cadence,
            "agg": agg_name,
            "resolved": "range",
            "clamped": bool(window["clamped"]),
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "aggregate_value": None if aggregate is None else round(float(aggregate), 4),
            "points": [sample.to_dict() for sample in samples],
            "error": None,
            "message": window["note"],
        }

    def _persist(self) -> None:
        """Write public samples to the local cache. Never raises."""
        path = tag_store_path()
        if path is None:
            return
        try:
            now = utc_now()
            with self._lock:
                samples: list[dict[str, Any]] = []
                for bucket in self._points.values():
                    for sample in bucket.values():
                        if _should_keep(sample, now):
                            samples.append(sample.to_dict())
                payload = {
                    "samples": samples,
                    "health": list(self._health),
                    "mode": self._mode,
                    "fetched_at": None
                    if self._fetched_at is None
                    else self._fetched_at.astimezone(timezone.utc).isoformat(),
                }
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
            tmp.replace(path)
        except Exception:  # noqa: BLE001 — cache must not take the desk down
            return




_INSTANT_KEEP = timedelta(hours=48)
_DAILY_KEEP = timedelta(days=120)
_STORE = TagStore()
_LOADED = False


def tag_store_path() -> Path | None:
    """Local JSON cache of public samples. Disabled under pytest."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    raw = (os.getenv("OPENALPHA_TAG_STORE_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[2] / "logs" / "tag-store.json"


def _parse_stored_ts(raw: str) -> datetime | None:
    try:
        cleaned = raw.replace("Z", "+00:00")
        if len(cleaned) >= 5 and cleaned[-5] in "+-" and cleaned[-3] != ":":
            cleaned = cleaned[:-2] + ":" + cleaned[-2:]
        moment = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _should_keep(sample: TagSample, now: datetime) -> bool:
    spec = spec_for(sample.tag)
    cadence = spec.cadence if spec else "instant"
    keep = _DAILY_KEEP if cadence == "daily" else _INSTANT_KEEP
    return sample.ts_utc.astimezone(timezone.utc) >= now - keep


def _load_persisted(store: TagStore) -> None:
    path = tag_store_path()
    if path is None or not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    samples: list[TagSample] = []
    for row in payload.get("samples") or []:
        if not isinstance(row, dict):
            continue
        moment = _parse_stored_ts(str(row.get("ts_utc") or ""))
        if moment is None:
            continue
        try:
            value = float(row["value"]) if row.get("value") is not None else None
        except (TypeError, ValueError):
            continue
        if value is None or not row.get("tag"):
            continue
        samples.append(
            TagSample(
                tag=str(row.get("tag") or ""),
                ts_utc=moment,
                value=value,
                unit=str(row.get("unit") or ""),
                quality=str(row.get("quality") or QUALITY_GOOD),
                source=str(row.get("source") or ""),
            )
        )
    if samples:
        with store._lock:
            for sample in samples:
                bucket = store._points.setdefault(sample.tag, {})
                key = sample.ts_utc.astimezone(timezone.utc).isoformat()
                bucket[key] = sample
    health = payload.get("health")
    if isinstance(health, list):
        with store._lock:
            store._health = [_normalize_health_row(row) for row in health if isinstance(row, dict)]
    mode = str(payload.get("mode") or "").strip()
    if mode:
        with store._lock:
            store._mode = mode
    fetched = _parse_stored_ts(str(payload.get("fetched_at") or ""))
    if fetched is not None:
        with store._lock:
            store._fetched_at = fetched


def get_store() -> TagStore:
    global _LOADED
    if not _LOADED:
        _LOADED = True
        _load_persisted(_STORE)
    return _STORE
