"""Unit tests for the public-feed fine-tune dataset. No network and no PyTorch."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from spire_reactor.finetune.build_dataset import fetch_public_snapshot
from spire_reactor.finetune.cpu_load import (
    DEFAULT_MODEL,
    MAX_PARAMETERS,
    MIN_PARAMETERS,
    MODEL_PARAMETERS,
    force_cpu,
    resolve_threads,
)
from spire_reactor.finetune.examples import (
    build_examples,
    keep_example,
    labels_from_offsets,
    load_jsonl,
    numbers_in,
    score_pair,
    split_examples,
    write_dataset,
)
from spire_reactor.finetune.train_lora import DEFAULT_EPOCHS, DEFAULT_MAX_LENGTH, DEFAULT_MAX_STEPS
from spire_reactor.tags.schema import eia_price_tag, ercot_lmp_tag, weather_tag

ROOT = Path(__file__).resolve().parents[1]


def _sample(tag: str, value: float, when: str, unit: str) -> dict:
    return {"tag": tag, "ts": when, "value": value, "unit": unit}


def _snapshot() -> dict:
    when = "2026-12-04T18:00:00+00:00"
    earlier = "2026-12-04T17:00:00+00:00"
    return {
        "site": "HOUSTON",
        "weather": {
            "ok": True,
            "source": "open-meteo",
            "series": [
                {
                    "time": earlier,
                    "temperature_c": 27.0,
                    "wind_speed_kmh": 12.0,
                    "humidity_pct": 60,
                },
                {
                    "time": when,
                    "temperature_c": 28.4,
                    "wind_speed_kmh": 15.2,
                    "humidity_pct": 55,
                },
            ],
        },
        "eia": {
            "ok": True,
            "history": [
                {"period": "2026-12-03", "value": 3.1},
                {"period": "2026-12-04", "value": 3.25},
            ],
        },
        "ercot_lmp": {
            "ok": True,
            "samples": [
                _sample(ercot_lmp_tag("HB_HOUSTON"), 32.1, earlier, "USD/MWh"),
                _sample(ercot_lmp_tag("HB_HOUSTON"), 32.15, when, "USD/MWh"),
                _sample(ercot_lmp_tag("HB_NORTH"), 30.0, when, "USD/MWh"),
            ],
        },
        "ercot_grid": {
            "ok": True,
            "samples": [
                _sample("ERCOT.GRID.PRC_MW", 1234, when, "MW"),
                _sample("ERCOT.GRID.EEA_LEVEL", 0, when, "level"),
            ],
        },
        "pjm": {
            "ok": True,
            "samples": [_sample("PJM.WESTERN_HUB.LMP", 28.5, when, "USD/MWh")],
        },
        "radar": {
            "ok": True,
            "source": "rainviewer",
            "observed_at": when,
            "precip_in_view": False,
        },
    }


@pytest.mark.unit
def test_examples_cover_public_feeds_and_keep_the_latest_price():
    examples = build_examples(_snapshot(), site="HOUSTON")
    by_source: dict[str, list] = {}
    for example in examples:
        by_source.setdefault(example.source, []).append(example)
    assert set(by_source) == {"open-meteo", "eia", "ercot", "pjm", "rainviewer"}
    houston = [
        example
        for example in examples
        if example.task == "lookup" and ercot_lmp_tag("HB_HOUSTON") in example.gold
    ]
    assert len(houston) == 1
    assert "32.15 USD/MWh" in houston[0].gold
    assert "2026-12-04T17:00:00+00:00" not in houston[0].gold
    temp = weather_tag("TEMP_C", "HOUSTON")
    assert any(temp in example.gold and "28.4 degC" in example.gold for example in examples)
    assert any("3.25 USD/MMBtu" in example.gold for example in examples)
    assert any("1,234 MW" in example.gold for example in examples)
    assert any("EEA_LEVEL is 0 level" in example.gold for example in examples)
    assert any("RainViewer precipitation in the desk frame is no." == example.gold for example in examples)
    assert all(example.task in {"lookup", "unavailable"} for example in examples)
    for example in examples:
        assert len(example.messages[1]["content"]) < 600
        assert example.messages[0]["role"] == "system"
        assert example.messages[-1]["content"] == example.gold


@pytest.mark.unit
def test_down_feeds_say_unavailable_and_do_not_invent_numbers():
    empty = {
        "weather": {"ok": False, "source": "open-meteo"},
        "eia": {"ok": False, "source": "eia"},
        "ercot_lmp": {"ok": False, "samples": []},
        "ercot_grid": {"ok": False, "samples": []},
        "pjm": {"ok": False, "samples": []},
        "radar": {"ok": False, "source": "rainviewer"},
    }
    examples = build_examples(empty, site="HOUSTON")
    assert examples
    assert all(example.task == "unavailable" for example in examples)
    for example in examples:
        assert example.gold.endswith("is source unavailable.")
        assert numbers_in(example.gold) == []
        assert "snowflake" not in example.gold.lower()
    assert any(eia_price_tag() in example.gold for example in examples)


@pytest.mark.unit
def test_other_radar_host_is_not_labeled_rainviewer():
    snapshot = _snapshot()
    snapshot["radar"] = {
        "ok": True,
        "source": "iem-nexrad",
        "observed_at": "2026-12-04T18:00:00+00:00",
        "precip_in_view": True,
    }
    radar = [example for example in build_examples(snapshot, site="HOUSTON") if example.source == "rainviewer"]
    assert len(radar) == 1
    assert radar[0].task == "unavailable"
    assert "yes" not in radar[0].gold


@pytest.mark.unit
def test_split_is_disjoint_and_stable():
    examples = build_examples(_snapshot(), site="HOUSTON")
    train, held = split_examples(examples, holdout=0.2)
    again_train, again_held = split_examples(list(reversed(examples)), holdout=0.2)
    assert {example.id for example in train}.isdisjoint({example.id for example in held})
    assert [example.id for example in train] == [example.id for example in again_train]
    assert [example.id for example in held] == [example.id for example in again_held]
    assert train and held


@pytest.mark.unit
def test_jsonl_roundtrip_and_secret_drop(tmp_path: Path):
    secret = "supersecretkey"
    snapshot = _snapshot()
    snapshot["ercot_lmp"]["samples"].append(
        _sample(f"ERCOT.{secret}.LMP", 10.0, "2026-12-04T18:00:00+00:00", "USD/MWh")
    )
    examples = build_examples(snapshot, site="HOUSTON")
    assert any(secret in example.id for example in examples)
    kept = [example for example in examples if keep_example(example, [secret])]
    assert all(secret not in example.id for example in kept)
    blocked = build_examples(snapshot, site="HOUSTON")[0]
    dirty = type(blocked)(
        id="blocked",
        source="ercot",
        task="lookup",
        messages=({"role": "assistant", "content": "pulled from snowflake"},),
        gold="pulled from snowflake",
    )
    assert keep_example(dirty, []) is False
    train, held = split_examples(kept)
    write_dataset(tmp_path, train, held, {"train": len(train), "eval": len(held)})
    loaded = load_jsonl(tmp_path / "train.jsonl")
    assert loaded
    assert loaded[0]["gold"]
    blob = (tmp_path / "train.jsonl").read_text(encoding="utf-8")
    assert secret not in blob
    assert "snowflake" not in blob.lower()


@pytest.mark.unit
def test_score_exact_number_and_unavailable():
    gold = "ERCOT.HB_HOUSTON.LMP is 32.15 USD/MWh as of 2026-12-04T18:00:00+00:00."
    exact = score_pair(gold, gold)
    assert exact["exact"] is True
    assert exact["number_match"] is True
    close = score_pair(gold, "The price is 32.16 USD/MWh.")
    assert close["exact"] is False
    assert close["number_match"] is True
    missed = score_pair(gold, "The price is 40 USD/MWh.")
    assert missed["number_match"] is False
    unavailable = score_pair("EIA.NG.RNGWHHD is source unavailable.", "EIA.NG.RNGWHHD is source unavailable.")
    assert unavailable["unavailable"] is True
    invented = score_pair("EIA.NG.RNGWHHD is source unavailable.", "source unavailable, about 3.10")
    assert invented["unavailable"] is False


@pytest.mark.unit
def test_labels_mask_the_prompt_and_keep_the_answer():
    ids = [1, 2, 3, 4, 5]
    offsets = [(0, 4), (4, 8), (8, 10), (10, 14), (0, 0)]
    labels = labels_from_offsets(ids, offsets, prompt_chars=8)
    assert labels == [-100, -100, 3, 4, 5]
    with pytest.raises(ValueError):
        labels_from_offsets([1], [], 0)


@pytest.mark.unit
def test_datetime_samples_and_zero_eea_are_kept():
    when = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    snapshot = _snapshot()
    snapshot["ercot_grid"] = {
        "ok": True,
        "samples": [_sample("ERCOT.GRID.EEA_LEVEL", 0, when.isoformat(), "level")],
    }
    snapshot["ercot_grid"]["samples"][0]["ts"] = when
    examples = build_examples(snapshot, site="HOUSTON")
    assert any("EEA_LEVEL is 0 level" in example.gold for example in examples)


@pytest.mark.unit
def test_fetch_snapshot_keeps_going_when_one_feed_raises(monkeypatch: pytest.MonkeyPatch):
    def boom():
        raise RuntimeError("token=supersecretkey")

    def weather():
        return {"ok": True, "source": "open-meteo", "temperature_c": 1.0, "observed_at": "2026-12-04T00:00:00+00:00"}

    def empty(source: str):
        def _inner():
            return {"ok": False, "source": source, "samples": []}

        return _inner

    monkeypatch.setattr("spire_reactor.ingest.public_feeds.fetch_open_meteo", weather)
    monkeypatch.setattr("spire_reactor.ingest.public_feeds.fetch_eia_natural_gas_price", boom)
    monkeypatch.setattr("spire_reactor.ingest.ercot_lmp.fetch_ercot_lmp", empty("ercot"))
    monkeypatch.setattr("spire_reactor.ingest.ercot_grid.fetch_ercot_grid", empty("ercot-grid"))
    monkeypatch.setattr("spire_reactor.ingest.pjm_lmp.fetch_pjm_lmp", empty("pjm"))
    seen: dict[str, object] = {}

    def radar(**kwargs):
        seen.update(kwargs)
        return {
            "ok": True,
            "source": "iem-nexrad",
            "precip_in_view": True,
            "observed_at": "2026-12-04T00:00:00+00:00",
        }

    monkeypatch.setattr("spire_reactor.ingest.public_feeds.fetch_radar_overlay", radar)
    snapshot = fetch_public_snapshot(map_width_px=720)
    assert seen.get("map_width_px") == 720
    assert snapshot["weather"]["ok"] is True
    assert snapshot["eia"]["ok"] is False
    assert "supersecretkey" not in str(snapshot["eia"])
    assert snapshot["radar"]["source"] == "rainviewer"
    assert snapshot["radar"]["ok"] is False
    text = "\n".join(example.gold for example in build_examples(snapshot, site="HOUSTON"))
    assert "supersecretkey" not in text
    assert "iem-nexrad" not in text


@pytest.mark.unit
def test_builder_lists_only_the_public_fetchers():
    source = (ROOT / "spire_reactor" / "finetune" / "build_dataset.py").read_text(encoding="utf-8").lower()
    for name in (
        "fetch_open_meteo",
        "fetch_eia_natural_gas_price",
        "fetch_ercot_lmp",
        "fetch_ercot_grid",
        "fetch_pjm_lmp",
        "fetch_radar_overlay",
    ):
        assert name in source
    assert "snowflake" not in source
    assert "alpha generation" not in source
    assert "alphageneration" not in source


@pytest.mark.unit
def test_readme_has_the_cpu_commands_and_the_model():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for snippet in (
        "python3.14 -m venv .venv-finetune",
        "python -m pip install torch --index-url https://download.pytorch.org/whl/cpu",
        "python -m pip install -r requirements-finetune.txt",
        "python -m spire_reactor.finetune.build_dataset --out data/finetune",
        "python -m spire_reactor.finetune.train_lora",
        "python -m spire_reactor.finetune.eval_compare",
        DEFAULT_MODEL,
        "--epochs 3",
        "--max-steps 80",
    ):
        assert snippet in readme
    assert MIN_PARAMETERS <= MODEL_PARAMETERS <= MAX_PARAMETERS
    assert DEFAULT_EPOCHS == 3
    assert DEFAULT_MAX_STEPS == 80
    assert DEFAULT_MAX_LENGTH == 256


@pytest.mark.unit
def test_cpu_env_hides_accelerators(monkeypatch: pytest.MonkeyPatch):
    import os

    for key in (
        "CUDA_VISIBLE_DEVICES",
        "HIP_VISIBLE_DEVICES",
        "ROCR_VISIBLE_DEVICES",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0")
    force_cpu(2)
    assert resolve_threads(4) == 4
    assert resolve_threads(0) >= 1
    assert os.environ["CUDA_VISIBLE_DEVICES"] == ""
    assert os.environ["HIP_VISIBLE_DEVICES"] == ""
    assert os.environ["ROCR_VISIBLE_DEVICES"] == ""
    assert os.environ["OMP_NUM_THREADS"] == "2"


@pytest.mark.unit
def test_train_and_eval_modules_import_without_torch():
    import spire_reactor.finetune.eval_compare as eval_compare
    import spire_reactor.finetune.train_lora as train_lora

    assert train_lora.build_parser().get_default("model") == DEFAULT_MODEL
    assert eval_compare.build_parser().get_default("max_new_tokens") == 64
    assert "torch" not in train_lora.__dict__
    assert "torch" not in eval_compare.__dict__
