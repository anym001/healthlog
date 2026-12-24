# Running HealthLog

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
[`docker-compose.yml`](../docker-compose.yml):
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
[Grafana setup](../grafana/README.md) turns that off.
