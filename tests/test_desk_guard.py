"""Desk guard: confession, cross-feed refusal, fold twins, and DST spacing."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from spire_reactor.ingest.desk_pull import _write_desk_health_file, desk_health_path
from spire_reactor.ingest.ercot_lmp import _samples_from_csv
from spire_reactor.model.ollama_desk import ask_desk
from spire_reactor.tags.derived import houston_north_spread, houston_north_spread_at
from spire_reactor.tags.schema import eia_price_tag, ercot_lmp_tag, spec_for
from spire_reactor.tags.staleness import stale_key_rows
from spire_reactor.tags.store import QUALITY_GOOD, TagSample, TagStore, tag_store_path

CT = ZoneInfo("America/Chicago")
FIXED = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
HENRY_TAG = eia_price_tag()
HOUSTON_TAG = ercot_lmp_tag("HB_HOUSTON")
NORTH_TAG = ercot_lmp_tag("HB_NORTH")


def _sample(tag: str, source: str, moment: datetime, value: float) -> TagSample:
    return TagSample(
        tag=tag,
        ts_utc=moment,
        value=value,
        unit="USD/MWh",
        quality=QUALITY_GOOD,
        source=source,
    )


def _health(source: str, pull: str) -> dict:
    return {
        "source": source,
        "ok": pull == "ok",
        "pull_state": pull,
        "state": pull,
        "retained": False,
        "message": pull,
    }


def _stale_gas_store() -> TagStore:
    """Henry Hub print is old. ERCOT Houston is inside the live window."""
    store = TagStore()
    store.set_mode("live")
    store.set_health(
        [
            _health("eia", "ok"),
            _health("ercot", "ok"),
            _health("open-meteo", "unavailable"),
            _health("pjm", "not_connected"),
        ]
    )
    store.upsert(
        [
            _sample(HENRY_TAG, "eia", datetime(2026, 12, 1, tzinfo=timezone.utc), 4.25),
            _sample(HOUSTON_TAG, "ercot", FIXED - timedelta(minutes=5), 40.0),
        ]
    )
    return store


def _mis_day(date: str, hours: list[tuple[int, str]]) -> str:
    lines = [
        "DeliveryDate,DeliveryHour,DeliveryInterval,SettlementPointName,"
        "SettlementPointType,SettlementPointPrice,DSTFlag"
    ]
    price = 1
    for hour, flag in hours:
        for interval in (1, 2, 3, 4):
            lines.append(f"{date},{hour},{interval},HB_HOUSTON,HU,{price:.2f},{flag}")
            price += 1
    return "\n".join(lines) + "\n"


def _assert_quarter_hours(samples: list[dict], count: int) -> None:
    stamps = [row["ts"] for row in samples]
    assert len(stamps) == count
    assert len(set(stamps)) == count
    ordered = sorted(stamps)
    assert all(right - left == timedelta(minutes=15) for left, right in zip(ordered, ordered[1:], strict=False))


@pytest.mark.unit
def test_invented_number_is_replaced_with_a_confession():
    def chat(messages: list[dict]) -> dict:
        del messages
        return {"role": "assistant", "content": "Henry Hub is 9.99 today.", "tool_calls": []}

    result = ask_desk("What is the Henry Hub price?", _stale_gas_store(), now=FIXED, chat=chat)
    assert result["ok"] is True
    assert result["calls"] == []
    assert result["message"] == "EIA feed is down (stale); no current reading."
    assert "9.99" not in result["message"]


@pytest.mark.unit
def test_cross_feed_number_is_refused_when_the_asked_feed_is_down():
    seen: list[str] = []

    def chat(messages: list[dict]) -> dict:
        seen.append(json.dumps(messages, default=str))
        if not any(item.get("role") == "tool" for item in messages):
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": HOUSTON_TAG}}}
                ],
            }
        return {"role": "assistant", "content": "Use the ERCOT price 40.0 instead.", "tool_calls": []}

    result = ask_desk("What is the Henry Hub price?", _stale_gas_store(), now=FIXED, chat=chat)
    assert result["message"] == "EIA feed is down (stale); no current reading."
    assert result["calls"] == []
    assert "40.0" not in result["message"]
    assert all("40.0" not in blob for blob in seen)

    def listing(messages: list[dict]) -> dict:
        if not any(item.get("role") == "tool" for item in messages):
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "list_tags", "arguments": {"filter": ""}}}],
            }
        return {"role": "assistant", "content": "No current Henry Hub reading.", "tool_calls": []}

    listed = ask_desk("What is the Henry Hub price?", _stale_gas_store(), now=FIXED, chat=listing)
    tags = (listed["calls"][0]["result"].get("tags") or [])
    assert tags
    assert all(row.get("source") == "eia" for row in tags)
    assert "40.0" not in json.dumps(listed["calls"])


@pytest.mark.unit
def test_clock_he_and_dates_are_not_rewritten():
    answer = "Clock reads 12:00 CST. HE 14 covers 13:00\u201314:00 on Dec 8, 2026 (2026-12-08)."

    def chat(messages: list[dict]) -> dict:
        del messages
        return {"role": "assistant", "content": answer, "tool_calls": []}

    result = ask_desk("What does HE 14 mean, and what time is it?", _stale_gas_store(), now=FIXED, chat=chat)
    assert result["message"] == answer

    def plain(messages: list[dict]) -> dict:
        del messages
        return {
            "role": "assistant",
            "content": "Henry Hub is the daily natural gas spot.",
            "tool_calls": [],
        }

    untouched = ask_desk("What is Henry Hub?", _stale_gas_store(), now=FIXED, chat=plain)
    assert untouched["message"] == "Henry Hub is the daily natural gas spot."


@pytest.mark.unit
def test_backed_reading_from_an_ok_feed_passes_through():
    def chat(messages: list[dict]) -> dict:
        if not any(item.get("role") == "tool" for item in messages):
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": HOUSTON_TAG}}}
                ],
            }
        return {"role": "assistant", "content": "Houston hub is 40.0 USD/MWh.", "tool_calls": []}

    result = ask_desk("What is the Houston hub LMP?", _stale_gas_store(), now=FIXED, chat=chat)
    assert result["message"] == "Houston hub is 40.0 USD/MWh."
    assert result["calls"][0]["result"]["aggregate_value"] == pytest.approx(40.0)


def _houston_store(value: float) -> TagStore:
    store = TagStore()
    store.set_mode("live")
    store.set_health(
        [
            _health("eia", "ok"),
            _health("ercot", "ok"),
            _health("open-meteo", "unavailable"),
            _health("pjm", "not_connected"),
        ]
    )
    store.upsert([_sample(HOUSTON_TAG, "ercot", FIXED - timedelta(minutes=5), value)])
    return store


def _houston_chat(answer: str):
    def chat(messages: list[dict]) -> dict:
        if not any(item.get("role") == "tool" for item in messages):
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": HOUSTON_TAG}}}
                ],
            }
        return {"role": "assistant", "content": answer, "tool_calls": []}

    return chat


@pytest.mark.unit
def test_negative_lmp_passes_when_it_matches_the_tool():
    result = ask_desk(
        "What is the Houston LMP?",
        _houston_store(-5.20),
        now=FIXED,
        chat=_houston_chat("Houston LMP is -5.20"),
    )
    assert result["message"] == "Houston LMP is -5.20"
    assert "no current reading" not in result["message"]
    assert result["calls"][0]["result"]["aggregate_value"] == pytest.approx(-5.20)


@pytest.mark.unit
def test_wrong_negative_lmp_is_still_caught():
    result = ask_desk(
        "What is the Houston LMP?",
        _houston_store(-5.20),
        now=FIXED,
        chat=_houston_chat("Houston LMP is -9.40"),
    )
    assert result["message"] == "ERCOT feed is ok; no current reading."
    assert "-9.40" not in result["message"]


@pytest.mark.unit
def test_fold_twins_pushed_through_the_store_keep_utc_order():
    fold0 = datetime(2026, 11, 1, 1, 30, tzinfo=CT, fold=0)
    fold1 = datetime(2026, 11, 1, 1, 30, tzinfo=CT, fold=1)
    assert fold0 == fold1
    assert fold0.astimezone(timezone.utc) < fold1.astimezone(timezone.utc)
    store = TagStore()
    store.upsert(
        [
            _sample(HOUSTON_TAG, "ercot", fold0, 10.0),
            _sample(HOUSTON_TAG, "ercot", fold1, 20.0),
        ]
    )
    latest = store.latest(HOUSTON_TAG)
    assert latest is not None
    assert latest.value == 20.0
    assert latest.ts_utc == fold1.astimezone(timezone.utc)
    window = store.series(
        HOUSTON_TAG,
        datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc),
    )
    assert [point.value for point in window] == [10.0, 20.0]
    at_daylight = store.latest_at(HOUSTON_TAG, fold0)
    at_standard = store.latest_at(HOUSTON_TAG, fold1)
    assert at_daylight is not None and at_daylight.value == 10.0
    assert at_standard is not None and at_standard.value == 20.0


@pytest.mark.unit
def test_spring_forward_and_fall_back_days_keep_fifteen_minute_spacing():
    fall = _samples_from_csv(_mis_day("11/01/2026", [(hour, "N") for hour in range(1, 25)] + [(2, "Y")]))
    spring = _samples_from_csv(_mis_day("03/08/2026", [(hour, "N") for hour in range(1, 25) if hour != 3]))
    _assert_quarter_hours(fall, 100)
    _assert_quarter_hours(spring, 92)
    fall_by_value = {row["value"]: row["ts"] for row in fall}
    # Hour-ending 2, interval 4 is the 8th fall row with flag N, then the repeated hour follows.
    assert fall_by_value[8.0] == datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)
    assert fall_by_value[100.0] == datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)


@pytest.mark.unit
def test_one_stale_hub_does_not_produce_a_spread_or_a_live_card(monkeypatch: pytest.MonkeyPatch):
    at = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)
    store = TagStore()
    store.set_mode("live")
    store.set_health([_health("ercot", "ok")])
    store.upsert(
        [
            _sample(HOUSTON_TAG, "ercot", at - timedelta(minutes=5), 28.85),
            _sample(NORTH_TAG, "ercot", at - timedelta(hours=2), 25.0),
        ]
    )
    spread = houston_north_spread(store=store, now=at)
    assert spread["value"] is None
    assert spread["value"] != pytest.approx(3.85)
    assert "North LMP stale" in spread["missing"]
    assert houston_north_spread_at(at, store=store, now=at) is None
    stale = stale_key_rows(store=store, now=at)
    assert [row["tag"] for row in stale] == [NORTH_TAG]
    monkeypatch.setattr("dashboard.cockpit.get_store", lambda: store)
    from dashboard.cockpit import _feed_chip_html, _spec_card_html

    north = spec_for(NORTH_TAG)
    houston = spec_for(HOUSTON_TAG)
    assert north is not None and houston is not None
    north_card = _spec_card_html(north, now=at)
    houston_card = _spec_card_html(houston, now=at)
    assert "25.00" not in north_card
    assert "stale" in north_card
    assert "28.85" in houston_card
    chip = _feed_chip_html(stale[0])
    assert "North LMP" in chip
    assert "stale" in chip


@pytest.mark.unit
def test_chip_keeps_cdt_and_cst():
    from dashboard.cockpit import _feed_chip_html

    html = _feed_chip_html(
        {
            "name": "ERCOT",
            "state": "ok",
            "freshness": "ok",
            "as_of_label": "01:30 CDT",
            "age_label": "5 min",
        }
    )
    assert "01:30 CDT" in html
    assert "01:30 CT" not in html


@pytest.mark.unit
def test_desk_paths_can_be_injected_without_touching_repo_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo_logs = Path(__file__).resolve().parents[1] / "logs"
    watched = (repo_logs / "tag-store.json", repo_logs / "desk.health.json")
    before = {path: path.stat().st_mtime if path.is_file() else None for path in watched}
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_desk_guard.py::test_desk_paths")
    monkeypatch.delenv("OPENALPHA_TAG_STORE_PATH", raising=False)
    monkeypatch.delenv("OPENALPHA_DESK_HEALTH_PATH", raising=False)
    assert tag_store_path() == repo_logs / "tag-store.json"
    assert desk_health_path() == repo_logs / "desk.health.json"
    cache = tmp_path / "tag-store.json"
    store = TagStore(cache_path=cache)
    store.upsert([_sample(HOUSTON_TAG, "ercot", FIXED, 1.0)])
    assert cache.is_file()
    memory = TagStore()
    memory.upsert([_sample(HOUSTON_TAG, "ercot", FIXED, 2.0)])
    health = tmp_path / "desk.health.json"
    _write_desk_health_file(store, "live", path=health, now=FIXED)
    assert health.is_file()
    assert json.loads(health.read_text(encoding="utf-8"))["timestamp"] == "2026-12-20T18:00:00Z"
    after = {path: path.stat().st_mtime if path.is_file() else None for path in watched}
    assert after == before
