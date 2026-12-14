"""
Outage and grid signals for the desk.

``SignalTracker.update`` takes the canonical feed states for one render (from
``tags/staleness.health_sources``) and the tag store, compares them with the
last update, and returns what changed. It raises:

  feed_down          a feed that was ok is now unavailable        (alert)
  feed_stale         a feed that was ok is now stale or retained  (watch)
  feed_recovered     a feed with an open feed signal is ok again  (info)
  grid_eea           ERCOT EEA level is 1 or higher               (alert)
  grid_reserves_low  ERCOT PRC is under the watch or alert line   (watch/alert)

A feed signal needs a change from ``ok``: a feed with no key or no first
sample shows on its chip, not as an alert. Last states persist, so a desk
restarted during an outage still raises it.

Grid signals are read only while the ERCOT feed is ok, so a stale reading
never raises or clears one. ``not connected`` and ``synthetic`` feeds raise
nothing: no key is a setup choice, and synthetic is labeled on screen.

Default PRC lines follow ERCOT's public EEA procedure: a watch below
3,000 MW and EEA level 1 below 2,500 MW. Set ``ERCOT_PRC_WATCH_MW`` and
``ERCOT_PRC_ALERT_MW`` if ERCOT changes them.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from spire_reactor.contracts import Signal
from spire_reactor.tags.schema import ercot_eea_tag, ercot_prc_tag

FEED_FAMILY = "feed"
_DOWN = {"unavailable"}
_STALE = {"stale", "retained"}
_QUIET = {"not connected", "synthetic"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def prc_lines() -> tuple[float, float]:
    """(watch_mw, alert_mw). Alert is never above watch."""
    watch = _env_float("ERCOT_PRC_WATCH_MW", 3000.0)
    alert = min(watch, _env_float("ERCOT_PRC_ALERT_MW", 2500.0))
    return watch, alert


def signals_path() -> Path:
    raw = (os.getenv("OPENALPHA_SIGNALS_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[1] / "logs" / "signals.json"


def _feed_label(source: str) -> str:
    return {"open-meteo": "Weather", "eia": "EIA", "ercot": "ERCOT", "pjm": "PJM"}.get(source, source)


def _utc(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(timezone.utc)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def signal_to_dict(signal: Signal) -> dict[str, Any]:
    row = asdict(signal)
    row["since_utc"] = signal.since_utc.isoformat()
    return row


def signal_from_dict(row: dict[str, Any]) -> Signal | None:
    try:
        since = datetime.fromisoformat(str(row["since_utc"]))
        return Signal(
            source=str(row["source"]),
            kind=str(row["kind"]),
            severity=str(row["severity"]),
            since_utc=_utc(since),
            message=str(row["message"]),
            evidence=dict(row.get("evidence") or {}),
        )
    except (KeyError, TypeError, ValueError):
        return None


class SignalTracker:
    """
    Holds the last feed states and the open signals. One per process.

    ``path`` persists both, so a restart does not re-raise a signal that was
    already shown. ``None`` keeps everything in memory (tests).
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._states: dict[str, str] = {}
        self._open: dict[tuple[str, str], Signal] = {}
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        states = payload.get("states")
        if isinstance(states, dict):
            self._states = {str(k): str(v) for k, v in states.items()}
        for row in payload.get("open") or []:
            if isinstance(row, dict):
                signal = signal_from_dict(row)
                if signal is not None:
                    self._open[self._key(signal)] = signal

    def _save(self) -> None:
        if self.path is None:
            return
        payload = {"states": self._states, "open": [signal_to_dict(s) for s in self._open.values()]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    # -- state -------------------------------------------------------------

    @staticmethod
    def _key(signal: Signal) -> tuple[str, str]:
        family = FEED_FAMILY if signal.kind.startswith("feed_") else signal.kind
        return signal.source, family

    def open_signals(self) -> list[Signal]:
        """Signals still in force, most severe first, then oldest first."""
        rank = {"alert": 0, "watch": 1, "info": 2}
        with self._lock:
            items = [s for s in self._open.values() if s.kind != "feed_recovered"]
        return sorted(items, key=lambda s: (rank.get(s.severity, 3), s.since_utc))

    def update(
        self,
        states: dict[str, str],
        store: Any,
        *,
        now: datetime | None = None,
    ) -> dict[str, list[Signal]]:
        """
        Compare this render's feed states with the last one.

        Returns ``{"raised": [...], "cleared": [...]}``. A raised
        ``feed_recovered`` also clears that feed's open signal.
        """
        moment = _utc(now)
        raised: list[Signal] = []
        cleared: list[Signal] = []
        with self._lock:
            for source, state in states.items():
                before = self._states.get(source)
                self._states[source] = state
                key = (source, FEED_FAMILY)
                current = self._open.get(key)
                if state in _QUIET:
                    if current is not None:
                        cleared.append(self._open.pop(key))
                    continue
                if state == "ok":
                    if current is not None:
                        cleared.append(self._open.pop(key))
                        raised.append(
                            Signal(
                                source=source,
                                kind="feed_recovered",
                                severity="info",
                                since_utc=moment,
                                message=f"{_feed_label(source)} feed is back (ok).",
                                evidence={"previous": current.kind, "down_since": current.since_utc.isoformat()},
                            )
                        )
                    continue
                kind = "feed_down" if state in _DOWN else "feed_stale" if state in _STALE else ""
                if not kind:
                    continue
                if current is not None and current.kind == kind:
                    continue
                if current is None and before != "ok":
                    # Only a change from ok is an outage. A feed that has never
                    # been ok here (no key yet, first boot) shows on its chip,
                    # not as an alert banner.
                    continue
                signal = Signal(
                    source=source,
                    kind=kind,
                    severity="alert" if kind == "feed_down" else "watch",
                    since_utc=moment if current is None else current.since_utc,
                    message=f"{_feed_label(source)} feed is {state}; no current reading.",
                    evidence={"state": state, "previous_state": before},
                )
                self._open[key] = signal
                raised.append(signal)

            if states.get("ercot") == "ok":
                self._grid(store, moment, raised, cleared)
            self._save()
        return {"raised": raised, "cleared": cleared}

    def _grid(self, store: Any, moment: datetime, raised: list[Signal], cleared: list[Signal]) -> None:
        eea = store.latest(ercot_eea_tag())
        if eea is not None and eea.value is not None:
            key = ("ercot-grid", "grid_eea")
            level = int(eea.value)
            current = self._open.get(key)
            if level >= 1:
                if current is None or current.evidence.get("level") != level:
                    signal = Signal(
                        source="ercot-grid",
                        kind="grid_eea",
                        severity="alert",
                        since_utc=moment if current is None else current.since_utc,
                        message=f"ERCOT Energy Emergency Alert level {level} (public PRC dashboard).",
                        evidence={"tag": eea.tag, "value": level, "level": level, "as_of": eea.ts_utc.isoformat()},
                    )
                    self._open[key] = signal
                    raised.append(signal)
            elif current is not None:
                cleared.append(self._open.pop(key))

        prc = store.latest(ercot_prc_tag())
        if prc is not None and prc.value is not None:
            key = ("ercot-grid", "grid_reserves_low")
            watch, alert = prc_lines()
            value = float(prc.value)
            severity = "alert" if value < alert else "watch" if value < watch else ""
            current = self._open.get(key)
            if severity:
                if current is None or current.severity != severity:
                    line = alert if severity == "alert" else watch
                    signal = Signal(
                        source="ercot-grid",
                        kind="grid_reserves_low",
                        severity=severity,
                        since_utc=moment if current is None else current.since_utc,
                        message=f"ERCOT reserves (PRC) {value:,.0f} MW, under the {line:,.0f} MW line.",
                        evidence={"tag": prc.tag, "value": value, "line_mw": line, "as_of": prc.ts_utc.isoformat()},
                    )
                    self._open[key] = signal
                    raised.append(signal)
            elif current is not None:
                cleared.append(self._open.pop(key))


_TRACKER: SignalTracker | None = None
_TRACKER_PATH: Path | None = None
_TRACKER_LOCK = threading.Lock()


def get_tracker() -> SignalTracker:
    global _TRACKER, _TRACKER_PATH
    wanted = signals_path()
    with _TRACKER_LOCK:
        if _TRACKER is None or _TRACKER_PATH != wanted:
            _TRACKER = SignalTracker(wanted)
            _TRACKER_PATH = wanted
        return _TRACKER
