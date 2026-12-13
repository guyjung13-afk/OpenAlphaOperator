"""
Contracts between the desk's layers.

These are the seams named in docs/ARCHITECTURE.md. Each one already has a
working shape in the code; this module writes that shape down so new parts
(a data-lake connector, a fine-tuned model, the audit log, the agent layer)
plug in without touching the desk.

Nothing here performs I/O.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, TypedDict, runtime_checkable

# --------------------------------------------------------------------------
# 1. Connectors: anything that brings samples into the tag store.
# --------------------------------------------------------------------------

CONNECTOR_KINDS = frozenset({"public", "file", "lake", "sql", "stream"})
# Pull states: what a connector's fetch() reports (ingest/desk_pull.py).
PULL_STATES = frozenset({"ok", "stale", "unavailable", "not_connected", "synthetic"})
# Display states: what tags/staleness.py derives per render. Not a connector's job.
DISPLAY_STATES = frozenset({"ok", "stale", "retained", "unavailable", "not connected", "synthetic"})


class FeedSample(TypedDict):
    tag: str  # {FAMILY}.{ENTITY}.{VARIABLE}, see tags/schema.py
    ts: datetime  # timezone-aware; the store normalizes to UTC
    value: float
    unit: str
    quality: str  # good | unavailable | synthetic


class FeedResult(TypedDict, total=False):
    """What one pull returns. This is the dict ingest/desk_pull.py already builds."""

    source: str
    ok: bool
    state: str
    message: str
    samples: list[FeedSample]
    pull_state: str
    retained: bool
    skipped: bool


@runtime_checkable
class Connector(Protocol):
    """
    One data source. A failed pull returns ok=False and no samples; it never raises.

    ``fetch`` takes no arguments; a connector reads its own config and keys.
    """

    id: str
    kind: str

    def fetch(self) -> FeedResult: ...


def feed_result_problems(result: Any) -> list[str]:
    """Return the ways a connector result breaks the contract. Empty means valid."""
    if not isinstance(result, dict):
        return ["result is not a dict"]
    problems: list[str] = []
    if not str(result.get("source") or "").strip():
        problems.append("source is missing")
    if not isinstance(result.get("ok"), bool):
        problems.append("ok is not a bool")
    state = result.get("state")
    if state not in PULL_STATES:
        problems.append(f"state {state!r} is not a pull state")
    elif result.get("ok") is True and state != "ok":
        problems.append(f"ok=True with state {state!r}")
    elif result.get("ok") is False and state == "ok":
        problems.append("ok=False with state 'ok'")
    samples = result.get("samples")
    if not isinstance(samples, list):
        problems.append("samples is not a list")
        return problems
    if result.get("ok") is False and samples and state != "synthetic":
        problems.append("a failed pull carries samples")
    for i, row in enumerate(samples):
        if not isinstance(row, dict):
            problems.append(f"sample {i} is not a dict")
            continue
        moment = row.get("ts")
        if not isinstance(moment, datetime) or moment.tzinfo is None:
            problems.append(f"sample {i} ts is not timezone-aware")
        value = row.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            problems.append(f"sample {i} value is not a finite number")
        parts = str(row.get("tag") or "").split(".")
        if len(parts) != 3 or not all(part.strip() for part in parts):
            problems.append(f"sample {i} tag is not FAMILY.ENTITY.VARIABLE")
        for key in ("unit", "quality"):
            if not isinstance(row.get(key), str):
                problems.append(f"sample {i} {key} is missing")
    return problems


# --------------------------------------------------------------------------
# 2. Model adapter: the brain. ask_desk already takes this as ``chat``.
# --------------------------------------------------------------------------


@runtime_checkable
class ModelAdapter(Protocol):
    """
    A local chat model with tool calling.

    ``chat`` takes the message list and returns one assistant message,
    {"content": str, "tool_calls": [...]}, in Ollama's shape. This is the
    exact signature ``ask_desk(chat=...)`` calls today, so ``adapter.chat``
    plugs in unchanged. The adapter binds its tool schemas itself (the
    Ollama adapter sends ``ollama_desk.TOOLS``).
    The base model and a LoRA build are both adapters; the desk does not care which.
    """

    name: str

    def chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]: ...


# --------------------------------------------------------------------------
# 3. Audit log: every ingest, model call, tool call, and UI action.
# --------------------------------------------------------------------------

AUDIT_KINDS = frozenset({"ingest", "model_call", "tool_call", "desk_action", "signal", "system"})


@dataclass(frozen=True)
class AuditEvent:
    kind: str  # one of AUDIT_KINDS
    actor: str  # "operator:<name>", "model:<adapter name>", "ingest", "system"
    action: str  # short verb, e.g. "pull", "ask", "latest_pi_tag", "open_history"
    ts_utc: datetime
    detail: dict[str, Any] = field(default_factory=dict)  # no secrets, no keys


@runtime_checkable
class AuditSink(Protocol):
    """Append-only. ``append`` returns the stored record including its chain hash."""

    def append(self, event: AuditEvent) -> dict[str, Any]: ...

    def verify(self) -> bool: ...


# --------------------------------------------------------------------------
# 4. Signals: outage and grid conditions pushed to the UI.
# --------------------------------------------------------------------------

SIGNAL_KINDS = frozenset({"feed_down", "feed_stale", "feed_recovered", "grid_eea", "grid_reserves_low"})
SIGNAL_SEVERITIES = ("info", "watch", "alert")


@dataclass(frozen=True)
class Signal:
    source: str  # feed id, e.g. "ercot", "ercot-grid"
    kind: str  # one of SIGNAL_KINDS
    severity: str  # one of SIGNAL_SEVERITIES
    since_utc: datetime
    message: str  # plain words for the banner; names the feed and its state
    evidence: dict[str, Any] = field(default_factory=dict)  # tag, as-of, value that raised it


# --------------------------------------------------------------------------
# 5. Desk actions: the only things the model may do to the UI.
# --------------------------------------------------------------------------

DESK_ACTIONS: dict[str, dict[str, Any]] = {
    "show_view": {
        "description": "Switch the main panel to a named view.",
        "params": {"view": ("desk", "history", "signals", "audit")},
    },
    "open_history": {
        "description": "Open a stored-history chart for one tag over a window.",
        "params": {"tag": str, "start": str, "end": str},
    },
    "pin_query": {
        "description": "Pin a question to the operator's pinned list.",
        "params": {"name": str, "question": str},
    },
    "raise_banner": {
        "description": "Show an outage or data-quality banner that cites a signal.",
        "params": {"signal_kind": tuple(sorted(SIGNAL_KINDS)), "source": str, "message": str},
    },
    "acknowledge_signal": {
        "description": "Mark a shown signal as seen by the operator.",
        "params": {"source": str, "signal_kind": tuple(sorted(SIGNAL_KINDS))},
    },
    "refresh_feeds": {
        "description": "Ask for a fresh pull of the public feeds.",
        "params": {},
    },
}


def desk_action_problems(name: Any, params: Any) -> list[str]:
    """
    Check a model-proposed action against the allowlist. Empty means allowed.

    Never raises: malformed model output is refused, not an error. Free-text
    params are checked for shape only; step 3 runs them through the answer
    guard before they render.
    """
    if not isinstance(name, str) or name not in DESK_ACTIONS:
        return [f"action {name!r} is not on the desk allowlist"]
    spec = DESK_ACTIONS[name]
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        return [f"{name}: parameters must be an object, got {type(params).__name__}"]
    given = dict(params)
    allowed = spec["params"]
    problems: list[str] = []
    for key in given:
        if key not in allowed:
            problems.append(f"{name}: unknown parameter {key!r}")
    for key, rule in allowed.items():
        if key not in given:
            problems.append(f"{name}: missing parameter {key!r}")
            continue
        value = given[key]
        if isinstance(rule, tuple):
            if value not in rule:
                problems.append(f"{name}: {key}={value!r} is not one of {list(rule)}")
        elif not isinstance(value, rule) or not str(value).strip():
            problems.append(f"{name}: {key} must be a non-empty {rule.__name__}")
    return problems
