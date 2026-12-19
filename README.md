<h1>
  <img src="https://raw.githubusercontent.com/anym001/healthlog/HEAD/assets/icons/icon-192.png" alt="" width="42" height="42" align="top">
  HealthLog
</h1>

[![Tests](https://img.shields.io/github/actions/workflow/status/anym001/healthlog/test.yml?label=Tests)](https://github.com/anym001/healthlog/actions/workflows/test.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://github.com/anym001/healthlog/blob/HEAD/LICENSE)
[![Release](https://img.shields.io/github/v/release/anym001/healthlog?label=Release)](https://github.com/anym001/healthlog/releases)
[![GHCR](https://img.shields.io/badge/GHCR-healthlog-2496ED?logo=docker&logoColor=white)](https://github.com/anym001/healthlog/pkgs/container/healthlog)

Self-hosted, privacy-first analysis of your **Apple Health** data — correlations,
anomalies, trends and seasonality, all on your own hardware. No cloud, no
telemetry, nothing leaves your network.

Data flows from **Health Auto Export** (HAE) on your iPhone → a FastAPI ingest
endpoint → **TimescaleDB**. A nightly job writes statistical findings back into
the database, ready to chart in **Grafana** (dashboards included) or any tool you
like. An optional local LLM (Ollama) can turn the findings into a written weekly
report.

**What you'll need:** a machine that runs Docker (a NAS, an Unraid box, a home
server), an iPhone with the **Health Auto Export** app, and a TLS reverse proxy
in front of the ingest endpoint. Everything else ships in the image.

> The full design and rationale live in [`docs/ARCHITECTURE.md`](https://github.com/anym001/healthlog/blob/HEAD/docs/ARCHITECTURE.md).

## Contents

- [How it works](#how-it-works)
- [What it computes](#what-it-computes)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Image](#image)
- [Sending data from your iPhone](#sending-data-from-your-iphone)
- [Bulk backfill (full history)](#bulk-backfill-full-history)
- [Analysis schedule](#analysis-schedule)
- [LLM narration](#llm-narration)
- [Configuration](#configuration)
- [Operations](#operations)
- [Reverse proxy](#reverse-proxy)
- [Logging](#logging)
- [Metrics](#metrics-optional)
- [Development](#development)
- [License](#license)

## How it works

```
iPhone — Health Auto Export (nightly JSON POST)
        │  HTTPS + X-Ingest-Token  (reverse proxy / TLS)
        ▼
healthlog container  (s6-overlay: uvicorn + scheduler)
        │
        ├─ POST /api/ingest  → archive raw payload → parse → idempotent upsert
        └─ scheduler         → nightly analysis → findings
        ▼
TimescaleDB  ───────────────►  dashboard of your choice (Grafana, …)
   (raw samples + findings)
```

The container runs the ingest API and the nightly analysis under PUID/PGID with a
`/config` volume (the Unraid convention), migrating the database on start. Two
guarantees matter day to day: unknown Apple Health metrics are accepted
automatically — you never update anything to start tracking something new — and
every export is de-duplicated server-side, so re-sending an overlapping sync
never double-counts. Raw payloads are archived verbatim. The *why* behind all of
this is in [`docs/ARCHITECTURE.md`](https://github.com/anym001/healthlog/blob/HEAD/docs/ARCHITECTURE.md).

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
  sharpen with an optional `profile` (see below).

All statistics run on the server; only the optional LLM narration is intended
for a separate machine. The full method list and tuning live in [`docs/ARCHITECTURE.md`](https://github.com/anym001/healthlog/blob/HEAD/docs/ARCHITECTURE.md).

## Requirements

- Docker (or Podman)
- A reverse proxy with TLS in front of the ingest endpoint (HAE posts over the
  internet) — see [Reverse proxy](#reverse-proxy)
- An iPhone with the **Health Auto Export** app

## Quick start

HealthLog needs a TimescaleDB/Postgres database and the app container. The
fastest way is the Compose file shipped in this repo; plain `docker run` works
too (e.g. on Unraid, where each container is a template).

### Option A — Docker Compose (recommended)

Grab [`docker-compose.yml`](https://github.com/anym001/healthlog/blob/HEAD/docker-compose.yml) and
[`.env.example`](https://github.com/anym001/healthlog/blob/HEAD/.env.example) from this repo (or clone it), then:

```bash
cp .env.example .env
# edit .env: set POSTGRES_PASSWORD and INGEST_SECRET (openssl rand -hex 32)
docker compose up -d
```

That starts TimescaleDB (with a healthcheck the app waits for) and HealthLog,
with `./config` mounted at `/config`. Every optional knob (`TZ`, `PUID`/`PGID`,
a pinned image version, …) is a commented line in `.env.example`.

### Option B — plain `docker run`

**1. Create the network and start TimescaleDB:**

```bash
docker network create health

docker run -d \
  --name healthlog-db \
  --network health \
  -e POSTGRES_USER=healthlog \
  -e POSTGRES_PASSWORD=change-me-strong \
  -e POSTGRES_DB=healthlog \
  -e TIMESCALEDB_TELEMETRY=off \
  -v /mnt/user/appdata/healthlog-db:/var/lib/postgresql/data \
  --restart unless-stopped \
  timescale/timescaledb:VERSION   # the exact tag from docker-compose.yml — see Operations
```

**2. Start HealthLog** once the database is up:

```bash
docker run -d \
  --name healthlog \
  --network health \
  -p 8000:8000 \
  -e DATABASE_URL='postgresql+psycopg://healthlog:change-me-strong@healthlog-db:5432/healthlog' \
  -e INGEST_SECRET='replace-with-a-long-random-string' \
  -e TZ=Europe/Vienna \
  -e ANALYSIS_CRON='30 3 * * *' \
  -e PUID=1000 -e PGID=1000 \
  -v /mnt/user/appdata/healthlog:/config \
  --restart unless-stopped \
  ghcr.io/anym001/healthlog:latest
```

The password in `DATABASE_URL` must match `POSTGRES_PASSWORD` above; `INGEST_SECRET`
is any long random string (`openssl rand -hex 32`); `PUID`/`PGID` own `/config` on
the host (Unraid: `99` / `100`). See [Configuration](#configuration) for every variable.

### Check health

```bash
curl -fsS http://localhost:8000/api/health     # → {"status":"ok","version":"X.Y.Z"}
```

The endpoint verifies database connectivity, so `ok` means the whole stack is up;
the image's Docker `HEALTHCHECK` probes it too, so `docker ps` shows `(healthy)`
once ingest is ready. The database has no published port — put a TLS reverse proxy
in front of the `healthlog` container before pointing HAE at it (see
[Reverse proxy](#reverse-proxy)).

### Visualise with Grafana (optional)

The analysis writes its results to the database, so chart them with whatever you
prefer — Grafana, Metabase, a notebook, plain SQL. Attach that tool to the same
Docker network as the database and point it at the DB container (`healthlog-db`
in both the Compose and `docker run` setups). The repo ships
ready-made **Grafana dashboards** — import them once by hand, or (recommended)
let Grafana **provision** the datasource and dashboards straight from a checkout
of this repo, so updates arrive with a `git pull`. With Compose, the optional
`grafana` service does the latter (`docker compose --profile grafana up -d`). All
paths are described in
[`grafana/README.md`](https://github.com/anym001/healthlog/blob/HEAD/grafana/README.md).

## Image

Published to the **GitHub Container Registry (GHCR)** and mirrored to
**Docker Hub** — pull from whichever you prefer, the images are identical:

```bash
docker pull ghcr.io/anym001/healthlog:<tag>
docker pull anym001/healthlog:<tag>          # Docker Hub mirror
```

| Tag | Source | Purpose |
|---|---|---|
| `:X.Y.Z` | Release tag on `main` | **Production** — fixed version; update when ready |
| `:latest` | Latest release | Tracks the newest production release |
| `:dev` | Latest `dev` state | **Maintainers only** — pre-production/staging |

**Recommendation:** pin production to a fixed `:X.Y.Z` tag so a new release does
not silently update your instance, and rollback is just pointing back to the old
tag.

## Sending data from your iPhone

In **Health Auto Export**, create a **REST API** automation that POSTs to
`https://<your-host>/api/ingest`. See the app's own
[REST API automation guide](https://help.healthyapps.dev/de/health-auto-export/automations/rest-api/)
for where each setting lives; the table below maps them to what this endpoint
expects.

> **Do the one-time [bulk backfill](#bulk-backfill-full-history) first**, *then*
> enable the automation. A multi-year first export is too large for the HTTP
> endpoint, and an hourly automation started on an empty database only carries
> the last day or two, never your full history.

| Setting | Value | Why |
|---|---|---|
| Automation type | **REST API** | |
| URL | `https://<your-host>/api/ingest` | the ingest endpoint |
| Header | key `X-Ingest-Token`, value `<INGEST_SECRET>` | authentication (the exact `INGEST_SECRET` env value) |
| Timeout | `60` | |
| Data type | **Health Metrics** | workouts need a second automation (below) |
| Health metrics | *All* is fine | unknown metrics are accepted and auto-registered as `secondary` |
| Export format | **JSON** | CSV is **not** parsed |
| Export version | **v2** | the parser targets HAE v2 payloads |
| Aggregate Data | **on** | drastically reduces payload size; with it off, sleep arrives as per-stage segments, which HealthLog folds into nights too. For sleep itself, off is more exact — see *Sleep export* below |
| Time grouping | **minutes** | the daily analyses only need a daily grid, but the **Stress** timeline (§ Grafana) reads per-minute heart-rate buckets — hourly grouping gives it only ~24 points/day. Only **Heart Rate** actually needs minutes; see the split-automation option below |
| Batch Requests | **off** | deltas are small; large one-offs go through the backfill CLI instead |
| Date range | **Default** | HAE's label for *the previous day and today up to the run time*. Re-sending yesterday catches data that reaches HealthKit late (Apple Watch readings synced after a delay, sleep stages written after waking); the re-sent buckets land on the same whole-minute timestamps, so ingest dedups them. **Do not use *Since Last Sync*** — see below |
| Sync cadence | **every 1 hour** | plenty — the analysis runs nightly (`ANALYSIS_CRON`); 5-minute syncs work but are overkill |
| *Use Localized Units* | **off** | HealthLog normalises units itself; localized units only get flagged |

> **Why not *Since Last Sync*?** It sends only the readings timestamped after
> the previous run. A reading the Watch syncs to the iPhone later than that —
> common — is never sent, and daily totals (steps, energy, distance) come out
> silently low, by thousands of steps on some days. Its per-minute buckets are
> also stamped from the export's start second (`10:42:18`) rather than the whole
> minute (`10:42:00`), so a later *Default* or manual export of the same minutes
> does not dedup against them: switching over, or backfilling across synced days,
> stores those minutes twice. If you used it, re-import the affected range from a
> manual export (see [Bulk backfill](#bulk-backfill-full-history)) after removing
> the off-minute rows ([#147](https://github.com/anym001/healthlog/issues/147)).

**iOS 27 sources:** with HAE's *Enable iOS 27 Sources* (Browse → Sources →
Source Information), every reading names its device — `Apple Watch`, `iPhone`,
or `Apple Watch|iPhone` for a reading both contributed to — instead of arriving
as one unnamed stream. A minute's total is split between the devices that
contributed to it (one minute can hold rows from several), so a day's total is
spread over several sources; HealthLog's daily aggregates add all
sources of a metric, which is what keeps these totals whole. **Switching the
setting on or off doubles the overlap day(s):** the next *Default* run re-sends
the previous day under the new source names, so those minutes are stored twice
(once unnamed, once per device) until the extra rows are removed
([#147](https://github.com/anym001/healthlog/issues/147)).

Make sure **Sleep Analysis**, **Heart Rate Variability**, **Resting Heart
Rate**, **Heart Rate** and **Step Count** are among the selected metrics — they
drive the sleep, consistency, recovery-alert and stress findings (per-minute
steps additionally gate everyday movement out of the stress score).

**Smaller payloads (optional):** minute grouping is only consumed for
**Heart Rate** and **Step Count** (the Stress/Body-Battery timeline and its
movement gating); every other metric is aggregated to a daily grid anyway. To
trim payload size you can split the Health-Metrics export into **two
automations** with the same settings: one with *only* Heart Rate + Step Count at
**Time grouping = minutes**, and one with all remaining metrics at **hours**.
Keep the metric sets **disjoint** — deselect Heart Rate and Step Count from the
hourly automation. Ingest dedups on `(metric, time, source)`, so a metric
exported by both automations collides where the bucket times coincide (the :00
bucket flip-flops between a minute value and the whole-hour aggregate, and a
sum metric like steps double-counts on the minutes in between) — the sets must
not overlap.

**Sleep export (recommended):** with *Aggregate Data* on, HAE sends one sleep
summary per day, from the first asleep moment to the last. A nap a few hours after
waking is folded into the night: a 7.0 h night ending at 06:05 plus a 1.0 h nap
becomes one 8.0 h "night" ending at 13:50, and no reader can split it again
(efficiency drops, the Body Battery would charge all morning). Per-stage segments
carry exact times, and HealthLog splits them into separate sleep periods wherever
the gap exceeds 3 h. So export sleep from its own automation with the same settings
as above, changing only:

| Setting | Value | Why |
|---|---|---|
| Health metrics | **Sleep Analysis** only | deselect it from the main automation, so the two don't send the same nights |
| Aggregate Data | **off** | per-stage segments with exact times — a few dozen points per night |

Either shape is safe to mix during the switch: a night from segments replaces an
overlapping aggregated one, never the other way round. A night re-sent by a later
sync (still in progress at the earlier one) replaces the shorter capture as well.
Past aggregated nights stay as they are; the Body Battery cuts their window to the
recorded sleep + awake time, and `healthlog audit` counts how many hold a merged nap.

**Workouts (optional):** the Health-Metrics automation does not include workouts.
To capture them, add a **second** REST API automation with the **same settings as
above**, changing only these:

| Setting | Value | Why |
|---|---|---|
| Data type | **Workouts** | makes it a workout export |
| Include Workout Metrics | **on** | delivers the intra-workout HR series — required for zone-based Edwards TRIMP |
| Include Route Data | **on** for the route map | stores the GPS track of outdoor workouts for the route map in the Training dashboard's Workout Detail section. Leave **off** to keep payloads smaller and location out of the database — everything except that map works without it |
| Time grouping | **minutes** | per-minute HR buckets are the shape the Edwards parser expects |

The nightly analysis folds workouts in as daily training-load series (TRIMP /
active-energy) for correlation and ACWR findings; set a `profile` in `config.yaml`
to sharpen the HR-based load. With **Include Workout Metrics** on, a zone-based
**Edwards TRIMP** series (`workout_edwards`) runs in parallel (self-gating off
when no HR series is present). **Include Route Data** stores the GPS track for the
dashboard's route map only — the analysis never uses location.

To confirm data is arriving, trigger a **Manual Export** and check the logs for
an `ingest.stored …` audit line. For a push confirmation, temporarily set
`notify.events: [ingest, analysis, findings]` and `notify.level: always` in
`config.yaml` (see [Notifications](#notifications)).

## Bulk backfill (full history)

A multi-year first export exceeds the HTTP endpoint's limits (`MAX_PAYLOAD_BYTES`,
proxy timeout). Export the full history from HAE to JSON file(s), copy them into the
`import/` folder under `/config` (created on first start), and run the backfill CLI —
same parse/store pipeline as the endpoint, idempotent, so re-running is safe:

```bash
# Inspect first (parses + reports counts, writes nothing):
docker exec healthlog healthlog backfill --dry-run /config/import

# Then import a directory of *.json (or pass individual files):
docker exec healthlog healthlog backfill /config/import
```

**Check the export before importing.** HAE's *Manual Export* keeps its own
*Select Health Metrics* selection, separate from the automation's, so an export
that carries only sleep is easy to make by accident. The dry-run prints counts
per data type (`metrics=… sleep=… workouts=…`): a multi-week export should show
tens of thousands of `metrics` rows. Export with the automation's *Summarize
Data* and *Time Grouping* (minutes), so the buckets line up with what the
automation sends and re-sent minutes dedup instead of stacking.

Each file is committed on its own; identical re-posts are skipped by content
hash. An export too large to archive in one piece (Postgres caps a single `jsonb`
value at 256 MB — e.g. per-second step/energy samples) is split automatically into
smaller pieces, each archived and committed separately; re-runs stay a no-op.
Sleep works with either export shape: one summary per night (*Aggregate Data* on)
or per-stage segments (off), which are folded into one night per sleep period.
Afterwards the nightly HAE automation takes over with deltas.

Older HealthLog versions dropped unaggregated sleep segments silently. If your
archive holds such an export, rebuild the sleep sessions from it once (idempotent;
a fuller night already stored is never downgraded):

```bash
docker exec healthlog healthlog rederive-sleep
```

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
sessions whose aggregated window holds a merged nap (see *Sleep export*):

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
Health-Metrics export or via the split-automation option (above) — for a usable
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

## LLM narration

HealthLog can turn the current findings snapshot into a written health report via a
**local** LLM ([Ollama](https://ollama.com/)) — anomalies, recovery, training load,
correlations, trends and sleep consistency in plain prose. The model receives the
statistical findings context (z-scores, slopes, ratios — plus the measured value
where a finding carries one, e.g. an anomaly's reading). It is sent **only to the
Ollama endpoint you configure** (`narrate.ollama_url`) — point it at a machine in
your own network to keep the data local.

There are **three report types**, selected with `--report` (or its shorthands
`--weekly` / `--monthly`; the default comes from `narrate.report` in
`config.yaml`, falling back to `status`):

- **`status`** — a short exception check over the lookback window: "is anything
  notable right now?" Alerts plus the standing analyses; on a quiet day it says
  so briefly.
- **`weekly`** — the week review: additionally receives the descriptive week
  summaries and leads the report with them (see below).
- **`monthly`** — the month review: the same summaries over rolling 28-day
  windows, including the month's week-by-week course.

```bash
docker exec healthlog healthlog narrate
# With an optional focus note:
docker exec healthlog healthlog narrate --note "Focus on the HRV/training link."
# German report, last 14 days:
docker exec healthlog healthlog narrate --language de --lookback-days 14
# One-off expert-level report (jargon and statistics unexplained):
docker exec healthlog healthlog narrate --audience expert
# One-off short summary:
docker exec healthlog healthlog narrate --max-words 300
# Week review: lead with the descriptive week summaries (see below):
docker exec healthlog healthlog narrate --weekly
# Month review: rolling 28-day windows with the week-by-week course:
docker exec healthlog healthlog narrate --monthly
# Inspect what the model would receive — no Ollama call, no report written:
docker exec healthlog healthlog narrate --dry-run
```

The report is printed to stdout and written to
`/config/narration/YYYY-MM-DD.md` (`…-weekly.md` / `…-monthly.md` for the
reviews, so reports produced on the same day don't overwrite each other; the
directory is created on first use). It is **off until you set
`narrate.ollama_url`** in `config.yaml`.

`--dry-run` prints the exact findings context that *would* be sent —
correlation curation, included values, lookback window — and exits without
contacting Ollama. It works even when `narrate.ollama_url` is unset, so you can
verify the input deterministically before trusting the narrative.

**How much the report explains** is set by `narrate.audience` (`simple` |
`standard` | `expert`, default `standard`): `simple` uses everyday words only
(no jargon at all), `standard` uses common fitness terms (HRV, resting heart
rate) directly but translates statistics and model terms (ACWR, z-score) on
first use, `expert` writes for a reader fluent in statistics and training
terminology.
The level changes the explanation depth, never the content — every level
narrates the same findings. `narrate.max_words` sets the word budget
independently; unset, it defaults per report type (status 300, weekly 700,
monthly 1000), and the same applies to `narrate.lookback_days` (7 days; 28 for
monthly). All of it can be overridden per report (`--audience`, `--language`,
`--max-words`, `--lookback-days`).

To keep the report focused, only the highest-priority correlations are narrated
(cross-domain links — e.g. training load vs next-day respiratory rate — rank
above expected within-subsystem pairs like total vs deep sleep); the rest are
summarised as a count. Tune the cap with `narrate.max_correlations` (default 15,
`0` = narrate them all).

**`--weekly`** turns the report into a week review: in addition to the
alert-based findings, the model receives the descriptive week summaries the
nightly analysis computes — training volume (sessions, duration, distance,
energy and weekly load, overall and per sport), sleep averages (duration,
deep/REM shares, efficiency, bedtime), the stress and Body-Battery week
profiles, weekly resting-heart-rate/HRV means against their 28-day baseline,
activity totals (steps, active energy, exercise minutes, daylight) and the
slow fitness markers (VO2 Max, cardio recovery, body mass with their ~monthly
change) — each compared to the previous week. The report then leads with the
week review before interpreting alerts. All windows are trailing 7 days ending
on the last day with data, so the flag works on any weekday. Combine with
`--dry-run` to inspect the weekly context.

**`--monthly`** is the same review over a rolling "month" of 28 days (exactly
four full weeks, so every weekday is represented equally): totals and averages
against the previous 28 days and a 3-month baseline, plus a **week-by-week
course** in every section (e.g. training load `220 → 260 → 330 → 180`) so the
report can tell the month's development — build-up, recovery week, breaks —
instead of just its sums. The fitness markers additionally carry their
~quarter (90-day) change. It also widens the alert lookback to 28 days by
default, matching the month window.

### Running Ollama for narration

Any machine with enough memory can run an 8–14B model locally — an Apple Silicon
Mac (unified memory) or a box with a capable GPU both work well. The analysis
itself runs on your always-on server; only this optional narration step talks to
the Ollama host. The steps below use macOS as the example.

1. **Install Ollama** — download the app from
   [ollama.com/download](https://ollama.com/download) (or `brew install ollama`).
   See the [official docs](https://github.com/ollama/ollama/blob/main/README.md)
   for details.

2. **Pull the model** (≈9 GB; needs ~12 GB free RAM to run comfortably):

   ```bash
   ollama pull qwen2.5:14b
   ```

   On a host with ~16 GB, `qwen2.5:7b` is a lighter alternative — set it as
   `narrate.model` in `config.yaml`.

3. **Expose Ollama on your network.** By default Ollama only listens on
   `127.0.0.1`, so the server can't reach it. Bind it to all interfaces by
   setting `OLLAMA_HOST` (on macOS via `launchctl`, as below; on Linux set it in
   the service's environment — see the
   [FAQ](https://github.com/ollama/ollama/blob/main/docs/faq.md#how-do-i-configure-ollama-server)):

   ```bash
   launchctl setenv OLLAMA_HOST "0.0.0.0:11434"   # then restart the Ollama app
   ```

   Keep this on a trusted LAN — Ollama has no authentication. Do **not** expose
   port `11434` to the internet.

4. **Point HealthLog at the Ollama host** in `config.yaml`, using its LAN IP:

   ```yaml
   narrate:
     ollama_url: http://192.168.1.100:11434
     model: qwen2.5:14b
     language: en          # en | de
   ```

5. **Verify** the server can reach Ollama, then generate a report:

   ```bash
   docker exec healthlog curl -fsS http://192.168.1.100:11434/api/tags   # lists models
   docker exec healthlog healthlog narrate
   ```

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | *(required)* | TimescaleDB/Postgres connection (psycopg v3 URL) |
| `INGEST_SECRET` | *(required)* | shared secret expected in the `X-Ingest-Token` header |
| `TZ` | `Europe/Vienna` | container clock (log timestamps) **and** the timezone every daily value is bucketed in: the analysis, the `daily_metrics` view and the dashboards' SQL-side `$tz` (mirrored into the `app_settings` table at each start). **Set it to your IANA zone** (e.g. `America/New_York`); after changing it, recreate the container and run `rederive-stress`, `rederive-body-battery` and `analyze`. `healthlog audit` warns when it doesn't match your data |
| `ANALYSIS_CRON` | `30 3 * * *` | when the nightly analysis runs (5-field cron, in `TZ`) |
| `INTRADAY_CRON` | `15 * * * *` | when the intraday stress/Body-Battery refresh runs (5-field cron, in `TZ`); `off` disables it |
| `MAX_PAYLOAD_BYTES` | `33554432` | max accepted ingest body (32 MiB); larger histories use the backfill CLI |
| `TRUSTED_PROXIES` | *(private ranges)* | reverse proxies (comma-separated IPs/CIDRs, or `*`) trusted to set `X-Real-IP`/`X-Forwarded-For` for the audit client IP; empty trusts the standard private + loopback ranges |
| `PUID` / `PGID` | `1000` | host user/group that owns `/config` (Unraid: `99` / `100`) |
| `LOG_LEVEL` | `INFO` | log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LOG_FORMAT` | `text` | `text` (human-readable) or `json` (one object per line, for Loki/ELK) |
| `METRICS_ENABLED` | `false` | expose the Prometheus `/metrics` endpoint (see [Metrics](#metrics-optional)) |
| `API_DOCS_ENABLED` | `false` | serve the interactive API docs (`/docs`, `/redoc`, `/openapi.json`); off they answer 404. Keep off on an internet-facing instance — the docs map the whole API surface |
| `CONFIG_FILE` | `/config/config.yaml` | path to the optional structured config (see [config.yaml](#tunables-profile--notifications-configyaml)) |
| `NOTIFY_TOKEN` | *(empty)* | Gotify/PushBits application token — **secret**; the only notify setting kept in the environment (never logged) |

### Tunables, profile & notifications (config.yaml)

Two configuration homes, deliberately split:

- **Environment variables** (the table above) — **secrets and infrastructure**.
- **`config.yaml`** (at `/config/config.yaml`) — non-secret *behaviour* and
  *profile*. **Entirely optional**: a missing or fully-commented file means
  all-default behaviour. The container seeds a commented example on first start,
  so you can uncomment what you want — never put secrets here.

It holds:

- **`analysis`** — the nightly pipeline's tunables (correlation lag range and
  FDR alpha, anomaly window/threshold, trend/seasonality strengths, recovery and
  consistency thresholds, ACWR load-spike/detraining bands, training-status
  form zones `tsb_*`). Retune without rebuilding the image.
- **`profile`** — your `birth_year`/`sex` (and optional `hr_max`/`hr_rest`).
  Personal but not secret; sharpens the HR-based training load (see
  [`docs/workout-analysis.md`](https://github.com/anym001/healthlog/blob/HEAD/docs/workout-analysis.md)). Without it, HR_max is
  derived from your data.
- **`workouts`** — `load_metric` (`trimp`/`energy`/`both`), a `type_map`
  (localised HAE workout name → canonical sport) and `edwards` (zone-based TRIMP,
  default on). A `type_map` adds a per-sport load series per mapped type, so one
  sport's lagged effect is told apart from another's; unmapped workouts still feed
  the type-agnostic aggregate.
- **`narrate`** — Ollama endpoint, model, `report` type
  (`status`/`weekly`/`monthly`), report language, `audience` (explanation
  depth: `simple`/`standard`/`expert`), `max_words`, lookback, timeout and
  `thinking` mode. Off until `ollama_url` is set (see
  [LLM narration](#llm-narration)).
- **`notify`** — push notifications (see below).

Changes are **picked up automatically** — no restart needed (the file's mtime is
checked on each access). Malformed YAML fails fast at startup; a bad *edit* while
running never takes the service down — the previous config stays active and a
warning is logged. See the seeded `/config/config.yaml` (or
`backend/config.example.yaml`) for every option with its default.

#### Notifications

HealthLog can push run outcomes and health alerts to a
[Gotify](https://gotify.net/)-compatible endpoint
([PushBits](https://github.com/pushbits/server) works too — it relays into a
Matrix room). Configure the behaviour under `notify:` in `config.yaml`; the
**token is the one secret** and comes from the `NOTIFY_TOKEN` environment
variable (putting it in YAML is rejected). Leave `notify.url` empty to disable.
Four independent sources can notify, chosen via `notify.events`:

- **`analysis`** — the nightly analysis run: a crash always pages; the clean OK
  summary is sent only at `level: always`.
- **`findings`** — health alerts from a run: anomalies, recovery alerts (low
  HRV with high resting heart rate) and training-load (ACWR) alerts. Only
  alerts that are **new since the previous run** are pushed, listed by metric
  and date — an anomaly stays in the findings for `anomaly_recent_days` but is
  reported once; a training-load alert is reported when the ACWR leaves the
  safe band (or flips direction), not every day it stays out. Sent regardless
  of level.
- **`ingest`** — an *empty* HAE sync (a payload that produced no rows) always
  pages; each successful sync is reported only at `level: always`.
- **`freshness`** — no new data for longer than `freshness.max_age_hours`
  (default 24): no new payload from Health Auto Export, or payloads without any
  new data point (the Watch hasn't synced). Checked hourly; one alert per gap,
  and an all-clear once data arrives again. Sent regardless of level. Set the
  threshold above your HAE sync interval. If your `config.yaml` lists
  `notify.events` explicitly, add `freshness` there to get it.

Messages carry only counters, metric names and dates — never raw health values.
Notifications are strictly best-effort: a failed or misconfigured push is
logged and ignored, and never affects ingestion or analysis.

## Operations

Your database holds your entire health history — treat it like the irreplaceable
data it is.

### Backups

Take a dump before any database update, and on a schedule you're comfortable
with:

```bash
# Compressed custom-format dump:
docker exec -t healthlog-db pg_dump -U healthlog -Fc healthlog > healthlog-$(date +%F).dump

# Restore into a running, empty database:
cat healthlog-2026-06-16.dump | docker exec -i healthlog-db pg_restore -U healthlog -d healthlog --clean --if-exists
```

The database volume (`/var/lib/postgresql/data`) and the `/config` mount (logs,
the import drop folder) are the only state worth keeping; everything else is
rebuilt from the image.

### Disk usage

The raw archive and sample table are TimescaleDB hypertables with automatic
**compression policies** (raw after 7 days, samples after 30): repetitive JSON
compresses by an order of magnitude, so the full verbatim archive stays cheap. No
action needed. Re-importing overlapping history stays safe — writes into compressed
chunks just take a little longer.

### Updating the database image

Pin the **exact** TimescaleDB tag — never `latest` or a floating tag — so
recreating the container can't silently change the engine under your data. Use the
tag from
[`docker-compose.yml`](https://github.com/anym001/healthlog/blob/HEAD/docker-compose.yml):
it is the one CI tests against, and release notes say when it changes. Then update
deliberately:

- **TimescaleDB patch/minor** within the same Postgres major (e.g.
  `2.31.0 → 2.32.x`, still `-pg16`): back up, pull the new image, recreate the
  database container, then restart `healthlog`. The new binary does not upgrade the
  installed extension by itself; HealthLog does it on start (log line `TimescaleDB
  extension updated: …`). That needs its database user to be a superuser, which it
  is in the default setup. Otherwise the log names the command to run as one:

  ```bash
  docker exec -t healthlog-db psql -X -U healthlog -d healthlog -c "ALTER EXTENSION timescaledb UPDATE;"
  ```

- **Postgres major bump** (`pg16 → pg17`): this changes the on-disk format and is
  **not** a plain image swap — it needs a dump/restore (or `pg_upgrade`). Back up
  first, then restore the dump into a fresh `pg17` container.

The app image (`healthlog`) is decoupled and updates freely; keep the database
version fixed until you deliberately move it, backup in hand.

### Telemetry

TimescaleDB sends an anonymous usage report to Timescale by default. The shipped
compose file and the `docker run` example set `TIMESCALEDB_TELEMETRY=off`, which the
image applies when it creates a new database volume. For a volume created earlier,
the app's migration switches it off on the next start (it needs the database
superuser, which the app is in the default setup; otherwise it logs the command to
run). Check with:

```bash
docker exec -t healthlog-db psql -U healthlog -d healthlog -c "SHOW timescaledb.telemetry_level;"
```

Grafana phones home by default too; the
[Grafana setup](grafana/README.md) turns that off.

## Reverse proxy

HealthLog's ingest endpoint is reached by HAE over the internet, so it belongs
behind a TLS-terminating reverse proxy (nginx, Caddy, Traefik …). Only the
`healthlog` container needs to be exposed; the database has no published port and
stays internal. Nginx example:

```nginx
server {
    listen 443 ssl;
    server_name health.example.com;

    client_max_body_size 32m;   # nginx default: 1 MB; matches MAX_PAYLOAD_BYTES

    location ~ ^/api/(ingest|health)$ {
        proxy_pass         http://localhost:8000;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;   # large payloads take a while to store
    }
}
```

Without `client_max_body_size`, nginx-based proxies (SWAG, Nginx Proxy Manager)
answer larger syncs with their own `413 Request Entity Too Large`. Bigger imports
belong in the [backfill CLI](#bulk-backfill-full-history).

## Logging

By default the app logs to `stdout`/`stderr` (`docker logs`). Set `LOG_FORMAT=json`
for structured output suitable for aggregators (Loki, ELK). Persistence is an
operations concern: use a Docker log driver, or mount `/config` and rely on your
platform's log retention. Each ingest and the nightly analysis run are logged at
`INFO`; failed ingest authentication is audit-logged at `WARNING` with the client
IP (never the token), ready for fail2ban & co.

## Metrics (optional)

Set `METRICS_ENABLED=true` to expose a Prometheus scrape endpoint at `/metrics`
with ingest counters: requests by outcome (`stored`, `duplicate`, `invalid`,
`too_large`, `unauthorized`, `unconfigured`), rows by kind, and the unix time of the
last stored sync — alert on that going stale to catch a silently broken HAE
automation. Counters and timestamps only; raw health data is never exported. The
endpoint is unauthenticated (Prometheus convention): enable it only on a trusted
network and do **not** forward `/metrics` through the public reverse proxy.

## Development

Contributing, the test/lint workflow and a map of the codebase live in
[`CONTRIBUTING.md`](https://github.com/anym001/healthlog/blob/HEAD/CONTRIBUTING.md) and [`CLAUDE.md`](https://github.com/anym001/healthlog/blob/HEAD/CLAUDE.md). In short:
feature branch → PR against `dev`; release by tagging `vX.Y.Z` on `main`.

## License

HealthLog is released under the **GNU Affero General Public License v3.0**
(AGPL-3.0). You may use, redistribute, and modify the software — but if you
offer a (modified) version as a networked service, you must make the complete
source code available (AGPL §13). The full text is in
[`LICENSE`](https://github.com/anym001/healthlog/blob/HEAD/LICENSE).

Copyright (C) 2026 anym001

---

Built with [Claude Code](https://claude.ai/code)
