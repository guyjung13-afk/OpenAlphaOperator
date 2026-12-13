"""The layer contracts in spire_reactor/contracts.py match the code that exists today."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from spire_reactor.contracts import (
    DESK_ACTIONS,
    AuditSink,
    Connector,
    ModelAdapter,
    desk_action_problems,
    feed_result_problems,
)
from spire_reactor.ingest import desk_pull

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)


def _good_feed() -> dict[str, Any]:
    return {
        "source": "ercot",
        "ok": True,
        "state": "ok",
        "message": "ERCOT",
        "samples": [
            {"tag": "ERCOT.HB_HOUSTON.LMP", "ts": NOW, "value": -3.25, "unit": "USD/MWh", "quality": "good"}
        ],
    }


def test_good_feed_passes() -> None:
    assert feed_result_problems(_good_feed()) == []


def test_eia_without_key_is_a_valid_failed_pull() -> None:
    # No key means no network call and an honest failed pull.
    assert feed_result_problems(desk_pull._eia_feed("")) == []


def test_failed_pull_with_numbers_is_rejected() -> None:
    feed = _good_feed()
    feed["ok"] = False
    feed["state"] = "unavailable"
    assert "a failed pull carries samples" in feed_result_problems(feed)


def test_naive_timestamp_and_bad_tag_are_rejected() -> None:
    feed = _good_feed()
    feed["samples"][0]["ts"] = datetime(2026, 12, 13, 12, 0)
    feed["samples"][0]["tag"] = "HOUSTON"
    problems = feed_result_problems(feed)
    assert any("timezone-aware" in p for p in problems)
    assert any("FAMILY.ENTITY.VARIABLE" in p for p in problems)


def test_unknown_state_is_rejected() -> None:
    feed = _good_feed()
    feed["state"] = "live"
    assert any("not a feed state" in p for p in feed_result_problems(feed))


def test_protocols_accept_minimal_implementations() -> None:
    class FileDrop:
        id = "file-drop"
        kind = "file"

        def fetch(self) -> dict[str, Any]:
            return _good_feed()

    class Base:
        name = "qwen3.5:9b"

        def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
            return {"content": "", "tool_calls": []}

    class Log:
        def append(self, event: Any) -> dict[str, Any]:
            return {}

        def verify(self) -> bool:
            return True

    assert isinstance(FileDrop(), Connector)
    assert isinstance(Base(), ModelAdapter)
    assert isinstance(Log(), AuditSink)


def test_allowed_action_passes() -> None:
    assert desk_action_problems("show_view", {"view": "signals"}) == []
    assert desk_action_problems("refresh_feeds", {}) == []
    assert (
        desk_action_problems(
            "open_history", {"tag": "ERCOT.HB_NORTH.LMP", "start": "-24h", "end": "now"}
        )
        == []
    )


@pytest.mark.parametrize(
    "name",
    ["place_trade", "buy", "sell", "submit_bid", "run_shell", "write_file"],
)
def test_actions_off_the_allowlist_are_refused(name: str) -> None:
    assert desk_action_problems(name, {}) == [f"action {name!r} is not on the desk allowlist"]


def test_bad_parameters_are_refused() -> None:
    assert desk_action_problems("show_view", {"view": "trading"})
    assert desk_action_problems("show_view", {})
    assert desk_action_problems("pin_query", {"name": "x", "question": "", "extra": 1})


def test_allowlist_has_no_trading_verbs() -> None:
    words = " ".join(DESK_ACTIONS).lower() + " " + " ".join(
        str(spec["description"]).lower() for spec in DESK_ACTIONS.values()
    )
    for verb in ("buy", "sell", "trade", "bid", "offer", "order"):
        assert verb not in words.split()
