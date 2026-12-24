# Analysis

What HealthLog computes, when it runs, and how to recompute it. The statistical
methods and their rationale are in [`ARCHITECTURE.md`](ARCHITECTURE.md).

## What it computes

The nightly pipeline writes **findings** to the database, ready to query or chart
in any dashboard tool:

- **Lagged correlations** between metrics (Spearman, lags 0–3 days, both
  directions), filtered with a Benjamini–Hochberg false-discovery-rate control
  so you see signal, not noise.
- **Anomalies** — robust rolling median + MAD z-scores that flag days a metric
  drifts well outside its recent normal range.
- **Trends & seasonality** — STL/MSTL decomposition with a weekly and (with ≥2
  years of history) an annual seasonal component, plus a trend slope.
- **Recovery early-warning** — a composite alert when HRV runs low *and* resting
  heart rate runs high at the same time.
- **Sleep insights** — sleep efficiency and consistency (rolling variability of
  duration and bedtime).
- **Training load** — workouts become daily-load series (HR-based Banister TRIMP
  and active-energy; optionally split per sport), so their lagged effect on
  recovery and sleep falls out of the correlation engine, plus an ACWR
  (acute:chronic) load-spike / detraining alert — overall and, with a type map,
  per sport. When the export carries an intra-workout HR series, a zone-based
  **Edwards TRIMP** (`workout_edwards`) runs in parallel and resolves intervals
  that the single-average Banister load smooths over. HR_max/zone weighting
  sharpen with an optional `profile` (see [`config.yaml`](configuration.md#tunables-profile--notifications-configyaml)).

All statistics run on the server; only the optional LLM narration is intended
for a separate machine. The full method list and tuning live in [`docs/ARCHITECTURE.md`](ARCHITECTURE.md).

## Analysis schedule

The scheduler runs the statistical analysis nightly — `ANALYSIS_CRON`, a 5-field
cron expression interpreted in `TZ`, default `30 3 * * *` (03:30 local time). A
missed slot is caught up automatically: if the container was down when the slot
passed (host reboot, update), the analysis runs once at the next start instead
of silently skipping a day. To recompute the findings on demand:

```bash
docker exec healthlog healthlog analyze
```

A lightweight **intraday refresh** additionally recomputes just the stress +
Body-Battery timeline over the last two days — so *today* appears in the Overview
dashboard's Stress & Body Battery section shortly after each HAE sync instead of
after the next nightly run.
Schedule: `INTRADAY_CRON`, default `15 * * * *` (hourly at :15); set it to
`off` to disable. It computes no findings and sends no notifications.

Before trusting the findings, run a read-only data-quality audit — it reports the
latest findings snapshot, per-metric coverage (flagging core metrics with no data or
below the ~6-week `analysis.min_overlap` floor), units that diverge from canonical,
workout names that map to no canonical sport (map them via `workouts.type_map`),
whether `TZ` matches the UTC offsets Health Auto Export stamps on your data, and
whether new data is still arriving (the last new payload and the newest data point,
flagged when older than `freshness.max_age_hours`, default 24), and minutes stored
twice: off-minute buckets left by *Since Last Sync* next to whole-minute ones, and
minutes kept both unnamed and under a device name after switching *Enable iOS 27
Sources* (two device names in one minute are normal and not flagged), and sleep
sessions whose aggregated window holds a merged nap (see [*Sleep export*](iphone-export.md#sending-data-from-your-iphone)):

```bash
docker exec healthlog healthlog audit
```

Workout types are resolved when a workout is ingested. After you extend
`workouts.type_map` (or an update maps more names), recompute them so the dashboards
regroup past workouts (idempotent; `--dry-run` lists the changes):

```bash
docker exec healthlog healthlog rederive-workout-types
```

Zone-based (Edwards) training load needs the intra-workout HR series; check whether
the raw archive carries it:

```bash
docker exec healthlog healthlog check-workout-hr
```

New ingests extract it automatically. For workouts ingested *before* this feature,
replay it from the raw archive once (idempotent):

```bash
docker exec healthlog healthlog rederive-workout-hr
```

Apple Health **State of Mind** entries (momentary emotions and daily moods,
logged on the iPhone or Watch) are stored too: add one more REST API automation
like the Workouts one with Data type **State of Mind**, and the entries land in the
`state_of_mind` table (§4.11 of the architecture doc) and show up in the collapsed
**Mood (State of Mind)** row of the Overview dashboard. For payloads archived before
this feature, replay them once (idempotent):

```bash
docker exec healthlog healthlog rederive-state-of-mind
```

Apple Health **symptoms** and **medications** (iOS 26) work the same way: add one REST
API automation each with Data type **Symptoms** / **Medications** (German UI: *Symptome* /
*Medikamente*). Entries land in the `symptoms` and `medication_doses` tables with their
localised names, severities and statuses mapped to canonical values (§4.12 of the
architecture doc); unrecognised values are kept as-is. For payloads archived earlier, or
after an update that recognises more values, replay them once (idempotent):

```bash
docker exec healthlog healthlog rederive-symptoms
docker exec healthlog healthlog rederive-medications
```

Apple Watch **heart rate notifications** (high, low and irregular rhythm alerts) and
**ECG** recordings are two more HAE data types, each with its own automation (Data type
**Heart Rate Notifications** / **ECG**). Notifications land in `heart_rate_notifications`
with the heart-rate samples behind each alert summarised; ECGs land in `ecg_recordings`
as a summary only (classification, average heart rate), never the voltage waveform.
For payloads archived earlier, replay them once (idempotent):

```bash
docker exec healthlog healthlog rederive-heart-notifications
docker exec healthlog healthlog rederive-ecg
```

## Stress score

HealthLog derives a Garmin-style **stress score** (0–100) and intraday timeline
from the heart-rate elevation above your personal resting baseline — visualised
in the **Stress & Body Battery** section of the Overview Grafana dashboard and
calibrated with HRV. Activity is gated
out twice: logged **workouts** and, with per-minute **Step Count** data, minutes
of everyday movement (`stress.active_steps_per_min`, default 60 steps/min — a
brisk walk elevates the heart rate without being psychological stress). It is a
*proxy* from the data Apple Health exports: HAE ships no beat-to-beat RR
intervals, so it is **not** the Garmin/Firstbeat value and is only meaningful
relative to your own baseline. It needs **Time grouping = minutes** for the
**Heart Rate** (and ideally **Step Count**) metric — either on the whole
Health-Metrics export or via the [split-automation option](iphone-export.md#sending-data-from-your-iphone) — for a usable
timeline.

The nightly analysis recomputes a trailing window (`stress.window_days`, default
90). Rebuild the full history — e.g. after the first backfill, or after switching
the export to minute grouping — with (idempotent):

```bash
docker exec healthlog healthlog rederive-stress            # full history
docker exec healthlog healthlog rederive-stress --days 30  # only the last 30 days
```

Tunables live under `stress.*` in `config.yaml` (zones, HRV weight, alert
threshold — see `config.example.yaml`); set `stress.enabled: false` to turn it off
(together with `body_battery.enabled: false` — the battery builds on the stress
timeline, and the combination is validated at config load).

## Body Battery

Building on the stress score, HealthLog derives a Garmin-style **Body Battery** — a
0–100 **energy reserve** integrated over the day: stress and workouts drain it, calm
rest and (above all) sleep charge it. It shares the Overview dashboard's Stress &
Body Battery section and the same
**Time grouping = minutes** requirement, and it is a *proxy on a proxy* — read
relative to your own baseline, **not** a Garmin value. There is no hard-coded
overnight reset: sleep re-anchors the battery each night (clamped at 100), so the
level you wake with reflects your sleep quality.

The nightly analysis recomputes a trailing window (`body_battery.window_days`,
default 90) right after the stress pass. Rebuild the full history — after a backfill
or a config change — with (idempotent), running it **after** `rederive-stress`, since
the battery reads the freshly recomputed stress timeline:

```bash
docker exec healthlog healthlog rederive-body-battery            # full history
docker exec healthlog healthlog rederive-body-battery --days 30  # only the last 30 days
```

The energy-neutral stress level — below it awake rest charges, above it drains — is
**auto-calibrated** by default: each run derives it from your own stress distribution
over the trailing weeks (the derived value is logged), so the battery doesn't pin at
0 or 100 just because your personal baseline sits low or high. Set `body_battery.neutral`
to a number to pin it explicitly.

Tunables live under `body_battery.*` in `config.yaml` (charge/drain rates, neutral
level, alert threshold — see `config.example.yaml`); set `body_battery.enabled: false`
to turn it off. It requires `stress.enabled` (the battery integrates the stress
timeline) — disabling only stress is rejected at config load.
