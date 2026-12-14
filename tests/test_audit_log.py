"""Hash-chained audit log: append, verify, tamper detection, redaction."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from spire_reactor.audit.log import GENESIS, AuditLog, audit_dir, get_audit_log, record
from spire_reactor.contracts import AuditEvent, AuditSink
from spire_reactor.model.ollama_desk import ask_desk
from spire_reactor.tags.store import TagStore

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 13, 23, 50, tzinfo=timezone.utc)


def _event(action: str = "pull", at: datetime = T0, **detail: object) -> AuditEvent:
    return AuditEvent(kind="ingest", actor="ingest", action=action, ts_utc=at, detail=dict(detail))


def test_log_satisfies_the_sink_contract(tmp_path: Path) -> None:
    assert isinstance(AuditLog(tmp_path), AuditSink)


def test_chain_links_and_verifies(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    first = log.append(_event("a"))
    second = log.append(_event("b"))
    assert first["seq"] == 1 and first["prev_hash"] == GENESIS
    assert second["seq"] == 2 and second["prev_hash"] == first["hash"]
    assert log.verify()
    assert log.problems() == []


def test_chain_continues_across_utc_days(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    log.append(_event("late", T0))
    nxt = log.append(_event("early", T0 + timedelta(minutes=20)))
    assert sorted(p.name for p in log.files()) == ["2026-12-13.jsonl", "2026-12-14.jsonl"]
    assert nxt["seq"] == 2
    assert log.verify()


def test_second_writer_on_same_folder_extends_the_same_chain(tmp_path: Path) -> None:
    desk, api = AuditLog(tmp_path), AuditLog(tmp_path)
    desk.append(_event("desk"))
    api.append(_event("api"))
    desk.append(_event("desk-again"))
    assert [r["seq"] for r in desk.records()] == [1, 2, 3]
    assert desk.verify()


def _rewrite(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_edited_value_is_detected(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(3):
        log.append(_event("pull", count=i))
    path = log.files()[0]
    lines = path.read_text(encoding="utf-8").splitlines()
    row = json.loads(lines[1])
    row["detail"]["count"] = 99
    lines[1] = json.dumps(row, sort_keys=True, separators=(",", ":"))
    _rewrite(path, lines)
    assert not log.verify()
    assert any("seq 2: hash does not match" in p for p in log.problems())


def test_deleted_line_is_detected(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(3):
        log.append(_event("pull", count=i))
    path = log.files()[0]
    lines = path.read_text(encoding="utf-8").splitlines()
    _rewrite(path, [lines[0], lines[2]])
    assert not log.verify()


def test_reordered_lines_are_detected(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(3):
        log.append(_event("pull", count=i))
    path = log.files()[0]
    lines = path.read_text(encoding="utf-8").splitlines()
    _rewrite(path, [lines[0], lines[2], lines[1]])
    assert not log.verify()


def test_credentials_are_redacted_before_hashing(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    row = log.append(
        _event(
            "setup",
            settings={"EIA_API_KEY": "abc123", "nested": {"Authorization": "Bearer x", "host": "127.0.0.1"}},
            pjm_token="t0k",
        )
    )
    text = log.files()[0].read_text(encoding="utf-8")
    assert "abc123" not in text and "Bearer x" not in text and "t0k" not in text
    assert row["detail"]["settings"]["EIA_API_KEY"] == "[redacted]"
    assert row["detail"]["settings"]["nested"]["host"] == "127.0.0.1"
    assert log.verify()


def test_non_finite_numbers_and_datetimes_are_stored_as_text(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    row = log.append(_event("pull", value=float("nan"), as_of=T0))
    assert row["detail"]["value"] == "nan"
    assert row["detail"]["as_of"] == T0.isoformat()
    assert log.verify()


def test_unknown_kind_is_refused(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    with pytest.raises(ValueError):
        log.append(AuditEvent(kind="gossip", actor="x", action="y", ts_utc=T0))
    assert log.files() == []


def test_record_is_best_effort(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way", encoding="utf-8")
    log = AuditLog(blocker)
    assert record("ingest", "ingest", "pull", {"n": 1}, now=T0, log=log) is None
    assert log.last_error


def test_audit_dir_follows_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENALPHA_AUDIT_DIR", str(tmp_path / "x"))
    assert audit_dir() == tmp_path / "x"
    assert get_audit_log().directory == tmp_path / "x"


def test_ask_desk_writes_model_and_tool_records() -> None:
    def chat(messages: list[dict]) -> dict:
        if len(messages) == 2:
            return {"content": "", "tool_calls": [{"function": {"name": "list_tags", "arguments": {}}}]}
        return {"content": "Tags listed.", "tool_calls": []}

    result = ask_desk("which tags are there", TagStore(), now=T0, chat=chat)
    assert result["ok"] is True
    rows = get_audit_log().records()
    kinds = [(r["kind"], r["action"]) for r in rows]
    assert ("tool_call", "list_tags") in kinds
    model = [r for r in rows if r["kind"] == "model_call"][-1]
    assert model["detail"]["question"] == "which tags are there"
    assert model["detail"]["tools"] == ["list_tags"]
    assert model["detail"]["guard"] in {"passed", "rewritten"}
    assert get_audit_log().verify()
