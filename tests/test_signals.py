"""Outage and grid signals from feed-state changes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from spire_reactor.signals import SignalTracker, describe, prc_lines
from spire_reactor.tags.schema import catalog, ercot_eea_tag, ercot_prc_tag
from spire_reactor.tags.store import TagSample, TagStore

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)


def _kinds(change: dict) -> list[tuple[str, str, str]]:
    return [(s.source, s.kind, s.severity) for s in change["raised"]]


def _grid_store(*, eea: float | None = None, prc: float | None = None) -> TagStore:
    store = TagStore()
    rows = []
    if eea is not None:
        rows.append(TagSample(ercot_eea_tag(), T0, eea, "level", "good", "ercot"))
    if prc is not None:
        rows.append(TagSample(ercot_prc_tag(), T0, prc, "MW", "good", "ercot"))
    store.upsert(rows)
    return store


def _feed_store(source: str, at: datetime) -> TagStore:
    """A store whose newest good key sample for ``source`` is at ``at``."""
    spec = next(s for s in catalog().values() if s.source == source and s.key)
    store = TagStore()
    store.upsert([TagSample(spec.tag, at, 1.0, spec.unit, "good", source)])
    return store


def test_ok_to_unavailable_raises_feed_down_alert() -> None:
    tracker = SignalTracker()
    tracker.update({"ercot": "ok"}, TagStore(), now=T0)
    change = tracker.update({"ercot": "unavailable"}, TagStore(), now=T0 + timedelta(minutes=1))
    assert _kinds(change) == [("ercot", "feed_down", "alert")]
    assert "ERCOT feed is unavailable" in change["raised"][0].message


@pytest.mark.parametrize("state", ["stale", "retained"])
def test_ok_to_stale_raises_watch(state: str) -> None:
    tracker = SignalTracker()
    store = _feed_store("eia", T0 - timedelta(days=4))  # past amber, inside red
    tracker.update({"eia": "ok"}, store, now=T0)
    change = tracker.update({"eia": state}, store, now=T0)
    assert _kinds(change) == [("eia", "feed_stale", "watch")]
    assert "last good reading 4d ago" in change["raised"][0].message


def test_stale_escalates_to_alert_past_the_red_cutoff() -> None:
    tracker = SignalTracker()
    store = _feed_store("ercot", T0 - timedelta(minutes=30))  # amber for ERCOT
    tracker.update({"ercot": "ok"}, store, now=T0 - timedelta(minutes=10))
    first = tracker.update({"ercot": "stale"}, store, now=T0)
    assert _kinds(first) == [("ercot", "feed_stale", "watch")]
    later = T0 + timedelta(hours=2)  # last good is now 2h30m old, past the 60 min red line
    second = tracker.update({"ercot": "stale"}, store, now=later)
    assert _kinds(second) == [("ercot", "feed_stale", "alert")]
    signal = second["raised"][0]
    assert signal.since_utc == T0  # escalation keeps the first since
    assert "last good reading 2h 30m ago" in signal.message
    # Same band again does not re-raise.
    assert tracker.update({"ercot": "stale"}, store, now=later + timedelta(minutes=1))["raised"] == []


def test_banner_line_names_the_age_at_render_time() -> None:
    tracker = SignalTracker()
    store = _feed_store("ercot", T0 - timedelta(minutes=30))
    tracker.update({"ercot": "ok"}, store, now=T0 - timedelta(minutes=10))
    signal = tracker.update({"ercot": "stale"}, store, now=T0)["raised"][0]
    assert describe(signal, T0 + timedelta(minutes=15)) == "ERCOT feed is stale; last good reading 45 min ago."


def test_same_state_does_not_re_raise() -> None:
    tracker = SignalTracker()
    tracker.update({"ercot": "ok"}, TagStore(), now=T0)
    tracker.update({"ercot": "unavailable"}, TagStore(), now=T0)
    assert tracker.update({"ercot": "unavailable"}, TagStore(), now=T0)["raised"] == []


def test_never_ok_feed_raises_nothing() -> None:
    # No key yet or first boot: the chip shows it; no alert banner.
    tracker = SignalTracker()
    assert tracker.update({"eia": "unavailable"}, TagStore(), now=T0)["raised"] == []


def test_restart_during_outage_still_raises(tmp_path: Path) -> None:
    path = tmp_path / "signals.json"
    SignalTracker(path).update({"ercot": "ok"}, TagStore(), now=T0)
    change = SignalTracker(path).update({"ercot": "unavailable"}, TagStore(), now=T0)
    assert [s.kind for s in change["raised"]] == ["feed_down"]


def test_recovery_clears_and_reports() -> None:
    tracker = SignalTracker()
    tracker.update({"ercot": "ok"}, TagStore(), now=T0)
    tracker.update({"ercot": "unavailable"}, TagStore(), now=T0)
    change = tracker.update({"ercot": "ok"}, TagStore(), now=T0 + timedelta(minutes=5))
    assert _kinds(change) == [("ercot", "feed_recovered", "info")]
    assert [s.kind for s in change["cleared"]] == ["feed_down"]
    assert tracker.open_signals() == []


def test_stale_then_down_keeps_the_first_since() -> None:
    tracker = SignalTracker()
    tracker.update({"ercot": "ok"}, TagStore(), now=T0)
    tracker.update({"ercot": "stale"}, TagStore(), now=T0 + timedelta(minutes=20))
    change = tracker.update({"ercot": "unavailable"}, TagStore(), now=T0 + timedelta(minutes=70))
    assert _kinds(change) == [("ercot", "feed_down", "alert")]
    assert change["raised"][0].since_utc == T0 + timedelta(minutes=20)


@pytest.mark.parametrize("state", ["not connected", "synthetic"])
def test_quiet_states_raise_nothing(state: str) -> None:
    tracker = SignalTracker()
    assert tracker.update({"pjm": state}, TagStore(), now=T0)["raised"] == []


def test_open_signals_persist_across_restart(tmp_path: Path) -> None:
    path = tmp_path / "signals.json"
    first = SignalTracker(path)
    first.update({"ercot": "ok"}, TagStore(), now=T0)
    first.update({"ercot": "unavailable"}, TagStore(), now=T0)
    again = SignalTracker(path)
    assert [s.kind for s in again.open_signals()] == ["feed_down"]
    assert again.update({"ercot": "unavailable"}, TagStore(), now=T0)["raised"] == []


def test_eea_level_raises_and_clears() -> None:
    tracker = SignalTracker()
    change = tracker.update({"ercot": "ok"}, _grid_store(eea=1), now=T0)
    assert _kinds(change) == [("ercot-grid", "grid_eea", "alert")]
    assert change["raised"][0].evidence["level"] == 1
    cleared = tracker.update({"ercot": "ok"}, _grid_store(eea=0), now=T0)
    assert [s.kind for s in cleared["cleared"]] == ["grid_eea"]


@pytest.mark.parametrize(
    ("prc", "expected"),
    [
        (3500.0, []),
        (2800.0, [("ercot-grid", "grid_reserves_low", "watch")]),
        (2400.0, [("ercot-grid", "grid_reserves_low", "alert")]),
    ],
)
def test_reserve_lines(prc: float, expected: list) -> None:
    assert prc_lines() == (3000.0, 2500.0)
    assert _kinds(SignalTracker().update({"ercot": "ok"}, _grid_store(prc=prc), now=T0)) == expected


def test_reserve_lines_follow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERCOT_PRC_WATCH_MW", "4000")
    monkeypatch.setenv("ERCOT_PRC_ALERT_MW", "5000")
    assert prc_lines() == (4000.0, 4000.0)


def test_grid_is_ignored_while_ercot_is_not_ok() -> None:
    tracker = SignalTracker()
    tracker.update({"ercot": "ok"}, _grid_store(eea=2), now=T0)
    change = tracker.update({"ercot": "stale"}, _grid_store(eea=0), now=T0)
    # A stale reading neither raises nor clears a grid signal.
    assert ("ercot-grid", "grid_eea") not in [(s.source, s.kind) for s in change["cleared"]]
    assert any(s.kind == "grid_eea" for s in tracker.open_signals())
