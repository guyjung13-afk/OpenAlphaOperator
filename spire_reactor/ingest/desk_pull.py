"""Pull public feeds into the tag store for the Real Time Desk."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from spire_reactor.audit import record as audit_record
from spire_reactor.ingest import registry
from spire_reactor.ingest.ercot_grid import fetch_ercot_grid
from spire_reactor.ingest.ercot_lmp import backfill_ercot_around, fetch_ercot_lmp
from spire_reactor.ingest.file_drop import FileDropConnector
from spire_reactor.ingest.pjm_lmp import fetch_pjm_lmp
from spire_reactor.ingest.public_feeds import (
    DEFAULT_LAT,
    DEFAULT_LON,
    OPEN_METEO_URL,
    fetch_eia_natural_gas_price,
    fetch_open_meteo,
)
from spire_reactor.signals import get_tracker, signal_to_dict
from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    QUALITY_SYNTHETIC,
    catalog,
    desk_timezone_name,
    eia_price_tag,
    key_tags,
    utc_now,
    weather_tag,
)
from spire_reactor.tags.staleness import health_sources, publish_feed_states, reading_state
from spire_reactor.tags.store import TagSample, get_store

_PULL_LOCK = threading.Lock()
_WEATHER_FIELDS = (
    ("TEMP_C", "temperature_c", "degC"),
    ("WIND_KMH", "wind_speed_kmh", "km/h"),
    ("RH_PCT", "humidity_pct", "%"),
)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _period_utc(period: str) -> datetime | None:
    text = period.strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            day = datetime.strptime(text, "%Y-%m-%d")
            return day.replace(tzinfo=timezone.utc)
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _weather_feed(lat: float, lon: float) -> dict[str, Any]:
    weather = fetch_open_meteo(lat=lat, lon=lon)
    samples: list[dict[str, Any]] = []
    if weather.get("ok"):
        for point in weather.get("series") or []:
            moment = _period_utc(str(point.get("time") or ""))
            if moment is None:
                continue
            for variable, field, unit in _WEATHER_FIELDS:
                number = _num(point.get(field))
                if number is None:
                    continue
                samples.append(
                    {
                        "tag": weather_tag(variable),
                        "ts": moment,
                        "value": number,
                        "unit": unit,
                        "quality": QUALITY_GOOD,
                    }
                )
    endpoint = weather.get("endpoint")
    if weather.get("ok"):
        message = str(weather.get("message") or "Open-Meteo")
        if endpoint and endpoint != OPEN_METEO_URL:
            message = f"{message} (primary host unreachable)"
        state = "ok"
    else:
        message = f"source unavailable: {weather.get('error') or 'Open-Meteo failed'}"
        state = "unavailable"
    return {
        "source": "open-meteo",
        "ok": bool(weather.get("ok")),
        "state": state,
        "message": message,
        "samples": samples,
    }


def _saved_secret(integration_id: str, field: str, env_name: str) -> str:
    """Read a key on the caller thread. Streamlit secrets are not touched from workers."""
    try:
        from spire_reactor.config.integrations import get_credential

        found = get_credential(integration_id, field)
        if found:
            return found
    except Exception:  # noqa: BLE001
        pass
    return os.getenv(env_name, "").strip()


def _eia_feed(api_key: str) -> dict[str, Any]:
    if not api_key:
        gas: dict[str, Any] = {
            "ok": False,
            "skipped": True,
            "reason": "EIA_API_KEY not set",
            "history": [],
        }
    else:
        gas = fetch_eia_natural_gas_price(api_key=api_key)
    samples: list[dict[str, Any]] = []
    if gas.get("ok"):
        for point in gas.get("history") or []:
            moment = _period_utc(str(point.get("period") or ""))
            number = _num(point.get("value"))
            if moment is None or number is None:
                continue
            samples.append(
                {
                    "tag": eia_price_tag(),
                    "ts": moment,
                    "value": number,
                    "unit": "USD/MMBtu",
                    "quality": QUALITY_GOOD,
                }
            )
    if gas.get("ok") and samples:
        message = str(gas.get("message") or "EIA")
        state = "ok"
        ok = True
    else:
        message = f"source unavailable: {gas.get('reason') or gas.get('error') or 'EIA failed'}"
        state = "unavailable"
        ok = False
        samples = []
    return {"source": "eia", "ok": ok, "state": state, "message": message, "samples": samples}


def _source_has_good_samples(source: str) -> bool:
    """True when this source already has a good sample the desk can keep showing."""
    store = get_store()
    for spec in catalog().values():
        if spec.source != source:
            continue
        sample = store.latest(spec.tag, quality=QUALITY_GOOD)
        if sample is not None and sample.value is not None:
            return True
    return False


def _retain_last_good(feed: dict[str, Any]) -> dict[str, Any]:
    """
    A failed refresh must not blank a source that already has good samples.

    Health becomes ``stale`` and the previous points stay in the store.
    Unavailable is reserved for a source that has never stored a good sample.
    ``not_connected`` (no key) stays not connected.
    """
    state = str(feed.get("state") or "unavailable")
    if feed.get("ok") or state in {"ok", "synthetic", "not_connected"}:
        return feed
    source = str(feed.get("source") or "")
    if not source or not _source_has_good_samples(source):
        return feed
    kept = dict(feed)
    kept["state"] = "stale"
    kept["ok"] = False
    kept["retained"] = True
    prior = str(feed.get("message") or "").strip()
    kept["message"] = "refresh failed, showing last good"
    if prior:
        kept["error"] = prior
    kept["samples"] = []
    return kept


def _samples_from(feed: dict[str, Any]) -> list[TagSample]:
    if not feed.get("ok") and feed.get("state") != "synthetic":
        return []
    out: list[TagSample] = []
    for row in feed.get("samples") or []:
        moment = row.get("ts")
        number = _num(row.get("value"))
        if not isinstance(moment, datetime) or number is None:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        out.append(
            TagSample(
                tag=str(row["tag"]),
                ts_utc=moment.astimezone(timezone.utc),
                value=number,
                unit=str(row.get("unit") or ""),
                quality=str(row.get("quality") or QUALITY_GOOD),
                source=str(feed.get("source") or ""),
            )
        )
    return out


def _apply(feeds: list[dict[str, Any]], *, mode: str) -> dict[str, Any]:
    store = get_store()
    fetched = utc_now()
    if mode != "synthetic":
        feeds = [_retain_last_good(feed) for feed in feeds]
    health = []
    for feed in feeds:
        raw_state = str(feed.get("state") or "unavailable")
        health.append(
            {
                "source": feed["source"],
                "ok": bool(feed.get("ok")),
                "pull_state": str(feed.get("pull_state") or raw_state),
                "state": raw_state,
                "retained": bool(feed.get("retained")) or raw_state == "stale",
                "message": feed.get("message") or "",
                "fetched_at": fetched.isoformat(),
            }
        )
    samples: list[TagSample] = []
    for feed in feeds:
        samples.extend(_samples_from(feed))
    if mode == "synthetic":
        store.replace_quality(QUALITY_SYNTHETIC, samples)
    else:
        store.upsert(samples)
    store.set_health(health)
    store.set_mode(mode)
    store.mark_fetched(fetched)
    states = publish_feed_states(store, now=fetched)
    if mode != "synthetic":
        _write_desk_health_file(store, mode, now=fetched)
    _record_pull(feeds, states, samples, mode=mode, now=fetched)
    if mode != "synthetic":
        _update_signals(states, store, now=fetched)
    return summarize(now=fetched)


def _record_pull(
    feeds: list[dict[str, Any]],
    states: dict[str, str],
    samples: list[TagSample],
    *,
    mode: str,
    now: datetime,
) -> None:
    """One ingest audit record per pull: per-feed state, count, newest as-of. No values."""
    per_feed: dict[str, dict[str, Any]] = {}
    for feed in feeds:
        source = str(feed.get("source") or "")
        mine = [s for s in samples if s.source == source]
        newest = max((s.ts_utc for s in mine), default=None)
        per_feed[source] = {
            "pull_state": str(feed.get("pull_state") or feed.get("state") or ""),
            "state": states.get(source, ""),
            "samples": len(mine),
            "newest_as_of": newest,
            "message": str(feed.get("message") or "")[:300],
        }
    audit_record("ingest", "ingest", "pull", {"mode": mode, "feeds": per_feed}, now=now)


def _update_signals(states: dict[str, str], store: Any, *, now: datetime) -> None:
    """Raise and clear outage and grid signals; each change is an audit record."""
    try:
        change = get_tracker().update(states, store, now=now)
    except Exception as exc:  # noqa: BLE001 - signals must never stop a pull
        audit_record("system", "system", "signal_error", {"error": str(exc)}, now=now)
        return
    for signal in change["raised"]:
        audit_record("signal", "system", "raise", signal_to_dict(signal), now=now)
    for signal in change["cleared"]:
        audit_record("signal", "system", "clear", signal_to_dict(signal), now=now)


def refresh_signals(store: Any | None = None, *, now: datetime | None = None) -> None:
    """
    Re-check signals against the feed states at this moment.

    A pull updates signals, but a feed can age out between pulls. The desk
    calls this on every render so a feed that went stale since the last pull
    still raises its banner. Raises on a tracker failure, so the caller can
    say signals are unavailable rather than show an empty banner.
    """
    store = store or get_store()
    if store.mode() == "synthetic":
        return
    moment = now or utc_now()
    states = health_sources(store, now=moment)
    change = get_tracker().update(states, store, now=moment)
    for signal in change["raised"]:
        audit_record("signal", "system", "raise", signal_to_dict(signal), now=moment)
    for signal in change["cleared"]:
        audit_record("signal", "system", "clear", signal_to_dict(signal), now=moment)


def summarize(now: datetime | None = None) -> dict[str, Any]:
    store = get_store()
    moment = now or utc_now()
    mode = store.mode()
    quality = QUALITY_SYNTHETIC if mode == "synthetic" else QUALITY_GOOD
    latest: list[dict[str, Any]] = []
    states = health_sources(store, now=moment)
    for spec in catalog().values():
        state = str(states.get(spec.source) or "unavailable")
        sample = None
        # A number leaves the store only while its feed is ok and this tag's own
        # newest sample is inside the live window. One old hub on a fresh feed
        # reports stale with no value.
        if state == "ok":
            candidate = store.latest(spec.tag, quality=quality)
            as_of = None if candidate is None else candidate.ts_utc
            state = reading_state(spec.source, as_of, store=store, now=moment)
            if state == "ok":
                sample = candidate
        latest.append(
            {
                "tag": spec.tag,
                "unit": spec.unit,
                "source": spec.source,
                "state": state,
                "value": None if sample is None else sample.value,
                "ts_utc": None if sample is None else sample.ts_utc.isoformat(),
                "quality": None if sample is None else sample.quality,
                "key": spec.key,
                "cadence": spec.cadence,
            }
        )
    fetched = store.fetched_at()
    return {
        "fetched_at": None if fetched is None else fetched.isoformat(),
        "timezone": desk_timezone_name(),
        "mode": mode,
        "health": store.health(),
        "latest": latest,
    }


def health_file_document(store: Any, mode: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Health-file body. ``sources`` is ``health_sources``, the same map the chips use."""
    root = Path(__file__).resolve().parents[2]
    pid = os.getpid()
    pidfile = root / "logs" / "desk.pid"
    if pidfile.is_file():
        raw = pidfile.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            pid = int(raw)
    moment = now or utc_now()
    return {
        "timestamp": moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "port": int(os.getenv("DESK_PORT", "8501") or "8501"),
        "pid": pid,
        "http_status": 200,
        "mode": mode,
        "sources": health_sources(store, now=moment),
    }


def desk_health_path() -> Path:
    """Health file. ``OPENALPHA_DESK_HEALTH_PATH`` moves it off the repo logs."""
    raw = (os.getenv("OPENALPHA_DESK_HEALTH_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[2] / "logs" / "desk.health.json"


def _write_desk_health_file(
    store: Any,
    mode: str,
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> None:
    """Refresh the health file. No secrets. Best-effort; never raise."""
    try:
        target = path or desk_health_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = health_file_document(store, mode, now=now)
        target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 — health file must not take the desk down
        return


def _ercot_feed() -> dict[str, Any]:
    """Public hub prices plus PRC/EEA. A grid failure does not drop LMP samples."""
    prices = fetch_ercot_lmp()
    # If the in-process/cached series does not yet reach ~24h, pull one public MIS interval.
    try:
        from spire_reactor.tags.schema import ercot_lmp_tag

        store = get_store()
        tag = ercot_lmp_tag("HB_HOUSTON")
        latest = None
        stored = store.latest(tag)
        if stored is not None:
            latest = stored.ts_utc
        for row in prices.get("samples") or []:
            ts = row.get("ts")
            if row.get("tag") != tag or not isinstance(ts, datetime):
                continue
            moment = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
            if latest is None or moment > latest:
                latest = moment
        ago = (latest or utc_now()) - timedelta(hours=24)
        have = store.latest_at(tag, ago)
        in_payload = False
        for row in prices.get("samples") or []:
            ts = row.get("ts")
            if row.get("tag") != tag or not isinstance(ts, datetime):
                continue
            moment = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
            if moment <= ago:
                in_payload = True
                break
        if have is None and not in_payload:
            extra = backfill_ercot_around(ago)
            if extra:
                prices = dict(prices)
                prices["samples"] = list(prices.get("samples") or []) + extra
    except Exception:  # noqa: BLE001 — live prices still stand without the 24h point
        pass
    try:
        grid = fetch_ercot_grid()
    except Exception as exc:  # noqa: BLE001
        grid = {
            "ok": False,
            "source": "ercot-grid",
            "state": "unavailable",
            "message": f"daily-prc.json unavailable: {exc}",
            "reason": f"request failed: {exc}",
            "samples": [],
        }
    samples = list(prices.get("samples") or [])
    if grid.get("ok"):
        samples.extend(grid.get("samples") or [])
    message = str(prices.get("message") or "").strip()
    grid_msg = str(grid.get("message") or grid.get("reason") or "").strip()
    if grid_msg:
        message = f"{message}; {grid_msg}" if message else grid_msg
    out = dict(prices)
    out["samples"] = samples
    out["grid"] = grid
    out["message"] = message
    return out


def _pjm_feed(api_key: str) -> dict[str, Any]:

    if not api_key:
        return {
            "source": "pjm",
            "ok": False,
            "state": "not_connected",
            "message": "not connected",
            "samples": [],
        }
    return fetch_pjm_lmp(api_key=api_key)


def _register_builtin_connectors() -> None:
    """The four public feeds, then the file drop. Keys are read at pull time."""
    builtins = (
        registry.FunctionConnector("open-meteo", "public", lambda: _weather_feed(DEFAULT_LAT, DEFAULT_LON)),
        registry.FunctionConnector("eia", "public", lambda: _eia_feed(_saved_secret("eia", "api_key", "EIA_API_KEY"))),
        registry.FunctionConnector("ercot", "public", lambda: _ercot_feed()),
        registry.FunctionConnector("pjm", "public", lambda: _pjm_feed(_saved_secret("pjm", "api_key", "PJM_API_KEY"))),
        FileDropConnector(),
    )
    for connector in builtins:
        registry.register(connector, replace=True)


_register_builtin_connectors()


def _pull_feeds() -> list[dict[str, Any]]:
    """Every enabled connector, in registration order, checked against the feed contract."""
    enabled = [c for c in registry.connectors() if getattr(c, "enabled", lambda: True)()]
    return registry.pull_all(enabled)


def collect_public_desk() -> dict[str, Any]:
    """Fetch every public feed. Failed sources contribute no numbers."""
    with _PULL_LOCK:
        return _apply(_pull_feeds(), mode="live")


def synthetic_samples() -> list[TagSample]:
    """Offline sparkline. Values are arbitrary and must be shown as synthetic."""
    now = utc_now().replace(second=0, microsecond=0)
    samples: list[TagSample] = []
    for index, spec in enumerate(key_tags()):
        for step in range(8):
            moment = now - timedelta(minutes=15 * (7 - step))
            samples.append(
                TagSample(
                    tag=spec.tag,
                    ts_utc=moment,
                    value=round(20 + index + step * 0.25, 2),
                    unit=spec.unit,
                    quality=QUALITY_SYNTHETIC,
                    source="synthetic",
                )
            )
    return samples


def load_synthetic_desk() -> dict[str, Any]:
    """Replace the on-screen samples with a labeled synthetic set. Does not call feeds."""
    samples = synthetic_samples()
    feeds = []
    for source in ("open-meteo", "eia", "ercot", "pjm"):
        feeds.append(
            {
                "source": source,
                "ok": False,
                "state": "synthetic",
                "message": "synthetic offline sample — not a measurement",
                "samples": [
                    {
                        "tag": sample.tag,
                        "ts": sample.ts_utc,
                        "value": sample.value,
                        "unit": sample.unit,
                        "quality": sample.quality,
                    }
                    for sample in samples
                    if catalog()[sample.tag].source == source
                ],
            }
        )
    with _PULL_LOCK:
        return _apply(feeds, mode="synthetic")
