"""Desk query honesty: down or non-live feeds confess, never guess, never substitute."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from spire_reactor.model import ollama_desk
from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    QUALITY_SYNTHETIC,
    eia_price_tag,
    ercot_lmp_tag,
    pjm_lmp_tag,
)
from spire_reactor.tags.store import TagSample, TagStore

NOW = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)


def _sample(tag: str, ts: datetime, value: float, source: str, unit: str = "USD/MWh", quality: str = QUALITY_GOOD) -> TagSample:
    return TagSample(tag=tag, ts_utc=ts, value=value, unit=unit, quality=quality, source=source)


class _FakeResponse:
    def __init__(self, message: dict[str, Any]) -> None:
        self.status_code = 200
        self.text = ""
        self._payload = {"message": message}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _ScriptedOllamaClient:
    def __init__(self, turns: list[dict[str, Any]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    def __enter__(self) -> _ScriptedOllamaClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def post(self, url: str, json: dict[str, Any]) -> _FakeResponse:
        self.requests.append(json)
        turn = self._turns.pop(0) if self._turns else {"content": "", "tool_calls": []}
        return _FakeResponse(turn)


def _mock_ollama(monkeypatch: pytest.MonkeyPatch, turns: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(ollama_desk, "probe_ollama", lambda host=None: {"ok": True, "host": "http://mock", "message": "ok"})
    client = _ScriptedOllamaClient(turns)
    monkeypatch.setattr(ollama_desk.httpx, "Client", lambda **kwargs: client)


@pytest.mark.unit
def test_tag_store_tools_refuse_numbers_for_every_non_live_state():
    store = TagStore()
    store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 33.0, "ercot"),
            _sample(ercot_lmp_tag("HB_NORTH"), NOW - timedelta(minutes=45), 29.0, "ercot"),
            _sample(eia_price_tag(), datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), 3.25, "eia", "USD/MMBtu"),
        ]
    )
    store.set_health(
        [
            {"source": "open-meteo", "ok": False, "state": "unavailable"},
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "eia", "ok": True, "state": "ok"},
            {"source": "pjm", "ok": False, "state": "not_connected"},
        ]
    )

    # Live tag returns its value
    live_res = store.latest_pi_tag(ercot_lmp_tag("HB_HOUSTON"), now=NOW)
    assert live_res["source_state"] == "ok"
    assert live_res["aggregate_value"] == 33.0
    assert len(live_res["points"]) == 1

    # Single stale tag in an otherwise live source is blocked
    stale_hub = store.latest_pi_tag(ercot_lmp_tag("HB_NORTH"), now=NOW)
    assert stale_hub["source_state"] == "stale"
    assert stale_hub["aggregate_value"] is None
    assert stale_hub["points"] == []
    assert stale_hub["error"] == "source stale"

    # Stale Dec 1 EIA is blocked on latest, range query, and list_tags
    stale_eia = store.latest_pi_tag(eia_price_tag(), now=NOW)
    assert stale_eia["source_state"] == "stale"
    assert stale_eia["aggregate_value"] is None
    assert stale_eia["points"] == []
    stale_eia_range = store.query_pi_tag(eia_price_tag(), start="-10d", end="now", agg="avg", now=NOW)
    assert stale_eia_range["source_state"] == "stale"
    assert stale_eia_range["aggregate_value"] is None
    assert stale_eia_range["points"] == []

    # Not connected PJM is blocked
    pjm_res = store.latest_pi_tag(pjm_lmp_tag("WESTERN HUB"), now=NOW)
    assert pjm_res["source_state"] == "not connected"
    assert pjm_res["aggregate_value"] is None
    assert pjm_res["points"] == []

    # list_tags never exposes non-live values
    by_tag = {row["tag"]: row for row in store.list_tags(now=NOW)}
    assert by_tag[ercot_lmp_tag("HB_HOUSTON")]["latest_value"] == 33.0
    assert by_tag[ercot_lmp_tag("HB_NORTH")]["latest_value"] is None
    assert by_tag[eia_price_tag()]["latest_value"] is None
    assert by_tag[eia_price_tag()]["source_state"] == "stale"
    assert by_tag[pjm_lmp_tag("WESTERN HUB")]["latest_value"] is None
    assert by_tag[pjm_lmp_tag("WESTERN HUB")]["source_state"] == "not connected"

    # Retained feed is blocked
    store.set_health([{"source": "ercot", "ok": False, "state": "retained", "retained": True}])
    retained = store.latest_pi_tag(ercot_lmp_tag("HB_HOUSTON"), now=NOW)
    assert retained["source_state"] == "retained"
    assert retained["aggregate_value"] is None
    assert retained["points"] == []

    # Synthetic feed is blocked
    synth_store = TagStore()
    synth_store.upsert([_sample(ercot_lmp_tag("HB_HOUSTON"), NOW, 22.0, "synthetic", quality=QUALITY_SYNTHETIC)])
    synth_store.set_health([{"source": "ercot", "ok": False, "state": "synthetic"}])
    synth = synth_store.latest_pi_tag(ercot_lmp_tag("HB_HOUSTON"), now=NOW)
    assert synth["source_state"] == "synthetic"
    assert synth["aggregate_value"] is None
    assert synth["points"] == []


@pytest.mark.unit
def test_ask_desk_confesses_when_feed_down_and_blocks_guessed_number(monkeypatch: pytest.MonkeyPatch):
    store = TagStore()
    store.set_health([{"source": "ercot", "ok": False, "state": "unavailable"}])
    _mock_ollama(
        monkeypatch,
        [
            {"content": "", "tool_calls": [{"function": {"name": "latest_pi_tag", "arguments": {"tag": "ERCOT.HB_HOUSTON.LMP"}}}]},
            {"content": "ERCOT Houston LMP is roughly $42.50/MWh right now.", "tool_calls": []},
        ],
    )
    res = ollama_desk.ask_desk("What is the current ERCOT Houston LMP?", store=store, now=NOW)
    assert res["ok"] is True
    assert "down" in res["message"].lower()
    assert "unavailable" in res["message"].lower()
    assert not re.search(r"\d", res["message"])
    assert all(call["result"].get("points") == [] for call in res["calls"])


@pytest.mark.unit
def test_ask_desk_refuses_cross_feed_substitution(monkeypatch: pytest.MonkeyPatch):
    store = TagStore()
    store.upsert([_sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 32.5, "ercot")])
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "pjm", "ok": False, "state": "not_connected"},
        ]
    )
    # Misbehaving model sees PJM is down and tries to substitute ERCOT Houston LMP instead.
    _mock_ollama(
        monkeypatch,
        [
            {"content": "", "tool_calls": [{"function": {"name": "latest_pi_tag", "arguments": {"tag": "PJM.WESTERN_HUB.LMP"}}}]},
            {"content": "", "tool_calls": [{"function": {"name": "latest_pi_tag", "arguments": {"tag": "ERCOT.HB_HOUSTON.LMP"}}}]},
            {"content": "PJM is down, so using ERCOT Houston LMP instead: 32.50 USD/MWh.", "tool_calls": []},
        ],
    )
    res = ollama_desk.ask_desk("What is the current PJM Western Hub LMP?", store=store, now=NOW)
    assert res["ok"] is True
    assert "pjm" in res["message"].lower()
    assert "not connected" in res["message"].lower()
    assert "32.5" not in res["message"]
    assert not re.search(r"\d", res["message"])
    assert all(call["result"].get("source") != "ercot" for call in res["calls"])
    assert all(call["result"].get("points") == [] for call in res["calls"])


@pytest.mark.unit
def test_ask_desk_never_presents_stale_or_retained_value_as_current(monkeypatch: pytest.MonkeyPatch):
    store = TagStore()
    store.upsert(
        [
            _sample(eia_price_tag(), datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), 3.25, "eia", "USD/MMBtu"),
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 28.0, "ercot"),
        ]
    )
    store.set_health(
        [
            {"source": "eia", "ok": True, "state": "ok"},
            {"source": "ercot", "ok": False, "state": "retained", "retained": True},
        ]
    )

    _mock_ollama(
        monkeypatch,
        [
            {"content": "", "tool_calls": [{"function": {"name": "latest_pi_tag", "arguments": {"tag": "EIA.NG.RNGWHHD"}}}]},
            {"content": "Henry Hub is currently $3.25/MMBtu.", "tool_calls": []},
        ],
    )
    eia_res = ollama_desk.ask_desk("What is the current Henry Hub gas price?", store=store, now=NOW)
    assert eia_res["ok"] is True
    assert "stale" in eia_res["message"].lower()
    assert "3.25" not in eia_res["message"]
    assert not re.search(r"\d", eia_res["message"])

    _mock_ollama(
        monkeypatch,
        [
            {"content": "", "tool_calls": [{"function": {"name": "latest_pi_tag", "arguments": {"tag": "ERCOT.HB_HOUSTON.LMP"}}}]},
            {"content": "ERCOT Houston LMP is $28.00/MWh.", "tool_calls": []},
        ],
    )
    ercot_res = ollama_desk.ask_desk("What is the current Houston LMP?", store=store, now=NOW)
    assert ercot_res["ok"] is True
    assert "retained" in ercot_res["message"].lower()
    assert "28" not in ercot_res["message"]
    assert not re.search(r"\d", ercot_res["message"])


@pytest.mark.unit
def test_ask_desk_confesses_even_when_model_skips_tools_or_mixes_live_and_down(monkeypatch: pytest.MonkeyPatch):
    store = TagStore()
    store.upsert([_sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 32.5, "ercot")])
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "pjm", "ok": False, "state": "not_connected"},
        ]
    )

    # Model skips tools and guesses a number for down PJM.
    _mock_ollama(monkeypatch, [{"content": "PJM Western Hub is around $38.00/MWh.", "tool_calls": []}])
    skipped = ollama_desk.ask_desk("What is PJM Western Hub LMP?", store=store, now=NOW)
    assert "not connected" in skipped["message"].lower()
    assert not re.search(r"\d", skipped["message"])

    # Mixed live+down query: live ERCOT value is kept, guessed PJM value ($40.00) is stripped, PJM confessed.
    _mock_ollama(
        monkeypatch,
        [
            {
                "content": "",
                "tool_calls": [
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": "ERCOT.HB_HOUSTON.LMP"}}},
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": "PJM.WESTERN_HUB.LMP"}}},
                ],
            },
            {"content": "Houston LMP is 32.50 USD/MWh and PJM is about 40.00 USD/MWh.", "tool_calls": []},
        ],
    )
    mixed = ollama_desk.ask_desk(
        "Compare ERCOT Houston LMP and PJM Western Hub LMP",
        store=store,
        now=NOW,
    )
    assert "32.5" in mixed["message"]
    assert "40" not in mixed["message"]
    assert "pjm" in mixed["message"].lower() and "not connected" in mixed["message"].lower()


@pytest.mark.unit
def test_ask_desk_returns_live_reading_when_feed_is_ok(monkeypatch: pytest.MonkeyPatch):
    store = TagStore()
    store.upsert([_sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 32.5, "ercot")])
    store.set_health([{"source": "ercot", "ok": True, "state": "ok"}])
    _mock_ollama(
        monkeypatch,
        [
            {"content": "", "tool_calls": [{"function": {"name": "latest_pi_tag", "arguments": {"tag": "ERCOT.HB_HOUSTON.LMP"}}}]},
            {"content": "ERCOT.HB_HOUSTON.LMP is 32.50 USD/MWh.", "tool_calls": []},
        ],
    )
    res = ollama_desk.ask_desk("What is the current ERCOT Houston LMP?", store=store, now=NOW)
    assert res["ok"] is True
    assert res["calls"][0]["result"]["source_state"] == "ok"
    assert res["calls"][0]["result"]["aggregate_value"] == 32.5
    assert "32.50" in res["message"]


@pytest.mark.unit
def test_ask_desk_refuses_derived_heat_rate_when_eia_is_stale(monkeypatch: pytest.MonkeyPatch):
    store = TagStore()
    store.upsert(
        [
            _sample(ercot_lmp_tag("HB_HOUSTON"), NOW - timedelta(minutes=2), 35.0, "ercot"),
            _sample(eia_price_tag(), datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), 3.5, "eia", "USD/MMBtu"),
        ]
    )
    store.set_health(
        [
            {"source": "ercot", "ok": True, "state": "ok"},
            {"source": "eia", "ok": True, "state": "ok"},
        ]
    )
    _mock_ollama(
        monkeypatch,
        [
            {
                "content": "",
                "tool_calls": [
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": "ERCOT.HB_HOUSTON.LMP"}}},
                    {"function": {"name": "latest_pi_tag", "arguments": {"tag": "EIA.NG.RNGWHHD"}}},
                ],
            },
            {"content": "Implied heat rate is 10.00 MMBtu/MWh.", "tool_calls": []},
        ],
    )
    res = ollama_desk.ask_desk("What is the current implied heat rate?", store=store, now=NOW)
    assert res["ok"] is True
    assert "eia" in res["message"].lower() and "stale" in res["message"].lower()
    assert not re.search(r"\d", res["message"])
    assert all(call["result"].get("points") == [] for call in res["calls"])
