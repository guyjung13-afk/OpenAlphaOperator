"""
OpenAlphaOperator dashboard entrypoint.

Flow:
  1. Setup stage — connect real-time integrations that need logins
  2. Real Time Desk — operator view on public feeds

Run from repo root:
  streamlit run dashboard/app.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

# Repo root on path when launched as `streamlit run dashboard/app.py`
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Host Streamlit parity with Docker: load .env so EIA_API_KEY / REDIS_URL work
# without requiring secrets.toml (Docker injects env; interactive desk also uses Setup).
try:
    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env")
except Exception:  # noqa: BLE001 — dotenv optional if env already set
    pass

st.set_page_config(
    page_title="Real Time Desk",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Light, high-contrast operator desk — white ground, black type.
# Prefer native Streamlit headings (h1/h2/h3) for titles so they always render;
# custom HTML classes are unreliable across Streamlit versions.
st.markdown(
    """
<style>
    html, body, [data-testid="stAppViewContainer"], .main, .stApp {
        background-color: #ffffff !important;
        color: #0a0a0a !important;
    }
    /* Hide the fixed Streamlit header so the title is not clipped. */
    header[data-testid="stHeader"] { display: none !important; }
    [data-testid="stHeader"] { display: none !important; }
    section[data-testid="stSidebar"] {
        background-color: #f8fafc !important;
        border-right: 1px solid #d1d5db;
    }
    section[data-testid="stSidebar"],
    section[data-testid="stSidebar"] p,
    section[data-testid="stSidebar"] label,
    section[data-testid="stSidebar"] span {
        color: #0a0a0a !important;
    }

    .block-container {
        padding-top: 1.15rem !important;
        padding-bottom: 1.25rem !important;
        padding-left: 1.5rem !important;
        padding-right: 1.5rem !important;
        max-width: 100% !important;
        background: #ffffff !important;
    }
    div[data-testid="stVerticalBlock"] { gap: 0.75rem !important; }
    div[data-testid="stHorizontalBlock"] { gap: 0.75rem !important; align-items: stretch !important; }

    /* Metrics — light tiles, black type */
    div[data-testid="stMetric"] {
        background-color: #ffffff;
        border: 1px solid #d1d5db;
        border-radius: 4px;
        padding: 10px 12px;
    }
    div[data-testid="stMetric"] label {
        font-size: 0.75rem !important;
        color: #1f2937 !important;
        font-weight: 700 !important;
    }
    div[data-testid="stMetricValue"] {
        font-size: 1.25rem !important;
        font-weight: 700 !important;
        color: #0a0a0a !important;
    }
    div[data-testid="stMetricDelta"] { font-size: 0.75rem !important; }

    .stTextInput, .stNumberInput, .stSelectbox, .stTextArea { margin-bottom: 0.15rem !important; }
    div[data-testid="stExpander"] {
        border: 1px solid #d1d5db;
        border-radius: 4px;
        background: #ffffff;
        margin-top: 0.2rem;
        margin-bottom: 0.2rem;
    }

    /* Captions stay dark enough to read on white */
    [data-testid="stCaptionContainer"],
    [data-testid="stCaptionContainer"] p {
        color: #111827 !important;
        font-size: 0.84rem !important;
    }

    section[data-testid="stSidebar"] .block-container {
        padding-top: 0.65rem !important;
        padding-bottom: 0.65rem !important;
        padding-left: 0.75rem !important;
        padding-right: 0.75rem !important;
    }
    section[data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap: 0.4rem !important; }

    /* Page title — Real Time Desk (native st.title → h1) */
    h1, [data-testid="stMarkdownContainer"] h1 {
        font-size: 1.55rem !important;
        font-weight: 800 !important;
        color: #0a0a0a !important;
        letter-spacing: -0.02em !important;
        line-height: 1.2 !important;
        margin: 0 0 0.15rem 0 !important;
        padding: 0.15rem 0 0 0 !important;
        overflow: visible !important;
    }
    /* Section titles (st.subheader / ###) */
    h2, h3,
    [data-testid="stMarkdownContainer"] h2,
    [data-testid="stMarkdownContainer"] h3 {
        font-size: 0.95rem !important;
        margin: 0.7rem 0 0.3rem 0 !important;
        color: #0a0a0a !important;
        font-weight: 800 !important;
    }
    div.block-container {
        padding-top: 1.15rem !important;
        padding-bottom: 0.8rem !important;
        max-width: 100% !important;
    }
    .desk-footer {
        margin: 0.55rem 0 0.45rem 0;
        padding: 8px 2px 0 2px;
        font-size: 0.78rem;
        font-weight: 600;
        color: #4b5563;
        letter-spacing: 0.01em;
        border-top: 1px solid #e5e7eb;
    }
    .desk-row {
        display: grid;
        gap: 12px;
        margin: 0;
        align-items: stretch;
        /* One track size for every row. A 3-card row must not stretch wider than a 4-card row. */
        grid-template-columns: repeat(4, minmax(0, 1fr));
    }
    @media (max-width: 900px) {
        .desk-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .desk-card {
        background: #ffffff;
        border: 1px solid #d1d5db;
        border-radius: 4px;
        padding: 12px 14px 10px 14px;
        min-height: 132px;
        height: 100%;
        display: flex;
        flex-direction: column;
        gap: 4px;
        overflow: visible;
        box-sizing: border-box;
    }
    .desk-card-title {
        font-size: 0.78rem;
        font-weight: 800;
        letter-spacing: 0.04em;
        text-transform: uppercase;
        color: #0a0a0a;
        white-space: normal;
        line-height: 1.25;
    }
    .desk-card-sub {
        font-size: 0.84rem;
        font-weight: 600;
        color: #1f2937;
        white-space: normal;
        overflow: visible;
        line-height: 1.35;
        min-height: 0;
    }
    .desk-card-value {
        font-size: 1.55rem;
        font-weight: 800;
        font-variant-numeric: tabular-nums;
        color: #0a0a0a;
        line-height: 1.15;
        white-space: normal;
        margin: 4px 0 2px 0;
        letter-spacing: -0.02em;
    }
    .desk-card-meta {
        font-size: 0.84rem;
        font-weight: 600;
        color: #111827;
        white-space: normal;
        overflow: visible;
        margin-top: auto;
        line-height: 1.35;
    }
    .panel-title {
        font-size: 0.95rem;
        font-weight: 800;
        color: #0a0a0a;
        line-height: 1.2;
        min-height: 1.7rem;
        display: flex;
        align-items: center;
        margin: 0;
    }
    .panel-note {
        font-size: 0.84rem;
        font-weight: 600;
        color: #111827;
        line-height: 1.35;
        margin: 6px 0 0 0;
    }
    .radar-status {
        font-size: 0.84rem;
        font-weight: 600;
        color: #111827;
        line-height: 1.35;
        margin: 6px 0 0 0;
    }
    .radar-status.is-amber {
        background: #fef3c7;
        color: #78350f;
        border: 1px solid #fcd34d;
        border-radius: 4px;
        padding: 4px 8px;
    }
    .radar-status.is-bad {
        background: #fee2e2;
        color: #7f1d1d;
        border: 1px solid #fca5a5;
        border-radius: 4px;
        padding: 4px 8px;
    }
    .radar-legend {
        display: flex;
        align-items: center;
        gap: 8px;
        margin: 6px 0 0 0;
        font-size: 0.78rem;
        font-weight: 700;
        color: #111827;
    }
    .radar-legend-bar {
        flex: 1 1 auto;
        max-width: 168px;
        height: 8px;
        border-radius: 2px;
        background: linear-gradient(90deg, #38bdf8 0%, #4ade80 28%, #facc15 52%, #fb923c 74%, #e11d48 100%);
        border: 1px solid #d1d5db;
    }
    [data-testid="stPlotlyChart"] { margin: 0 !important; }
    [data-testid="stCheckbox"] { margin: 0 !important; padding: 0 !important; min-height: 0 !important; }
    [data-testid="stCheckbox"] label p { font-size: 0.84rem !important; color: #111827 !important; }
    section[data-testid="stSidebar"] h1,
    section[data-testid="stSidebar"] h2,
    section[data-testid="stSidebar"] h3 {
        font-weight: 800 !important;
        color: #0a0a0a !important;
    }

    /* Status strip */
    .desk-bar {
        display: flex; flex-direction: column; gap: 6px;
        background: #f8fafc; border: 1px solid #d1d5db; border-radius: 4px;
        padding: 8px 12px; margin: 0;
        font-size: 0.84rem; color: #0a0a0a;
    }
    .desk-bar-row {
        display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
        min-width: 0;
    }
    .desk-bar-clock {
        margin-left: auto;
        font-size: 0.84rem;
        font-weight: 600;
        color: #111827;
        white-space: nowrap;
    }
    .desk-bar .muted { color: #1f2937; font-weight: 600; }
    .desk-bar strong { color: #0a0a0a; font-weight: 800; }

    .desk-badge {
        display: inline-flex; font-size: 0.78rem; font-weight: 700; letter-spacing: 0;
        padding: 4px 8px; border-radius: 3px; text-transform: none;
        border: 1px solid transparent; white-space: normal;
        line-height: 1.3;
    }
    .desk-chip {
        display: inline-flex; align-items: baseline; gap: 0.3rem;
    }
    .desk-chip .chip-name { font-weight: 800; }
    .desk-chip .chip-asof {
        font-weight: 600; letter-spacing: 0; opacity: 0.88;
    }
    .grid-pill { margin-left: 0; }
    /* !important so badge colors beat any global span rules */
    .desk-badge.badge-lake { background: #dcfce7 !important; color: #14532d !important; border-color: #86efac !important; }
    .desk-badge.badge-ritual { background: #dbeafe !important; color: #1e3a8a !important; border-color: #93c5fd !important; }
    .desk-badge.badge-demo { background: #f3f4f6 !important; color: #111827 !important; border-color: #d1d5db !important; }
    .desk-badge.badge-green { background: #dcfce7 !important; color: #14532d !important; border-color: #86efac !important; }
    .desk-badge.badge-amber { background: #fef3c7 !important; color: #78350f !important; border-color: #fcd34d !important; }
    .desk-badge.badge-red,
    .desk-badge.badge-stale { background: #fee2e2 !important; color: #7f1d1d !important; border-color: #fca5a5 !important; }
    .desk-badge.badge-muted {
        background: #f3f4f6 !important; color: #374151 !important; border-color: #d1d5db !important;
    }
    .feed-list { display: flex; flex-direction: column; gap: 0.2rem; margin: 0.1rem 0 0.25rem 0; }
    .feed-row {
        display: flex; align-items: baseline; gap: 0.4rem;
        font-size: 0.78rem; line-height: 1.3;
        color: #0a0a0a;
    }
    .feed-row .feed-label { font-weight: 700; min-width: 4.6rem; white-space: nowrap; }
    .feed-row .feed-state { color: #374151; font-weight: 600; white-space: nowrap; }
    .feed-row.feed-ok .feed-dot { color: #15803d; }
    .feed-row.feed-synth .feed-dot { color: #b45309; }
    .feed-row.feed-muted .feed-dot { color: #9ca3af; }
    .feed-row.feed-bad .feed-dot { color: #b91c1c; }
    .desk-bar .muted { color: #1f2937 !important; font-weight: 600; }
    .desk-bar strong { color: #0a0a0a !important; font-weight: 800; }

    .truth-tile {
        background: #ffffff; border: 1px solid #d1d5db; border-left-width: 4px;
        border-radius: 4px; padding: 12px 12px; min-height: 100px; height: 100%;
        margin-bottom: 0.25rem;
    }
    .truth-tile .t-label {
        font-size: 0.72rem; color: #0a0a0a; text-transform: uppercase;
        letter-spacing: 0.03em; font-weight: 800;
    }
    .truth-tile .t-value {
        font-size: 0.98rem; font-weight: 700; color: #0a0a0a; margin: 6px 0 4px 0;
        line-height: 1.3;
    }
    .truth-tile .t-sub { font-size: 0.75rem; color: #374151; line-height: 1.35; font-weight: 500; }

    hr { margin: 0.65rem 0 !important; border-color: #d1d5db !important; }

    [data-testid="stDataFrame"] { border: 1px solid #d1d5db; margin-top: 0.35rem; }

    /* Work-row breathing room */
    div[data-testid="column"] > div { padding-bottom: 0.15rem; }
</style>
""",
    unsafe_allow_html=True,
)

from dashboard.cockpit import render_cockpit  # noqa: E402
from dashboard.setup_stage import render_setup_stage, should_show_setup  # noqa: E402

if should_show_setup():
    render_setup_stage()
else:
    render_cockpit()
