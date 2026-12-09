"""Chips, derived cards, the health file, and the desk query share one feed state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from spire_reactor.ingest.desk_pull import health_file_document
from spire_reactor.ingest.ercot_lmp import _samples_from_csv, _samples_from_dashboard
from spire_reactor.model.ollama_desk import system_prompt
from spire_reactor.tags.derived import houston_north_spread, implied_heat_rate
from spire_reactor.tags.schema import eia_price_tag, ercot_lmp_tag, format_desk_clock
from spire_reactor.tags.staleness import (
    FEED_STATES,
    evaluate_source,
    freshness_word,
    resolve_feed_state,
)
from spire_reactor.tags.store import QUALITY_GOOD, TagSample, TagStore

HENRY = 4.25
HOUSTON = 40.0
NORTH = 25.0


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _sample(tag: str, source: str, moment: datetime, value: float) -> TagSample:
    return TagSample(
        tag=tag,
        ts_utc=moment,
        value=value,
        unit="USD/MWh",
        quality=QUALITY_GOOD,
        source=source,
    )


def _health(source: str, pull: str, *, retained: bool = False) -> dict:
    return {
        "source": source,
        "ok": pull == "ok",
        "pull_state": pull,
        "state": pull,
        "retained": retained,
        "message": pull,
        "fetched_at": _now().isoformat(),
    }


def _desk(*, eia_pull: str = "ok", ercot_pull: str = "ok", eia_at: datetime, ercot_at: datetime) -> TagStore:
    store = TagStore()
    store.set_mode("live")
    store.set_health(
        [
            _health("eia", eia_pull),
            _health("ercot", ercot_pull, retained=ercot_pull == "stale"),
            _health("open-meteo", "unavailable"),
            _health("pjm", "not_connected"),
        ]
    )
    store.upsert(
        [
            _sample(eia_price_tag(), "eia", eia_at, HENRY),
            _sample(ercot_lmp_tag("HB_HOUSTON"), "ercot", ercot_at, HOUSTON),
            _sample(ercot_lmp_tag("HB_NORTH"), "ercot", ercot_at, NORTH),
        ]
    )
    return store


@pytest.mark.unit
def test_feed_states_are_defined_once():
    assert FEED_STATES == ("ok", "stale", "retained", "unavailable", "not connected", "synthetic")


@pytest.mark.unit
def test_stale_eia_print_does_not_reach_the_heat_rate_or_the_query():
    now = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
    store = _desk(
        eia_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        ercot_at=now - timedelta(minutes=5),
    )
    eia = evaluate_source("eia", store=store, now=now)
    ercot = evaluate_source("ercot", store=store, now=now)
    document = health_file_document(store, "live", now=now)
    assert freshness_word(eia) == "stale"
    assert eia["state"] == document["sources"]["eia"] == resolve_feed_state("eia", store=store, now=now)
    assert ercot["state"] == document["sources"]["ercot"] == "ok"
    heat = implied_heat_rate(store=store, now=now)
    assert heat["ok"] is False
    assert heat["value"] is None
    assert heat["value"] != HOUSTON / HENRY
    assert "Henry Hub stale" in heat["missing"]
    spread = houston_north_spread(store=store, now=now)
    assert spread["ok"] is True
    assert spread["value"] == pytest.approx(HOUSTON - NORTH)
    gas = store.latest_pi_tag(eia_price_tag(), now=now)
    assert gas["source_state"] == "stale"
    assert gas["aggregate_value"] is None
    assert gas["points"] == []
    assert "not current" in gas["message"]
    price = store.latest_pi_tag(ercot_lmp_tag("HB_HOUSTON"), now=now)
    assert price["source_state"] == "ok"
    assert price["aggregate_value"] == pytest.approx(HOUSTON)


@pytest.mark.unit
def test_retained_prices_do_not_fill_the_spread_or_the_query():
    now = _now()
    store = TagStore()
    store.set_mode("live")
    store.set_health(
        [
            _health("ercot", "stale", retained=True),
            _health("eia", "unavailable"),
            _health("pjm", "not_connected"),
        ]
    )
    fresh = now - timedelta(minutes=5)
    store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), "ercot", fresh, HOUSTON),
            _sample(ercot_lmp_tag("HB_NORTH"), "ercot", fresh, NORTH),
        ]
    )
    assert resolve_feed_state("ercot", store=store, now=now) == "retained"
    assert evaluate_source("ercot", store=store, now=now)["state"] == "retained"
    assert health_file_document(store, "live", now=now)["sources"]["ercot"] == "retained"
    spread = houston_north_spread(store=store, now=now)
    assert spread["ok"] is False
    assert spread["value"] is None
    assert "Houston LMP retained" in spread["missing"]
    assert "North LMP retained" in spread["missing"]
    asked = store.latest_pi_tag(ercot_lmp_tag("HB_HOUSTON"))
    assert asked["aggregate_value"] is None
    assert "feed is down" in asked["message"]
    assert "retained" in asked["message"]


@pytest.mark.unit
def test_down_feed_does_not_borrow_another_feeds_number():
    store = TagStore()
    store.set_mode("live")
    store.set_health([_health("ercot", "ok"), _health("eia", "unavailable"), _health("pjm", "not_connected")])
    now = _now()
    store.upsert([_sample(ercot_lmp_tag("HB_HOUSTON"), "ercot", now - timedelta(minutes=1), HOUSTON)])
    north = store.latest_pi_tag(ercot_lmp_tag("HB_NORTH"))
    assert north["aggregate_value"] is None
    assert north["points"] == []
    gas = store.query_pi_tag(eia_price_tag(), start=(now - timedelta(days=2)).isoformat(), end=now.isoformat())
    assert gas["source_state"] == "unavailable"
    assert gas["points"] == []
    assert gas["aggregate_value"] is None
    assert "feed is down" in gas["message"]
    assert "source unavailable" in gas["error"]
    pjm = store.latest_pi_tag("PJM.WESTERN_HUB.LMP")
    assert pjm["source_state"] == "not connected"
    assert "feed is down" in pjm["message"]
    assert pjm["aggregate_value"] is None


@pytest.mark.unit
def test_desk_prompt_does_not_hide_a_down_feed():
    text = system_prompt(_now())
    assert "Do not say it is unavailable" not in text
    assert "another feed" in text
    assert "as current" in text


@pytest.mark.unit
def test_repeated_hour_prices_stay_distinct_in_the_store():
    text = """DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,SettlementPointType,SettlementPointPrice,DSTFlag
11/01/2026,2,2,HB_HOUSTON,HU,10.00,N
11/01/2026,2,2,HB_HOUSTON,HU,20.00,Y
11/01/2026,2,4,HB_HOUSTON,HU,11.00,N
11/01/2026,2,4,HB_HOUSTON,HU,21.00,Y
"""
    samples = _samples_from_csv(text)
    by_value = {row["value"]: row["ts"] for row in samples}
    assert by_value[10.0] == datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)
    assert by_value[20.0] == datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc)
    assert by_value[11.0] == datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)
    assert by_value[21.0] == datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    assert len({row["ts"] for row in samples}) == 4
    store = TagStore()
    store.upsert(
        [
            TagSample(
                tag=row["tag"],
                ts_utc=row["ts"],
                value=row["value"],
                unit=row["unit"],
                quality=row["quality"],
                source="ercot",
            )
            for row in samples
        ]
    )
    stored = store.series(
        ercot_lmp_tag("HB_HOUSTON"),
        datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
    )
    assert [point.value for point in stored] == [10.0, 11.0, 20.0, 21.0]
    assert format_desk_clock(by_value[10.0]) == "01:30 CDT"
    assert format_desk_clock(by_value[20.0]) == "01:30 CST"
    assert format_desk_clock(by_value[10.0]) != format_desk_clock(by_value[20.0])


@pytest.mark.unit
def test_ordinary_hours_are_not_shifted_by_the_repeated_hour_rule():
    summer = _samples_from_csv(
        "DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,SettlementPointType,SettlementPointPrice,DSTFlag\n"
        "07/15/2026,2,4,HB_HOUSTON,HU,5.00,N\n"
    )
    winter = _samples_from_csv(
        "DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,SettlementPointType,SettlementPointPrice,DSTFlag\n"
        "11/02/2026,2,4,HB_HOUSTON,HU,6.00,N\n"
    )
    assert summer[0]["ts"] == datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc)
    assert winter[0]["ts"] == datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
    assert format_desk_clock(datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc)) == "15:00 CDT"


@pytest.mark.unit
def test_ordinary_hours_show_cst_or_cdt_never_bare_ct():
    """Guy's ruling: a normal winter hour is CST and a normal summer hour is CDT."""
    summer = datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc)
    winter = datetime(2026, 12, 8, 2, 55, tzinfo=timezone.utc)
    summer_clock = format_desk_clock(summer)
    winter_clock = format_desk_clock(winter)
    assert summer_clock == "15:00 CDT"
    assert winter_clock == "20:55 CST"
    assert " CT" not in summer_clock
    assert " CT" not in winter_clock

    from dashboard.cockpit import _radar_status_html, _zone_caption

    for moment, label in ((summer, "15:00 CDT"), (winter, "20:55 CST")):
        html = _radar_status_html(
            {
                "ok": True,
                "source": "rainviewer",
                "observed_at": moment.isoformat(),
                "precip_in_view": False,
            },
            show=True,
            now=moment,
        )
        assert f"as of {label}" in html
        assert " CT" not in html
    assert _zone_caption(summer) == "Public feeds · times in CDT."
    assert _zone_caption(winter) == "Public feeds · times in CST."
    assert " CT" not in _zone_caption(summer)
    assert " CT" not in _zone_caption(winter)


@pytest.mark.unit
def test_dashboard_offsets_keep_both_copies_of_the_repeated_hour():
    samples = _samples_from_dashboard(
        {
            "rtSppData": [
                {"timestamp": "2026-11-01T01:30:00-05:00", "hbHouston": 10.0},
                {"timestamp": "2026-11-01T01:30:00-06:00", "hbHouston": 20.0},
            ]
        }
    )
    assert {row["ts"] for row in samples} == {
        datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc),
    }
    assert {row["value"] for row in samples} == {10.0, 20.0}


@pytest.mark.unit
def test_heat_card_shows_a_dash_and_names_the_stale_gas(monkeypatch: pytest.MonkeyPatch):
    now = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
    store = _desk(
        eia_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        ercot_at=now - timedelta(minutes=5),
    )
    monkeypatch.setattr("dashboard.cockpit.get_store", lambda: store)
    from dashboard.cockpit import _gas_cards_html

    html = "".join(_gas_cards_html(now=now))
    heat = html.split("Implied heat rate", 1)[1].split("Houston–North spread", 1)[0]
    assert '<div class="desk-card-value">—</div>' in heat
    assert "Henry Hub stale" in heat
    assert f"{HOUSTON / HENRY:.2f}" not in html
    assert f"{HENRY:.2f}" not in html
