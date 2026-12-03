"""Per-meal post-prandial outcome analysis — ``report meals``.

The harness could already answer *how much* insulin went in (``report tdd``)
and *what glucose did overall* (``report summary`` / ``report tir``), but the
one question a meal actually asks — "this 45 g dinner: what did it do?" —
meant eyeballing ``report logbook`` event rows next to ``report intraday``.
Nightscout stores carb-bearing treatments and 5-minute CGM readings; it
ships no report that joins them. :func:`build_meals` joins them:

* **Clustering** — carb-bearing treatments within ``max_gap_minutes``
  (default 30 min, chained) are ONE eating event: the split
  "Insulin Cartridge / Meal Bolus + Snack Bolus" pattern and stacked snack
  records collapse into a single meal with summed carbs. Bolus insulin is
  summed over every bolus-type record in the cluster span, including a
  pre-bolus (records up to ``_PREBOLUS_LOOKBACK_MINUTES`` before the first
  carb) and a post-meal correction within the cluster gap. A "Temp Basal"
  is a *rate*, never a dose, and is never counted here — same rule as
  ``report tdd``.
* **Outcome** — from the CGM stream over the ``window_hours`` after the
  first carb: starting BG (mean of the lookback window straddling the first
  carb), peak (+ minutes to peak), trough, ending BG and the end-vs-start
  delta, plus the band split (TIR/TBR/TAR) over the in-window readings.
* **Honesty rails** inherited from the other reports: a meal with no CGM
  reading in its outcome window has ``glucose.found: false`` and no glucose
  numbers at all — never zeros; a meal whose outcome window has not fully
  elapsed is ``meal_in_progress: true`` and its "end" is the latest reading
  seen, labelled as such; window totals average only the meals that have
  outcomes and say how many did not.

This module is pure computation: the CLI fetches and passes in the
``entries`` + ``treatments`` lists, so every rule here is unit-testable
without a server.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

from cli_anything.nightscout.core.report import (
    _BOLUS_EVENT_TYPES,
    _entry_mgdl,
    _is_mmol,
    _num,
    _parse_ts,
    _resolve_tz,
    _round_mmol,
    _to_mgdl,
)

__all__ = ["build_meals", "cluster_meals", "meal_outcome"]

DEFAULT_CLUSTER_MINUTES = 30
"""Carb records closer than this to the previous one are the same meal."""

DEFAULT_WINDOW_HOURS = 3.0
"""How long after the first carb the meal outcome window stays open."""

PREBOLUS_LOOKBACK_MINUTES = 15
"""Bolus records up to this many minutes before the first carb are counted."""

BASELINE_LOOKBACK_MINUTES = 15
"""Starting BG = mean of readings straddling the first carb (± lookback)."""

END_WINDOW_MINUTES = 15
"""Ending BG = mean of readings in the last slice of the outcome window."""

BASELINE_STRADDLE_MINUTES = 5
"""A reading this many minutes after the first carb still anchors start BG."""

EXPECTED_CADENCE_MINUTES = 5
"""Server-typical CGM cadence, used for the sparse-data warning."""


def _iso(ts: _dt.datetime) -> str:
    return ts.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def cluster_meals(
    treatments: list[dict[str, Any]],
    *,
    min_carbs: float = 5.0,
    max_gap_minutes: float = DEFAULT_CLUSTER_MINUTES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Group carb-bearing treatments into eating events.

    Returns ``(meals, warnings)``. Carb records are the seeds: any treatment
    with numeric ``carbs >= min_carbs`` starts or joins a cluster (joins
    when it is within ``max_gap_minutes`` of the previous carb record —
    chaining, so a meal→snack→top-up eating session stays one event). Bolus
    insulin is summed over every bolus-type record inside the cluster span
    extended by the pre-bolus lookback and the cluster gap, so a split
    "carbs record + separate bolus record" and a follow-up correction both
    land in the same meal.

    Warnings surface skipped data honestly: undated carb records (no
    parseable timestamp) are counted, never silently dropped, and a meal
    with no bolus record at all is marked ``insulin_inferred: false``-style
    via a ``no_bolus_record`` note — carbs without insulin and insulin
    without carbs are both legitimate.
    """
    warnings: list[str] = []
    now_ts = _dt.datetime.now(_dt.timezone.utc)

    seeds: list[tuple[_dt.datetime, dict[str, Any]]] = []
    undated = 0
    for t in treatments or []:
        if not isinstance(t, dict):
            continue
        carbs = _num(t.get("carbs"))
        if carbs is None or carbs < min_carbs:
            continue
        ts = _parse_ts(t.get("created_at") or t.get("timestamp"))
        if ts is None:
            undated += 1
            continue
        seeds.append((ts, t))
    if undated:
        warnings.append(f"{undated} carb record(s) had no parseable timestamp and were skipped")
    if not seeds:
        return [], warnings
    seeds.sort(key=lambda pair: pair[0])

    gap = _dt.timedelta(minutes=max_gap_minutes)
    clusters: list[list[tuple[_dt.datetime, dict[str, Any]]]] = [[seeds[0]]]
    for ts, _rec in seeds[1:]:
        if ts - clusters[-1][-1][0] <= gap:
            clusters[-1].append((ts, _rec))
        else:
            clusters.append([(ts, _rec)])

    by_time = sorted(
        (
            (ts, t)
            for t in treatments or []
            if isinstance(t, dict) and (ts := _parse_ts(t.get("created_at") or t.get("timestamp")))
        ),
        key=lambda pair: pair[0],
    )

    meals: list[dict[str, Any]] = []
    for cluster in clusters:
        start = cluster[0][0]
        last_carb = cluster[-1][0]
        span_end = last_carb + gap  # post-meal bolus still joins
        pre_from = start - _dt.timedelta(minutes=PREBOLUS_LOOKBACK_MINUTES)
        if span_end > now_ts:
            span_end = now_ts  # a fresh cluster cannot absorb future records

        carbs_g = 0.0
        insulin = 0.0
        bolus_count = 0
        types: dict[str, int] = {}
        notes: list[str] = []
        entered_by: set[str] = set()
        has_carb_record = False
        for ts, rec in by_time:
            if ts < pre_from or ts > span_end:
                continue
            evt = rec.get("eventType") or rec.get("event_type")
            r_carbs = _num(rec.get("carbs"))
            if r_carbs is not None and r_carbs >= min_carbs and start <= ts <= last_carb:
                # only CARB records inside the carb-chain count carbs
                has_carb_record = True
                carbs_g += r_carbs
            if evt is None or evt in _BOLUS_EVENT_TYPES:
                r_ins = _num(rec.get("insulin"))
                if r_ins is not None and r_ins > 0:
                    insulin += r_ins
                    bolus_count += 1
            if evt:
                types[evt] = types.get(evt, 0) + 1
            note = rec.get("notes") or rec.get("comment") or rec.get("reason")
            if note and note not in notes:
                notes.append(str(note))
            entered = rec.get("enteredBy")
            if entered:
                entered_by.add(str(entered))

        meal: dict[str, Any] = {
            "starts_at": _iso(start),
            "ends_at": _iso(last_carb),
            "carbs_g": round(carbs_g, 1),
            "insulin_units": round(insulin, 2) if bolus_count else None,
            "bolus_count": bolus_count,
            "event_types": dict(sorted(types.items())),
            "notes": notes[:1] or None,
            "entered_by": sorted(entered_by)[:1] or None,
        }
        if bolus_count == 0:
            meal["insulin_found"] = False
            warnings.append(
                f"meal at {meal['starts_at']} has {meal['carbs_g']:g} g carbs but no "
                "bolus-type record inside the cluster span — insulin left as absent"
            )
        if not has_carb_record:  # pragma: no cover — clusters are built FROM carb seeds
            meal["carbs_found"] = False
        meals.append(meal)
    return meals, warnings


def meal_outcome(
    entries: list[dict[str, Any]],
    start: _dt.datetime,
    *,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    low_mgdl: float = 70.0,
    high_mgdl: float = 180.0,
    now: _dt.datetime | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Glucose outcome for ONE meal over the ``window_hours`` after it.

    ``(outcome, warnings)``. ``outcome`` carries ``found`` — it is False
    when the CGM stream has no reading inside the outcome window at all
    (a meal during a sensor outage is unknown, never a clean 100% TIR).
    The window may not have fully elapsed yet: then ``meal_in_progress`` is
    True and ``end`` describes the latest reading seen so far.
    """
    warnings: list[str] = []
    now = now or _dt.datetime.now(_dt.timezone.utc)
    window = _dt.timedelta(hours=max(window_hours, 0.25))
    window_end = start + window
    in_progress = window_end > now

    lookback_from = start - _dt.timedelta(minutes=BASELINE_LOOKBACK_MINUTES)
    outcome_end = min(window_end, now)
    pts: list[tuple[_dt.datetime, float]] = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        val = _entry_mgdl(e, "mg/dl")
        ts = _parse_ts(e.get("dateString") if e.get("dateString") is not None else e.get("date"))
        if val is None or ts is None or not (lookback_from <= ts <= outcome_end):
            continue
        pts.append((ts, val))
    pts.sort(key=lambda p: p[0])
    series = [(ts, val) for ts, val in pts if ts >= start]
    baseline = [
        val for ts, val in pts if ts <= start + _dt.timedelta(minutes=BASELINE_STRADDLE_MINUTES)
    ]

    outcome: dict[str, Any] = {
        "found": bool(series),
        "readings_count": len(series),
        "window_minutes": round(window.total_seconds() / 60),
        "meal_in_progress": in_progress,
    }
    if not series:
        outcome["window_covered_minutes"] = 0
        warnings.append("no CGM readings in the outcome window")
        if in_progress:
            warnings.append("outcome window has not fully elapsed yet")
        return outcome, warnings

    start_mgdl = _mean(baseline)
    peak_ts, peak_val = max(series, key=lambda p: p[1])
    trough_ts, trough_val = min(series, key=lambda p: p[1])
    peak_minutes = round((peak_ts - start).total_seconds() / 60)
    trough_minutes = round((trough_ts - start).total_seconds() / 60)

    end_mgdl: float | None = None
    end_note: str | None = None
    if in_progress:
        end_mgdl = series[-1][1]
        end_note = "latest reading seen (window still open)"
    else:
        tail_from = window_end - _dt.timedelta(minutes=END_WINDOW_MINUTES)
        tail = [val for ts, val in series if ts >= tail_from]
        if tail:
            end_mgdl = _mean(tail)
        elif series:
            end_mgdl = series[-1][1]
            end_note = "no reading in the final 15 min — last reading before the window closed"

    counts = {
        "tir": sum(1 for _, v in series if low_mgdl <= v <= high_mgdl),
        "tbr": sum(1 for _, v in series if v < low_mgdl),
        "tar": sum(1 for _, v in series if v > high_mgdl),
    }
    total = len(series)
    outcome.update(
        {
            "start_mgdl": start_mgdl,
            "peak_mgdl": round(peak_val, 2),
            "peak_minutes": peak_minutes,
            "trough_mgdl": round(trough_val, 2),
            "trough_minutes": trough_minutes,
            "end_mgdl": end_mgdl,
            "delta_end_mgdl": (
                round(end_mgdl - start_mgdl, 2)
                if end_mgdl is not None and start_mgdl is not None
                else None
            ),
            "tir_pct": round(counts["tir"] / total * 100, 2),
            "tbr_pct": round(counts["tbr"] / total * 100, 2),
            "tar_pct": round(counts["tar"] / total * 100, 2),
        }
    )
    if end_note:
        outcome["end_basis"] = end_note
    if start_mgdl is None:
        outcome["start_basis"] = None
        warnings.append("no reading near meal start — starting BG left absent")
    expected = window.total_seconds() / 60 / EXPECTED_CADENCE_MINUTES
    if total < expected * 0.5:
        warnings.append(
            f"sparse CGM capture in the outcome window ({total} readings, "
            f"{expected:.0f} expected) — band split is a small-n estimate"
        )
    return outcome, warnings


def build_meals(
    entries: list[dict[str, Any]],
    treatments: list[dict[str, Any]],
    *,
    units: str = "mg/dl",
    input_units: str = "mg/dl",
    low: float | None = None,
    high: float | None = None,
    tz: Any = None,
    min_carbs: float = 5.0,
    cluster_minutes: float = DEFAULT_CLUSTER_MINUTES,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    now: _dt.datetime | None = None,
    window_from: str | None = None,
    window_to: str | None = None,
) -> dict[str, Any]:
    """Assemble the ``report meals`` payload.

    Clusters carb-bearing treatments (see :func:`cluster_meals`), computes
    each meal's CGM outcome over ``window_hours`` (see :func:`meal_outcome`)
    and sums the window totals. All glucose values are mg/dL internally
    (server ``sgv`` is read via ``input_units``); with mmol display every
    glucose field gains an ``*_mmol`` twin at the standard divisor.
    """
    warnings: list[str] = []
    tzinfo = _resolve_tz(tz)
    now = now or _dt.datetime.now(_dt.timezone.utc)

    disp = _is_mmol(units)
    low_mgdl = _to_mgdl(
        low if low is not None else (3.9 if disp else 70.0), "mmol/l" if disp else "mg/dl"
    )
    high_mgdl = _to_mgdl(
        high if high is not None else (10.0 if disp else 180.0), "mmol/l" if disp else "mg/dl"
    )

    meals, cluster_warnings = cluster_meals(
        treatments or [], min_carbs=min_carbs, max_gap_minutes=cluster_minutes
    )
    warnings.extend(cluster_warnings)
    if not meals:
        return {
            "found": False,
            "meals": [],
            "totals": {},
            "warnings": [
                *warnings,
                "no carb-bearing treatments matched this window / min-carbs filter",
            ],
            "units": "mmol/l" if disp else "mg/dl",
            "options": {
                "min_carbs": min_carbs,
                "cluster_minutes": cluster_minutes,
                "window_hours": window_hours,
                "tz": str(tz),
                "low": low,
                "high": high,
            },
        }

    rows: list[dict[str, Any]] = []
    for meal in meals:
        start = _parse_ts(meal["starts_at"])
        if start is None:  # pragma: no cover — cluster_meals only emits parsed stamps
            continue
        outcome, out_warnings = meal_outcome(
            entries or [],
            start,
            window_hours=window_hours,
            low_mgdl=low_mgdl,
            high_mgdl=high_mgdl,
            now=now,
        )
        warnings.extend(f"meal at {meal['starts_at']}: {w}" for w in out_warnings)
        local = start.astimezone(tzinfo)
        row: dict[str, Any] = {
            **meal,
            "local_date": local.strftime("%Y-%m-%d"),
            "local_time": local.strftime("%H:%M"),
            "glucose": outcome,
        }
        if disp:
            g = row["glucose"]
            for key in (
                "start",
                "peak",
                "trough",
                "end",
                "delta_end",
            ):
                src = f"{key}_mgdl"
                if g.get(src) is not None:
                    g[f"{key}_mmol"] = _round_mmol(g[src])
        rows.append(row)

    with_g = [r for r in rows if r["glucose"].get("found")]
    deltas = [
        r["glucose"]["delta_end_mgdl"] for r in with_g if r["glucose"]["delta_end_mgdl"] is not None
    ]
    peaks = [
        r["glucose"]["peak_minutes"] for r in with_g if r["glucose"]["peak_minutes"] is not None
    ]
    starts = [r["glucose"]["start_mgdl"] for r in with_g if r["glucose"]["start_mgdl"] is not None]
    ins = [r["insulin_units"] for r in rows if r.get("insulin_units") is not None]
    totals: dict[str, Any] = {
        "meal_count": len(rows),
        "meals_with_glucose": len(with_g),
        "meals_in_progress": sum(1 for r in rows if r["glucose"].get("meal_in_progress")),
        "total_carbs_g": round(sum(r["carbs_g"] for r in rows), 1),
        "avg_carbs_g": _mean([r["carbs_g"] for r in rows]),
        "total_insulin_units": round(sum(ins), 2) if ins else 0.0,
        "insulin_found_for": len(ins),
        "avg_start_mgdl": _mean(starts),
        "avg_peak_minutes": _mean(peaks),
        "avg_delta_mgdl": _mean(deltas),
        "includes_basal": False,
    }
    if disp:
        totals["avg_start_mmol"] = (
            _round_mmol(totals["avg_start_mgdl"]) if totals["avg_start_mgdl"] is not None else None
        )
        totals["avg_delta_mmol"] = (
            _round_mmol(totals["avg_delta_mgdl"]) if totals["avg_delta_mgdl"] is not None else None
        )

    return {
        "found": True,
        "meals": rows,
        "totals": totals,
        "warnings": warnings,
        "units": "mmol/l" if disp else "mg/dl",
        "window": {"from": window_from, "to": window_to, "tz": str(tz)},
        "options": {
            "min_carbs": min_carbs,
            "cluster_minutes": cluster_minutes,
            "window_hours": window_hours,
            "low_mgdl": low_mgdl,
            "high_mgdl": high_mgdl,
        },
    }
