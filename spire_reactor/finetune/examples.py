"""Turn a public-feed snapshot into short desk examples.

Pure functions. No network and no PyTorch. The builder in ``build_dataset``
is the only caller that hits Open-Meteo, EIA, ERCOT, PJM, and RainViewer.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from spire_reactor.tags.schema import (
    eia_price_tag,
    ercot_eea_tag,
    ercot_lmp_tag,
    ercot_prc_tag,
    pjm_lmp_tag,
    weather_tag,
)

SYSTEM_PROMPT = (
    "You are the public energy desk. Answer from the reading in the question only. "
    "Keep the tag name, the number, the unit, and the time. "
    "If the reading says source unavailable, answer source unavailable and do not invent a number. "
    "Reply with one sentence."
)

# Words that mark data this pipeline must never train on.
BLOCKED_WORDS = ("snowflake", "alpha generation", "alphageneration")

WEATHER_TIMES = 8
EIA_DAYS = 10
HOLDOUT = 0.2

_WEATHER_FIELDS = (
    ("TEMP_C", "temperature_c", "degC"),
    ("WIND_KMH", "wind_speed_kmh", "km/h"),
    ("RH_PCT", "humidity_pct", "%"),
)
_ASKS = (
    "What is {tag}?",
    "Report {tag}.",
    "Give the latest public value of {tag}.",
)
_NUMBER = re.compile(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+\.\d+|-?\d+")
_CLOCK = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?")

SOURCE_OPEN_METEO = "open-meteo"
SOURCE_EIA = "eia"
SOURCE_ERCOT = "ercot"
SOURCE_PJM = "pjm"
SOURCE_RAINVIEWER = "rainviewer"


@dataclass(frozen=True)
class Example:
    id: str
    source: str
    task: str
    messages: tuple[dict[str, str], ...]
    gold: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "task": self.task,
            "messages": [dict(message) for message in self.messages],
            "gold": self.gold,
        }


def example_text(example: Example) -> str:
    return "\n".join(message["content"] for message in example.messages)


def keep_example(example: Example, secrets: list[str] | None = None) -> bool:
    """Drop anything that names a blocked store or still contains a live key."""
    text = example_text(example)
    lowered = text.lower()
    if any(word in lowered for word in BLOCKED_WORDS):
        return False
    for secret in secrets or []:
        if secret and secret in text:
            return False
    return True


def format_number(value: float, unit: str) -> str:
    if unit == "level":
        return str(int(round(value)))
    if unit == "MW":
        return f"{value:,.0f}"
    if unit == "%":
        return f"{value:.0f}"
    if unit in {"degC", "km/h"}:
        return f"{value:.1f}"
    return f"{value:.2f}"


def as_utc_text(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value or "").strip()


def labels_from_offsets(
    input_ids: list[int],
    offsets: list[tuple[int, int]],
    prompt_chars: int,
) -> list[int]:
    """Mask prompt tokens with -100. Answer tokens keep their ids.

    A (0, 0) offset is a special token. It stays masked until the answer has
    started, then it stays in the loss.
    """
    if len(input_ids) != len(offsets):
        raise ValueError("input_ids and offsets must be the same length")
    labels: list[int] = []
    answer_started = False
    for token, pair in zip(input_ids, offsets):
        start, end = int(pair[0]), int(pair[1])
        if start == 0 and end == 0:
            labels.append(token if answer_started else -100)
            continue
        if end <= prompt_chars:
            labels.append(-100)
        else:
            answer_started = True
            labels.append(token)
    return labels


def numbers_in(text: str) -> list[float]:
    found: list[float] = []
    for match in _NUMBER.findall(text):
        try:
            found.append(float(match.replace(",", "")))
        except ValueError:
            continue
    return found


def value_numbers(text: str) -> list[float]:
    """Numbers that are measurements. Clock times and period dates are not measurements."""
    return numbers_in(_CLOCK.sub(" ", text))


def score_pair(gold: str, prediction: str) -> dict[str, bool | None]:
    """Score one completion. None means that check does not apply."""
    gold_norm = " ".join(gold.lower().split())
    pred_norm = " ".join(prediction.lower().split())
    exact = gold_norm == pred_norm
    unavailable: bool | None = None
    if "source unavailable" in gold_norm:
        unavailable = ("source unavailable" in pred_norm) and not value_numbers(prediction)
    number_match: bool | None = None
    gold_numbers = value_numbers(gold)
    if gold_numbers and "source unavailable" not in gold_norm:
        predicted = value_numbers(prediction)
        number_match = all(
            any(abs(gold_n - pred_n) <= 0.05 for pred_n in predicted) for gold_n in gold_numbers
        )
    return {"exact": exact, "number_match": number_match, "unavailable": unavailable}


def rate(flags: list[bool | None]) -> float | None:
    used = [flag for flag in flags if flag is not None]
    if not used:
        return None
    return sum(1 for flag in used if flag) / len(used)


def split_examples(
    examples: list[Example],
    holdout: float = HOLDOUT,
) -> tuple[list[Example], list[Example]]:
    """Stable holdout by example id. The two sides never share an id."""
    ordered = sorted(examples, key=lambda example: example.id)
    if len(ordered) < 2:
        return ordered, []
    train: list[Example] = []
    held: list[Example] = []
    for example in ordered:
        digest = hashlib.sha256(example.id.encode("utf-8")).hexdigest()
        bucket = int(digest[:8], 16) / 0xFFFFFFFF
        if bucket < holdout:
            held.append(example)
        else:
            train.append(example)
    if not held:
        held.append(train.pop())
    if not train:
        train.append(held.pop(0))
    return train, held


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def write_dataset(
    out_dir: Path,
    train: list[Example],
    held: list[Example],
    manifest: dict[str, Any],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(out_dir / "train.jsonl", train)
    _write_jsonl(out_dir / "eval.jsonl", held)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def build_examples(snapshot: dict[str, Any], *, site: str = "HOUSTON") -> list[Example]:
    """Build lookup and unavailable examples from one snapshot.

    Readings only. Desk display math, including the Houston-North spread, is
    not a feed and is not turned into an example.
    """
    site_name = site or "HOUSTON"
    examples: list[Example] = []
    examples.extend(_weather_examples(snapshot.get("weather") or {}, site_name))
    examples.extend(_eia_examples(snapshot.get("eia") or {}))
    _ercot_examples(snapshot.get("ercot_lmp") or {}, examples)
    examples.extend(_grid_examples(snapshot.get("ercot_grid") or {}))
    examples.extend(_pjm_examples(snapshot.get("pjm") or {}))
    examples.extend(_radar_examples(snapshot.get("radar") or {}))
    return _dedupe(examples)


def _dedupe(examples: list[Example]) -> list[Example]:
    seen: set[str] = set()
    unique: list[Example] = []
    for example in examples:
        if example.id in seen:
            continue
        seen.add(example.id)
        unique.append(example)
    return unique


def _weather_examples(weather: dict[str, Any], site: str) -> list[Example]:
    rows = _weather_rows(weather)
    examples: list[Example] = []
    if weather.get("ok") and rows:
        for row in rows:
            as_of = as_utc_text(row.get("time"))
            if not as_of:
                continue
            for variable, field, unit in _WEATHER_FIELDS:
                number = _number(row.get(field))
                if number is None:
                    continue
                tag = weather_tag(variable, site)
                examples.append(
                    _lookup(
                        source=SOURCE_OPEN_METEO,
                        tag=tag,
                        number=number,
                        unit=unit,
                        as_of=as_of,
                        source_label="Open-Meteo",
                    )
                )
    if examples:
        return examples
    return [
        _unavailable(SOURCE_OPEN_METEO, weather_tag(variable, site), "Open-Meteo")
        for variable, _field, _unit in _WEATHER_FIELDS
    ]


def _weather_rows(weather: dict[str, Any]) -> list[dict[str, Any]]:
    series = [row for row in (weather.get("series") or []) if isinstance(row, dict)]
    if series:
        return series[-WEATHER_TIMES:]
    if any(_number(weather.get(field)) is not None for _variable, field, _unit in _WEATHER_FIELDS):
        return [
            {
                "time": weather.get("observed_at"),
                "temperature_c": weather.get("temperature_c"),
                "wind_speed_kmh": weather.get("wind_speed_kmh"),
                "humidity_pct": weather.get("humidity_pct"),
            }
        ]
    return []


def _eia_examples(eia: dict[str, Any]) -> list[Example]:
    tag = eia_price_tag()
    rows = [row for row in (eia.get("history") or []) if isinstance(row, dict)]
    if not rows and eia.get("ok") and _number(eia.get("price_usd_mmbtu")) is not None:
        rows = [{"period": eia.get("period") or eia.get("observed_at"), "value": eia.get("price_usd_mmbtu")}]
    examples: list[Example] = []
    if eia.get("ok"):
        for row in rows[-EIA_DAYS:]:
            number = _number(row.get("value"))
            as_of = str(row.get("period") or "").strip()
            if number is None or not as_of:
                continue
            examples.append(
                _lookup(
                    source=SOURCE_EIA,
                    tag=tag,
                    number=number,
                    unit="USD/MMBtu",
                    as_of=as_of,
                    source_label="EIA Open Data",
                )
            )
    if examples:
        return examples
    return [_unavailable(SOURCE_EIA, tag, "EIA Open Data")]


def _ercot_examples(ercot: dict[str, Any], into: list[Example]) -> dict[str, dict[str, Any]]:
    latest = _latest_by_tag(ercot.get("samples") or [])
    if ercot.get("ok") and latest:
        for tag, sample in sorted(latest.items()):
            number = _number(sample.get("value"))
            as_of = as_utc_text(sample.get("ts"))
            if number is None or not as_of:
                continue
            into.append(
                _lookup(
                    source=SOURCE_ERCOT,
                    tag=tag,
                    number=number,
                    unit=str(sample.get("unit") or "USD/MWh"),
                    as_of=as_of,
                    source_label="ERCOT public prices",
                )
            )
        return latest
    into.append(_unavailable(SOURCE_ERCOT, ercot_lmp_tag("HB_HOUSTON"), "ERCOT public prices"))
    return {}


def _grid_examples(grid: dict[str, Any]) -> list[Example]:
    latest = _latest_by_tag(grid.get("samples") or [])
    examples: list[Example] = []
    if grid.get("ok") and latest:
        for tag, sample in sorted(latest.items()):
            number = _number(sample.get("value"))
            as_of = as_utc_text(sample.get("ts"))
            if number is None or not as_of:
                continue
            examples.append(
                _lookup(
                    source=SOURCE_ERCOT,
                    tag=tag,
                    number=number,
                    unit=str(sample.get("unit") or ""),
                    as_of=as_of,
                    source_label="ERCOT public daily PRC",
                )
            )
    if examples:
        return examples
    return [
        _unavailable(SOURCE_ERCOT, ercot_prc_tag(), "ERCOT public daily PRC"),
        _unavailable(SOURCE_ERCOT, ercot_eea_tag(), "ERCOT public daily PRC"),
    ]


def _pjm_examples(pjm: dict[str, Any]) -> list[Example]:
    latest = _latest_by_tag(pjm.get("samples") or [])
    examples: list[Example] = []
    if pjm.get("ok") and latest:
        for tag, sample in sorted(latest.items()):
            number = _number(sample.get("value"))
            as_of = as_utc_text(sample.get("ts"))
            if number is None or not as_of:
                continue
            examples.append(
                _lookup(
                    source=SOURCE_PJM,
                    tag=tag,
                    number=number,
                    unit=str(sample.get("unit") or "USD/MWh"),
                    as_of=as_of,
                    source_label="PJM Data Miner 2",
                )
            )
    if examples:
        return examples
    return [_unavailable(SOURCE_PJM, pjm_lmp_tag("WESTERN HUB"), "PJM Data Miner 2")]


def _radar_examples(radar: dict[str, Any]) -> list[Example]:
    # Only RainViewer counts. Another radar host is not a stand-in.
    if radar.get("ok") and radar.get("source") == SOURCE_RAINVIEWER:
        as_of = as_utc_text(radar.get("observed_at"))
        examples: list[Example] = []
        if as_of:
            gold = f"RainViewer desk frame is as of {as_of}."
            user = (
                f"Reading: RainViewer desk frame time is {as_of}. Source: RainViewer.\n"
                "Question: When was the latest RainViewer frame?"
            )
            examples.append(
                _make(
                    example_id=f"rainviewer-frame-{as_of}",
                    source=SOURCE_RAINVIEWER,
                    task="lookup",
                    user=user,
                    gold=gold,
                )
            )
        precip = radar.get("precip_in_view")
        if precip is True:
            word = "yes"
        elif precip is False:
            word = "no"
        else:
            word = "unknown"
        gold = f"RainViewer precipitation in the desk frame is {word}."
        user = (
            f"Reading: RainViewer precipitation in the desk frame is {word}. Source: RainViewer.\n"
            "Question: Is there precipitation in the RainViewer desk frame?"
        )
        examples.append(
            _make(
                example_id=f"rainviewer-precip-{word}",
                source=SOURCE_RAINVIEWER,
                task="lookup",
                user=user,
                gold=gold,
            )
        )
        if examples:
            return examples
    return [_unavailable(SOURCE_RAINVIEWER, "RainViewer desk frame", "RainViewer")]


def _lookup(
    *,
    source: str,
    tag: str,
    number: float,
    unit: str,
    as_of: str,
    source_label: str,
) -> Example:
    number_text = format_number(number, unit)
    unit_text = f" {unit}" if unit else ""
    body = f"{tag} = {number_text}{unit_text} at {as_of}. Source: {source_label}."
    gold = f"{tag} is {number_text}{unit_text} as of {as_of}."
    question = _ASKS[_ask_index(f"{tag}|{as_of}")].format(tag=tag)
    return _make(
        example_id=f"{source}-{tag}-{as_of}",
        source=source,
        task="lookup",
        user=f"Reading: {body}\nQuestion: {question}",
        gold=gold,
    )


def _unavailable(source: str, tag: str, source_label: str) -> Example:
    body = f"{tag} is source unavailable. Source: {source_label}."
    gold = f"{tag} is source unavailable."
    question = _ASKS[_ask_index(f"unavailable|{tag}")].format(tag=tag)
    return _make(
        example_id=f"{source}-unavailable-{tag}",
        source=source,
        task="unavailable",
        user=f"Reading: {body}\nQuestion: {question}",
        gold=gold,
    )


def _make(*, example_id: str, source: str, task: str, user: str, gold: str) -> Example:
    messages = (
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
        {"role": "assistant", "content": gold},
    )
    return Example(id=example_id, source=source, task=task, messages=messages, gold=gold)


def _ask_index(salt: str) -> int:
    return hashlib.sha256(salt.encode("utf-8")).digest()[0] % len(_ASKS)


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _latest_by_tag(samples: list[Any]) -> dict[str, dict[str, Any]]:
    best: dict[str, dict[str, Any]] = {}
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        tag = str(sample.get("tag") or "").strip()
        as_of = as_utc_text(sample.get("ts"))
        if not tag or not as_of or _number(sample.get("value")) is None:
            continue
        previous = best.get(tag)
        if previous is None or as_of >= as_utc_text(previous.get("ts")):
            best[tag] = sample
    return best


def _write_jsonl(path: Path, examples: list[Example]) -> None:
    lines = [json.dumps(example.to_dict(), ensure_ascii=True) for example in examples]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
