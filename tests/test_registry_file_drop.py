"""Connector registry contract checks, the file-drop connector, and the wired pull."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pandas as pd
import pytest
from spire_reactor.audit import get_audit_log
from spire_reactor.ingest import desk_pull, registry
from spire_reactor.ingest.file_drop import FileDropConnector, fetch_file_drop
from spire_reactor.signals import get_tracker
from spire_reactor.tags import schema, staleness
from spire_reactor.tags.store import TagStore

pytestmark = pytest.mark.unit

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(autouse=True)
def _clean_runtime_specs() -> Iterator[None]:
    yield
    schema.clear_source_specs()
    staleness._EXTRA_CUTOFFS.clear()


def _sample(tag: str = "ERCOT.HB_NORTH.LMP", **over: Any) -> dict[str, Any]:
    row = {"tag": tag, "ts": NOW, "value": 31.5, "unit": "USD/MWh", "quality": "good"}
    row.update(over)
    return row


def _conn(cid: str, fn: Any) -> registry.FunctionConnector:
    return registry.FunctionConnector(cid, "public", fn)


# -- registry -----------------------------------------------------------------


def test_builtins_register_in_desk_order() -> None:
    ids = [c.id for c in registry.connectors()]
    assert ids[:5] == ["open-meteo", "eia", "ercot", "pjm", "file-drop"]


def test_exception_becomes_failed_pull() -> None:
    def boom() -> dict:
        raise RuntimeError("socket closed")

    out = registry.checked_fetch(_conn("ercot", boom))
    assert out == {
        "source": "ercot",
        "ok": False,
        "state": "unavailable",
        "message": "source unavailable: socket closed",
        "samples": [],
    }


def test_header_break_becomes_failed_pull_with_no_numbers() -> None:
    out = registry.checked_fetch(
        _conn(
            "ercot",
            lambda: {"source": "ercot", "ok": True, "state": "live", "samples": [_sample()]},
        )
    )
    assert out["ok"] is False and out["samples"] == []
    assert "contract check failed" in out["message"]


def test_wrong_source_name_is_refused() -> None:
    out = registry.checked_fetch(
        _conn(
            "ercot",
            lambda: {"source": "pjm", "ok": True, "state": "ok", "message": "", "samples": []},
        )
    )
    assert out["ok"] is False and "expected 'ercot'" in out["message"]


def test_bad_rows_are_dropped_and_counted_good_rows_kept() -> None:
    rows = [
        _sample(),
        _sample(value=float("nan")),
        _sample(tag=".."),
        _sample(ts=NOW.replace(tzinfo=None)),
    ]
    out = registry.checked_fetch(
        _conn(
            "ercot",
            lambda: {
                "source": "ercot",
                "ok": True,
                "state": "ok",
                "message": "ERCOT",
                "samples": rows,
            },
        )
    )
    assert out["ok"] is True
    assert len(out["samples"]) == 2  # the good row and the naive-time row read as UTC
    assert out["samples"][1]["ts"].tzinfo is not None
    assert out["message"] == "ERCOT; dropped 2 sample(s) that broke the feed contract"


def test_failed_pull_keeps_no_numbers() -> None:
    feed = {
        "source": "ercot",
        "ok": False,
        "state": "unavailable",
        "message": "x",
        "samples": [_sample()],
    }
    assert registry.checked_fetch(_conn("ercot", lambda: feed))["samples"] == []


def test_register_validates() -> None:
    with pytest.raises(ValueError):
        registry.register(registry.FunctionConnector("x", "ftp", lambda: {}))
    with pytest.raises(ValueError):
        registry.register(_conn("ercot", lambda: {}))  # already registered
    with pytest.raises(TypeError):
        registry.register(object())  # type: ignore[arg-type]


def test_pull_all_keeps_order() -> None:
    def make(cid: str):
        return _conn(
            cid,
            lambda: {
                "source": cid,
                "ok": False,
                "state": "unavailable",
                "message": "",
                "samples": [],
            },
        )

    assert [r["source"] for r in registry.pull_all([make("b"), make("a"), make("c")])] == [
        "b",
        "a",
        "c",
    ]


# -- file drop -------------------------------------------------------------------


def _drop(tmp_path: Path, datasets: list[dict], **manifest: Any) -> Path:
    (tmp_path / "manifest.json").write_text(
        json.dumps({"datasets": datasets, **manifest}), encoding="utf-8"
    )
    return tmp_path


def _csv(path: Path, rows: list[tuple[str, Any]]) -> None:
    pd.DataFrame(rows, columns=["timestamp", "price"]).to_csv(path, index=False)


DATASET = {
    "file": "hub.csv",
    "tag": "file.hub_price.usd_mwh",
    "unit": "USD/MWh",
    "ts_column": "timestamp",
    "value_column": "price",
}


def test_not_connected_without_folder() -> None:
    connector = FileDropConnector()
    assert not connector.enabled()
    assert connector.fetch() == {
        "source": "file-drop",
        "ok": False,
        "state": "not_connected",
        "message": "not connected",
        "samples": [],
    }


def test_csv_dataset_becomes_tags(tmp_path: Path) -> None:
    t1, t2 = NOW - timedelta(hours=1), NOW
    _csv(
        tmp_path / "hub.csv",
        [(t1.isoformat(), 30.0), (t2.isoformat(), "-4.5"), ("not a time", 1), (t2.isoformat(), "")],
    )
    out = fetch_file_drop(_drop(tmp_path, [DATASET]))
    assert out["ok"] is True and out["state"] == "ok"
    assert [r["value"] for r in out["samples"]] == [30.0, -4.5]
    assert "skipped 2 row(s)" in out["message"]
    spec = schema.spec_for("FILE.HUB_PRICE.USD_MWH")
    assert spec is not None and spec.source == "file-drop" and spec.unit == "USD/MWh"
    assert (
        registry.checked_fetch(registry.FunctionConnector("file-drop", "file", lambda: out))["ok"]
        is True
    )


def test_parquet_dataset(tmp_path: Path) -> None:
    pd.DataFrame({"timestamp": [NOW], "price": [12.25]}).to_parquet(tmp_path / "hub.parquet")
    out = fetch_file_drop(_drop(tmp_path, [{**DATASET, "file": "hub.parquet"}]))
    assert [r["value"] for r in out["samples"]] == [12.25]


def test_local_timezone_is_applied(tmp_path: Path) -> None:
    _csv(tmp_path / "hub.csv", [("2026-12-13 12:00", 1.0)])
    out = fetch_file_drop(_drop(tmp_path, [{**DATASET, "timezone": "America/Chicago"}]))
    assert out["samples"][0]["ts"] == datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("tag", ["ERCOT.HB_NORTH.LMP", "eia.ng.anything", "WX.HOUSTON.TEMP_C"])
def test_public_tags_and_families_are_refused(tmp_path: Path, tag: str) -> None:
    _csv(tmp_path / "hub.csv", [(NOW.isoformat(), 1.0)])
    out = fetch_file_drop(_drop(tmp_path, [{**DATASET, "tag": tag}]))
    assert out["ok"] is False and out["samples"] == []
    assert "public feed family" in out["message"]


def test_path_outside_the_folder_is_refused(tmp_path: Path) -> None:
    inner = tmp_path / "drop"
    inner.mkdir()
    _csv(tmp_path / "secret.csv", [(NOW.isoformat(), 1.0)])
    out = fetch_file_drop(_drop(inner, [{**DATASET, "file": "../secret.csv"}]))
    assert out["ok"] is False and "outside the drop folder" in out["message"]


def test_one_bad_dataset_does_not_hide_the_others(tmp_path: Path) -> None:
    _csv(tmp_path / "hub.csv", [(NOW.isoformat(), 1.0)])
    out = fetch_file_drop(
        _drop(tmp_path, [DATASET, {**DATASET, "file": "missing.csv", "tag": "FILE.OTHER.X"}])
    )
    assert out["ok"] is True and len(out["samples"]) == 1
    assert "missing.csv" in out["message"]


def test_bad_manifest_is_unavailable(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text("{not json", encoding="utf-8")
    out = fetch_file_drop(tmp_path)
    assert out["state"] == "unavailable" and out["message"].startswith(
        "source unavailable: manifest"
    )


def test_stale_after_hours_sets_the_live_window(tmp_path: Path) -> None:
    _csv(tmp_path / "hub.csv", [(NOW.isoformat(), 1.0)])
    fetch_file_drop(_drop(tmp_path, [DATASET], stale_after_hours=2))
    assert staleness.sample_is_current("file-drop", NOW - timedelta(hours=1), NOW)
    assert not staleness.sample_is_current("file-drop", NOW - timedelta(hours=3), NOW)
    with pytest.raises(ValueError):
        staleness.register_cutoffs("ercot", 1, 2)


# -- wired pull ----------------------------------------------------------------


def test_pull_stores_file_drop_tags_audits_and_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drop = tmp_path / "drop"
    drop.mkdir()
    _csv(drop / "hub.csv", [(NOW.isoformat(), 42.0)])
    _drop(drop, [DATASET])
    monkeypatch.setenv("OPENALPHA_FILE_DROP_DIR", str(drop))
    monkeypatch.setenv("OPENALPHA_DESK_HEALTH_PATH", str(tmp_path / "health.json"))
    store = TagStore(cache_path=tmp_path / "store.json")
    monkeypatch.setattr(desk_pull, "get_store", lambda: store)
    down = {
        "ok": False,
        "state": "unavailable",
        "message": "source unavailable: offline",
        "samples": [],
    }

    def fixed(name: str):
        def fn(*_a: Any, **_k: Any) -> dict:
            return {**down, "source": name}

        return fn

    monkeypatch.setattr(desk_pull, "_weather_feed", fixed("open-meteo"))
    monkeypatch.setattr(desk_pull, "_ercot_feed", fixed("ercot"))
    monkeypatch.setattr(desk_pull, "_eia_feed", fixed("eia"))

    # The desk saw both feeds ok before the outage.
    get_tracker().update({"ercot": "ok", "open-meteo": "ok"}, store, now=NOW)
    desk_pull.collect_public_desk()

    latest = store.latest_pi_tag("FILE.HUB_PRICE.USD_MWH", now=NOW)
    assert latest["source_state"] == "ok", latest
    assert latest["aggregate_value"] == 42.0
    rows = get_audit_log().records()
    pull = [r for r in rows if r["kind"] == "ingest"][-1]
    assert pull["detail"]["feeds"]["file-drop"]["samples"] == 1
    assert pull["detail"]["feeds"]["ercot"]["state"] == "unavailable"
    raised = {(r["detail"]["source"], r["detail"]["kind"]) for r in rows if r["kind"] == "signal"}
    assert ("ercot", "feed_down") in raised and ("open-meteo", "feed_down") in raised
    assert {s.source for s in get_tracker().open_signals()} >= {"ercot", "open-meteo"}
    assert get_audit_log().verify()


def test_oversized_file_is_refused_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _csv(tmp_path / "hub.csv", [(NOW.isoformat(), float(i)) for i in range(200)])
    monkeypatch.setenv("OPENALPHA_FILE_DROP_MAX_MB", "0.001")  # about 1 KB
    out = fetch_file_drop(_drop(tmp_path, [DATASET]))
    assert out["ok"] is False and out["samples"] == []
    assert "over the" in out["message"] and "MB cap" in out["message"]


@pytest.mark.parametrize("raw", ["", "abc", "-5", "0", "nan"])
def test_bad_size_cap_falls_back_to_default(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    from spire_reactor.ingest.file_drop import max_file_bytes

    monkeypatch.setenv("OPENALPHA_FILE_DROP_MAX_MB", raw)
    assert max_file_bytes() == 50 * 1024 * 1024
