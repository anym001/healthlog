<h1>
  <img src="https://raw.githubusercontent.com/anym001/healthlog/HEAD/assets/icons/icon-192.png" alt="" width="42" height="42" align="top">
  HealthLog
</h1>

[![Tests](https://img.shields.io/github/actions/workflow/status/anym001/healthlog/test.yml?label=Tests)](https://github.com/anym001/healthlog/actions/workflows/test.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://github.com/anym001/healthlog/blob/HEAD/LICENSE)
[![Release](https://img.shields.io/github/v/release/anym001/healthlog?label=Release)](https://github.com/anym001/healthlog/releases)
[![GHCR](https://img.shields.io/badge/GHCR-healthlog-2496ED?logo=docker&logoColor=white)](https://github.com/anym001/healthlog/pkgs/container/healthlog)
[![Docker Hub](https://img.shields.io/badge/Docker%20Hub-healthlog-2496ED?logo=docker&logoColor=white)](https://hub.docker.com/r/anym001/healthlog)

**Find out what your Apple Health data says about you, on your own server.**
HealthLog collects the data from your iPhone and Apple Watch, looks for patterns
every night, and shows them in Grafana. No cloud, no telemetry.

![Overview dashboard: last night's sleep, HRV, resting heart rate, stress score, Body Battery and 30 days of sleep phases](https://raw.githubusercontent.com/anym001/healthlog/HEAD/docs/screenshots/overview.png)

<sub>All screenshots show synthetic demo data.</sub>

## Features

- **Connections between metrics:** does a hard training day lower your HRV the next
  morning? Correlations with a lag of up to three days, filtered for chance hits.
- **Early warnings:** unusual values, low HRV together with a high resting heart
  rate, and sudden jumps in training load. Optionally as a push notification.
- **Training load and form:** fitness, fatigue and form from your workouts, overall
  and per sport.
- **Stress score and Body Battery:** Garmin-style 0–100 values, estimated from your
  Apple Watch heart rate.
- **Sleep:** phases, efficiency, bedtime consistency and long-term trends.
- **Written reports (optional):** a local LLM via Ollama turns the results into a
  status, weekly or monthly report, in English or German.
- **Every metric is kept:** new Apple Health metrics are stored automatically, and
  sending the same data twice doesn't count it twice.

| Stress & Body Battery | Training load |
|---|---|
| ![Stress zones per day, daily stress score, intraday stress and Body Battery timelines](https://raw.githubusercontent.com/anym001/healthlog/HEAD/docs/screenshots/stress.png) | ![Fitness, fatigue and form over 90 days with the training load ratio and its history](https://raw.githubusercontent.com/anym001/healthlog/HEAD/docs/screenshots/training.png) |

**What affects what:** the nightly analysis ranks the strongest links between your metrics.

![Table of top correlations, for example training load and next-day heart rate variability](https://raw.githubusercontent.com/anym001/healthlog/HEAD/docs/screenshots/correlations.png)

HealthLog is not a medical device. Its findings are statistical hints, not diagnoses.

## Requirements

- A machine that runs Docker, such as a NAS or a home server
- An iPhone with the
  [Health Auto Export](https://help.healthyapps.dev/de/health-auto-export/automations/rest-api/) app
- A reverse proxy with TLS, so the iPhone can reach your server
  ([example](https://github.com/anym001/healthlog/blob/HEAD/docs/installation.md#reverse-proxy))

## Quick start

**1. Start HealthLog and its database:**

```bash
git clone https://github.com/anym001/healthlog.git && cd healthlog
cp .env.example .env
# edit .env: set POSTGRES_PASSWORD, INGEST_SECRET (openssl rand -hex 32) and TZ
docker compose up -d
curl -fsS http://localhost:8000/api/health     # after a few seconds: {"status":"ok", …}
```

**2. Send your data.** Import your existing history once, then set up the automation in
Health Auto Export. The
[iPhone guide](https://github.com/anym001/healthlog/blob/HEAD/docs/iphone-export.md)
lists every setting.

**3. Open the dashboards.** Create the read-only database user from the
[Grafana guide](https://github.com/anym001/healthlog/blob/HEAD/grafana/README.md#prerequisites),
set `GRAFANA_ADMIN_PASSWORD` and `GRAFANA_RO_PASSWORD` in `.env`, then run:

```bash
docker compose --profile grafana up -d         # → http://localhost:3000
```

The analysis runs every night at 03:30. To see results right away:
`docker exec healthlog healthlog analyze`. Correlations need about six weeks of data.

Prefer plain `docker run` over Compose? See the
[installation guide](https://github.com/anym001/healthlog/blob/HEAD/docs/installation.md).

## Documentation

| Guide | What's in it |
|---|---|
| [Installation](https://github.com/anym001/healthlog/blob/HEAD/docs/installation.md) | `docker run`, image tags, Grafana, reverse proxy |
| [Getting data from your iPhone](https://github.com/anym001/healthlog/blob/HEAD/docs/iphone-export.md) | Health Auto Export settings, workouts, importing your history |
| [Analysis](https://github.com/anym001/healthlog/blob/HEAD/docs/analysis.md) | what is computed and when, stress score, Body Battery, data check |
| [LLM reports](https://github.com/anym001/healthlog/blob/HEAD/docs/narration.md) | setting up Ollama, report types and options |
| [Configuration](https://github.com/anym001/healthlog/blob/HEAD/docs/configuration.md) | environment variables, `config.yaml`, notifications, logging, metrics |
| [Running HealthLog](https://github.com/anym001/healthlog/blob/HEAD/docs/operations.md) | backups, disk usage, database updates |
| [Dashboards](https://github.com/anym001/healthlog/blob/HEAD/grafana/README.md) | setting up Grafana, every panel explained |
| [Architecture](https://github.com/anym001/healthlog/blob/HEAD/docs/ARCHITECTURE.md) | design decisions, data model, statistical methods |

## How it works

```
iPhone: Health Auto Export (hourly)
        │  HTTPS + token, through your reverse proxy
        ▼
HealthLog container: stores the data, analyses it every night
        ▼
TimescaleDB ──► Grafana dashboards, or any tool that speaks SQL
        └─────► optional: report from a local LLM (Ollama)
```

Images are published to GHCR (`ghcr.io/anym001/healthlog`) and mirrored to Docker Hub
(`anym001/healthlog`). For production, pin a fixed `X.Y.Z` tag.

## Contributing

Bug reports and pull requests are welcome, pull requests always against `dev`. Start
with [CONTRIBUTING.md](https://github.com/anym001/healthlog/blob/HEAD/CONTRIBUTING.md).
Please report security issues privately, as described in
[SECURITY.md](https://github.com/anym001/.github/blob/HEAD/SECURITY.md).
Questions and ideas fit best in
[Discussions](https://github.com/anym001/healthlog/discussions).

## License

[AGPL-3.0](https://github.com/anym001/healthlog/blob/HEAD/LICENSE). You may use, change
and share HealthLog. If you offer a modified version as a network service, you must
publish its source code.

Copyright (C) 2026 anym001

---

Built with [Claude Code](https://claude.com/claude-code)
