"""Step 2 review: per-tag summarize, future samples, render-time signals, banner errors."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from spire_reactor.audit import get_audit_log
from spire_reactor.ingest import desk_pull
from spire_reactor.signals import get_tracker
from spire_reactor.tags import staleness
from spire_reactor.tags.schema import ercot_lmp_tag
from spire_reactor.tags.store import TagSample, TagStore

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)


def _ercot_store(tmp_path: Path, hubs: dict[str, datetime]) -> TagStore:
    store = TagStore(cache_path=tmp_path / "store.json")
    store.upsert(
        [TagSample(ercot_lmp_tag(hub), at, 30.0, "USD/MWh", "good", "ercot") for hub, at in hubs.items()]
    )
    store.set_health([{"source": "ercot", "ok": True, "pull_state": "ok", "state": "ok"}])
    return store


def test_summarize_reports_an_old_hub_as_stale_with_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _ercot_store(
        tmp_path, {"HB_HOUSTON": NOW - timedelta(minutes=5), "HB_WEST": NOW - timedelta(hours=3)}
    )
    monkeypatch.setattr(desk_pull, "get_store", lambda: store)
    rows = {r["tag"]: r for r in desk_pull.summarize(now=NOW)["latest"]}
    fresh, old = rows[ercot_lmp_tag("HB_HOUSTON")], rows[ercot_lmp_tag("HB_WEST")]
    assert fresh["state"] == "ok" and fresh["value"] == 30.0
    assert old["state"] == "stale" and old["value"] is None and old["ts_utc"] is None


@pytest.mark.parametrize("source", ["ercot", "open-meteo", "eia", "unknown-feed"])
def test_future_samples_are_not_current(source: str) -> None:
    assert not staleness.sample_is_current(source, NOW + timedelta(hours=2), NOW)
    assert staleness.freshness_for(source, NOW + timedelta(hours=2), NOW)[0] == "red"


def test_small_clock_skew_is_tolerated() -> None:
    assert staleness.sample_is_current("ercot", NOW + timedelta(minutes=5), NOW)


def test_future_sample_does_not_make_a_feed_ok(tmp_path: Path) -> None:
    store = _ercot_store(tmp_path, {"HB_HOUSTON": NOW + timedelta(days=1)})
    assert staleness.resolve_feed_state("ercot", store=store, now=NOW) == "stale"


def test_refresh_signals_raises_a_feed_that_aged_out_between_pulls(tmp_path: Path) -> None:
    store = _ercot_store(tmp_path, {"HB_HOUSTON": NOW - timedelta(minutes=5)})
    desk_pull.refresh_signals(store, now=NOW)  # ok at the pull
    assert get_tracker().open_signals() == []
    desk_pull.refresh_signals(store, now=NOW + timedelta(minutes=30))  # no pull since
    [signal] = get_tracker().open_signals()
    assert (signal.source, signal.kind, signal.severity) == ("ercot", "feed_stale", "watch")
    raised = [r for r in get_audit_log().records() if r["kind"] == "signal"]
    assert raised[-1]["action"] == "raise" and raised[-1]["detail"]["kind"] == "feed_stale"


def test_refresh_signals_skips_synthetic(tmp_path: Path) -> None:
    store = _ercot_store(tmp_path, {"HB_HOUSTON": NOW - timedelta(hours=5)})
    store.set_mode("synthetic")
    get_tracker().update({"ercot": "ok"}, store, now=NOW)
    desk_pull.refresh_signals(store, now=NOW)
    assert get_tracker().open_signals() == []


def test_banner_says_signals_are_unavailable_when_the_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dashboard.cockpit as cockpit

    shown: list[tuple[str, str]] = []

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("tracker file unreadable")

    monkeypatch.setattr(cockpit, "refresh_signals", boom)
    monkeypatch.setattr(cockpit.st, "warning", lambda text: shown.append(("warning", text)))
    monkeypatch.setattr(cockpit.st, "error", lambda text: shown.append(("error", text)))
    cockpit._signal_banner()
    assert shown and shown[0][0] == "warning" and shown[0][1].startswith("Signals unavailable")
