"""Derived cards (heat rate and Houston-North spread) refuse stale or non-live inputs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from dashboard.cockpit import _gas_cards_html
from spire_reactor.tags.derived import (
    houston_north_spread,
    houston_north_spread_at,
    implied_heat_rate,
    implied_heat_rate_at,
)
from spire_reactor.tags.schema import QUALITY_GOOD, QUALITY_SYNTHETIC, eia_price_tag, ercot_lmp_tag
from spire_reactor.tags.store import TagSample, TagStore

NOW = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)


def _sample(tag: str, ts: datetime, value: float, source: str, unit: str = "USD/MWh", quality: str = QUALITY_GOOD) -> TagSample:
    return TagSample(tag=tag, ts_utc=ts, value=value, unit=unit, quality=quality, source=source)


def _live_store() -> TagStore:
    store = TagStore()
    store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=3), 35.0, "ercot"),
            _sample(ercot_lmp_tag("HB_NORTH"), NOW - timedelta(minutes=3), 30.0, "ercot"),
            _sample(eia_price_tag(), datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc), 3.5, "eia", "USD/MMBtu"),
        ]
    )
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "eia", "ok": True, "state": "ok"},
        ]
    )
    return store


@pytest.mark.unit
def test_derived_cards_compute_when_all_inputs_are_live():
    store = _live_store()
    heat = implied_heat_rate(store=store, now=NOW)
    spread = houston_north_spread(store=store, now=NOW)
    assert heat["ok"] is True
    assert heat["value"] == pytest.approx(10.0)
    assert spread["ok"] is True
    assert spread["value"] == pytest.approx(5.0)

    _henry_card, heat_card, spread_card = _gas_cards_html(store=store, now=NOW)
    assert "10.00 MMBtu/MWh" in heat_card
    assert "5.00 USD/MWh" in spread_card


@pytest.mark.unit
def test_heat_rate_shows_dash_and_names_stale_dec1_eia():
    store = TagStore()
    store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=3), 35.0, "ercot"),
            _sample(ercot_lmp_tag("HB_NORTH"), NOW - timedelta(minutes=3), 30.0, "ercot"),
            _sample(eia_price_tag(), datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), 3.5, "eia", "USD/MMBtu"),
        ]
    )
    # Raw pull succeeded for both, but Dec 1 EIA is stale on Dec 8.
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "eia", "ok": True, "state": "ok"},
        ]
    )
    heat = implied_heat_rate(store=store, now=NOW)
    assert heat["ok"] is False
    assert heat["value"] is None
    assert "Henry Hub" in heat["stale"]
    assert "Henry Hub" in heat["reason"]
    assert "stale" in heat["reason"]

    # Spread is unaffected because both ERCOT hubs are live.
    spread = houston_north_spread(store=store, now=NOW)
    assert spread["ok"] is True
    assert spread["value"] == pytest.approx(5.0)

    _henry_card, heat_card, spread_card = _gas_cards_html(store=store, now=NOW)
    assert "—" in heat_card
    assert "10.00" not in heat_card
    assert "Henry Hub" in heat_card
    assert "stale" in heat_card
    assert "5.00 USD/MWh" in spread_card


@pytest.mark.unit
def test_spread_shows_dash_and_names_single_stale_hub():
    store = TagStore()
    store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 35.0, "ercot"),
            _sample(ercot_lmp_tag("HB_NORTH"), NOW - timedelta(minutes=30), 30.0, "ercot"),
            _sample(eia_price_tag(), datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc), 3.5, "eia", "USD/MMBtu"),
        ]
    )
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "eia", "ok": True, "state": "ok"},
        ]
    )
    spread = houston_north_spread(store=store, now=NOW)
    assert spread["ok"] is False
    assert spread["value"] is None
    assert spread["stale"] == ["North LMP"]
    assert "North LMP" in spread["reason"] and "stale" in spread["reason"]

    _henry_card, heat_card, spread_card = _gas_cards_html(store=store, now=NOW)
    assert "10.00 MMBtu/MWh" in heat_card
    assert "—" in spread_card
    assert "5.00" not in spread_card
    assert "North LMP" in spread_card
    assert "stale" in spread_card


@pytest.mark.unit
def test_derived_cards_refuse_retained_and_synthetic_feeds():
    store = _live_store()
    store.set_health(
        [
            {"source": "ercot", "ok": False, "state": "retained", "retained": True},
            {"source": "eia", "ok": True, "state": "ok"},
        ]
    )
    heat = implied_heat_rate(store=store, now=NOW)
    spread = houston_north_spread(store=store, now=NOW)
    assert heat["ok"] is False and heat["value"] is None
    assert "Houston LMP" in heat["reason"] and "retained" in heat["reason"]
    assert spread["ok"] is False and spread["value"] is None
    assert "Houston LMP" in spread["reason"] and "North LMP" in spread["reason"]

    _henry_card, heat_card, spread_card = _gas_cards_html(store=store, now=NOW)
    assert "—" in heat_card and "Houston LMP" in heat_card
    assert "—" in spread_card and "Houston LMP" in spread_card and "North LMP" in spread_card

    # Synthetic mode must not emit derived numbers either.
    synth_store = TagStore()
    synth_store.set_mode("synthetic")
    synth_store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW, 25.0, "synthetic", quality=QUALITY_SYNTHETIC),
            _sample(ercot_lmp_tag("HB_NORTH"), NOW, 20.0, "synthetic", quality=QUALITY_SYNTHETIC),
            _sample(eia_price_tag(), NOW, 2.5, "synthetic", "USD/MMBtu", quality=QUALITY_SYNTHETIC),
        ]
    )
    synth_store.set_health(
        [
            {"source": "ercot", "ok": False, "state": "synthetic"},
            {"source": "eia", "ok": False, "state": "synthetic"},
        ]
    )
    assert implied_heat_rate(store=synth_store, quality=QUALITY_SYNTHETIC, now=NOW)["ok"] is False
    assert houston_north_spread(store=synth_store, quality=QUALITY_SYNTHETIC, now=NOW)["ok"] is False


@pytest.mark.unit
def test_derived_at_functions_reject_stale_historical_inputs():
    store = _live_store()
    at = NOW
    assert implied_heat_rate_at(at, store=store) == pytest.approx(10.0)
    assert houston_north_spread_at(at, store=store) == pytest.approx(5.0)

    # 30 minutes later with no newer ERCOT tick -> both derived *_at return None.
    later = NOW + timedelta(minutes=30)
    assert implied_heat_rate_at(later, store=store) is None
    assert houston_north_spread_at(later, store=store) is None
