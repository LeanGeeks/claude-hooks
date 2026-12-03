"""Plan-limits report: intervals, fits, uncertainty (epic 55, architecture section 6).

Installed as ``~/.claude/hooks/limits_report.py`` next to ``limits_lib.py``;
``claude-limits report`` is a thin argparse layer over it. Stdlib only
(``zoneinfo`` for time zones); the linear algebra is done here.

It reads ``mirror.sqlite`` (architecture 2.4) and ``limits_lib.PRICING`` and
answers brd Q1-Q3: how fast the plan meter drains and from where, how each
token class weighs against it (WR-15), and whether the drain per weighted token
has a peak window (WR-17).

Method (architecture 6)
-----------------------
- **Meter** (architecture 6.2 rev 2). Samples of one meter (``seven_day`` or
  ``five_hour``) are grouped into windows by ``resets_at`` rounded to the hour.
  At a time t inside a window, ``lo(t)`` is the running max of every sample
  observed at or before t; ``hi(t)`` the min of the *usable fresh* samples
  observed at or after ``t + 60 s`` (``LAG``). A fresh sample more than 0.1
  below ``lo(observed_at - LAG)`` is unusable: counted, left out of ``hi``,
  never dropping an interval. t is anchored when both exist and
  ``hi - lo <= 0.2``; then ``m(t)`` is the linear interpolation in time between
  the sample that set ``lo`` and the one that set ``hi`` (the midpoint would bias
  alpha toward 0; see ``MeterWindow.state``). Any sample below the running max
  is counted as an inversion.
- **Intervals.** A fixed grid of ``--interval`` minutes aligned to the UTC
  epoch. An interval is used when both ends are anchored in the same window and
  ``delta = m(b) - m(a) >= -0.1``. Its tokens are the buckets that start in
  ``[a, b)``, priced at list (``L``, USD).
- **Fits.** Non-negative least squares ``delta ~ sum_g beta_g X_g + alpha*hours``
  (Lawson-Hanson on the normal equations), with a day-block bootstrap: per UTC
  day ``X'X`` and ``X'delta`` are precomputed and a replicate is a weighted sum
  of days and one small solve. Every fit and every derived ratio takes its 90 %
  interval (5th-95th percentile) from the same replicates.
- **Timing ambiguity (rev 2).** m is only known within ``[lo, hi]``: a step of
  the 0.1 display can belong to the idle hours before a fresh sample (unreported
  drain, alpha) or to the tokens around it (the tail of the last activity, the
  start of the next). Time interpolation (the point estimates) leans to the
  first; a *drain placement* leans to the second: m placed along
  ``rate x list-$ + alpha x time`` between the same two samples (rate and alpha
  from a point fit, two fixed-point passes). Every analysis runs under
  both placements on the same intervals and day draws, and each reported
  interval is the union of the two. In the ground-truth tests the two bracket
  the truth from either side; either alone under-covers by 1-14 %.
- **Table gate.** The hour-of-day and weekday tables and the per-day drain rates
  obey the same global gate as the fits: below it (fewer than 3 days or fewer
  than 24 used intervals with ``delta > 0``) every rate in them is "insufficient
  data", with no number. Above it, a bin or day row is ``n/a`` (with its counts)
  when its list cost is under $1, or it has fewer than 3 used intervals with
  ``delta > 0``, or (hour/weekday bins, bootstrapped by day) fewer than 2
  distinct days. The raw sums (sum delta, sum list-$) are measurements and are
  printed regardless; only the ratio and its interval obey the gate.
- **Unbounded ratios.** A derived ratio (WR-15, class weights relative to
  input, the peak ratio, ``relative_to_rate``, the implied limit) whose
  interval is unbounded, or whose denominator is 0 in the point fit, has status
  ``unbounded``: "not determined (interval unbounded; n=...)", point and bounds
  null. When the two placements disagree on status, the combined status is the
  worse of the two.
- **Thresholds.** A fit is "insufficient data" with fewer than 3 days or fewer
  than 24 used intervals with ``delta > 0``; a coefficient is, when its column is
  non-zero on fewer than 3 days or 24 intervals. A table bin with list cost
  under $1 is ``n/a``; one seen on fewer than 3 days is "insufficient data". A
  class pair whose columns correlate beyond |0.95| is "not separable": its
  weights and the WR-15 ratio carry no number at all, however narrow the
  bootstrap would make them.

Invariant (state.md 1): no estimate is printed or emitted without its interval
and ``n``; below a threshold the number itself is withheld (``est`` null).

Public API
----------
ReportError                     a bad option (the CLI exits 2)
parse_when(value, now)          ``Nd`` / ``Nh`` / ``Nm`` / ISO date / ISO time / ``now`` -> epoch s
make_options(...)               validated options dict (architecture 6.1 defaults)
build_report(opts, mirror_path=None) -> Report
render_text(report) -> str      the operator's text (sections in the order below)
render_json(report) -> str      the same content as one JSON object
write_csv(report, path)         the interval table (every grid interval, used or not)
nnls(A, c)                      Lawson-Hanson on the normal equations
MeterWindow                     one meter window's lo/hi/anchoring (used by the tests)

Text sections, in order: coverage; window to date; pooled rate; drain;
attribution; class weights + WR-15 (with the correlation matrix); model and
machine fits; hour of day, weekday and peak; measured vs estimated.

JSON keys (``schema`` 1; stable, hyppie-flow reads them)
-------------------------------------------------------
An *estimate* object is ``{"status", "est", "ci90", "n_intervals", "n_days"}``:

- ``status``: ``ok`` | ``insufficient_data`` | ``not_separable`` | ``not_identified``
  | ``unbounded`` (a ratio whose interval is open; est and ci90 null)
  | ``n/a`` (a table bin or day row below the bin thresholds) | ``unavailable``;
- ``est``: the point estimate, null unless ``status`` is ``ok``;
- ``ci90``: ``[low, high]`` (90 % day-block bootstrap; ``high`` null means
  unbounded), null unless ``ok``;
- some carry ``collinear_with`` (``not_separable``) or ``list_value``.

Top level:

- ``schema`` (1), ``kind`` ("claude-limits-report");
- ``method``: ``m``, ``interval``, ``drain_placement_passes`` (how m and the
  intervals are built, in words);
- ``options``: ``since``, ``until`` (RFC 3339), ``account``, ``meter``,
  ``interval_minutes``, ``tz``, ``bootstrap``, ``seed``;
- ``pricing``: ``source``, ``retrieved_at``;
- ``thresholds``: ``min_days``, ``min_positive_intervals``, ``min_bin_usd``,
  ``collinear_r``, ``anchor_gap``, ``inversion_delta``, ``min_day_intervals``,
  ``lag_seconds``, ``inversion_tolerance``;
- ``coverage``: ``mirror`` {``path``, ``exists``, ``last_pull_at``,
  ``last_pull_result``}, ``accounts`` [{``account``, ``samples``, ``buckets``,
  ``chosen``}], ``multiple_accounts``, ``machines`` [{``machine``,
  ``first_bucket``, ``last_bucket``, ``buckets``, ``first_sample``,
  ``last_sample``, ``samples``, ``fresh_samples``}], ``meter_samples``
  {``total``, ``fresh``, ``windows``}, ``boundaries`` {``total``, ``anchored``,
  ``share``}, ``intervals`` {``total``, ``used``, ``positive``, ``days``,
  ``dropped`` {``no_window``, ``unanchored``, ``cross_window``,
  ``inversion``}}, ``inversions`` {``samples`` (below the running max),
  ``unusable_fresh`` (left out of hi), ``intervals``}, ``list_usd``
  {``total``, ``by_model``, ``by_variant``, ``by_class``},
  ``excluded_models`` [{``model``, ``messages``, ``tokens`` {class: n}}],
  ``cache_write_other`` {``tokens``, ``list_usd``, ``flagged``},
  ``web_searches``, ``meter_blind_days``, ``uninstrumented_days``, ``notes``;
- ``window_to_date``: [{``window_start``, ``resets_at``, ``latest_at``, ``m``,
  ``m_lo``, ``m_hi``, ``assumed_start``, ``delta``, ``list_usd``, ``days``,
  ``machines``, ``tokens_from``, ``tokens_partial``, ``rate`` (an estimate
  whose interval is ``bounds``, the meter's quantization bounds, not a
  bootstrap), ``implied_limit_usd``}];
- ``fits``: ``pooled``, ``by_class``, ``by_model``, ``by_machine``, ``peak``,
  each {``status``, ``n_intervals``, ``n_positive``, ``n_days``, ``columns``
  {name: estimate (+ ``relative_to_rate``: estimate, except pooled/peak)},
  ``alpha`` (unattributed drain, %/h), ``collinear_pairs`` [[a, b, r]]};
  ``pooled`` adds ``rate`` and ``implied_limit_usd``; ``peak`` adds ``ratio``
  (peak / off-peak) and ``definition``;
- ``class_weights``: ``per_token`` [{``models``, ``list_multipliers``,
  ``weights`` {class: estimate}}] (meter weight of one token relative to an
  input token of the same model), ``wr15`` (estimate + ``list_value`` 1.6);
- ``collinearity``: ``columns``, ``matrix`` (Pearson r; null when undefined),
  ``threshold``, ``pairs``, ``warning``;
- ``drain``: ``days`` [{``day``, ``delta``, ``list_usd``, ``list_usd_all``,
  ``n_intervals``, ``rate`` (interval-level bootstrap within the day)}],
  ``windows`` [{``window_start``, ``resets_at``, ``latest_at``, ``latest_m``,
  ``delta_used``, ``list_usd_used``, ``n_intervals``}];
- ``attribution``: ``status``, ``label``, ``total_delta``, ``groups``
  {``machine``|``model``|``kind``|``entrypoint``|``project``|``variant``:
  [{``key``, ``list_usd``, ``share``, ``delta`` (estimate)}]},
  ``list_price_consistent`` {``status`` yes|no|unknown, ``classes_outside``,
  ``classes_unknown``, ``method``, ``intervals`` (simultaneous 90 %: Bonferroni
  over the classes tested)};
- ``tables``: ``tz``, ``hour_of_day`` and ``weekday`` [{``bin``, ``delta``,
  ``list_usd``, ``rate`` (estimate)}];
- ``footer``: ``measured``, ``estimated``, ``depends_on`` (architecture 7).
"""

from __future__ import annotations

import bisect
import csv
import datetime as _dt
import json
import math
import os
import random
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import limits_lib as lib

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None  # type: ignore[assignment,misc]

SCHEMA = 1
METER_WINDOW = {"seven_day": 7 * 86400, "five_hour": 5 * 3600}
METER_NAME = {"seven_day": "weekly", "five_hour": "5-hour"}
CLASSES = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
#: The by-class fit's columns: the five token classes (``cache_write_other`` is
#: priced as, and folded into, ``cache_write_5m``) and web searches.
FIT_CLASSES = CLASSES + ("web_searches",)
ANCHOR_GAP = 0.2
INVERSION_DELTA = -0.1
LAG = 60.0              # a fresh value bounds the meter only before observed_at - LAG (rev 2)
INVERSION_TOLERANCE = 0.1   # a fresh value this far below lo(observed_at - LAG) is unusable
EPS = 1e-9              # float slack for comparisons of 0.1-step values
DRAIN_PASSES = 2         # fixed-point passes of the drain placement (it converges in two)
QUANTUM = 0.05          # half the meter's 0.1 % display step
MIN_DAYS = 3
MIN_POSITIVE = 24
MIN_BIN_USD = 1.0
MIN_DAY_INTERVALS = 6
MIN_BIN_POSITIVE = 3    # a table bin / day row needs this many used intervals with delta > 0
MIN_BIN_DAYS = 2        # an hour/weekday bin (bootstrapped by day) needs this many distinct days
COLLINEAR_R = 0.95
MIN_BOOTSTRAP = 20
CI_LOW, CI_HIGH = 0.05, 0.95
PEAK_TZ = "America/Los_Angeles"
PEAK_HOURS = (5, 11)
LIST_WR15 = 2.0 / 1.25  # list price of a 1 h write / a 5 m write, every model in brd F7
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
#: Count columns priced per bucket (``limits_lib.price`` covers each), in this order.
_PRICE_COLS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h",
               "cache_write_other", "web_searches")
_DROP_REASONS = ("no_window", "unanchored", "cross_window", "inversion")
_ATTR_GROUPS = ("machine", "model", "kind", "entrypoint", "project", "variant")

MEASURED = (
    "meter values at 0.1 % resolution and their observation times (+-1 refresh for fresh samples)",
    "token counts per call (exact, from the API's own usage), priced at list (dated table)",
    "coverage gaps (the coverage block)",
)
ESTIMATED = (
    "rates and the implied limit", "class and model weights, WR-15", "machine rates",
    "attribution", "the peak ratio", "hour-of-day, weekday and per-day rates", "window-to-date rate",
)
DEPENDS_ON = (
    "all draining machines being instrumented (alpha absorbs the rest, at a cost in precision)",
    "the price table as the base scale",
    "the meter being linear in tokens within a window",
)


class ReportError(ValueError):
    """A bad option value; ``claude-limits report`` prints it and exits 2."""


# ── Options ───────────────────────────────────────────────────────────────────

_REL = re.compile(r"^(\d+(?:\.\d+)?)([dhm])$")
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def parse_when(value: str, now: float) -> float:
    """``Nd`` / ``Nh`` / ``Nm`` (before ``now``), ``now``, an ISO date (UTC midnight) or time."""
    v = (value or "").strip()
    if v == "now":
        return float(now)
    m = _REL.match(v)
    if m:
        return float(now) - float(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)]
    m = _DATE.match(v)
    if m:
        try:
            d = _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                             tzinfo=_dt.timezone.utc)
        except ValueError:
            raise ReportError(f"not a date: {value!r}") from None
        return d.timestamp()
    t = lib._parse_ts(v)
    if t is None:
        raise ReportError(f"not a time: {value!r} (use Nd, Nh, an ISO date or an ISO time)")
    return t


def _tz(name: str) -> _dt.tzinfo:
    if name.upper() in ("UTC", "Z"):
        return _dt.timezone.utc
    if ZoneInfo is None:  # pragma: no cover
        raise ReportError(f"time zone {name!r} needs zoneinfo")
    try:
        return ZoneInfo(name)
    except Exception:
        raise ReportError(f"unknown time zone: {name!r}") from None


def _peak_tz() -> Optional[_dt.tzinfo]:
    try:
        return _tz(PEAK_TZ)
    except ReportError:
        return None


def make_options(since: str = "28d", until: Optional[str] = None, account: Optional[str] = None,
                 meter: str = "seven_day", interval: int = 60, tz: str = "UTC",
                 bootstrap: int = 500, seed: int = 0, now: Optional[float] = None) -> Dict[str, Any]:
    """Validate the report options (architecture 6.1); a bad value is a ReportError."""
    now = time.time() if now is None else float(now)
    t_since = parse_when(since, now)
    t_until = now if until in (None, "") else parse_when(until, now)
    if t_until <= t_since:
        raise ReportError("--until must be later than --since")
    if meter not in METER_WINDOW:
        raise ReportError(f"--meter must be one of {', '.join(METER_WINDOW)}")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval <= 0 or interval % 5:
        raise ReportError("--interval must be a positive multiple of 5 minutes (buckets are 5 min)")
    if interval > 7 * 1440:
        raise ReportError("--interval must be at most 7 days")
    _tz(tz)
    if isinstance(bootstrap, bool) or not isinstance(bootstrap, int) or not (
            MIN_BOOTSTRAP <= bootstrap <= 100_000):
        raise ReportError(f"--bootstrap must be between {MIN_BOOTSTRAP} and 100000")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ReportError("--seed must be an integer")
    if account is not None and not re.match(r"^([0-9a-f]{12}|unknown)$", account):
        raise ReportError("--account must be a 12-hex-digit account hash (see `claude-limits status`)")
    return {"since": t_since, "until": t_until, "account": account, "meter": meter,
            "interval": interval, "tz": tz, "bootstrap": bootstrap, "seed": seed}


# ── Small helpers ─────────────────────────────────────────────────────────────


def _iso(t: Optional[float]) -> Optional[str]:
    if t is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _short(t: Optional[float]) -> str:
    if t is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t))


def _day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


class _TsCache:
    """RFC 3339 -> epoch seconds, cached (bucket starts repeat across rows)."""

    def __init__(self) -> None:
        self.memo: Dict[str, Optional[float]] = {}

    def __call__(self, s: Any) -> Optional[float]:
        if not isinstance(s, str):
            return None
        if s not in self.memo:
            self.memo[s] = lib._parse_ts(s)
        return self.memo[s]


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    pos = q * (n - 1)
    i = int(math.floor(pos))
    j = min(i + 1, n - 1)
    a, b = sorted_vals[i], sorted_vals[j]
    if math.isinf(a) or math.isinf(b):
        return math.inf if (a == math.inf or b == math.inf) else -math.inf
    return a + (pos - i) * (b - a)


def _ci90(values: Sequence[float]) -> Optional[Tuple[float, Optional[float]]]:
    """5th-95th percentile of the replicates; None if more than 10 % are undefined (0/0)."""
    if not values:
        return None
    vals = sorted(v for v in values if v == v)
    if len(vals) < 0.9 * len(values) or not vals:
        return None
    lo = _quantile(vals, CI_LOW)
    hi = _quantile(vals, CI_HIGH)
    if math.isinf(lo):
        return None
    return lo, (None if math.isinf(hi) else hi)


def _ratio(a: float, b: float) -> float:
    if b > 0:
        return a / b
    if a > 0:
        return math.inf
    return math.nan


def estimate(status: str, est: Optional[float] = None,
             ci: Optional[Tuple[float, Optional[float]]] = None,
             n_intervals: int = 0, n_days: int = 0, **extra: Any) -> Dict[str, Any]:
    """An estimate object; ``est``/``ci90`` only survive with status ``ok`` (invariant 1)."""
    ok = status == "ok" and est is not None and ci is not None
    if status == "ok" and not ok:
        status = "not_identified"
    d: Dict[str, Any] = {"status": status, "est": est if ok else None,
                         "ci90": [ci[0], ci[1]] if ok else None,
                         "n_intervals": int(n_intervals), "n_days": int(n_days)}
    d.update(extra)
    return d


def _from_reps(point: float, reps: Sequence[float], n_intervals: int, n_days: int,
               status: str = "ok", ratio: bool = False, **extra: Any) -> Dict[str, Any]:
    """An estimate from a point and its replicates.

    ``ratio=True`` marks a derived ratio: when its denominator is 0 in the point
    fit, or its interval is unbounded, the status is ``unbounded`` and neither
    the point nor the bounds are reported (a point beside an open interval would
    claim more than the data supports; state.md invariant 1).
    """
    if status != "ok":
        return estimate(status, n_intervals=n_intervals, n_days=n_days, **extra)
    if ratio and point == math.inf:
        return estimate("unbounded", n_intervals=n_intervals, n_days=n_days, **extra)
    if point != point or math.isinf(point):
        return estimate("not_identified", n_intervals=n_intervals, n_days=n_days, **extra)
    ci = _ci90(reps)
    if ratio and (ci is None and any(v == math.inf for v in reps) or (ci is not None and ci[1] is None)):
        return estimate("unbounded", n_intervals=n_intervals, n_days=n_days, **extra)
    return estimate("ok", point, ci, n_intervals, n_days, **extra)


# ── NNLS (Lawson-Hanson on the normal equations) ──────────────────────────────


def _chol_solve(M: List[List[float]], b: List[float]) -> Optional[List[float]]:
    n = len(b)
    Lm = [[0.0] * n for _ in range(n)]
    for i in range(n):
        Li = Lm[i]
        for j in range(i + 1):
            Lj = Lm[j]
            s = M[i][j]
            for k in range(j):
                s -= Li[k] * Lj[k]
            if i == j:
                if s <= 0.0:
                    return None
                Li[i] = math.sqrt(s)
            else:
                Li[j] = s / Lj[j]
    y = [0.0] * n
    for i in range(n):
        s = b[i]
        Li = Lm[i]
        for k in range(i):
            s -= Li[k] * y[k]
        y[i] = s / Li[i]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        s = y[i]
        for k in range(i + 1, n):
            s -= Lm[k][i] * x[k]
        x[i] = s / Lm[i][i]
    return x


def nnls(A: Sequence[Sequence[float]], c: Sequence[float], ridge: float = 1e-10) -> List[float]:
    """Solve min ||X b - y||^2, b >= 0, given A = X'X and c = X'y (Lawson-Hanson).

    Columns are scaled to unit diagonal first; a column with a zero diagonal
    has no data and stays 0. A ``ridge`` on the scaled diagonal keeps an exactly
    collinear passive set solvable (it picks the balanced split; the
    collinearity check, not this solver, decides whether a split means anything).
    """
    q = len(c)
    idx = [i for i in range(q) if A[i][i] > 0.0]
    out = [0.0] * q
    n = len(idx)
    if n == 0:
        return out
    d = [math.sqrt(A[i][i]) for i in idx]
    S = [[A[idx[r]][idx[s]] / (d[r] * d[s]) for s in range(n)] for r in range(n)]
    for r in range(n):
        S[r][r] += ridge
    g = [c[idx[r]] / d[r] for r in range(n)]
    tol = 1e-12 * max(1.0, max(abs(v) for v in g))
    x = [0.0] * n
    passive = [False] * n
    stuck = False
    for _outer in range(3 * n + 5):
        if stuck:
            break
        w = [g[r] - sum(S[r][s] * x[s] for s in range(n) if x[s]) for r in range(n)]
        best, jbest = tol, -1
        for r in range(n):
            if not passive[r] and w[r] > best:
                best, jbest = w[r], r
        if jbest < 0:
            break
        passive[jbest] = True
        for _inner in range(3 * n + 5):
            P = [r for r in range(n) if passive[r]]
            z = _chol_solve([[S[r][s] for s in P] for r in P], [g[r] for r in P])
            if z is None:  # numerically singular even with the ridge: keep the last feasible x
                passive[jbest] = False
                stuck = True
                break
            if all(v > 0.0 for v in z):
                x = [0.0] * n
                for k, r in enumerate(P):
                    x[r] = z[k]
                break
            alpha = 1.0
            for k, r in enumerate(P):
                if z[k] <= 0.0:
                    den = x[r] - z[k]
                    if den > 0.0:
                        alpha = min(alpha, x[r] / den)
            for k, r in enumerate(P):
                x[r] = x[r] + alpha * (z[k] - x[r])
                if x[r] <= 1e-15:
                    x[r] = 0.0
                    passive[r] = False
    for k, i in enumerate(idx):
        out[i] = max(0.0, x[k]) / d[k]
    return out


# ── The meter (architecture 6.2) ──────────────────────────────────────────────


class MeterWindow:
    """One meter window (architecture 6.2, rev 2): ``lo`` running max, ``hi`` usable-fresh suffix min.

    ``lo(t)`` is the running max of every sample observed at or before t.
    ``hi(t)`` is the min over the *usable* fresh samples observed at or after
    ``t + LAG``: a fresh value can be one refresh plus one API call old, so it
    bounds the meter only before ``observed_at - LAG``. A fresh sample is
    unusable when its value is below ``lo(observed_at - LAG) - 0.1`` (values are
    rounded to 0.1 and machines lag one another); it is counted, left out of
    ``hi``, still raises ``lo``, and never drops an interval by itself.
    """

    def __init__(self, resets_at: int, length: int, samples: List[Tuple[float, float, bool]]):
        self.resets_at = resets_at
        self.start = resets_at - length
        samples = sorted(samples, key=lambda s: (s[0], s[1]))
        self.times = [s[0] for s in samples]
        self.values = [s[1] for s in samples]
        self.fresh_count = sum(1 for s in samples if s[2])
        # pmax[i]: running max of values[0..i]; pmax_at[i]: the latest time it was seen.
        self.pmax: List[float] = []
        self.pmax_at: List[float] = []
        self.inversion_times: List[float] = []      # any sample below the running max
        best, best_at = -math.inf, -math.inf
        for t, v, _f in samples:
            if v < best - EPS:
                self.inversion_times.append(t)
            else:
                best, best_at = max(best, v), t
            self.pmax.append(best)
            self.pmax_at.append(best_at)
        # Usable fresh samples, then sfresh[i]: their min over [i..]; sfresh_at[i]: its earliest time.
        self.unusable_times: List[float] = []       # fresh samples left out of hi
        usable = [False] * len(samples)
        for i, (t, v, fresh) in enumerate(samples):
            if not fresh:
                continue
            k = bisect.bisect_right(self.times, t - LAG)
            if k > 0 and v < self.pmax[k - 1] - INVERSION_TOLERANCE - EPS:
                self.unusable_times.append(t)
            else:
                usable[i] = True
        self.sfresh: List[float] = [math.inf] * len(samples)
        self.sfresh_at: List[float] = [math.inf] * len(samples)
        low, low_at = math.inf, math.inf
        for i in range(len(samples) - 1, -1, -1):
            if usable[i] and samples[i][1] <= low:
                low, low_at = samples[i][1], samples[i][0]
            self.sfresh[i] = low
            self.sfresh_at[i] = low_at

    def covers(self, t: float) -> bool:
        return self.start <= t < self.resets_at

    def _bounds_at(self, t: float) -> Tuple[Optional[float], float, Optional[float], float]:
        i = bisect.bisect_right(self.times, t)
        j = bisect.bisect_left(self.times, t + LAG)
        lo = self.pmax[i - 1] if i > 0 else None
        lo_at = self.pmax_at[i - 1] if i > 0 else -math.inf
        hi: Optional[float] = self.sfresh[j] if j < len(self.times) else math.inf
        hi_at = self.sfresh_at[j] if j < len(self.times) else math.inf
        if hi is not None and math.isinf(hi):
            hi = None
        return lo, lo_at, hi, hi_at

    def bounds(self, t: float) -> Tuple[Optional[float], Optional[float]]:
        """``(lo, hi)`` at t; None where no sample bounds that side."""
        lo, _la, hi, _ha = self._bounds_at(t)
        return lo, hi

    def state(self, t: float, clock: Optional[Any] = None
              ) -> Tuple[str, Optional[float], Optional[float], Optional[float]]:
        """``(state, m, lo, hi)``; state is ``anchored`` or ``unanchored``.

        Anchored when both bounds exist and ``hi - lo <= 0.2`` (the usability
        rule keeps ``hi >= lo - 0.1``). ``m`` is interpolated linearly in time
        between the sample that set ``lo`` and the one that set ``hi``, so it
        lies between them. (The plain midpoint holds m flat through an idle
        stretch, so every interval inside it reads delta 0 while unreported usage
        keeps draining: that biases alpha toward 0 and the rate up.)
        """
        lo, lo_at, hi, hi_at = self._bounds_at(t)
        # No sample at or before t: lo stays unknown here (the grid never assumes 0, so
        # a few boundaries per window are dropped). The assumed 0 at the window start
        # is used only by window-to-date (architecture 6.2/6.3).
        if lo is None or hi is None:
            return "unanchored", None, lo, hi
        gap = hi - lo
        if gap > ANCHOR_GAP + EPS:
            return "unanchored", None, lo, hi
        frac = None
        if clock is not None:
            d_lo, d_hi = clock(lo_at), clock(hi_at)
            if d_hi - d_lo > 1e-12:
                frac = (clock(t) - d_lo) / (d_hi - d_lo)
        if frac is None and hi_at > lo_at:
            frac = (t - lo_at) / (hi_at - lo_at)
        m = lo + gap * min(1.0, max(0.0, frac)) if frac is not None else (lo + hi) / 2.0
        return "anchored", m, lo, hi


def _drain_clock(buckets: List[Tuple[float, float]], rate: float, alpha_h: float) -> Optional[Any]:
    """t -> expected cumulative drain: rate x list-$ (each bucket spread over its 300 s) + alpha x hours.

    None when neither term moves (no fit), so interpolation falls back to time.
    """
    if rate <= 0 and alpha_h <= 0:
        return None
    per: Dict[float, float] = {}
    for t, usd in buckets:
        per[t] = per.get(t, 0.0) + usd
    starts = sorted(per)
    cum = [0.0]
    for t in starts:
        cum.append(cum[-1] + per[t])

    def clock(t: float) -> float:
        i = bisect.bisect_right(starts, t) - 1
        usd = 0.0
        if i >= 0:
            usd = cum[i] + per[starts[i]] * min(1.0, (t - starts[i]) / lib.BUCKET_SECONDS)
        return rate * usd + alpha_h * t / 3600.0
    return clock


def _window_id(resets_at: int) -> int:
    return int(math.floor(resets_at / 3600.0 + 0.5)) * 3600


# ── Loading ───────────────────────────────────────────────────────────────────


class _Bucket:
    __slots__ = ("t", "machine", "model", "kind", "variant", "project", "entrypoint", "L",
                 "cls", "other_usd")

    def __init__(self, t: float, machine: str, model: str, kind: str, variant: str, project: str,
                 entrypoint: str, cls: List[float], other_usd: float):
        self.t = t
        self.machine = machine
        self.model = model
        self.kind = kind
        self.variant = variant
        self.project = project
        self.entrypoint = entrypoint
        self.cls = cls
        self.L = sum(cls)
        self.other_usd = other_usd


def _open_mirror(path: str) -> Optional[sqlite3.Connection]:
    if not os.path.isfile(path):
        return None
    try:
        conn = sqlite3.connect(path, timeout=10)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error:
        return None
    if not {"samples", "buckets"} <= names:
        conn.close()
        return None
    return conn


def _meta(conn: sqlite3.Connection, key: str) -> Any:
    try:
        row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] is not None else None
    except (sqlite3.Error, ValueError):
        return None


class _Prices:
    def __init__(self) -> None:
        self.memo: Dict[Tuple[str, str], Optional[Tuple[float, ...]]] = {}

    def __call__(self, model: str, variant: str) -> Optional[Tuple[float, ...]]:
        key = (model, variant)
        if key not in self.memo:
            ps = [lib.price(model, variant, c) for c in _PRICE_COLS]
            self.memo[key] = None if any(p is None for p in ps) else tuple(ps)  # type: ignore
        return self.memo[key]


# ── The report ────────────────────────────────────────────────────────────────


class Report:
    """``data``: the JSON-able content; ``intervals``: the interval table (for the CSV)."""

    def __init__(self, data: Dict[str, Any], intervals: List[Dict[str, Any]]):
        self.data = data
        self.intervals = intervals


class _Fit:
    """One NNLS fit: point estimate plus the bootstrap replicates (same day draws for all)."""

    def __init__(self, name: str, cols: List[str], X: List[List[float]], y: List[float],
                 days: List[int], n_days: int, reps: List[List[int]], hours: List[float]):
        self.name = name
        self.n_intervals = len(y)
        self.n_positive = sum(1 for v in y if v > 0)
        self.n_days = len(set(days))
        self.status = ("insufficient_data" if self.n_days < MIN_DAYS or self.n_positive < MIN_POSITIVE
                       else "ok")
        # Columns with no data are dropped (reported as such), never fitted as 0.
        keep = [j for j, c in enumerate(cols) if any(row[j] > 0 for row in X)]
        self.cols = [cols[j] for j in keep]
        self.empty = [c for j, c in enumerate(cols) if j not in keep]
        rows = [[row[j] for j in keep] + [h] for row, h in zip(X, hours)]
        self.rows = rows
        q = len(self.cols) + 1
        self.q = q
        self.col_n: Dict[str, Tuple[int, int]] = {}
        for k, c in enumerate(self.cols):
            nz = [d for row, d in zip(rows, days) if row[k] > 0]
            self.col_n[c] = (len(nz), len(set(nz)))
        self.col_n["alpha"] = (self.n_intervals, self.n_days)
        tri = q * (q + 1) // 2
        A_days = [[0.0] * tri for _ in range(n_days)]
        c_days = [[0.0] * q for _ in range(n_days)]
        for row, yi, d in zip(rows, y, days):
            Ad, cd = A_days[d], c_days[d]
            k = 0
            for i in range(q):
                ri = row[i]
                if ri:
                    for j in range(i, q):
                        Ad[k + j - i] += ri * row[j]
                    cd[i] += ri * yi
                k += q - i
        self.point = self._solve(A_days, c_days, [1] * n_days) if rows else [0.0] * q
        self.reps: List[List[float]] = []
        if rows and self.status == "ok":
            for counts in reps:
                self.reps.append(self._solve(A_days, c_days, counts))

    def _solve(self, A_days: List[List[float]], c_days: List[List[float]],
               counts: Sequence[int]) -> List[float]:
        q = self.q
        tri = q * (q + 1) // 2
        A = [0.0] * tri
        c = [0.0] * q
        for d, w in enumerate(counts):
            if not w:
                continue
            Ad, cd = A_days[d], c_days[d]
            for k in range(tri):
                A[k] += w * Ad[k]
            for i in range(q):
                c[i] += w * cd[i]
        M = [[0.0] * q for _ in range(q)]
        k = 0
        for i in range(q):
            for j in range(i, q):
                M[i][j] = M[j][i] = A[k]
                k += 1
        return nnls(M, c)

    def _missing(self, **extra: Any) -> Dict[str, Any]:
        """A column without data: "no data", or the fit's own status when the fit is insufficient."""
        if self.status == "ok":
            return estimate("no_data", **extra)
        return estimate(self.status, n_intervals=self.n_intervals, n_days=self.n_days, **extra)

    def index(self, col: str) -> Optional[int]:
        if col == "alpha":
            return self.q - 1
        return self.cols.index(col) if col in self.cols else None

    def coef_status(self, col: str) -> str:
        if self.status != "ok":
            return self.status
        n_int, n_d = self.col_n.get(col, (0, 0))
        if col != "alpha" and (n_d < MIN_DAYS or n_int < MIN_POSITIVE):
            return "insufficient_data"
        return "ok"

    def coef(self, col: str, status: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
        k = self.index(col)
        n_int, n_d = self.col_n.get(col, (0, 0))
        if k is None:
            return self._missing(**extra)
        st = status or self.coef_status(col)
        return _from_reps(self.point[k], [r[k] for r in self.reps], n_int, n_d, st, **extra)

    def ratio(self, num: str, den: str, scale: float = 1.0, status: Optional[str] = None,
              **extra: Any) -> Dict[str, Any]:
        i, j = self.index(num), self.index(den)
        if i is None or j is None:
            return self._missing(**extra)
        st = status or (self.coef_status(num) if self.coef_status(num) != "ok"
                        else self.coef_status(den))
        n_int = min(self.col_n[num][0], self.col_n[den][0])
        n_d = min(self.col_n[num][1], self.col_n[den][1])
        return _from_reps(scale * _ratio(self.point[i], self.point[j]),
                          [scale * _ratio(r[i], r[j]) for r in self.reps], n_int, n_d, st, ratio=True,
                          **extra)


def _union(a: List[Optional[float]], b: List[Optional[float]]) -> List[Optional[float]]:
    lo = min(a[0], b[0])  # type: ignore[type-var]
    hi = None if a[1] is None or b[1] is None else max(a[1], b[1])
    return [lo, hi]


def _widen(a: Any, b: Any) -> None:
    """Widen every ``ok`` interval in tree ``a`` to also cover its twin in tree ``b`` (same shape).

    The point estimates and counts stay ``a``'s. The combined status of an
    estimate is the worse of the two placements': an ``ok`` twin whose partner is
    not ``ok`` takes the partner's status with no number, never a narrow ``ok``.
    """
    if isinstance(a, dict) and isinstance(b, dict):
        if "ci90" in a and "ci90" in b and a.get("status") == "ok" and b.get("status") != "ok":
            a["status"] = b.get("status")
            a["est"] = None
            a["ci90"] = None
        elif (a.get("status") == "ok" and b.get("status") == "ok" and a.get("ci90") is not None
                and b.get("ci90") is not None):
            a["ci90"] = _union(a["ci90"], b["ci90"])
        if "classes_outside" in a and isinstance(a.get("intervals"), dict):
            for c, iv in a["intervals"].items():
                other = b.get("intervals", {}).get(c)
                if other is not None:
                    a["intervals"][c] = _union(iv, other)
        for k, v in a.items():
            if k != "intervals" and k in b:
                _widen(v, b[k])
    elif isinstance(a, list) and isinstance(b, list):
        for x, y in zip(a, b):
            _widen(x, y)


def _consistency(result: Dict[str, Any]) -> None:
    """Re-derive the list-price verdict from the (widened) simultaneous intervals."""
    lc = result["attribution"]["list_price_consistent"]
    outside = [c for c, (lo, hi) in lc["intervals"].items()
               if not (lo <= 1.0 and (hi is None or 1.0 <= hi))]
    lc["classes_outside"] = outside
    if outside:
        lc["status"] = "no"
    elif lc["status"] == "no":
        lc["status"] = "yes" if not lc["classes_unknown"] else "unknown"


def _pearson(rows: List[List[float]], k: int) -> List[List[Optional[float]]]:
    n = len(rows)
    out: List[List[Optional[float]]] = [[None] * k for _ in range(k)]
    if n < 3:
        return out
    means = [sum(r[i] for r in rows) / n for i in range(k)]
    cen = [[r[i] - means[i] for i in range(k)] for r in rows]
    ss = [math.sqrt(sum(c[i] * c[i] for c in cen)) for i in range(k)]
    for i in range(k):
        for j in range(i, k):
            if ss[i] <= 0 or ss[j] <= 0:
                continue
            r = sum(c[i] * c[j] for c in cen) / (ss[i] * ss[j])
            r = max(-1.0, min(1.0, r))
            out[i][j] = out[j][i] = r
    return out


def _collinear_pairs(cols: List[str], matrix: List[List[Optional[float]]]) -> List[List[Any]]:
    pairs = []
    for i in range(len(cols)):
        for j in range(i + 1, len(cols)):
            r = matrix[i][j]
            if r is not None and abs(r) > COLLINEAR_R:
                pairs.append([cols[i], cols[j], r])
    return pairs


def build_report(opts: Dict[str, Any], mirror_path: Optional[str] = None) -> Report:
    """Load the mirror, build the meter series and the intervals, fit, tabulate (architecture 6)."""
    meter = opts["meter"]
    wlen = METER_WINDOW[meter]
    since, until = float(opts["since"]), float(opts["until"])
    step = int(opts["interval"]) * 60
    tz = _tz(opts["tz"])
    ptz = _peak_tz()
    path = mirror_path or lib.paths().mirror_db
    ts = _TsCache()
    prices = _Prices()

    # ── Load (architecture 6.1) ──
    mirror_info: Dict[str, Any] = {"path": path, "exists": os.path.isfile(path),
                                   "last_pull_at": None, "last_pull_result": None}
    raw_samples: List[tuple] = []
    raw_buckets: List[tuple] = []
    conn = _open_mirror(path)
    if conn is not None:
        try:
            at = _meta(conn, "last_pull_at")
            mirror_info["last_pull_at"] = _iso(at) if isinstance(at, (int, float)) else None
            mirror_info["last_pull_result"] = _meta(conn, "last_pull_result")
            margin = 86400
            raw_samples = conn.execute(
                "SELECT machine, account, observed_at, fresh, five_hour_pct, five_hour_resets_at,"
                " seven_day_pct, seven_day_resets_at FROM samples"
                " WHERE observed_at >= ? AND observed_at <= ?",
                (_iso(since - wlen - margin), _iso(until + wlen + margin))).fetchall()
            raw_buckets = conn.execute(
                "SELECT machine, account, bucket_start, model, kind, variant, project, entrypoint, "
                + ", ".join(lib.COUNT_COLS) + " FROM buckets WHERE bucket_start >= ? AND bucket_start < ?",
                (_iso(since - wlen - margin), _iso(until + margin))).fetchall()
        except sqlite3.Error:
            raw_samples, raw_buckets = [], []
        finally:
            conn.close()

    # Accounts seen in the range; the default is the one with the most samples.
    acc_samples: Dict[str, int] = {}
    acc_buckets: Dict[str, int] = {}
    samples: List[tuple] = []   # (account, machine, t, fresh, (value, resets_at))
    for mach, acct, obs, fresh, p5, r5, p7, r7 in raw_samples:
        t = ts(obs)
        if t is None:
            continue
        if since <= t < until:
            acc_samples[acct] = acc_samples.get(acct, 0) + 1
        samples.append((acct, mach, t, bool(fresh),
                        (p7, r7) if meter == "seven_day" else (p5, r5)))  # type: ignore[arg-type]
    for row in raw_buckets:
        t = ts(row[2])
        if t is not None and since <= t < until:
            acc_buckets[row[1]] = acc_buckets.get(row[1], 0) + 1
    names = sorted(set(acc_samples) | set(acc_buckets))
    account = opts.get("account")
    if account is None and names:
        account = sorted(names, key=lambda a: (-acc_samples.get(a, 0), -acc_buckets.get(a, 0), a))[0]
    accounts = [{"account": a, "samples": acc_samples.get(a, 0), "buckets": acc_buckets.get(a, 0),
                 "chosen": a == account} for a in names]

    # Machines (coverage) and the chosen account's meter samples.
    machines: Dict[str, Dict[str, Any]] = {}

    def mrow(name: str) -> Dict[str, Any]:
        if name not in machines:
            machines[name] = {"machine": name, "first_bucket": None, "last_bucket": None,
                              "buckets": 0, "first_sample": None, "last_sample": None,
                              "samples": 0, "fresh_samples": 0}
        return machines[name]

    by_window: Dict[int, List[Tuple[float, float, bool]]] = {}
    sample_days: Set[str] = set()
    n_meter = n_meter_fresh = 0
    for acct, mach, t, fresh, (value, resets) in samples:  # type: ignore[misc]
        if acct != account:
            continue
        if since <= t < until:
            r = mrow(mach)
            r["samples"] += 1
            r["fresh_samples"] += int(fresh)
            r["first_sample"] = t if r["first_sample"] is None else min(r["first_sample"], t)
            r["last_sample"] = t if r["last_sample"] is None else max(r["last_sample"], t)
        if value is None or resets is None or isinstance(value, bool):
            continue
        if since <= t < until:
            n_meter += 1
            n_meter_fresh += int(fresh)
            sample_days.add(_day(t))
        if since - wlen <= t <= until + wlen:
            by_window.setdefault(_window_id(int(resets)), []).append((t, float(value), fresh))
    windows = [MeterWindow(w, wlen, s) for w, s in sorted(by_window.items())]
    windows = [w for w in windows if w.resets_at > since - wlen and w.start < until + wlen]

    # Buckets of the chosen account, priced at list (architecture 6.1).
    excluded: Dict[str, Dict[str, Any]] = {}
    in_range: List[_Bucket] = []
    wtd_buckets: List[_Bucket] = []
    clock_buckets: List[Tuple[float, float]] = []
    token_days: Set[str] = set()
    usd_model: Dict[str, float] = {}
    usd_variant: Dict[str, float] = {}
    usd_class = dict.fromkeys(FIT_CLASSES, 0.0)
    other_tokens = 0
    other_usd = 0.0
    web_total = 0
    for row in raw_buckets:
        mach, acct, bstart, model, kind, variant, project, entry = row[:8]
        if acct != account:
            continue
        t = ts(bstart)
        if t is None:
            continue
        counts = dict(zip(lib.COUNT_COLS, row[8:]))
        inside = since <= t < until
        if inside:
            r = mrow(mach)
            r["buckets"] += 1
            r["first_bucket"] = t if r["first_bucket"] is None else min(r["first_bucket"], t)
            r["last_bucket"] = t if r["last_bucket"] is None else max(r["last_bucket"], t)
            token_days.add(_day(t))
        pv = prices(model, variant)
        if pv is None:
            if inside:
                known = lib.price(model, "standard", "input") is not None
                key = f"{model} [{variant}]" if known else model
                ex = excluded.setdefault(key, {"model": key, "messages": 0,
                                               "tokens": dict.fromkeys(_PRICE_COLS, 0)})
                ex["messages"] += int(counts["messages"] or 0)
                for c in _PRICE_COLS:
                    ex["tokens"][c] += int(counts[c] or 0)
            continue
        n = [int(counts[c] or 0) for c in _PRICE_COLS]
        usd = [n[i] * pv[i] / 1e6 for i in range(len(_PRICE_COLS))]
        cls = [usd[0], usd[1], usd[2], usd[3] + usd[5], usd[4], usd[6]]
        b = _Bucket(t, mach, model, kind, variant, project, entry, cls, usd[5])
        if inside:
            in_range.append(b)
            usd_model[model] = usd_model.get(model, 0.0) + b.L
            usd_variant[variant] = usd_variant.get(variant, 0.0) + b.L
            for i, c in enumerate(FIT_CLASSES):
                usd_class[c] += cls[i]
            other_tokens += n[5]
            other_usd += usd[5]
            web_total += n[6]
        if t < until:
            wtd_buckets.append(b)
        clock_buckets.append((t, b.L))

    # ── The grid (architecture 6.3) ──
    g0 = int(math.ceil(since / step)) * step
    bounds_t = []
    t = g0
    while t <= until:
        bounds_t.append(t)
        t += step
    bstate: List[Dict[int, Tuple[str, Optional[float], Optional[float], Optional[float]]]] = []
    for tb in bounds_t:
        bstate.append({w.resets_at: w.state(tb) for w in windows if w.covers(tb)})
    anchored_bounds = sum(1 for s in bstate if any(v[0] == "anchored" for v in s.values()))

    intervals: List[Dict[str, Any]] = []
    for k in range(len(bounds_t) - 1):
        a, b = bounds_t[k], bounds_t[k + 1]
        sa, sb = bstate[k], bstate[k + 1]
        common = sorted(set(sa) & set(sb), reverse=True)
        used, reason, win, m_a, m_b, delta = False, "", None, None, None, None
        anch = [w for w in common if sa[w][0] == "anchored" and sb[w][0] == "anchored"]
        if anch:
            win = anch[0]
            m_a, m_b = sa[win][1], sb[win][1]
            delta = m_b - m_a  # type: ignore[operator]
            if delta < INVERSION_DELTA - EPS:
                reason = "inversion"
            else:
                used = True
        elif not sa or not sb:
            reason = "no_window"
        elif any(v[0] == "anchored" for v in sa.values()) and any(
                v[0] == "anchored" for v in sb.values()):
            reason = "cross_window"
        else:
            reason = "unanchored"
        local = _dt.datetime.fromtimestamp(a, tz)
        peak = None
        if ptz is not None:
            la = _dt.datetime.fromtimestamp(a, ptz)
            peak = la.weekday() < 5 and PEAK_HOURS[0] <= la.hour < PEAK_HOURS[1]
        intervals.append({
            "a": a, "b": b, "window": win, "used": used, "reason": reason,
            "m_a": m_a, "m_b": m_b, "delta": delta, "hours": step / 3600.0,
            "day": _day(a), "hour": local.hour, "weekday": local.weekday(), "peak": peak,
            "L": 0.0, "cls": [0.0] * len(FIT_CLASSES),
            "groups": {g: {} for g in _ATTR_GROUPS},
        })
    n_grid = len(intervals)
    for bk in in_range:
        if not bounds_t or bk.t < g0:
            continue
        k = int((bk.t - g0) // step)
        if k >= n_grid:
            continue
        iv = intervals[k]
        iv["L"] += bk.L
        for i in range(len(FIT_CLASSES)):
            iv["cls"][i] += bk.cls[i]
        gr = iv["groups"]
        for g, key in (("machine", bk.machine), ("model", bk.model), ("kind", bk.kind),
                       ("entrypoint", bk.entrypoint), ("project", bk.project),
                       ("variant", bk.variant)):
            gr[g][key] = gr[g].get(key, 0.0) + bk.L

    # The drain placement (see ``_drain_clock``): the same anchored boundaries, with m placed
    # along the expected drain between the bracketing samples. It only widens the intervals.
    for iv in intervals:
        iv["delta_drain"] = iv["delta"]
    dkey = "delta"
    for _pass in range(DRAIN_PASSES):
        first = [iv for iv in intervals if iv["used"]]
        if not first:
            break
        A = [[0.0, 0.0], [0.0, 0.0]]
        c = [0.0, 0.0]
        for iv in first:
            row = (iv["L"], iv["hours"])
            for i2 in range(2):
                c[i2] += row[i2] * iv[dkey]
                for j2 in range(2):
                    A[i2][j2] += row[i2] * row[j2]
        beta, alpha_h = nnls(A, c)
        clock = _drain_clock(clock_buckets, beta, alpha_h)
        if clock is None:
            break
        placed = [{w.resets_at: w.state(tb, clock)[1] for w in windows if w.covers(tb)}
                  for tb in bounds_t]
        for k, iv in enumerate(intervals):
            if iv["used"]:
                iv["delta_drain"] = placed[k + 1][iv["window"]] - placed[k][iv["window"]]
        dkey = "delta_drain"
    used = [iv for iv in intervals if iv["used"]]
    day_names = sorted({iv["day"] for iv in used})
    day_ix = {d: i for i, d in enumerate(day_names)}
    n_days = len(day_names)
    days = [day_ix[iv["day"]] for iv in used]
    hours = [iv["hours"] for iv in used]
    n_positive = sum(1 for iv in used if iv["delta"] > 0)
    dropped = dict.fromkeys(_DROP_REASONS, 0)
    for iv in intervals:
        if not iv["used"]:
            dropped[iv["reason"]] += 1
    inv_samples = sum(1 for w in windows for t in w.inversion_times if since <= t < until)
    unusable = sum(1 for w in windows for t in w.unusable_times if since <= t < until)

    # ── Bootstrap draws, shared by every fit and table (architecture 6.4) ──
    rng = random.Random(int(opts["seed"]))
    reps: List[List[int]] = []
    if n_days:
        for _ in range(int(opts["bootstrap"])):
            counts = [0] * n_days
            for d in rng.choices(range(n_days), k=n_days):
                counts[d] += 1
            reps.append(counts)

    def keys_of(group: str) -> List[str]:
        out: Dict[str, float] = {}
        for iv in used:
            for kk, v in iv["groups"][group].items():
                out[kk] = out.get(kk, 0.0) + v
        return sorted(k2 for k2, v in out.items() if v > 0)

    def analyse(dkey: str) -> Dict[str, Any]:
        """Fits, class weights, tables, per-day drain and attribution for one placement of m."""
        y = [iv[dkey] for iv in used]
        models = keys_of("model")
        mach_names = keys_of("machine")
        fits: Dict[str, _Fit] = {
            "pooled": _Fit("pooled", ["list_usd"], [[iv["L"]] for iv in used], y, days, n_days, reps,
                           hours),
            "by_class": _Fit("by_class", list(FIT_CLASSES), [list(iv["cls"]) for iv in used], y, days,
                             n_days, reps, hours),
            "by_model": _Fit("by_model", models,
                             [[iv["groups"]["model"].get(m, 0.0) for m in models] for iv in used],
                             y, days, n_days, reps, hours),
            "by_machine": _Fit("by_machine", mach_names,
                               [[iv["groups"]["machine"].get(m, 0.0) for m in mach_names] for iv in used],
                               y, days, n_days, reps, hours),
        }
        if ptz is not None:
            fits["peak"] = _Fit("peak", ["off_peak", "peak"],
                                [[iv["L"] * (0.0 if iv["peak"] else 1.0), iv["L"] * (1.0 if iv["peak"] else 0.0)]
                                 for iv in used], y, days, n_days, reps, hours)
        pooled = fits["pooled"]
        p_rate = pooled.point[0] if pooled.q > 1 else 0.0
        rep_rates = [r[0] for r in pooled.reps] if pooled.q > 1 else []

        # Collinearity of every multi-column fit; the class matrix is printed.
        coll: Dict[str, List[List[Any]]] = {}
        class_matrix: List[List[Optional[float]]] = []
        for name, f in fits.items():
            if len(f.cols) < 2:
                coll[name] = []
                continue
            mat = _pearson([r[:-1] for r in f.rows], len(f.cols))
            coll[name] = _collinear_pairs(f.cols, mat)
            if name == "by_class":
                class_matrix = mat

        def collinear_with(name: str, col: str) -> List[str]:
            out = []
            for a_, b_, _r in coll.get(name, []):
                if a_ == col:
                    out.append(b_)
                elif b_ == col:
                    out.append(a_)
            return out

        def fit_json(name: str, relative: bool) -> Dict[str, Any]:
            f = fits[name]
            cols: Dict[str, Any] = {}
            for c in f.cols:
                cw = collinear_with(name, c)
                st = "not_separable" if cw and f.coef_status(c) == "ok" else None
                extra: Dict[str, Any] = {"collinear_with": cw} if cw else {}
                e = f.coef(c, status=st, **extra)
                if relative and f.q > 1:
                    k = f.index(c)
                    n_int, n_d = f.col_n[c]
                    rst = e["status"] if e["status"] != "ok" else pooled.status
                    e["relative_to_rate"] = _from_reps(
                        _ratio(f.point[k], p_rate),  # type: ignore[index]
                        [_ratio(r[k], rr) for r, rr in zip(f.reps, rep_rates)],  # type: ignore[index]
                        n_int, n_d, rst, ratio=True)
                cols[c] = e
            for c in f.empty:
                cols[c] = estimate("no_data" if f.status == "ok" else f.status,
                                   n_intervals=f.n_intervals, n_days=f.n_days)
            return {"status": f.status, "n_intervals": f.n_intervals, "n_positive": f.n_positive,
                    "n_days": f.n_days, "columns": cols, "alpha": f.coef("alpha"),
                    "collinear_pairs": coll.get(name, [])}

        fits_json: Dict[str, Any] = {
            "pooled": fit_json("pooled", False),
            "by_class": fit_json("by_class", True),
            "by_model": fit_json("by_model", True),
            "by_machine": fit_json("by_machine", True),
        }
        fits_json["pooled"]["rate"] = fits_json["pooled"]["columns"].get("list_usd", estimate("no_data"))
        if pooled.q > 1:
            fits_json["pooled"]["implied_limit_usd"] = _from_reps(
                _ratio(100.0, p_rate), [_ratio(100.0, r) for r in rep_rates], pooled.col_n["list_usd"][0],
                pooled.col_n["list_usd"][1], pooled.coef_status("list_usd"), ratio=True)
        else:
            fits_json["pooled"]["implied_limit_usd"] = estimate(
                "insufficient_data" if pooled.status != "ok" else "no_data")
        peak_def = f"weekday {PEAK_HOURS[0]:02d}:00-{PEAK_HOURS[1]:02d}:00 {PEAK_TZ} at the interval start"
        if "peak" in fits:
            fits_json["peak"] = fit_json("peak", False)
            fits_json["peak"]["ratio"] = fits["peak"].ratio("peak", "off_peak")
        else:
            fits_json["peak"] = {"status": "unavailable", "columns": {}, "collinear_pairs": [],
                                 "ratio": estimate("unavailable"), "alpha": estimate("unavailable"),
                                 "n_intervals": len(used), "n_positive": n_positive, "n_days": n_days}
        fits_json["peak"]["definition"] = peak_def

        # ── Class weights and WR-15 (derived from the by-class fit's replicates) ──
        fc = fits["by_class"]
        per_token: List[Dict[str, Any]] = []
        groups: Dict[Tuple[float, ...], List[str]] = {}
        for m in models:
            base = [lib.price(m, "standard", c) for c in CLASSES]
            if any(p is None or p <= 0 for p in base):
                continue
            mult = tuple(round(base[i] / base[0], 6) for i in range(len(CLASSES)))  # type: ignore[operator]
            groups.setdefault(mult, []).append(m)
        for mult, ms in sorted(groups.items(), key=lambda kv: kv[1]):
            weights: Dict[str, Any] = {}
            for i, c in enumerate(CLASSES):
                cw = sorted(set(collinear_with("by_class", c)) | set(collinear_with("by_class", "input")))
                if c == "input":
                    weights[c] = fc.ratio(c, "input", mult[i], list_value=mult[i]) if fc.index(c) is not None \
                        else estimate("no_data", list_value=mult[i])
                    continue
                st = None
                if cw and fc.status == "ok" and fc.coef_status(c) == "ok" and fc.coef_status("input") == "ok":
                    st = "not_separable"
                extra = {"list_value": mult[i]}
                if cw:
                    extra["collinear_with"] = cw
                weights[c] = fc.ratio(c, "input", mult[i], status=st, **extra)
            per_token.append({"models": ms, "list_multipliers": dict(zip(CLASSES, mult)),
                              "weights": weights})
        wr_cw = sorted(set(collinear_with("by_class", "cache_write_1h"))
                       | set(collinear_with("by_class", "cache_write_5m")))
        wr_st = None
        if wr_cw and fc.status == "ok" and fc.coef_status("cache_write_1h") == "ok" \
                and fc.coef_status("cache_write_5m") == "ok":
            wr_st = "not_separable"
        wr_extra: Dict[str, Any] = {"list_value": LIST_WR15}
        if wr_cw:
            wr_extra["collinear_with"] = wr_cw
        wr15 = fc.ratio("cache_write_1h", "cache_write_5m", LIST_WR15, status=wr_st, **wr_extra)
        pairs = coll.get("by_class", [])
        warning = None
        if pairs:
            warning = ("these class pairs cannot be separated with the data at hand: "
                       + "; ".join(f"{a_} ~ {b_} (r={r_:+.2f})" for a_, b_, r_ in pairs))
        collinearity = {"columns": list(fc.cols), "matrix": class_matrix, "threshold": COLLINEAR_R,
                        "pairs": pairs, "warning": warning}

        # ── Ratio tables (architecture 6.5): per-day sums, the same day draws ──
        gate_ok = n_days >= MIN_DAYS and n_positive >= MIN_POSITIVE   # the global gate (6.5)

        def ratio_table(bin_of, bins: Sequence[Any], label) -> List[Dict[str, Any]]:
            sums: Dict[Any, Dict[int, List[float]]] = {b_: {} for b_ in bins}
            nint: Dict[Any, int] = {b_: 0 for b_ in bins}
            npos: Dict[Any, int] = {b_: 0 for b_ in bins}
            for iv, d in zip(used, days):
                b_ = bin_of(iv)
                acc = sums[b_].setdefault(d, [0.0, 0.0])
                acc[0] += iv[dkey]
                acc[1] += iv["L"]
                nint[b_] += 1
                npos[b_] += 1 if iv[dkey] > 0 else 0
            rows_out = []
            for b_ in bins:
                per_day = sums[b_]
                dsum = sum(v[0] for v in per_day.values())
                lsum = sum(v[1] for v in per_day.values())
                nd = len(per_day)
                if not per_day:
                    e = estimate("n/a", n_intervals=0, n_days=0)
                elif not gate_ok:
                    e = estimate("insufficient_data", n_intervals=nint[b_], n_days=nd)
                elif lsum < MIN_BIN_USD or npos[b_] < MIN_BIN_POSITIVE or nd < MIN_BIN_DAYS:
                    e = estimate("n/a", n_intervals=nint[b_], n_days=nd)
                elif nd < MIN_DAYS:
                    e = estimate("insufficient_data", n_intervals=nint[b_], n_days=nd)
                else:
                    items = list(per_day.items())
                    vals = []
                    for counts in reps:
                        num = den = 0.0
                        for d, (dd, ll) in items:
                            w = counts[d]
                            if w:
                                num += w * dd
                                den += w * ll
                        vals.append(_ratio(num, den))
                    e = _from_reps(dsum / lsum, vals, nint[b_], nd, ratio=True)
                rows_out.append({"bin": label(b_), "delta": dsum, "list_usd": lsum, "rate": e})
            return rows_out

        tables = {
            "tz": opts["tz"],
            "hour_of_day": ratio_table(lambda iv: iv["hour"], range(24), lambda h: f"{h:02d}"),
            "weekday": ratio_table(lambda iv: iv["weekday"], range(7), lambda w: WEEKDAYS[w]),
        }

        # Drain per UTC day: rate with an interval-level bootstrap within the day.
        all_by_day: Dict[str, float] = {}
        for bk in in_range:
            all_by_day[_day(bk.t)] = all_by_day.get(_day(bk.t), 0.0) + bk.L
        day_rows = []
        per_day_used: Dict[str, List[Dict[str, Any]]] = {}
        for iv in used:
            per_day_used.setdefault(iv["day"], []).append(iv)
        for dname in sorted(set(all_by_day) | set(per_day_used) | sample_days):
            ivs = per_day_used.get(dname, [])
            dsum = sum(iv[dkey] for iv in ivs)
            lsum = sum(iv["L"] for iv in ivs)
            if not gate_ok:
                e = estimate("insufficient_data", n_intervals=len(ivs), n_days=1 if ivs else 0)
            elif lsum < MIN_BIN_USD or sum(1 for iv in ivs if iv[dkey] > 0) < MIN_BIN_POSITIVE:
                e = estimate("n/a", n_intervals=len(ivs), n_days=1 if ivs else 0)
            elif len(ivs) < MIN_DAY_INTERVALS:
                e = estimate("insufficient_data", n_intervals=len(ivs), n_days=1)
            else:
                drng = random.Random(f"{int(opts['seed'])}:{dname}")
                pairs_d = [(iv[dkey], iv["L"]) for iv in ivs]
                vals = []
                for _ in range(int(opts["bootstrap"])):
                    pick = drng.choices(pairs_d, k=len(pairs_d))
                    vals.append(_ratio(sum(p[0] for p in pick), sum(p[1] for p in pick)))
                e = _from_reps(dsum / lsum, vals, len(ivs), 1, ratio=True)
            day_rows.append({"day": dname, "delta": dsum, "list_usd": lsum,
                             "list_usd_all": all_by_day.get(dname, 0.0), "n_intervals": len(ivs),
                             "rate": e})

        # ── Attribution (Q1) ──
        attr_status = "ok" if (n_days >= MIN_DAYS and n_positive >= MIN_POSITIVE) else "insufficient_data"
        total_delta = sum(y)
        total_L = sum(iv["L"] for iv in used)
        attr_groups: Dict[str, List[Dict[str, Any]]] = {}
        day_L = [0.0] * n_days
        day_D = [0.0] * n_days
        for iv, d in zip(used, days):
            day_L[d] += iv["L"]
            day_D[d] += iv[dkey]
        rep_tot = [(sum(c * v for c, v in zip(cn, day_L)), sum(c * v for c, v in zip(cn, day_D)))
                   for cn in reps] if attr_status == "ok" else []
        for g in _ATTR_GROUPS:
            per_key: Dict[str, List[float]] = {}
            nkey: Dict[str, Tuple[int, Set[int]]] = {}
            for iv, d in zip(used, days):
                for key, v in iv["groups"][g].items():
                    arr = per_key.setdefault(key, [0.0] * n_days)
                    arr[d] += v
                    if v > 0:
                        cnt, ds = nkey.get(key, (0, set()))
                        ds.add(d)
                        nkey[key] = (cnt + 1, ds)
            rows_g = []
            for key in sorted(per_key, key=lambda k2: (-sum(per_key[k2]), k2)):
                lsum = sum(per_key[key])
                share = lsum / total_L if total_L > 0 else 0.0
                cnt, ds = nkey.get(key, (0, set()))
                if attr_status != "ok":
                    e = estimate("insufficient_data", n_intervals=cnt, n_days=len(ds))
                elif lsum < MIN_BIN_USD:
                    e = estimate("n/a", n_intervals=cnt, n_days=len(ds))
                else:
                    arr = per_key[key]
                    vals = []
                    for cn, (lt, dt) in zip(reps, rep_tot):
                        lg = sum(c * v for c, v in zip(cn, arr))
                        vals.append(_ratio(lg, lt) * dt if lt > 0 else math.nan)
                    e = _from_reps(share * total_delta, vals, cnt, len(ds))
                rows_g.append({"key": key, "list_usd": lsum, "share": share, "delta": e})
            attr_groups[g] = rows_g
        # Is weight / rate = 1.0 (list price) inside every class's interval? Checked with
        # simultaneous 90 % intervals (Bonferroni over the k classes tested): k separate
        # 90 % intervals would call list prices inconsistent ~1 - 0.9^k of the time when
        # they are exactly right.
        class_rel = fits_json["by_class"]["columns"]
        tested, unknown, outside = [], [], []
        for c in FIT_CLASSES:
            e = class_rel.get(c, {}).get("relative_to_rate")
            if e is None or class_rel[c]["status"] == "no_data":
                continue
            (tested if e["status"] == "ok" else unknown).append(c)
        joint: Dict[str, List[Optional[float]]] = {}
        for c in tested:
            k = fc.index(c)
            ratios = (_ratio(r[k], rr) for r, rr in zip(fc.reps, rep_rates))  # type: ignore[index]
            vals = sorted(v for v in ratios if v == v)
            if not vals:
                unknown.append(c)
                continue
            q = CI_LOW / len(tested)
            lo_j, hi_j = _quantile(vals, q), _quantile(vals, 1.0 - q)
            joint[c] = [lo_j, None if math.isinf(hi_j) else hi_j]
            if not (lo_j <= 1.0 and (math.isinf(hi_j) or 1.0 <= hi_j)):
                outside.append(c)
        if outside:
            verdict = "no"
        elif unknown or fc.status != "ok" or not fc.cols:
            verdict = "unknown"
        else:
            verdict = "yes"
        consistent = {"status": verdict, "classes_outside": outside, "classes_unknown": unknown,
                      "method": f"simultaneous 90 % intervals of weight / rate (Bonferroni over"
                                f" {len(tested)} classes)", "intervals": joint}
        attribution = {"status": attr_status, "label": "estimated by list-price share",
                       "total_delta": total_delta if attr_status == "ok" else None,
                       "total_list_usd": total_L, "n_intervals": len(used), "n_days": n_days,
                       "groups": attr_groups, "list_price_consistent": consistent}

        return {"fits": fits_json, "class_weights": {"per_token": per_token, "wr15": wr15},
                "collinearity": collinearity, "tables": tables, "drain_days": day_rows,
                "attribution": attribution}

    # Every interval is the union of the two placements' intervals: m is only known within
    # [lo, hi], and the time and drain placements bracket where the step really happened.
    result = analyse("delta")
    if any(iv["delta_drain"] != iv["delta"] for iv in used):
        _widen(result, analyse("delta_drain"))
    _consistency(result)
    fits_json = result["fits"]
    per_token = result["class_weights"]["per_token"]
    wr15 = result["class_weights"]["wr15"]
    collinearity = result["collinearity"]
    tables = result["tables"]
    day_rows = result["drain_days"]
    attribution = result["attribution"]

    # ── Window to date and drain per window ──
    first_token = min((bk.t for bk in wtd_buckets), default=None)
    wtd: List[Dict[str, Any]] = []
    win_rows: List[Dict[str, Any]] = []
    for w in windows:
        if not (w.resets_at > since and w.start < until):
            continue
        latest = None
        for tb, st in zip(bounds_t, bstate):
            if w.resets_at in st and st[w.resets_at][0] == "anchored":
                latest = (tb, st[w.resets_at])
        in_w = [iv for iv in used if iv["window"] == w.resets_at]
        win_rows.append({"window_start": _iso(w.start), "resets_at": _iso(w.resets_at),
                         "latest_at": _iso(latest[0]) if latest else None,
                         "latest_m": latest[1][1] if latest else None,
                         "delta_used": sum(iv["delta"] for iv in in_w),
                         "list_usd_used": sum(iv["L"] for iv in in_w), "n_intervals": len(in_w)})
        row: Dict[str, Any] = {"window_start": _iso(w.start), "resets_at": _iso(w.resets_at),
                               "assumed_start": True}
        if latest is None:
            row.update(latest_at=None, m=None, m_lo=None, m_hi=None, delta=None, list_usd=None,
                       days=0, machines=[], tokens_from=_iso(first_token), tokens_partial=None,
                       rate=estimate("unanchored"), implied_limit_usd=estimate("unanchored"))
            wtd.append(row)
            continue
        t_end, (_s, m_end, lo_end, hi_end) = latest
        inside = [bk for bk in wtd_buckets if w.start <= bk.t < t_end]
        lsum = sum(bk.L for bk in inside)
        ndays = len({_day(x) for x in range(int(w.start), int(t_end), 86400)} | {_day(t_end - 1)})
        partial = first_token is None or first_token > w.start + 3600
        row.update(latest_at=_iso(t_end), m=m_end, m_lo=lo_end, m_hi=hi_end, delta=m_end,
                   list_usd=lsum, days=ndays, machines=sorted({bk.machine for bk in inside}),
                   tokens_from=_iso(first_token), tokens_partial=partial)
        if lsum < MIN_BIN_USD:
            row["rate"] = estimate("insufficient_data", n_intervals=1, n_days=ndays)
            row["implied_limit_usd"] = estimate("insufficient_data", n_intervals=1, n_days=ndays)
        else:
            lo_b = max(0.0, lo_end - QUANTUM) / lsum  # type: ignore[operator]
            hi_b = (hi_end + QUANTUM) / lsum  # type: ignore[operator]
            rate_e = estimate("ok", m_end / lsum, (lo_b, hi_b), 1, ndays)  # type: ignore[operator]
            rate_e["bounds"] = rate_e.pop("ci90")
            row["rate"] = rate_e
            if lo_b > 0:
                lim = estimate("ok", _ratio(100.0, rate_e["est"]), (100.0 / hi_b, 100.0 / lo_b), 1, ndays)
                lim["bounds"] = lim.pop("ci90")
            else:
                lim = estimate("unbounded", n_intervals=1, n_days=ndays)
            row["implied_limit_usd"] = lim
        wtd.append(row)

    # ── Coverage (architecture 6.6) ──
    notes = []
    if not mirror_info["exists"]:
        notes.append("no mirror yet: run `claude-limits pull` (or the report without --offline)")
    if account is None:
        notes.append("the mirror holds no samples and no buckets in this range")
    elif n_meter == 0:
        notes.append(f"no {meter} meter samples for this account in this range: the meter is not "
                     "observed yet, so no rate, weight, attribution or table can be estimated")
    elif not used:
        notes.append("no interval is anchored at both ends yet: nothing can be estimated")
    if len(names) > 1:
        notes.append(f"{len(names)} accounts seen; this report covers {account} only (--account)")
    if other_tokens:
        notes.append(f"{other_tokens} cache-write tokens had no TTL breakdown; priced as 5-minute writes")
    coverage = {
        "mirror": mirror_info,
        "accounts": accounts,
        "multiple_accounts": len(names) > 1,
        "machines": [dict(r, first_bucket=_iso(r["first_bucket"]), last_bucket=_iso(r["last_bucket"]),
                          first_sample=_iso(r["first_sample"]), last_sample=_iso(r["last_sample"]))
                     for _n, r in sorted(machines.items())],
        "meter_samples": {"total": n_meter, "fresh": n_meter_fresh, "windows": len(windows)},
        "boundaries": {"total": len(bounds_t), "anchored": anchored_bounds,
                       "share": (anchored_bounds / len(bounds_t)) if bounds_t else 0.0},
        "intervals": {"total": n_grid, "used": len(used), "positive": n_positive, "days": n_days,
                      "dropped": dropped},
        "inversions": {"samples": inv_samples, "unusable_fresh": unusable,
                       "intervals": dropped["inversion"]},
        "list_usd": {"total": sum(usd_model.values()), "by_model": dict(sorted(usd_model.items())),
                     "by_variant": dict(sorted(usd_variant.items())), "by_class": usd_class},
        "excluded_models": [excluded[k2] for k2 in sorted(excluded)],
        "cache_write_other": {"tokens": other_tokens, "list_usd": other_usd,
                              "flagged": other_tokens > 0},
        "web_searches": web_total,
        "meter_blind_days": sorted(token_days - sample_days),
        "uninstrumented_days": sorted(sample_days - token_days),
        "notes": notes,
    }

    data = {
        "schema": SCHEMA,
        "kind": "claude-limits-report",
        "options": {"since": _iso(since), "until": _iso(until), "account": account, "meter": meter,
                    "interval_minutes": int(opts["interval"]), "tz": opts["tz"],
                    "bootstrap": int(opts["bootstrap"]), "seed": int(opts["seed"])},
        "pricing": {"source": lib.PRICING["source"], "retrieved_at": lib.PRICING["retrieved_at"]},
        "method": {
            "m": "linear interpolation in time between the bracketing samples (architecture 6.2)",
            "interval": "90 % day-block bootstrap, widened to the union with the same bootstrap under"
                        " the drain placement of m (m placed along rate x list-$ + alpha x time"
                        " between the same samples): m is only known within [lo, hi]",
            "drain_placement_passes": DRAIN_PASSES,
        },
        "thresholds": {"min_days": MIN_DAYS, "min_positive_intervals": MIN_POSITIVE,
                       "min_bin_usd": MIN_BIN_USD, "collinear_r": COLLINEAR_R,
                       "anchor_gap": ANCHOR_GAP, "inversion_delta": INVERSION_DELTA,
                       "min_day_intervals": MIN_DAY_INTERVALS, "lag_seconds": LAG,
                       "inversion_tolerance": INVERSION_TOLERANCE},
        "coverage": coverage,
        "window_to_date": wtd,
        "fits": fits_json,
        "class_weights": {"per_token": per_token, "wr15": wr15},
        "collinearity": collinearity,
        "drain": {"days": day_rows, "windows": win_rows},
        "attribution": attribution,
        "tables": tables,
        "footer": {"measured": list(MEASURED), "estimated": list(ESTIMATED),
                   "depends_on": list(DEPENDS_ON)},
    }

    table = []
    for iv in intervals:
        row2: Dict[str, Any] = {
            "a": _iso(iv["a"]), "b": _iso(iv["b"]), "window": _iso(iv["window"]),
            "used": int(iv["used"]), "reason": iv["reason"], "m_a": iv["m_a"], "m_b": iv["m_b"],
            "delta": iv["delta"], "hours": iv["hours"], "day": iv["day"], "hour": iv["hour"],
            "weekday": WEEKDAYS[iv["weekday"]],
            "peak": "" if iv["peak"] is None else int(iv["peak"]), "list_usd": iv["L"],
        }
        for i, c in enumerate(FIT_CLASSES):
            row2[f"usd_{c}"] = iv["cls"][i]
        for g in ("kind", "model", "machine", "variant"):
            for key, v in sorted(iv["groups"][g].items()):
                row2[f"usd_{g}:{key}"] = v
        table.append(row2)
    return Report(data, table)


# ── Output ────────────────────────────────────────────────────────────────────


def _clean(obj: Any) -> Any:
    """JSON-safe copy: floats to 6 significant digits, inf/NaN to null."""
    if isinstance(obj, float):
        if obj != obj or math.isinf(obj):
            return None
        return float(f"{obj:.6g}")
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def render_json(report: Report) -> str:
    return json.dumps(_clean(report.data), indent=2, allow_nan=False, ensure_ascii=True)


def write_csv(report: Report, path: str) -> int:
    """Write the interval table; returns the number of rows."""
    cols: List[str] = []
    seen: Set[str] = set()
    for row in report.intervals:
        for k in row:
            if k not in seen:
                seen.add(k)
                cols.append(k)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, restval="")
        w.writeheader()
        for row in report.intervals:
            w.writerow({k: ("" if v is None else (f"{v:.6g}" if isinstance(v, float) else v))
                        for k, v in row.items()})
    return len(report.intervals)


def _g(x: Optional[float], sig: int = 3) -> str:
    if x is None:
        return "inf"
    if x == 0:
        return "0"
    mag = math.floor(math.log10(abs(x)))
    decimals = max(0, sig - 1 - mag)
    return f"{x:.{decimals}f}"


_STATUS_TEXT = {
    "insufficient_data": "insufficient data",
    "not_separable": "not separable",
    "not_identified": "not identified (the replicates do not bound it)",
    "n/a": "n/a",
    "unbounded": "not determined (interval unbounded",
    "no_data": "no data",
    "unavailable": "unavailable",
    "unanchored": "no anchored boundary yet",
}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _fmt(e: Dict[str, Any], unit: str = "", sig: int = 3, money: bool = False) -> str:
    """One estimate: ``value [low, high] (n = intervals / days)`` or its status in words."""
    n = f"n = {_plural(e.get('n_intervals', 0), 'interval')} / {_plural(e.get('n_days', 0), 'day')}"
    st = e.get("status")
    if st != "ok":
        txt = _STATUS_TEXT.get(st, st)
        if st == "not_separable" and e.get("collinear_with"):
            txt += f" (collinear with {', '.join(e['collinear_with'])})"
        if st == "unbounded":
            return f"{txt}; {n})"
        if st == "n/a" and e.get("n_intervals"):
            return f"{txt} ({n})"
        if st == "insufficient_data":
            return f"{txt} ({n})"
        return f"{txt} ({n})" if st in ("not_separable", "not_identified") else txt
    interval = e.get("ci90") or e.get("bounds")
    kind = "" if "ci90" in e and e.get("ci90") is not None else " meter bounds"
    pre = "$" if money else ""
    lo = _g(interval[0], sig)
    hi = _g(interval[1], sig) if interval[1] is not None else "inf"
    return f"{pre}{_g(e['est'], sig)}{unit} [{pre}{lo}, {pre}{hi}{kind}] ({n})"


def render_text(report: Report) -> str:
    """The operator's text (task 55-04 order)."""
    d = report.data
    o = d["options"]
    cov = d["coverage"]
    meter_name = METER_NAME[o["meter"]]
    out: List[str] = []
    add = out.append
    add(f"claude-limits report: {o['meter']} meter ({meter_name} limit), account {o['account'] or '-'}")
    add(f"range {o['since']} .. {o['until']}; {o['interval_minutes']}-min intervals; tz {o['tz']};"
        f" {o['bootstrap']} bootstrap replicates, seed {o['seed']}")
    add(f"list prices retrieved {d['pricing']['retrieved_at']} ({d['pricing']['source']})")
    add("Every estimate: value [90 % interval] (n = used intervals / UTC days). Below 3 days or 24"
        " intervals with delta > 0 it reads \"insufficient data\".")
    add("Intervals: day-block bootstrap, widened to cover where within each 0.1 step the meter"
        " moved (two placements of m).")

    # 1. Coverage
    add("")
    add("COVERAGE")
    mi = cov["mirror"]
    if mi["exists"]:
        pull = (f"last pull {mi['last_pull_at']} ({mi['last_pull_result']})" if mi["last_pull_at"]
                else "never pulled")
        add(f"  mirror            {mi['path']}; {pull}")
    else:
        add(f"  mirror            {mi['path']} does not exist (no data)")
    if cov["accounts"]:
        accs = ", ".join(f"{a['account']}{' (chosen)' if a['chosen'] and len(cov['accounts']) > 1 else ''}"
                         f" {a['samples']} samples / {a['buckets']} buckets" for a in cov["accounts"])
        flag = "  [more than one account]" if cov["multiple_accounts"] else ""
        add(f"  accounts          {accs}{flag}")
    else:
        add("  accounts          none: no samples and no buckets in this range")
    if cov["machines"]:
        add("  machines          buckets (first .. last, count)"
            "            samples (first .. last, count, fresh)")
        for m in cov["machines"]:
            bt = (f"{_short(lib._parse_ts(m['first_bucket']))} .. {_short(lib._parse_ts(m['last_bucket']))}"
                  f" ({m['buckets']})" if m["buckets"] else "none")
            st = (f"{_short(lib._parse_ts(m['first_sample']))} .. {_short(lib._parse_ts(m['last_sample']))}"
                  f" ({m['samples']}, {m['fresh_samples']} fresh)" if m["samples"] else "none")
            add(f"    {m['machine']:<15} {bt:<42} {st}")
    ms = cov["meter_samples"]
    if ms["total"]:
        add(f"  meter samples     {ms['total']} ({ms['fresh']} fresh) in {ms['windows']} windows")
    else:
        add(f"  meter samples     NONE for {o['meter']}: the meter has not been observed in this range")
    bd = cov["boundaries"]
    add(f"  boundaries        {bd['anchored']} of {bd['total']} anchored ({100 * bd['share']:.1f} %)")
    iv = cov["intervals"]
    dr = iv["dropped"]
    add(f"  intervals         {iv['used']} used of {iv['total']} ({iv['positive']} with delta > 0, on"
        f" {iv['days']} days); dropped: {dr['unanchored']} unanchored, {dr['no_window']} outside any"
        f" observed window, {dr['cross_window']} across a reset, {dr['inversion']} inversion")
    inv = cov["inversions"]
    add(f"  inversions        {inv['samples']} samples below an earlier value;"
        f" {inv['unusable_fresh']} fresh samples more than 0.1 below the meter, left out of hi;"
        f" {inv['intervals']} intervals dropped")
    lu = cov["list_usd"]
    if lu["by_model"]:
        parts = ", ".join(f"{k} ${v:,.2f}" for k, v in lu["by_model"].items())
        add(f"  list cost         ${lu['total']:,.2f} ({parts})")
        add("  variants          " + ", ".join(f"{k} ${v:,.2f}" for k, v in lu["by_variant"].items()))
    else:
        add("  list cost         $0.00 (no priced tokens)")
    if cov["excluded_models"]:
        add("  excluded models   (no list price; not in any fit)")
        for ex in cov["excluded_models"]:
            toks = ", ".join(f"{k} {v:,}" for k, v in ex["tokens"].items() if v)
            add(f"    {ex['model']}: {ex['messages']:,} messages; {toks or 'no tokens'}")
    else:
        add("  excluded models   none")
    cwo = cov["cache_write_other"]
    add(f"  cache_write_other {cwo['tokens']:,} tokens" + (
        f" (${cwo['list_usd']:,.2f}) FLAGGED: no TTL breakdown, priced as 5-minute writes"
        if cwo["flagged"] else ""))
    if cov["web_searches"]:
        add(f"  web searches      {cov['web_searches']:,} ($0.01 each, no -us multiplier)")
    blind = cov["meter_blind_days"]
    add(f"  meter blind       {len(blind)} days with tokens but no samples"
        + (f": {', '.join(blind)}" if blind else ""))
    unin = cov["uninstrumented_days"]
    add(f"  uninstrumented    {len(unin)} days with samples but no tokens"
        + (f": {', '.join(unin)}" if unin else ""))
    for note in cov["notes"]:
        add(f"  NOTE: {note}")

    # 2. Window to date
    add("")
    add("WINDOW TO DATE (from the window start, assumed 0, to the latest anchored boundary; biased"
        " upward while a draining machine is not reporting)")
    if not d["window_to_date"]:
        add("  no meter window observed in this range")
    for w in d["window_to_date"]:
        head = f"  window {w['window_start']} .. {w['resets_at']}:"
        if w["latest_at"] is None:
            add(f"{head} no anchored boundary yet")
            continue
        source = ", ".join(w["machines"]) or "no machine"
        add(f"{head} m {w['m']:.2f} at {w['latest_at']} (lo {w['m_lo']:.1f}, hi {w['m_hi']:.1f});"
            f" list ${w['list_usd']:,.2f} on {w['days']} days from {source}")
        add(f"    rate %/list-$     {_fmt(w['rate'], sig=3)}")
        add(f"    implied limit     {_fmt(w['implied_limit_usd'], sig=4, money=True)}")
        if w["tokens_partial"]:
            add(f"    NOTE: tokens are recorded only from {w['tokens_from']}, after the window start; if"
                " earlier usage went unrecorded, this rate is biased upward")

    # 3. Pooled rate
    add("")
    f = d["fits"]["pooled"]
    add(f"POOLED RATE (delta ~ rate x list-$ + alpha x hours; {f['n_intervals']} used intervals,"
        f" {f['n_positive']} with delta > 0, {f['n_days']} days)")
    add(f"  rate              {_fmt(f['rate'], ' %/list-$')}")
    add(f"  implied {meter_name} limit  {_fmt(f['implied_limit_usd'], ' list', sig=4, money=True)}")
    add(f"  alpha             {_fmt(f['alpha'], ' %/h unattributed drain')}")

    # 4. Drain
    add("")
    add("DRAIN (delta and list-$ over used intervals; rate interval: bootstrap of the day's intervals)")
    if d["drain"]["days"]:
        add(f"  {'UTC day':<12} {'delta %':>8} {'list-$':>10} {'all list-$':>11} {'n':>4}  rate %/list-$")
        for r in d["drain"]["days"]:
            add(f"  {r['day']:<12} {r['delta']:>8.2f} {r['list_usd']:>10.2f} {r['list_usd_all']:>11.2f}"
                f" {r['n_intervals']:>4}  {_fmt(r['rate'])}")
    else:
        add("  no days with tokens or samples")
    for w in d["drain"]["windows"]:
        latest = (f"latest m {w['latest_m']:.2f} at {w['latest_at']}" if w["latest_at"]
                  else "no anchored boundary")
        add(f"  window {w['window_start']} .. {w['resets_at']}: {latest}; delta over"
            f" {w['n_intervals']} used intervals {w['delta_used']:.2f} (list ${w['list_usd_used']:,.2f})")

    # 5. Attribution
    add("")
    at = d["attribution"]
    add(f"ATTRIBUTION ({at['label']}: list-$ share x total delta over the used intervals)")
    if at["status"] != "ok":
        add(f"  insufficient data (n = {at['n_intervals']} intervals / {at['n_days']} days)")
    else:
        add(f"  total delta {at['total_delta']:.2f} % over ${at['total_list_usd']:,.2f} list")
        for g in _ATTR_GROUPS:
            for r in at["groups"][g]:
                add(f"  {g:<11} {r['key'][:28]:<28} {100 * r['share']:6.1f} %  {_fmt(r['delta'], ' %')}")
    lc = at["list_price_consistent"]
    if lc["status"] == "yes":
        add("  list-price shares are consistent with the data: every class's weight / rate contains 1.0"
            " (simultaneous 90 % intervals)")
    elif lc["status"] == "no":
        add(f"  list-price shares are NOT consistent with the data: {', '.join(lc['classes_outside'])}"
            " weigh differently from list price (see class weights)")
    else:
        add("  whether list-price shares are consistent cannot be checked yet (class fit: "
            + (", ".join(lc["classes_unknown"]) or "insufficient data") + ")")

    # 6. Class weights + WR-15
    add("")
    f = d["fits"]["by_class"]
    add(f"CLASS WEIGHTS (Q2; delta ~ sum_c beta_c x list-$_c + alpha x hours; {f['n_intervals']}"
        f" intervals, {f['n_days']} days)")
    add(f"  {'class':<16} {'beta_c %/list-$':<48} beta_c / rate (list = 1.0)")
    for c, e in f["columns"].items():
        rel = e.get("relative_to_rate")
        add(f"  {c:<16} {_fmt(e):<48} {_fmt(rel) if rel else ''}")
    add(f"  alpha            {_fmt(f['alpha'], ' %/h')}")
    add("  meter weight of one token relative to an input token of the same model (list value in brackets):")
    if not d["class_weights"]["per_token"]:
        add("    no priced model in the used intervals")
    for grp in d["class_weights"]["per_token"]:
        add(f"    {', '.join(grp['models'])}:")
        for c, e in grp["weights"].items():
            if c == "input":
                continue
            add(f"      {c:<16} {_fmt(e)}  (list {_g(e['list_value'])})")
    add(f"  WR-15: meter cost of one 1 h write token / one 5 m write token = "
        f"{_fmt(d['class_weights']['wr15'])}  (list {_g(LIST_WR15)})")
    col = d["collinearity"]
    if col["columns"] and col["matrix"]:
        add("  correlation of the class columns over the used intervals (Pearson r):")
        short = [c.replace("cache_write_", "w").replace("cache_read", "read")[:7] for c in col["columns"]]
        add("    " + " " * 16 + "".join(f"{s:>8}" for s in short))
        for c, rowm in zip(col["columns"], col["matrix"]):
            add(f"    {c:<16}" + "".join(f"{('n/a' if r is None else f'{r:+.2f}'):>8}" for r in rowm))
    if col["warning"]:
        add(f"  WARNING: {col['warning']}")

    # 7. Model and machine fits
    add("")
    add("MODEL AND MACHINE FITS (beta %/list-$; beta / pooled rate)")
    for name, label in (("by_model", "model"), ("by_machine", "machine")):
        f = d["fits"][name]
        if not f["columns"]:
            add(f"  {label}: insufficient data (n = {f['n_intervals']} intervals / {f['n_days']} days)")
            continue
        for c, e in f["columns"].items():
            rel = e.get("relative_to_rate")
            add(f"  {label:<8} {c[:24]:<24} {_fmt(e):<48} {_fmt(rel) if rel else ''}")
        add(f"  {label:<8} {'alpha':<24} {_fmt(f['alpha'], ' %/h')}")
        for a_, b_, r_ in f["collinear_pairs"]:
            add(f"  WARNING: {label}s {a_} and {b_} cannot be separated (r={r_:+.2f})")

    # 8. Hour of day, weekday, peak
    add("")
    tb = d["tables"]
    add(f"HOUR OF DAY ({tb['tz']}; rate = sum delta / sum list-$, %/list-$; n/a under $1)")
    for r in tb["hour_of_day"]:
        if r["rate"]["status"] == "n/a" and not r["rate"]["n_intervals"]:
            continue
        add(f"  {r['bin']}  delta {r['delta']:7.2f}  list ${r['list_usd']:9.2f}  {_fmt(r['rate'])}")
    if all(r["rate"]["status"] == "n/a" and not r["rate"]["n_intervals"] for r in tb["hour_of_day"]):
        add("  insufficient data (n = 0 intervals / 0 days)")
    add(f"WEEKDAY ({tb['tz']})")
    for r in tb["weekday"]:
        if r["rate"]["status"] == "n/a" and not r["rate"]["n_intervals"]:
            continue
        add(f"  {r['bin']}  delta {r['delta']:7.2f}  list ${r['list_usd']:9.2f}  {_fmt(r['rate'])}")
    if all(r["rate"]["status"] == "n/a" and not r["rate"]["n_intervals"] for r in tb["weekday"]):
        add("  insufficient data (n = 0 intervals / 0 days)")
    pk = d["fits"]["peak"]
    add(f"PEAK (Q3; {pk['definition']})")
    add(f"  peak / off-peak   {_fmt(pk['ratio'])}")
    if pk["columns"]:
        add(f"  off-peak beta     {_fmt(pk['columns'].get('off_peak', estimate('no_data')))}")
        add(f"  peak beta         {_fmt(pk['columns'].get('peak', estimate('no_data')))}")

    # 9. Footer
    add("")
    add("MEASURED vs ESTIMATED (architecture 7)")
    add("  measured:  " + "; ".join(d["footer"]["measured"]))
    add("  estimated: " + "; ".join(d["footer"]["estimated"]))
    add("  every estimate depends on: " + "; ".join(
        f"{i + 1}. {s}" for i, s in enumerate(d["footer"]["depends_on"])))
    return "\n".join(line.rstrip() for line in out) + "\n"
