"""Public connectors. No network, no warehouse, no stand-in prices."""

from __future__ import annotations

import pytest
from spire_reactor.ingest import public_feeds
from spire_reactor.ingest.ercot_lmp import _samples_from_dashboard
from spire_reactor.ingest.pjm_lmp import fetch_pjm_lmp
from spire_reactor.ingest.public_feeds import (
    _radar_from_rainviewer,
    fetch_eia_natural_gas_price,
    fetch_open_meteo,
)


class _JsonResp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _OneShot:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls = 0

    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> _JsonResp:
        self.calls += 1
        self.url = url
        return _JsonResp(self.payload)


@pytest.mark.unit
def test_open_meteo_needs_no_key():
    client = _OneShot(
        {
            "current": {
                "time": "2026-11-10T00:00",
                "temperature_2m": 21.5,
                "relative_humidity_2m": 60,
                "wind_speed_10m": 12.0,
                "weather_code": 1,
            },
            "hourly": {
                "time": [],
                "temperature_2m": [],
                "wind_speed_10m": [],
                "relative_humidity_2m": [],
            },
        }
    )
    weather = fetch_open_meteo(lat=29.76, lon=-95.37, client=client)
    assert weather["ok"] is True
    assert weather["source"] == "open-meteo"
    assert weather["temperature_c"] == 21.5
    assert client.calls == 1
    assert "api_key" not in client.url


@pytest.mark.unit
def test_eia_without_a_key_stores_no_price(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_resolve_eia_api_key", lambda override=None: "")
    gas = fetch_eia_natural_gas_price()
    assert gas["ok"] is False
    assert gas["skipped"] is True
    assert gas["price_usd_mmbtu"] is None


@pytest.mark.unit
def test_ercot_dashboard_keeps_public_hubs_only():
    samples = _samples_from_dashboard(
        {
            "rtSppData": [
                {
                    "timestamp": "2026-11-10T18:00:00-06:00",
                    "hbHouston": 32.5,
                    "resourceNodeSecret": 999.0,
                }
            ]
        }
    )
    tags = {row["tag"] for row in samples}
    assert tags == {"ERCOT.HB_HOUSTON.LMP"}
    assert samples[0]["value"] == 32.5
    assert samples[0]["unit"] == "USD/MWh"


@pytest.mark.unit
def test_pjm_without_a_key_stores_no_price(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "spire_reactor.ingest.pjm_lmp._resolve_key",
        lambda override=None: "",
    )
    result = fetch_pjm_lmp()
    assert result["ok"] is False
    assert result["samples"] == []
    assert "PJM_API_KEY" in result["message"]


@pytest.mark.unit
def test_rainviewer_frame_is_a_public_tile_url():
    parsed = _radar_from_rainviewer(
        {
            "host": "https://tilecache.rainviewer.com",
            "radar": {"past": [{"time": 1700000000, "path": "/v2/radar/1700000000"}]},
        }
    )
    assert parsed is not None
    assert parsed["ok"] is True
    assert parsed["source"] == "rainviewer"
    assert parsed["tile_url"].startswith("https://tilecache.rainviewer.com/v2/radar/")
    assert "{z}" in parsed["tile_url"] and "{x}" in parsed["tile_url"]
