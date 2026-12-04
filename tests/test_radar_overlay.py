"""The radar status line samples the same frame the desk overlay draws."""

from __future__ import annotations

import pytest
from spire_reactor.ingest import public_feeds
from spire_reactor.ingest.public_feeds import (
    DEFAULT_LAT,
    DEFAULT_LON,
    RADAR_MAP_HEIGHT_PX,
    RADAR_VIEW_LAT,
    RADAR_VIEW_LON,
    _radar_probe_zoom,
    _slippy_tile,
    radar_viewport_tiles,
)

# Wide enough that Houston is inside the Texas frame. Narrow enough that it is not.
_WIDE_MAP_PX = 400
_NARROW_MAP_PX = 80


class _Resp:
    def __init__(self, content: bytes, status: int = 200) -> None:
        self.content = content
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    def __init__(self, echo_at: set[tuple[int, int]] | None = None, unreadable: bool = False) -> None:
        self.echo_at = echo_at or set()
        self.unreadable = unreadable
        self.urls: list[str] = []

    def get(self, url: str, headers: dict | None = None) -> _Resp:
        self.urls.append(url)
        if self.unreadable:
            return _Resp(b"", status=500)
        zoom = _radar_probe_zoom()
        for x, y in self.echo_at:
            if f"/{zoom}/{x}/{y}/" in url:
                return _Resp(b"echo")
        return _Resp(b"clear")


@pytest.mark.unit
def test_status_frame_includes_the_overlay_center_and_houston():
    tiles = radar_viewport_tiles(width_px=_WIDE_MAP_PX, height_px=RADAR_MAP_HEIGHT_PX)
    zoom = _radar_probe_zoom()
    assert _slippy_tile(RADAR_VIEW_LAT, RADAR_VIEW_LON, zoom) in tiles
    assert _slippy_tile(DEFAULT_LAT, DEFAULT_LON, zoom) in tiles
    assert _slippy_tile(0.0, 0.0, zoom) not in tiles
    assert len(tiles) > 2


@pytest.mark.unit
def test_narrow_map_omits_precipitation_tiles_that_are_off_screen():
    zoom = _radar_probe_zoom()
    houston = _slippy_tile(DEFAULT_LAT, DEFAULT_LON, zoom)
    center = _slippy_tile(RADAR_VIEW_LAT, RADAR_VIEW_LON, zoom)
    narrow = radar_viewport_tiles(width_px=_NARROW_MAP_PX, height_px=RADAR_MAP_HEIGHT_PX)
    wide = radar_viewport_tiles(width_px=_WIDE_MAP_PX, height_px=RADAR_MAP_HEIGHT_PX)
    assert center in narrow
    assert houston not in narrow
    assert houston in wide
    assert not hasattr(public_feeds, "RADAR_MAP_WIDTH_PX")


@pytest.mark.unit
def test_precip_line_follows_an_echo_inside_the_overlay(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    zoom = _radar_probe_zoom()
    edge = radar_viewport_tiles(width_px=_WIDE_MAP_PX)[-1]
    client = _Client(echo_at={edge})
    template = "https://tiles.example/{z}/{x}/{y}/2/1_1.png"
    assert public_feeds._precip_in_view(client, template, width_px=_WIDE_MAP_PX) is True
    assert all(f"/{zoom}/" in url for url in client.urls)
    assert any(f"/{zoom}/{edge[0]}/{edge[1]}/" in url for url in client.urls)


@pytest.mark.unit
def test_precip_line_ignores_an_echo_outside_the_live_map(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    zoom = _radar_probe_zoom()
    houston = _slippy_tile(DEFAULT_LAT, DEFAULT_LON, zoom)
    client = _Client(echo_at={houston})
    template = "https://tiles.example/{z}/{x}/{y}/2/1_1.png"
    assert public_feeds._precip_in_view(client, template, width_px=_NARROW_MAP_PX) is False
    assert all(f"/{zoom}/{houston[0]}/{houston[1]}/" not in url for url in client.urls)


@pytest.mark.unit
def test_precip_line_is_clear_only_when_the_overlay_frame_is_clear(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    client = _Client()
    template = "https://tiles.example/{z}/{x}/{y}/2/1_1.png"
    assert public_feeds._precip_in_view(client, template, width_px=_WIDE_MAP_PX) is False
    assert len(client.urls) == len(radar_viewport_tiles(width_px=_WIDE_MAP_PX))


@pytest.mark.unit
def test_precip_line_does_not_guess_when_tiles_cannot_be_read(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    client = _Client(unreadable=True)
    seen = public_feeds._precip_in_view(
        client,
        "https://tiles.example/{z}/{x}/{y}.png",
        width_px=_WIDE_MAP_PX,
    )
    assert seen is None


@pytest.mark.unit
def test_precip_line_does_not_guess_before_the_map_width_is_known():
    client = _Client()
    seen = public_feeds._precip_in_view(
        client,
        "https://tiles.example/{z}/{x}/{y}.png",
        width_px=None,
    )
    assert seen is None
    assert client.urls == []


class _JsonResp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.status_code = 200
        self.content = b""

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _MapsClient:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def get(self, url: str, headers: dict | None = None) -> _Resp | _JsonResp:
        self.urls.append(url)
        if url.endswith("weather-maps.json"):
            return _JsonResp(
                {
                    "host": "https://tilecache.example",
                    "radar": {"past": [{"time": 1700000000, "path": "/v2/radar/1"}]},
                }
            )
        return _Resp(b"clear")

    def close(self) -> None:
        return None


@pytest.mark.unit
def test_cached_precip_follows_the_live_width_not_a_previous_frame(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    public_feeds._radar_cache.clear()
    public_feeds._radar_cache.update({"expires_at": 0.0, "frame": None, "precip": {}})
    zoom = _radar_probe_zoom()
    houston = _slippy_tile(DEFAULT_LAT, DEFAULT_LON, zoom)
    client = _MapsClient()

    def tiles_in(urls: list[str]) -> set[tuple[int, int]]:
        found = set()
        for item in urls:
            parts = item.split("/")
            # .../{z}/{x}/{y}/2/1_1.png
            if len(parts) < 5 or not parts[-4].isdigit() or not parts[-3].isdigit():
                continue
            if not parts[-5].isdigit():
                continue
            found.add((int(parts[-4]), int(parts[-3])))
        return found

    before = len(client.urls)
    wide = public_feeds.fetch_radar_overlay(client, map_width_px=_WIDE_MAP_PX)
    wide_tiles = tiles_in(client.urls[before:])
    before = len(client.urls)
    narrow = public_feeds.fetch_radar_overlay(client, map_width_px=_NARROW_MAP_PX)
    narrow_tiles = tiles_in(client.urls[before:])
    unknown = public_feeds.fetch_radar_overlay(client, map_width_px=None)
    assert wide["ok"] is True
    assert wide["map_width_px"] == _WIDE_MAP_PX
    assert wide["precip_in_view"] is False
    assert houston in wide_tiles
    assert narrow["map_width_px"] == _NARROW_MAP_PX
    assert narrow["precip_in_view"] is False
    assert houston not in narrow_tiles
    assert unknown["precip_in_view"] is None
    assert unknown["map_width_px"] is None
    # The manifest is reused. A new width does not keep the previous precip flag.
    assert sum(1 for url in client.urls if url.endswith("weather-maps.json")) == 1
