"""Shared feed-state definition and cross-surface agreement (chips, cards, store, health file)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from dashboard.cockpit import _feed_chip_html, _spec_card_html
from dashboard.setup_stage import _feed_chip as _sidebar_chip_html
from spire_reactor.ingest import desk_pull
from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    QUALITY_SYNTHETIC,
    eia_price_tag,
    ercot_lmp_tag,
    pjm_lmp_tag,
    spec_for,
    weather_tag,
)
from spire_reactor.tags.staleness import (
    FEED_STATES,
    FeedState,
    evaluate_all,
    evaluate_source,
    freshness_word,
    is_live,
    normalize_state,
)
from spire_reactor.tags.store import TagSample, TagStore

NOW = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)


def _sample(tag: str, ts: datetime, value: float, source: str, unit: str = "USD/MWh", quality: str = QUALITY_GOOD) -> TagSample:
    return TagSample(tag=tag, ts_utc=ts, value=value, unit=unit, quality=quality, source=source)


@pytest.mark.unit
def test_canonical_six_states_and_normalization():
    assert set(FEED_STATES) == {
        "ok",
        "stale",
        "retained",
        "unavailable",
        "not connected",
        "synthetic",
    }
    assert normalize_state("not_connected") == FeedState.NOT_CONNECTED
    assert normalize_state("not connected") == FeedState.NOT_CONNECTED
    assert normalize_state("live") == FeedState.OK
    assert normalize_state("retained") == FeedState.RETAINED
    assert normalize_state("bogus") == FeedState.UNAVAILABLE
    assert is_live(FeedState.OK) is True
    for non_live in (
        FeedState.STALE,
        FeedState.RETAINED,
        FeedState.UNAVAILABLE,
        FeedState.NOT_CONNECTED,
        FeedState.SYNTHETIC,
    ):
        assert is_live(non_live) is False


@pytest.mark.unit
def test_all_surfaces_agree_on_stale_dec1_eia_and_other_states(tmp_path: Path):
    store = TagStore()
    store.upsert(
        [
            _sample(weather_tag("TEMP_C"), NOW - timedelta(minutes=10), 22.0, "open-meteo", "degC"),
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=5), 34.5, "ercot", "USD/MWh"),
            _sample(eia_price_tag(), datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), 3.25, "eia", "USD/MMBtu"),
        ]
    )
    store.set_health(
        [
            {"source": "open-meteo", "ok": True, "state": "ok", "message": "Open-Meteo"},
            {"source": "ercot", "ok": False, "state": "retained", "retained": True, "message": "refresh failed, showing last good"},
            {"source": "eia", "ok": True, "state": "ok", "message": "EIA RNGWHHD"},
            {"source": "pjm", "ok": False, "state": "not_connected", "message": "not connected"},
        ]
    )

    evaluated = {row["source"]: row for row in evaluate_all(store=store, now=NOW)}
    assert evaluated["open-meteo"]["state"] == "ok"
    assert evaluated["ercot"]["state"] == "retained"
    assert evaluated["eia"]["state"] == "stale"
    assert evaluated["pjm"]["state"] == "not connected"

    # store.health_for agrees with evaluate_all
    for source in ("open-meteo", "ercot", "eia", "pjm"):
        health = store.health_for(source, now=NOW)
        assert health is not None
        assert health["state"] == evaluated[source]["state"]
        assert health["ok"] is (evaluated[source]["state"] == "ok")

    # logs/desk.health.json agrees with evaluate_all
    health_file = tmp_path / "desk.health.json"
    desk_pull._write_desk_health_file(store.health(now=NOW), "live", store=store, now=NOW, path=health_file)
    written = json.loads(health_file.read_text(encoding="utf-8"))
    assert written["sources"] == {
        "open-meteo": "ok",
        "ercot": "retained",
        "eia": "stale",
        "pjm": "not connected",
    }

    # Main status chips and sidebar chips agree
    assert "live" in _feed_chip_html(evaluated["open-meteo"])
    assert "retained" in _feed_chip_html(evaluated["ercot"])
    assert "stale" in _feed_chip_html(evaluated["eia"])
    assert "not connected" in _feed_chip_html(evaluated["pjm"])
    assert "retained" in _sidebar_chip_html(evaluated["ercot"])
    assert "stale" in _sidebar_chip_html(evaluated["eia"])
    assert "not connected" in _sidebar_chip_html(evaluated["pjm"])

    # Per-feed cards agree with chip/health states
    eia_card = _spec_card_html(spec_for(eia_price_tag()), store=store, now=NOW)
    ercot_card = _spec_card_html(spec_for(ercot_lmp_tag("HB_HOUSTON")), store=store, now=NOW)
    pjm_card = _spec_card_html(spec_for(pjm_lmp_tag("WESTERN HUB")), store=store, now=NOW)
    assert "stale" in eia_card
    assert "retained" in ercot_card
    assert "—" in pjm_card and "not connected" in pjm_card

    # summarize agrees and withholds numbers from non-live feeds
    summary = desk_pull.summarize(store=store, now=NOW)
    by_tag = {row["tag"]: row for row in summary["latest"]}
    assert by_tag[weather_tag("TEMP_C")]["state"] == "ok"
    assert by_tag[weather_tag("TEMP_C")]["value"] == 22.0
    assert by_tag[ercot_lmp_tag("HB_HOUSTON")]["state"] == "retained"
    assert by_tag[ercot_lmp_tag("HB_HOUSTON")]["value"] is None
    assert by_tag[eia_price_tag()]["state"] == "stale"
    assert by_tag[eia_price_tag()]["value"] is None
    assert by_tag[pjm_lmp_tag("WESTERN HUB")]["state"] == "not connected"
    assert by_tag[pjm_lmp_tag("WESTERN HUB")]["value"] is None


@pytest.mark.unit
def test_unavailable_and_synthetic_states_agree_across_surfaces(tmp_path: Path):
    store = TagStore()
    store.set_health(
        [
            {"source": "open-meteo", "ok": False, "state": "unavailable", "message": "HTTP 503"},
            {"source": "ercot", "ok": False, "state": "synthetic", "message": "synthetic"},
        ]
    )
    store.upsert(
        [
            _sample(
                ercot_lmp_tag("HB_HOUSTON"),
                NOW - timedelta(minutes=1),
                20.5,
                "synthetic",
                quality=QUALITY_SYNTHETIC,
            )
        ]
    )

    wx_eval = evaluate_source("open-meteo", store=store, now=NOW)
    ercot_eval = evaluate_source("ercot", store=store, now=NOW)
    assert wx_eval["state"] == "unavailable"
    assert ercot_eval["state"] == "synthetic"
    assert freshness_word(wx_eval) == "unavailable"
    assert freshness_word(ercot_eval) == "synthetic"
    assert store.health_for("open-meteo", now=NOW)["state"] == "unavailable"
    assert store.health_for("ercot", now=NOW)["state"] == "synthetic"

    wx_card = _spec_card_html(spec_for(weather_tag("TEMP_C")), store=store, now=NOW)
    assert "—" in wx_card and "unavailable" in wx_card
    ercot_card = _spec_card_html(spec_for(ercot_lmp_tag("HB_HOUSTON")), store=store, now=NOW)
    assert "SYNTHETIC" in ercot_card

    health_file = tmp_path / "desk.health.json"
    desk_pull._write_desk_health_file(store.health(now=NOW), "synthetic", store=store, now=NOW, path=health_file)
    written = json.loads(health_file.read_text(encoding="utf-8"))
    assert written["sources"]["open-meteo"] == "unavailable"
    assert written["sources"]["ercot"] == "synthetic"


@pytest.mark.unit
def test_apply_retains_last_good_and_writes_evaluated_desk_health(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    store = TagStore()
    monkeypatch.setattr(desk_pull, "get_store", lambda: store)
    monkeypatch.setattr(desk_pull, "utc_now", lambda: NOW)
    health_file = tmp_path / "desk.health.json"
    monkeypatch.setenv("OPENALPHA_DESK_HEALTH_PATH", str(health_file))

    # First pull: ERCOT fresh, EIA returns Dec 1 (stale on Dec 8), Weather fresh, PJM not connected.
    desk_pull._apply(
        [
            {
                "source": "open-meteo",
                "ok": True,
                "state": "ok",
                "message": "Open-Meteo",
                "samples": [{"tag": weather_tag("TEMP_C"), "ts": NOW - timedelta(minutes=5), "value": 20.0, "unit": "degC"}],
            },
            {
                "source": "ercot",
                "ok": True,
                "state": "ok",
                "message": "ERCOT",
                "samples": [{"tag": ercot_lmp_tag("HB_HOUSTON"), "ts": NOW - timedelta(minutes=2), "value": 31.0, "unit": "USD/MWh"}],
            },
            {
                "source": "eia",
                "ok": True,
                "state": "ok",
                "message": "EIA",
                "samples": [{"tag": eia_price_tag(), "ts": datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), "value": 3.25, "unit": "USD/MMBtu"}],
            },
            {"source": "pjm", "ok": False, "state": "not_connected", "message": "not connected", "samples": []},
        ],
        mode="live",
    )
    first = json.loads(health_file.read_text(encoding="utf-8"))
    assert first["sources"] == {
        "open-meteo": "ok",
        "ercot": "ok",
        "eia": "stale",
        "pjm": "not connected",
    }

    # Second pull: ERCOT refresh fails; last good is retained instead of blanked or falsely ok.
    desk_pull._apply(
        [
            {
                "source": "open-meteo",
                "ok": True,
                "state": "ok",
                "message": "Open-Meteo",
                "samples": [{"tag": weather_tag("TEMP_C"), "ts": NOW - timedelta(minutes=1), "value": 21.0, "unit": "degC"}],
            },
            {"source": "ercot", "ok": False, "state": "unavailable", "message": "HTTP 502", "samples": []},
            {"source": "eia", "ok": False, "state": "unavailable", "message": "timeout", "samples": []},
            {"source": "pjm", "ok": False, "state": "not_connected", "message": "not connected", "samples": []},
        ],
        mode="live",
    )
    second = json.loads(health_file.read_text(encoding="utf-8"))
    assert second["sources"] == {
        "open-meteo": "ok",
        "ercot": "retained",
        "eia": "retained",
        "pjm": "not connected",
    }
    assert store.health_for("ercot", now=NOW)["state"] == "retained"
    assert evaluate_source("ercot", store=store, now=NOW)["state"] == "retained"


@pytest.mark.unit
def test_cutoff_boundaries_for_ercot_weather_and_eia():
    store = TagStore()
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "open-meteo", "ok": True, "state": "ok"},
            {"source": "eia", "ok": True, "state": "ok"},
        ]
    )
    # ERCOT: 15m exact is ok, 15m+1s is stale (amber), 60m+1s is stale (red)
    store.upsert([_sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=15), 30.0, "ercot")])
    assert evaluate_source("ercot", store=store, now=NOW)["state"] == "ok"
    assert evaluate_source("ercot", store=store, now=NOW + timedelta(seconds=1))["state"] == "stale"
    assert evaluate_source("ercot", store=store, now=NOW + timedelta(seconds=1))["freshness"] == "amber"
    assert evaluate_source("ercot", store=store, now=NOW + timedelta(minutes=46))["freshness"] == "red"

    # EIA: Friday Dec 4 on Tuesday Dec 8 is 2 business days (ok); Dec 1 is 5 business days (stale)
    store.upsert([_sample(eia_price_tag(), datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc), 3.1, "eia", "USD/MMBtu")])
    assert evaluate_source("eia", store=store, now=NOW)["state"] == "ok"
    assert evaluate_source("eia", store=store, now=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))["state"] == "stale"
