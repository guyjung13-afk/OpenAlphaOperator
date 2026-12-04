"""Desk cards share one fixed width and wrap. A short row has no empty slot."""

from __future__ import annotations

from pathlib import Path

import pytest
from dashboard.cockpit import _card_row_html

_APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


@pytest.mark.unit
def test_card_rows_share_one_fixed_width_and_do_not_pad_a_short_row():
    weather = _card_row_html(["<div class='desk-card'>a</div>"] * 3)
    hubs = _card_row_html(["<div class='desk-card'>b</div>"] * 4)
    gas = _card_row_html(["<div class='desk-card'>c</div>"] * 3)
    css = _APP.read_text(encoding="utf-8")
    for html in (weather, hubs, gas):
        assert 'class="desk-row"' in html
        assert "desk-row-3" not in html
        assert "desk-row-4" not in html
    assert weather.count("desk-card") == 3
    assert hubs.count("desk-card") == 4
    assert "repeat(4" not in css
    assert "repeat(2" not in css
    assert "--desk-card-width: 240px" in css
    assert "flex-wrap: wrap" in css
    assert "width: var(--desk-card-width)" in css
    assert "flex: 0 0 var(--desk-card-width)" in css
