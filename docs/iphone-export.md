# Getting data from your iPhone

How to configure Health Auto Export (HAE), and how to import your existing history.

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
| Time grouping | **minutes** | the daily analyses only need a daily grid, but the **Stress** timeline ([Stress score](analysis.md#stress-score)) reads per-minute heart-rate buckets — hourly grouping gives it only ~24 points/day. Only **Heart Rate** actually needs minutes; see the split-automation option below |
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
`config.yaml` (see [Notifications](configuration.md#notifications)).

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
