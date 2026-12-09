# Public tags

The Real Time Desk reads public feeds into one naming scheme. The map lives in
`spire_reactor/tags/schema.py`. Nothing here is a private PI catalog, a plant
list, or a warehouse extract.

## Name

```
{FAMILY}.{ENTITY}.{VARIABLE}
```

Segments are uppercase. Spaces and punctuation become `_`.

| Pattern | Example | Unit | What it is |
| --- | --- | --- | --- |
| `WX.{SITE}.{VAR}` | `WX.HOUSTON.TEMP_C` | `degC` | Open-Meteo temperature at the site label |
| `WX.{SITE}.{VAR}` | `WX.HOUSTON.WIND_KMH` | `km/h` | Open-Meteo wind |
| `WX.{SITE}.{VAR}` | `WX.HOUSTON.RH_PCT` | `%` | Open-Meteo relative humidity |
| `EIA.{SERIES}.{ID}` | `EIA.NG.RNGWHHD` | `USD/MMBtu` | EIA series `RNGWHHD` (Henry Hub daily spot) |
| `{ISO}.{NODE}.LMP` | `ERCOT.HB_HOUSTON.LMP` | `USD/MWh` | ERCOT hub or load-zone settlement point price |
| `{ISO}.{NODE}.LMP` | `PJM.WESTERN_HUB.LMP` | `USD/MWh` | PJM trading-hub LMP |

`WX_SITE` (default `HOUSTON`) is only a label for `DEMO_LAT` / `DEMO_LON`.
ERCOT names are the public hubs and load zones (`HB_HOUSTON`, `LZ_HOUSTON`, …).
PJM names are the public trading hubs (`WESTERN HUB`, `EASTERN HUB`,
`AEP-DAYTON HUB`, `DOMINION HUB`). Resource-node and bus-level names are not
stored.

## Time

- Samples are stored in UTC (`2026-11-13T23:30:00+00:00`).
- The desk displays that instant in `DESK_TIMEZONE` (default `America/Chicago`).
- EIA daily points use the series period date. The stored instant is
  `00:00:00Z` on that date, and the desk shows the date, not a shifted clock time.
- ERCOT dashboard timestamps are the interval ending, converted to UTC.
- On the daylight-saving fall-back morning, ERCOT repeats an hour. The two copies stay different UTC instants. A clock in that hour shows CDT or CST, not one shared CT label.
- Feed state is one of `ok`, `stale`, `retained`, `unavailable`, `not connected`, `synthetic`, from `resolve_feed_state` in `spire_reactor/tags/staleness.py`. Chips, derived cards, the health file, and the desk query read that function.
- `ok` means the last pull succeeded and the newest sample is still inside the live window. A sample older than that window is `stale` (a Dec 1 EIA print on a later desk day is stale). A failed refresh that still holds a sample inside the live window is `retained`. `unavailable` means this source has never stored a good sample. `not connected` means the pull reported no key. `synthetic` is the offline button.
- A feed that is not `ok` does not contribute a number to a derived card or a desk query. The heat-rate and Houston–North cards show a dash and name the input with its state.

## Quality

| Quality | Meaning |
| --- | --- |
| `good` | Value returned by the public feed |
| `unavailable` | This source has never stored a good sample. Value is null |
| `synthetic` | Offline sample from the Synthetic button. Labeled in the UI and excluded from model queries |

## Query tools

`latest_pi_tag(tag)` returns the newest stored sample at or before now when that feed is `ok`. Otherwise it names the feed state and returns no number.
`query_pi_tag(tag, start, end, agg)` reads a range. `list_tags(filter)` lists names.
`agg` is `raw`, `avg`, `min`, `max`, or `last`. `start` / `end` are UTC
ISO-8601, `now`, `-1h`, or `last 1 hour`. Naive timestamps are UTC.

A missing window, a zero-width window (`start` and `end` both `now`), or an
empty window shorter than 30 minutes is answered with that latest sample when
the feed is `ok`. Future timestamps are clamped to now. A wider range that
contains no samples stays empty. A feed that is not `ok` returns no number,
including no number taken from a different tag. The number always comes from
the store.
