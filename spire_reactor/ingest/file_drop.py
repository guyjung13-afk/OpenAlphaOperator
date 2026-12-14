"""
File-drop connector: CSV or Parquet files in a local folder become tags.

In v1 the drop folder holds public or sample data only. It is the shape a
customer lake will plug into later, not a place for confidential data today.

This is the stand-in for a customer data lake. It needs no vendor SDK and
no credentials, and it uses the same ``Connector`` contract a lake, SQL,
or stream adapter will use later.

Set ``OPENALPHA_FILE_DROP_DIR`` to a folder that holds ``manifest.json``::

    {
      "stale_after_hours": 24,
      "datasets": [
        {
          "file": "hub_prices.csv",
          "tag": "FILE.HUB_PRICE.USD_MWH",
          "unit": "USD/MWh",
          "description": "Hub price export from the operator's historian",
          "ts_column": "timestamp",
          "value_column": "price",
          "timezone": "UTC",
          "cadence": "instant"
        }
      ]
    }

Rules:
  * No folder set: the source is ``not_connected`` and stores nothing.
  * A file must sit inside the drop folder. Paths that escape it are refused.
  * A dataset may not use a built-in public tag or a public family
    (WX, EIA, ERCOT, PJM), so a file can never stand in for a live public feed.
  * Rows with a bad timestamp or value are skipped and counted, never guessed.
  * The newest 800 rows per dataset are kept, matching the store's cap.
  * A file larger than ``OPENALPHA_FILE_DROP_MAX_MB`` (default 50) is refused
    before it is read, so one oversized export cannot stall the desk.
  * Parquet needs ``pyarrow`` (pinned in requirements.txt).
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from spire_reactor.tags.schema import (
    QUALITY_GOOD,
    TagSpec,
    _builtin_catalog,
    clear_source_specs,
    register_source_specs,
    sanitize_token,
)
from spire_reactor.tags.staleness import register_cutoffs

SOURCE = "file-drop"
PUBLIC_FAMILIES = frozenset({"WX", "EIA", "ERCOT", "PJM"})
MAX_ROWS = 800
DEFAULT_STALE_HOURS = 24.0
DEFAULT_MAX_MB = 50.0


def max_file_bytes() -> int:
    """Largest file the drop will read, from ``OPENALPHA_FILE_DROP_MAX_MB``."""
    try:
        mb = float(os.getenv("OPENALPHA_FILE_DROP_MAX_MB") or DEFAULT_MAX_MB)
    except ValueError:
        mb = DEFAULT_MAX_MB
    if not math.isfinite(mb) or mb <= 0:
        mb = DEFAULT_MAX_MB
    return int(mb * 1024 * 1024)


def drop_dir() -> Path | None:
    raw = (os.getenv("OPENALPHA_FILE_DROP_DIR") or "").strip()
    return Path(raw).expanduser() if raw else None


def _result(ok: bool, state: str, message: str, samples: list[dict[str, Any]]) -> dict[str, Any]:
    return {"source": SOURCE, "ok": ok, "state": state, "message": message, "samples": samples}


def _tag(raw: Any) -> str:
    parts = str(raw or "").strip().split(".")
    if len(parts) != 3:
        raise ValueError(f"tag {raw!r} is not FAMILY.ENTITY.VARIABLE")
    tag = ".".join(sanitize_token(part) for part in parts)
    if tag.split(".")[0] in PUBLIC_FAMILIES or tag in _builtin_catalog():
        raise ValueError(f"tag {tag} uses a public feed family; file data cannot stand in for a public feed")
    return tag


def _inside(base: Path, name: Any) -> Path:
    path = (base / str(name or "")).resolve()
    if base.resolve() not in path.parents:
        raise ValueError(f"file {name!r} is outside the drop folder")
    if not path.is_file():
        raise ValueError(f"file {name!r} not found")
    if path.suffix.lower() not in {".csv", ".parquet"}:
        raise ValueError(f"file {name!r} is not .csv or .parquet")
    size, cap = path.stat().st_size, max_file_bytes()
    if size > cap:
        raise ValueError(f"file {name!r} is {size / 1048576:.1f} MB, over the {cap / 1048576:.0f} MB cap")
    return path


def _read_rows(path: Path, ts_column: str, value_column: str) -> list[tuple[Any, Any]]:
    import pandas as pd

    if path.suffix.lower() == ".parquet":
        frame = pd.read_parquet(path, columns=[ts_column, value_column])
    else:
        frame = pd.read_csv(path, usecols=[ts_column, value_column])
    return list(zip(frame[ts_column].tolist(), frame[value_column].tolist(), strict=True))


def _moment(raw: Any, zone: ZoneInfo) -> datetime | None:
    import pandas as pd

    try:
        stamp = pd.Timestamp(raw)
    except (TypeError, ValueError):
        return None
    if pd.isna(stamp):
        return None
    moment = stamp.to_pydatetime()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(timezone.utc)


def _number(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _dataset(base: Path, spec: dict[str, Any]) -> tuple[TagSpec, list[dict[str, Any]], int]:
    tag = _tag(spec.get("tag"))
    path = _inside(base, spec.get("file"))
    ts_column = str(spec.get("ts_column") or "timestamp")
    value_column = str(spec.get("value_column") or "value")
    unit = str(spec.get("unit") or "").strip()
    if not unit:
        raise ValueError(f"{tag}: unit is required")
    cadence = str(spec.get("cadence") or "instant")
    if cadence not in {"instant", "daily"}:
        raise ValueError(f"{tag}: cadence must be instant or daily")
    zone = ZoneInfo(str(spec.get("timezone") or "UTC"))
    rows = _read_rows(path, ts_column, value_column)
    samples: list[dict[str, Any]] = []
    skipped = 0
    for raw_ts, raw_value in rows:
        moment = _moment(raw_ts, zone)
        value = _number(raw_value)
        if moment is None or value is None:
            skipped += 1
            continue
        samples.append({"tag": tag, "ts": moment, "value": value, "unit": unit, "quality": QUALITY_GOOD})
    samples.sort(key=lambda row: row["ts"])
    samples = samples[-MAX_ROWS:]
    tag_spec = TagSpec(
        tag=tag,
        source=SOURCE,
        unit=unit,
        description=str(spec.get("description") or f"File drop {path.name}"),
        cadence=cadence,
        key=True,
    )
    return tag_spec, samples, skipped


def fetch_file_drop(directory: Path | None = None) -> dict[str, Any]:
    """One pull of every dataset in the manifest. Never raises."""
    base = directory if directory is not None else drop_dir()
    if base is None:
        clear_source_specs(SOURCE)
        return _result(False, "not_connected", "not connected", [])
    manifest_path = base / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        datasets = manifest["datasets"]
        if not isinstance(datasets, list) or not datasets:
            raise ValueError("datasets must be a non-empty list")
        stale_hours = float(manifest.get("stale_after_hours") or DEFAULT_STALE_HOURS)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _result(False, "unavailable", f"source unavailable: manifest: {exc}", [])

    register_cutoffs(SOURCE, stale_hours * 3600, stale_hours * 3600 * 4)
    specs: list[TagSpec] = []
    samples: list[dict[str, Any]] = []
    notes: list[str] = []
    for index, item in enumerate(datasets):
        label = str((item or {}).get("tag") or f"dataset {index}") if isinstance(item, dict) else f"dataset {index}"
        try:
            if not isinstance(item, dict):
                raise ValueError("entry is not an object")
            spec, rows, skipped = _dataset(base, item)
        except Exception as exc:  # noqa: BLE001 - one bad file must not hide the others
            notes.append(f"{label}: {exc}")
            continue
        if spec.tag in {s.tag for s in specs}:
            notes.append(f"{spec.tag}: listed twice; second entry ignored")
            continue
        specs.append(spec)
        samples.extend(rows)
        if skipped:
            notes.append(f"{spec.tag}: skipped {skipped} row(s) with a bad timestamp or value")
    register_source_specs(SOURCE, specs)
    if not samples:
        detail = "; ".join(notes) or "no rows"
        return _result(False, "unavailable", f"source unavailable: {detail}", [])
    message = f"file drop: {len(specs)} dataset(s), {len(samples)} row(s)"
    if notes:
        message += "; " + "; ".join(notes)
    return _result(True, "ok", message, samples)


class FileDropConnector:
    """``contracts.Connector`` for the drop folder. Disabled until the folder is set."""

    id = SOURCE
    kind = "file"

    def enabled(self) -> bool:
        return drop_dir() is not None

    def fetch(self) -> dict[str, Any]:
        return fetch_file_drop()
