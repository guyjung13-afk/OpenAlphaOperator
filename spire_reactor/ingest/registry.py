"""
Connector registry: the one list of sources the desk pulls.

Built-in public feeds register on import. Other connectors (the file drop
today; lake, SQL, or stream adapters later) register through ``register``.
Every result passes ``contracts.feed_result_problems`` before it can reach
the store, in two layers:

* Header problems (bad source, state, or ``ok`` flag) turn the result into an
  honest failed pull that names the problem and carries no numbers.
* Sample problems drop only the bad rows, the same rows ``desk_pull`` already
  skipped before the registry existed. A failed pull keeps no samples (except
  the labeled synthetic set). A naive timestamp is read as UTC, as before.
  The message says how many rows were dropped.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from spire_reactor.contracts import CONNECTOR_KINDS, Connector, FeedResult, feed_result_problems


@dataclass(frozen=True)
class FunctionConnector:
    """Adapts a zero-argument fetch function to the ``Connector`` contract."""

    id: str
    kind: str
    fn: Callable[[], FeedResult]

    def fetch(self) -> FeedResult:
        return self.fn()


_LOCK = threading.Lock()
_CONNECTORS: dict[str, Connector] = {}


def register(connector: Connector, *, replace: bool = False) -> None:
    if not isinstance(connector, Connector):
        raise TypeError("connector must have id, kind, and fetch()")
    if connector.kind not in CONNECTOR_KINDS:
        raise ValueError(f"connector kind {connector.kind!r} is not one of {sorted(CONNECTOR_KINDS)}")
    with _LOCK:
        if connector.id in _CONNECTORS and not replace:
            raise ValueError(f"connector {connector.id!r} is already registered")
        _CONNECTORS[connector.id] = connector


def unregister(connector_id: str) -> None:
    with _LOCK:
        _CONNECTORS.pop(connector_id, None)


def connectors() -> list[Connector]:
    """Registered connectors in registration order."""
    with _LOCK:
        return list(_CONNECTORS.values())


def _failed(source: str, message: str) -> dict[str, Any]:
    return {"source": source, "ok": False, "state": "unavailable", "message": message, "samples": []}


def _sample_problems(source: str, row: Any) -> list[str]:
    probe = {"source": source, "ok": True, "state": "ok", "samples": [row]}
    return feed_result_problems(probe)


def normalize(result: dict[str, Any]) -> dict[str, Any]:
    """Apply the pre-registry sample rules, then drop rows that still break the contract."""
    out = dict(result)
    rows = out.get("samples")
    if not isinstance(rows, list):
        return out
    if out.get("ok") is False and out.get("state") != "synthetic":
        out["samples"] = []
        return out
    kept: list[Any] = []
    dropped = 0
    source = str(out.get("source") or "")
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("ts"), datetime) and row["ts"].tzinfo is None:
            row = {**row, "ts": row["ts"].replace(tzinfo=timezone.utc)}
        if _sample_problems(source, row):
            dropped += 1
            continue
        kept.append(row)
    out["samples"] = kept
    if dropped:
        note = f"dropped {dropped} sample(s) that broke the feed contract"
        message = str(out.get("message") or "").strip()
        out["message"] = f"{message}; {note}" if message else note
    return out


def checked_fetch(connector: Connector) -> dict[str, Any]:
    """Run one connector. Exceptions and contract breaks become failed pulls with no numbers."""
    try:
        result = connector.fetch()
    except Exception as exc:  # noqa: BLE001 - a connector must never take the desk down
        return _failed(connector.id, f"source unavailable: {exc}")
    if isinstance(result, dict):
        result = normalize(result)
    problems = feed_result_problems(result)
    if problems:
        return _failed(connector.id, "source unavailable: contract check failed: " + "; ".join(problems[:3]))
    if result.get("source") != connector.id:
        return _failed(
            connector.id,
            f"source unavailable: result names source {result.get('source')!r}, expected {connector.id!r}",
        )
    return dict(result)


def pull_all(selected: list[Connector] | None = None) -> list[dict[str, Any]]:
    """Fetch every connector in parallel. Results keep registration order."""
    items = list(selected if selected is not None else connectors())
    if not items:
        return []
    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        futures = {pool.submit(checked_fetch, item): item.id for item in items}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
    return [results[item.id] for item in items]
