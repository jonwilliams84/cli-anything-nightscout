"""Pair-based glycemic variability metrics — CONGA and MODD (v2.21.0).

The harness already carries three variability tools — ``summary`` (CV),
``mage`` (excursion amplitude) and ``risk_indices`` (LBGI/HBGI) — but all of
them score the *readings*. The two remaining standard metrics score the
*temporal structure*: how predictable the glucose is when day-to-day and
hour-to-hour pairs are compared.

- **CONGA-n** (Continuous Overlapping Net Glycemic Action, McDonnell 2005)
  pairs each reading with the reading taken ``n`` hours earlier (within a
  tolerance), and takes the mean and standard deviation of the signed
  differences. High CONGA-SD = the same clock hour looks different from n
  hours ago.
- **MODD** (Mean Of Daily Differences, 2001) pairs each reading with the
  reading ~24 h earlier and takes the mean of the **absolute** differences.
  High MODD = consecutive days disagree at the same time of day.

Pure computation — the CLI fetches the sgv entries and passes them in, so
every rule is unit-testable without a server.

Honesty rails (same house style as ``mage`` / ``meals``):
- Zero valid readings: ``found: false`` — a dataless window is not stable.
- Under :data:`MIN_PAIRS` pairs: the metric is ``found: false`` and NOT
  quoted — a 2-pair standard deviation is noise, not a metric.
- The first ``n`` hours of the window cannot have a partner inside the
  window, so pairs under-count slightly; the pair count is always echoed
  alongside the metric so the agent can weigh it.
"""

from __future__ import annotations

import statistics
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from typing import Any, Iterable

from cli_anything.nightscout.core.report import (
    _entry_mgdl,
    _filter_sgv,
    _is_mmol,
    _parse_ts,
    _resolve_units,
    _round_mmol,
)

DEFAULT_CONGA_HOURS = 2
DEFAULT_TOLERANCE_MINUTES = 5
MIN_PAIRS = 3
MAX_CONGA_HOURS = 12
MODD_DELTA_HOURS = 24


def _typed_readings(
    entries: Iterable[dict[str, Any]], input_units: str | None
) -> list[tuple[datetime, float]]:
    """Valid ``(timestamp, mgdl)`` reads from sgv entries, sorted ascending."""
    typed: list[tuple[datetime, float]] = []
    for e in _filter_sgv(entries):
        ts = _parse_ts(e.get("dateString") or e.get("date"))
        v = _entry_mgdl(e, input_units)
        if ts is not None and v is not None:
            typed.append((ts, v))
    typed.sort(key=lambda x: x[0])
    return typed


def _pair_differences(
    typed: list[tuple[datetime, float]],
    delta: timedelta,
    tolerance: timedelta,
) -> list[float]:
    """Signed differences ``current − partner`` where the partner sits ``delta`` ± tolerance earlier.

    For every reading, the partner is the reading whose timestamp is closest
    to exactly ``delta`` before it (ties pick the **later** of the two, so the
    pairing is deterministic). Reusing a partner across several currents is
    intentional — that is the "continuous overlapping" in CONGA.
    """
    times = [t for t, _ in typed]
    diffs: list[float] = []
    for i, (ts, v) in enumerate(typed):
        target = ts - delta
        lo = bisect_left(times, target - tolerance, 0, i)
        hi = bisect_right(times, target + tolerance, 0, i)
        if lo == hi:
            continue
        best = lo
        best_gap = abs(times[lo] - target)
        for j in range(lo + 1, hi):
            gap = abs(times[j] - target)
            if gap < best_gap or (gap == best_gap and times[j] > times[best]):
                best = j
                best_gap = gap
        diffs.append(v - typed[best][1])
    return diffs


def _finalize(metric: dict[str, Any], field: str, v_mgdl: float | None, mmol: bool) -> None:
    """Attach the mmol twin next to a just-rounded mg/dL field."""
    if v_mgdl is None or not mmol:
        return
    metric[f"{field}_mmol"] = _round_mmol(v_mgdl)


def _pair_metric(
    typed: list[tuple[datetime, float]],
    delta: timedelta,
    tolerance: timedelta,
    *,
    absolute: bool,
    with_sd: bool,
) -> dict[str, Any]:
    """One CONGA/MODD block from the paired differences."""
    diffs = _pair_differences(typed, delta, tolerance)
    if absolute:
        diffs = [abs(d) for d in diffs]
    out: dict[str, Any] = {"found": False, "pairs": len(diffs), "sd_mgdl": None, "mean_mgdl": None}
    if len(diffs) < MIN_PAIRS:
        return out
    mean = sum(diffs) / len(diffs)
    out["found"] = True
    out["mean_mgdl"] = round(mean, 2)
    if with_sd:
        sd = statistics.pstdev(diffs)
        out["sd_mgdl"] = round(sd, 2)
    return out


def _add_mmol_twins(metric: dict[str, Any], mmol: bool, *, with_sd: bool) -> None:
    if not mmol or not metric["found"]:
        return
    _finalize(metric, "mean", metric["mean_mgdl"], mmol)
    if with_sd:
        _finalize(metric, "sd", metric["sd_mgdl"], mmol)


def build_variability(
    entries: Iterable[dict[str, Any]],
    *,
    hours: int = DEFAULT_CONGA_HOURS,
    tolerance_minutes: int = DEFAULT_TOLERANCE_MINUTES,
    units: str = "mg/dl",
    input_units: str | None = None,
) -> dict[str, Any]:
    """CONGA-``hours`` + MODD in one payload.

    Args mirror the other report builders: ``units`` selects the output scale
    (mmol adds ``*_mmol`` twins), ``input_units`` labels the scale the entries
    were recorded in (server responses are always mg/dL). ``hours`` is the
    CONGA horizon (1–12); MODD is always the 24-hour mean-of-daily-differences
    with the same tolerance. Under :data:`MIN_PAIRS` the metric block is
    ``found: false`` with no numbers — never zeros that read as "stable".
    """
    if not isinstance(hours, int) or not 1 <= hours <= MAX_CONGA_HOURS:
        raise ValueError(f"CONGA hours must be between 1 and {MAX_CONGA_HOURS}")
    if not isinstance(tolerance_minutes, int) or not 1 <= tolerance_minutes <= 60:
        raise ValueError("tolerance_minutes must be between 1 and 60")
    # Server responses are always mg/dL. Falling back to the *display* scale
    # (as _resolve_units does when input_units is None) would silently ×18
    # every reading the moment someone asks for mmol output.
    input_units = "mg/dl" if input_units is None else input_units
    units, input_units = _resolve_units(units, input_units)
    mmol = _is_mmol(units)

    typed = _typed_readings(entries, input_units)
    tol = timedelta(minutes=tolerance_minutes)

    conga = _pair_metric(typed, timedelta(hours=hours), tol, absolute=False, with_sd=True)
    modd = _pair_metric(typed, timedelta(hours=MODD_DELTA_HOURS), tol, absolute=True, with_sd=False)
    _add_mmol_twins(conga, mmol, with_sd=True)
    _add_mmol_twins(modd, mmol, with_sd=False)

    warnings: list[str] = []
    if not typed:
        warnings.append("no valid sgv readings in the window — variability is unknown, not zero")
    else:
        span = typed[-1][0] - typed[0][0]
        if span < timedelta(hours=hours):
            warnings.append(
                f"window spans only {span.total_seconds() / 3600:.1f} h — "
                f"CONGA-{hours}h pairs need readings that far apart"
            )
        if span < timedelta(hours=MODD_DELTA_HOURS):
            warnings.append(
                "window spans under 24 h — MODD pairs reach into the previous "
                "day only when it is inside fetched data"
            )
        if conga["pairs"] < MIN_PAIRS:
            warnings.append(
                f"only {conga['pairs']} CONGA-{hours}h pairs — left as "
                f"not-found rather than quoting a {conga['pairs']}-pair metric"
            )
        if modd["pairs"] < MIN_PAIRS:
            warnings.append(
                f"only {modd['pairs']} MODD pairs — left as not-found rather "
                "than quoting a tiny day-to-day sample"
            )

    first_iso = typed[0][0].isoformat() if typed else None
    last_iso = typed[-1][0].isoformat() if typed else None
    return {
        "found": bool(conga["found"] or modd["found"]),
        "readings": len(typed),
        "hours": hours,
        "tolerance_minutes": tolerance_minutes,
        "conga": conga,
        "modd": modd,
        "first_reading": first_iso,
        "last_reading": last_iso,
        "warnings": warnings,
        "units": "mmol/l" if mmol else "mg/dl",
    }
