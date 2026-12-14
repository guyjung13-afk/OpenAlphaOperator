"""
Turn a desk question into tag-store reads via a local Ollama model.

Default server: http://127.0.0.1:11434
Default model:  qwen3.5:9b  (OLLAMA_MODEL)

The model may only call list_tags, latest_pi_tag, and query_pi_tag. Charts are
drawn from those tool results. If the server is down, callers get ok=False and
the dashboard hides the query panel.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import httpx

from spire_reactor.audit import record as audit_record
from spire_reactor.tags.schema import catalog, desk_timezone, desk_timezone_name, spec_for
from spire_reactor.tags.staleness import FEED_OK, FEED_ORDER, resolve_feed_state
from spire_reactor.tags.store import TagStore, get_store

# One scan. Clocks, HE numbers, and dates are not readings. A leftover number keeps its sign.
# A hyphen after a digit is a range, not a minus.
_READING = re.compile(
    r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*[–-]\s*\d{1,2}:\d{2}(?::\d{2})?)?"
    r"(?:\s*[ap]m)?(?:\s*(?:cst|cdt|ct|est|edt|et|utc|gmt))?"
    r"|\bhe\s*\d{1,2}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}(?:,?\s+\d{4})?\b"
    r"|\b\d{4}-\d{2}-\d{2}\b"
    r"|(?<!\d)(?P<num>-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_FEED_NAMES = {"eia": "EIA", "ercot": "ERCOT", "pjm": "PJM", "open-meteo": "Weather"}
_FEED_ALIASES = (
    ("eia", ("eia", "henry hub", "henry", "rngwhhd", "natural gas")),
    ("ercot", ("ercot", "houston hub", "houston lmp", "north hub", "hb_houston", "hb_north")),
    ("pjm", ("pjm", "western hub", "eastern hub")),
    ("open-meteo", ("open-meteo", "open meteo", "weather")),
)

DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3.5:9b"

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_tags",
            "description": "List public desk tags. filter is an optional substring of the tag, source, unit, or description.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter": {
                        "type": "string",
                        "description": "Optional substring. Empty lists every public tag.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "latest_pi_tag",
            "description": (
                "Return the most recent stored sample for one tag. "
                "Use this for latest, current, or now. Does not invent values."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string"},
                },
                "required": ["tag"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_pi_tag",
            "description": (
                "Read stored public samples for one tag over a time range. "
                "start and end are UTC ISO-8601, now, -1h, or 'last 1 hour'. "
                "start must be before end. Do not pass start=now and end=now; "
                "use latest_pi_tag for the current value. "
                "agg is raw, avg, min, max, or last. Does not invent values."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "agg": {
                        "type": "string",
                        "enum": ["raw", "avg", "min", "max", "last"],
                    },
                },
                "required": ["tag"],
            },
        },
    },
]


def ollama_host() -> str:
    return (os.getenv("OLLAMA_HOST") or DEFAULT_HOST).strip().rstrip("/") or DEFAULT_HOST


def ollama_model() -> str:
    return (os.getenv("OLLAMA_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def system_prompt(now: datetime | None = None) -> str:
    """Clock is injected on every call so 'last hour' has a real anchor."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    tz_name = desk_timezone_name()
    local = moment.astimezone(desk_timezone())
    names = ", ".join(spec.tag for spec in catalog().values())
    return (
        "You translate one desk question into tag tool calls. "
        "You do not invent measurements, prices, or timestamps.\n"
        f"Current time UTC: {moment.isoformat()}\n"
        f"Desk timezone: {tz_name}\n"
        f"Current time in {tz_name}: {local.isoformat()}\n"
        "For latest, current, or most recent, call latest_pi_tag with the tag only. "
        "Do not call query_pi_tag with start=now and end=now.\n"
        "query_pi_tag is only for a range. Resolve 'last hour' from this clock "
        "into absolute UTC with start before end. One call per tag.\n"
        "A missing or zero-width window is the latest sample only when the tool "
        "returns a value.\n"
        f"Known tags: {names}\n"
        "If a tool result says the feed is down, stale, retained, unavailable, "
        "not connected, or synthetic, say that and do not give a number. "
        "Do not fill a number in from another tag or another feed. "
        "Do not present a stale value as current."
    )


def probe_ollama(host: str | None = None) -> dict[str, Any]:
    base = (host or ollama_host()).rstrip("/")
    try:
        response = httpx.get(f"{base}/api/tags", timeout=httpx.Timeout(2.0, connect=1.0))
        response.raise_for_status()
        return {"ok": True, "host": base, "message": "Ollama reachable"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "host": base, "message": f"source unavailable: {exc}"}


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _execute(
    name: str,
    arguments: dict[str, Any],
    store: TagStore,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    if name == "list_tags":
        return {"tags": store.list_tags(str(arguments.get("filter") or ""), now=now)}
    if name == "latest_pi_tag":
        return store.latest_pi_tag(str(arguments.get("tag") or ""), now=now)
    if name == "query_pi_tag":
        return store.query_pi_tag(
            str(arguments.get("tag") or ""),
            None if arguments.get("start") is None else str(arguments.get("start")),
            None if arguments.get("end") is None else str(arguments.get("end")),
            None if arguments.get("agg") is None else str(arguments.get("agg")),
            now=now,
        )
    return {"error": f"unknown tool {name}", "points": []}


def _desk_now(now: datetime | None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _requested_sources(question: str) -> list[str]:
    text = question or ""
    upper = text.upper()
    low = text.lower()
    found: list[str] = []

    def add(source: str) -> None:
        if source and source not in found:
            found.append(source)

    for spec in catalog().values():
        if spec.tag.upper() in upper:
            add(spec.source)
    for source, aliases in _FEED_ALIASES:
        if any(alias in low for alias in aliases):
            add(source)
    return found


def _feed_label(source: str) -> str:
    return _FEED_NAMES.get(source, source)


def _confession(source: str, state: str) -> str:
    """Name the feed and its state. A live feed is not called down."""
    label = _feed_label(source)
    if state == FEED_OK:
        return f"{label} feed is ok; no current reading."
    return f"{label} feed is down ({state}); no current reading."


def _readings(text: str) -> list[str]:
    return [match.group("num") for match in _READING.finditer(text or "") if match.group("num")]


def _call_source(call: dict[str, Any]) -> str | None:
    result = call.get("result") or {}
    source = result.get("source")
    if source:
        return str(source)
    arguments = call.get("arguments") or {}
    spec = spec_for(str(arguments.get("tag") or ""))
    return None if spec is None else spec.source


def _backed(reading: str, numbers: list[float]) -> bool:
    """True when this signed reading matches a tool number. The minus stays on the value."""
    token = reading.strip()
    negative = token.startswith("-")
    if negative:
        token = token[1:]
    try:
        value = float(token)
    except ValueError:
        return False
    if negative:
        value = -value
    return any(abs(value - number) <= 1e-6 * max(1.0, abs(number)) for number in numbers)


def _tool_numbers(calls: list[dict[str, Any]]) -> list[float]:
    numbers: list[float] = []
    for call in calls:
        if call.get("name") not in {"latest_pi_tag", "query_pi_tag"}:
            continue
        result = call.get("result") or {}
        if str(result.get("source_state") or "") != FEED_OK or result.get("error"):
            continue
        value = result.get("aggregate_value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            numbers.append(float(value))
        for point in result.get("points") or []:
            if not isinstance(point, dict):
                continue
            point_value = point.get("value")
            if isinstance(point_value, (int, float)) and not isinstance(point_value, bool):
                numbers.append(float(point_value))
    return numbers


def _down_sources(sources: list[str], store: TagStore, now: datetime) -> list[str]:
    return [source for source in sources if resolve_feed_state(source, store=store, now=now) != FEED_OK]


def _confession_source(
    requested: list[str],
    calls: list[dict[str, Any]],
    store: TagStore,
    now: datetime,
) -> tuple[str, str]:
    down = _down_sources(requested, store, now)
    if down:
        source = down[0]
        return source, resolve_feed_state(source, store=store, now=now)
    for call in calls:
        source = _call_source(call)
        if source is None:
            continue
        state = resolve_feed_state(source, store=store, now=now)
        if state != FEED_OK:
            return source, state
    if requested:
        source = requested[0]
        return source, resolve_feed_state(source, store=store, now=now)
    for _name, source in FEED_ORDER:
        state = resolve_feed_state(source, store=store, now=now)
        if state != FEED_OK:
            return source, state
    return "ercot", resolve_feed_state("ercot", store=store, now=now)


def _drop_other_feeds(
    calls: list[dict[str, Any]],
    requested: list[str],
    down: list[str],
) -> list[dict[str, Any]]:
    """A down requested feed cannot be answered from some other feed."""
    if not down:
        return calls
    allowed = set(requested)
    kept: list[dict[str, Any]] = []
    for call in calls:
        source = _call_source(call)
        if source is not None and source not in allowed and call.get("name") in {"latest_pi_tag", "query_pi_tag"}:
            continue
        kept.append(call)
    return kept


def _guard_message(
    question: str,
    message: str,
    calls: list[dict[str, Any]],
    store: TagStore,
    now: datetime,
) -> tuple[str, list[dict[str, Any]]]:
    """Replace an unbacked reading with one confession. Leave a number-free answer alone."""
    requested = _requested_sources(question)
    down = _down_sources(requested, store, now)
    kept = _drop_other_feeds(calls, requested, down)
    readings = _readings(message)
    if not readings or all(_backed(reading, _tool_numbers(kept)) for reading in readings):
        return message, kept
    source, state = _confession_source(requested, kept, store, now)
    return _confession(source, state), kept


def ask_desk(
    question: str,
    store: TagStore | None = None,
    *,
    host: str | None = None,
    model: str | None = None,
    now: datetime | None = None,
    chat: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Ask the local model to call tag tools, and write the exchange to the audit log.

    See ``_ask_desk`` for the behavior. The audit write is best-effort and
    never changes the answer.
    """
    moment = _desk_now(now)
    result = _ask_desk(question, store, host=host, model=model, now=moment, chat=chat)
    _audit_exchange(question, result, moment)
    return result


def _rows(result: Any) -> int:
    if not isinstance(result, dict):
        return 0
    for key in ("points", "tags"):
        if isinstance(result.get(key), list):
            return len(result[key])
    return 1 if result.get("aggregate_value") is not None else 0


def _audit_exchange(question: str, result: dict[str, Any], moment: datetime) -> None:
    actor = f"model:{result.get('model') or ollama_model()}"
    calls = [c for c in result.get("calls") or [] if isinstance(c, dict)]
    for call in calls:
        audit_record(
            "tool_call",
            actor,
            str(call.get("name") or ""),
            {
                "arguments": call.get("arguments") or {},
                "rows": _rows(call.get("result")),
                "source_state": (call.get("result") or {}).get("source_state"),
            },
            now=moment,
        )
    audit_record(
        "model_call",
        actor,
        "ask",
        {
            "question": (question or "").strip(),
            "ok": bool(result.get("ok")),
            "tools": [str(c.get("name") or "") for c in calls],
            "guard": result.get("guard") or "",
            "error": result.get("error"),
        },
        now=moment,
    )


def _ask_desk(
    question: str,
    store: TagStore | None = None,
    *,
    host: str | None = None,
    model: str | None = None,
    now: datetime | None = None,
    chat: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Ask the local model to call tag tools.

    The returned ``calls`` list is what the dashboard charts. Assistant prose
    is kept as ``message`` and is not treated as a measurement.
    """
    text = (question or "").strip()
    base = (host or ollama_host()).rstrip("/")
    chosen = (model or ollama_model()).strip()
    tag_store = store or get_store()
    moment = _desk_now(now)
    if not text:
        return {"ok": False, "host": base, "model": chosen, "calls": [], "error": "empty question"}

    if chat is None:
        probe = probe_ollama(base)
        if not probe.get("ok"):
            return {
                "ok": False,
                "host": base,
                "model": chosen,
                "calls": [],
                "message": "",
                "error": probe.get("message") or "source unavailable",
            }

    requested = _requested_sources(text)
    down = _down_sources(requested, tag_store, moment)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt(moment)},
        {"role": "user", "content": text},
    ]
    calls: list[dict[str, Any]] = []
    note = ""
    try:
        client_cm = None if chat is not None else httpx.Client(timeout=httpx.Timeout(90.0, connect=2.0))
        client = None if client_cm is None else client_cm.__enter__()
        try:
            for _round in range(3):
                if chat is not None:
                    message = chat(messages) or {}
                else:
                    body: dict[str, Any] = {
                        "model": chosen,
                        "messages": messages,
                        "tools": TOOLS,
                        "stream": False,
                        "think": False,
                        "options": {"temperature": 0},
                    }
                    response = client.post(f"{base}/api/chat", json=body)
                    if response.status_code == 400 and "think" in response.text.lower():
                        body.pop("think", None)
                        response = client.post(f"{base}/api/chat", json=body)
                    response.raise_for_status()
                    message = (response.json() or {}).get("message") or {}
                tool_calls = message.get("tool_calls") or []
                note = str(message.get("content") or "")
                messages.append(
                    {
                        "role": "assistant",
                        "content": note,
                        "tool_calls": tool_calls,
                    }
                )
                if not tool_calls:
                    break
                for call in tool_calls:
                    fn = call.get("function") if isinstance(call, dict) else None
                    if not isinstance(fn, dict):
                        continue
                    name = str(fn.get("name") or "")
                    arguments = _arguments(fn.get("arguments"))
                    spec = spec_for(str(arguments.get("tag") or ""))
                    if (
                        name in {"latest_pi_tag", "query_pi_tag"}
                        and down
                        and spec is not None
                        and spec.source not in requested
                    ):
                        result = {
                            "tag": spec.tag,
                            "unit": spec.unit,
                            "source": spec.source,
                            "source_state": "blocked",
                            "aggregate_value": None,
                            "points": [],
                            "error": "cross-feed substitution refused",
                            "message": "Cannot fill in a down feed from another feed.",
                        }
                    else:
                        result = _execute(name, arguments, tag_store, now=moment)
                        if name == "list_tags" and down:
                            allowed = set(requested)
                            result["tags"] = [
                                row
                                for row in (result.get("tags") or [])
                                if isinstance(row, dict) and row.get("source") in allowed
                            ]
                        calls.append({"name": name, "arguments": arguments, "result": result})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_name": name,
                            "content": json.dumps(result, default=str),
                        }
                    )
        finally:
            if client_cm is not None:
                client_cm.__exit__(None, None, None)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "host": base,
            "model": chosen,
            "calls": calls,
            "message": note,
            "error": f"source unavailable: {exc}",
        }

    guarded, calls = _guard_message(text, note.strip(), calls, tag_store, moment)
    return {
        "guard": "rewritten" if guarded != note.strip() else "passed",
        "ok": True,
        "host": base,
        "model": chosen,
        "calls": calls,
        "message": guarded,
        "error": None,
    }
