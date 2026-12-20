"""Bolus behavior analysis — ``report boluses``.

The harness already answers *how much* insulin went in per day (``report
tdd``) and *what a meal did to glucose* (``report meals``), but nothing
looks at the bolus **doses themselves**: how big they are, how they are
spread over the day, how much of the volume is meal boluses vs carb-free
corrections, how many are dual-wave, and which are the largest doses of
the window. That is the dosing-behavior view an MDI/pump review needs,
and it is a pure local aggregation of the treatments list — same house
rules as ``meals`` / ``variability``:

* **Dose set** — only :data:`cli_anything.nightscout.core.report._BOLUS_EVENT_TYPES`
  records with a positive ``insulin`` enter the dose set (a ``Temp Basal``
  is a rate, never a dose — same rule as ``report tdd``). For each dose the
  **whole** amount is used: care-portal records store the immediate part in
  ``insulin`` and the full delivered amount in ``enteredinsulin`` (combo
  boluses, see ``add_combo_bolus``), so ``enteredinsulin`` wins when it is
  a larger positive number and the immediate part is kept separately.
* **Classification** — event types speak for themselves; a record that
  also carries carbs counts as a meal bolus, a carb-free one as a
  correction (plus the record's own ``Correction Bolus`` / ``Meal Bolus``
  vocabulary, echoed per type).
* **Honesty rails** — an empty window is ``found: false`` with a warning,
  never zero doses; undated records are skipped *and counted* in the
  warnings; extended (dual-wave) handling is reported only when the
  records actually carry ``duration``/``enteredinsulin``/``splitExt``
  evidence, as ``found: false`` otherwise — never silently collapsed.

Pure computation — the CLI fetches the treatments and passes them in, so
every rule here is unit-testable without a server.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timezone
from typing import Any

from cli_anything.nightscout.core.report import (
    _BOLUS_EVENT_TYPES,
    _num,
    _parse_ts,
    _resolve_tz,
)

__all__ = ["build_boluses", "collect_boluses"]


def _record_ts(raw: Any) -> datetime | None:
    """Timestamp of a treatment, tolerating epoch-ms, ISO strings and datetimes."""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    return _parse_ts(raw)


DEFAULT_TOP = 5
"""How many largest boluses the payload echoes by default."""

_TIME_BUCKETS: tuple[tuple[str, int, int], ...] = (
    ("night", 0, 6),
    ("morning", 6, 12),
    ("afternoon", 12, 18),
    ("evening", 18, 24),
)


def _extended_dose(t: dict[str, Any]) -> tuple[float, float, float, bool]:
    """Resolve one bolus record's dose numbers.

    Returns ``(dose_units, now_units, extended_units, duration_minutes, is_dual_wave)``.
    ``enteredinsulin`` (the full amount the care-portal records for combo
    boluses) wins over ``insulin`` (the immediate part) when it is larger;
    a record is dual-wave when ``splitExt > 0`` or a positive ``duration``
    or ``extended`` field is present.
    """
    now_units = _num(t.get("insulin")) or 0.0
    whole = _num(t.get("enteredinsulin"))
    dose = now_units
    if whole is not None and whole > now_units:
        dose = whole
    split_ext = _num(t.get("splitExt")) or 0.0
    duration = _num(t.get("duration")) or 0.0
    extended = _num(t.get("extended")) or 0.0
    dual = split_ext > 0 or duration > 0 or extended > 0
    ext_units = dose - now_units if dual and dose > now_units else 0.0
    return dose, now_units, round(ext_units, 3), round(duration, 1) if duration > 0 else None, dual


def collect_boluses(
    treatments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract the bolus dose set from a treatments list.

    Returns ``(records, warnings)``. Each record carries ``ts`` (tz-aware
    datetime), ``dose_units``, ``now_units``, ``extended_units``,
    ``duration_minutes``, ``is_dual_wave``, ``carbs_g``, ``event_type``
    and ``entered_by``.
    Records that carry insulin but a non-bolus event type (temp basals
    posted with a stray ``insulin`` field, uploads with garbage types)
    are *not* corrections — they are skipped silently, exactly as
    ``report tdd`` skips them, so the two reports never disagree.
    """
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    undated = 0
    for t in treatments or []:
        if not isinstance(t, dict):
            continue
        event = t.get("eventType")
        if event not in _BOLUS_EVENT_TYPES:
            continue
        dose, now_units, ext_units, dur_mins, dual = _extended_dose(t)
        if dose <= 0:
            continue
        ts = _record_ts(t.get("created_at") or t.get("timestamp") or t.get("date"))
        if ts is None:
            undated += 1
            continue
        records.append(
            {
                "ts": ts,
                "dose_units": dose,
                "now_units": now_units,
                "extended_units": ext_units,
                "duration_minutes": dur_mins,
                "is_dual_wave": dual,
                "carbs_g": _num(t.get("carbs")) or 0.0,
                "event_type": event,
                "entered_by": t.get("enteredBy"),
            }
        )
    records.sort(key=lambda r: r["ts"])
    if undated:
        warnings.append(
            f"{undated} bolus record(s) skipped: no readable timestamp — "
            "a dose without a time cannot sit in a window or an hour"
        )
    return records, warnings


def build_boluses(
    treatments: list[dict[str, Any]],
    *,
    tz: Any = None,
    top: int = DEFAULT_TOP,
    window_from: str | None = None,
    window_to: str | None = None,
) -> dict[str, Any]:
    """The bolus-behavior payload for ``report boluses``.

    Args: ``tz`` for hour buckets and day counts (None = UTC, the CLI
    passes the local zone), ``top`` for the ``largest`` slice length,
    ``window_from``/``window_to`` are echoed verbatim so the payload says
    which window it was computed over. No glucose and no mmol scale: the
    numbers here are insulin Units and carb grams, so there is no
    ``--units`` knob and no ``*_mgdl`` fields to misread.
    """
    if not isinstance(top, int) or top < 1:
        raise ValueError("top must be a positive integer")
    tzo = _resolve_tz(tz)
    warnings: list[str] = []
    records, _warnings = collect_boluses(treatments)
    warnings.extend(_warnings)
    doses = [r["dose_units"] for r in records]
    total = round(sum(doses), 3)
    by_ts = sorted(r["ts"] for r in records)

    def _r3(v: float) -> float:
        return round(v, 3)

    payload: dict[str, Any] = {
        "found": bool(records),
        "tz": getattr(tzo, "key", str(tzo)),
        "bolus_count": len(records),
        "total_units": total,
        "mean_units": _r3(statistics.fmean(doses)) if doses else None,
        "median_units": _r3(statistics.median(doses)) if doses else None,
        "min_units": _r3(min(doses)) if doses else None,
        "max_units": _r3(max(doses)) if doses else None,
        "std_units": _r3(statistics.pstdev(doses)) if len(doses) >= 2 else None,
        "days_with_bolus": len({r["ts"].astimezone(tzo).date() for r in records}),
        "first_bolus": by_ts[0].isoformat() if by_ts else None,
        "last_bolus": by_ts[-1].isoformat() if by_ts else None,
        "with_carbs": {"count": 0, "total_units": 0.0, "total_carbs_g": 0.0},
        "corrections": {"count": 0, "total_units": 0.0},
        "by_type": [],
        "by_time": [],
        "extended": {"found": False, "count": 0, "total_units": 0.0, "max_minutes": None},
        "largest": [],
        "window_from": window_from,
        "window_to": window_to,
        "warnings": warnings,
    }

    if not records:
        payload["warnings"].insert(
            0, "no bolus records in the window — bolus behavior is unknown, not zero"
        )
        return payload

    # Meal vs correction (a record with carbs is a meal bolus, carb-free = correction)
    carbs_total = 0.0
    carb_ratio_records: list[float] = []
    for r in records:
        if r["carbs_g"] > 0:
            payload["with_carbs"]["count"] += 1
            payload["with_carbs"]["total_units"] += r["dose_units"]
            carbs_total += r["carbs_g"]
            if r["dose_units"] > 0:
                carb_ratio_records.append(r["carbs_g"] / r["dose_units"])
        else:
            payload["corrections"]["count"] += 1
            payload["corrections"]["total_units"] += r["dose_units"]
    payload["with_carbs"]["total_units"] = _r3(payload["with_carbs"]["total_units"])
    payload["with_carbs"]["total_carbs_g"] = round(carbs_total, 1)
    payload["with_carbs"]["mean_g_per_unit"] = (
        _r3(statistics.fmean(carb_ratio_records)) if carb_ratio_records else None
    )
    payload["corrections"]["total_units"] = _r3(payload["corrections"]["total_units"])
    payload["corrections"]["count_pct"] = _r3(
        100.0 * payload["corrections"]["count"] / len(records)
    )

    # by event type
    types: dict[str, dict[str, Any]] = {}
    for r in records:
        block = types.setdefault(
            r["event_type"], {"event_type": r["event_type"], "count": 0, "total_units": 0.0}
        )
        block["count"] += 1
        block["total_units"] += r["dose_units"]
    payload["by_type"] = [
        {
            "event_type": t["event_type"],
            "count": t["count"],
            "total_units": _r3(t["total_units"]),
            "mean_units": _r3(t["total_units"] / t["count"]),
        }
        for t in sorted(types.values(), key=lambda t: (-t["total_units"], t["event_type"]))
    ]

    # hour-of-day buckets in the requested tz
    hours_in: list[tuple[int, float]] = [
        (r["ts"].astimezone(tzo).hour, r["dose_units"]) for r in records
    ]
    for name, lo, hi in _TIME_BUCKETS:
        vals = [u for h, u in hours_in if lo <= h < hi] if hours_in else []
        payload["by_time"].append(
            {
                "bucket": name,
                "hours": f"{lo:02d}–{hi:02d}",
                "count": len(vals),
                "total_units": _r3(sum(vals)),
                "mean_units": _r3(statistics.fmean(vals)) if vals else None,
            }
        )

    # dual-wave / extended doses
    dual_records = [r for r in records if r["is_dual_wave"]]
    if dual_records:
        payload["extended"] = {
            "found": True,
            "count": len(dual_records),
            "total_units": _r3(sum(r["dose_units"] for r in dual_records)),
            "max_minutes": max((r["duration_minutes"] or 0.0) for r in dual_records) or None,
        }

    # largest doses
    biggest = sorted(records, key=lambda r: (-r["dose_units"], r["ts"]))[:top]
    payload["largest"] = [
        {
            "time": r["ts"].isoformat(),
            "units": _r3(r["dose_units"]),
            "carbs_g": round(r["carbs_g"], 1) if r["carbs_g"] else None,
            "event_type": r["event_type"],
        }
        for r in biggest
    ]
    return payload
