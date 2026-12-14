# OpenAlphaOperator

**Real Time Desk** — a Streamlit operator demo that runs on public data only.

The desk shows public tags (weather, optional EIA, ERCOT and PJM LMPs) and can ask a local Ollama model to query them. A local burn check is optional. Temporal, Redis, and Docker are not required to run the desk.

## Layout

```
OpenAlphaOperator/
├── docker-compose.yml      # redis + dashboard (default); spire-reactor via --profile full
├── Dockerfile              # multi-stage, non-root; default CMD = Streamlit
├── requirements.txt
├── requirements-dev.txt    # pytest + ruff (CI / local)
├── requirements-finetune.txt  # CPU LoRA extras (not CI, not the desk)
├── pyproject.toml          # pytest / ruff / coverage config
├── .env.example            # copy → .env (never commit secrets)
├── .streamlit/
│   └── secrets.toml.example  # or use Dashboard Setup stage
├── .github/workflows/
│   ├── ci.yml              # lint + unit tests on push/PR
│   └── deploy.yml          # optional compose deploy (tags / manual)
├── dashboard/
│   ├── app.py              # entry: Setup gate → Cockpit
│   ├── setup_stage.py      # connect optional public-feed logins
│   └── cockpit.py          # Real Time Desk
├── spire_reactor/
│   ├── main.py             # FastAPI + ritual engine (api | worker | trigger | ingest)
│   ├── config/
│   │   ├── integrations.py # catalog + secrets/env loader
│   │   └── connectors.py   # connection tests (Open-Meteo, EIA, Redis, …)
│   ├── ingest/             # public feeds
│   ├── finetune/           # public-feed dataset, CPU LoRA, eval
│   ├── temporal/           # client, settings, worker
│   ├── workflows/          # Scheduling_ETRM_Operator_Update
│   └── activities/         # compute_and_land + fuse_scheduling_etrm
└── tests/                  # unit tests (no live Temporal)
```

## Public data

Tag names, units, and timestamps are documented in [docs/PUBLIC_TAGS.md](docs/PUBLIC_TAGS.md). The map is `spire_reactor/tags/schema.py`.

The layers, contracts, and the v1 build plan are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Source | Login | What it supplies |
|--------|--------|------------------|
| **Open-Meteo** | No | `WX.{SITE}.*` temperature, wind, humidity |
| **EIA Open Data** | Optional free API key | `EIA.NG.RNGWHHD` Henry Hub daily spot. No key → empty |
| **ERCOT** | No | `ERCOT.{HUB or LZ}.LMP` public settlement point prices |
| **PJM Data Miner 2** | Optional free subscription key | `PJM.{HUB}.LMP` five-minute hub LMPs. No key → empty |
| **Synthetic sample** | No | Offline button only. Labeled synthetic. Not used when a live feed fails |

A failed or missing source is `source unavailable` and has no number. FERC eLibrary is not wired.

## Demo walkthrough

Public data only. No Snowflake account and no Alpha Generation schema. Empty keys are the demo. The first screen still opens.

1. From this folder, create a local virtualenv and install the desk. Do not install packages into the system Python.

   ```bash
   python -m venv .venv
   ```

   Windows:

   ```bash
   .venv\Scripts\activate
   pip install -r requirements.txt
   streamlit run dashboard/app.py
   ```

   macOS or Linux: `source .venv/bin/activate`, then the same `pip` and `streamlit` lines.

2. Open http://localhost:8501. If Setup appears, choose **Demo only**. That path needs no EIA key, no PJM key, and no Redis.

3. On the Real Time Desk, confirm the public cards. Open-Meteo weather and ERCOT hub prices fill in when those hosts answer. EIA and PJM stay `source unavailable` until you add a free key. They must not show a made-up number.

4. The radar checkbox draws public RainViewer tiles (IEM NEXRAD only if RainViewer is down). The status line describes that same map frame.

5. Leave the query panel alone when Ollama is not running. The desk hides it. Do not point the demo at a warehouse.

6. Connector tests stay offline. They use fake HTTP responses:

   ```bash
   pip install -r requirements-dev.txt
   pytest tests/test_public_connectors.py
   ```

## Run on a single box

Unprivileged user, no sudo, no Docker, no Temporal. From the repo root:

```bash
chmod +x scripts/run_dashboard.sh
./scripts/run_dashboard.sh
```

The script creates `.venv` on first run, installs `requirements.txt`, and listens on `0.0.0.0:8501`. If `python3 -m venv` has no `ensurepip`, it bootstraps pip itself (still no sudo). Open `http://<this-host>:8501`.

Optional user service (edit the paths if the clone is not `~/OpenAlphaOperator`):

```bash
mkdir -p ~/.config/systemd/user
cp deploy/openalpha-desk.user.service ~/.config/systemd/user/openalpha-desk.service
systemctl --user daemon-reload
systemctl --user enable --now openalpha-desk.service
```

### Environment

Copy `.env.example` to `.env` if you want keys. Empty values are fine. The run script loads `.env` when it is present.

| Variable | Default | Role |
|----------|---------|------|
| `DESK_BIND` | `0.0.0.0` | Listen address |
| `DESK_PORT` | `8501` | Listen port |
| `DESK_TIMEZONE` | `America/Chicago` | Local clock on the desk. Samples stay UTC |
| `SETUP_COMPLETE` | `true` in the run script | Skip the setup gate |
| `DEMO_LAT` / `DEMO_LON` | `29.76` / `-95.37` | Open-Meteo coordinates |
| `WX_SITE` | `HOUSTON` | Site segment in `WX.{SITE}.*` |
| `OPEN_METEO_URL` | `https://api.open-meteo.com/v1/forecast` | Primary weather host |
| `OPEN_METEO_FALLBACK_URLS` | (empty) | Extra Open-Meteo hosts, comma-separated. Built-in fallbacks are already tried |
| `EIA_API_KEY` | empty | EIA. Absent → source unavailable |
| `EIA_SERIES_ROUTE` | `natural-gas/pri/sum/data` | EIA v2 route |
| `EIA_SERIES_ID` | `RNGWHHD` | Series id (Henry Hub daily spot) |
| `ERCOT_PRICES_URL` | public dashboard JSON | Primary ERCOT prices |
| `ERCOT_REPORT_TYPE_ID` | `12301` | MIS report used if the dashboard JSON fails |
| `PJM_API_KEY` | empty | Data Miner 2 subscription key. Absent → source unavailable |
| `PJM_API_URL` | `rt_unverified_fivemin_lmps` | PJM feed URL |
| `OLLAMA_HOST` | `http://127.0.0.1:11434` | Local Ollama. Unreachable → query panel hidden |
| `OLLAMA_MODEL` | `qwen3.5:9b` | Model name |

`TEMPORAL_HOST` is only for the optional durable ritual worker. The desk does not start Temporal.

## Tests & CI

```bash
pip install -r requirements-dev.txt
pytest                 # unit suite
ruff check spire_reactor dashboard tests
```

GitHub Actions **CI** runs ruff + pytest on every push/PR to `main`. Deploy is separate (`workflow_dispatch` or version tags).

## Quick start (local dashboard)

```bash
# from repo root
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS/Linux
# source .venv/bin/activate

pip install -r requirements.txt
streamlit run dashboard/app.py
```

Open **http://localhost:8501**

### Setup stage (first run)

On first launch the dashboard opens **Setup — Connect real-time integrations**:

| Stream | Login? | Notes |
|--------|--------|--------|
| **Open-Meteo** | No | Weather prefill |
| **EIA Open Data** | Optional API key | Free: https://www.eia.gov/opendata/ |
| **Redis** | Usually no (local) | URL; password in URL if needed |
| **Temporal** | Optional host (+ Cloud API key) | Durable `Scheduling_ETRM_Operator_Update` |
| **Webhooks / xAI** | Optional | Fusion notify + optional AI text |

- **Demo only** — continue with zero logins (synthetic + Open-Meteo).
- **Live integrations** — enter optional EIA / Redis / Temporal, **Test connection**, **Save credentials**.
- Saves to **`.streamlit/secrets.toml`** (gitignored). Docker uses **`.env`** with the same key names.
- From the cockpit sidebar, use **Open Setup** to reconfigure anytime.

```bash
# optional manual secrets template
copy .streamlit\secrets.toml.example .streamlit\secrets.toml   # Windows
# cp .streamlit/secrets.toml.example .streamlit/secrets.toml   # macOS/Linux
```

## Quick start (reactor API + Redis)

```bash
cp .env.example .env   # EIA_API_KEY is optional

# host-side API (optional; Compose default image runs Streamlit)
python -m spire_reactor.main --mode api
# → http://localhost:8000/health
# → http://localhost:8000/docs

# one-shot ritual (no server)
python -m spire_reactor.main --mode trigger --ritual gas_burn_update --payload "{\"heat_rate\":7.5,\"award_mw\":500,\"actual_burn_mmbtu\":3750}"

# Redis worker (needs Redis up)
# python -m spire_reactor.main --mode worker

# Temporal worker (needs TEMPORAL_HOST — local dev server or Cloud)
# temporal server start-dev   # separate terminal, host localhost:7233
# python -m spire_reactor.main --mode temporal

# Public feeds (Open-Meteo; optional EIA_API_KEY) → gas burn ritual
python -m spire_reactor.main --mode ingest
python -m spire_reactor.main --mode ingest --synthetic   # offline / CI
python -m spire_reactor.main --mode ingest --no-ritual   # snapshot only

# or Docker stack (redis + dashboard by default)
docker compose up -d --build
# include Redis worker (spire-reactor):
docker compose --profile full up -d --build
# include Temporal worker (requires TEMPORAL_HOST in .env):
docker compose --profile temporal up -d --build
```

### Ritual example

```bash
curl -s -X POST http://localhost:8000/ritual/operator-update \
  -H "Content-Type: application/json" \
  -d "{\"plant_id\":\"DEMO-PUBLIC-1\",\"award_mmbtu\":1200,\"actual_burn_mmbtu\":1185,\"heat_rate\":8.45,\"notes\":\"shift check\"}"
```

Public snapshot and a one-shot ritual from the same feeds:

```bash
curl -s "http://localhost:8000/ingest/snapshot"
curl -s -X POST "http://localhost:8000/ingest/demo-ritual?synthetic=true"
```

## Temporal (optional durable ritual)

When Temporal is configured and dispatch is enabled, `gas_burn_update` starts
workflow **`Scheduling_ETRM_Operator_Update`** instead of running only in-process:

1. **Activity** `compute_and_land_gas_burn` — burn math + Redis publish
2. **Activity** `fuse_scheduling_etrm` — rule-based (optional xAI) insight, Redis, optional webhook

| Gate | Behavior |
|------|----------|
| No `TEMPORAL_HOST` | Local ritual only (default) |
| Host set + `DEMO_MODE=false` | Dispatch to Temporal |
| `TEMPORAL_USE=true` | Force dispatch even in demo |
| `TEMPORAL_USE=false` | Never dispatch |
| Worker down / start fails | **Falls back to local** ritual (`temporal_fallback` on response) |

```bash
temporal server start-dev

export TEMPORAL_HOST=localhost:7233
export TEMPORAL_USE=true
python -m spire_reactor.main --mode temporal

python -m spire_reactor.main --mode trigger --ritual gas_burn_update \
  --payload "{\"plant_id\":\"DEMO-PUBLIC-1\",\"heat_rate\":7.5,\"award_mw\":500,\"actual_burn_mmbtu\":3750}"
```

## Fine-tune on public feeds (CPU)

A separate virtualenv fine-tunes a small model on the desk's public feeds.
It does not read Snowflake or Alpha Generation data. It does not use the GPU,
ROCm, Docker, or sudo. The desk's `.venv` is left as it is.

The model is **Qwen/Qwen2.5-0.5B-Instruct** (Apache-2.0, 494,032,768 parameters).
It sits in the 0.5B–1.5B band. The 0.5B size is the one that can finish an fp32
LoRA run on CPU in a few hours. Qwen2.5-1.5B is the same license and about three
times the step time. Gemma is not Apache-2.0.

Run this from the repo root. `python3.14` is the interpreter on the Max.

```bash
python3.14 -m venv .venv-finetune
source .venv-finetune/bin/activate
python -m pip install --upgrade pip
python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
python -m pip install -r requirements-finetune.txt

python -m spire_reactor.finetune.build_dataset --out data/finetune

python -m spire_reactor.finetune.train_lora \
  --train data/finetune/train.jsonl \
  --output artifacts/finetune/adapter \
  --model Qwen/Qwen2.5-0.5B-Instruct \
  --epochs 3 \
  --max-steps 80

python -m spire_reactor.finetune.eval_compare \
  --eval data/finetune/eval.jsonl \
  --adapter artifacts/finetune/adapter \
  --model Qwen/Qwen2.5-0.5B-Instruct \
  --output artifacts/finetune/eval.json
```

The CPU torch index is required. A plain `pip install torch` on Linux can pull a CUDA wheel.

`build_dataset` calls Open-Meteo, EIA, ERCOT (hub and load-zone prices, plus PRC and EEA),
PJM, and RainViewer. EIA and PJM need no key to run: with no key those tags are written
as `source unavailable`. A RainViewer miss stays unavailable. It is not filled with
another radar host. Precipitation is sampled only when `--radar-width` is the
live map column width, the same rule as the desk overlay. The default command
omits it, so the frame time is kept and precipitation stays unknown. There is
no fixed map width. Desk display math, including the Houston–North spread, is
not a training example. Nothing is read from Snowflake or from Alpha Generation.

Training is fp32 LoRA, rank 8, on the attention projections (`q_proj`, `k_proj`,
`v_proj`, `o_proj`). Batch size is 1. The sequence cap is 256. The run stops at
3 epochs or 80 optimizer steps, whichever comes first. One core is left free.
The adapter is a few megabytes in `artifacts/finetune/adapter`. The base weights
stay in the Hugging Face cache (about 1 GB, public, no account).

`eval_compare` runs the held-out examples through the base model and the adapter
and writes `artifacts/finetune/eval.json`. It scores exact sentence match, number
match, and whether an unavailable reading stayed unavailable (no invented number).

### Expected time on this CPU

These figures were not timed on the MS-S1 Max.

| Step | What to expect |
| --- | --- |
| Create the venv and pip install | 5–15 minutes. The CPU torch wheel is the large download. |
| `build_dataset` | A few minutes of public HTTP calls. |
| First model download | A few minutes. About 1 GB, once. |
| `train_lora` | About 20 minutes to 2 hours. A 0.49B fp32 step at sequence length 256 is roughly 15–90 seconds on a desktop CPU, and the run stops at 80 steps. The log line `elapsed_s` is the time so far. |
| `eval_compare` | About 10–30 minutes. Two greedy passes over the held-out file. |

Peak RAM for the 0.49B fp32 model plus LoRA is well under 8 GB. With about 105 GB free, the limit is CPU time, not memory.

Generated JSONL and the adapter are gitignored. They stay on the machine that ran the job.

## Status

| Layer | State |
|-------|--------|
| Setup stage | Optional logins + connection tests (Open-Meteo, EIA, Redis, Temporal) |
| Streamlit dashboard | Real Time Desk on public tags |
| Spire Reactor | Ritual engine + API + Redis worker (`--profile full`) |
| Public feeds | Open-Meteo, optional EIA, ERCOT LMP, optional PJM LMP |
| Docker / Redis | Compose-ready (redis + dashboard) |
| Temporal fusion | `Scheduling_ETRM_Operator_Update` workflow + worker (`--mode temporal`) |

## Security

- Prefer **Dashboard Setup** or copy `.env.example` → `.env` / `secrets.toml.example` → `secrets.toml`
- **Do not commit** real passwords or tokens
- `.gitignore` excludes `.env`, venvs, and `.streamlit/secrets.toml`
- Secrets are never written to ritual payloads or the session audit trail
- Container runs as non-root `appuser`
- Interactive desk = secrets.toml; headless API / Docker = env injection
