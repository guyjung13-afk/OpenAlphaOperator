"""
Public feed adapters for OpenAlphaOperator demos.

Sources:
  - Open-Meteo (no API key) — weather tags. Falls back to other public Open-Meteo hosts.
  - RainViewer (no API key) — live precipitation radar tiles for the desk map, with
    Iowa Environmental Mesonet NEXRAD tiles as fallback. No stand-in imagery.
  - EIA Open Data (optional key) — series RNGWHHD when configured. No stand-in price.
  - Derived burn payload for the local ritual only (not a measured tag).
  - synthetic_tick — offline ritual sample, labeled synthetic.

Usage:
  from spire_reactor.ingest.public_feeds import fetch_demo_snapshot, build_operator_payload
  snap = fetch_demo_snapshot()
  payload = build_operator_payload(snap)
  # → trigger_ritual("gas_burn_update", payload)
"""

from __future__ import annotations

import io
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from spire_reactor.tags.schema import eia_series_id

# ── defaults (public Houston weather site, not a plant) ──────────────
DEFAULT_LAT = float(os.getenv("DEMO_LAT", "29.76"))
DEFAULT_LON = float(os.getenv("DEMO_LON", "-95.37"))
DEFAULT_PLANT_ID = os.getenv("DEMO_PLANT_ID", "DEMO-PUBLIC-1")
DEFAULT_HEAT_RATE = float(os.getenv("DEMO_HEAT_RATE", "7.5"))
DEFAULT_NAMEPLATE_MW = float(os.getenv("DEMO_NAMEPLATE_MW", "500.0"))
OPEN_METEO_URL = os.getenv(
    "OPEN_METEO_URL",
    "https://api.open-meteo.com/v1/forecast",
)
_METEO_FALLBACKS = (
    "https://historical-forecast-api.open-meteo.com/v1/forecast",
    "https://previous-runs-api.open-meteo.com/v1/forecast",
)
_HTTP_HEADERS = {
    "User-Agent": "OpenAlphaOperator/0.1 (public data desk)",
    "Accept": "application/json",
}
# Prefer Setup-stage secrets / shared loader; fall back to env at call time.
def _resolve_eia_api_key(override: Optional[str] = None) -> str:
    if override is not None and str(override).strip():
        return str(override).strip()
    try:
        from spire_reactor.config.integrations import get_eia_api_key

        key = get_eia_api_key()
        if key:
            return key
    except Exception:  # noqa: BLE001 — keep ingest usable without config package
        pass
    return os.getenv("EIA_API_KEY", "").strip()


EIA_API_KEY = os.getenv("EIA_API_KEY", "").strip()  # legacy module default; prefer _resolve_eia_api_key
EIA_BASE = "https://api.eia.gov/v2"
# Henry Hub daily spot (RNGWHHD) on the public natural-gas price route.
EIA_SERIES_ROUTE = os.getenv("EIA_SERIES_ROUTE", "natural-gas/pri/sum/data").strip("/")
# Calendar-day window for the Henry Hub history chart. length is a safety cap.
EIA_HISTORY_DAYS = int(os.getenv("EIA_HISTORY_DAYS", "90"))
HTTP_TIMEOUT = float(os.getenv("INGEST_HTTP_TIMEOUT", "12"))
RAINVIEWER_MAPS_URL = os.getenv(
    "RAINVIEWER_MAPS_URL",
    "https://api.rainviewer.com/public/weather-maps.json",
)
# Universal Blue palette, smoothing on, snow on. Placeholders are for the map tile client.
_RAINVIEWER_TILE_SUFFIX = "/256/{z}/{x}/{y}/2/1_1.png"
IEM_NEXRAD_TILE_URL = os.getenv(
    "IEM_NEXRAD_TILE_URL",
    "https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png",
)
_RADAR_CACHE_TTL = float(os.getenv("RADAR_CACHE_SECONDS", "300"))
# frame is the tile manifest. precip is keyed by the map width it was sampled at.
_radar_cache: dict[str, Any] = {"expires_at": 0.0, "frame": None, "precip": {}}
# Desk map: ERCOT load centers. Plotly mapbox raster layers use 256px XYZ tiles.
# The status line samples the same center, zoom, and pixel size the overlay draws.
# Width is the live map column. There is no fixed stand-in width.
RADAR_VIEW_LAT = 30.9
RADAR_VIEW_LON = -97.5
RADAR_VIEW_ZOOM = 5.5
RADAR_MAP_HEIGHT_PX = 320
_RADAR_TILE_PX = 256
# Visible RainViewer echoes. Faint smoothing fringes stay under this alpha.
_RADAR_ECHO_ALPHA = 80
_RADAR_ECHO_PIXELS = 40
RADAR_STALE_MINUTES = 15


def _http_timeout() -> httpx.Timeout:
    return httpx.Timeout(HTTP_TIMEOUT, connect=min(4.0, HTTP_TIMEOUT))


def _redact(message: str, secret: str) -> str:
    if secret and secret in message:
        return message.replace(secret, "••••")
    return message


def _meteo_urls() -> list[str]:
    extra = [part.strip() for part in os.getenv("OPEN_METEO_FALLBACK_URLS", "").split(",") if part.strip()]
    urls: list[str] = []
    for url in (OPEN_METEO_URL, *extra, *_METEO_FALLBACKS):
        if url and url not in urls:
            urls.append(url)
    return urls


def _parse_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    if not text:
        return None
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _meteo_series(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Hourly points at or before now, plus the current observation."""
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    winds = hourly.get("wind_speed_10m") or []
    hums = hourly.get("relative_humidity_2m") or []
    cutoff = datetime.now(timezone.utc) + timedelta(minutes=20)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(times):
        moment = _parse_utc(raw)
        if moment is None or moment > cutoff:
            continue
        key = moment.isoformat()
        seen.add(key)
        rows.append(
            {
                "time": key,
                "temperature_c": temps[index] if index < len(temps) else None,
                "wind_speed_kmh": winds[index] if index < len(winds) else None,
                "humidity_pct": hums[index] if index < len(hums) else None,
            }
        )
    current = data.get("current") or {}
    moment = _parse_utc(current.get("time"))
    if moment is not None and moment <= cutoff and moment.isoformat() not in seen:
        rows.append(
            {
                "time": moment.isoformat(),
                "temperature_c": current.get("temperature_2m"),
                "wind_speed_kmh": current.get("wind_speed_10m"),
                "humidity_pct": current.get("relative_humidity_2m"),
            }
        )
    rows.sort(key=lambda row: str(row["time"]))
    return rows


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fetch_open_meteo(
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    client: Optional[httpx.Client] = None,
) -> dict[str, Any]:
    """
    Current weather via Open-Meteo (no key).

    Tries OPEN_METEO_URL, then other public Open-Meteo hosts that speak the
    same forecast API. Never raises. A total failure leaves temperatures null.
    """
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code",
        "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m",
        "past_hours": 24,
        "forecast_hours": 1,
        "timezone": "UTC",
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
    }
    own = client is None
    client = client or httpx.Client(timeout=_http_timeout(), follow_redirects=True)
    errors: list[str] = []
    try:
        for url in _meteo_urls():
            try:
                resp = client.get(url, params=params, headers=_HTTP_HEADERS)
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:  # noqa: BLE001 — try the next public host
                errors.append(f"{url}: {exc}")
                continue
            cur = data.get("current") or {}
            if cur.get("temperature_2m") is None:
                errors.append(f"{url}: no current temperature")
                continue
            observed = _parse_utc(cur.get("time"))
            return {
                "source": "open-meteo",
                "ok": True,
                "state": "ok",
                "endpoint": url,
                "lat": lat,
                "lon": lon,
                "temperature_c": cur.get("temperature_2m"),
                "humidity_pct": cur.get("relative_humidity_2m"),
                "wind_speed_kmh": cur.get("wind_speed_10m"),
                "weather_code": cur.get("weather_code"),
                "observed_at": observed.isoformat() if observed else None,
                "series": _meteo_series(data),
                "raw_current": cur,
                "message": f"Open-Meteo via {url}",
            }
        return {
            "source": "open-meteo",
            "ok": False,
            "state": "unavailable",
            "error": "; ".join(errors) or "source unavailable",
            "lat": lat,
            "lon": lon,
            "temperature_c": None,
            "humidity_pct": None,
            "wind_speed_kmh": None,
            "series": [],
            "observed_at": None,
        }
    finally:
        if own:
            client.close()


def _radar_unavailable(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "source": "radar",
        "state": "unavailable",
        "tile_url": None,
        "time_unix": None,
        "observed_at": None,
        "precip_in_view": None,
        "error": message,
    }


def _slippy_tile(lat: float, lon: float, zoom: int) -> tuple[int, int]:
    """XYZ tile that contains this lat/lon. Zoom is an integer tile level."""
    scale = 2**zoom
    x = int((float(lon) + 180.0) / 360.0 * scale)
    lat_rad = math.radians(max(-85.0, min(85.0, float(lat))))
    y = int((1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * scale)
    limit = scale - 1
    return max(0, min(limit, x)), max(0, min(limit, y))


def _radar_probe_zoom(zoom: float | None = None) -> int:
    """Integer XYZ zoom the desk overlay is drawn from."""
    level = RADAR_VIEW_ZOOM if zoom is None else float(zoom)
    return max(0, min(18, int(round(level))))


def _project_px(lat: float, lon: float, zoom: float) -> tuple[float, float]:
    scale = _RADAR_TILE_PX * (2.0**float(zoom))
    x = (float(lon) + 180.0) / 360.0 * scale
    lat_rad = math.radians(max(-85.0, min(85.0, float(lat))))
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * scale
    return x, y


def _unproject_px(x: float, y: float, zoom: float) -> tuple[float, float]:
    scale = _RADAR_TILE_PX * (2.0**float(zoom))
    lon = x / scale * 360.0 - 180.0
    merc = math.pi - 2.0 * math.pi * y / scale
    lat = math.degrees(math.atan(math.sinh(merc)))
    return lat, lon


def radar_viewport_tiles(
    *,
    center_lat: float = RADAR_VIEW_LAT,
    center_lon: float = RADAR_VIEW_LON,
    zoom: float = RADAR_VIEW_ZOOM,
    width_px: float,
    height_px: float = RADAR_MAP_HEIGHT_PX,
) -> list[tuple[int, int]]:
    """
    XYZ tiles covering the desk map frame.

    ``width_px`` is the live map column width. Tiles outside that rectangle
    are not sampled, including Houston when the column is too narrow to show it.
    """
    try:
        width = float(width_px)
        height = float(height_px)
    except (TypeError, ValueError):
        return []
    if width <= 0 or height <= 0:
        return []
    tile_zoom = _radar_probe_zoom(zoom)
    cx, cy = _project_px(center_lat, center_lon, zoom)
    half_w = width / 2.0
    half_h = height / 2.0
    lat_n, lon_w = _unproject_px(cx - half_w, cy - half_h, zoom)
    lat_s, lon_e = _unproject_px(cx + half_w, cy + half_h, zoom)
    x0, y0 = _slippy_tile(lat_n, lon_w, tile_zoom)
    x1, y1 = _slippy_tile(lat_s, lon_e, tile_zoom)
    return [
        (x, y)
        for x in range(min(x0, x1), max(x0, x1) + 1)
        for y in range(min(y0, y1), max(y0, y1) + 1)
    ]


def _png_has_echo(data: bytes) -> Optional[bool]:
    """True when the tile has a visible echo. None when it has no alpha channel."""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 — echo check is optional
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            if "A" not in image.getbands():
                return None
            alpha = image.convert("RGBA").getchannel("A")
            count = sum(1 for value in alpha.getdata() if value >= _RADAR_ECHO_ALPHA)
    except Exception:  # noqa: BLE001 — a bad tile must not blank the map
        return None
    return count >= _RADAR_ECHO_PIXELS


def _precip_in_view(
    client: httpx.Client,
    tile_url: str,
    *,
    width_px: float | None,
    height_px: float = RADAR_MAP_HEIGHT_PX,
) -> Optional[bool]:
    """
    True when the live map frame has an echo, False when that frame is clear.

    Samples only the XYZ tiles inside ``width_px`` by ``height_px``. None means
    the width is not known yet, or the tiles could not be read. The desk must
    not guess from a fixed frame.
    """
    if width_px is None:
        return None
    if "{z}" not in tile_url or "{x}" not in tile_url or "{y}" not in tile_url:
        return None
    tiles = radar_viewport_tiles(width_px=width_px, height_px=height_px)
    if not tiles:
        return None
    tile_zoom = _radar_probe_zoom()
    checked = False
    echo = False
    headers = {**_HTTP_HEADERS, "Accept": "image/png,image/*,*/*"}
    for x, y in tiles:
        url = (
            tile_url.replace("{z}", str(tile_zoom))
            .replace("{x}", str(x))
            .replace("{y}", str(y))
        )
        try:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
        except Exception:  # noqa: BLE001 — overlay still draws if a probe fails
            continue
        echo_here = _png_has_echo(resp.content)
        if echo_here is None:
            continue
        checked = True
        if echo_here:
            echo = True
            break
    if not checked:
        return None
    return echo


def _radar_from_rainviewer(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Pick the latest past RainViewer frame. Returns None if the payload is unusable."""
    host = str(data.get("host") or "https://tilecache.rainviewer.com").rstrip("/")
    past = (data.get("radar") or {}).get("past") or []
    if not past:
        return None
    frame = past[-1]
    path = str(frame.get("path") or "").strip()
    if path and not path.startswith("/"):
        path = "/" + path
    try:
        unix = int(frame.get("time"))
    except (TypeError, ValueError):
        unix = None
    if not path or unix is None:
        return None
    observed = datetime.fromtimestamp(unix, timezone.utc)
    return {
        "ok": True,
        "source": "rainviewer",
        "state": "ok",
        "tile_url": f"{host}{path}{_RAINVIEWER_TILE_SUFFIX}",
        "time_unix": unix,
        "observed_at": observed.isoformat(),
        "precip_in_view": None,
        "message": "RainViewer past frame",
    }


def _iem_nexrad_overlay(client: httpx.Client) -> dict[str, Any]:
    """Public IEM NEXRAD composite tiles. Used only if RainViewer is unreachable."""
    template = IEM_NEXRAD_TILE_URL
    # Probe one Gulf / Texas tile so a dead host fails closed.
    probe = template.replace("{z}", "5").replace("{x}", "7").replace("{y}", "13")
    try:
        headers = {**_HTTP_HEADERS, "Accept": "image/png,image/*,*/*"}
        resp = client.get(probe, headers=headers)
        resp.raise_for_status()
        if not resp.content:
            return _radar_unavailable("IEM NEXRAD returned an empty tile")
    except Exception as exc:  # noqa: BLE001 — radar is optional on the desk
        return _radar_unavailable(f"IEM NEXRAD: {exc}")
    return {
        "ok": True,
        "source": "iem-nexrad",
        "state": "ok",
        "tile_url": template,
        "time_unix": None,
        "observed_at": None,
        "precip_in_view": None,
        "message": "Iowa Environmental Mesonet NEXRAD composite",
    }


def _fetch_radar_frame(client: httpx.Client) -> dict[str, Any]:
    """Latest RainViewer frame, or IEM NEXRAD if RainViewer has none. No precip sample."""
    errors: list[str] = []
    try:
        resp = client.get(RAINVIEWER_MAPS_URL, headers=_HTTP_HEADERS)
        resp.raise_for_status()
        parsed = _radar_from_rainviewer(resp.json())
        if parsed is not None:
            return parsed
        errors.append("RainViewer: no past radar frame")
        result = _iem_nexrad_overlay(client)
    except Exception as exc:  # noqa: BLE001 — try the IEM fallback
        errors.append(f"{RAINVIEWER_MAPS_URL}: {exc}")
        result = _iem_nexrad_overlay(client)
    if result.get("ok"):
        return result
    errors.append(str(result.get("error") or "IEM NEXRAD failed"))
    return _radar_unavailable("; ".join(errors))


def _radar_width_key(width_px: float | None) -> int | None:
    """Integer pixel width of the map, or None when the column has not reported one."""
    if width_px is None:
        return None
    try:
        width = int(round(float(width_px)))
    except (TypeError, ValueError):
        return None
    if width <= 0:
        return None
    return width


def fetch_radar_overlay(
    client: Optional[httpx.Client] = None,
    *,
    map_width_px: float | None = None,
) -> dict[str, Any]:
    """
    Latest public precipitation radar tiles (no API key).

    Prefers RainViewer's latest past frame and falls back to IEM NEXRAD
    tiles. Never raises. The frame list is cached for about five minutes.
    Precipitation is sampled only for ``map_width_px``, the live map column.
    A cached sample from another width is not reused.
    """
    now = time.time()
    width_key = _radar_width_key(map_width_px)
    frame = _radar_cache.get("frame")
    fresh = frame is not None and now < float(_radar_cache.get("expires_at") or 0)
    precip_cache: dict[int, Any] = _radar_cache.setdefault("precip", {})
    if fresh and (width_key is None or width_key in precip_cache):
        result = dict(frame)
        result["precip_in_view"] = None if width_key is None else precip_cache[width_key]
        result["map_width_px"] = width_key
        return result

    own = client is None
    client = client or httpx.Client(timeout=_http_timeout(), follow_redirects=True)
    try:
        if not fresh:
            frame = _fetch_radar_frame(client)
            frame = dict(frame)
            frame["precip_in_view"] = None
            ttl = _RADAR_CACHE_TTL if frame.get("ok") else min(60.0, _RADAR_CACHE_TTL)
            _radar_cache["frame"] = frame
            _radar_cache["precip"] = {}
            _radar_cache["expires_at"] = now + ttl
            precip_cache = _radar_cache["precip"]
        assert frame is not None
        result = dict(frame)
        result["map_width_px"] = width_key
        if width_key is None or not result.get("ok"):
            result["precip_in_view"] = None
            return result
        precip = _precip_in_view(client, str(result.get("tile_url") or ""), width_px=width_key)
        precip_cache[width_key] = precip
        result["precip_in_view"] = precip
        return result
    finally:
        if own:
            client.close()


def _eia_unavailable(message: str, *, skipped: bool = False) -> dict[str, Any]:
    return {
        "source": "eia",
        "ok": False,
        "skipped": skipped,
        "state": "unavailable",
        "reason": message,
        "error": None if skipped else message,
        "price_usd_mmbtu": None,
        "observed_at": None,
        "history": [],
    }


def fetch_eia_natural_gas_price(
    api_key: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> dict[str, Any]:
    """
    EIA daily series (default RNGWHHD, Henry Hub spot).

    Pulls about EIA_HISTORY_DAYS (default 90) of daily points.
    No key, an error, or an empty body yields a null price. No stand-in number.
    """
    key = _resolve_eia_api_key(api_key if api_key is not None else None)
    series_id = eia_series_id()
    if not key:
        return _eia_unavailable("EIA_API_KEY not set", skipped=True)

    url = f"{EIA_BASE}/{EIA_SERIES_ROUTE}"
    days = max(EIA_HISTORY_DAYS, 1)
    start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    params = {
        "api_key": key,
        "frequency": "daily",
        "data[0]": "value",
        "facets[series][]": series_id,
        "start": start,
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "length": days + 30,
    }
    own = client is None
    client = client or httpx.Client(timeout=_http_timeout(), follow_redirects=True)
    try:
        resp = client.get(url, params=params, headers=_HTTP_HEADERS)
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, dict) and body.get("error"):
            err = body["error"]
            text = err.get("message") if isinstance(err, dict) else str(err)
            return _eia_unavailable(_redact(str(text), key))
        rows = (body.get("response") or {}).get("data") or []
        history: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            reported = str(row.get("series") or "").upper()
            if reported and reported not in {series_id, f"NG.{series_id}.D"}:
                continue
            raw_value = row.get("value")
            period = row.get("period")
            if raw_value is None or not period:
                continue
            try:
                number = float(raw_value)
            except (TypeError, ValueError):
                continue
            history.append({"period": str(period), "value": number})
        if not history:
            return _eia_unavailable("empty EIA response")
        history.sort(key=lambda row: str(row["period"]))
        latest = history[-1]
        return {
            "source": "eia",
            "ok": True,
            "state": "ok",
            "series_id": series_id,
            "price_usd_mmbtu": latest["value"],
            "period": latest["period"],
            "observed_at": latest["period"],
            "history": history,
            "message": f"EIA {series_id} · {latest['period']} · {len(history)} daily points",
        }
    except Exception as exc:  # noqa: BLE001
        return _eia_unavailable(_redact(str(exc), key))
    finally:
        if own:
            client.close()


def _load_factor_from_weather(temperature_c: Optional[float]) -> Optional[float]:
    """
    Map outdoor temp → relative load factor for the local burn ritual.

    Missing temperature returns None. The ritual must not invent a load.
    """
    if temperature_c is None:
        return None
    # Comfort band ~18–24 C
    deviation = abs(float(temperature_c) - 21.0)
    # 0 C or 42 C → factor approaches ~1.0; mild → ~0.82
    factor = 0.82 + min(deviation, 20.0) / 20.0 * 0.18
    return round(min(1.0, max(0.55, factor)), 4)


def _burn_noise_from_wind(wind_kmh: Optional[float]) -> float:
    """Small actual-vs-award noise from wind (0–3%)."""
    if wind_kmh is None:
        return 0.0
    # Cap influence
    return round(min(float(wind_kmh), 40.0) / 40.0 * 0.03, 4)


def build_operator_payload(
    snapshot: dict[str, Any],
    *,
    plant_id: str = DEFAULT_PLANT_ID,
    heat_rate: float = DEFAULT_HEAT_RATE,
    nameplate_mw: float = DEFAULT_NAMEPLATE_MW,
    hours: float = 1.0,
) -> dict[str, Any]:
    """
    Map a public-feed snapshot into gas_burn_update ritual fields.
    Pure function over snapshot dict (testable without network).
    """
    weather = snapshot.get("weather") or {}
    gas = snapshot.get("natural_gas") or {}
    temp = weather.get("temperature_c")
    wind = weather.get("wind_speed_kmh")

    load_factor = _load_factor_from_weather(temp)
    synthetic = (weather.get("source") == "synthetic") or (weather.get("quality") == "synthetic")
    if load_factor is None:
        award_mw = None
        estimated = None
        actual = None
    else:
        award_mw = round(nameplate_mw * load_factor, 2)
        estimated = award_mw * heat_rate * hours
        noise = _burn_noise_from_wind(wind)
        # Slight under-burn when mild wind; over-burn signal when hot (temp-driven)
        temp_bias = 0.0
        if temp is not None and float(temp) > 32:
            temp_bias = 0.02
        elif temp is not None and float(temp) < 5:
            temp_bias = 0.015
        actual = round(estimated * (1.0 + noise + temp_bias), 2)

    gas_price = gas.get("price_usd_mmbtu") if gas.get("ok") else None
    notes_bits = [
        "SYNTHETIC" if synthetic else "derived-from-weather",
        "not a measured tag",
    ]
    if load_factor is not None:
        notes_bits.append(f"load_factor={load_factor}")
    if weather.get("ok"):
        notes_bits.append(f"temp_c={temp}")
    if gas_price is not None:
        notes_bits.append(f"ng_usd_mmbtu={gas_price}")

    return {
        "plant_id": plant_id,
        "heat_rate": heat_rate,
        "award_mw": award_mw,
        "actual_burn_mmbtu": actual,
        "hours": hours,
        "notes": "; ".join(notes_bits),
        # extras for dashboard / audit (ignored by ritual if unused)
        "nameplate_mw": nameplate_mw,
        "load_factor": load_factor,
        "estimated_burn_mmbtu": None if estimated is None else round(estimated, 2),
        "gas_price_usd_mmbtu": gas_price,
        "measurement": False,
        "quality": "synthetic" if synthetic else "derived",
        "ingest_at": snapshot.get("fetched_at") or _utc_now(),
        "sources": {
            "weather": weather.get("source"),
            "weather_ok": weather.get("ok"),
            "natural_gas": gas.get("source"),
            "natural_gas_ok": gas.get("ok"),
        },
    }


def fetch_demo_snapshot(
    *,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    eia_api_key: Optional[str] = None,
) -> dict[str, Any]:
    """
    Pull public feeds and return a single snapshot for the demo plant.
    Network errors are embedded; snapshot always returns a structure.
    """
    with httpx.Client(timeout=_http_timeout(), follow_redirects=True) as client:
        weather = fetch_open_meteo(lat=lat, lon=lon, client=client)
        gas = fetch_eia_natural_gas_price(api_key=eia_api_key, client=client)

    return {
        "fetched_at": _utc_now(),
        "demo": True,
        "plant_id": DEFAULT_PLANT_ID,
        "location": {"lat": lat, "lon": lon},
        "weather": weather,
        "natural_gas": gas,
        # Convenience: pre-built ritual payload
        "operator_payload": build_operator_payload(
            {"weather": weather, "natural_gas": gas, "fetched_at": _utc_now()}
        ),
    }


def synthetic_tick(seed: Optional[float] = None) -> dict[str, Any]:
    """
    Offline fallback: no network. Deterministic-ish payload for CI / air-gapped demos.
    """
    t = seed if seed is not None else datetime.now(timezone.utc).timetuple().tm_yday
    # Smooth seasonal-ish oscillation
    temp = 21.0 + 12.0 * math.sin(t / 365.0 * 2 * math.pi)
    weather = {
        "source": "synthetic",
        "quality": "synthetic",
        "ok": True,
        "state": "synthetic",
        "temperature_c": round(temp, 1),
        "humidity_pct": 55,
        "wind_speed_kmh": 10.0 + (t % 7),
        "observed_at": _utc_now(),
        "label": "synthetic",
    }
    gas = {
        "source": "synthetic",
        "quality": "synthetic",
        "ok": True,
        "state": "synthetic",
        "price_usd_mmbtu": round(2.5 + (t % 10) * 0.05, 2),
        "observed_at": _utc_now(),
        "label": "synthetic",
    }
    snap = {
        "fetched_at": _utc_now(),
        "demo": True,
        "synthetic": True,
        "label": "synthetic",
        "plant_id": DEFAULT_PLANT_ID,
        "weather": weather,
        "natural_gas": gas,
    }
    snap["operator_payload"] = build_operator_payload(snap)
    return snap
