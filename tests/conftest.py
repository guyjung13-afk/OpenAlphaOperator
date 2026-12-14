"""Shared fixtures — env isolation and sample envelopes."""

from __future__ import annotations

from typing import Any, Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """
    Keep unit tests free of host secrets and accidental live writes.

    Clears common integration env keys so load_credentials / gates are deterministic.
    """
    keys = [
        "DEMO_MODE",
        "SETUP_COMPLETE",
        "TEMPORAL_HOST",
        "TEMPORAL_NAMESPACE",
        "TEMPORAL_API_KEY",
        "TEMPORAL_TASK_QUEUE",
        "TEMPORAL_USE",
        "TEMPORAL_TLS",
        "REDIS_URL",
        "EIA_API_KEY",
        "WEBHOOK_URL",
        "WEBHOOK_SECRET",
        "XAI_API_KEY",
    ]
    for k in keys:
        monkeypatch.delenv(k, raising=False)
    # Audit log and signal state never land in the repo's logs/ during tests.
    scratch = tmp_path_factory.mktemp("desk-records")
    monkeypatch.setenv("OPENALPHA_AUDIT_DIR", str(scratch / "audit"))
    monkeypatch.setenv("OPENALPHA_SIGNALS_PATH", str(scratch / "signals.json"))
    monkeypatch.delenv("OPENALPHA_FILE_DROP_DIR", raising=False)
    # Default demo on for tests unless a case overrides
    monkeypatch.setenv("DEMO_MODE", "true")
    yield


@pytest.fixture
def ritual_public() -> dict[str, Any]:
    return {
        "status": "ok",
        "ritual": "gas_burn_update",
        "plant_id": "DEMO-1",
        "heat_rate": 7.5,
        "hours": 1.0,
        "award_mw": 500.0,
        "actual_burn_mmbtu": 3750.0,
        "estimated_burn_mmbtu": 3750.0,
        "deviation_pct": 0.0,
        "new_accum_mmbtu": 3750.0,
        "scheduling_status": "GREEN",
        "etrm_status": "COMPLIANT",
        "etrm_action": "NONE",
        "outcome": "ALL_DOWNSTREAM_UPDATED",
        "notes": "unit-test",
        "mode": "live",
        "ritual_at": "2026-07-29T15:00:00+00:00",
    }


@pytest.fixture
def ritual_payload() -> dict[str, Any]:
    return {
        "plant_id": "DEMO-1",
        "award_mw": 500.0,
        "actual_burn_mmbtu": 3750.0,
        "heat_rate": 7.5,
        "hours": 1.0,
        "operator": "test-op",
        "source_system": "pytest",
        "password": "should-be-stripped",
        "notes": "payload-note",
    }


@pytest.fixture
def ritual_burn() -> dict[str, Any]:
    return {
        "estimated_burn_mmbtu": 3750.0,
        "variance_pct": 0.0,
        "new_accum_mmbtu": 3750.0,
        "scheduling_status": "GREEN",
        "timestamp": "2026-07-29T15:00:00+00:00",
    }
