"""
Append-only audit log: one JSONL file per UTC day, hash-chained across days.

Each record::

    {"seq", "ts_utc", "kind", "actor", "action", "detail", "prev_hash", "hash"}

``hash`` is SHA-256 over ``prev_hash`` plus the canonical JSON of the record
without ``hash``. Changing, removing, or reordering any line breaks ``verify()``.

Chain order is file-name order, then line order. A record goes into the
newer of (its own UTC day, the newest file's day), so a backdated event or a
clock step back can never land in an older file. ``ts_utc`` keeps the
event's own time.

A crash mid-write can leave a last line with no newline. Before the next
append, that fragment is cut and a ``system`` record names the bytes dropped
and their SHA-256, so the repair is itself on the chain.

``head.json`` beside the day files holds the newest seq and hash. ``verify()``
compares it, which catches a truncated tail or a deleted newest file. Someone
who can rewrite both the files and ``head.json`` can still hide a truncation;
this is tamper-evidence against accidents and casual edits, not a signature.

Secrets never land here: credential-looking keys, and ``key=value`` or
``Bearer ...`` patterns inside strings, are replaced with ``[redacted]``
before hashing. Files are created 0600. ``record()`` never raises into the
desk; a failed write is reported through ``last_error``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

try:  # POSIX: serialize writers across processes (desk + API on one box).
    import fcntl
except ImportError:  # pragma: no cover - Windows falls back to the thread lock only
    fcntl = None  # type: ignore[assignment]

from spire_reactor.contracts import AUDIT_KINDS, AuditEvent

GENESIS = "0" * 64
_SECRET_NAME = r"api[_-]?key|apikey|secret|token|password|passwd|authorization|credential|subscription[_-]?key"
_SECRET_KEY = re.compile(rf"({_SECRET_NAME})", re.IGNORECASE)
_SECRET_PAIR = re.compile(rf"(?P<k>\b(?:{_SECRET_NAME})\b\s*[=:]\s*)(?P<v>[^\s&\"',;]+)", re.IGNORECASE)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_MAX_TEXT = 2000
_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
_HEAD = "head.json"


def audit_dir() -> Path:
    """``OPENALPHA_AUDIT_DIR`` or ``logs/audit`` in the repo."""
    raw = (os.getenv("OPENALPHA_AUDIT_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[2] / "logs" / "audit"


def _scrub_text(text: str) -> str:
    # Tokens first, so "Authorization: Bearer x" loses x and not only the word Bearer.
    text = _BEARER.sub(lambda m: m.group(1) + " [redacted]", text)
    return _SECRET_PAIR.sub(lambda m: m.group("k") + "[redacted]", text)


def _clean(value: Any, depth: int = 0) -> Any:
    """JSON-safe copy with credentials redacted and long text cut."""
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
    text = _scrub_text(str(value))
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "…[cut]"


def _canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(prev_hash: str, body: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _canonical(body)).encode("utf-8")).hexdigest()


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _open_private(path: Path, flags: int) -> int:
    return os.open(path, flags, 0o600)


class AuditLog:
    """Implements ``contracts.AuditSink``. Safe across threads and processes on one box."""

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
        """
        All records, or one UTC day's (``YYYY-MM-DD``), in chain order.

        A line that is not a JSON object comes back as ``{"_unparseable": ...}``.
        """
        paths = self.files()
        if day:
            paths = [p for p in paths if p.name == f"{day}.jsonl"]
        rows: list[dict[str, Any]] = []
        for path in paths:
            text = path.read_bytes().decode("utf-8", errors="replace")
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    row = None
                rows.append(row if isinstance(row, dict) else {"_unparseable": line[:200]})
        return rows

    def head(self) -> dict[str, Any] | None:
        try:
            payload = json.loads((self.directory / _HEAD).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def verify(self) -> bool:
        return not self.problems()

    def problems(self) -> list[str]:
        """Every break in the chain, as plain sentences. Empty means intact. Never raises."""
        try:
            return self._problems()
        except Exception as exc:  # noqa: BLE001 - a checker fails closed, it does not crash
            return [f"audit check failed: {type(exc).__name__}: {exc}"]

    def _problems(self) -> list[str]:
        found: list[str] = []
        prev = GENESIS
        expected_seq = 1
        for row in self.records():
            if "_unparseable" in row:
                found.append(f"unparseable line near seq {expected_seq}")
                continue
            seq = _as_int(row.get("seq"))
            label = row.get("seq") if seq is None else seq
            body = {k: v for k, v in row.items() if k != "hash"}
            if row.get("prev_hash") != prev:
                found.append(f"seq {label}: prev_hash does not match the record before it")
            if seq != expected_seq:
                found.append(f"seq {label}: expected {expected_seq}")
            if _digest(str(row.get("prev_hash")), body) != row.get("hash"):
                found.append(f"seq {label}: hash does not match its content")
            prev = str(row.get("hash"))
            expected_seq = (seq if seq is not None else expected_seq) + 1
        head = self.head()
        if head is not None:
            last_seq = expected_seq - 1
            head_seq = _as_int(head.get("seq"))
            if head_seq is not None and head_seq > last_seq:
                found.append(f"tail truncated: head.json says seq {head_seq}, newest record is seq {last_seq}")
            elif head_seq == last_seq and head.get("hash") != prev:
                found.append(f"seq {last_seq}: newest hash does not match head.json")
        return found

    # -- writing -----------------------------------------------------------

    def _newest_file(self) -> Path | None:
        files = self.files()
        return files[-1] if files else None

    def _repair_partial_tail(self, path: Path) -> dict[str, Any] | None:
        """Cut a last line that has no newline. Returns what was cut, or None."""
        with path.open("rb+") as handle:
            data = handle.read()
            if not data or data.endswith(b"\n"):
                return None
            cut = data.rfind(b"\n") + 1
            fragment = data[cut:]
            handle.truncate(cut)
            handle.flush()
            os.fsync(handle.fileno())
        return {
            "file": path.name,
            "dropped_bytes": len(fragment),
            "fragment_sha256": hashlib.sha256(fragment).hexdigest(),
        }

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
                if isinstance(row, dict) and "hash" in row and _as_int(row.get("seq")) is not None:
                    return int(row["seq"]), str(row["hash"])
        return 0, GENESIS

    def append(self, event: AuditEvent) -> dict[str, Any]:
        if event.kind not in AUDIT_KINDS:
            raise ValueError(f"audit kind {event.kind!r} is not one of {sorted(AUDIT_KINDS)}")
        moment = event.ts_utc if event.ts_utc.tzinfo else event.ts_utc.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock_fd = _open_private(self.directory / ".lock", os.O_RDWR | os.O_CREAT)
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                newest = self._newest_file()
                if newest is not None:
                    repaired = self._repair_partial_tail(newest)
                    if repaired is not None:
                        self._write_locked("system", "audit", "repair_partial_tail", repaired, moment)
                return self._write_locked(event.kind, event.actor, event.action, event.detail, moment)
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def _write_locked(
        self, kind: str, actor: str, action: str, detail: dict[str, Any] | None, moment: datetime
    ) -> dict[str, Any]:
        # Re-read the tail every time so a second writer process can't fork the chain.
        seq, prev = self._load_tail()
        body = {
            "seq": seq + 1,
            "ts_utc": moment.isoformat(),
            "kind": kind,
            "actor": str(actor),
            "action": str(action),
            "detail": _clean(dict(detail or {})),
            "prev_hash": prev,
        }
        record = {**body, "hash": _digest(prev, body)}
        day = moment.date()
        newest = self._newest_file()
        if newest is not None:
            match = _FILE.match(newest.name)
            if match:
                day = max(day, date.fromisoformat(match.group(1)))
        path = self.directory / f"{day.isoformat()}.jsonl"
        fd = _open_private(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            os.write(fd, (_canonical(record) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        self._write_head(record)
        return record

    def _write_head(self, record: dict[str, Any]) -> None:
        tmp = self.directory / (_HEAD + ".tmp")
        fd = _open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        try:
            os.write(fd, json.dumps({"seq": record["seq"], "hash": record["hash"]}).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp.replace(self.directory / _HEAD)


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
