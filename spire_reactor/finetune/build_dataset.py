"""Fetch the desk's public feeds and write train/eval JSONL.

Sources, and only these sources: Open-Meteo, EIA, ERCOT, PJM, RainViewer.
A missing key or a failed call becomes ``source unavailable``. No stand-in
numbers, and no other data stores.
"""

from __future__ import annotations

import argparse
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from spire_reactor.finetune.examples import (
    HOLDOUT,
    SOURCE_EIA,
    SOURCE_ERCOT,
    SOURCE_OPEN_METEO,
    SOURCE_PJM,
    SOURCE_RAINVIEWER,
    build_examples,
    keep_example,
    split_examples,
    write_dataset,
)
from spire_reactor.tags.schema import weather_site

_FEEDS = (
    SOURCE_OPEN_METEO,
    SOURCE_EIA,
    SOURCE_ERCOT,
    SOURCE_PJM,
    SOURCE_RAINVIEWER,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build CPU fine-tune examples from public desk feeds.")
    parser.add_argument("--out", default="data/finetune", help="Directory for train.jsonl, eval.jsonl, manifest.json")
    parser.add_argument("--holdout", type=float, default=HOLDOUT, help="Fraction of example ids held out for eval")
    parser.add_argument(
        "--radar-width",
        type=float,
        default=None,
        help="Live desk map width in pixels. Omit it and RainViewer precipitation stays unknown.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 0.0 < args.holdout < 0.5:
        print("holdout must be between 0 and 0.5")
        return 1
    snapshot = fetch_public_snapshot(map_width_px=args.radar_width)
    site = str(snapshot.get("site") or weather_site())
    raw = build_examples(snapshot, site=site)
    secrets = _live_secrets()
    examples = [example for example in raw if keep_example(example, secrets)]
    dropped = len(raw) - len(examples)
    train, held = split_examples(examples, holdout=args.holdout)
    manifest = _manifest(snapshot, train, held, dropped, args.holdout)
    out_dir = Path(args.out)
    write_dataset(out_dir, train, held, manifest)
    print(f"site: {site}")
    for feed in _FEEDS:
        state = manifest["feeds"][feed]
        print(f"{feed}: {'ok' if state['ok'] else 'source unavailable'}  examples {state['examples']}")
    if dropped:
        print(f"dropped {dropped} examples that contained a secret or a blocked source")
    print(f"train {len(train)}  eval {len(held)}")
    print(f"wrote {out_dir / 'train.jsonl'}")
    print(f"wrote {out_dir / 'eval.jsonl'}")
    return 0


def fetch_public_snapshot(map_width_px: float | None = None) -> dict[str, Any]:
    """Call the five public fetchers. One failure does not blank the others.

    ``map_width_px`` is the live desk map width. Precipitation is sampled only
    at that width. None leaves ``precip_in_view`` unknown instead of guessing.
    """
    from spire_reactor.ingest.ercot_grid import fetch_ercot_grid
    from spire_reactor.ingest.ercot_lmp import fetch_ercot_lmp
    from spire_reactor.ingest.pjm_lmp import fetch_pjm_lmp
    from spire_reactor.ingest.public_feeds import (
        fetch_eia_natural_gas_price,
        fetch_open_meteo,
        fetch_radar_overlay,
    )

    weather = _call(fetch_open_meteo, SOURCE_OPEN_METEO)
    eia = _call(fetch_eia_natural_gas_price, SOURCE_EIA)
    ercot_lmp = _call(fetch_ercot_lmp, SOURCE_ERCOT)
    ercot_grid = _call(fetch_ercot_grid, SOURCE_ERCOT)
    pjm = _call(fetch_pjm_lmp, SOURCE_PJM)
    radar = _call(lambda: fetch_radar_overlay(map_width_px=map_width_px), SOURCE_RAINVIEWER)
    if radar.get("source") != SOURCE_RAINVIEWER:
        radar = {"ok": False, "source": SOURCE_RAINVIEWER, "state": "unavailable"}
    return {
        "site": weather_site(),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "weather": weather,
        "eia": eia,
        "ercot_lmp": ercot_lmp,
        "ercot_grid": ercot_grid,
        "pjm": pjm,
        "radar": radar,
    }


def _call(fn: Any, source: str) -> dict[str, Any]:
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 — one feed must not stop the build
        return {"ok": False, "source": source, "state": "unavailable", "error": type(exc).__name__}
    if not isinstance(result, dict):
        return {"ok": False, "source": source, "state": "unavailable"}
    return result


def _live_secrets() -> list[str]:
    found: list[str] = []
    for name in ("EIA_API_KEY", "PJM_API_KEY"):
        value = os.getenv(name, "").strip()
        if len(value) >= 8:
            found.append(value)
    try:
        from spire_reactor.config.integrations import get_credential, get_eia_api_key

        for value in (get_eia_api_key(), get_credential("pjm", "api_key")):
            text = str(value or "").strip()
            if len(text) >= 8 and text not in found:
                found.append(text)
    except Exception:  # noqa: BLE001 — env keys are enough when config cannot load
        pass
    return found


def _manifest(
    snapshot: dict[str, Any],
    train: list[Any],
    held: list[Any],
    dropped: int,
    holdout: float,
) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    for example in [*train, *held]:
        counts[example.source] += 1
    feed_ok = {
        SOURCE_OPEN_METEO: bool((snapshot.get("weather") or {}).get("ok")),
        SOURCE_EIA: bool((snapshot.get("eia") or {}).get("ok")),
        SOURCE_ERCOT: bool((snapshot.get("ercot_lmp") or {}).get("ok") or (snapshot.get("ercot_grid") or {}).get("ok")),
        SOURCE_PJM: bool((snapshot.get("pjm") or {}).get("ok")),
        SOURCE_RAINVIEWER: bool((snapshot.get("radar") or {}).get("ok")),
    }
    return {
        "built_at": snapshot.get("fetched_at"),
        "holdout": holdout,
        "train": len(train),
        "eval": len(held),
        "dropped": dropped,
        "feeds": {
            feed: {"ok": feed_ok[feed], "examples": counts.get(feed, 0)}
            for feed in _FEEDS
        },
        "public_feeds_only": list(_FEEDS),
    }


if __name__ == "__main__":
    raise SystemExit(main())
