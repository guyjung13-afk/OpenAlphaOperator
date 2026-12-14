"""
Append-only audit log: one JSONL file per UTC day, hash-chained across days.

Each record::

    {"seq", "ts_utc", "kind", "actor", "action", "detail", "prev_hash", "hash"}

``hash`` is SHA-256 over ``prev_hash`` plus the canonical JSON of the record
without ``hash``. Changing, removing, or reordering any line breaks ``verify()``.

Secrets never land here: detail keys that look like credentials are replaced
with ``"[redacted]"`` before hashing. A failed write never takes the desk down;
``record()`` swallows I/O errors and reports them through ``last_error``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # POSIX: serialize writers across processes (desk + API on one box).
    import fcntl
except ImportError:  # pragma: no cover - Windows falls back to the thread lock only
    fcntl = None  # type: ignore[assignment]

from spire_reactor.contracts import AUDIT_KINDS, AuditEvent

GENESIS = "0" * 64
_SECRET_KEY = re.compile(r"(api[_-]?key|secret|token|password|passwd|authorization|credential)", re.IGNORECASE)
_MAX_TEXT = 2000
_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


def audit_dir() -> Path:
    """``OPENALPHA_AUDIT_DIR`` or ``logs/audit`` in the repo."""
    raw = (os.getenv("OPENALPHA_AUDIT_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[2] / "logs" / "audit"


def _clean(value: Any, depth: int = 0) -> Any:
    """JSON-safe copy with credential-looking keys redacted and long text cut."""
    if depth > 6:
        return "[depth limit]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            out[name] = "[redacted]" if _SECRET_KEY.search(name) else _clean(item, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_clean(item, depth + 1) for item in value]
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if value is None or isinstance(value, (bool, int)):
        return value
    text = str(value)
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "…[cut]"


def _canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(prev_hash: str, body: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _canonical(body)).encode("utf-8")).hexdigest()


class AuditLog:
    """Implements ``contracts.AuditSink``. Thread-safe within one process."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = Path(directory) if directory is not None else audit_dir()
        self._lock = threading.Lock()
        self.last_error: str = ""

    # -- reading -----------------------------------------------------------

    def files(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(p for p in self.directory.iterdir() if p.is_file() and _FILE.match(p.name))

    def records(self, day: str | None = None) -> list[dict[str, Any]]:
        """All records, or one UTC day's (``YYYY-MM-DD``). Unparseable lines are skipped."""
        paths = self.files()
        if day:
            paths = [p for p in paths if p.name == f"{day}.jsonl"]
        rows: list[dict[str, Any]] = []
        for path in paths:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    rows.append({"_unparseable": line[:200]})
        return rows

    def verify(self) -> bool:
        return not self.problems()

    def problems(self) -> list[str]:
        """Every break in the chain, as plain sentences. Empty means intact."""
        found: list[str] = []
        prev = GENESIS
        expected_seq = 1
        for row in self.records():
            if "_unparseable" in row:
                found.append(f"unparseable line near seq {expected_seq}")
                continue
            body = {k: v for k, v in row.items() if k != "hash"}
            if row.get("prev_hash") != prev:
                found.append(f"seq {row.get('seq')}: prev_hash does not match the record before it")
            if row.get("seq") != expected_seq:
                found.append(f"seq {row.get('seq')}: expected {expected_seq}")
            if _digest(str(row.get("prev_hash")), body) != row.get("hash"):
                found.append(f"seq {row.get('seq')}: hash does not match its content")
            prev = str(row.get("hash"))
            expected_seq = int(row.get("seq") or expected_seq) + 1
        return found

    # -- writing -----------------------------------------------------------

    def _load_tail(self) -> tuple[int, str]:
        """Seq and hash of the newest record. Reads only the end of the newest file."""
        for path in reversed(self.files()):
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 65536))
                chunk = handle.read().decode("utf-8", errors="replace")
            for line in reversed(chunk.splitlines()):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict) and "hash" in row:
                    return int(row.get("seq") or 0), str(row["hash"])
        return 0, GENESIS

    def append(self, event: AuditEvent) -> dict[str, Any]:
        if event.kind not in AUDIT_KINDS:
            raise ValueError(f"audit kind {event.kind!r} is not one of {sorted(AUDIT_KINDS)}")
        moment = event.ts_utc if event.ts_utc.tzinfo else event.ts_utc.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / ".lock").open("a") as lock_handle:
                if fcntl is not None:
                    fcntl.flock(lock_handle, fcntl.LOCK_EX)
                try:
                    return self._append_locked(event, moment)
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_handle, fcntl.LOCK_UN)

    def _append_locked(self, event: AuditEvent, moment: datetime) -> dict[str, Any]:
        # Re-read the tail every time so a second writer process can't fork the chain.
        seq, prev = self._load_tail()
        body = {
            "seq": seq + 1,
            "ts_utc": moment.isoformat(),
            "kind": event.kind,
            "actor": str(event.actor),
            "action": str(event.action),
            "detail": _clean(dict(event.detail or {})),
            "prev_hash": prev,
        }
        record = {**body, "hash": _digest(prev, body)}
        path = self.directory / f"{moment.date().isoformat()}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(_canonical(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return record


_LOG: AuditLog | None = None
_LOG_DIR: Path | None = None
_LOG_LOCK = threading.Lock()


def get_audit_log() -> AuditLog:
    """Process log for the current ``audit_dir()``. A changed env path gets a new log."""
    global _LOG, _LOG_DIR
    wanted = audit_dir()
    with _LOG_LOCK:
        if _LOG is None or _LOG_DIR != wanted:
            _LOG = AuditLog(wanted)
            _LOG_DIR = wanted
        return _LOG


def record(
    kind: str,
    actor: str,
    action: str,
    detail: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    log: AuditLog | None = None,
) -> dict[str, Any] | None:
    """Best-effort write for desk code paths. Returns the record, or None if the write failed."""
    sink = log or get_audit_log()
    event = AuditEvent(
        kind=kind,
        actor=actor,
        action=action,
        ts_utc=now or datetime.now(timezone.utc),
        detail=dict(detail or {}),
    )
    try:
        return sink.append(event)
    except (OSError, ValueError, TypeError) as exc:
        sink.last_error = f"{type(exc).__name__}: {exc}"
        return None
