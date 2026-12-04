"""Desk cards share one column track."""

from __future__ import annotations

import pytest
from dashboard.cockpit import _card_row_html


@pytest.mark.unit
def test_card_rows_use_one_grid_class():
    weather = _card_row_html(["<div class='desk-card'>a</div>"] * 3)
    hubs = _card_row_html(["<div class='desk-card'>b</div>"] * 4)
    gas = _card_row_html(["<div class='desk-card'>c</div>"] * 3)
    for html in (weather, hubs, gas):
        assert 'class="desk-row"' in html
        assert "desk-row-3" not in html
        assert "desk-row-4" not in html
    assert weather.count("desk-card") == 3
    assert hubs.count("desk-card") == 4
