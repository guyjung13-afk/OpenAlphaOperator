"""The audit report stays on disk and records the two banned sources."""

from __future__ import annotations

from pathlib import Path

import pytest

_REPORT = Path(__file__).resolve().parents[1] / "docs" / "DATA_SOURCE_AUDIT.md"


@pytest.mark.unit
def test_audit_report_rejects_snowflake_and_alpha_generation():
    text = _REPORT.read_text(encoding="utf-8")
    assert "No Snowflake" in text
    assert "No Alpha Generation" in text
    assert "Nothing in this pass was deleted" in text
    assert "152b9cc` (2026-12-01)" in text
    assert "2026-11-10" not in text
