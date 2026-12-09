"""
Real Time Desk.

Latest public tags, source health, and an optional local Ollama query.
A missing feed stays empty. Synthetic samples are labeled and stay off the model path.
"""

from __future__ import annotations

import html
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from spire_reactor.ingest.desk_pull import (
    collect_public_desk,
    summarize,
)
from spire_reactor.ingest.ercot_grid import load_grid_snapshot
from spire_reactor.ingest.public_feeds import (
    DEFAULT_LAT,
    DEFAULT_LON,
    RADAR_MAP_HEIGHT_PX,
    RADAR_STALE_MINUTES,
    RADAR_VIEW_LAT,
    RADAR_VIEW_LON,
    RADAR_VIEW_ZOOM,
    fetch_radar_overlay,
)
from spire_reactor.model.ollama_desk import ask_desk, ollama_model, probe_ollama
from spire_reactor.tags.derived import (
    houston_north_spread,
    houston_north_spread_at,
    implied_heat_rate,
    implied_heat_rate_at,
)
from spire_reactor.tags.schema import (
    QUALITY_SYNTHETIC,
    desk_timezone,
    eia_price_tag,
    ercot_eea_tag,
    ercot_lmp_tag,
    ercot_prc_tag,
    format_period_date,
    key_tags,
    utc_now,
    weather_site,
)
from spire_reactor.tags.staleness import (
    FeedState,
    evaluate_all,
    evaluate_sample,
    evaluate_source,
    freshness_word,
    is_live,
    normalize_state,
    sample_freshness,
)
from spire_reactor.tags.store import get_store

from dashboard.setup_stage import render_integration_status_strip

_UNIT_LABEL = {"degC": "°F", "km/h": "mph"}
LMP_THRESHOLD_USD = 100.0
LMP_CHART_HOURS = 24
DESK_FOOTER = "Public data only. No recommendations or trading signals."


def _shown_unit(unit: str, tag: str = "") -> str:
    if unit == "degC" or tag.endswith(".TEMP_C"):
        return "°F"
    if unit == "km/h" or tag.endswith(".WIND_KMH"):
        return "mph"
    return _UNIT_LABEL.get(unit, unit)


def _to_display(value: float, unit: str, tag: str = "") -> float:
    if unit == "degC" or tag.endswith(".TEMP_C"):
        return value * 9.0 / 5.0 + 32.0
    if unit == "km/h" or tag.endswith(".WIND_KMH"):
        return value / 1.609344
    return value


def _clock(moment: Any) -> str:
    return moment.astimezone(desk_timezone()).strftime("%H:%M %Z")


def _tile_label(spec: Any) -> str:
    """Short operator label; the full tag stays in the caption."""
    parts = str(spec.tag).split(".")
    family = parts[0] if parts else ""
    entity = parts[1] if len(parts) > 1 else ""
    variable = parts[-1] if parts else str(spec.tag)
    if variable == "TEMP_C":
        return "Temperature"
    if variable == "WIND_KMH":
        return "Wind"
    if variable == "RH_PCT":
        return "Humidity"
    if variable == "RNGWHHD" or (family == "EIA" and entity == "NG"):
        return "Henry Hub"
    if family == "ERCOT" and variable == "LMP":
        name = entity.replace("HB_", "").replace("LZ_", "LZ ").replace("_", " ").title()
        return f"{name} LMP"
    if family == "PJM" and variable == "LMP":
        return f"{entity.title()} LMP"
    return str(spec.tag)


def _format_value(value: float, unit: str, tag: str = "") -> str:
    shown = _to_display(value, unit, tag)
    shown_unit = _shown_unit(unit, tag)
    if shown_unit == "%":
        text = f"{shown:.0f}"
    elif shown_unit in {"°F", "°C"}:
        text = f"{shown:.1f}"
    elif shown_unit == "mph":
        text = f"{shown:.1f}"
    else:
        text = f"{shown:.2f}"
    return f"{text} {shown_unit}"


def _format_delta(delta: float, unit: str, tag: str = "") -> str:
    shown_unit = _shown_unit(unit, tag)
    if shown_unit == "%":
        return f"{delta:+.0f}"
    if shown_unit in {"°F", "°C", "mph"}:
        return f"{delta:+.1f}"
    return f"{delta:+.2f}"


def _format_magnitude(delta: float, unit: str, tag: str = "") -> str:
    return _format_delta(abs(delta), unit, tag).lstrip("+")


def _arrow_delta(delta: float, unit: str, tag: str = "") -> str:
    mag = _format_magnitude(delta, unit, tag)
    if delta > 0:
        return f"▲{mag}"
    if delta < 0:
        return f"▼{mag}"
    return mag


def _period_short(moment: Any) -> str:
    iso = format_period_date(moment)
    try:
        year, month, day = iso.split("-")
        months = (
            "Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
        )
        return f"{months[int(month) - 1]} {int(day)}"
    except (ValueError, IndexError):
        return iso


def _meta_line(
    sample: Any,
    prior: Any,
    ago: Any,
    unit: str,
    tag: str,
    *,
    daily: bool,
) -> str:
    parts: list[str] = []
    if daily:
        parts.append(_period_short(sample.ts_utc))
    else:
        parts.append(_clock(sample.ts_utc))
    current = _to_display(float(sample.value), unit, tag)
    if prior is not None and prior.value is not None:
        previous = _to_display(float(prior.value), unit, tag)
        label = "vs prior day" if daily else "vs prior"
        parts.append(f"{_arrow_delta(current - previous, unit, tag)} {label}")
    if not daily and ago is not None and ago.value is not None:
        previous = _to_display(float(ago.value), unit, tag)
        parts.append(f"{_arrow_delta(current - previous, unit, tag)} vs 24h")
    return " · ".join(parts)


def _card_html(
    *,
    title: str,
    value: str,
    subtitle: str = "",
    meta: str = "",
) -> str:
    sub = f'<div class="desk-card-sub">{html.escape(subtitle)}</div>' if subtitle else ""
    meta_text = html.escape(meta) if meta else ""
    meta_html = f'<div class="desk-card-meta">{meta_text}</div>' if meta_text else ""
    return (
        '<div class="desk-card">'
        f'<div class="desk-card-title">{html.escape(title)}</div>'
        f"{sub}"
        f'<div class="desk-card-value">{html.escape(value)}</div>'
        f"{meta_html}"
        "</div>"
    )


def _card_row_html(cards: list[str]) -> str:
    """One wrapping row. Each card is the fixed width in .desk-card, so nothing pads the row out."""
    return f'<div class="desk-row">{"".join(cards)}</div>'


def _card_row(cards: list[str], columns: int | None = None) -> None:
    del columns  # width is the fixed .desk-card size, not a column count
    st.markdown(_card_row_html(cards), unsafe_allow_html=True)


def _prior_and_ago(store: Any, tag: str, sample: Any, *, quality: str, cadence: str) -> tuple[Any, Any]:
    """Previous stored interval, and the sample from ~24h earlier. EIA uses the prior trading day only."""
    if cadence == "daily":
        history = store.series(tag, sample.ts_utc - timedelta(days=21), sample.ts_utc - timedelta(seconds=1), quality=quality)
        prior = history[-1] if history else None
        return prior, None
    history = store.series(
        tag,
        sample.ts_utc - timedelta(hours=6),
        sample.ts_utc - timedelta(seconds=1),
        quality=quality,
    )
    prior = history[-1] if history else None
    ago = store.latest_at(tag, sample.ts_utc - timedelta(hours=24), quality=quality)
    if ago is not None and ago.ts_utc == sample.ts_utc:
        ago = None
    return prior, ago


def _freshness_kind(freshness: str) -> str:
    return {
        "live": "badge-green",
        "ok": "badge-green",
        "amber": "badge-amber",
        "stale": "badge-amber",
        "retained": "badge-amber",
        "red": "badge-red",
        "synthetic": "badge-amber",
        "not_connected": "badge-muted",
        "not connected": "badge-muted",
    }.get(freshness, "badge-red")


def _freshness_word(row: dict[str, Any]) -> str:
    return freshness_word(row)


def _feed_chip_html(row: dict[str, Any]) -> str:
    name = html.escape(str(row.get("name") or row.get("source") or ""))
    word = html.escape(_freshness_word(row))
    kind = _freshness_kind(str(row.get("freshness") or row.get("state") or "unavailable"))
    as_of = str(row.get("as_of_label") or "").strip()
    if len(as_of) == 10 and as_of[4] == "-" and as_of[7] == "-":
        try:
            as_of = _period_short(row["as_of"]) if row.get("as_of") is not None else as_of
        except Exception:  # noqa: BLE001
            pass
    age = str(row.get("age_label") or "").strip()
    detail = ""
    state = (
        normalize_state(row.get("state"))
        if row.get("state") is not None
        else normalize_state(row.get("freshness"))
    )
    if as_of and state not in {FeedState.NOT_CONNECTED, FeedState.UNAVAILABLE}:
        if age and not row.get("daily"):
            detail = f'<span class="chip-asof">{html.escape(as_of)} · {html.escape(age)}</span>'
        else:
            detail = f'<span class="chip-asof">{html.escape(as_of)}</span>'
    return (
        f'<span class="desk-chip desk-badge {kind}">'
        f'<span class="chip-name">{name}</span> '
        f'<span class="chip-state">{word}</span>'
        f"{detail}"
        "</span>"
    )


def _ensure_feeds() -> None:
    force = bool(st.session_state.pop("force_pull", False))
    store = get_store()
    if store.mode() == "synthetic" and not force:
        return
    fetched = store.fetched_at()
    age = None if fetched is None else (utc_now() - fetched).total_seconds()
    auto = bool(st.session_state.get("auto_refresh", True))
    if force or age is None or (auto and age > 50):
        collect_public_desk()


def _ollama_status() -> dict[str, Any]:
    cached = st.session_state.get("ollama_probe")
    now = time.time()
    if isinstance(cached, dict) and now - float(cached.get("t") or 0) < 30:
        return cached
    probed = probe_ollama()
    cached = {"t": now, "ok": bool(probed.get("ok")), "message": probed.get("message") or ""}
    st.session_state["ollama_probe"] = cached
    return cached


def _last_good_sample(store: Any, spec: Any, state: str | FeedState, quality: str) -> Any:
    """Return the stored sample for live/stale/retained/synthetic feeds; None when unavailable or not connected."""
    canonical = normalize_state(state)
    if canonical in {FeedState.NOT_CONNECTED, FeedState.UNAVAILABLE}:
        return None
    sample = store.latest(spec.tag, quality=quality)
    if sample is None or sample.value is None:
        return None
    return sample


def _eia_subtitle(sample: Any, evaluated: dict[str, Any], state: str | FeedState) -> str:
    canonical = normalize_state(state)
    if sample is None or getattr(sample, "value", None) is None:
        return "EIA daily"
    if canonical == FeedState.RETAINED:
        return f"EIA daily · {_period_short(sample.ts_utc)} · retained · refresh failed, showing last good"
    if canonical == FeedState.STALE:
        return f"EIA daily · {_period_short(sample.ts_utc)} · stale"
    return "EIA daily"


def _spec_card_html(
    spec: Any,
    *,
    store: Any | None = None,
    now: datetime | None = None,
) -> str:
    store = store or get_store()
    evaluated = evaluate_source(spec.source, store=store, now=now)
    state = normalize_state(evaluated.get("state"))
    quality = QUALITY_SYNTHETIC if state == FeedState.SYNTHETIC else "good"
    sample = _last_good_sample(store, spec, state, quality)
    if state == FeedState.OK and sample is not None:
        if evaluate_sample(spec.source, sample.ts_utc, now=now) != FeedState.OK:
            state = FeedState.STALE
    title = _tile_label(spec)
    if spec.source == "eia":
        subtitle = _eia_subtitle(sample, evaluated, state)
    elif state == FeedState.RETAINED:
        subtitle = "retained · refresh failed, showing last good"
    elif state == FeedState.STALE:
        subtitle = "stale"
    else:
        subtitle = ""
    if state == FeedState.NOT_CONNECTED:
        return _card_html(title=title, value="—", subtitle=subtitle, meta="not connected")
    if sample is None or sample.value is None or state == FeedState.UNAVAILABLE:
        return _card_html(title=title, value="—", subtitle=subtitle, meta="unavailable")
    prefix = "SYNTHETIC " if sample.quality == QUALITY_SYNTHETIC else ""
    prior, ago = _prior_and_ago(store, spec.tag, sample, quality=quality, cadence=spec.cadence)
    meta = _meta_line(sample, prior, ago, spec.unit, spec.tag, daily=spec.cadence == "daily")
    return _card_html(
        title=title,
        value=prefix + _format_value(float(sample.value), spec.unit, spec.tag),
        subtitle=subtitle,
        meta=meta,
    )


def _radar_moment(radar: dict[str, Any]) -> datetime | None:
    raw = radar.get("observed_at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def _radar_status_html(radar: dict[str, Any], *, show: bool) -> str:
    if not show:
        return '<p class="radar-status">Radar overlay off</p>'
    if not radar.get("ok"):
        err = str(radar.get("error") or "source unavailable")
        return f'<p class="radar-status is-bad">Radar unavailable · {html.escape(err)}</p>'
    source = str(radar.get("source") or "")
    if source == "rainviewer":
        source_name = "RainViewer"
    elif source == "iem-nexrad":
        source_name = "IEM NEXRAD"
    else:
        source_name = source or "radar"
    moment = _radar_moment(radar)
    as_of = None
    age_min = None
    if moment is not None:
        as_of = _clock(moment)
        age_min = max(0, int((utc_now() - moment.astimezone(timezone.utc)).total_seconds() // 60))
    precip = radar.get("precip_in_view")
    if precip is True:
        precip_text = "precipitation in view"
    elif precip is False:
        precip_text = "no precipitation in view"
    else:
        precip_text = None
    stale = age_min is not None and age_min > RADAR_STALE_MINUTES
    parts = ["Radar delayed" if stale else "Radar active", source_name]
    if as_of:
        parts.append(f"as of {as_of}")
    elif source == "iem-nexrad":
        parts.append("as of latest composite")
    if stale and age_min is not None:
        parts.append(f"{age_min} min old")
    if precip_text:
        parts.append(precip_text)
    klass = "radar-status is-amber" if stale else "radar-status"
    return f'<p class="{klass}">{html.escape(" · ".join(parts))}</p>'


def _radar_legend_html() -> str:
    return (
        '<div class="radar-legend">'
        "<span>Light</span>"
        '<span class="radar-legend-bar" role="img" aria-label="Radar intensity from light to heavy"></span>'
        "<span>Heavy</span>"
        "</div>"
    )


_RADAR_MAP_WIDTH_KEY = "desk_radar_map_width"
_RADAR_MAP_WIDTH = None

# Measures the map column. A line break keeps this inline, not a file path.
_RADAR_MAP_WIDTH_JS = """
export default function (component) {
  const { parentElement, setStateValue, key } = component
  const root = parentElement.getRootNode()
  const host = root && root.host ? root.host : parentElement
  const seen = globalThis.__openalphaRadarWidthSeen || (globalThis.__openalphaRadarWidthSeen = {})
  const boxes = globalThis.__openalphaRadarWidths || (globalThis.__openalphaRadarWidths = new WeakMap())
  const id = String(key || "map")
  let box = boxes.get(host)
  if (!box) {
    box = { timer: 0, setStateValue: setStateValue, observer: null }
    const publish = () => {
      const width = Math.round(host.getBoundingClientRect().width)
      if (width <= 0 || seen[id] === width) return
      seen[id] = width
      box.setStateValue("width", width)
    }
    box.observer = new ResizeObserver(() => {
      window.clearTimeout(box.timer)
      box.timer = window.setTimeout(publish, 120)
    })
    box.observer.observe(host)
    boxes.set(host, box)
    publish()
  } else {
    box.setStateValue = setStateValue
  }
  return () => {
    window.clearTimeout(box.timer)
    if (box.observer) box.observer.disconnect()
    boxes.delete(host)
  }
}
"""


def _radar_map_width_component():
    """One registrar. Remaking it on every run would replace the component."""
    global _RADAR_MAP_WIDTH
    if _RADAR_MAP_WIDTH is None:
        _RADAR_MAP_WIDTH = st.components.v2.component(
            "openalpha_radar_map_width",
            html="<span hidden></span>",
            css=":host { display: block; height: 0; margin: 0; overflow: hidden; }\n",
            js=_RADAR_MAP_WIDTH_JS,
        )
    return _RADAR_MAP_WIDTH


def _live_map_width_px() -> int | None:
    """Pixel width of this map column from the browser, once it has been measured."""
    state = st.session_state.get(_RADAR_MAP_WIDTH_KEY)
    raw = state.get("width") if isinstance(state, dict) else None
    width = None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        width = int(raw)
    _radar_map_width_component()(
        key=_RADAR_MAP_WIDTH_KEY,
        width="stretch",
        height="content",
        on_width_change=lambda: None,
    )
    return width


def _weather_radar_map(*, height: int = RADAR_MAP_HEIGHT_PX) -> None:
    """ERCOT/Houston map. The overlay checkbox stays; a clear frame still gets a status line."""
    title_col, toggle_col = st.columns([1.35, 1], gap="small")
    with title_col:
        st.markdown('<div class="panel-title">Radar</div>', unsafe_allow_html=True)
    with toggle_col:
        show = st.checkbox("Radar overlay", value=True, key="wx_radar_overlay")
    # The measurer and the chart share this column. Gap none keeps the probe from opening a slot.
    with st.container(gap=None):
        map_width = _live_map_width_px()
        radar: dict[str, Any] = fetch_radar_overlay(map_width_px=map_width) if show else {}
        layers: list[dict[str, Any]] = []
        if show and radar.get("ok") and radar.get("tile_url"):
            layers.append(
                {
                    "sourcetype": "raster",
                    "source": [str(radar["tile_url"])],
                    "below": "traces",
                    "opacity": 0.8,
                }
            )
        site = weather_site()
        fig = go.Figure(
            go.Scattermapbox(
                lat=[DEFAULT_LAT],
                lon=[DEFAULT_LON],
                mode="markers",
                marker={"size": 12, "color": "#0a0a0a"},
                text=[site],
                hoverinfo="text",
                showlegend=False,
            )
        )
        fig.update_layout(
            mapbox={
                "style": "open-street-map",
                "center": {"lat": RADAR_VIEW_LAT, "lon": RADAR_VIEW_LON},
                "zoom": RADAR_VIEW_ZOOM,
                "layers": layers,
            },
            margin={"l": 0, "r": 0, "t": 0, "b": 0},
            height=height,
            paper_bgcolor="rgba(0,0,0,0)",
        )
        st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})
    st.markdown(_radar_status_html(radar, show=show), unsafe_allow_html=True)
    if show and radar.get("ok"):
        st.markdown(_radar_legend_html(), unsafe_allow_html=True)


def _eia_history_chart(spec: Any) -> None:
    store = get_store()
    evaluated = evaluate_source(spec.source, store=store)
    state = normalize_state(evaluated.get("state"))
    if state == FeedState.NOT_CONNECTED:
        return
    quality = QUALITY_SYNTHETIC if state == FeedState.SYNTHETIC else "good"
    points = store.series(spec.tag, utc_now() - timedelta(days=90), utc_now(), quality=quality)
    if state == FeedState.UNAVAILABLE and len(points) < 2:
        return
    if len(points) < 2:
        st.caption("Not enough EIA history to chart yet.")
        return
    frame = pd.DataFrame(
        {
            # Naive dates so the axis shows the EIA period, not a shifted local clock.
            "period": pd.to_datetime([format_period_date(point.ts_utc) for point in points]),
            "USD/MMBtu": [point.value for point in points],
        }
    )
    chart = px.line(frame, x="period", y="USD/MMBtu")
    chart.update_traces(line={"width": 2, "color": "#0f172a"}, hovertemplate="%{x|%b %d, %Y}<br>%{y:.2f} USD/MMBtu<extra></extra>")
    chart.update_xaxes(tickformat="%b %d", nticks=8, title="", showgrid=False, ticks="outside")
    chart.update_yaxes(title="USD/MMBtu", gridcolor="#e5e7eb", zeroline=False, ticks="outside")
    chart.update_layout(
        height=260,
        margin=dict(l=8, r=8, t=8, b=8),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        hovermode="x unified",
        showlegend=False,
    )
    st.plotly_chart(chart, width="stretch", config={"displayModeBar": False})
    first = format_period_date(points[0].ts_utc)
    last = format_period_date(points[-1].ts_utc)
    st.caption(f"{spec.tag} · daily · {first} to {last} · {len(points)} points")



def _derived_meta(current: float, prior: float | None, ago: float | None, unit: str, when: str) -> str:
    parts = [when] if when else []
    if prior is not None:
        parts.append(f"{_arrow_delta(current - prior, unit)} vs prior")
    if ago is not None:
        parts.append(f"{_arrow_delta(current - ago, unit)} vs 24h")
    return " · ".join(parts)


def _gas_cards_html(*, store: Any | None = None, now: datetime | None = None) -> list[str]:
    store = store or get_store()
    moment = now or utc_now()
    quality = QUALITY_SYNTHETIC if store.mode() == "synthetic" else "good"
    henry_spec = next((spec for spec in key_tags() if spec.tag == eia_price_tag()), None)
    henry = (
        _spec_card_html(henry_spec, store=store, now=moment)
        if henry_spec is not None
        else _card_html(title="Henry Hub", value="—", meta="unavailable")
    )
    heat = implied_heat_rate(store=store, quality=quality, now=moment)
    if heat["ok"]:
        history = store.series(
            heat["houston"].tag,
            heat["houston"].ts_utc - timedelta(hours=6),
            heat["houston"].ts_utc - timedelta(seconds=1),
            quality=quality,
        )
        prior = implied_heat_rate_at(history[-1].ts_utc, store=store, quality=quality) if history else None
        ago = implied_heat_rate_at(heat["houston"].ts_utc - timedelta(hours=24), store=store, quality=quality)
        gas = _period_short(heat["henry"].ts_utc)
        heat_card = _card_html(
            title="Implied heat rate",
            subtitle=f"Houston LMP ÷ Henry Hub · gas {gas}",
            value=f"{heat['value']:.2f} {heat['unit']}",
            meta=_derived_meta(float(heat["value"]), prior, ago, heat["unit"], _clock(heat["houston"].ts_utc)),
        )
    else:
        gas = heat.get("gas_date") or "no period"
        reason = str(heat.get("reason") or ", ".join(heat.get("missing") or []) or "inputs unavailable")
        heat_card = _card_html(
            title="Implied heat rate",
            subtitle=f"Houston LMP ÷ Henry Hub · gas {gas}",
            value="—",
            meta=reason,
        )
    spread = houston_north_spread(store=store, quality=quality, now=moment)
    if spread["ok"]:
        history = store.series(
            spread["houston"].tag,
            spread["houston"].ts_utc - timedelta(hours=6),
            spread["houston"].ts_utc - timedelta(seconds=1),
            quality=quality,
        )
        prior = houston_north_spread_at(history[-1].ts_utc, store=store, quality=quality) if history else None
        ago = houston_north_spread_at(spread["houston"].ts_utc - timedelta(hours=24), store=store, quality=quality)
        spread_card = _card_html(
            title="Houston–North spread",
            subtitle="HB_HOUSTON − HB_NORTH",
            value=f"{spread['value']:.2f} {spread['unit']}",
            meta=_derived_meta(float(spread["value"]), prior, ago, spread["unit"], _clock(spread["houston"].ts_utc)),
        )
    else:
        reason = str(spread.get("reason") or ", ".join(spread.get("missing") or []) or "inputs unavailable")
        spread_card = _card_html(
            title="Houston–North spread",
            subtitle="HB_HOUSTON − HB_NORTH",
            value="—",
            meta=reason,
        )
    return [henry, heat_card, spread_card]


def _count_threshold_crossings(values: list[float], threshold: float = LMP_THRESHOLD_USD) -> int:
    count = 0
    for left, right in zip(values, values[1:], strict=False):
        if (left - threshold) * (right - threshold) < 0:
            count += 1
        elif left != threshold and right == threshold:
            count += 1
    return count


def _lmp_threshold_chart(*, height: int = 352) -> None:
    store = get_store()
    quality = QUALITY_SYNTHETIC if store.mode() == "synthetic" else "good"
    tag = ercot_lmp_tag("HB_HOUSTON")
    end = utc_now()
    start = end - timedelta(hours=LMP_CHART_HOURS)
    points = [row for row in store.series(tag, start, end, quality=quality) if row.value is not None]
    st.markdown('<div class="panel-title">Houston LMP</div>', unsafe_allow_html=True)
    if len(points) < 2:
        st.caption("Not enough Houston LMP samples in the last 24 hours for a chart.")
        return
    frame = pd.DataFrame(
        {
            "time": pd.to_datetime([point.ts_utc for point in points], utc=True).tz_convert(desk_timezone()),
            "clock": [_clock(point.ts_utc) for point in points],
            "USD/MWh": [float(point.value) for point in points],
        }
    )
    chart = px.line(frame, x="time", y="USD/MWh", custom_data=["clock"])
    chart.update_traces(
        line={"width": 2, "color": "#0f172a"},
        hovertemplate="%{customdata[0]}<br>%{y:.2f} USD/MWh<extra></extra>",
    )
    chart.add_hline(
        y=LMP_THRESHOLD_USD,
        line_dash="dot",
        line_color="#b45309",
        line_width=1.5,
        annotation_text="$100/MWh threshold",
        annotation_position="top left",
        annotation_font_size=11,
        annotation_font_color="#b45309",
    )
    chart.update_xaxes(tickformat="%H:%M", nticks=8, title="", showgrid=False, ticks="outside")
    chart.update_yaxes(title="USD/MWh", gridcolor="#e5e7eb", zeroline=False, ticks="outside")
    chart.update_layout(
        height=height,
        margin=dict(l=8, r=8, t=16, b=8),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        hovermode="x unified",
        showlegend=False,
    )
    st.plotly_chart(chart, width="stretch", config={"displayModeBar": False})
    crossings = _count_threshold_crossings([float(point.value) for point in points])
    first = _clock(points[0].ts_utc)
    last = _clock(points[-1].ts_utc)
    st.markdown(
        '<p class="panel-note">'
        f"$100/MWh threshold line · {crossings} crossing"
        f"{'' if crossings == 1 else 's'} in this window · {html.escape(first)}–{html.escape(last)}"
        "</p>",
        unsafe_allow_html=True,
    )


def _status_chip(name: str, kind: str, state: str, detail: str = "") -> str:
    extra = f'<span class="chip-asof">{html.escape(detail)}</span>' if detail else ""
    return (
        f'<span class="desk-chip desk-badge {kind}">'
        f'<span class="chip-name">{html.escape(name)}</span> '
        f'<span class="chip-state">{html.escape(state)}</span>'
        f"{extra}"
        "</span>"
    )


def _grid_age(observed: Any, *, now: datetime | None = None) -> tuple[str, str, str]:
    """Badge class, live/stale word, and clock for one ERCOT grid reading."""
    if not isinstance(observed, datetime):
        return "badge-red", "unavailable", ""
    moment = observed if observed.tzinfo is not None else observed.replace(tzinfo=timezone.utc)
    tier, _age = sample_freshness("ercot", moment, now)
    as_of = _clock(moment)
    if tier == "red":
        return "badge-red", "stale", as_of
    if tier == "amber":
        return "badge-amber", "stale", as_of
    return "badge-green", "live", as_of


def _grid_pills_html(*, store: Any | None = None, now: datetime | None = None) -> str:
    snapshot = load_grid_snapshot() or {}
    store = store or get_store()
    moment = now or utc_now()
    quality = QUALITY_SYNTHETIC if store.mode() == "synthetic" else "good"
    prc_sample = store.latest(ercot_prc_tag(), quality=quality)
    eea_sample = store.latest(ercot_eea_tag(), quality=quality)
    prc = snapshot.get("prc_mw")
    if prc is None and prc_sample is not None and prc_sample.value is not None:
        prc = float(prc_sample.value)
    eea = snapshot.get("eea_level")
    if eea is None and eea_sample is not None and eea_sample.value is not None:
        eea = eea_sample.value
    observed = snapshot.get("observed_at")
    if observed is None:
        times = [row.ts_utc for row in (prc_sample, eea_sample) if row is not None]
        observed = max(times) if times else None
    age_kind, age_word, as_of = (
        _grid_age(observed, now=moment) if observed is not None else ("badge-red", "unavailable", "")
    )
    if isinstance(prc, (int, float)):
        prc_detail = f"{float(prc):,.0f} MW"
        if as_of:
            prc_detail = f"{prc_detail} · {as_of}"
        if observed is None:
            prc_chip = _status_chip("PRC", "badge-amber", "stale", prc_detail)
        else:
            prc_chip = _status_chip("PRC", age_kind, age_word, prc_detail)
    else:
        prc_chip = _status_chip("PRC", "badge-red", "unavailable")
    try:
        level = int(eea) if eea is not None else None
    except (TypeError, ValueError):
        level = None
    title = str(snapshot.get("title") or snapshot.get("state_name") or "").strip()
    if level is None:
        condition = ""
    elif level <= 0:
        condition = "Normal"
    elif title and title not in {"Normal Conditions", "unavailable"}:
        condition = title
    else:
        condition = f"EEA {level}"
    if level is None:
        eea_chip = _status_chip("EEA", "badge-red", "unavailable")
    elif level >= 2:
        detail = as_of
        eea_chip = _status_chip("EEA", "badge-red", condition, detail)
    elif age_word == "stale":
        detail = f"{condition} · {as_of}" if as_of else condition
        eea_chip = _status_chip("EEA", age_kind, "stale", detail)
    elif level == 1:
        eea_chip = _status_chip("EEA", "badge-amber", condition, as_of)
    else:
        eea_chip = _status_chip("EEA", "badge-green", "live", f"{condition} · {as_of}" if as_of else condition)
    return prc_chip + eea_chip


def _desk_footer() -> None:
    st.markdown(f'<div class="desk-footer">{html.escape(DESK_FOOTER)}</div>', unsafe_allow_html=True)


@st.fragment(run_every=timedelta(seconds=60))
def _desk_fragment() -> None:
    _ensure_feeds()
    store = get_store()
    now = utc_now()
    if store.mode() == "synthetic":
        st.warning("SYNTHETIC — offline sample, not a measurement. Refresh live feeds to clear it.")

    by_source = {str(row.get("source")): row for row in evaluate_all(store=store, now=now)}
    feed_order = ("open-meteo", "ercot", "eia")
    chips = "".join(_feed_chip_html(by_source[source]) for source in feed_order if source in by_source)
    chips += _grid_pills_html(store=store, now=now)
    if "pjm" in by_source:
        chips += _feed_chip_html(by_source["pjm"])
    fetched = store.fetched_at()
    clock = _clock(now)
    pulled = _clock(fetched) if fetched else "not yet"
    st.markdown(
        '<div class="desk-bar"><div class="desk-bar-row">'
        f"{chips}"
        f'<span class="desk-bar-clock">{html.escape(clock)} · pulled {html.escape(pulled)}</span>'
        "</div></div>",
        unsafe_allow_html=True,
    )

    grouped: dict[str, list[Any]] = {}
    for spec in key_tags():
        grouped.setdefault(spec.source, []).append(spec)

    weather = grouped.get("open-meteo") or []
    if weather:
        _card_row([_spec_card_html(spec, store=store, now=now) for spec in weather], len(weather))

    hubs = grouped.get("ercot") or []
    if hubs:
        _card_row([_spec_card_html(spec, store=store, now=now) for spec in hubs], min(4, len(hubs)))

    _card_row(_gas_cards_html(store=store, now=now), 3)

    left, right = st.columns([1.15, 1], gap="small")
    with left:
        _lmp_threshold_chart(height=352)
    with right:
        _weather_radar_map(height=RADAR_MAP_HEIGHT_PX)
    _desk_footer()

    eia_specs = grouped.get("eia") or []
    if eia_specs:
        with st.expander("Henry Hub history (90 days)", expanded=False):
            _eia_history_chart(eia_specs[0])

    with st.expander("All public tags", expanded=False):
        rows = summarize(store=store, now=now).get("latest") or []
        if rows:
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        else:
            st.caption("No pull yet.")


def _render_query_chart(frame: pd.DataFrame, unit: str) -> None:
    """Chart tag samples in the desk timezone. A single point is not drawn on a zero-width axis."""
    if "chart_time" not in frame.columns or frame.empty:
        return
    if len(frame) == 1:
        return
    chart = px.line(frame, x="chart_time", y="value", color="tag", markers=True)
    span = frame["chart_time"].max() - frame["chart_time"].min()
    if pd.isna(span):
        tickformat = "%H:%M"
    elif span <= timedelta(hours=18):
        tickformat = "%H:%M"
    elif span <= timedelta(days=2):
        tickformat = "%b %d %H:%M"
    else:
        tickformat = "%b %d"
    chart.update_xaxes(tickformat=tickformat, nticks=6, title="", showgrid=False, ticks="outside")
    chart.update_yaxes(title=_shown_unit(unit) or "value", gridcolor="#e5e7eb", zeroline=False, ticks="outside")
    chart.update_layout(
        height=280,
        margin=dict(l=8, r=8, t=28, b=8),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", y=1.12),
        hovermode="x unified",
    )
    st.plotly_chart(chart, width="stretch", config={"displayModeBar": False})


def _render_query_result(result: dict[str, Any]) -> None:
    if not result.get("ok"):
        st.warning(str(result.get("error") or "source unavailable"))
        return
    calls = result.get("calls") or []
    note = (result.get("message") or "").strip()
    if not calls and not note:
        st.info("No tag query was run. Nothing to chart.")
    frames: list[dict[str, Any]] = []
    for call in calls:
        name = call.get("name")
        payload = call.get("result") or {}
        if name == "list_tags":
            tags = payload.get("tags") or []
            if tags:
                st.dataframe(pd.DataFrame(tags), width="stretch", hide_index=True)
            continue
        if name not in {"query_pi_tag", "latest_pi_tag"}:
            continue
        source_state = payload.get("source_state")
        if source_state is not None and not is_live(source_state):
            state_label = normalize_state(source_state).value
            st.warning(f"{payload.get('tag')}: source {state_label}")
            continue
        if payload.get("error") and not payload.get("points"):
            st.warning(f"{payload.get('tag')}: {payload.get('error')}")
            continue
        if payload.get("agg") not in (None, "raw") and payload.get("aggregate_value") is not None:
            st.metric(
                f"{payload.get('tag')} {payload.get('agg')}",
                _format_value(float(payload["aggregate_value"]), str(payload.get("unit") or "")),
            )
        if payload.get("message"):
            st.caption(str(payload["message"]))
        frames.extend(payload.get("points") or [])
    if frames:
        frame = pd.DataFrame(frames)
        stamp = pd.to_datetime(frame["ts_utc"], utc=True).dt.tz_convert(desk_timezone())
        frame["time"] = stamp.dt.strftime("%Y-%m-%d %H:%M %Z")
        show = [column for column in ("tag", "time", "value", "unit", "quality") if column in frame.columns]
        _render_query_chart(frame.assign(chart_time=stamp), str(frames[0].get("unit") or ""))
        with st.expander(f"Samples ({len(frame)})", expanded=False):
            st.dataframe(frame[show], width="stretch", hide_index=True)
    elif calls and not any(call.get("name") == "list_tags" for call in calls):
        st.info("No live tag samples in that range.")
    # The chart/table already come from the tag store. Skip the model's own recap unless confessing a down feed.
    if note and not frames:
        st.caption(note)


def _operator_name() -> str:
    return str(st.session_state.get("desk_operator") or "").strip() or "operator"


def _model_panel() -> None:
    status = _ollama_status()
    st.subheader("Desk query")
    if not status.get("ok"):
        st.caption(str(status.get("message") or "Local model unavailable. Pinned panels stay on this machine."))
    else:
        st.caption(
            f"Local model {ollama_model()} turns the question into tag reads. "
            "The chart is the tag store, not the model's own numbers. "
            "Synthetic samples are excluded."
        )
    question = st.text_input(
        "Question",
        placeholder="ERCOT Houston hub LMP for the last 6 hours",
        key="desk_question",
    )
    pin_name = st.text_input("Pin name", placeholder="Optional title for a pinned panel", key="desk_pin_name")
    ask_col, pin_col = st.columns([1, 1])
    with ask_col:
        asked = st.button("Ask", type="primary", key="desk_ask", width="stretch")
    with pin_col:
        pinned = st.button("Pin this query", key="desk_pin", width="stretch")
    if asked:
        if not status.get("ok"):
            st.warning("Local model unavailable.")
        else:
            with st.spinner("Querying tags"):
                st.session_state["desk_query"] = ask_desk(question)
    if pinned:
        from spire_reactor.desk.pinned_queries import add_pin

        try:
            pin = add_pin(operator=_operator_name(), name=pin_name, question=question)
            st.session_state["desk_pin_flash"] = f"Pinned “{pin['name']}” for {_operator_name()}."
        except ValueError as exc:
            st.session_state["desk_pin_flash"] = str(exc)
        st.rerun()
    flash = st.session_state.pop("desk_pin_flash", None)
    if flash:
        st.caption(str(flash))
    result = st.session_state.get("desk_query")
    if isinstance(result, dict):
        _render_query_result(result)


def _pinned_queries_panel() -> None:
    from spire_reactor.desk.pinned_queries import load_pins, remove_pin

    operator = _operator_name()
    pins = load_pins(operator=operator)
    st.subheader("Pinned queries")
    st.caption(f"Stored on this machine for operator “{operator}”.")
    if not pins:
        st.caption("No pinned queries yet.")
        return
    status = _ollama_status()
    for pin in pins:
        pin_id = str(pin["id"])
        with st.container(border=True):
            st.markdown(f"**{pin['name']}**")
            st.caption(pin["question"])
            run_col, unpin_col = st.columns([1, 1])
            with run_col:
                run = st.button("Run", key=f"pin_run_{pin_id}", width="stretch")
            with unpin_col:
                unpin = st.button("Unpin", key=f"pin_unpin_{pin_id}", width="stretch")
            if unpin:
                remove_pin(pin_id)
                st.session_state.pop(f"desk_query_pin_{pin_id}", None)
                st.rerun()
            if run:
                if not status.get("ok"):
                    st.warning("Local model unavailable.")
                else:
                    with st.spinner("Querying tags"):
                        st.session_state[f"desk_query_pin_{pin_id}"] = ask_desk(pin["question"])
            result = st.session_state.get(f"desk_query_pin_{pin_id}")
            if isinstance(result, dict):
                _render_query_result(result)


def _calculator() -> None:
    with st.expander("Local burn calculator — derived, not a measurement", expanded=False):
        st.caption(
            "Typed inputs only. The result is a local variance check, not an LMP or a meter. "
            "Temporal and Redis are optional; the check still runs on this machine."
        )
        heat_rate = st.number_input("Heat rate", min_value=0.0, value=7.5, step=0.1, format="%.2f")
        award_mw = st.number_input("Award MW", min_value=0.0, value=0.0, step=10.0)
        actual_burn = st.number_input("Actual burn (MMBtu)", min_value=0.0, value=0.0, step=10.0)
        hours = st.number_input("Hours", min_value=0.25, value=1.0, step=0.25)
        notes = st.text_input("Notes", value="")
        if st.button("Run local check"):
            try:
                from spire_reactor.main import trigger_ritual
            except Exception as exc:  # noqa: BLE001
                st.error(f"Calculator unavailable: {exc}")
                return
            result = trigger_ritual(
                "gas_burn_update",
                {
                    "plant_id": "DESK-LOCAL",
                    "heat_rate": float(heat_rate),
                    "award_mw": float(award_mw),
                    "actual_burn_mmbtu": float(actual_burn),
                    "hours": float(hours),
                    "notes": notes or "local calculator",
                },
            )
            if result.get("status") != "success":
                st.error(result.get("message") or "Check failed")
            else:
                st.write(
                    {
                        "scheduling_status": result.get("scheduling_status"),
                        "deviation_pct": result.get("deviation_pct"),
                        "estimated_burn_mmbtu": result.get("estimated_burn_mmbtu"),
                        "quality": "derived",
                    }
                )


def render_cockpit() -> None:
    """Public-tag desk. Works with no model, no Temporal, and no Docker."""
    _ensure_feeds()
    st.title("Real Time Desk")
    st.caption("Public feeds · times in CT.")
    with st.sidebar:
        st.markdown("### Desk")
        st.checkbox("Auto refresh (60s)", value=True, key="auto_refresh")
        st.text_input("Operator name", value="operator", key="desk_operator")
        if st.button("Refresh live feeds", width="stretch"):
            st.session_state["force_pull"] = True
            st.session_state.pop("ollama_probe", None)
            st.rerun()
        render_integration_status_strip()

    _desk_fragment()
    _model_panel()
    _pinned_queries_panel()
    _calculator()
