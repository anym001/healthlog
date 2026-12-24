# Installation

The [README](../README.md#quick-start) covers the Compose quick start. This page has
the plain `docker run` setup, Grafana, the image tags and the reverse proxy.

## Plain `docker run`

For hosts without Compose (e.g. Unraid, where each container is a template).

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
  timescale/timescaledb:VERSION   # the exact tag from docker-compose.yml — see docs/operations.md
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
the host (Unraid: `99` / `100`). See [Configuration](configuration.md#configuration) for every variable.

## Check health

```bash
curl -fsS http://localhost:8000/api/health     # → {"status":"ok","version":"X.Y.Z"}
```

The endpoint verifies database connectivity, so `ok` means the whole stack is up;
the image's Docker `HEALTHCHECK` probes it too, so `docker ps` shows `(healthy)`
once ingest is ready. The database has no published port — put a TLS reverse proxy
in front of the `healthlog` container before pointing HAE at it (see
[Reverse proxy](#reverse-proxy)).

## Visualise with Grafana (optional)

The analysis writes its results to the database, so chart them with whatever you
prefer — Grafana, Metabase, a notebook, plain SQL. Attach that tool to the same
Docker network as the database and point it at the DB container (`healthlog-db`
in both the Compose and `docker run` setups). The repo ships
ready-made **Grafana dashboards** — import them once by hand, or (recommended)
let Grafana **provision** the datasource and dashboards straight from a checkout
of this repo, so updates arrive with a `git pull`. With Compose, the optional
`grafana` service does the latter (`docker compose --profile grafana up -d`). All
paths are described in
[`grafana/README.md`](../grafana/README.md).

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
belong in the [backfill CLI](iphone-export.md#bulk-backfill-full-history).
