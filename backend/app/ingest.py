"""HAE payload parser + idempotent storage.

``parse_payload`` is a pure function (no DB) returning normalised rows, so it
is unit-tested directly. ``store`` performs idempotent upserts via Postgres
``ON CONFLICT``. Unknown metrics are accepted, never rejected: they are stored
and auto-registered as ``secondary`` stubs (ARCHITECTURE.md §4.0/§5).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import literal_column

from . import units
from .health_vocab import canonical_medication_status, canonical_severity, canonical_symptom
from .models import (
    EcgRecording,
    HeartRateNotification,
    MedicationDose,
    MetricRegistry,
    MetricSample,
    RawIngest,
    SleepSession,
    StateOfMind,
    Symptom,
    Workout,
    WorkoutHrSample,
    WorkoutRoutePoint,
)
from .registry import METRIC_REGISTRY, SLEEP_METRIC, value_in_bounds
from .timeutil import parse_hae_datetime
from .workout_types import canonical_workout_type

log = logging.getLogger("healthlog.ingest")


@dataclass
class ParsedPayload:
    metric_rows: list[dict] = field(default_factory=list)
    sleep_rows: list[dict] = field(default_factory=list)
    workout_rows: list[dict] = field(default_factory=list)
    # Intra-workout HR samples (heartRateData) -> workout_hr_samples.
    workout_hr_rows: list[dict] = field(default_factory=list)
    # Intra-workout GPS route (route) -> workout_route_points.
    workout_route_rows: list[dict] = field(default_factory=list)
    # Metrics seen in the payload that are absent from the registry seed.
    unknown_metrics: dict[str, str] = field(default_factory=dict)  # metric -> unit
    flagged_units: list[tuple[str, str]] = field(default_factory=list)  # (metric, unit)
    # Values dropped for falling outside the registry plausibility envelope; the
    # raw payload is still archived verbatim, so a re-derive can recover them.
    implausible: list[tuple[str, float]] = field(default_factory=list)  # (metric, value)
    # Workouts dropped for a missing/unparseable id; surfaced like the other
    # data-quality counters so they never vanish silently. (raw_id, name)
    dropped_workouts: list[tuple[str, str]] = field(default_factory=list)
    # Apple Health State of Mind entries (stateOfMind) -> state_of_mind.
    state_of_mind_rows: list[dict] = field(default_factory=list)
    # State of Mind entries dropped for a missing/unparseable id or start time. (raw_id, kind)
    dropped_state_of_mind: list[tuple[str, str]] = field(default_factory=list)
    # sleep_analysis points that could not become a night: an aggregated point
    # without sleepStart, an unusable stage segment, or a night of segments with
    # no asleep stage at all. (reason, stage)
    dropped_sleep: list[tuple[str, str]] = field(default_factory=list)
    # Apple Health symptoms (symptoms) -> symptoms; medication doses (medications) -> medication_doses.
    symptom_rows: list[dict] = field(default_factory=list)
    medication_rows: list[dict] = field(default_factory=list)
    # Entries dropped for a missing name or start time. (name, data type)
    dropped_entries: list[tuple[str, str]] = field(default_factory=list)
    # Apple Watch heart rate notifications (heartRateNotifications) -> heart_rate_notifications;
    # ECG recordings (ecg) -> ecg_recordings, as summaries without the waveform.
    heart_notification_rows: list[dict] = field(default_factory=list)
    ecg_rows: list[dict] = field(default_factory=list)


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _keep_value(metric: str, value: float | None, out: ParsedPayload) -> bool:
    """False if ``value`` falls outside the metric's plausibility envelope (and
    records it on ``out.implausible`` so the count surfaces); True when it should
    be stored. The value must already be in the canonical unit, so a flagged
    (unconverted, foreign-unit) value is never routed through here."""
    if value_in_bounds(metric, value):
        return True
    out.implausible.append((metric, value))
    return False


def _parse_metric(name: str, payload_unit: str | None, point: dict, out: ParsedPayload) -> None:
    ts = parse_hae_datetime(point.get("date"))
    if ts is None:
        return
    source = point.get("source") or ""

    # Two shapes: aggregated {Min,Avg,Max} (only heart_rate in practice) or
    # a single {qty}. Fill whichever the payload provides.
    has_minmax = any(k in point for k in ("Min", "Avg", "Max"))
    raw_unit = point.get("units") or payload_unit

    if has_minmax:
        norm_avg = units.normalise(name, raw_unit, _num(point.get("Avg")))
        if norm_avg.flagged:
            out.flagged_units.append((name, raw_unit or ""))
        elif not _keep_value(name, norm_avg.value, out):
            return  # representative value implausible -> drop (raw archive keeps it)
        out.metric_rows.append(
            {
                "time": ts,
                "metric": name,
                "source": source,
                "unit": norm_avg.unit,
                "qty": None,
                "vmin": units.normalise(name, raw_unit, _num(point.get("Min"))).value,
                "vavg": norm_avg.value,
                "vmax": units.normalise(name, raw_unit, _num(point.get("Max"))).value,
                "n": None,
            }
        )
    else:
        norm = units.normalise(name, raw_unit, _num(point.get("qty")))
        if norm.flagged:
            out.flagged_units.append((name, raw_unit or ""))
        elif not _keep_value(name, norm.value, out):
            return  # value implausible -> drop (raw archive keeps it)
        out.metric_rows.append(
            {
                "time": ts,
                "metric": name,
                "source": source,
                "unit": norm.unit,
                "qty": norm.value,
                "vmin": None,
                "vavg": None,
                "vmax": None,
                "n": None,
            }
        )

    if name not in METRIC_REGISTRY:
        out.unknown_metrics.setdefault(name, raw_unit or "")


def _parse_sleep(point: dict, out: ParsedPayload, segments: list[dict]) -> None:
    """One ``sleep_analysis`` point. Aggregated (``sleepStart`` + phase hours)
    becomes a row directly; an unaggregated stage segment is collected into
    ``segments`` and folded into nights once the whole payload is read."""
    if "value" in point and ("startDate" in point or "endDate" in point):
        _parse_sleep_segment(point, out, segments)
        return
    start = parse_hae_datetime(point.get("sleepStart"))
    if start is None:
        out.dropped_sleep.append(("no sleepStart", ""))
        return
    date_field = parse_hae_datetime(point.get("date"))
    out.sleep_rows.append(
        {
            "sleep_start": start,
            "sleep_end": parse_hae_datetime(point.get("sleepEnd")),
            "in_bed_start": parse_hae_datetime(point.get("inBedStart")),
            "in_bed_end": parse_hae_datetime(point.get("inBedEnd")),
            "source": point.get("source") or "",
            "sleep_date": date_field.date() if date_field else None,
            "total_sleep_h": _num(point.get("totalSleep")),
            "deep_h": _num(point.get("deep")),
            "core_h": _num(point.get("core")),
            "rem_h": _num(point.get("rem")),
            "awake_h": _num(point.get("awake")),
            "asleep_h": _num(point.get("asleep")),
            "in_bed_h": _num(point.get("inBed")),
            "from_segments": False,
        }
    )


# Unaggregated sleep (HAE "Aggregate Data" off, e.g. a history export) arrives as
# one point per stage segment instead of one summary per night. Stage -> the
# sleep_sessions hour column it adds to; "Asleep"/"Unspecified" are Apple's
# uncategorised sleep (sources without stage tracking).
_SLEEP_STAGE_COLUMNS = {
    "core": "core_h",
    "deep": "deep_h",
    "rem": "rem_h",
    "asleep": "asleep_h",
    "unspecified": "asleep_h",
    "awake": "awake_h",
    "in bed": "in_bed_h",
}
_ASLEEP_COLUMNS = ("core_h", "deep_h", "rem_h", "asleep_h")
# Segments further apart than this start a new sleep period (a nap, the next
# night); shorter gaps (watch briefly off) stay within one night.
SLEEP_SESSION_GAP = dt.timedelta(hours=3)


def _parse_sleep_segment(point: dict, out: ParsedPayload, segments: list[dict]) -> None:
    stage = point.get("value")
    column = _SLEEP_STAGE_COLUMNS.get(str(stage or "").strip().lower())
    start = parse_hae_datetime(point.get("startDate"))
    end = parse_hae_datetime(point.get("endDate"))
    if column is None or start is None or end is None or end < start:
        out.dropped_sleep.append(("unusable segment", str(stage or "")))
        return
    segments.append({"start": start, "end": end, "column": column, "source": point.get("source") or ""})


def _hours(seconds: float) -> float:
    return seconds / 3600.0


def _union_seconds(intervals: list[tuple[dt.datetime, dt.datetime]]) -> float:
    """Total covered time of possibly overlapping intervals (overlap counted once)."""
    total, cur_start, cur_end = 0.0, None, None
    for start, end in sorted(intervals):
        if cur_end is None or start > cur_end:
            if cur_end is not None:
                total += (cur_end - cur_start).total_seconds()
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    if cur_end is not None:
        total += (cur_end - cur_start).total_seconds()
    return total


def _fold_night(night: list[dict]) -> dict | None:
    """One sleep period's segments -> a sleep_sessions row, or None if it holds
    no asleep stage. Stages come from a single source (the one with the most
    asleep time) so two trackers recording the same night never double-count;
    the in-bed window spans every source (often only the iPhone records it)."""
    asleep_by_source: dict[str, float] = {}
    for s in night:
        if s["column"] in _ASLEEP_COLUMNS:
            secs = (s["end"] - s["start"]).total_seconds()
            asleep_by_source[s["source"]] = asleep_by_source.get(s["source"], 0.0) + secs
    if not asleep_by_source:
        return None
    primary = max(asleep_by_source, key=lambda src: (asleep_by_source[src], src))

    stages = [s for s in night if s["source"] == primary and s["column"] != "in_bed_h"]
    hours: dict[str, float] = {}
    for s in stages:
        hours[s["column"]] = hours.get(s["column"], 0.0) + _hours((s["end"] - s["start"]).total_seconds())
    asleep = [s for s in stages if s["column"] in _ASLEEP_COLUMNS]
    sleep_end = max(s["end"] for s in asleep)
    in_bed = [(s["start"], s["end"]) for s in night if s["column"] == "in_bed_h"]

    return {
        "sleep_start": min(s["start"] for s in asleep),
        "sleep_end": sleep_end,
        "in_bed_start": min(start for start, _ in in_bed) if in_bed else None,
        "in_bed_end": max(end for _, end in in_bed) if in_bed else None,
        "source": primary,
        # The segment timestamps carry the phone's local offset, so this is the
        # local wake-up day, matching HAE's aggregated `date`.
        "sleep_date": sleep_end.date(),
        "total_sleep_h": sum(hours.get(c, 0.0) for c in _ASLEEP_COLUMNS),
        "deep_h": hours.get("deep_h"),
        "core_h": hours.get("core_h"),
        "rem_h": hours.get("rem_h"),
        "awake_h": hours.get("awake_h"),
        "asleep_h": hours.get("asleep_h"),
        "in_bed_h": _hours(_union_seconds(in_bed)) if in_bed else None,
        "from_segments": True,
    }


def fold_sleep_segments(segments: list[dict]) -> tuple[list[dict], int]:
    """Fold unaggregated stage segments into one row per sleep period. Pure.

    Segments are ordered by start and split into periods wherever the gap to
    everything before exceeds ``SLEEP_SESSION_GAP``; each period becomes one
    ``sleep_sessions`` row in the aggregated shape, so the (sleep_end, source)
    upsert and the ``sleep_nightly`` view treat both shapes alike. Returns the
    rows and the number of periods dropped for holding no asleep stage."""
    periods: list[list[dict]] = []
    period_end: dt.datetime | None = None
    for s in sorted(segments, key=lambda s: (s["start"], s["end"])):
        if period_end is None or s["start"] - period_end > SLEEP_SESSION_GAP:
            periods.append([])
            period_end = s["end"]
        periods[-1].append(s)
        period_end = max(period_end, s["end"])
    rows = [row for row in (_fold_night(p) for p in periods) if row is not None]
    return rows, len(periods) - len(rows)


def _qty_of(obj) -> float | None:
    """HAE scalars come as {qty, units} dicts (or sometimes bare numbers)."""
    if isinstance(obj, dict):
        return _num(obj.get("qty"))
    return _num(obj)


def _energy_kcal(obj, out: ParsedPayload) -> float | None:
    """Workout energy ships in kJ; convert to the canonical kcal.

    An unknown unit is kept as-is *and flagged* — mirroring the point-metric
    unit guard — so a unit change in a future HAE version surfaces in the
    counters instead of silently storing wrong numbers as kcal."""
    if not isinstance(obj, dict):
        return _num(obj)
    qty = _num(obj.get("qty"))
    if qty is None:
        return None
    unit = obj.get("units")
    if unit and unit != "kcal":
        converted = units.convert(qty, unit, "kcal")
        if converted is None:
            out.flagged_units.append(("workout_energy", unit))
            return qty
        return converted
    return qty


def _hr_sample_bpm(point: dict) -> float | None:
    """Representative HR of one heartRateData sample.

    HAE ships per-minute buckets ({Min, Avg, Max}); the ``Avg`` is the
    representative rate. A bare ``{qty}`` shape is tolerated as a fallback.
    """
    if not isinstance(point, dict):
        return None
    return _num(point.get("Avg")) if point.get("Avg") is not None else _num(point.get("qty"))


def _route_coords(point: dict) -> tuple[float, float, float | None, float | None] | None:
    """Lat/lon (+ optional altitude in m, speed in m/s) of one ``route`` point.

    Spans both HAE schema versions: v2 ships ``latitude``/``longitude`` (plus
    speed and accuracy fields), v1 ships abbreviated ``lat``/``lon``. A point
    without a usable coordinate pair is skipped.
    """
    if not isinstance(point, dict):
        return None
    lat = _num(point.get("latitude")) if point.get("latitude") is not None else _num(point.get("lat"))
    lon = _num(point.get("longitude")) if point.get("longitude") is not None else _num(point.get("lon"))
    if lat is None or lon is None:
        return None
    return lat, lon, _num(point.get("altitude")), _num(point.get("speed"))


def _parse_workout(w: dict, out: ParsedPayload, type_map: dict[str, str] | None = None) -> None:
    raw_id = w.get("id")
    if not raw_id:
        out.dropped_workouts.append(("", str(w.get("name") or "")))
        return
    try:
        hae_id = uuid.UUID(str(raw_id))
    except ValueError:
        out.dropped_workouts.append((str(raw_id), str(w.get("name") or "")))
        return

    # Intra-workout HR time series (only sometimes present). Each usable sample
    # (timestamp + rate) becomes one workout_hr_samples row; (hae_id, ts) keeps
    # it idempotent across replayed payloads.
    hr_series = w.get("heartRateData")
    if isinstance(hr_series, list):
        for point in hr_series:
            if not isinstance(point, dict):
                continue
            ts = parse_hae_datetime(point.get("date"))  # None for a malformed sample -> skipped
            bpm = _hr_sample_bpm(point)
            if ts is not None and bpm is not None:
                out.workout_hr_rows.append({"workout_hae_id": hae_id, "ts": ts, "bpm": bpm})

    # Intra-workout GPS route (only present for outdoor GPS workouts when the
    # operator enables route export). Each (timestamp + coordinate) becomes one
    # workout_route_points row; (hae_id, ts) keeps it idempotent across replays.
    route = w.get("route")
    if isinstance(route, list):
        for point in route:
            coords = _route_coords(point)
            if coords is None:
                continue
            ts = parse_hae_datetime(point.get("timestamp"))
            if ts is None:
                continue  # a malformed timestamp skips the point, not the payload
            lat, lon, altitude_m, speed_mps = coords
            out.workout_route_rows.append(
                {
                    "workout_hae_id": hae_id,
                    "ts": ts,
                    "lat": lat,
                    "lon": lon,
                    "altitude_m": altitude_m,
                    "speed_mps": speed_mps,
                }
            )

    hr = w.get("heartRate") if isinstance(w.get("heartRate"), dict) else {}
    name = w.get("name")
    out.workout_rows.append(
        {
            "hae_id": hae_id,
            "start_time": parse_hae_datetime(w.get("start")),
            "end_time": parse_hae_datetime(w.get("end")),
            "name": name,
            "canonical_type": canonical_workout_type(name, type_map),
            "location": w.get("location"),
            "is_indoor": w.get("isIndoor"),
            "duration_s": _num(w.get("duration")),
            "total_energy_kcal": _energy_kcal(w.get("totalEnergy"), out),
            "active_energy_kcal": _energy_kcal(w.get("activeEnergyBurned"), out),
            "distance_km": _qty_of(w.get("distance")),
            "avg_hr": _qty_of(hr.get("avg")) if hr else _qty_of(w.get("avgHeartRate")),
            "max_hr": _qty_of(hr.get("max")) if hr else _qty_of(w.get("maxHeartRate")),
            "hr_recovery": _qty_of(w.get("heartRateRecovery"))
            if isinstance(w.get("heartRateRecovery"), dict)
            else None,
            "intensity": _qty_of(w.get("intensity")),
            "elevation_up_m": _qty_of(w.get("elevationUp")),
            "temperature_c": _qty_of(w.get("temperature")),
            "humidity_pct": _qty_of(w.get("humidity")),
            "source": _source_name(w.get("source")) or None,
        }
    )


# Apple's valence scale; anything outside it is a malformed value, not a mood.
_VALENCE_RANGE = (-1.0, 1.0)


def _str_list(value) -> list[str]:
    """Labels/associations as a clean list of strings (non-strings skipped)."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v]


def _parse_state_of_mind(entry: dict, out: ParsedPayload) -> None:
    raw_id = entry.get("id")
    kind = entry.get("kind")
    try:
        hae_id = uuid.UUID(str(raw_id)) if raw_id else None
    except ValueError:
        hae_id = None
    start = parse_hae_datetime(entry.get("start"))
    if hae_id is None or start is None:
        out.dropped_state_of_mind.append((str(raw_id or ""), str(kind or "")))
        return

    valence = _num(entry.get("valence"))
    if valence is not None and not _VALENCE_RANGE[0] <= valence <= _VALENCE_RANGE[1]:
        out.implausible.append(("state_of_mind_valence", valence))
        valence = None  # keep the entry (labels still count); the raw archive keeps the value

    out.state_of_mind_rows.append(
        {
            "hae_id": hae_id,
            "start_time": start,
            "end_time": parse_hae_datetime(entry.get("end")),
            "kind": kind,
            "valence": valence,
            "valence_classification": entry.get("valenceClassification"),
            "labels": _str_list(entry.get("labels")),
            "associations": _str_list(entry.get("associations")),
        }
    )


def _bool_or_none(value) -> bool | None:
    return value if isinstance(value, bool) else None


def _text_or_none(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse_symptom(entry: dict, out: ParsedPayload) -> None:
    """One HAE symptom entry. No id is shipped, so (start, raw name, source) is
    the key; the localised name and severity get canonical slugs next to them."""
    name = _text_or_none(entry.get("name"))
    start = parse_hae_datetime(entry.get("start"))
    if name is None or start is None:
        out.dropped_entries.append((str(entry.get("name") or ""), "symptom"))
        return
    severity_raw = _text_or_none(entry.get("severity"))
    out.symptom_rows.append(
        {
            "start_time": start,
            "end_time": parse_hae_datetime(entry.get("end")),
            "name": name,
            "symptom": canonical_symptom(name),
            "severity_raw": severity_raw,
            "severity": canonical_severity(severity_raw),
            "source": entry.get("source") or "",
            "user_entered": _bool_or_none(entry.get("userEntered")),
            "cycle_start": _bool_or_none(entry.get("cycleStart")),
        }
    )


def _parse_medication(entry: dict, out: ParsedPayload) -> None:
    """One HAE medication dose event (iOS 26). No id and no source are shipped;
    a dose is keyed by the medication's display name and its scheduled time,
    falling back to the logging time for an as-needed dose."""
    medication = _text_or_none(entry.get("displayText"))
    start = parse_hae_datetime(entry.get("start"))
    if medication is None or start is None:
        out.dropped_entries.append((str(entry.get("displayText") or ""), "medication"))
        return
    scheduled = parse_hae_datetime(entry.get("scheduledDate"))
    status_raw = _text_or_none(entry.get("status"))
    codings = entry.get("codings")
    out.medication_rows.append(
        {
            "medication": medication,
            "dose_time": scheduled or start,
            "start_time": start,
            "end_time": parse_hae_datetime(entry.get("end")),
            "scheduled_time": scheduled,
            "status_raw": status_raw,
            "status": canonical_medication_status(status_raw),
            "dosage": _num(entry.get("dosage")),
            "scheduled_dosage": _num(entry.get("scheduledDosage")),
            "units": _text_or_none(entry.get("units")),
            "nickname": _text_or_none(entry.get("nickname")),
            "form": _text_or_none(entry.get("form")),
            "is_archived": _bool_or_none(entry.get("isArchived")),
            "codings": codings if isinstance(codings, list) else None,
        }
    )


def _source_name(value) -> str:
    """HAE ships ``source`` as a plain string in most sections, but as
    ``{name, identifier}`` in heart rate notifications and workouts."""
    if isinstance(value, dict):
        value = value.get("name") or value.get("identifier")
    return value.strip() if isinstance(value, str) else ""


def _parse_heart_notification(entry: dict, out: ParsedPayload) -> None:
    """One Apple Watch heart rate notification. No id is shipped, so (start,
    kind, source) is the key; the heart-rate samples behind the alert are
    summarised (the raw archive keeps them)."""
    kind = _text_or_none(entry.get("heartNotification"))
    start = parse_hae_datetime(entry.get("start"))
    if kind is None or start is None:
        out.dropped_entries.append((str(entry.get("heartNotification") or ""), "heart_rate_notification"))
        return
    samples = entry.get("heartRateData")
    rates = [
        q
        for q in (_num(s.get("qty")) for s in (samples if isinstance(samples, list) else []) if isinstance(s, dict))
        if q is not None
    ]
    out.heart_notification_rows.append(
        {
            "start_time": start,
            "end_time": parse_hae_datetime(entry.get("end")),
            "kind": kind,
            "threshold": _num(entry.get("threshold")),
            "source": _source_name(entry.get("source")),
            "hr_min": min(rates) if rates else None,
            "hr_avg": sum(rates) / len(rates) if rates else None,
            "hr_max": max(rates) if rates else None,
            "hr_samples": len(rates) if rates else None,
        }
    )


def _parse_ecg(entry: dict, out: ParsedPayload) -> None:
    """One ECG recording, as a summary. The voltage waveform is deliberately
    not stored (ARCHITECTURE §10); an inconclusive recording reports an average
    heart rate of 0, which is stored as NULL."""
    start = parse_hae_datetime(entry.get("start"))
    if start is None:
        out.dropped_entries.append((str(entry.get("classification") or ""), "ecg"))
        return
    average = _num(entry.get("averageHeartRate"))
    voltages = entry.get("voltageMeasurements")
    count = _num(entry.get("numberOfVoltageMeasurements"))
    if count is None and isinstance(voltages, list):
        count = len(voltages)
    out.ecg_rows.append(
        {
            "start_time": start,
            "end_time": parse_hae_datetime(entry.get("end")),
            "classification": _text_or_none(entry.get("classification")),
            "average_heart_rate": average if average else None,
            "sampling_frequency": _num(entry.get("samplingFrequency")),
            "voltage_samples": int(count) if count is not None else None,
            "source": _source_name(entry.get("source")),
        }
    )


def parse_payload(payload: dict, type_map: dict[str, str] | None = None) -> ParsedPayload:
    """Translate an HAE payload into normalised rows. Pure, DB-free.

    ``type_map`` is the operator's ``workouts.type_map`` from config.yaml:
    it maps custom localised workout names to canonical type slugs and is
    layered on top of the built-in map (config wins, built-in is the fallback).
    Pass ``None`` to use the built-in map only.
    """
    out = ParsedPayload()
    data = payload.get("data") or {}
    sleep_segments: list[dict] = []

    for metric in data.get("metrics") or []:
        name = metric.get("name")
        if not name:
            continue
        unit = metric.get("units")
        points = metric.get("data") or []
        if name == SLEEP_METRIC:
            for point in points:
                if isinstance(point, dict):
                    _parse_sleep(point, out, sleep_segments)
            continue
        for point in points:
            _parse_metric(name, unit, point, out)

    if sleep_segments:
        rows, empty_periods = fold_sleep_segments(sleep_segments)
        out.sleep_rows.extend(rows)
        out.dropped_sleep.extend([("no asleep stage in period", "")] * empty_periods)

    for w in data.get("workouts") or []:
        _parse_workout(w, out, type_map)

    for entry in data.get("stateOfMind") or []:
        if isinstance(entry, dict):
            _parse_state_of_mind(entry, out)

    for entry in data.get("symptoms") or []:
        if isinstance(entry, dict):
            _parse_symptom(entry, out)

    for entry in data.get("medications") or []:
        if isinstance(entry, dict):
            _parse_medication(entry, out)

    for entry in data.get("heartRateNotifications") or []:
        if isinstance(entry, dict):
            _parse_heart_notification(entry, out)

    for entry in data.get("ecg") or []:
        if isinstance(entry, dict):
            _parse_ecg(entry, out)

    return out


def _auto_register(db: Session, unknown: dict[str, str]) -> None:
    """Insert a secondary stub for each unknown metric (idempotent)."""
    for metric, unit in unknown.items():
        stmt = (
            pg_insert(MetricRegistry)
            .values(
                metric=metric,
                display_name=metric,
                unit_canonical=unit or None,
                agg_default="sum",
                category="unknown",
                tier="secondary",
                auto_registered=True,
            )
            .on_conflict_do_nothing(index_elements=["metric"])
        )
        db.execute(stmt)
        log.info("auto-registered unknown metric: %s (unit=%s)", metric, unit or "?")


@dataclass
class StoreResult:
    metric_rows: int = 0
    sleep_rows: int = 0
    workout_rows: int = 0
    workout_hr_rows: int = 0
    workout_route_rows: int = 0
    unknown_metrics: int = 0
    # Data-quality counters: metric values whose incoming unit deviated with no
    # known conversion (kept as-is), values dropped for failing the registry
    # plausibility envelope, and workouts dropped for a missing/unparseable id.
    # All are surfaced so a silent drift is visible.
    flagged_units: int = 0
    implausible_values: int = 0
    dropped_workouts: int = 0
    dropped_sleep: int = 0
    state_of_mind_rows: int = 0
    dropped_state_of_mind: int = 0
    symptom_rows: int = 0
    medication_rows: int = 0
    heart_notification_rows: int = 0
    ecg_rows: int = 0
    dropped_entries: int = 0
    # New vs. updated counts from the Postgres xmax trick: xmax=0 means the
    # row was freshly inserted; xmax!=0 means an existing row was updated (i.e.
    # the payload contained data that was already in the DB).
    metric_new: int = 0
    sleep_new: int = 0
    workout_new: int = 0
    state_of_mind_new: int = 0
    symptom_new: int = 0
    medication_new: int = 0
    heart_notification_new: int = 0
    ecg_new: int = 0


# Postgres caps a single statement at 65535 bound parameters, so a multi-year
# backfill (100k+ rows) must be inserted in chunks. The per-chunk row count is
# derived from the row's column count (below) so any table width stays safe.
_MAX_BIND_PARAMS = 60000  # headroom under Postgres' 65535


def _chunked(seq: list, size: int):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _batch_size(n_cols: int) -> int:
    """Rows per INSERT that keep the bound-parameter count under the cap."""
    return max(1, _MAX_BIND_PARAMS // max(1, n_cols))


def _dedupe(rows: list[dict], key: tuple[str, ...]) -> list[dict]:
    """Last-wins de-dup on ``key`` so a single INSERT never upserts the same
    conflict target twice ('ON CONFLICT ... affect row a second time')."""
    by_key: dict[tuple, dict] = {}
    for r in rows:
        by_key[tuple(r[k] for k in key)] = r
    return list(by_key.values())


def _sleep_completeness(row: dict) -> float:
    """Larger = more complete. The HAE API re-captures a night several times;
    the earliest-starting capture has the most total sleep (and the only deep
    sleep), so total_sleep_h is the completeness yardstick. NULL sorts lowest."""
    total = row.get("total_sleep_h")
    return total if total is not None else -1.0


def _consolidate_sleep(rows: list[dict]) -> list[dict]:
    """Keep one row per awakening identity ``(sleep_end, source)`` — the most
    complete capture — so a single INSERT never hits the unique target twice and
    overlapping API re-captures of one night collapse to the fullest. Rows with a
    NULL ``sleep_end`` share one bucket per source, matching the constraint's
    NULLS NOT DISTINCT semantics."""
    best: dict[tuple, dict] = {}
    for r in rows:
        key = (r.get("sleep_end"), r.get("source"))
        cur = best.get(key)
        if cur is None or _sleep_completeness(r) > _sleep_completeness(cur):
            best[key] = r
    return list(best.values())


def _sleep_rank(row: dict) -> tuple:
    """Sort key for :func:`resolve_sleep_overlaps`, larger wins. A night folded
    from per-stage segments has an exact window and beats an aggregated summary
    (whose window can span a later nap); then the most total sleep; on a tie a
    stored row keeps its place, so a replay never churns. The trailing times
    only make the order deterministic."""
    return (
        bool(row.get("from_segments")),
        _sleep_completeness(row),
        "id" in row,
        row["sleep_end"],
        -row["sleep_start"].timestamp(),
    )


def resolve_sleep_overlaps(rows: list[dict]) -> list[dict]:
    """Keep at most one of any same-source sessions whose windows overlap. Pure.

    HAE re-sends the previous day on every sync (*Date range: Default*), so a
    night still in progress at one sync arrives again, longer, at the next: a
    different ``sleep_end``, so the ``(sleep_end, source)`` key keeps both. Rows
    are taken greedily by :func:`_sleep_rank`; a row overlapping one already kept
    from the same source is dropped. A separate nap does not overlap the night
    and is kept. Rows without a ``sleep_start``/``sleep_end`` window pass through
    (the key alone de-dupes them). Stored rows carry their ``id``.
    """
    windowed = [r for r in rows if r.get("sleep_start") is not None and r.get("sleep_end") is not None]
    kept: list[dict] = [r for r in rows if r.get("sleep_start") is None or r.get("sleep_end") is None]
    by_source: dict[str, list[dict]] = {}
    for r in sorted(windowed, key=_sleep_rank, reverse=True):
        taken = by_source.setdefault(r.get("source") or "", [])
        if any(r["sleep_start"] < k["sleep_end"] and k["sleep_start"] < r["sleep_end"] for k in taken):
            continue
        taken.append(r)
        kept.append(r)
    return kept


def _stored_overlapping_sleep(db: Session, rows: list[dict]) -> list[dict]:
    """Stored sessions of the batch's sources whose window overlaps the batch's
    span per source, as dicts carrying their ``id``."""
    spans: dict[str, tuple[dt.datetime, dt.datetime]] = {}
    for r in rows:
        if r.get("sleep_start") is None or r.get("sleep_end") is None:
            continue
        src = r.get("source") or ""
        lo, hi = spans.get(src, (r["sleep_start"], r["sleep_end"]))
        spans[src] = (min(lo, r["sleep_start"]), max(hi, r["sleep_end"]))
    stored: list[dict] = []
    cols = (
        SleepSession.id,
        SleepSession.sleep_start,
        SleepSession.sleep_end,
        SleepSession.source,
        SleepSession.total_sleep_h,
        SleepSession.from_segments,
    )
    for src, (lo, hi) in spans.items():
        result = db.execute(
            sa.select(*cols).where(
                SleepSession.source == src,
                SleepSession.sleep_start < hi,
                SleepSession.sleep_end > lo,
            )
        )
        stored.extend(dict(m) for m in result.mappings())
    return stored


_XMAX_IS_NEW = literal_column("(xmax = 0)")


def _count_new(cursor) -> int:
    """Count rows where xmax=0 (fresh insert, not a conflict-update)."""
    return sum(1 for (is_new,) in cursor if is_new)


def _upsert(
    db: Session,
    model,
    rows: list[dict],
    *,
    set_keys,
    coalesce_keys: tuple[str, ...] = (),
    where=None,
    **conflict,
) -> int:
    """Batched idempotent upsert; returns the count of freshly-inserted rows
    (xmax=0). ``rows`` must already be de-duped on the conflict target. The
    Postgres xmax trick (RETURNING xmax=0) tells fresh inserts from updates.

    A column in ``coalesce_keys`` is updated as ``coalesce(excluded, existing)``
    rather than overwritten, so a NULL in a replayed payload never clobbers an
    already-resolved value (used for ``canonical_type``).

    ``where`` is an optional callable ``(stmt) -> clause`` building the DO UPDATE
    predicate from the per-chunk insert statement (so it can reference
    ``stmt.excluded``). When it evaluates false the conflicting row is left
    untouched — used by sleep so a partial re-capture never overwrites the more
    complete stored night."""
    if not rows:
        return 0
    new = 0
    for chunk in _chunked(rows, _batch_size(len(rows[0]))):
        stmt = pg_insert(model).values(chunk)
        set_ = {}
        for k in set_keys:
            excluded = getattr(stmt.excluded, k)
            # coalesce(excluded, existing): a NULL in a replay keeps the stored value.
            set_[k] = sa.func.coalesce(excluded, model.__table__.c[k]) if k in coalesce_keys else excluded
        update_kwargs = dict(set_=set_, **conflict)
        if where is not None:
            update_kwargs["where"] = where(stmt)
        stmt = stmt.on_conflict_do_update(**update_kwargs).returning(_XMAX_IS_NEW)
        new += _count_new(db.execute(stmt))
    return new


def store_workout_hr_samples(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of intra-workout HR samples. The owning workout must
    already be persisted (FK); within ``store`` this runs after the workout
    upsert. Returns the number of rows submitted (deduped). Shared with the
    re-derive CLI, which replays the raw archive into this table."""
    deduped = _dedupe(rows, ("workout_hae_id", "ts"))
    for chunk in _chunked(deduped, _batch_size(2)):
        stmt = pg_insert(WorkoutHrSample).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["workout_hae_id", "ts"],
            set_={"bpm": stmt.excluded.bpm},
        )
        db.execute(stmt)
    return len(deduped)


def store_workout_route_points(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of intra-workout GPS route points. The owning workout
    must already be persisted (FK); within ``store`` this runs after the workout
    upsert. Returns the number of rows submitted (deduped)."""
    deduped = _dedupe(rows, ("workout_hae_id", "ts"))
    for chunk in _chunked(deduped, _batch_size(6)):
        stmt = pg_insert(WorkoutRoutePoint).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["workout_hae_id", "ts"],
            set_={
                "lat": stmt.excluded.lat,
                "lon": stmt.excluded.lon,
                "altitude_m": stmt.excluded.altitude_m,
                "speed_mps": stmt.excluded.speed_mps,
            },
        )
        db.execute(stmt)
    return len(deduped)


def store_sleep(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of sleep sessions; returns the count of freshly-inserted
    rows. Shared with the re-derive CLI, which replays the raw archive.

    Consolidates on the awakening identity (sleep_end, source): overlapping API
    re-captures of one night collapse to the most complete row, and a partial
    capture arriving after the full one never downgrades it (the WHERE guards
    the DO UPDATE so only a fuller capture wins). See migration 0011.

    A re-sent night that ends later than the stored one (still in progress at
    the earlier sync) has a different key, so overlapping same-source sessions
    are resolved too: the stored loser is deleted, a new loser is skipped (see
    :func:`resolve_sleep_overlaps`, migration 0029)."""
    sleep_rows = _consolidate_sleep(rows)
    stored = _stored_overlapping_sleep(db, sleep_rows)
    kept = resolve_sleep_overlaps(stored + sleep_rows)
    kept_ids = {id(r) for r in kept}
    sleep_rows = [r for r in sleep_rows if id(r) in kept_ids]
    # A stored session beaten by an overlapping new one is deleted, unless the
    # winner shares its (sleep_end, source): that one is upgraded in place below.
    upgraded = {(r.get("sleep_end"), r.get("source")) for r in sleep_rows}
    losers = [r["id"] for r in stored if id(r) not in kept_ids and (r["sleep_end"], r["source"]) not in upgraded]
    if losers:
        db.execute(sa.delete(SleepSession).where(SleepSession.id.in_(losers)))
    return _upsert(
        db,
        SleepSession,
        sleep_rows,
        set_keys=[k for k in (sleep_rows[0] if sleep_rows else ()) if k not in ("sleep_end", "source")],
        # Same order as _sleep_rank: segments beat a summary, then more sleep.
        where=lambda s: (
            sa.tuple_(s.excluded.from_segments, sa.func.coalesce(s.excluded.total_sleep_h, -1.0))
            > sa.tuple_(SleepSession.from_segments, sa.func.coalesce(SleepSession.total_sleep_h, -1.0))
        ),
        constraint="uq_sleep_sessions",
    )


def store_state_of_mind(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of State of Mind entries keyed by HAE's id; returns the
    count of freshly-inserted rows. Shared with the re-derive CLI, which replays
    the raw archive into this table."""
    deduped = _dedupe(rows, ("hae_id",))
    return _upsert(
        db,
        StateOfMind,
        deduped,
        set_keys=[k for k in (deduped[0] if deduped else ()) if k != "hae_id"],
        index_elements=["hae_id"],
    )


def store_symptoms(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of symptom entries keyed by (start_time, raw name,
    source); returns the count of freshly-inserted rows. The canonical slugs
    are coalesce-updated, so a replay after a vocabulary extension fills them
    in but never blanks them. Shared with the re-derive CLI."""
    key = ("start_time", "name", "source")
    deduped = _dedupe(rows, key)
    return _upsert(
        db,
        Symptom,
        deduped,
        set_keys=[k for k in (deduped[0] if deduped else ()) if k not in key],
        coalesce_keys=("symptom", "severity"),
        constraint="uq_symptoms",
    )


def store_medication_doses(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of medication dose events keyed by (medication,
    dose_time); returns the count of freshly-inserted rows. A status change on
    a scheduled dose updates the row in place. Shared with the re-derive CLI."""
    key = ("medication", "dose_time")
    deduped = _dedupe(rows, key)
    return _upsert(
        db,
        MedicationDose,
        deduped,
        set_keys=[k for k in (deduped[0] if deduped else ()) if k not in key],
        coalesce_keys=("status",),
        constraint="uq_medication_doses",
    )


def store_heart_notifications(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of heart rate notifications keyed by (start_time, kind,
    source); returns the count of freshly-inserted rows. Shared with the
    re-derive CLI."""
    key = ("start_time", "kind", "source")
    deduped = _dedupe(rows, key)
    return _upsert(
        db,
        HeartRateNotification,
        deduped,
        set_keys=[k for k in (deduped[0] if deduped else ()) if k not in key],
        constraint="uq_heart_rate_notifications",
    )


def store_ecg_recordings(db: Session, rows: list[dict]) -> int:
    """Idempotent upsert of ECG summaries keyed by (start_time, source); returns
    the count of freshly-inserted rows. Shared with the re-derive CLI."""
    key = ("start_time", "source")
    deduped = _dedupe(rows, key)
    return _upsert(
        db,
        EcgRecording,
        deduped,
        set_keys=[k for k in (deduped[0] if deduped else ()) if k not in key],
        constraint="uq_ecg_recordings",
    )


def store(db: Session, parsed: ParsedPayload) -> StoreResult:
    """Idempotent upsert of parsed rows. Safe to replay overlapping windows.

    Uses the Postgres xmax trick (RETURNING xmax=0) to distinguish freshly
    inserted rows from conflict-updates so the caller can report new vs. updated
    counts in notifications.
    """
    if parsed.unknown_metrics:
        _auto_register(db, parsed.unknown_metrics)

    metric_rows = _dedupe(parsed.metric_rows, ("metric", "time", "source"))
    metric_new = _upsert(
        db,
        MetricSample,
        metric_rows,
        set_keys=("unit", "qty", "vmin", "vavg", "vmax", "n"),
        constraint="uq_metric_samples",
    )

    sleep_new = store_sleep(db, parsed.sleep_rows)

    # canonical_type uses coalesce-on-conflict so a NULL in a replayed payload
    # never overwrites an already-resolved value.
    workout_rows = _dedupe(parsed.workout_rows, ("hae_id",))
    workout_new = _upsert(
        db,
        Workout,
        workout_rows,
        set_keys=[k for k in (workout_rows[0] if workout_rows else ()) if k != "hae_id"],
        coalesce_keys=("canonical_type",),
        index_elements=["hae_id"],
    )

    # After the workouts (FK target) exist in this transaction.
    workout_hr_rows = store_workout_hr_samples(db, parsed.workout_hr_rows)
    workout_route_rows = store_workout_route_points(db, parsed.workout_route_rows)
    state_of_mind_new = store_state_of_mind(db, parsed.state_of_mind_rows)
    symptom_new = store_symptoms(db, parsed.symptom_rows)
    medication_new = store_medication_doses(db, parsed.medication_rows)
    heart_notification_new = store_heart_notifications(db, parsed.heart_notification_rows)
    ecg_new = store_ecg_recordings(db, parsed.ecg_rows)

    for metric, unit in parsed.flagged_units:
        log.warning("unit mismatch for %s: incoming '%s' kept as-is (no known conversion)", metric, unit)
    for metric, value in parsed.implausible:
        log.warning(
            "implausible value for %s: %r outside registry bounds, dropped (raw archive keeps it)",
            metric,
            value,
        )
    for raw_id, name in parsed.dropped_workouts:
        log.warning(
            "workout dropped: unusable id %r (name=%r); summary not stored (raw archive keeps it)",
            raw_id,
            name,
        )
    if parsed.dropped_sleep:
        reasons: dict[str, int] = {}
        for reason, _stage in parsed.dropped_sleep:
            reasons[reason] = reasons.get(reason, 0) + 1
        log.warning(
            "sleep data dropped: %s (raw archive keeps it)",
            ", ".join(f"{n} x {reason}" for reason, n in sorted(reasons.items())),
        )
    for name, data_type in parsed.dropped_entries:
        log.warning("%s entry dropped: missing name or start (name=%r) (raw archive keeps it)", data_type, name)
    for raw_id, kind in parsed.dropped_state_of_mind:
        log.warning(
            "state of mind entry dropped: unusable id or start (id=%r, kind=%r) (raw archive keeps it)",
            raw_id,
            kind,
        )

    return StoreResult(
        metric_rows=len(parsed.metric_rows),
        sleep_rows=len(parsed.sleep_rows),
        workout_rows=len(parsed.workout_rows),
        workout_hr_rows=workout_hr_rows,
        workout_route_rows=workout_route_rows,
        unknown_metrics=len(parsed.unknown_metrics),
        flagged_units=len(parsed.flagged_units),
        implausible_values=len(parsed.implausible),
        dropped_workouts=len(parsed.dropped_workouts),
        dropped_sleep=len(parsed.dropped_sleep),
        state_of_mind_rows=len(parsed.state_of_mind_rows),
        dropped_state_of_mind=len(parsed.dropped_state_of_mind),
        symptom_rows=len(parsed.symptom_rows),
        medication_rows=len(parsed.medication_rows),
        heart_notification_rows=len(parsed.heart_notification_rows),
        ecg_rows=len(parsed.ecg_rows),
        dropped_entries=len(parsed.dropped_entries),
        metric_new=metric_new,
        sleep_new=sleep_new,
        workout_new=workout_new,
        state_of_mind_new=state_of_mind_new,
        symptom_new=symptom_new,
        medication_new=medication_new,
        heart_notification_new=heart_notification_new,
        ecg_new=ecg_new,
    )


def archive_raw(db: Session, payload: dict, content_hash: bytes, source_ip: str | None) -> bool:
    """Insert the verbatim payload. Returns False if it's a duplicate
    (content_hash already present), in which case parsing should be skipped.

    Dedup is SELECT-then-INSERT rather than ON CONFLICT: ``raw_ingest`` is a
    hypertable partitioned on ``received_at`` (for native compression, see
    migration 0016), and a hypertable cannot carry a global unique index on
    ``content_hash`` alone. The race this opens — two *concurrent* identical
    posts both archived — is harmless: the downstream upserts are idempotent,
    and HAE posts sequentially anyway."""
    exists = db.execute(sa.select(RawIngest.id).where(RawIngest.content_hash == content_hash).limit(1)).first()
    if exists is not None:
        return False
    db.execute(sa.insert(RawIngest).values(payload=payload, content_hash=content_hash, source_ip=source_ip))
    return True


def ingest_bytes(
    db: Session,
    body: bytes,
    source_ip: str | None = None,
    type_map: dict[str, str] | None = None,
) -> tuple[str, StoreResult | None]:
    """Archive + parse + idempotently store one raw HAE body.

    The single ingest path shared by the HTTP endpoint and the backfill CLI, so
    a file imported from disk behaves identically to a posted payload. Hashes
    the body for the content-hash dedup, archives the verbatim payload, and (on
    a first sighting) parses and upserts it. ``type_map`` is the operator's
    ``workouts.type_map`` from config, threaded into workout-type normalisation.

    Does not commit — the caller owns the transaction boundary. Returns
    ``("duplicate", None)`` when the body was already archived, else
    ``("stored", StoreResult)``. Raises ``ValueError`` for a malformed body
    (invalid JSON or a non-object top level)."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("Invalid JSON body.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object.")

    content_hash = hashlib.sha256(body).digest()
    if not archive_raw(db, payload, content_hash, source_ip):
        return "duplicate", None
    return "stored", store(db, parse_payload(payload, type_map=type_map))


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
