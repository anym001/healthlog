"""Operator data-quality audit over the live database.

``healthlog audit`` answers the questions that decide whether the nightly
findings can be trusted at all — *before* anyone reads a single one. The
analysis math is unit-tested against synthetic series (test_analysis.py); what
those tests cannot see is the real database: whether enough clean history has
actually accumulated, whether stored units drifted from their canonical form,
and whether the last pipeline run produced anything.

The scan is **read-only** and reports eight things:

1. **Findings snapshot** — total and per-kind counts of the latest ``findings``
   batch, with the run timestamp. Zero findings is surfaced loudly: a silent
   pipeline is the first thing to notice.
2. **Coverage** — days of data per metric (from the ``daily_metrics`` view).
   Core metrics below ``analysis.min_overlap`` (the ~6-week floor before
   correlations are trustworthy) are flagged; core metrics with *no* data at
   all are surfaced explicitly.
3. **Unit anomalies** — any stored unit in ``metric_samples`` that differs from
   the metric's ``metric_registry.unit_canonical`` (the real-world case the
   ingest unit-guard exists for, e.g. energy arriving as kJ instead of kcal).
4. **Unmapped workouts** — workout ``name`` values that resolve to no canonical
   type under the current built-in map + ``workouts.type_map``. These group as
   "Other" in Grafana and get no per-sport findings; the report is how a newly
   appearing HAE workout name gets noticed so it can be mapped.
5. **Time zone** — whether ``TZ`` matches the UTC offsets HAE stamps on recent
   payloads (the phone's local offset). A mismatch means every daily value is
   bucketed on shifted days, e.g. a US user left on the ``Europe/Vienna`` default.
6. **Freshness** — when the last new payload arrived and how new the newest data
   point is, flagged when either is older than ``freshness.max_age_hours`` (the
   hourly check in ``app.freshness`` pushes the same as a notification).
7. **Sample integrity** — minutes stored twice in ``metric_samples``: off-minute
   rows on otherwise minute-grouped days (HAE's *Since Last Sync* stamps buckets
   from the export's start second, so they never dedup against whole-minute
   re-sends), and minutes holding both an unnamed row and a named-source row
   (toggling *Enable iOS 27 Sources* re-sends the overlap under the other
   naming). Two named sources in one minute are normal and not flagged.
8. **Sleep windows** — same-source sleep sessions that still overlap (ingest
   resolves them since #157, so any left are a bug), and aggregated sessions
   whose window spans far more than their recorded sleep + awake time: HAE's
   *Aggregate Data* folds a later nap into the night's summary, which no reader
   can split again. The fix is exporting sleep as per-stage segments.

Usage (one-shot, typically via ``docker exec``)::

    healthlog audit

(equivalently ``python -m app.audit``.)

The pure builders (``build_coverage``, ``detect_unit_anomalies``,
``summarize_findings``, ``detect_unmapped_workouts``, ``check_tz``, ``detect_off_grid``,
``summarize_mixed_sources``, ``summarize_sleep_windows``) take plain rows and no DB,
so they are unit-tested in the default suite; ``run`` does the SQL and logging.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field

from .cli_support import bootstrap, db_session, module_main
from .freshness import Freshness, assess, format_local, read_timestamps
from .sleep_window import SLEEP_WINDOW_SLACK, has_merged_gap
from .timeutil import offset_mismatches, parse_hae_datetime
from .workout_types import canonical_workout_type

log = logging.getLogger("healthlog.audit")


# ===========================================================================
# Pure data structures + builders (no DB, no I/O) — unit-tested.
# ===========================================================================


@dataclass
class MetricCoverage:
    metric: str
    tier: str | None
    days: int
    first_day: dt.date | None
    last_day: dt.date | None

    @property
    def span_days(self) -> int:
        """Calendar days spanned by the data (inclusive); 0 when no data."""
        if self.first_day is None or self.last_day is None:
            return 0
        return (self.last_day - self.first_day).days + 1

    @property
    def density(self) -> float:
        """Fraction of spanned days that actually carry a value (gap detector)."""
        return self.days / self.span_days if self.span_days else 0.0


@dataclass
class UnitAnomaly:
    metric: str
    expected: str
    seen: list[str]


@dataclass
class UnmappedWorkout:
    name: str
    count: int


@dataclass
class OffGridSamples:
    """Off-minute rows on days where a metric otherwise sits on the minute grid."""

    metric: str
    rows: int
    days: int
    first_day: dt.date
    last_day: dt.date


@dataclass
class MixedSourceMinutes:
    """Minutes holding both an unnamed (``''``) row and a named-source row."""

    metric: str
    minutes: int
    days: int
    first_day: dt.date
    last_day: dt.date


@dataclass
class SleepWindowCheck:
    """Aggregated sleep sessions whose window holds a merged gap (a later nap)."""

    sessions: int = 0
    merged: int = 0
    first_day: dt.date | None = None
    last_day: dt.date | None = None
    # Same-source session pairs whose windows still overlap.
    overlapping_pairs: int = 0


@dataclass
class TzCheck:
    """``TZ`` vs the UTC offsets on recent payload timestamps."""

    tz: str
    checked: int = 0
    mismatched: int = 0
    # Offsets seen on the mismatching timestamps, e.g. ["-04:00"].
    seen_offsets: list[str] = field(default_factory=list)


@dataclass
class AuditReport:
    min_overlap: int
    coverage: list[MetricCoverage] = field(default_factory=list)
    findings_by_kind: dict[str, int] = field(default_factory=dict)
    unit_anomalies: list[UnitAnomaly] = field(default_factory=list)
    unmapped_workouts: list[UnmappedWorkout] = field(default_factory=list)
    findings_last_run: dt.datetime | None = None
    tz_check: TzCheck | None = None
    freshness: Freshness | None = None
    local_tz: str = "UTC"
    off_grid: list[OffGridSamples] = field(default_factory=list)
    mixed_sources: list[MixedSourceMinutes] = field(default_factory=list)
    sleep_windows: SleepWindowCheck | None = None

    @property
    def findings_total(self) -> int:
        return sum(self.findings_by_kind.values())

    @property
    def core_coverage(self) -> list[MetricCoverage]:
        return [c for c in self.coverage if c.tier == "core"]

    @property
    def core_below_overlap(self) -> list[MetricCoverage]:
        """Core metrics that have data but fewer days than ``min_overlap``."""
        return [c for c in self.core_coverage if 0 < c.days < self.min_overlap]

    @property
    def core_no_data(self) -> list[MetricCoverage]:
        return [c for c in self.core_coverage if c.days == 0]

    @property
    def core_ready(self) -> list[MetricCoverage]:
        """Core metrics meeting the correlation floor (>= min_overlap days)."""
        return [c for c in self.core_coverage if c.days >= self.min_overlap]


def build_coverage(
    rows: Iterable[tuple[str, int, dt.date | None, dt.date | None]],
    registry: dict[str, dict],
) -> list[MetricCoverage]:
    """Coverage per metric from ``daily_metrics`` rows ``(metric, days, min, max)``.

    Core metrics absent from the data entirely are added with ``days=0`` so a
    missing-but-expected metric is impossible to overlook. Sorted core-first,
    then by ascending days (the weakest coverage surfaces at the top).
    """
    seen: dict[str, MetricCoverage] = {}
    for metric, days, first_day, last_day in rows:
        spec = registry.get(metric) or {}
        seen[metric] = MetricCoverage(metric, spec.get("tier"), int(days), first_day, last_day)
    for metric, spec in registry.items():
        if spec.get("tier") == "core" and metric not in seen:
            seen[metric] = MetricCoverage(metric, "core", 0, None, None)
    return sorted(seen.values(), key=lambda c: (c.tier != "core", c.days, c.metric))


def detect_unit_anomalies(
    unit_rows: Iterable[tuple[str, str | None]],
    registry: dict[str, dict],
) -> list[UnitAnomaly]:
    """Stored units in ``metric_samples`` that diverge from the canonical unit.

    NULL/empty units and metrics whose registry has no ``unit_canonical`` (e.g.
    auto-registered stubs) are skipped — there is nothing to check against.
    """
    by_metric: dict[str, set[str]] = {}
    for metric, unit in unit_rows:
        if not unit:
            continue
        by_metric.setdefault(metric, set()).add(unit)
    anomalies: list[UnitAnomaly] = []
    for metric, units in sorted(by_metric.items()):
        canonical = (registry.get(metric) or {}).get("unit_canonical")
        if not canonical:
            continue
        bad = sorted(u for u in units if u != canonical)
        if bad:
            anomalies.append(UnitAnomaly(metric=metric, expected=canonical, seen=bad))
    return anomalies


def summarize_findings(rows: Iterable[tuple[str, int]]) -> dict[str, int]:
    return {kind: int(count) for kind, count in rows}


def detect_unmapped_workouts(
    rows: Iterable[tuple[str | None, int]],
    type_map: dict[str, str] | None = None,
) -> list[UnmappedWorkout]:
    """Workout ``name`` values that resolve to no canonical type.

    Recomputes canonicalisation from the *current* built-in map plus the config
    ``type_map`` (not the stored ``workouts.canonical_type``), so the report
    reflects what today's mapping would still miss — surfacing a name the moment
    a new HAE workout type appears, before anyone notices it grouped as "Other"
    in Grafana. Map stragglers via ``workouts.type_map``. Rows are ``(name,
    count)``; NULL names are ignored. Sorted by descending count (biggest gap
    first), then name.
    """
    unmapped: list[UnmappedWorkout] = []
    for name, count in rows:
        if name and canonical_workout_type(name, type_map) is None:
            unmapped.append(UnmappedWorkout(name=name, count=int(count)))
    return sorted(unmapped, key=lambda w: (-w.count, w.name))


def _format_offset(offset: dt.timedelta) -> str:
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def check_tz(dates: Iterable[str | None], tz: str) -> TzCheck:
    """Compare HAE timestamp strings' UTC offsets with ``tz``.

    ``dates`` are raw HAE strings (``"2026-10-14 09:00:00 -0400"``); unparseable
    or missing ones are skipped. The offsets of mismatching stamps are reported
    so the operator can see which zone the data actually comes from.
    """
    stamps = [ts for ts in (parse_hae_datetime(d) for d in dates) if ts is not None]
    bad = offset_mismatches(stamps, tz)
    offsets = sorted({_format_offset(ts.utcoffset()) for ts in bad})
    return TzCheck(tz=tz, checked=len(stamps), mismatched=len(bad), seen_offsets=offsets)


# A metric's day counts as minute-grouped once this share of its rows sits on
# the whole minute. Raw (un-summarized) readings land on ``:00`` only by chance
# (~1 in 60), so their days stay well below it and are never flagged.
MINUTE_GRID_SHARE = 0.2
# Below this many rows a day's share says nothing (a handful of raw readings).
MINUTE_GRID_MIN_ROWS = 10


def detect_off_grid(rows: Iterable[tuple[str, dt.date, int, int]]) -> list[OffGridSamples]:
    """Off-minute rows on otherwise minute-grouped metric-days.

    Rows are ``(metric, local_day, whole_minute_rows, total_rows)``. HAE's
    *Since Last Sync* stamps its minute buckets from the export's start second
    (``10:42:18``) instead of the whole minute, so a later *Default* or manual
    export of the same minutes does not dedup against them and the minute is
    stored twice. A day is judged minute-grouped when at least
    ``MINUTE_GRID_SHARE`` of at least ``MINUTE_GRID_MIN_ROWS`` rows are
    whole-minute; the rest of its rows are then off the grid. Sorted by
    descending row count.
    """
    acc: dict[str, OffGridSamples] = {}
    for metric, day, whole, total in rows:
        whole, total = int(whole), int(total)
        off = total - whole
        if off <= 0 or total < MINUTE_GRID_MIN_ROWS or whole / total < MINUTE_GRID_SHARE:
            continue
        cur = acc.get(metric)
        if cur is None:
            acc[metric] = OffGridSamples(metric, off, 1, day, day)
        else:
            cur.rows += off
            cur.days += 1
            cur.first_day = min(cur.first_day, day)
            cur.last_day = max(cur.last_day, day)
    return sorted(acc.values(), key=lambda o: (-o.rows, o.metric))


def summarize_mixed_sources(rows: Iterable[tuple[str, dt.date, int]]) -> list[MixedSourceMinutes]:
    """Minutes where an unnamed row and a named-source row coexist, per metric.

    Rows are ``(metric, local_day, minutes)``. With HAE's *Enable iOS 27
    Sources* each reading names its device; toggling it makes the next run
    re-send the previous day under the other naming, so the overlap is stored
    once as ``''`` and once per device and sums double. Two *named* sources in
    one minute are normal (they split the minute) and are not counted here —
    the SQL only passes minutes that mix ``''`` with a name. Sorted by
    descending minutes.
    """
    acc: dict[str, MixedSourceMinutes] = {}
    for metric, day, minutes in rows:
        minutes = int(minutes)
        if minutes <= 0:
            continue
        cur = acc.get(metric)
        if cur is None:
            acc[metric] = MixedSourceMinutes(metric, minutes, 1, day, day)
        else:
            cur.minutes += minutes
            cur.days += 1
            cur.first_day = min(cur.first_day, day)
            cur.last_day = max(cur.last_day, day)
    return sorted(acc.values(), key=lambda m: (-m.minutes, m.metric))


def summarize_sleep_windows(
    rows: Iterable[tuple[dt.datetime | None, dt.datetime | None, float | None, float | None, bool, dt.date | None]],
    overlapping_pairs: int = 0,
) -> SleepWindowCheck:
    """Count aggregated sessions whose window spans a merged gap.

    Rows are ``(sleep_start, sleep_end, total_sleep_h, awake_h, from_segments,
    sleep_date)``. A window longer than sleep + awake time by more than
    ``SLEEP_WINDOW_SLACK`` holds a gap the summary cannot place — HAE's
    aggregated export folds a nap hours after waking into the night's row.
    """
    check = SleepWindowCheck(overlapping_pairs=int(overlapping_pairs))
    for start, end, total, awake, from_segments, day in rows:
        check.sessions += 1
        if not has_merged_gap(start, end, total, awake, bool(from_segments)):
            continue
        check.merged += 1
        if day is not None:
            check.first_day = day if check.first_day is None else min(check.first_day, day)
            check.last_day = day if check.last_day is None else max(check.last_day, day)
    return check


# ===========================================================================
# Reporting
# ===========================================================================


def _log_report(report: AuditReport) -> None:
    # --- 1. Findings snapshot ---------------------------------------------
    if report.findings_total == 0:
        log.warning(
            "findings: snapshot is EMPTY - the pipeline produced nothing. Run "
            "`healthlog analyze` and check there is enough history (see coverage below)"
        )
    else:
        when = report.findings_last_run.isoformat() if report.findings_last_run else "unknown"
        by_kind = ", ".join(f"{k}={v}" for k, v in sorted(report.findings_by_kind.items()))
        log.info("findings: %d total (last run %s) -> %s", report.findings_total, when, by_kind)

    # --- 2. Coverage -------------------------------------------------------
    core = report.core_coverage
    log.info(
        "coverage: %d/%d core metrics meet the %d-day correlation floor",
        len(report.core_ready),
        len(core),
        report.min_overlap,
    )
    for c in report.core_no_data:
        log.warning("coverage: core metric %r has NO data at all", c.metric)
    for c in report.core_below_overlap:
        log.warning(
            "coverage: core metric %r has only %d day(s) (< %d) - correlations not yet trustworthy",
            c.metric,
            c.days,
            report.min_overlap,
        )
    # Sparse coverage (gaps) among otherwise-ready core metrics is worth noting.
    for c in report.core_ready:
        if c.density < 0.8:
            log.info(
                "coverage: core metric %r is gappy - %d day(s) of values over a %d-day span (%.0f%%)",
                c.metric,
                c.days,
                c.span_days,
                c.density * 100,
            )

    # --- 3. Unit anomalies -------------------------------------------------
    if report.unit_anomalies:
        for a in report.unit_anomalies:
            log.warning(
                "unit: metric %r stores %s but canonical is %r - check the ingest unit-guard",
                a.metric,
                a.seen,
                a.expected,
            )
    else:
        log.info("unit: all stored units match their canonical unit")

    # --- 4. Unmapped workouts ---------------------------------------------
    if report.unmapped_workouts:
        sessions = sum(w.count for w in report.unmapped_workouts)
        log.warning(
            'workout: %d name(s) resolve to no canonical type (%d session(s)) - grouped as "Other" '
            "in Grafana and given no per-sport findings; map via workouts.type_map",
            len(report.unmapped_workouts),
            sessions,
        )
        for w in report.unmapped_workouts:
            log.warning("workout:   %r (%d×)", w.name, w.count)
    else:
        log.info("workout: all workout names resolve to a canonical type")

    # --- 5. Time zone ------------------------------------------------------
    tz = report.tz_check
    if tz is None or tz.checked == 0:
        log.info("timezone: no recent payload timestamps to check TZ against")
    elif tz.mismatched:
        log.warning(
            "timezone: %d of %d recent payload timestamps carry UTC offset(s) %s that TZ=%r does not have - "
            "daily values are bucketed on shifted days. Set TZ in .env to your zone (e.g. America/New_York), "
            "recreate the container, then run rederive-stress, rederive-body-battery and analyze",
            tz.mismatched,
            tz.checked,
            ", ".join(tz.seen_offsets),
            tz.tz,
        )
    else:
        log.info("timezone: TZ=%r matches the UTC offsets of %d recent payload timestamps", tz.tz, tz.checked)

    # --- 6. Freshness ------------------------------------------------------
    f = report.freshness
    if f is None or not f.has_data:
        log.info("freshness: no payload received yet")
    else:
        hours = int(f.max_age.total_seconds() // 3600)
        stamps = (
            f"last new payload {format_local(f.last_payload, report.local_tz)}, "
            f"newest data point {format_local(f.newest_sample, report.local_tz)}"
        )
        if f.payloads_overdue:
            log.warning(
                "freshness: no new payload for more than %d h (%s) - check the Health Auto Export automation",
                hours,
                stamps,
            )
        elif f.samples_overdue:
            log.warning(
                "freshness: payloads arrive but no new data point for more than %d h (%s) - "
                "check that the Watch syncs to the iPhone",
                hours,
                stamps,
            )
        else:
            log.info("freshness: %s (within %d h)", stamps, hours)

    # --- 7. Sample integrity ----------------------------------------------
    if report.off_grid:
        for o in report.off_grid:
            log.warning(
                "samples: metric %r has %d off-minute row(s) on %d minute-grouped day(s) (%s .. %s) - "
                "buckets stamped from the export's start second (Since Last Sync) don't dedup against "
                "whole-minute ones, so those minutes are counted twice; remove them and re-import the "
                "range from a manual export (see #147)",
                o.metric,
                o.rows,
                o.days,
                o.first_day,
                o.last_day,
            )
    else:
        log.info("samples: every minute-grouped day sits on the whole minute")
    if report.mixed_sources:
        for m in report.mixed_sources:
            log.warning(
                "samples: metric %r has %d minute(s) on %d day(s) (%s .. %s) stored both unnamed and under "
                "a device name - toggling iOS 27 Sources re-sent the overlap, so sums double there; keep one "
                "naming per minute (see #147)",
                m.metric,
                m.minutes,
                m.days,
                m.first_day,
                m.last_day,
            )
    else:
        log.info("samples: no minute mixes unnamed and named-source rows")
    if report.off_grid or report.mixed_sources:
        log.info(
            "samples: deleting from chunks older than 30 days (compressed) can hit TimescaleDB's "
            "max_tuples_decompressed_per_dml_transaction limit; run "
            "`SET timescaledb.max_tuples_decompressed_per_dml_transaction = 0;` first in the same session"
        )

    # --- 8. Sleep windows -------------------------------------------------
    sw = report.sleep_windows
    if sw is None or sw.sessions == 0:
        log.info("sleep: no sleep sessions stored yet")
        return
    if sw.overlapping_pairs:
        log.warning(
            "sleep: %d pair(s) of same-source sessions overlap - ingest should have kept only one; "
            "run `healthlog rederive-sleep` and report it if they remain (see #157)",
            sw.overlapping_pairs,
        )
    if sw.merged:
        log.warning(
            "sleep: %d of %d session(s) (%s .. %s) span more than %d h beyond their sleep + awake time - "
            "HAE's Aggregate Data folds a later nap into the night's summary, which inflates that night "
            "and lowers its efficiency. Export sleep with Aggregate Data off (see docs/iphone-export.md, Sleep export)",
            sw.merged,
            sw.sessions,
            sw.first_day,
            sw.last_day,
            int(SLEEP_WINDOW_SLACK.total_seconds() // 3600),
        )
    if not sw.overlapping_pairs and not sw.merged:
        log.info("sleep: %d session(s), none overlapping, no merged naps", sw.sessions)


# ===========================================================================
# CLI entry point (DB work lives here, kept out of the pure builders above).
# ===========================================================================


def add_arguments(parser: argparse.ArgumentParser) -> None:  # noqa: ARG001 - no options yet
    """No options yet; present for symmetry with the other CLI subcommands."""


def read_sample_integrity(db, tz: str) -> tuple[list[OffGridSamples], list[MixedSourceMinutes]]:
    """Run the two sample-integrity scans over ``metric_samples`` (local days in ``tz``)."""
    from sqlalchemy import text

    params = {"tz": tz}
    grid_rows = db.execute(
        text(
            "SELECT metric, (time AT TIME ZONE :tz)::date AS day, "
            "count(*) FILTER (WHERE date_trunc('minute', time) = time) AS whole, count(*) AS total "
            "FROM metric_samples GROUP BY 1, 2"
        ),
        params,
    ).all()
    mixed_rows = db.execute(
        text(
            "SELECT metric, (minute AT TIME ZONE :tz)::date AS day, count(*) AS minutes FROM ("
            "  SELECT metric, date_trunc('minute', time) AS minute FROM metric_samples"
            "  GROUP BY 1, 2 HAVING bool_or(source = '') AND bool_or(source <> '')"
            ") m GROUP BY 1, 2"
        ),
        params,
    ).all()
    return detect_off_grid(grid_rows), summarize_mixed_sources(mixed_rows)


def read_sleep_windows(db) -> SleepWindowCheck:
    """Scan ``sleep_sessions`` for leftover same-source overlaps and merged naps."""
    from sqlalchemy import text

    rows = db.execute(
        text("SELECT sleep_start, sleep_end, total_sleep_h, awake_h, from_segments, sleep_date FROM sleep_sessions")
    ).all()
    pairs = db.execute(
        text(
            "SELECT count(*) FROM sleep_sessions a JOIN sleep_sessions b "
            "ON a.source = b.source AND a.id < b.id "
            "AND a.sleep_start < b.sleep_end AND b.sleep_start < a.sleep_end"
        )
    ).scalar_one()
    return summarize_sleep_windows(rows, pairs)


def run(_args: argparse.Namespace) -> int:
    settings = bootstrap()

    # Lazy imports so --help works without a configured DATABASE_URL, and the
    # heavy appconfig/yaml load only happens on a real run.
    from sqlalchemy import func, select, text

    from .appconfig import load_config
    from .models import Finding, MetricRegistry, MetricSample, Workout

    cfg = load_config(settings.config_file)
    min_overlap = cfg.analysis.min_overlap
    type_map = cfg.workouts.type_map

    with db_session() as db:
        registry: dict[str, dict] = {
            metric: {"tier": tier, "unit_canonical": unit}
            for metric, tier, unit in db.execute(
                select(MetricRegistry.metric, MetricRegistry.tier, MetricRegistry.unit_canonical)
            ).all()
        }

        coverage_rows = db.execute(
            text(
                "SELECT metric, count(*) AS days, min(day) AS first_day, max(day) AS last_day "
                "FROM daily_metrics GROUP BY metric"
            )
        ).all()

        unit_rows = db.execute(select(MetricSample.metric, MetricSample.unit).distinct()).all()

        finding_rows = db.execute(select(Finding.kind, func.count()).group_by(Finding.kind)).all()
        last_run = db.execute(select(func.max(Finding.computed_at))).scalar_one_or_none()

        workout_rows = db.execute(select(Workout.name, func.count()).group_by(Workout.name)).all()

        # The first sample's timestamp of the most recent payloads: HAE stamps it
        # with the phone's local UTC offset.
        recent_dates = db.execute(
            text("SELECT payload #>> '{data,metrics,0,data,0,date}' FROM raw_ingest ORDER BY received_at DESC LIMIT 20")
        ).scalars()
        tz_check = check_tz(recent_dates, settings.local_tz)

        now = dt.datetime.now(dt.UTC)
        freshness = assess(*read_timestamps(db, now), now, cfg.freshness.max_age_hours)

        off_grid, mixed_sources = read_sample_integrity(db, settings.local_tz)
        sleep_windows = read_sleep_windows(db)

    report = AuditReport(
        min_overlap=min_overlap,
        coverage=build_coverage(coverage_rows, registry),
        findings_by_kind=summarize_findings(finding_rows),
        unit_anomalies=detect_unit_anomalies(unit_rows, registry),
        unmapped_workouts=detect_unmapped_workouts(workout_rows, type_map),
        findings_last_run=last_run,
        tz_check=tz_check,
        freshness=freshness,
        local_tz=settings.local_tz,
        off_grid=off_grid,
        mixed_sources=mixed_sources,
        sleep_windows=sleep_windows,
    )
    _log_report(report)
    return 0


def main(argv: list[str] | None = None) -> int:
    return module_main(
        add_arguments,
        run,
        prog="python -m app.audit",
        description="Read-only data-quality audit: findings snapshot, coverage, unit anomalies.",
        argv=argv,
    )


if __name__ == "__main__":
    sys.exit(main())
