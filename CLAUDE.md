# ML Gen — Developer Guide

ML Gen is a synthetic metrics generator for testing and qualifying TrackMe's Machine Learning Outlier Detection. It produces realistic time-series data (`dcount_hosts`, `events_count`) for multiple entities with configurable seasonality, anomaly cycling, and HEC delivery.

## Repository Structure

```
mlgen-python/
├── ml_gen.py              # Main generator — all logic in a single file
├── version.json           # App version (semver: major.minor.patch)
├── Dockerfile             # Python 3.13-slim container, non-root user
├── docker-compose.yml     # Single service with .env file config
├── entrypoint.sh          # Validates HEC token, prints config banner, exec python3
├── .env.example           # All configuration options documented with comments
├── requirements.txt       # Python deps: requests, urllib3
├── tests/                 # Focused unittest regression coverage
├── README.md              # User-facing documentation
└── CLAUDE.md              # This file — developer architecture reference
```

## Versioning

Version is stored in `version.json` at the repo root:
```json
{"version": "1.2.0", "app_id": "mlgen-python", "description": "..."}
```
`ml_gen.py` reads `__version__` from this file at import time.

## CI/CD & Branching

- **`main`**: production branch
- **`version_XXYY`**: version branches for releases (e.g., `version_1100` for v1.1.0)
- Feature/fix branches are merged into version branches, then version branches into main

## Architecture Overview

### Execution Flow

```
Container starts
  → entrypoint.sh (validates HEC token, prints config banner)
    → ml_gen.py main()
      1. load_config() — reads all env vars
      2. instance_id — from INSTANCE_ID env or generate UUID
      3. build_entity_profiles() — creates entity list from catalogs
      4. validate_config() — validates the default-on qualification timeline
      5. DISABLE_ALL_ANOMALIES check — overrides all behaviors to normal if set
      6. run_backfill() — generates BACKFILL_DAYS of historical data (all normal)
         ↳ SKIPPED if INSTANCE_ID is set (data already exists in Splunk)
      7. initialize_qualification_timeline() — starts default-on live A/B phases
      8. run_continuous() — infinite loop generating real-time data with anomaly cycling
```

### Key Classes

#### `EntityProfile`
Represents a single entity with its own baseline, behavior, and anomaly cycling state.

| Field | Type | Description |
|-------|------|-------------|
| `ref` | `str` | Entity identifier (e.g., `security:linux_secure`) |
| `behavior` | `str` | `"normal"`, `"lower_outlier"`, or `"upper_outlier"` |
| `baseline` | `dict` | `{"dcount_hosts": (lo, hi), "events_count": (lo, hi)}` |
| `scale_factor` | `float` | Per-entity multiplier (0.8–1.2) for uniqueness |
| `flat` | `bool` | `True` = no seasonality (IT ops metrics) |
| `short_cycle_hours` | `int \| None` | If set, fixed anomaly duration; normal = 24 - this |
| `is_in_anomaly` | `bool` | Current anomaly cycling state |
| `phase_end_time` | `datetime \| None` | When current phase (anomaly/normal) expires |
| `qualification` | `dict \| None` | Paired A/B scenario definition, role, and timeline |
| `short_burst` | `dict \| None` | One historical spike: offset, duration, ramps, multiplier, and the generation-time anchor. `live` is `None` or a second window (`start`, duration, ramps, multiplier) |

Key methods:
- `is_outlier()` — whether behavior is lower/upper outlier
- `get_effective_behavior()` — returns current behavior accounting for cycling
- `maybe_transition()` — checks if phase expired and transitions anomaly↔normal
- `_get_anomaly_duration()` / `_get_normal_duration()` — returns durations (short-cycle-aware)

#### `HECSender`
Batched HEC event sender with retry and exponential backoff.

| Constant | Value | Description |
|----------|-------|-------------|
| `MAX_RETRIES` | 5 | Attempts before dropping events |
| `INITIAL_BACKOFF` | 2.0s | First retry delay |
| `BACKOFF_MULTIPLIER` | 2.0 | Exponential growth factor |
| `MAX_BACKOFF` | 60.0s | Cap on retry delay |

Methods:
- `enqueue(metric)` — adds to queue, auto-flushes at batch size
- `flush()` — sends all queued events to HEC
- `_send_with_retry(payload, event_count)` — retry loop with backoff

### Entity Catalogs

Three entity sources, defined as module-level constants:

1. **`ENTITY_CATALOG`** (20 entries) — Seasonal entities with realistic Splunk data source names (e.g., `security:linux_secure`, `cloud:aws:cloudtrail`). Wide baseline ranges for distinct profiles.

2. **`FLAT_ENTITY_CATALOG`** (8 entries) — IT ops / metrics collection entities with narrow baseline ranges (±5-10% variation). No day/hour seasonality. Names like `metrics:collectd`, `itops:snmp:traps`.

3. **`SHORT_CYCLE_ENTITIES`** (3 entries) — Hardcoded entities pulled from `ENTITY_CATALOG` by exact `ref` match. Each has a fixed `anomaly_hours` duration with normal = 24 - anomaly hours, creating daily cycles for demos.

4. **`BEHAVIOR_CHANGE_CATALOG`** (1 entry) — Entities with progressive ramp-up then baseline shift. Each entry defines `ramp_start_pct` (starting volume %), `change_days` (how many recent days are at the elevated level), and `shift_pct` (elevated volume %). Used for ML model retraining demos.

5. **`QUALIFICATION_PAIR_CATALOG`** (1 pair) — Default-on daily-seasonal
entities with a shared baseline and deterministic samples for isolating
TrackMe full versus incremental training behavior.

6. **`SHORT_BURST_CATALOG`** (1 entry) — Steady seasonal entity
(`metrics:short_burst:bounds_inflation`) with narrow ranges. One spike is
centered `SHORT_BURST_OFFSET_DAYS` before generation time, lasts
`SHORT_BURST_DURATION_HOURS` with cosine ramps of `SHORT_BURST_RAMP_HOURS`
on each side, and peaks at `SHORT_BURST_MULTIPLIER`. After the window the
multiplier is 1 and the entity stays normal, so the past spike can keep an
ML upper bound inflated. `SHORT_BURST_LIVE_AT` can open one more window at
an absolute UTC start, reusing those ramps. Empty means no second spike.

### Entity Profile Building (`build_entity_profiles()`)

Order of entity creation:
1. **Short-cycle entities** — matched by exact ref from `ENTITY_CATALOG`, removed from the seasonal pool to avoid duplicates
2. **Seasonal entities** — picked from remaining `ENTITY_CATALOG` (shuffled with seed 42), split across normal/lower/upper by `NUM_*` counts
3. **Flat entities** — picked from `FLAT_ENTITY_CATALOG` (shuffled with seed 42), split across normal/lower by `NUM_FLAT_*` counts
4. **Behavior-change entities** — picked from `BEHAVIOR_CHANGE_CATALOG`
5. **Qualification pair** — appended by default; omitted only for `QUALIFICATION_PROFILE=off`
6. **Short-burst entity** — appended last (so the shared backfill RNG for earlier entities is unchanged); omitted when `NUM_SHORT_BURST=0`

If more entities are requested than catalog entries, extras use `ENTITY_PREFIX` fallback naming.

### Metric Generation (`generate_metric()`)

For each data point at time `dt`:
1. Start with entity baseline ranges (dcount_hosts, events_count)
2. Apply `scale_factor` (per-entity uniqueness)
3. If a qualification entity: apply its current A/B regime and select its
   stable pair-and-timestamp RNG
4. If a short-burst entity: apply `short_burst_multiplier()` (1 outside the
 historical window and any live window; the higher peak where they overlap)
5. If not flat: apply `DAY_MULTIPLIERS` (Mon=1.0 → Sun=0.6), except that
   qualification entities deliberately omit weekday variation
6. Apply variation based on `get_effective_behavior()` (±VARIATION_PCT%)
7. If not flat: apply `hourly_multiplier()` (sine or Gaussian curve)
8. Ensure lo ≤ hi and positive values
9. Return random values in adjusted ranges

### Incremental A/B Qualification

`QUALIFICATION_PROFILE=incremental_ab` adds two entities that differ only by
`ref` and `qualification_trackme_mode`. A SHA-256-derived random seed combines
the configured seed, pair ID, and timestamp. This guarantees exact metric
equality across the pair and isolates model training mode as the experimental
variable. Both profiles use the same daily hour-of-day curve and declare
`qualification_seasonality=daily_hour`; configure their TrackMe models with
`time_factor=%H`, `kpi_span=1m`, and `period_calculation=-24h`.

`qualification_phase_at()` implements the live timeline:

1. `bootstrap`: historical regime A before the live start
2. `warmup`: live regime A
3. `new_regime`: regime B for 25 hours, outliving the 24-hour TrackMe window
   and covering every hourly group
4. `return_regime`: regime A returns for a 3-hour comparison
5. `complete`: regime A continues after the measurement period

The timeline initializes only after backfill finishes. An explicit
`QUALIFICATION_START_TIME` is normalized to UTC and supports continuity across
container recreation when paired with a fixed `INSTANCE_ID`.
`log_qualification_checkpoints()` deduplicates transitions by pair.

### Seasonality

**Day-of-week multipliers** (`DAY_MULTIPLIERS`):
```
Monday=1.0, Tuesday=0.92, Wednesday=0.88, Thursday=0.94,
Friday=0.85, Saturday=0.70, Sunday=0.60
```

**Hour-of-day** (`hourly_multiplier()`):
- `curve` mode: `1 + 0.5 * sin((hour - 12) * pi / 12)` — peaks at noon
- `stdev` mode: Gaussian centered at 18h, std_dev=1.5

Both are skipped for flat entities.

### Anomaly Cycling

All outlier entities (regular, short-cycle, flat) cycle between anomaly and normal phases:

**Initialization (in `run_continuous()`):**
All outlier entities start in anomaly immediately after backfill with `is_in_anomaly = True` and a `phase_end_time` set from their duration source.

**Transition logic (in `maybe_transition()`):**
- If `now >= phase_end_time`: switch phase (anomaly→normal or normal→anomaly)
- Duration comes from `_get_anomaly_duration()` / `_get_normal_duration()`
- Short-cycle entities use fixed durations; regular entities pick randomly from global lists

**Duration defaults:**
- Regular anomaly: `[12, 24, 48]` hours (configurable via `ANOMALY_DURATIONS`)
- Regular normal: `[48, 72, 96, 168]` hours (configurable via `NORMAL_DURATIONS`)
- Short-cycle: fixed per-entity (e.g., 2h anomaly / 22h normal)

### Backfill (`run_backfill()`)

- Generates `BACKFILL_DAYS` of data at `BACKFILL_INTERVAL` spacing
- ALL entities use normal behavior (variation=0) to build a clean ML baseline
- Uses deterministic RNG (seed=42) for reproducible historical data
- Progress logged every 10k events

### Post-Backfill Gap Fill

Backfill targets data up to the moment it *starts*, but can take 10-30 minutes to complete (90 days × 12 entities × 60s intervals ≈ 1.5M events). This would leave a gap in the metrics timeline. `run_continuous()` accepts `backfill_end_time` and fills the gap before entering the real-time loop:

1. `run_backfill()` returns `end_time` (the timestamp it was targeting)
2. `run_continuous()` calculates gap = `now - backfill_end_time`
3. If gap > 0, it generates data points to fill it (using real entity behaviors, including anomaly variation)
4. Then enters the normal real-time loop

### Continuous Generation (`run_continuous()`)

- Infinite loop at `GENERATION_INTERVAL` spacing
- Checks `maybe_transition()` on every cycle for each outlier entity
- Stats logged every 10 cycles (entity states, sent/failed counts)
- Graceful shutdown via SIGTERM/SIGINT handler (`_running` flag)
- Sleep loop checks `_running` every 1s for responsive shutdown

### DISABLE_ALL_ANOMALIES

When `DISABLE_ALL_ANOMALIES=1`:
- Applied in `main()` after `build_entity_profiles()` but before logging/generation
- Sets `behavior = "normal"` and `short_cycle_hours = None` on ALL entities
- Result: every entity generates clean baseline data, no anomaly cycling occurs
- Useful for generating pure training data without any outliers

### KEEP_ANOMALIES_ENTITIES

A comma-separated allow-list of entity refs that are **exempt** from `DISABLE_ALL_ANOMALIES`:
- Only takes effect when `DISABLE_ALL_ANOMALIES=1` (ignored otherwise)
- Refs in the list keep their original `behavior` / `short_cycle_hours`, so they continue anomaly cycling while every other entity is forced to normal
- Refs are matched exactly against `entity.ref`; refs not present in the generated set are logged as a warning and ignored
- Behavior-change entities are unaffected by `DISABLE_ALL_ANOMALIES` in either case (the disable loop only touches `behavior`/`short_cycle_hours`)
- Use case: a clean baseline for most entities while a couple of entities keep producing outliers for a focused ML demo

### INSTANCE_ID

- If `INSTANCE_ID` env var is set and non-empty: that value is used for all events, and **backfill is skipped** (historical data already exists in Splunk from the previous run)
- If empty (default): `uuid.uuid4()` generates a new UUID per container run, and a full backfill is performed
- The instance_id appears in every event and is used in TrackMe Flex Objects to create unique entities per container run

### Applying `.env` changes

`docker compose restart` reuses the existing container and **does not pick up `.env` changes**. Always use `docker compose up -d` to apply configuration changes (recreates the container). Only rebuild (`docker compose build --no-cache`) when the code itself has changed.

## Event Format

```json
{
    "time": 1697273003,
    "time_human": "Fri Oct 14 10:30:03 2023",
    "dcount_hosts": 742,
    "events_count": 5123456,
    "ref": "security:linux_secure",
    "instance_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
}
```

Events are sent to Splunk HEC with:
- `index`: from `SPLUNK_INDEX` (default: `mlgen`)
- `sourcetype`: from `SPLUNK_SOURCETYPE` (default: `_json`)
- `source`: `ml_gen.py` (hardcoded)

## Docker Architecture

- **Base image**: `python:3.13-slim`
- **Non-root user**: `appuser`
- **Unbuffered output**: `PYTHONUNBUFFERED=1` for real-time Docker logs
- **Entrypoint**: `entrypoint.sh` → validates `SPLUNK_HEC_TOKEN`, prints config banner, execs `python3 ml_gen.py`
- **Graceful shutdown**: `stop_grace_period: 30s` in docker-compose.yml
- **Restart policy**: `unless-stopped`
- **Configuration**: entirely via `.env` file (docker-compose `env_file` directive)

## Configuration Reference

All settings via environment variables (`.env` file):

| Variable | Default | Description |
|---|---|---|
| `SPLUNK_HEC_URL` | `https://localhost:8088` | HEC endpoint |
| `SPLUNK_HEC_TOKEN` | *(required)* | HEC auth token |
| `SPLUNK_INDEX` | `mlgen` | Target index |
| `SPLUNK_SOURCETYPE` | `_json` | Event sourcetype |
| `SSL_VERIFY` | `false` | SSL cert verification |
| `BACKFILL_DAYS` | `90` | Historical backfill days |
| `BACKFILL_INTERVAL` | `60` | Seconds between backfill data points |
| `NUM_NORMAL` | `5` | Seasonal normal entities |
| `NUM_LOWER_OUTLIER` | `1` | Seasonal lower outlier entities |
| `NUM_UPPER_OUTLIER` | `1` | Seasonal upper outlier entities |
| `NUM_FLAT_NORMAL` | `1` | Flat normal entities |
| `NUM_FLAT_LOWER_OUTLIER` | `1` | Flat lower outlier entities |
| `NUM_BEHAVIOR_CHANGE` | `1` | Behavior-change entities (ramp-up → shift) |
| `NUM_SHORT_BURST` | `1` | Steady entities with one historical spike. `0` omits them |
| `SHORT_BURST_OFFSET_DAYS` | `37` | Days before generation time that the spike is centered |
| `SHORT_BURST_DURATION_HOURS` | `24` | Burst width, including both ramps |
| `SHORT_BURST_RAMP_HOURS` | `2` | Cosine ramp on each side. Twice this must fit in the duration |
| `SHORT_BURST_MULTIPLIER` | `5` | Plateau height relative to the seasonal baseline |
| `SHORT_BURST_LIVE_AT` | *(empty)* | Optional ISO-8601 UTC start of one live burst. Empty disables it |
| `SHORT_BURST_LIVE_DURATION_HOURS` | `24` | Live burst width, including both ramps. Ignored when the live burst is off |
| `SHORT_BURST_LIVE_MULTIPLIER` | `5` | Live burst plateau. Ignored when the live burst is off |
| `VARIATION_PCT` | `75` | Outlier variation (±%) |
| `ANOMALY_DURATIONS` | `12,24,48` | Regular anomaly durations (hours, comma-separated) |
| `NORMAL_DURATIONS` | `48,72,96,168` | Regular normal durations (hours, comma-separated) |
| `ENTITY_PREFIX` | `custom` | Fallback prefix for extra entities |
| `GENERATION_INTERVAL` | `60` | Seconds between continuous data points |
| `HEC_BATCH_SIZE` | `1000` | Events per HEC batch |
| `SEASONALITY_MODE` | `curve` | `curve` (sine/noon) or `stdev` (Gaussian/18h) |
| `INSTANCE_ID` | *(empty)* | Fixed instance ID; if empty, UUID auto-generated |
| `DISABLE_ALL_ANOMALIES` | `0` | `1` = force all entities to normal behavior |
| `KEEP_ANOMALIES_ENTITIES` | *(empty)* | Comma-separated refs that keep anomalies even when `DISABLE_ALL_ANOMALIES=1` |
| `QUALIFICATION_PROFILE` | `incremental_ab` | Paired scenario; set to `off` to omit only its two entities |
| `QUALIFICATION_SEED` | `42` | Stable pair sample seed |
| `QUALIFICATION_WINDOW_MINUTES` | `1440` | 24-hour TrackMe calculation window represented by the scenario |
| `QUALIFICATION_WARMUP_MINUTES` | `10` | Live regime A warmup |
| `QUALIFICATION_NEW_REGIME_MINUTES` | `1500` | 25-hour regime B duration; must exceed the window |
| `QUALIFICATION_RETURN_MINUTES` | `180` | 3-hour regime A comparison duration |
| `QUALIFICATION_REGIME_A_PCT` | `100` | Original regime level |
| `QUALIFICATION_REGIME_B_PCT` | `140` | New regime level |
| `QUALIFICATION_NOISE_PCT` | `2` | Pair noise range, 0–25 |
| `QUALIFICATION_START_TIME` | *(empty)* | Optional ISO-8601 live timeline start |
| `LOG_LEVEL` | `INFO` | Python logging level |
| `DRY_RUN` | `false` | Generate events without sending to HEC |

## TrackMe Integration

### Flex Objects Tracker Search

The generated data is consumed in TrackMe via a Flex Objects tracker with:
- Root search: `index=mlgen ref=* instance_id=*`
- Object formula: `eval object = "demo" . ":" . instance_id . ":" . ref`
- Alias: `eval alias = ref`
- Stats: `values(instance_id)` as additional KPI

### ML Outlier Detection

- Seasonal entities: use default `time_factor` (day-of-week + hour-of-day)
- Flat entities: set `time_factor=none` in TrackMe since they have no seasonality
- Qualification entities: use `time_factor=%H`; they intentionally model daily
  hour-of-day seasonality without weekday variation

### Documentation Reference

TrackMe ML Outlier Detection documentation that references this generator:
`trackme-for-splunk-docs/docs/admin_guide_mloutliers.rst`

## Development Patterns & Pitfalls

### Deterministic RNG
Backfill uses `Random(42)` for reproducibility. Entity profile building also uses `Random(42)`. Continuous generation uses an unseeded `Random()` for natural variation.

Qualification entities are the exception: each timestamp uses a SHA-256-derived
seed shared by both roles. Do not replace this with Python's built-in `hash()`,
which is randomized per process, or consume the continuous global RNG, which
would make the pair order-dependent.

### Short-Cycle Entity Isolation
Short-cycle entities are removed from the seasonal catalog pool before random shuffling, preventing them from being double-assigned. If you add a new short-cycle entity, its ref must exist in `ENTITY_CATALOG`.

### HEC Failure Resilience
The generator never crashes on HEC failures. After `MAX_RETRIES` exhausted, events are dropped and the generator continues. This is intentional — the generator should survive network outages and Splunk restarts.

### Anomaly Start Timing
All outlier entities start anomaly immediately after backfill (set directly in `run_continuous()` initialization). The `maybe_transition()` method is NOT used for initial state — previous attempts to use it caused timing bugs where entities started in normal instead of anomaly.

### Flat Entity Behavior
Flat entities skip both `DAY_MULTIPLIERS` and `hourly_multiplier()` in `generate_metric()`. They still support anomaly cycling (variation is applied regardless of flat flag). Their narrow baseline ranges (±5-10%) naturally produce steady volumes.

### Behavior-Change Entity Timeline
Behavior-change entities use a time-dependent multiplier in `generate_metric()` based on `behavior_change` dict fields:
- `backfill_start`: set in `main()` to `now - backfill_days`
- `backfill_days`: from config
- `ramp_start_pct`: starting volume (e.g., 30%)
- `change_days`: how many recent days are at elevated level (e.g., 30)
- `shift_pct`: elevated volume (e.g., 130%)

The multiplier is applied **during both backfill and continuous mode** — this is critical because the ramp-up must be visible in the historical data for the ML model to train on it. During continuous mode, the entity stays permanently at `shift_pct`.

### Short-Burst Timeline

`short_burst_multiplier()` places one spike relative to generation time (`reference_time`, set in `main()` from the same instant as behavior-change `backfill_start`):

- Window center: `reference_time - SHORT_BURST_OFFSET_DAYS` (default 37 days)
- Window width: `SHORT_BURST_DURATION_HOURS` (default 24), so the default spike runs from 37.5 to 36.5 days before generation
- Edges: cosine ramps of `SHORT_BURST_RAMP_HOURS` (default 2) from 1× up to `SHORT_BURST_MULTIPLIER` (default 5) and back to 1×
- Everywhere else, including continuous generation: multiplier 1, unless a live window is open

`SHORT_BURST_LIVE_AT` (empty by default) adds one window on the same entity. The timestamp is the start, normalized to UTC. The width is `SHORT_BURST_LIVE_DURATION_HOURS` (default 24) and the plateau is `SHORT_BURST_LIVE_MULTIPLIER` (default 5). Ramps are `burst_ramp_progress()`, shared with the historical spike via `SHORT_BURST_RAMP_HOURS`. Where the windows overlap, `short_burst_multiplier()` keeps the higher value. The live settings are validated only when the timestamp is set, and the timestamp requires `NUM_SHORT_BURST` greater than zero. A window that falls inside backfill is written with the historical spike; a window after backfill is written by continuous generation.

Backfill passes `variation=0`, and the spike still appears because the multiplier lives in `generate_metric()`. `BACKFILL_DAYS` must be at least 60 when the entity is enabled (default 90) and must cover the start of the window. `scale_factor` is 1 so the configured multiplier is the spike ratio. `DISABLE_ALL_ANOMALIES` does not remove either spike: the switch only stops anomaly cycling. A configured `INSTANCE_ID` skips backfill, so a historical spike, and a live window that is already over, are only written on a fresh run.
