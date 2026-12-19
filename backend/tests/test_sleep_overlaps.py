"""Overlapping same-source sleep sessions (#157) and merged-nap windows."""

from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import func, select

from app.audit import summarize_sleep_windows
from app.ingest import parse_payload, resolve_sleep_overlaps, store, store_sleep
from app.models import SleepSession
from app.sleep_window import capped_sleep_end, has_merged_gap

WATCH = "Apple Watch"
TZ = dt.timezone(dt.timedelta(hours=2))


def _t(day: int, hm: str) -> dt.datetime:
    h, m = map(int, hm.split(":"))
    return dt.datetime(2026, 8, day, h, m, tzinfo=TZ)


def _row(start, end, total, *, awake=0.5, source=WATCH, segments=False, **extra) -> dict:
    return {
        "sleep_start": start,
        "sleep_end": end,
        "source": source,
        "total_sleep_h": total,
        "awake_h": awake,
        "from_segments": segments,
        **extra,
    }


def _summary(start: str, end: str, total: float, asleep: float = 0.0) -> dict:
    """One aggregated HAE sleep summary (Aggregate Data on)."""
    return {
        "date": "2026-08-28 00:00:00 +0200",
        "sleepStart": f"2026-08-{start} +0200",
        "sleepEnd": f"2026-08-{end} +0200",
        "inBedStart": f"2026-08-{start} +0200",
        "inBedEnd": f"2026-08-{end} +0200",
        "deep": 0.9,
        "core": total - asleep - 2.1,
        "rem": 1.2,
        "asleep": asleep,
        "awake": 1.0,
        "inBed": 0,
        "totalSleep": total,
        "source": WATCH,
    }


def _seg(stage: str, start: str, end: str) -> dict:
    return {
        "value": stage,
        "startDate": f"2026-08-{start} +0200",
        "endDate": f"2026-08-{end} +0200",
        "qty": 0.0,
        "source": WATCH,
    }


def _payload(*points: dict) -> dict:
    return {"data": {"metrics": [{"name": "sleep_analysis", "units": "hr", "data": list(points)}]}}


def _rows(db) -> list[SleepSession]:
    db.expire_all()  # the Core upsert bypasses the ORM identity map
    return db.execute(select(SleepSession).order_by(SleepSession.sleep_start, SleepSession.sleep_end)).scalars().all()


def _count(db) -> int:
    return db.execute(select(func.count()).select_from(SleepSession)).scalar_one()


# --- resolve_sleep_overlaps (pure) -----------------------------------------


def test_later_ending_fuller_capture_wins_over_partial():
    partial = _row(_t(27, "23:10"), _t(28, "04:48"), 5.2)
    full = _row(_t(27, "23:10"), _t(28, "07:02"), 7.1)
    assert resolve_sleep_overlaps([partial, full]) == [full]


def test_split_night_variant_overlap_not_containment():
    early = _row(_t(27, "23:10"), _t(28, "05:15"), 5.5)
    late = _row(_t(28, "01:30"), _t(28, "07:02"), 5.3)
    assert resolve_sleep_overlaps([early, late]) == [early]


def test_separate_nap_and_other_source_are_kept():
    night = _row(_t(27, "23:10"), _t(28, "07:02"), 7.1)
    nap = _row(_t(28, "14:00"), _t(28, "14:40"), 0.6)
    other = _row(_t(27, "23:00"), _t(28, "07:00"), 7.0, source="AutoSleep")
    assert len(resolve_sleep_overlaps([night, nap, other])) == 3


def test_segment_rows_beat_an_aggregated_summary():
    merged = _row(_t(27, "22:10"), _t(28, "13:50"), 8.0)
    night = _row(_t(27, "22:10"), _t(28, "06:05"), 7.0, segments=True)
    nap = _row(_t(28, "13:00"), _t(28, "13:50"), 1.0, segments=True)
    kept = resolve_sleep_overlaps([merged, night, nap])
    assert merged not in kept and night in kept and nap in kept


def test_tie_keeps_the_stored_row_and_windowless_rows_pass_through():
    stored = _row(_t(27, "23:10"), _t(28, "07:02"), 7.1, id=1)
    new = _row(_t(27, "23:20"), _t(28, "07:05"), 7.1)
    no_end = _row(_t(27, "23:00"), None, 7.0)
    kept = resolve_sleep_overlaps([new, stored, no_end])
    assert stored in kept and no_end in kept and new not in kept


# --- store_sleep (DB) --------------------------------------------------------


def test_partial_then_later_ending_full_night_keeps_one_row(db):
    store(db, parse_payload(_payload(_summary("27 23:10:00", "28 04:48:00", 5.2))))
    db.flush()
    store(db, parse_payload(_payload(_summary("27 23:10:00", "28 07:02:00", 7.1))))
    db.flush()
    [row] = _rows(db)
    assert row.sleep_end == _t(28, "07:02") and row.total_sleep_h == 7.1


def test_full_night_is_not_replaced_by_a_later_partial(db):
    store(db, parse_payload(_payload(_summary("27 23:10:00", "28 07:02:00", 7.1))))
    db.flush()
    store(db, parse_payload(_payload(_summary("27 23:10:00", "28 04:48:00", 5.2))))
    db.flush()
    [row] = _rows(db)
    assert row.total_sleep_h == 7.1


def test_segments_replace_an_aggregated_night_with_merged_nap(db):
    # Aggregated: the night, then the same day re-sent with a nap folded in.
    store(db, parse_payload(_payload(_summary("27 22:10:00", "28 06:05:00", 7.0))))
    store(db, parse_payload(_payload(_summary("27 22:10:00", "28 13:50:00", 8.0, asleep=1.0))))
    db.flush()
    [merged] = _rows(db)
    assert merged.sleep_end == _t(28, "13:50") and not merged.from_segments

    # After switching to per-stage segments the re-sent day splits night and nap.
    store(
        db,
        parse_payload(
            _payload(
                _seg("Core", "27 22:10:00", "28 03:00:00"),
                _seg("Deep", "28 03:00:00", "28 04:00:00"),
                _seg("REM", "28 04:00:00", "28 06:05:00"),
                _seg("Asleep", "28 13:00:00", "28 13:50:00"),
            )
        ),
    )
    db.flush()
    night, nap = _rows(db)
    assert night.from_segments and nap.from_segments
    assert night.sleep_end == _t(28, "06:05") and nap.sleep_start == _t(28, "13:00")


def test_aggregated_resend_does_not_overwrite_segment_rows(db):
    store(db, parse_payload(_payload(_seg("Core", "27 22:00:00", "28 06:00:00"))))
    db.flush()
    store(db, parse_payload(_payload(_summary("27 22:00:00", "28 06:00:00", 9.0))))
    db.flush()
    [row] = _rows(db)
    assert row.from_segments and row.total_sleep_h == 8.0


def test_same_awakening_upgrade_counts_as_update_not_insert(db):
    assert store_sleep(db, parse_payload(_payload(_summary("28 01:00:00", "28 07:02:00", 5.0))).sleep_rows) == 1
    db.flush()
    assert store_sleep(db, parse_payload(_payload(_summary("27 23:10:00", "28 07:02:00", 7.1))).sleep_rows) == 0
    db.flush()
    assert _count(db) == 1 and _rows(db)[0].total_sleep_h == 7.1


# --- migration 0029 cleanup (pure) -----------------------------------------


def _migration():
    path = Path(__file__).parents[1] / "migrations" / "versions" / "0029_sleep_overlap_resolution.py"
    spec = importlib.util.spec_from_file_location("m0029", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_keeps_fullest_of_overlapping_rows_and_separate_naps():
    def r(id_, start, end, total, source=WATCH):
        return SimpleNamespace(id=id_, source=source, sleep_start=start, sleep_end=end, total_sleep_h=total)

    rows = [
        r(1, _t(27, "22:10"), _t(28, "06:05"), 7.0),
        r(2, _t(27, "22:10"), _t(28, "13:50"), 8.0),
        r(3, _t(28, "21:30"), _t(29, "06:00"), 7.0),
        r(4, _t(29, "14:00"), _t(29, "14:40"), 0.6),
        r(5, _t(27, "22:00"), _t(28, "06:00"), 7.5, source="AutoSleep"),
    ]
    assert _migration()._losers(rows) == [1]


# --- sleep_window + audit (pure) -------------------------------------------


def test_merged_nap_window_is_capped_to_recorded_time():
    start, end = _t(27, "22:10"), _t(28, "13:50")
    assert has_merged_gap(start, end, 8.0, 1.0, False)
    assert capped_sleep_end(start, end, 8.0, 1.0, False) == start + dt.timedelta(hours=9.0)
    # Segment rows and a normal night are left alone.
    assert capped_sleep_end(start, end, 8.0, 1.0, True) == end
    night_end = _t(28, "06:05")
    assert capped_sleep_end(start, night_end, 7.0, 1.0, False) == night_end


def test_audit_counts_merged_naps_and_overlaps():
    rows = [
        (_t(27, "22:10"), _t(28, "13:50"), 8.0, 1.0, False, dt.date(2026, 8, 28)),
        (_t(28, "21:30"), _t(29, "06:00"), 7.5, 1.0, False, dt.date(2026, 8, 29)),
        (_t(29, "21:00"), _t(30, "12:00"), 7.0, 0.5, True, dt.date(2026, 8, 30)),
    ]
    check = summarize_sleep_windows(rows, overlapping_pairs=2)
    assert (check.sessions, check.merged, check.overlapping_pairs) == (3, 1, 2)
    assert check.first_day == check.last_day == dt.date(2026, 8, 28)


def test_body_battery_sleep_interval_is_cut_at_the_merged_nap(db):
    from app.analysis.load import load_sleep_intervals

    store(db, parse_payload(_payload(_summary("27 22:10:00", "28 13:50:00", 8.0, asleep=1.0))))
    db.flush()
    [(start, end, eff)] = load_sleep_intervals(db, _t(27, "12:00"), _t(29, "12:00"))
    assert start == _t(27, "22:10")
    assert end == _t(27, "22:10") + dt.timedelta(hours=9.0)  # not 13:50
    assert abs(eff - 8.0 / 9.0) < 1e-6  # in-bed time cut too, not the whole window
