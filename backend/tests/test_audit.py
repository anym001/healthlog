"""Unit tests for the data-quality audit (app/audit.py).

Pure: the builders take plain rows + a registry dict, so no DB is needed and
they run in the default suite (mirrors test_diagnostics.py).
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text

from app.audit import (
    AuditReport,
    MetricCoverage,
    UnitAnomaly,
    UnmappedWorkout,
    _log_report,
    build_coverage,
    check_tz,
    detect_off_grid,
    detect_unit_anomalies,
    detect_unmapped_workouts,
    read_sample_integrity,
    summarize_findings,
    summarize_mixed_sources,
)
from app.freshness import assess

REGISTRY = {
    "heart_rate": {"tier": "core", "unit_canonical": "count/min"},
    "active_energy": {"tier": "core", "unit_canonical": "kcal"},
    "step_count": {"tier": "core", "unit_canonical": "count"},
    "walking_speed": {"tier": "secondary", "unit_canonical": "km/hr"},
}


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


# --- Coverage ---------------------------------------------------------------


def test_build_coverage_maps_tier_and_span_and_density():
    rows = [("step_count", 30, _d("2026-05-01"), _d("2026-06-09"))]
    cov = {c.metric: c for c in build_coverage(rows, REGISTRY)}
    c = cov["step_count"]
    assert c.tier == "core"
    assert c.days == 30
    assert c.span_days == 40  # inclusive span 05-01..06-09
    assert abs(c.density - 30 / 40) < 1e-9


def test_build_coverage_surfaces_core_metric_with_no_data():
    # Only step_count has rows; the other core metrics must appear with days=0.
    rows = [("step_count", 50, _d("2026-01-01"), _d("2026-02-19"))]
    cov = {c.metric: c for c in build_coverage(rows, REGISTRY)}
    assert cov["heart_rate"].days == 0
    assert cov["heart_rate"].tier == "core"
    assert cov["heart_rate"].span_days == 0 and cov["heart_rate"].density == 0.0
    # secondary metrics with no data are NOT invented (would be noise).
    assert "walking_speed" not in cov


def test_build_coverage_sorts_core_first_then_weakest_days():
    rows = [
        ("walking_speed", 100, _d("2026-01-01"), _d("2026-04-10")),  # secondary, lots
        ("active_energy", 60, _d("2026-01-01"), _d("2026-03-01")),  # core
        ("step_count", 10, _d("2026-01-01"), _d("2026-01-10")),  # core, weakest
    ]
    order = [c.metric for c in build_coverage(rows, REGISTRY)]
    # core metrics come first, ascending by days; heart_rate (0 days) leads.
    assert order[0] == "heart_rate"  # core, no data
    assert order.index("step_count") < order.index("active_energy")
    assert order[-1] == "walking_speed"  # secondary always last


# --- Unit anomalies ---------------------------------------------------------


def test_detect_unit_anomalies_flags_divergent_unit():
    rows = [("active_energy", "kJ"), ("active_energy", "kcal"), ("step_count", "count")]
    anomalies = detect_unit_anomalies(rows, REGISTRY)
    assert anomalies == [UnitAnomaly(metric="active_energy", expected="kcal", seen=["kJ"])]


def test_detect_unit_anomalies_ignores_null_empty_and_unknown_metrics():
    rows = [
        ("step_count", None),  # null unit -> skip
        ("step_count", ""),  # empty unit -> skip
        ("step_count", "count"),  # matches canonical -> no anomaly
        ("mystery_metric", "widgets"),  # not in registry -> nothing to check
    ]
    assert detect_unit_anomalies(rows, REGISTRY) == []


def test_detect_unit_anomalies_skips_metric_without_canonical():
    registry = {"foo": {"tier": "secondary", "unit_canonical": None}}
    assert detect_unit_anomalies([("foo", "bar")], registry) == []


# --- Unmapped workouts ------------------------------------------------------


def test_detect_unmapped_workouts_flags_names_with_no_canonical_type():
    rows = [("Outdoor Run", 10), ("Kitesurfen", 3), ("Yoga", 5), (None, 2)]
    # Only "Kitesurfen" resolves to no canonical type; NULL name is ignored.
    assert detect_unmapped_workouts(rows) == [UnmappedWorkout(name="Kitesurfen", count=3)]


def test_detect_unmapped_workouts_respects_config_type_map():
    rows = [("Kitesurfen", 3)]
    # A config override makes the previously-unmapped name resolve -> no longer flagged.
    assert detect_unmapped_workouts(rows, {"Kitesurfen": "kitesurfing"}) == []


def test_detect_unmapped_workouts_sorts_by_count_desc_then_name():
    rows = [("Zumba", 2), ("Aikido", 2), ("Kitesurfen", 9)]
    order = [w.name for w in detect_unmapped_workouts(rows)]
    assert order == ["Kitesurfen", "Aikido", "Zumba"]


# --- Findings summary -------------------------------------------------------


def test_summarize_findings_builds_count_map():
    assert summarize_findings([("correlation", 5), ("anomaly", 2)]) == {
        "correlation": 5,
        "anomaly": 2,
    }


# --- Report properties ------------------------------------------------------


def _cov(metric, tier, days, first=None, last=None):
    return MetricCoverage(metric, tier, days, first, last)


def test_report_classifies_core_coverage_against_min_overlap():
    report = AuditReport(
        min_overlap=42,
        coverage=[
            _cov("a", "core", 0),  # no data
            _cov("b", "core", 20, _d("2026-01-01"), _d("2026-01-20")),  # below floor
            _cov("c", "core", 60, _d("2026-01-01"), _d("2026-03-01")),  # ready
            _cov("d", "secondary", 5),  # ignored for core checks
        ],
        findings_by_kind={"correlation": 3, "trend": 1},
    )
    assert report.findings_total == 4
    assert [c.metric for c in report.core_no_data] == ["a"]
    assert [c.metric for c in report.core_below_overlap] == ["b"]
    assert [c.metric for c in report.core_ready] == ["c"]
    assert {c.metric for c in report.core_coverage} == {"a", "b", "c"}


def test_report_findings_total_zero_when_empty():
    assert AuditReport(min_overlap=42).findings_total == 0


# --- Time zone --------------------------------------------------------------


def test_check_tz_flags_offsets_the_zone_does_not_have():
    dates = ["2026-10-14 09:00:00 -0400", "2026-10-13 22:15:00 -0400"]
    check = check_tz(dates, "Europe/Vienna")
    assert (check.checked, check.mismatched) == (2, 2)
    assert check.seen_offsets == ["-04:00"]


def test_check_tz_passes_when_offsets_match():
    check = check_tz(["2026-10-14 09:00:00 -0400", "2026-01-14 09:00:00 -0500"], "America/New_York")
    assert (check.checked, check.mismatched, check.seen_offsets) == (2, 0, [])


def test_check_tz_skips_missing_and_malformed_dates():
    check = check_tz([None, "garbage", "2026-07-01 08:00:00 +0200"], "Europe/Vienna")
    assert (check.checked, check.mismatched) == (1, 0)


# --- Freshness ----------------------------------------------------------------


def _freshness_report(payload_age_h: float, sample_age_h: float) -> AuditReport:
    now = dt.datetime(2026, 11, 10, 12, 0, tzinfo=dt.UTC)
    f = assess(now - dt.timedelta(hours=payload_age_h), now - dt.timedelta(hours=sample_age_h), now, 24)
    return AuditReport(min_overlap=42, freshness=f, local_tz="Europe/Vienna")


@pytest.mark.parametrize(
    ("payload_age", "sample_age", "level", "text"),
    [
        (2, 3, "INFO", "within 24 h"),
        (30, 30, "WARNING", "no new payload for more than 24 h"),
        (1, 30, "WARNING", "no new data point for more than 24 h"),
    ],
)
def test_audit_reports_freshness(caplog, payload_age, sample_age, level, text):
    with caplog.at_level("INFO", logger="healthlog.audit"):
        _log_report(_freshness_report(payload_age, sample_age))
    lines = [r for r in caplog.records if r.getMessage().startswith("freshness:")]
    assert len(lines) == 1 and lines[0].levelname == level and text in lines[0].getMessage()


# --- Sample integrity ----------------------------------------------------------


def test_detect_off_grid_flags_off_minute_rows_on_minute_grouped_days():
    rows = [
        ("step_count", _d("2026-11-30"), 1200, 1500),  # 300 off-minute next to the grid
        ("step_count", _d("2026-12-01"), 1300, 1310),
        ("step_count", _d("2026-12-02"), 1400, 1400),  # clean
        ("heart_rate", _d("2026-11-30"), 900, 901),
    ]
    out = detect_off_grid(rows)
    assert [o.metric for o in out] == ["step_count", "heart_rate"]
    s = out[0]
    assert (s.rows, s.days, s.first_day, s.last_day) == (310, 2, _d("2026-11-30"), _d("2026-12-01"))


def test_detect_off_grid_ignores_raw_readings_and_tiny_days():
    rows = [
        ("step_count", _d("2026-10-01"), 369, 21934),  # raw readings: ~1/60 on :00 by chance
        ("walking_speed", _d("2026-10-01"), 0, 40),  # all off-minute, no grid to be off
        ("stair_speed_up", _d("2026-10-01"), 2, 6),  # too few rows to judge
    ]
    assert detect_off_grid(rows) == []


def test_summarize_mixed_sources_aggregates_per_metric():
    rows = [
        ("heart_rate", _d("2026-10-14"), 400),
        ("heart_rate", _d("2026-10-15"), 9),
        ("dietary_water", _d("2026-10-14"), 4),
        ("step_count", _d("2026-10-14"), 0),
    ]
    out = summarize_mixed_sources(rows)
    assert [(m.metric, m.minutes, m.days) for m in out] == [("heart_rate", 409, 2), ("dietary_water", 4, 1)]


def test_audit_reports_sample_integrity(caplog):
    report = AuditReport(
        min_overlap=42,
        off_grid=detect_off_grid([("step_count", _d("2026-11-30"), 1200, 1500)]),
        mixed_sources=summarize_mixed_sources([("heart_rate", _d("2026-10-14"), 400)]),
    )
    with caplog.at_level("INFO", logger="healthlog.audit"):
        _log_report(report)
    samples = [r for r in caplog.records if r.getMessage().startswith("samples:")]
    warn = [r.getMessage() for r in samples if r.levelname == "WARNING"]
    assert len(warn) == 2
    assert "300 off-minute" in warn[0] and "400 minute(s)" in warn[1]
    assert any("max_tuples_decompressed_per_dml_transaction" in r.getMessage() for r in caplog.records)


def test_audit_reports_clean_samples(caplog):
    with caplog.at_level("INFO", logger="healthlog.audit"):
        _log_report(AuditReport(min_overlap=42))
    lines = [r for r in caplog.records if r.getMessage().startswith("samples:")]
    assert len(lines) == 2 and all(r.levelname == "INFO" for r in lines)


def _row(db, time: str, source: str, metric: str = "step_count") -> None:
    db.execute(
        text("INSERT INTO metric_samples (time, metric, source, qty) VALUES (:t, :m, :s, 1)"),
        {"t": dt.datetime.fromisoformat(time), "m": metric, "s": source},
    )


def test_read_sample_integrity_against_the_database(db):
    # A minute-grouped day: twelve whole minutes, plus one Since-Last-Sync bucket
    # (10:42:18) that does not dedup against the 10:42:00 one.
    for minute in range(30, 42):
        _row(db, f"2026-03-10T10:{minute:02d}:00+00:00", "")
    _row(db, "2026-03-10T10:42:18+00:00", "")
    # iOS 27 switch-over: the same minute stored unnamed and under a device name.
    _row(db, "2026-03-11T09:00:00+00:00", "", metric="heart_rate")
    _row(db, "2026-03-11T09:00:00+00:00", "Apple Watch", metric="heart_rate")
    # Two named sources splitting one minute: normal, not flagged.
    _row(db, "2026-03-11T09:01:00+00:00", "Apple Watch", metric="heart_rate")
    _row(db, "2026-03-11T09:01:00+00:00", "Apple Watch|iPhone", metric="heart_rate")

    off_grid, mixed = read_sample_integrity(db, "UTC")

    assert [(o.metric, o.rows, o.days, o.first_day) for o in off_grid] == [("step_count", 1, 1, _d("2026-03-10"))]
    assert [(m.metric, m.minutes, m.first_day) for m in mixed] == [("heart_rate", 1, _d("2026-03-11"))]
