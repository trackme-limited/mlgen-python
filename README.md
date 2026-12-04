# ML Gen — Synthetic Metrics Generator for TrackMe

See: https://docs.trackme-solutions.com/

## Overview

ML Gen generates synthetic time-series data for testing and qualifying TrackMe's Machine Learning Outlier Detection. It produces two key metrics (`dcount_hosts` and `events_count`) with realistic seasonality patterns (day-of-week and hour-of-day variations) and sends them to Splunk via HEC.

### Key Features

- **Multi-entity**: generates data for multiple entities simultaneously, each with unique baselines and scale factors
- **Mixed behaviors**: entities can run in normal mode (clean baseline), lower outlier mode (dip), or upper outlier mode (spike)
- **Anomaly cycling**: outlier entities automatically alternate between anomaly and normal phases, simulating realistic incident lifecycles
- **Short-cycle entities**: three entities with short daily anomaly/recovery cycles for live demos
- **Flat entities**: IT ops / metrics collection entities with no seasonality for `time_factor=none` demos
- **Behavior-change entities**: progressive data onboarding ramp-up followed by a baseline shift — demonstrates ML model retraining / adaptation
- **Short-lived burst**: one steady seasonal entity with a single historical spike (default: 5× for 24h, centered 37 days before generation) that then stays normal, so a past burst can keep an ML upper bound inflated
- **Incremental A/B qualification**: default-on, deterministic paired entities demonstrate what a full model forgets and an incremental model retains without altering other entities
- **Instance tracking**: each container run gets a unique `instance_id` (auto-generated or fixed via config) — restart the container to get a fresh instance for TrackMe
- **Backfill support**: populate historical data (default: 90 days) for ML model training, then automatically transitions to continuous generation
- **HEC resilience**: retry with exponential backoff on HEC failures — the generator survives transient outages without crashing
- **Docker-first**: runs as a container via Docker Compose, configured entirely through a `.env` file

## Quick Start

### 1. Clone and configure

```bash
git clone https://github.com/trackme-limited/mlgen-python.git
cd mlgen-python
cp .env.example .env
# Edit .env with your HEC endpoint, token, and desired settings
```

### 2. Run with Docker Compose

```bash
# Build and start
docker compose up -d --build

# View logs
docker compose logs -f

# Stop
docker compose down
```

### 3. Applying `.env` changes

The `.env` file is read at **container creation** time, not at build time. After editing `.env`:

```bash
# Recreate the container with the updated .env (no rebuild needed)
docker compose up -d
```

> **Important**: `docker compose restart` reuses the existing container and **will not pick up `.env` changes**. Always use `docker compose up -d` to apply configuration changes.

Only rebuild (`docker compose build --no-cache`) when the **code** itself has changed (`ml_gen.py`, `Dockerfile`, `entrypoint.sh`).

### 4. Common workflows

```bash
# Start fresh: new auto-generated instance_id + full backfill
docker compose up -d

# Pin an instance_id after a run (edit .env, set INSTANCE_ID=<value>)
# Then recreate — skips backfill, reuses existing Splunk data
docker compose up -d

# Disable all anomalies mid-run (edit .env, set DISABLE_ALL_ANOMALIES=1)
docker compose up -d

# Re-enable anomalies (edit .env, set DISABLE_ALL_ANOMALIES=0)
docker compose up -d

# Rebuild after code changes (bypass Docker cache)
docker compose build --no-cache && docker compose up -d
```

### 5. What happens on startup

The generator is fully automated — no mode switching needed:

1. **Backfill phase**: generates `BACKFILL_DAYS` (default: 90) of historical data for all entities using **normal behavior** (clean baseline for ML model training). The short-burst entity is the exception inside that history: its single spike is written during backfill, then it returns to the steady baseline. **Skipped** when `INSTANCE_ID` is set (data already exists in Splunk).
2. **Gap fill**: any time gap between the end of backfill and the start of continuous generation is automatically filled so there are no missing data points in Splunk.
3. **Continuous phase**: automatically transitions to real-time generation where each entity follows its assigned behavior — normal entities stay normal, outlier entities immediately start producing anomalies with automatic cycling

To start fresh, remove `INSTANCE_ID` from `.env` and run `docker compose up -d` — you get a new auto-generated `instance_id` and a clean backfill.

## Configuration

All settings are controlled via the `.env` file (copy from `.env.example`):

### Splunk HEC Connection

| Variable | Default | Description |
|---|---|---|
| `SPLUNK_HEC_URL` | `https://localhost:8088` | Splunk HEC endpoint URL |
| `SPLUNK_HEC_TOKEN` | *(required)* | HEC authentication token |
| `SPLUNK_INDEX` | `mlgen` | Target Splunk index |
| `SPLUNK_SOURCETYPE` | `_json` | Event sourcetype |
| `SSL_VERIFY` | `false` | Verify SSL certificates |

### Backfill

| Variable | Default | Description |
|---|---|---|
| `BACKFILL_DAYS` | `90` | Days of historical data to backfill on startup |
| `BACKFILL_INTERVAL` | `60` | Seconds between data points during backfill |

### Entity Counts

| Variable | Default | Description |
|---|---|---|
| `NUM_NORMAL` | `5` | Seasonal entities generating normal (baseline) data |
| `NUM_LOWER_OUTLIER` | `1` | Seasonal entities generating lower-bound outliers |
| `NUM_UPPER_OUTLIER` | `1` | Seasonal entities generating upper-bound outliers |
| `NUM_FLAT_NORMAL` | `1` | Flat entities (no seasonality) generating normal data |
| `NUM_FLAT_LOWER_OUTLIER` | `1` | Flat entities (no seasonality) generating lower-bound outliers |
| `NUM_BEHAVIOR_CHANGE` | `1` | Entities with progressive ramp-up then baseline shift (for ML adaptation demos) |
| `NUM_SHORT_BURST` | `1` | Steady seasonal entities with one historical spike (see [Short-Lived Burst](#short-lived-burst-ml-upper-bound-inflation)). `0` omits them |

In addition to the above, 3 short-cycle entities are always included (see [Short-Cycle Entities](#short-cycle-entities-daily-anomalyrecovery) below).

### Anomaly Behavior

| Variable | Default | Description |
|---|---|---|
| `VARIATION_PCT` | `75` | Variation percentage for outlier entities (e.g., 75 = ±75% from baseline) |
| `ANOMALY_DURATIONS` | `12,24,48` | Comma-separated hours — how long each regular anomaly lasts (random pick) |
| `NORMAL_DURATIONS` | `48,72,96,168` | Comma-separated hours — how long normal lasts between regular anomalies (random pick) |

### Short-Lived Burst

These apply when `NUM_SHORT_BURST` is greater than zero. Defaults place one 24-hour spike about 37 days before generation time, inside the default 90-day backfill and inside a 60-day training window.

| Variable | Default | Description |
|---|---|---|
| `SHORT_BURST_OFFSET_DAYS` | `37` | Days before generation time that the burst is centered (default sits in the 35–40 day / 5–6 week range) |
| `SHORT_BURST_DURATION_HOURS` | `24` | Width of the burst, including both ramps |
| `SHORT_BURST_RAMP_HOURS` | `2` | Cosine ramp on each side, inside the duration. `0` is a flat pulse. Twice this value must fit in the duration |
| `SHORT_BURST_MULTIPLIER` | `5` | Plateau height relative to the seasonal baseline (about 5×) |
| `SHORT_BURST_LIVE_AT` | *(empty)* | Optional ISO-8601 UTC start of one live burst. Empty leaves the historical spike as the only excursion |
| `SHORT_BURST_LIVE_DURATION_HOURS` | `24` | Width of that live burst, including both ramps. Ignored while `SHORT_BURST_LIVE_AT` is empty |
| `SHORT_BURST_LIVE_MULTIPLIER` | `5` | Plateau height of the live burst. Ignored while `SHORT_BURST_LIVE_AT` is empty |

The live burst uses `SHORT_BURST_RAMP_HOURS` for its cosine edges, so twice that value must also fit in `SHORT_BURST_LIVE_DURATION_HOURS` when the live burst is enabled.

`BACKFILL_DAYS` must be at least 60 while this entity is enabled, and long enough to cover the whole historical burst. The default of 90 does both. `SHORT_BURST_LIVE_AT` requires `NUM_SHORT_BURST` greater than zero.

### Generation Settings

| Variable | Default | Description |
|---|---|---|
| `GENERATION_INTERVAL` | `60` | Seconds between data points in continuous mode |
| `HEC_BATCH_SIZE` | `1000` | Events per HEC batch |
| `SEASONALITY_MODE` | `curve` | `curve` (sine wave peaking at noon) or `stdev` (Gaussian peaking at 18h) |
| `ENTITY_PREFIX` | `custom` | Fallback prefix for extra entities beyond the built-in catalog names |

### Instance & Control

| Variable | Default | Description |
|---|---|---|
| `INSTANCE_ID` | *(empty)* | Fixed instance ID for all events. If empty (default), a new UUID is generated each time the container starts. Set this to keep the same instance across restarts. |
| `DISABLE_ALL_ANOMALIES` | `0` | Set to `1` to force ALL entities to normal behavior — no anomaly cycles will run. Useful for generating a clean baseline without any outliers. |
| `KEEP_ANOMALIES_ENTITIES` | *(empty)* | Comma-separated list of entity refs that keep generating anomalies **even when** `DISABLE_ALL_ANOMALIES=1`. Lets you produce a clean baseline for most entities while a few keep cycling outliers. Only takes effect when `DISABLE_ALL_ANOMALIES=1`; unknown refs are ignored (logged as a warning). |

### Full versus Incremental Qualification

| Variable | Default | Description |
|---|---|---|
| `QUALIFICATION_PROFILE` | `incremental_ab` | Generates the paired recurring-regime scenario by default; set to `off` to suppress only the two qualification entities |
| `QUALIFICATION_SEED` | `42` | Stable seed shared by the pair |
| `QUALIFICATION_WINDOW_MINUTES` | `1440` | TrackMe calculation-window length; 24 hours covers every `%H` seasonality group |
| `QUALIFICATION_WARMUP_MINUTES` | `10` | Regime A live warmup after historical bootstrap |
| `QUALIFICATION_NEW_REGIME_MINUTES` | `1500` | Regime B duration (25 hours); must exceed the model window |
| `QUALIFICATION_RETURN_MINUTES` | `180` | Regime A comparison period (3 hours) after it returns |
| `QUALIFICATION_REGIME_A_PCT` | `100` | Original regime level |
| `QUALIFICATION_REGIME_B_PCT` | `140` | New regime level |
| `QUALIFICATION_NOISE_PCT` | `2` | Natural range around each regime, from 0 to 25 |
| `QUALIFICATION_START_TIME` | *(empty)* | Optional ISO-8601 timeline start; pin it with `INSTANCE_ID` to continue across container recreation |

### Logging & Debug

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Python logging level |
| `DRY_RUN` | `false` | Generate events without sending to HEC (for testing) |

## Event Format

Each event sent to Splunk looks like:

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

| Field | Description |
|---|---|
| `time` | Unix timestamp |
| `time_human` | Human-readable timestamp |
| `dcount_hosts` | Simulated distinct host count |
| `events_count` | Simulated event volume |
| `ref` | Entity identifier (e.g., `security:linux_secure`) — use this as the entity key in TrackMe |
| `instance_id` | Container run identifier — auto-generated UUID or fixed value from `INSTANCE_ID` config |

Qualification events additionally contain:

| Field | Description |
|---|---|
| `qualification_profile` | `incremental_ab` |
| `qualification_scenario` | `recurring_regime` |
| `qualification_seasonality` | `daily_hour`, matching TrackMe `time_factor=%H` |
| `qualification_pair` | Stable pair identifier |
| `qualification_trackme_mode` | Intended TrackMe configuration: `full` or `incremental` |
| `qualification_phase` | `bootstrap`, `warmup`, `new_regime`, `return_regime`, or `complete` |
| `qualification_regime` | `A` or `B` |
| `qualification_elapsed_minutes` | Minutes since the live scenario began; null during historical bootstrap |

## Entity Types

### Seasonal entities (with day/hour patterns)

Drawn from a built-in catalog of 20 realistic Splunk data source names (e.g., `network:pan:traffic`, `cloud:aws:cloudtrail`, `wineventlog:WinEventLog:System`). Each entity has a unique baseline range and scale factor.

- **Normal** (`NUM_NORMAL`): generates baseline data with realistic day-of-week and hour-of-day seasonality. These entities always produce clean data.
- **Lower outlier** (`NUM_LOWER_OUTLIER`): simulates data drops, resource depletion, or feed failures (metrics reduced by `VARIATION_PCT`%).
- **Upper outlier** (`NUM_UPPER_OUTLIER`): simulates data surges, log storms, or duplicate ingestion (metrics increased by `VARIATION_PCT`%).

If you configure more seasonal entities than the catalog has (17 available after short-cycle entities are reserved), extras use the `ENTITY_PREFIX` fallback naming.

### Flat entities (no seasonality)

Drawn from a catalog of 8 IT ops / metrics collection names (e.g., `metrics:collectd`, `metrics:telegraf`, `itops:snmp:traps`). These produce steady, near-constant volumes regardless of time of day or day of week, with only small natural fluctuations (±5-10%).

- **Normal** (`NUM_FLAT_NORMAL`): steady baseline — like infrastructure monitoring metrics collection.
- **Lower outlier** (`NUM_FLAT_LOWER_OUTLIER`): same flat profile but generates anomalously low values — simulates loss of metrics collectors, network transport failures, or systems going offline.

Flat entities are useful for demonstrating ML outlier detection on KPIs where the TrackMe `time_factor` setting should be set to `none`, since the data doesn't follow time-of-day patterns.

### Behavior-Change Entities (ML Adaptation Demo)

These entities simulate **progressive data onboarding followed by a baseline shift**, a common real-world scenario where volume patterns change over time:

1. **Ramp-up phase** (first ~60 days of backfill): volume grows linearly from 30% to 100% of baseline — simulates a new data source being progressively onboarded
2. **Shift phase** (last ~30 days of backfill + continuous mode): volume jumps to 130% of baseline — simulates the source fully onboarded with slightly higher-than-expected volume

The ML model trains on the full 90-day history (including the ramp), so it sees the recent elevated volume as anomalous. This is the perfect use case for demonstrating **model retraining / training adaptation** in TrackMe — the model needs to be retrained to accept the new normal.

Drawn from the `BEHAVIOR_CHANGE_CATALOG` (default entity: `cloud:gcp:pubsub:audit`). Configure with `NUM_BEHAVIOR_CHANGE`.

### Short-Lived Burst (ML Upper-Bound Inflation)

`metrics:short_burst:bounds_inflation` is a steady seasonal series with **one** unusual spike in the past. After that day the signal returns to the baseline and stays there (no anomaly cycling). A model trained on the history still sees that spike, which can hold the upper bound up and make later upper outliers hard to detect. An optional second window, `SHORT_BURST_LIVE_AT`, can be opened later for a detection-time check. Leave it empty and there is no second spike.

Shape, with the defaults:

1. **Baseline** — same day-of-week and hour-of-day seasonality as the other seasonal entities, with a narrow range (about ±2%) so the noise stays small.
2. **Burst** — centered `SHORT_BURST_OFFSET_DAYS` before generation time (default **37 days**). The window is `SHORT_BURST_DURATION_HOURS` wide (default **24 hours**). Cosine ramps of `SHORT_BURST_RAMP_HOURS` (default **2 hours**) rise and fall inside that day, and the middle holds at `SHORT_BURST_MULTIPLIER` (default **5**, about 5× the baseline).
3. **After the burst** — multiplier returns to 1. Continuous generation is normal.

The spike is part of backfill, not of the live anomaly cycle. Leave `INSTANCE_ID` empty so backfill runs; a fixed instance id skips history and the spike is not written. Keep `BACKFILL_DAYS` at 90 (the floor is 60 while `NUM_SHORT_BURST` is enabled) so the spike sits inside a 60–90 day training window. Set `NUM_SHORT_BURST=0` to omit the entity without changing the others. `DISABLE_ALL_ANOMALIES` does not remove the spike: that switch only stops anomaly cycling, and this entity does not cycle.

Because the series is seasonal, use the default time factor (day-of-week and hour-of-day). A fresh run after this code is present:

```bash
# .env: leave INSTANCE_ID empty
# BACKFILL_DAYS=90
# NUM_SHORT_BURST=1
# SHORT_BURST_OFFSET_DAYS=37
# SHORT_BURST_DURATION_HOURS=24
# SHORT_BURST_RAMP_HOURS=2
# SHORT_BURST_MULTIPLIER=5
docker compose up -d --build
```

`docker compose restart` does not reload `.env`. Use `docker compose up -d` after config edits, and `--build` when `ml_gen.py` changed. Startup logs name the entity and the UTC time the spike is centered on. Search for it with `ref=metrics:short_burst:bounds_inflation`. In a last-60-days view the spike is about 5–6 weeks back; points after that day follow the steady seasonal baseline.

#### Live burst

Set `SHORT_BURST_LIVE_AT` to the UTC instant the extra window **opens** (for example `2026-12-05T14:00:00Z`). The window lasts `SHORT_BURST_LIVE_DURATION_HOURS` (default 24) and plateaus at `SHORT_BURST_LIVE_MULTIPLIER` (default 5). The edges are the same cosine ramps as the historical spike (`SHORT_BURST_RAMP_HOURS`). A naive timestamp is read as UTC. Where the two windows overlap, the higher multiplier is used.

Put the live window in continuous generation, after backfill, when the check is a fresh burst the model has not trained on. A timestamp inside the backfill range is written into history with the historical spike. Startup logs the UTC start and end. `DISABLE_ALL_ANOMALIES` does not remove either spike.

To add the live window to a dataset that already exists, set `INSTANCE_ID` to that run’s id (so backfill is not repeated) and set `SHORT_BURST_LIVE_AT` in the future. A live window that is already over is not rewritten when backfill is skipped.

#### QUA runbook: robust training (trackme-app#4312)

Use `metrics:short_burst:bounds_inflation` to check that a short past burst no longer inflates outlier bounds, and that a fresh burst is still flagged. Model it with the default seasonal time factor (day-of-week and hour-of-day). `dcount_hosts` is the narrow series (baseline about 500 before seasonality).

**Baseline.** Leave `INSTANCE_ID` empty so backfill runs, keep `BACKFILL_DAYS` at 90 (60 is the floor), and leave `SHORT_BURST_LIVE_AT` empty. The historical spike is one 24-hour, about 5× day, centered 37 days before generation, with 2-hour cosine ramps. After that day the generator stays on the seasonal baseline.

**Before robust training.** With `splk_outliers_robust_training=0`, or the model field `robust_training=off`, the fit includes that day. Upper bounds on the burst’s weekday and hours stay high, on the order of the spike. A study of this 5× / 24-hour shape saw bounds near 6× the seasonal level. Points after the spike sit on the baseline and are not upper outliers, and a later upper outlier is hard to flag because the bound is already up at the old spike.

**After robust training.** Set `splk_outliers_robust_training=1` and leave the model at `robust_training=inherit`, or set the model to `on`. The change applies on the next scheduled retrain. The short past burst is masked. Affected slots should land within about 5% of the same model with that day excluded by hand (the study saw the bound fall from about 6× to about 1.3×). A point about 50% above the seasonal baseline is an upper outlier again. Setting the switch back to off and retraining restores the previous bounds.

**Live burst check.** After that model exists, schedule one fresh window that training has not seen:

```bash
# .env: keep the historical spike, and pin the instance if backfill already ran
# INSTANCE_ID=<id from the first run>
# SHORT_BURST_LIVE_AT=2026-12-05T14:00:00Z
# SHORT_BURST_LIVE_DURATION_HOURS=24
# SHORT_BURST_LIVE_MULTIPLIER=5
docker compose up -d --build
```

Score the entity while the window is open. The fresh 5× burst should be flagged as an upper outlier at detection time. Robust training leaves a past spike out of the fit; it should not hide a burst that is happening now.

Opt-in auto-exclusion is a separate switch (`auto_exclusions`, off by default). With it on, the next training pass should exclude the scored window (source feedback) so the new spike does not inflate the bounds. Windows longer than `auto_exclusion_max_hours` (72) are not taken, so keep the live duration at or under 24 hours for this check. With auto-exclusion left off, the burst is still detected, and the following retrain is the robust-training check above.

### Full versus Incremental Qualification

The `incremental_ab` profile is enabled by default and adds this controlled
pair. Set `QUALIFICATION_PROFILE=off` to suppress the pair without changing any
other entity:

| Entity ref | TrackMe model setting |
|---|---|
| `qualification:recurring-regime:full` | `full` |
| `qualification:recurring-regime:incremental` | `incremental` |

The two entities receive **exactly the same `dcount_hosts` and
`events_count` at every timestamp**. Their sample is derived from a stable hash
of the timestamp, pair, and `QUALIFICATION_SEED`, so entity ordering, container
randomness, and the selected seasonality mode cannot bias the comparison. The
only experimental variable should be the TrackMe training mode.

Both entities follow the same daily hour-of-day curve. Weekday multipliers are
deliberately excluded from this pair, making `%H` the exact TrackMe seasonality
factor rather than an approximation of the generated pattern.

The default 28-hour, 10-minute live timeline is:

```text
historical seasonal A    10m A warmup       25h regime B        3h return A
A by hour ...         | A A A ...        | B by hour ...     | A by hour ...
                      ^ train both         ^ keep training     ^ compare memory
```

Regime B lasts longer than the 24-hour TrackMe calculation window, so every
hourly group receives regime B. Repeated full training eventually sees only B
for all 24 groups and replaces its former view of A. Incremental training
refits each group from its bounded retained sample, which still contains
observations from A. When A returns, the paired models expose the practical
difference between recent-window replacement and retained historical memory
without ignoring the seasonality seen in typical deployments.

#### Qualification runbook

1. Start a fresh generator with at least:

   ```dotenv
   QUALIFICATION_PROFILE=incremental_ab
   QUALIFICATION_WINDOW_MINUTES=1440
   GENERATION_INTERVAL=60
   BACKFILL_INTERVAL=60
   ```

2. Discover both entities in the same TrackMe tenant and create native
   `TrackMeNativeDensityFunction` models stored in KV Store. Use identical
   settings: `kpi_span=1m`, `time_factor=%H`,
   `period_calculation=-24h`, and `period_calculation_latest=-1m`.
3. Set the first model to `full` and the second to `incremental`. Do not use
   legacy MLTK models: incremental training is intentionally unsupported for
   them.
4. During `warmup`, train both models once. Continue scheduled or manual
   training on the same cadence for both models through `new_regime`.
5. At `return_regime`, train both models and compare their bounds and anomaly
   decisions over the paired values. The full model should reflect recent B;
   the incremental model should retain evidence of A as well as B.
6. Exercise rollback by bulk-editing the incremental entity's model to `full`
   and retraining it. This should perform a standard full refit and clear its
   incremental state.

Generator logs announce each transition once:

```text
QUALIFICATION CHECKPOINT pair=recurring_regime_01 phase=warmup regime=A
QUALIFICATION CHECKPOINT pair=recurring_regime_01 phase=new_regime regime=B
QUALIFICATION CHECKPOINT pair=recurring_regime_01 phase=return_regime regime=A
QUALIFICATION CHECKPOINT pair=recurring_regime_01 phase=complete regime=A
```

Use the event metadata to inspect the live phase:

```spl
index=mlgen qualification_pair=recurring_regime_01
| stats latest(qualification_phase) as phase
        latest(qualification_regime) as regime
        latest(qualification_elapsed_minutes) as elapsed_minutes
        by qualification_trackme_mode
```

This equality check must return no rows:

```spl
index=mlgen qualification_pair=recurring_regime_01
| stats dc(qualification_trackme_mode) as roles
        dc(dcount_hosts) as host_variants
        dc(events_count) as event_variants
        by _time qualification_pair
| where roles != 2 OR host_variants != 1 OR event_variants != 1
```

For a fresh run, leave `INSTANCE_ID` and `QUALIFICATION_START_TIME` empty. The
historical A bootstrap is generated first and the live timeline starts only
after backfill completes. If the container must be recreated without restarting
the scenario, pin both values; otherwise a fixed instance with no start time
intentionally starts a new timeline and logs a warning.

### Short-Cycle Entities (Daily Anomaly/Recovery)

Three entities are hardcoded with **short anomaly cycles** that repeat once per day. These are ideal for live demos where you need to see anomaly detection and recovery within hours:

| Entity | Anomaly | Normal | Behavior |
|---|---|---|---|
| `web:access_combined` | 2h | 22h | Lower outlier |
| `cloud:mscs:azure:eventhub` | 1h | 23h | Lower outlier |
| `endpoint:XmlWinEventLog:Microsoft-Windows-Sysmon/Operational` | 4h | 20h | Lower outlier |

These start in anomaly immediately after backfill and cycle daily (anomaly → normal → anomaly...). They are always included regardless of `NUM_*` settings, and are separate from the regular seasonal outlier entities which have longer cycles.

## Anomaly Cycling

Outlier entities don't generate anomalies permanently — they automatically cycle between **anomaly** and **normal** phases to simulate realistic incident lifecycles:

1. After backfill completes, **all outlier entities start in anomaly immediately**
2. The anomaly lasts for a duration from `ANOMALY_DURATIONS` (default: 12, 24, or 48 hours) — or the fixed short-cycle duration
3. The anomaly resolves and they return to **normal** for a duration from `NORMAL_DURATIONS` (default: 48, 72, 96, or 168 hours) — or `24 - anomaly_hours` for short-cycle entities
4. The cycle repeats indefinitely

This reproduces real-world scenarios where issues occur, get addressed, the entity returns to a healthy state, and eventually another incident happens.

During **backfill**, outlier entities generate normal data to ensure a clean ML training baseline. The short-burst entity still writes its single historical spike during backfill; that spike is a fixed window in the past, not an anomaly cycle.

Set `DISABLE_ALL_ANOMALIES=1` to force all entities to normal behavior — useful for generating pure training data.

To keep anomalies running for a chosen subset while everything else stays clean, combine `DISABLE_ALL_ANOMALIES=1` with `KEEP_ANOMALIES_ENTITIES`, a comma-separated list of entity refs to exempt. For example, `KEEP_ANOMALIES_ENTITIES=cloud:aws:cloudtrail,web:access_combined` keeps those two cycling outliers while all other entities generate a clean baseline.

## Instance ID

The `instance_id` field identifies a container run:

- **Auto-generated** (default): a new UUID is created each time the container starts. Restarting the container creates fresh entities in TrackMe. A full backfill is performed on startup.
- **Fixed** (`INSTANCE_ID=<value>`): the same value is used across restarts. **Backfill is automatically skipped** since the historical data already exists in Splunk from the previous run. Useful when you want to preserve entity continuity in TrackMe.

A typical workflow is to let the first run auto-generate an `instance_id`, copy it from the logs, then pin it in `.env` for subsequent restarts (so you keep the same entities without re-backfilling).

In TrackMe, `instance_id` is used in the Flex Objects tracker formula to create unique entities per run (e.g., `object = "demo" . ":" . instance_id . ":" . ref`).

## Seasonality Patterns

The generator simulates realistic data patterns for seasonal entities:

- **Day-of-week**: Monday is peak (1.0x), weekdays taper slightly, Saturday (0.7x) and Sunday (0.6x) are lowest
- **Hour-of-day** (two modes):
  - `curve`: sine wave peaking at noon — good for business-hours patterns
  - `stdev`: Gaussian peaking at 18h — good for end-of-day batch patterns

Flat entities skip all seasonality — they produce steady volumes around their baseline.

## HEC Resilience

The generator is designed to survive HEC failures:

- **Retry with exponential backoff**: failed sends are retried up to 5 times with 2s / 4s / 8s / 16s / 32s delays
- **Graceful degradation**: if all retries fail, events are dropped with a warning and the generator continues running
- **No crash on network errors**: connection refused, timeouts, and HTTP errors are all handled
- **Graceful shutdown**: SIGTERM/SIGINT triggers a clean shutdown with queue drain

## Splunk Setup

Ensure Splunk is configured to receive the data:

1. Create the target index (default: `mlgen`)
2. Configure an HEC token with access to the target index
3. Splunk will auto-parse the `_json` sourcetype and extract fields at search time

## License

Copyright 2026, TrackMe Limited, U.K. All rights reserved.
