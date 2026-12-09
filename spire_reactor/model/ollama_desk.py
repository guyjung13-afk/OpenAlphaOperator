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
from datetime import datetime, timezone
from typing import Any

import httpx

from spire_reactor.tags.schema import catalog, desk_timezone, desk_timezone_name, spec_for
from spire_reactor.tags.staleness import (
    FEED_ORDER,
    FeedState,
    evaluate_all,
    evaluate_source,
    is_live,
    normalize_state,
)
from spire_reactor.tags.store import TagStore, get_store

DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3.5:9b"

_SOURCE_NAMES: dict[str, str] = {src: name for name, src in FEED_ORDER}
_NUMBER_RE = re.compile(r"\d")
_DERIVED_RE = re.compile(r"\b(heat\s+rate|houston[\s–-]+north|hub\s+spread)\b", re.IGNORECASE)
_SOURCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pjm",
        re.compile(
            r"\b(pjm|western\s+hub|eastern\s+hub|aep[\s-]+dayton|dominion\s+hub)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "eia",
        re.compile(
            r"\b(eia|henry\s+hub|rngwhhd|natural\s+gas|gas\s+price|gas\s+spot)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "open-meteo",
        re.compile(
            r"\b(open[\s-]*meteo|weather|temperature|temp|wind|humidity)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ercot",
        re.compile(
            r"\b(ercot|hb_houston|hb_north|hb_south|hb_west|hb_pan|hb_busavg|hb_hubavg|"
            r"lz_houston|lz_north|lz_south|lz_west|lz_aen|lz_cps|lz_lcra|lz_raybn|"
            r"houston\s+hub|north\s+hub|south\s+hub|west\s+hub|load\s+zone|"
            r"houston\s+(?:hub\s+)?lmp|north\s+(?:hub\s+)?lmp|south\s+(?:hub\s+)?lmp|"
            r"west\s+(?:hub\s+)?lmp|houston[\s–-]+north|hub\s+spread|prc|eea)\b",
            re.IGNORECASE,
        ),
    ),
)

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
                "Return the most recent live stored sample for one tag. "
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
                "Read stored public samples for one live tag over a time range. "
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


def _utc_moment(now: datetime | None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _requested_sources(question: str) -> set[str]:
    """Identify which public feeds a desk question explicitly asks about."""
    text = question or ""
    upper = text.upper()
    sources: set[str] = set()
    for spec in catalog().values():
        if spec.tag.upper() in upper:
            sources.add(spec.source)
    for source, pattern in _SOURCE_PATTERNS:
        if pattern.search(text):
            sources.add(source)
    if re.search(r"\bheat\s+rate\b", text, re.IGNORECASE):
        sources.update({"ercot", "eia"})
    return sources


def _is_derived_question(question: str) -> bool:
    return bool(_DERIVED_RE.search(question or ""))


def _confess_source(source: str, state: FeedState) -> str:
    name = _SOURCE_NAMES.get(source, source)
    if state == FeedState.NOT_CONNECTED:
        return f"{name} feed is down (not connected). No live reading is available."
    if state == FeedState.STALE:
        return f"{name} feed is down (stale, not live). Cannot present a stale value as current."
    if state == FeedState.RETAINED:
        return (
            f"{name} feed is down (retained after failed refresh, not live). "
            "Cannot present a retained value as current."
        )
    if state == FeedState.SYNTHETIC:
        return f"{name} feed is down (synthetic, not live). No live reading is available."
    return f"{name} feed is down (unavailable). No live reading is available."


def _confess_sources(sources: list[str], evaluated: dict[str, dict[str, Any]]) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for source in sources:
        if source in seen:
            continue
        seen.add(source)
        row = evaluated.get(source) or {}
        state = normalize_state(row.get("state"))
        parts.append(_confess_source(source, state))
    return " ".join(parts)


def system_prompt(now: datetime | None = None, *, store: TagStore | None = None) -> str:
    """Clock is injected on every call so 'last hour' has a real anchor."""
    moment = _utc_moment(now)
    tz_name = desk_timezone_name()
    local = moment.astimezone(desk_timezone())
    names = ", ".join(spec.tag for spec in catalog().values())
    status_line = ""
    if store is not None:
        rows = evaluate_all(store=store, now=moment)
        summary = ", ".join(f"{row['name']}={row['state']}" for row in rows)
        status_line = f"Current feed states: {summary}\n"
    return (
        "You translate one desk question into tag tool calls. "
        "You do not invent measurements, prices, or timestamps.\n"
        f"Current time UTC: {moment.isoformat()}\n"
        f"Desk timezone: {tz_name}\n"
        f"Current time in {tz_name}: {local.isoformat()}\n"
        f"{status_line}"
        "For latest, current, or most recent, call latest_pi_tag with the tag only. "
        "Do not call query_pi_tag with start=now and end=now.\n"
        "query_pi_tag is only for a range. Resolve 'last hour' from this clock "
        "into absolute UTC with start before end. One call per tag.\n"
        f"Known tags: {names}\n"
        "If a feed is unavailable, not connected, stale, retained, or synthetic, "
        "or a tool returns an error or no stored sample, state clearly that the feed "
        "is down or not live and supply no number. Never guess a number, never fill in "
        "a value from another feed, and never present a stale or retained value as current."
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


def _call_is_live_data(call: dict[str, Any]) -> bool:
    if call.get("name") not in {"latest_pi_tag", "query_pi_tag"}:
        return False
    result = call.get("result") or {}
    if not is_live(result.get("source_state")):
        return False
    if result.get("error"):
        return False
    return bool(result.get("points")) or result.get("aggregate_value") is not None


def ask_desk(
    question: str,
    store: TagStore | None = None,
    *,
    host: str | None = None,
    model: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Ask the local model to call tag tools.

    The returned ``calls`` list is what the dashboard charts. Assistant prose
    is kept as ``message`` and is not treated as a measurement. Non-live feeds
    never contribute numbers, and down feeds always receive an explicit confession.
    """
    text = (question or "").strip()
    base = (host or ollama_host()).rstrip("/")
    chosen = (model or ollama_model()).strip()
    tag_store = store or get_store()
    moment = _utc_moment(now)
    if not text:
        return {"ok": False, "host": base, "model": chosen, "calls": [], "error": "empty question"}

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

    evaluated = {row["source"]: row for row in evaluate_all(store=tag_store, now=moment)}
    requested = _requested_sources(text)
    derived_question = _is_derived_question(text)
    down_requested = [
        source
        for source in sorted(requested)
        if not is_live(evaluated.get(source) or evaluate_source(source, store=tag_store, now=moment))
    ]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt(moment, store=tag_store)},
        {"role": "user", "content": text},
    ]
    calls: list[dict[str, Any]] = []
    note = ""
    try:
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=2.0)) as client:
            for _round in range(3):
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
                    if name in {"latest_pi_tag", "query_pi_tag"} and requested and down_requested:
                        spec = spec_for(str(arguments.get("tag") or ""))
                        if spec is not None and spec.source not in requested:
                            refused = {
                                "tag": spec.tag,
                                "unit": spec.unit,
                                "source": spec.source,
                                "source_state": "blocked",
                                "aggregate_value": None,
                                "points": [],
                                "error": "cross-feed substitution refused",
                                "message": "Cannot fill in a down feed from another feed.",
                            }
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_name": name,
                                    "content": json.dumps(refused, default=str),
                                }
                            )
                            continue
                    result = _execute(name, arguments, tag_store, now=moment)
                    calls.append({"name": name, "arguments": arguments, "result": result})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_name": name,
                            "content": json.dumps(result, default=str),
                        }
                    )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "host": base,
            "model": chosen,
            "calls": calls,
            "message": note,
            "error": f"source unavailable: {exc}",
        }

    # If a derived question has any non-live input, drop partial numbers and confess.
    if derived_question and down_requested:
        calls = [call for call in calls if not _call_is_live_data(call)]

    live_calls = [call for call in calls if _call_is_live_data(call)]
    non_live_calls = [
        call
        for call in calls
        if call.get("name") in {"latest_pi_tag", "query_pi_tag"}
        and not _call_is_live_data(call)
    ]
    clean_note = note.strip()

    if down_requested and not live_calls:
        clean_note = _confess_sources(down_requested, evaluated)
    elif down_requested and live_calls:
        live_bits: list[str] = []
        for call in live_calls:
            res = call.get("result") or {}
            tag = str(res.get("tag") or "")
            unit = str(res.get("unit") or "")
            val = res.get("aggregate_value")
            if val is None and res.get("points"):
                val = (res["points"][-1] or {}).get("value")
            if tag and val is not None:
                live_bits.append(f"{tag} is {val} {unit}.".strip())
        confession = _confess_sources(down_requested, evaluated)
        clean_note = " ".join([*live_bits, confession]).strip()
    elif non_live_calls and not live_calls:
        parts: list[str] = []
        seen_pairs: set[tuple[str, FeedState]] = set()
        for call in non_live_calls:
            res = call.get("result") or {}
            src = str(res.get("source") or "")
            st = normalize_state(res.get("source_state"))
            if src and (src, st) not in seen_pairs:
                seen_pairs.add((src, st))
                parts.append(_confess_source(src, st))
        if parts:
            clean_note = " ".join(parts)
        else:
            clean_note = "Requested tag is unavailable. No live reading is available."
    elif not live_calls and not any(call.get("name") == "list_tags" for call in calls):
        if _NUMBER_RE.search(clean_note):
            clean_note = "No live tag reading was returned; cannot supply a number."

    return {
        "ok": True,
        "host": base,
        "model": chosen,
        "calls": calls,
        "message": clean_note,
        "error": None,
    }
