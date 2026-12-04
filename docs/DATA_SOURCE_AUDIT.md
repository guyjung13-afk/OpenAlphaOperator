# Data source audit

Read-only scan of `main` at `152b9cc` (2026-11-10). Nothing in this pass was deleted or rewritten. The desk demo is limited to public feeds and public connectors.

## Result

No Snowflake warehouse, account, schema, or query is wired in this repository. No Alpha Generation schema, table, or field name is present. `spire_reactor/tags/schema.py` is the only tag map, and its names are public settlement points, a public EIA series id, and a site label for `DEMO_LAT` / `DEMO_LON`.

An earlier commit already on `main`, `fc100c1` (`dashboard: rename PCI to Scheduling and drop the private plant label`), removed the private plant label. This audit did not reopen that history to restore it.

## Public feeds the desk stores

| Source | Code | Auth | What lands in the store |
| --- | --- | --- | --- |
| Open-Meteo | `spire_reactor/ingest/public_feeds.py` | None | `WX.{SITE}.TEMP_C`, `WIND_KMH`, `RH_PCT` |
| RainViewer, then IEM NEXRAD | `fetch_radar_overlay` | None | Map tiles only. Not a tag |
| EIA Open Data v2 | `fetch_eia_natural_gas_price` | Optional free key `EIA_API_KEY` | `EIA.NG.RNGWHHD` by default (Henry Hub daily spot) |
| ERCOT public dashboard JSON, then MIS report 12301 | `spire_reactor/ingest/ercot_lmp.py` | None | Hub and load-zone LMPs only. Resource-node rows are skipped |
| ERCOT daily PRC dashboard | `spire_reactor/ingest/ercot_grid.py` | None | `ERCOT.GRID.PRC_MW`, `ERCOT.GRID.EEA_LEVEL` |
| PJM Data Miner 2 `rt_unverified_fivemin_lmps` | `spire_reactor/ingest/pjm_lmp.py` | Optional free subscription key `PJM_API_KEY` | Four public trading hubs. No key leaves the source empty |

A missing key or a failed pull stores nothing and the desk shows `source unavailable`. The synthetic button is a labeled offline sample and is not a stand-in for a failed live feed.

## Not a public market or weather feed

These are in the repo. They are not Snowflake and they are not Alpha Generation. They are also not public desk tags. Leave them out of the public-data demo unless the operator turns them on.

| Item | Where | Why it is called out |
| --- | --- | --- |
| xAI chat API | `XAI_API_KEY`, `spire_reactor/activities/fusion.py` | Optional commercial model call for fusion text. Rule-based text is used when the key is empty. It does not supply prices or weather |
| Temporal Cloud | `TEMPORAL_HOST`, `TEMPORAL_API_KEY` | Optional workflow host. Local Temporal is the desk-free default. Cloud is a paid control plane, not a data schema |
| Webhook URL | `WEBHOOK_URL` | Operator-chosen POST target. The URL is not a feed, and a private URL would be non-public by configuration |
| Redis | `REDIS_URL` | Local cache and ritual bus. No market schema |
| Ollama | `OLLAMA_HOST` | Local model that reads tags already in the store. The panel hides when it is down |
| Implied heat rate and Houston–North spread | `spire_reactor/tags/derived.py` | Display math on public EIA and ERCOT samples plus `DEMO_HEAT_RATE`. Not a metered private plant series |
| `latest_pi_tag` / `query_pi_tag` | `spire_reactor/tags/store.py` | Names left from a PI-style tool shape. Both functions read this process's public tag store only |

## Schemas checked

- `spire_reactor/tags/schema.py` — `WX.*`, `EIA.NG.*`, `ERCOT.*.LMP`, `ERCOT.GRID.*`, `PJM.*.LMP`
- `docs/PUBLIC_TAGS.md` — the same map
- `.env.example` and `.streamlit/secrets.toml.example` — keys listed above, no warehouse account
- `spire_reactor/config/integrations.py` — Open-Meteo, EIA, ERCOT, PJM, Ollama, Redis, Temporal, webhooks, xAI
- Ingest URLs — `api.open-meteo.com`, `api.rainviewer.com`, `mesonet.agron.iastate.edu`, `api.eia.gov`, `www.ercot.com`, `api.pjm.com`

No `snowflake` import, `st.connection`, or Alpha Generation module exists under the application tree.
