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
from spire_reactor.model.ollama_desk import ask_desk
from spire_reactor.tags.store import TagStore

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


def test_pjm_without_key_is_a_valid_not_connected_pull() -> None:
    result = desk_pull._pjm_feed("")
    assert result["state"] == "not_connected"
    assert feed_result_problems(result) == []


def test_synthetic_feed_is_valid() -> None:
    feed = _good_feed()
    feed["ok"] = False
    feed["state"] = "synthetic"
    feed["samples"][0]["quality"] = "synthetic"
    assert feed_result_problems(feed) == []


@pytest.mark.parametrize(("ok", "state"), [(True, "unavailable"), (True, "stale"), (False, "ok")])
def test_ok_and_state_must_agree(ok: bool, state: str) -> None:
    feed = _good_feed()
    feed["ok"] = ok
    feed["state"] = state
    if not ok:
        feed["samples"] = []
    assert feed_result_problems(feed)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, "3.1"])
def test_non_finite_or_non_numeric_values_are_rejected(value: Any) -> None:
    feed = _good_feed()
    feed["samples"][0]["value"] = value
    assert any("finite number" in p for p in feed_result_problems(feed))


@pytest.mark.parametrize("tag", ["..", "ERCOT..LMP", ".HB_NORTH.LMP", "A.B.C.D"])
def test_malformed_tags_are_rejected(tag: str) -> None:
    feed = _good_feed()
    feed["samples"][0]["tag"] = tag
    assert any("FAMILY.ENTITY.VARIABLE" in p for p in feed_result_problems(feed))


def test_unit_and_quality_are_required() -> None:
    feed = _good_feed()
    del feed["samples"][0]["unit"]
    del feed["samples"][0]["quality"]
    problems = feed_result_problems(feed)
    assert "sample 0 unit is missing" in problems
    assert "sample 0 quality is missing" in problems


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
    assert any("not a pull state" in p for p in feed_result_problems(feed))
    # "not connected" with a space is a display state, not a pull state.
    feed["state"] = "not connected"
    feed["ok"] = False
    feed["samples"] = []
    assert any("not a pull state" in p for p in feed_result_problems(feed))


def test_protocols_accept_minimal_implementations() -> None:
    class FileDrop:
        id = "file-drop"
        kind = "file"

        def fetch(self) -> dict[str, Any]:
            return _good_feed()

    class Base:
        name = "qwen3.5:9b"

        def chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
            return {"content": "", "tool_calls": []}

    class Log:
        def append(self, event: Any) -> dict[str, Any]:
            return {}

        def verify(self) -> bool:
            return True

    assert isinstance(FileDrop(), Connector)
    assert isinstance(Base(), ModelAdapter)
    assert isinstance(Log(), AuditSink)
    # isinstance only checks names exist; call each method with the contract's arguments.
    assert feed_result_problems(FileDrop().fetch()) == []
    assert Base().chat([{"role": "user", "content": "hi"}]) == {"content": "", "tool_calls": []}
    assert Log().verify() is True


def test_model_adapter_plugs_into_ask_desk_unchanged() -> None:
    class Scripted:
        name = "scripted"

        def __init__(self) -> None:
            self.seen: list[int] = []

        def chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
            self.seen.append(len(messages))
            return {"content": "No tag was read.", "tool_calls": []}

    adapter = Scripted()
    assert isinstance(adapter, ModelAdapter)
    result = ask_desk("what time is it", TagStore(), now=NOW, chat=adapter.chat)
    assert adapter.seen, "ask_desk did not call the adapter"
    assert result["ok"] is True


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


@pytest.mark.parametrize("params", [["view", "desk"], "view=desk", 7, ("view",)])
def test_malformed_params_are_refused_not_raised(params: Any) -> None:
    problems = desk_action_problems("show_view", params)
    assert problems and "parameters must be an object" in problems[0]


@pytest.mark.parametrize("name", [["show_view"], {"a": 1}, None, 3])
def test_malformed_action_names_are_refused_not_raised(name: Any) -> None:
    assert desk_action_problems(name, {}) == [f"action {name!r} is not on the desk allowlist"]


def test_allowlist_has_no_trading_verbs() -> None:
    words = " ".join(DESK_ACTIONS).lower() + " " + " ".join(
        str(spec["description"]).lower() for spec in DESK_ACTIONS.values()
    )
    for verb in ("buy", "sell", "trade", "bid", "offer", "order"):
        assert verb not in words.split()
