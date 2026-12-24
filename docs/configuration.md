# Configuration reference

Environment variables, `config.yaml`, notifications, logging and metrics.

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
  [`docs/workout-analysis.md`](workout-analysis.md)). Without it, HR_max is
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
  [LLM narration](narration.md#llm-narration)).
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
