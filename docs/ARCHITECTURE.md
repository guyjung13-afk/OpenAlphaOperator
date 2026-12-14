# OpenAlphaOperator architecture

Status: plan of record for the v1 backend, written 2026-12-13 against `main` at `71e2c69`. Step 2 (connector registry, file drop, signals, audit log) is built on this branch.
Each part below is marked **Built** (on `main` today) or **Planned** (the step in the build plan that delivers it).

## What the system is

A local appliance on the MS-S1 Max. Public energy and weather data land in a local store, a small local model reads that store and operates the desk, and every action is written to a local audit log. Nothing needs the cloud to run. The model supports the operator's judgment. It never gives trade advice and never takes a control action.

Five rules hold across every layer:

1. **No number without a source.** A value on screen or in a model answer traces to a stored sample with a timestamp. A failed feed shows `source unavailable` and no number.
2. **Local first.** Data, model, logs, and UI run on one box. A lost WAN degrades freshness, not function.
3. **Records first.** Ingest, model calls, tool calls, and UI actions are logged before they count.
4. **The model acts only through an allowlist.** It can read tags and change what the desk shows. It cannot write files, run commands, or reach the network itself. The one allowlisted action that causes network traffic is `refresh_feeds`. It asks the desk to run its normal public-feed pull, the same pull the 60-second timer already runs, and it can't name a host or a URL.
5. **Public data only in v1.** No Snowflake and no private or AlphaGen material. Enterprise sources plug in through the connector contract later; none ship in v1.

## Layers

```mermaid
flowchart LR
  subgraph Sources
    P[Public feeds<br/>Open-Meteo, EIA, ERCOT, PJM]
    F[File drop<br/>Parquet / CSV]
    E[Enterprise adapters<br/>lake, SQL, stream]:::later
  end
  subgraph Core
    C[Connector registry]
    S[(Tag store<br/>logs/tag-store.json)]
    H[Feed state + staleness]
    G[Signal service<br/>outage + grid]
  end
  subgraph Brain
    M[Model adapter<br/>qwen3.5:9b / LoRA]
    A[Agent layer<br/>tools + desk actions]
    GU[Answer guard]
  end
  subgraph Records
    L[(Audit log<br/>hash-chained JSONL)]
  end
  UI[Streamlit desk]
  P --> C
  F --> C
  E -.-> C
  C --> S --> H --> G
  S --> A
  G --> UI
  A <--> M
  A --> GU --> UI
  A -- desk actions --> UI
  C --> L
  A --> L
  UI --> L
  classDef planned stroke-dasharray: 4 3
  classDef later stroke-dasharray: 1 4,color:#888
```

### 1. Sources and connectors

**Built.** `spire_reactor/ingest/desk_pull.py` pulls four public feeds in parallel and turns each into one feed result dict: `source`, `ok`, `state`, `message`, `samples`. ERCOT grid conditions (PRC reserves, EEA level) come from `ingest/ercot_grid.py`. A failed pull returns `ok=False` and no samples. Pull states are `ok`, `stale`, `unavailable`, `not_connected`, and `synthetic`. If a feed that already has good samples fails, `_retain_last_good` sets its pull state to `stale` with `retained: True`, drops the new samples, and keeps the earlier points in the store. `tags/staleness.py` then shows those points under the display state `retained`, never as live.

**Built (step 2).** That dict is the formal `Connector` contract in `spire_reactor/contracts.py`. A connector has an `id`, a `kind` (`public`, `file`, `lake`, `sql`, `stream`), and a no-argument `fetch()` that returns a `FeedResult` with a pull state from `PULL_STATES`. Display states (`DISPLAY_STATES`) stay the job of `tags/staleness.py`.

`spire_reactor/ingest/registry.py` replaces the hardcoded job table in `_pull_feeds`. The four public feeds register first, then the file drop. Every result is checked before it reaches the store, in two layers:

- **Header break** (bad source, state, or `ok` flag, or a raised exception): the result becomes a failed pull that names the problem and carries no numbers.
- **Bad rows:** only those rows are dropped. These are the same rows `desk_pull` already skipped (no value, non-finite value, malformed tag). A naive timestamp is read as UTC, as before, and the feed message says how many rows were dropped.

The first non-public connector is the **file drop** (`spire_reactor/ingest/file_drop.py`), the stand-in for a customer data lake. CSV or Parquet files go in the folder named by `OPENALPHA_FILE_DROP_DIR`, and a `manifest.json` maps them to tags. It needs no vendor SDK and no credentials. **In v1 the drop folder holds public or sample data only.** It shows the shape a customer lake will plug into; it is not a place for confidential data yet. Its rules:

- No folder set means it isn't pulled at all, and the health file is unchanged.
- File paths can't escape the folder.
- A dataset can't use a public tag or family (`WX`, `EIA`, `ERCOT`, `PJM`), so a file can never stand in for a live feed.
- Bad rows are skipped and counted, never filled in.
- A file over `OPENALPHA_FILE_DROP_MAX_MB` (default 50) is refused before it is read.
- Parquet reads need `pyarrow`, which is pinned in `requirements.txt`.
- `stale_after_hours` sets the source's live window through `staleness.register_cutoffs`.
- Its tags join the catalog through `schema.register_source_specs`, so the model's three tools read them like any other tag.

**Later (not v1).** Lake (S3/ADLS/Delta/Iceberg), SQL warehouse, and stream (Kafka/MQTT) adapters implement the same contract. Each one lives behind an optional extra, so the base install stays small.

### 2. Tag store

**Built.** `spire_reactor/tags/store.py`. Samples are keyed by tag and UTC instant, so repeated DST hours are kept apart. The store persists to `logs/tag-store.json` (override: `OPENALPHA_TAG_STORE_PATH`). Tag names follow `{FAMILY}.{ENTITY}.{VARIABLE}` (see `docs/PUBLIC_TAGS.md`).

The model reads the store through three tools: `list_tags`, `latest_pi_tag`, and `query_pi_tag`.

**Known limit.** The store keeps 800 points per tag. That's enough for the live desk, but too few for training on months of history.

**Planned (step 4).** Add an append-only history archive (daily Parquet files per family) beside the live cache. That archive becomes the training source.

### 3. Feed state and signals

**Built.** `tags/staleness.py` gives each feed one state per render, using a single shared `now`: `ok`, `stale`, `retained`, `unavailable`, `not connected`, or `synthetic`. Cutoffs are set per feed. A sample stamped more than 15 minutes after `now` counts as past the red cutoff, so a bad clock can't show as live. `logs/desk.health.json` publishes those states for outside probes. `desk_pull.summarize()` applies the same rule per tag: one old hub on a fresh feed reports `stale` with no value.

**Built (step 2).** `spire_reactor/signals.py` turns state changes into `Signal` records on every pull, and again on every desk render (`desk_pull.refresh_signals`), so a feed that ages out between pulls still raises:

| Kind | Raised when | Severity |
| --- | --- | --- |
| `feed_down` | a feed that was `ok` goes `unavailable` | alert |
| `feed_stale` | a feed that was `ok` goes `stale` or `retained`; the banner names the age of the last good reading | watch, then alert once that reading is past the feed's red cutoff |
| `feed_recovered` | a feed with an open feed signal is `ok` again (this also clears that signal) | info |
| `grid_eea` | ERCOT EEA level is 1 or higher | alert |
| `grid_reserves_low` | ERCOT PRC is under 3,000 MW (watch) or 2,500 MW (alert); change with `ERCOT_PRC_WATCH_MW` and `ERCOT_PRC_ALERT_MW` | watch / alert |

A few rules shape when signals fire:

- A feed signal needs a change from `ok`. A feed with no key or no first sample shows on its chip, not as an alert.
- `not connected` and `synthetic` never raise anything.
- Grid signals are read only while ERCOT is `ok`, so a stale reading can't raise or clear one.
- The last states and open signals persist in `logs/signals.json` (override: `OPENALPHA_SIGNALS_PATH`), so a desk restarted mid-outage still raises the outage, and a restart doesn't repeat signals already shown.

Each signal cites its evidence (tag, as-of time, value), is written to the audit log when raised or cleared, and shows as a banner on the desk, most severe first. If the signal check itself fails, the banner says "Signals unavailable" instead of showing nothing. The signals view comes in step 3.

The live push uses Streamlit's existing 60-second fragment for v1, with no new infrastructure. A server-sent event stream from the FastAPI app (`spire_reactor/main.py`) is the upgrade path if sub-minute updates are needed.

### 4. Brain: model adapter, agent layer, guard

**Built.** `spire_reactor/model/ollama_desk.py` `ask_desk()` sends a question to a local Ollama model (`qwen3.5:9b`, set by `OLLAMA_MODEL`) with the three tag tools, for up to three tool rounds. It already accepts a `chat` callable, and that's the model seam. The answer guard then replaces any reading that no live tool call backs with a confession naming the feed. It also refuses to substitute one feed's number for another's.

**Planned (step 3).**

- **`ModelAdapter`** (contract in `contracts.py`). Its `chat(messages)` has the exact signature of the hook `ask_desk(chat=...)` calls today, and the adapter binds its own tool schemas. The Ollama base model and the fine-tuned LoRA build are both adapters, so swapping them is a config change.
- **Desk actions.** The model gets a fourth tool family: the actions in `DESK_ACTIONS`, which are `show_view`, `open_history`, `pin_query`, `raise_banner`, `acknowledge_signal`, and `refresh_feeds`. `desk_action_problems()` checks every proposed action. An action off the list is refused and logged. Nothing on the list can trade, write arbitrary files, run commands, or call an arbitrary host. Malformed model output is refused, never raised. Free-text parameters (`raise_banner.message`, `pin_query.name` and `question`) go through the answer guard plus a no-trade-advice check before they render, because the allowlist stops trade actions but not trade words.
- **Operator in the loop.** Actions that change only the view apply at once. `pin_query` and `acknowledge_signal` act for the operator, so they show as a one-click confirm.
- **Guard stays last.** Every model message passes the existing answer guard before it renders, whatever adapter produced it.

### 5. Audit log

**Built (step 2).** `spire_reactor/audit/log.py`. `logs/audit/YYYY-MM-DD.jsonl` (override: `OPENALPHA_AUDIT_DIR`) is append-only and chained across days. Each record holds `seq`, `ts_utc`, `kind`, `actor`, `action`, `detail`, `prev_hash`, and `hash`. The hash is SHA-256 of the previous hash plus the canonical JSON of the record, which makes the log tamper-evident. `verify()` walks the chain, and `problems()` names each break. Writers take a file lock and re-read the tail before each append, so the desk and the API process can share one chain. Every write is fsynced. The desk calls `audit.record()`, which never raises: a failed write is noted in `last_error` and the desk carries on.

Hardening:

- **Crash tails.** A crash mid-write can leave a last line with no newline. The next append cuts it and writes a `system` record (`repair_partial_tail`) naming the bytes dropped and their SHA-256, so the repair is itself on the chain.
- **Junk rows.** `verify()` and `problems()` never raise. A row that isn't a JSON object, has a non-integer `seq`, or holds bad UTF-8 is reported as a break.
- **Day files.** A record goes into the newer of its own UTC day and the newest file's day, so a backdated event or a clock step back can't land in an older file. `ts_utc` keeps the event's own time.
- **Truncation.** `head.json` holds the newest seq and hash. `verify()` compares it, which catches a cut tail or a deleted newest file. Someone who can rewrite both the files and `head.json` can still hide a cut: this is tamper-evidence against accidents and casual edits, not a signature.
- **Secrets.** Credential-looking keys, plus `key=value` and `Bearer` / `Basic` tokens inside text, are replaced with `[redacted]` before hashing. Files are created with mode 0600.

**Later (not v1).** Day files are never rotated or compacted. A retention policy, with a signed checkpoint record that carries the chain across a pruned range, comes when a deployment needs it.

What gets logged (`desk_action` arrives with step 3):

| Kind | When | Detail holds |
| --- | --- | --- |
| `ingest` | every pull | per-feed state, sample count, newest as-of |
| `model_call` | every `ask_desk` | adapter name, question, tool names called, guard outcome |
| `tool_call` | each tool the model runs | tool, arguments, row count (not the rows) |
| `desk_action` | each proposed action | action, params, allowed or refused, confirmed by |
| `signal` | each signal raised or cleared | the `Signal` record |
| `system` | start, stop, config change | version, model, paths |

Detail keys that look like credentials (`api_key`, `token`, `secret`, `password`, `authorization`, `credential`) are replaced with `[redacted]` before hashing. Long text is cut at 2,000 characters. Ingest records carry counts and as-of times, not values. The log is local and private by default. An export command comes with step 4's monitoring.

### 6. UI

**Built.** `dashboard/app.py` runs the setup gate, then `dashboard/cockpit.py`, the Real Time Desk. It has feed chips, cards, the ERCOT grid pills, an LMP threshold chart, radar, the model panel, and pinned queries. It refreshes every 60 s.

**Planned (step 3).** The cockpit reads a `desk_view` state that desk actions set, adds a signals view and an audit view, and renders the model's actions as visible, reversible changes.

## Runtime and hosts

| Host | Role |
| --- | --- |
| MS-S1 Max | Serves the desk, the store, Ollama, and the audit log 24/7. Runs no training jobs. |
| GJUNG-X1 | Training host for the LoRA (`spire_reactor/finetune/`). Produces an adapter artifact and an eval report. |

Merges to `main` and deploys to the Max need Guy's go-ahead. Dewey reviews before merge.

Promoting a model works like this. The X1 trains an adapter. `finetune/eval_compare.py` scores it against the base model on the held-out set and on the Acceptance Bar's 10-question adversarial suite. Only an adapter that beats or matches the base with zero fabricated figures is copied to the Max, and the swap is logged as a `system` audit event.

## Training and monitoring (step 4)

1. **Data.** Build examples from the history archive. `finetune/build_dataset.py` already builds them from live public feeds. Answers are generated from real tool results, so the model learns to cite stored samples and to confess when a feed is down.
2. **Train.** Run a CPU or iGPU LoRA on the X1 (`finetune/train_lora.py`), keeping the base model small: 7 to 14B, defaulting to `qwen3.5:9b`.
3. **Evaluate.** Score with a fixed scorecard: tool-call accuracy, numeric agreement with the store, confession rate on down feeds, and zero trade advice. The adversarial suite must score 10/10. Scorecards are saved under `logs/eval/`.
4. **Monitor in service.** Count guard rewrites, refused actions, and confessions per day from the audit log. A rise means the model is drifting from the data.

## v1 acceptance mapping

| Acceptance Bar test | Covered by |
| --- | --- |
| 1. Cold reboot recovery | systemd user service (`deploy/`), Ollama and desk enabled at boot |
| 2. Offline / WAN outage | local store and model; staleness states; `feed_down` signals |
| 3. 72-hour health soak | `desk.health.json` probe plus audit `system` events |
| 4. Adversarial model test | answer guard, action allowlist, step 4 scorecard |
| 5. Staleness truthfulness | single `now` per render, per-sample freshness, source timestamps on every card |

## Out of scope for v1

Trading or execution recommendations, control actions, paid or proprietary feeds, cloud hosting, multi-GPU fleets, and any private warehouse. The nervous-system work (cache-state translators) is separate stack infrastructure and is not part of this demo.

## Contracts at a glance

All of these are in `spire_reactor/contracts.py` and covered by `tests/test_contracts.py`.

| Contract | Shape | Today's implementation |
| --- | --- | --- |
| `Connector` / `FeedResult` | `fetch() -> {source, ok, state, message, samples}`; `ok` is true only when state is `ok` | the feed builders in `ingest/desk_pull.py` |
| `ModelAdapter` | `chat(messages) -> {content, tool_calls}`; adapter binds its tools | the `chat` hook on `ask_desk` |
| `AuditSink` / `AuditEvent` | `append(event) -> record`, `verify() -> bool` | `audit/log.py` `AuditLog` |
| `Signal` | `source, kind, severity, since_utc, message, evidence` | `signals.py` `SignalTracker` |
| `DESK_ACTIONS` | allowlist with typed params | planned wiring, step 3 |
