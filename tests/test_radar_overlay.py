"""The radar status line samples the same frame the desk overlay draws."""

from __future__ import annotations

import pytest
from spire_reactor.ingest import public_feeds
from spire_reactor.ingest.public_feeds import (
    DEFAULT_LAT,
    DEFAULT_LON,
    RADAR_VIEW_LAT,
    RADAR_VIEW_LON,
    _radar_probe_zoom,
    _slippy_tile,
    radar_viewport_tiles,
)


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
    tiles = radar_viewport_tiles()
    zoom = _radar_probe_zoom()
    assert _slippy_tile(RADAR_VIEW_LAT, RADAR_VIEW_LON, zoom) in tiles
    assert _slippy_tile(DEFAULT_LAT, DEFAULT_LON, zoom) in tiles
    assert _slippy_tile(0.0, 0.0, zoom) not in tiles
    assert len(tiles) > 2


@pytest.mark.unit
def test_precip_line_follows_an_echo_inside_the_overlay(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    zoom = _radar_probe_zoom()
    edge = radar_viewport_tiles()[-1]
    client = _Client(echo_at={edge})
    template = "https://tiles.example/{z}/{x}/{y}/2/1_1.png"
    assert public_feeds._precip_in_view(client, template) is True
    assert all(f"/{zoom}/" in url for url in client.urls)
    assert any(f"/{zoom}/{edge[0]}/{edge[1]}/" in url for url in client.urls)


@pytest.mark.unit
def test_precip_line_is_clear_only_when_the_overlay_frame_is_clear(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    client = _Client()
    template = "https://tiles.example/{z}/{x}/{y}/2/1_1.png"
    assert public_feeds._precip_in_view(client, template) is False
    assert len(client.urls) == len(radar_viewport_tiles())


@pytest.mark.unit
def test_precip_line_does_not_guess_when_tiles_cannot_be_read(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(public_feeds, "_png_has_echo", lambda data: data == b"echo")
    client = _Client(unreadable=True)
    assert public_feeds._precip_in_view(client, "https://tiles.example/{z}/{x}/{y}.png") is None
