#!/usr/bin/env python3
"""Unit tests for epic 55-04: ``limits_report`` and ``claude-limits report``.

The heart of this module is a **ground-truth generator** (``generate``): it
builds a synthetic mirror whose meter is driven by known weights, so every fit
can be checked against the truth. Each recovery test checks that the 90 %
interval contains the true value (state.md invariant 1), never a bare point.

The generator emits what the real pieces emit:

- **Buckets** (architecture 2.2/4.2): 5-minute buckets over ``days`` days on up
  to three machines (``m1`` active 07-19 UTC, ``m2`` 12-24, ``m3`` sporadic
  around the clock). A run of active hours starts and stops at a random bucket,
  and a machine resuming after an idle bucket starts at a random moment in it,
  so activity edges are not aligned to the report's grid (aligned edges put
  every resumption inside LAG of a boundary, which real activity rarely does).
  Each active bucket carries an Opus main-session row
  (1 h / 5 m writes split by a per-machine-day share) and a Sonnet sub-agent row
  (5 m writes). Class amounts get independent log-normal factors per
  machine-hour, and the 1 h share varies by day, so the class columns are not
  collinear. ``mix="collinear"`` locks 1 h writes to main and 5 m writes to
  sub-agents at a fixed ratio (brd F6 at its worst).
- **The true meter**: ``rate x sum_c weight_c x list-$_c`` per bucket (times
  ``peak_mult`` in weekday 05:00-11:00 America/Los_Angeles), plus a hidden
  machine's ``alpha`` %/h around the clock; spread evenly within each bucket,
  reset to 0 at each weekly ``resets_at``; displayed as the CLI does
  (``round(x*10)/10``).
- **Samples** (architecture 2.1): one session per machine refreshes every 30 s
  while its machine is active; it reports the value of a response up to 20 s
  old, so each sample is ``fresh``; the machine gate drops a repeat of the same
  values within 300 s. With ``call_gap`` the session's API calls are modelled
  instead (architecture 6.2 rev 2): a fresh value is 0-45 s behind the true
  crossing, and machines disagree by 0.1 now and then. So samples land at every 0.1 step plus 5-minute
  heartbeats. An idle session sometimes picks up a new value without an API
  call (a probe): a non-fresh, changed sample. ``resets_at`` jitters by up to
  30 s.

The rest pins the boundaries of architecture 6.2/6.3 on hand-built samples,
pricing (6.1), degenerate data, the output contract (text order, the JSON keys,
no estimate without its interval and n), the CLI, determinism and performance.
Every mirror is synthetic and lives in a temp dir; no network, no real HOME.
"""

import calendar
import datetime
import json
import math
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parent.parent
_HOOKS = _REPO / ".claude" / "hooks"
_CLI = _REPO / ".claude" / "bin" / "claude-limits"
sys.path.insert(0, str(_HOOKS))

_ISOLATED = Path(tempfile.mkdtemp(prefix="limits-report-test-"))
os.environ.setdefault("CLAUDE_LIMITS_STATE_DIR", str(_ISOLATED / "state-default"))

import limits_lib as ll  # noqa: E402
import limits_report as lr  # noqa: E402


def tearDownModule():
    shutil.rmtree(_ISOLATED, ignore_errors=True)


ACCOUNT = "0123456789ab"
OTHER_ACCOUNT = "ba9876543210"
DAY = 86400
HOUR = 3600
T0 = calendar.timegm((2026, 10, 5, 0, 0, 0))     # a Monday, 00:00 UTC; a weekly window starts here
RATE = 0.05                                      # % of the weekly limit per list-$ (weight 1.0)
CLASSES = lr.CLASSES
LIST_MULT = {"input": 1.0, "output": 5.0, "cache_read": 0.05, "cache_write_5m": 1.25,
             "cache_write_1h": 2.0}
PROFILES = {"m1": (7, 19, 0.75), "m2": (12, 24, 0.65), "m3": (0, 24, 0.2)}
try:
    from zoneinfo import ZoneInfo
    LA = ZoneInfo("America/Los_Angeles")
except Exception:  # pragma: no cover - no tz database
    LA = None


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def is_peak(t):
    la = datetime.datetime.fromtimestamp(t, LA)
    return la.weekday() < 5 and 5 <= la.hour < 11


# ── The ground-truth generator ────────────────────────────────────────────────


def generate(seed, days=21, machines=("m1", "m2", "m3"), rate=RATE, weights=None, peak_mult=1.0,
             alpha=0.0, mix="independent", t0=T0, account=ACCOUNT, call_gap=None):
    """``(samples, buckets, truth)``: export-shaped rows for ``ll.mirror_upsert`` and the truth.

    ``call_gap=None``: each refresh reports the meter as of up to 20 s earlier.
    ``call_gap=G``: the realistic multi-machine model (architecture 6.2 rev 2).
    Each active session makes API calls U(1, G) s apart, and each call takes
    U(0, 15) s. A refresh is fresh only if a call completed since the previous
    one, and it reports the meter as of that call's start. So a fresh value is
    0-45 s behind the true crossing, and machines routinely disagree by 0.1.
    """
    rng = random.Random(seed)
    w = dict.fromkeys(CLASSES, 1.0)
    w.update(weights or {})
    nb = days * 288
    drain = [0.0] * nb
    parts = [[] for _ in range(nb)]     # per bucket: [meter amount, start offset s] per machine
    start_off = {}                      # (machine, bucket) -> when the machine's activity starts
    active = [set() for _ in range(nb)]
    buckets = []
    price = {m: [ll.price(m, "standard", c) for c in CLASSES]
             for m in ("claude-opus-5-5", "claude-sonnet-5-5")}
    # Which machine-hours are active; a run of active hours starts and stops at a random
    # bucket, so activity edges are not aligned to the report's interval grid.
    on = {m: [False] * (days * 24) for m in machines}
    for h in range(days * 24):
        for m in machines:
            first, last, p = PROFILES[m]
            on[m][h] = first <= h % 24 < last and rng.random() <= p
    for day in range(days):
        share_1h = {m: rng.uniform(0.05, 0.95) for m in machines}
        for hour in range(24):
            for m in machines:
                h = day * 24 + hour
                if not on[m][h]:
                    continue
                q_first = 0 if h > 0 and on[m][h - 1] else rng.randint(0, 11)
                q_last = 11 if h + 1 < days * 24 and on[m][h + 1] else rng.randint(q_first, 11)
                inten = rng.uniform(0.4, 1.6)
                f = {k: math.exp(rng.gauss(0, 0.5)) for k in ("in", "out", "cr", "w", "w2")}
                s = min(0.98, max(0.02, share_1h[m] + rng.uniform(-0.15, 0.15)))
                for q in range(q_first, q_last + 1):
                    if rng.random() > 0.85:
                        continue
                    j = day * 288 + hour * 12 + q
                    t = t0 + j * 300
                    u = rng.uniform(0.7, 1.3) * inten
                    # A machine resuming after an idle bucket starts at a random moment in it:
                    # real activity is not aligned to the interval grid.
                    off = 0.0 if j > 0 and m in active[j - 1] else rng.uniform(0, 270)
                    start_off[(m, j)] = off
                    amount = 0.0
                    W = 30000 * f["w"] * u
                    if mix == "collinear":
                        main_w5, main_w1, sub_w5 = 0.0, W, 1.5 * W
                    else:
                        main_w5, main_w1, sub_w5 = W * (1 - s), W * s, 40000 * f["w2"] * u
                    rows = [("claude-opus-5-5", "main",
                             (15000 * f["in"] * u, 8000 * f["out"] * u, 600000 * f["cr"] * u,
                              main_w5, main_w1)),
                            ("claude-sonnet-5-5", "subagent",
                             (10000 * f["in"] * u, 6000 * f["out"] * u, 400000 * f["cr"] * u,
                              sub_w5, 0.0))]
                    for model, kind, toks in rows:
                        toks = [int(round(x)) for x in toks]
                        amount += rate * sum(w[c] * toks[i] * price[model][i] / 1e6
                                             for i, c in enumerate(CLASSES))
                        buckets.append({
                            "installation_id": machines.index(m) + 1, "installation_label": m,
                            "machine": m, "account": account, "bucket_start": iso(t), "model": model,
                            "kind": kind, "variant": "standard", "project": "proj", "entrypoint": "cli",
                            "messages": 10, "input": toks[0], "output": toks[1], "cache_read": toks[2],
                            "cache_write_5m": toks[3], "cache_write_1h": toks[4], "cache_write_other": 0,
                            "web_searches": 0, "updated_at": iso(t), "seq": len(buckets) + 1})
                    parts[j].append([amount, off])
                    active[j].add(m)
    wlen = 7 * DAY
    mstart = [0.0] * nb
    level = peak = 0.0
    hidden = alpha * 300 / HOUR
    for j in range(nb):
        t = t0 + j * 300
        if (t - t0) % wlen == 0:
            level = 0.0
        mstart[j] = level
        factor = peak_mult if peak_mult != 1.0 and is_peak(t) else 1.0
        for part in parts[j]:
            part[0] *= factor
        drain[j] = sum(part[0] for part in parts[j]) + hidden
        level += drain[j]
        peak = max(peak, level)
    assert peak < 99.0, f"generator design error: the meter reaches {peak:.1f} %"

    def meter(t):
        j = min(nb - 1, max(0, int((t - t0) // 300)))
        x = t - (t0 + j * 300)
        v = mstart[j] + hidden * min(1.0, max(0.0, x / 300.0))
        for amount, off in parts[j]:                  # each machine's drain, even from its start
            v += amount * min(1.0, max(0.0, (x - off) / (300.0 - off)))
        return v

    def shown(t):
        return min(100.0, math.floor(meter(t) * 10 + 0.5) / 10)

    def resets(t):
        return t0 + ((t - t0) // wlen + 1) * wlen

    samples = []

    def emit(m, t, value, reset, fresh):
        n = len(samples) + 1
        samples.append({
            "installation_id": machines.index(m) + 1, "installation_label": m,
            "sample_id": f"{n:024x}", "machine": m, "account": account, "observed_at": iso(int(t)),
            "session_key": f"{machines.index(m) + 1:012x}", "fresh": fresh, "changed": True,
            "five_hour_pct": None, "five_hour_resets_at": None, "seven_day_pct": value,
            "seven_day_resets_at": int(reset) + rng.randint(-30, 30), "cc_version": "2.1.335",
            "received_at": iso(int(t)), "seq": n})

    for m in machines:
        gate, gate_at, session = None, -1e18, None
        phase = rng.uniform(0, 30)
        next_call = None
        for j in range(nb):
            tj = t0 + j * 300
            if m in active[j]:
                begin = tj + start_off[(m, j)]
                if call_gap and (next_call is None or next_call < tj - 300):
                    next_call = begin + rng.uniform(0, call_gap)
                for k in range(10):
                    t = tj + phase + 30 * k
                    if t < begin:
                        continue                             # not started yet in this bucket
                    if call_gap:
                        seen = None
                        while next_call <= t:                # calls completed since the last refresh
                            seen = next_call - rng.uniform(0, 15)   # the meter at that call's start
                            next_call += rng.uniform(1, call_gap)
                        if seen is None:
                            continue                         # not fresh, values unchanged: nothing
                    else:
                        seen = t - rng.uniform(0, 20)       # the response the value came from
                    values = (shown(seen), resets(seen))
                    if session is None:
                        session = values                     # first sight: baseline only
                        continue
                    session = values
                    if gate == values and t - gate_at < 300:  # the machine gate
                        continue
                    emit(m, t, values[0], values[1], True)
                    gate, gate_at = values, t
            elif session is not None and rng.random() < 0.01:
                t = tj + rng.uniform(0, 300)
                seen = t - rng.uniform(0, 60)
                values = (shown(seen), resets(seen))
                if values == session:
                    continue
                session = values
                if gate == values and t - gate_at < 300:
                    continue
                emit(m, t, values[0], values[1], False)     # a probe: changed, not fresh
                gate, gate_at = values, t
    truth = {"rate": rate, "weights": w, "peak_mult": peak_mult, "alpha": alpha,
             "end": t0 + nb * 300, "max_meter": peak}
    return samples, buckets, truth


def write_mirror(path, samples=(), buckets=(), meta=None):
    conn = ll.open_mirror(str(path))
    try:
        ll.mirror_upsert(conn, list(samples), list(buckets))
        for k, v in (meta or {}).items():
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, json.dumps(v)))
        conn.commit()
    finally:
        conn.close()


def build(path, since, until, **kw):
    kw.setdefault("bootstrap", 300)
    opts = lr.make_options(since=iso(since), until=iso(until), now=until, **kw)
    return lr.build_report(opts, str(path))


def contains(e, truth):
    """The estimate is ``ok`` and its 90 % interval contains ``truth``."""
    if e["status"] != "ok":
        return False
    lo, hi = e["ci90"]
    return lo <= truth and (hi is None or truth <= hi)


def estimates(obj, path="$"):
    """Every estimate object in a JSON tree, with its path."""
    if isinstance(obj, dict):
        if "status" in obj and "n_intervals" in obj and ("ci90" in obj or "bounds" in obj):
            yield path, obj
        for k, v in obj.items():
            yield from estimates(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from estimates(v, f"{path}[{i}]")


# Hand-built rows ──────────────────────────────────────────────────────────────

_SEQ = [0]


def S(t, value, fresh=True, resets=None, machine="h1", account=ACCOUNT, meter="seven_day"):
    _SEQ[0] += 1
    n = _SEQ[0]
    row = {"installation_id": 1, "installation_label": machine, "sample_id": f"{n:024x}",
           "machine": machine, "account": account, "observed_at": iso(t), "session_key": "a1b2c3d4e5f6",
           "fresh": fresh, "changed": True, "five_hour_pct": None, "five_hour_resets_at": None,
           "seven_day_pct": None, "seven_day_resets_at": None, "cc_version": "2.1.335",
           "received_at": iso(t), "seq": n}
    row[f"{meter}_pct"] = value
    row[f"{meter}_resets_at"] = resets
    return row


def B(t, machine="h1", account=ACCOUNT, model="claude-opus-5-5", kind="main", variant="standard",
      project="proj", entrypoint="cli", **counts):
    _SEQ[0] += 1
    row = {"installation_id": 1, "installation_label": machine, "machine": machine, "account": account,
           "bucket_start": iso(t), "model": model, "kind": kind, "variant": variant,
           "project": project, "entrypoint": entrypoint, "updated_at": iso(t), "seq": _SEQ[0]}
    for c in ll.COUNT_COLS:
        row[c] = int(counts.get(c, 0))
    row["messages"] = int(counts.get("messages", 1))
    return row


class ReportCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="case-", dir=str(_ISOLATED)))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.mirror = self.state / "mirror.sqlite"
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = {
            "CLAUDE_LIMITS_STATE_DIR": str(self.state),
            "CLAUDE_LIMITS_PROJECTS_DIR": str(self.tmp / "projects"),
            "CLAUDE_LIMITS_CLAUDE_JSON": str(self.tmp / "no-claude.json"),
            "CLAUDE_LIMITS_RELAY_CONFIG": str(self.tmp / "no-relay.toml"),
            "CLAUDE_LIMITS_MACHINE": "testbox",
            "CLAUDE_LIMITS_CLI": str(self.tmp / "no-such-cli"),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "ccfg"),
        }
        envpatch = patch.dict(os.environ, env)
        envpatch.start()
        self.addCleanup(envpatch.stop)

    def run_cli(self, *args, timeout=120):
        env = dict(os.environ)
        env["HOME"] = str(self.home)
        return subprocess.run([sys.executable, str(_CLI), "report", *args], env=env,
                              capture_output=True, text=True, timeout=timeout)


class ScenarioCase(unittest.TestCase):
    """One generated mirror and report per class (built once)."""

    params: dict = {}
    seed = 1
    bootstrap = 500

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="scenario-", dir=str(_ISOLATED)))
        samples, buckets, cls.truth = generate(cls.seed, **cls.params)
        cls.path = cls.dir / "mirror.sqlite"
        write_mirror(cls.path, samples, buckets)
        cls.rep = build(cls.path, T0, cls.truth["end"], bootstrap=cls.bootstrap)
        cls.d = json.loads(lr.render_json(cls.rep))
        cls.text = lr.render_text(cls.rep)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)


# ── NNLS ──────────────────────────────────────────────────────────────────────


def normal(X, y):
    q = len(X[0])
    return ([[sum(r[i] * r[j] for r in X) for j in range(q)] for i in range(q)],
            [sum(r[i] * v for r, v in zip(X, y)) for i in range(q)])


class TestNNLS(unittest.TestCase):
    def test_recovers_a_positive_solution(self):
        rng = random.Random(3)
        beta = [0.5, 2.0, 0.01, 7.0]
        X = [[rng.uniform(0, 10) for _ in beta] for _ in range(60)]
        y = [sum(b * x for b, x in zip(beta, row)) for row in X]
        got = lr.nnls(*normal(X, y))
        for g, b in zip(got, beta):
            self.assertAlmostEqual(g, b, places=6)

    def test_negative_truth_is_clamped_to_the_constrained_optimum(self):
        rng = random.Random(4)
        X = [[rng.uniform(0, 1), rng.uniform(0, 1), 1.0] for _ in range(80)]
        y = [3 * r[0] - 1.5 * r[1] + 0.2 + rng.gauss(0, 0.01) for r in X]
        got = lr.nnls(*normal(X, y))
        self.assertEqual(got[1], 0.0)
        self.assertTrue(all(v >= 0 for v in got))

        def sse(b):
            return sum((sum(bi * xi for bi, xi in zip(b, r)) - v) ** 2 for r, v in zip(X, y))
        # The KKT point: no feasible perturbation lowers the error.
        base = sse(got)
        for i in range(3):
            for step in (1e-3, -1e-3):
                b = list(got)
                b[i] = max(0.0, b[i] + step)
                self.assertGreaterEqual(sse(b) + 1e-12, base)

    def test_zero_column_stays_zero_and_collinear_columns_do_not_crash(self):
        X = [[float(i), 0.0, 2.0 * i, 1.0] for i in range(1, 30)]
        y = [3.0 * i + 1.0 for i in range(1, 30)]
        got = lr.nnls(*normal(X, y))
        self.assertEqual(got[1], 0.0)
        self.assertTrue(all(math.isfinite(v) and v >= 0 for v in got))
        self.assertAlmostEqual(got[0] + 2 * got[2], 3.0, places=5)
        self.assertAlmostEqual(got[3], 1.0, places=5)

    def test_empty_problem(self):
        self.assertEqual(lr.nnls([[0.0, 0.0], [0.0, 0.0]], [0.0, 0.0]), [0.0, 0.0])


# ── The meter: lo, hi, anchoring (architecture 6.2) ───────────────────────────


class TestMeterWindow(unittest.TestCase):
    R = T0 + 7 * DAY

    def window(self, samples):
        return lr.MeterWindow(self.R, 7 * DAY, samples)

    def test_stale_non_fresh_sample_does_not_anchor_hi(self):
        w = self.window([(T0 + 0, 10.0, True), (T0 + 2 * HOUR, 10.0, False),
                         (T0 + 5 * HOUR, 12.0, True)])
        lo, hi = w.bounds(T0 + HOUR)
        self.assertEqual((lo, hi), (10.0, 12.0))     # the non-fresh 10.0 is a lower bound only
        self.assertEqual(w.state(T0 + HOUR)[0], "unanchored")
        # The same sample marked fresh would anchor it.
        w2 = self.window([(T0 + 0, 10.0, True), (T0 + 2 * HOUR, 10.0, True),
                          (T0 + 5 * HOUR, 12.0, True)])
        st, m, lo, hi = w2.state(T0 + HOUR)
        self.assertEqual((st, m, lo, hi), ("anchored", 10.0, 10.0, 10.0))
        # A non-fresh sample still raises lo from its time on.
        self.assertEqual(w.bounds(T0 + 3 * HOUR)[0], 10.0)

    def test_lo_is_the_running_max_and_inversions_are_counted(self):
        w = self.window([(T0 + 0, 10.0, True), (T0 + 600, 10.3, True), (T0 + 1200, 10.1, False),
                         (T0 + 1800, 10.4, True)])
        self.assertEqual(w.bounds(T0 + 1500), (10.3, 10.4))
        self.assertEqual(w.inversion_times, [T0 + 1200])

    def test_m_interpolates_between_the_bracketing_samples(self):
        w = self.window([(T0 + 0, 20.0, True), (T0 + 4 * HOUR, 20.2, True)])
        for h, want in ((1, 20.05), (2, 20.1), (3, 20.15)):
            st, m, lo, hi = w.state(T0 + h * HOUR)
            self.assertEqual((st, lo, hi), ("anchored", 20.0, 20.2))
            self.assertAlmostEqual(m, want)
        self.assertEqual(w.state(T0 + 2 * HOUR + 1)[0], "anchored")
        # A gap over 0.2 is unanchored.
        self.assertEqual(self.window([(T0, 20.0, True), (T0 + 7200, 20.3, True)]).state(T0 + 3600)[0],
                         "unanchored")

    def test_lag_is_honoured(self):
        b = T0 + HOUR
        early = self.window([(T0, 10.0, True), (b + 30, 10.1, True)])
        self.assertEqual(early.bounds(b), (10.0, None))      # observed 30 s after b: no upper bound
        self.assertEqual(early.state(b)[0], "unanchored")
        self.assertEqual(early.bounds(b - 30), (10.0, 10.1))  # ... it does bound b - 30
        late = self.window([(T0, 10.0, True), (b + 90, 10.1, True)])
        self.assertEqual(late.bounds(b), (10.0, 10.1))        # observed 90 s after b: it does
        self.assertEqual(late.state(b)[0], "anchored")
        both = self.window([(T0, 10.0, True), (b + 30, 10.1, True), (b + 90, 10.2, True)])
        self.assertEqual(both.bounds(b), (10.0, 10.2))
        self.assertEqual(lr.LAG, 60.0)

    def test_unusable_fresh_sample_is_counted_and_left_out_of_hi(self):
        w = self.window([(T0, 20.0, True), (T0 + 600, 20.1, True), (T0 + 3600, 19.8, True),
                         (T0 + 7200, 20.2, True)])
        # 19.8 < lo(T0 + 3540) - 0.1 = 20.0: unusable. It still counts as an inversion.
        self.assertEqual(w.unusable_times, [T0 + 3600])
        self.assertEqual(w.inversion_times, [T0 + 3600])
        self.assertEqual(w.bounds(T0 + 1800), (20.1, 20.2))     # hi skips it
        self.assertEqual(w.state(T0 + 1800)[0], "anchored")
        # A 0.1 disagreement between machines is normal: usable, though below the running max.
        w = self.window([(T0, 20.0, True), (T0 + 600, 20.1, True), (T0 + 3600, 20.0, True),
                         (T0 + 7200, 20.2, True)])
        self.assertEqual(w.unusable_times, [])
        self.assertEqual(w.inversion_times, [T0 + 3600])
        self.assertEqual(w.bounds(T0 + 1800), (20.1, 20.0))
        st, m, lo, hi = w.state(T0 + 1800)
        self.assertEqual(st, "anchored")
        self.assertTrue(20.0 <= m <= 20.1)
        # A non-fresh sample is never judged usable or not: it is a lower bound only.
        w = self.window([(T0, 20.0, True), (T0 + 3600, 19.0, False), (T0 + 7200, 20.1, True)])
        self.assertEqual((w.unusable_times, w.inversion_times), ([], [T0 + 3600]))

    def test_no_sample_before_is_unanchored_and_window_span(self):
        w = self.window([(T0 + HOUR, 0.1, True)])
        self.assertEqual(w.state(T0 + 1800)[0], "unanchored")    # the assumed 0 is for WTD only
        self.assertTrue(w.covers(T0))
        self.assertFalse(w.covers(self.R))
        self.assertEqual(lr._window_id(self.R + 29), self.R)
        self.assertEqual(lr._window_id(self.R - 1799), self.R)


class TestBoundariesInTheReport(ReportCase):
    R = T0 + 7 * DAY

    def test_stale_non_fresh_sample_does_not_anchor_an_interval(self):
        R = self.R
        rows = [S(T0 + 5 * HOUR - 300, 10.0, resets=R), S(T0 + 5 * HOUR + 300, 10.0, resets=R),
                S(T0 + 6 * HOUR + 300, 10.0, fresh=False, resets=R),
                S(T0 + 7 * HOUR + 300, 11.0, resets=R)]
        write_mirror(self.mirror, rows, [B(T0 + 5 * HOUR, input=1000)])
        rep = build(self.mirror, T0 + 5 * HOUR, T0 + 8 * HOUR)
        ivs = {iv["a"]: iv for iv in rep.intervals}
        self.assertEqual(ivs[iso(T0 + 5 * HOUR)]["reason"], "unanchored")   # 6:00 is not bounded above
        self.assertIsNone(ivs[iso(T0 + 6 * HOUR)]["m_a"])

    def test_an_inverted_fresh_sample_is_counted_and_drops_no_interval(self):
        R = self.R
        H = [T0 + (10 + i) * HOUR for i in range(6)]
        rows = []
        for h, v in zip(H, (10.0, 10.5, 11.0, 11.5, 12.0, 12.5)):
            rows += [S(h - 300, v, resets=R), S(h + 300, v + 0.1, resets=R)]
        write_mirror(self.mirror, rows, [B(H[0] + 600, input=10000)])
        before = build(self.mirror, H[0], H[5])
        self.assertEqual([iv["used"] for iv in before.intervals], [1, 1, 1, 1, 1])
        self.assertEqual(before.data["coverage"]["inversions"],
                         {"samples": 0, "unusable_fresh": 0, "intervals": 0})
        # A fresh sample 0.3 below lo (lo = 11.1 since H2 + 300): counted, left out of hi.
        write_mirror(self.mirror, [S(H[2] + 900, 10.8, resets=R)])
        rep = build(self.mirror, H[0], H[5])
        self.assertEqual([iv["used"] for iv in rep.intervals], [1, 1, 1, 1, 1])
        self.assertEqual([iv["reason"] for iv in rep.intervals], [""] * 5)
        self.assertEqual([iv["delta"] for iv in rep.intervals], [iv["delta"] for iv in before.intervals])
        cov = rep.data["coverage"]
        self.assertEqual(cov["inversions"], {"samples": 1, "unusable_fresh": 1, "intervals": 0})
        self.assertEqual(cov["intervals"]["dropped"]["inversion"], 0)
        self.assertIn("1 fresh samples more than 0.1 below the meter, left out of hi", lr.render_text(rep))

    def test_window_reset_splits_windows(self):
        R = self.R
        R2 = R + 7 * DAY
        rows = [S(R - 3 * HOUR, 80.0, resets=R),
                S(R - 2 * HOUR - 300, 80.4, resets=R + 20), S(R - 2 * HOUR + 300, 80.5, resets=R - 25),
                S(R - HOUR - 300, 81.0, resets=R), S(R - HOUR + 300, 81.1, resets=R),
                S(R - 300, 81.5, resets=R),
                S(R + 300, 0.2, resets=R2), S(R + HOUR - 300, 0.6, resets=R2),
                S(R + HOUR + 300, 0.7, resets=R2), S(R + 2 * HOUR - 300, 1.1, resets=R2),
                S(R + 2 * HOUR + 300, 1.2, resets=R2)]
        write_mirror(self.mirror, rows, [B(R - 2 * HOUR, input=10000), B(R + HOUR, input=10000)])
        rep = build(self.mirror, R - 2 * HOUR, R + 2 * HOUR)
        ivs = rep.intervals
        self.assertEqual([iv["a"] for iv in ivs],
                         [iso(R - 2 * HOUR), iso(R - HOUR), iso(R), iso(R + HOUR)])
        self.assertEqual([iv["used"] for iv in ivs], [1, 0, 0, 1])
        self.assertEqual(ivs[0]["window"], iso(R))
        self.assertEqual(ivs[3]["window"], iso(R2))
        self.assertAlmostEqual(ivs[0]["delta"], 81.05 - 80.45, places=6)
        self.assertAlmostEqual(ivs[3]["delta"], 1.15 - 0.65, places=6)
        self.assertTrue(all(iv["delta"] is None or iv["delta"] > -0.1 for iv in ivs))
        self.assertEqual(rep.data["coverage"]["meter_samples"]["windows"], 2)
        wtd = rep.data["window_to_date"]
        self.assertEqual([w["resets_at"] for w in wtd], [iso(R), iso(R2)])
        self.assertAlmostEqual(wtd[0]["m"], 81.05, places=6)
        self.assertAlmostEqual(wtd[1]["m"], 1.15, places=6)

    def test_window_to_date_uses_the_assumed_zero(self):
        R = self.R
        rows = [S(T0 + 2 * DAY - 300, 4.9, resets=R), S(T0 + 2 * DAY + 300, 5.1, resets=R)]
        # $100 list in the window: 25M Opus input tokens.
        buckets = [B(T0 + 6 * HOUR, input=12_500_000), B(T0 + DAY + 6 * HOUR, input=12_500_000)]
        write_mirror(self.mirror, rows, buckets)
        rep = build(self.mirror, T0 + DAY, T0 + 3 * DAY)
        (w,) = rep.data["window_to_date"]
        self.assertTrue(w["assumed_start"])
        self.assertEqual(w["window_start"], iso(T0))
        self.assertEqual(w["latest_at"], iso(T0 + 2 * DAY))
        self.assertAlmostEqual(w["m"], 5.0)
        self.assertAlmostEqual(w["delta"], 5.0)              # m - 0 (assumed)
        self.assertAlmostEqual(w["list_usd"], 100.0)         # buckets before --since count
        self.assertEqual(w["rate"]["status"], "ok")
        self.assertAlmostEqual(w["rate"]["est"], 0.05)
        lo, hi = w["rate"]["bounds"]                         # the meter's bounds, not a bootstrap
        self.assertAlmostEqual(lo, 4.85 / 100)
        self.assertAlmostEqual(hi, 5.15 / 100)
        self.assertNotIn("ci90", w["rate"])
        self.assertEqual(w["rate"]["n_intervals"], 1)
        self.assertTrue(w["tokens_partial"])                 # tokens start 6 h after the window
        text = lr.render_text(rep)
        self.assertIn("assumed 0", text)
        self.assertIn("meter bounds", text)


# ── Recovery from the ground truth ────────────────────────────────────────────


class TestRecoverPooledRate(ScenarioCase):
    params = {}
    seed = 1

    def test_pooled_rate_and_its_interval_contain_the_truth(self):
        f = self.d["fits"]["pooled"]
        rate = f["rate"]
        self.assertTrue(contains(rate, RATE), rate)
        self.assertLess(rate["ci90"][1] - rate["ci90"][0], 0.05 * RATE)   # informative, not vacuous
        self.assertTrue(contains(f["alpha"], 0.0), f["alpha"])
        self.assertTrue(contains(f["implied_limit_usd"], 100.0 / RATE), f["implied_limit_usd"])
        self.assertEqual(f["n_days"], 21)
        self.assertGreaterEqual(f["n_positive"], 24)
        self.assertGreater(self.d["coverage"]["boundaries"]["share"], 0.9)
        # Window to date (meter bounds) brackets the truth in every complete window.
        for w in self.d["window_to_date"]:
            lo, hi = w["rate"]["bounds"]
            self.assertLessEqual(lo, RATE * 1.001)
            self.assertGreaterEqual(hi, RATE * 0.999)
        self.assertIn("implied weekly limit", self.text)

    def test_list_price_verdict_uses_simultaneous_intervals(self):
        lc = self.d["attribution"]["list_price_consistent"]
        self.assertIn("Bonferroni over 5 classes", lc["method"])
        self.assertEqual(sorted(lc["intervals"]), sorted(CLASSES))
        for c, (lo, hi) in lc["intervals"].items():
            marginal = self.d["fits"]["by_class"]["columns"][c]["relative_to_rate"]["ci90"]
            self.assertLess(lo, marginal[0], c)          # 1 - 0.1/5 is wider than 90 %
            self.assertGreater(hi, marginal[1], c)
            self.assertEqual(lo <= 1.0 <= hi, c not in lc["classes_outside"])


class TestRecoverClassWeights(ScenarioCase):
    params = {"weights": {"cache_write_5m": 1.0, "cache_write_1h": 1.5}}
    seed = 1

    def test_class_weights_and_wr15_intervals_contain_the_truth(self):
        w = self.truth["weights"]
        cols = self.d["fits"]["by_class"]["columns"]
        for c in CLASSES:
            self.assertTrue(contains(cols[c], RATE * w[c]), (c, cols[c]))
        self.assertEqual(cols["web_searches"]["status"], "no_data")
        (grp,) = self.d["class_weights"]["per_token"]
        self.assertEqual(grp["models"], ["claude-opus-5-5", "claude-sonnet-5-5"])
        for c in CLASSES[1:]:
            want = w[c] / w["input"] * LIST_MULT[c]
            self.assertTrue(contains(grp["weights"][c], want), (c, want, grp["weights"][c]))
            self.assertEqual(grp["weights"][c]["list_value"], LIST_MULT[c])
        wr = self.d["class_weights"]["wr15"]
        true_wr15 = (w["cache_write_1h"] * 2.0) / (w["cache_write_5m"] * 1.25)
        self.assertAlmostEqual(true_wr15, 2.4)
        self.assertTrue(contains(wr, true_wr15), wr)
        self.assertGreater(wr["ci90"][0], 1.6)        # the data distinguish it from list (1.6)
        self.assertEqual(wr["list_value"], 1.6)
        self.assertIsNone(self.d["collinearity"]["warning"])
        self.assertTrue(all(abs(r) < 0.95 for row in self.d["collinearity"]["matrix"]
                            for r in row if r is not None and r < 0.9999))
        # 1 h writes cost more than list: list-price shares are not consistent with the data.
        lc = self.d["attribution"]["list_price_consistent"]
        self.assertEqual(lc["status"], "no")
        self.assertIn("cache_write_1h", lc["classes_outside"])
        self.assertIn("WR-15", self.text)


class TestRecoverPeak(ScenarioCase):
    params = {"peak_mult": 1.5}
    seed = 1

    def test_peak_multiplier_recovered(self):
        pk = self.d["fits"]["peak"]
        self.assertTrue(contains(pk["ratio"], 1.5), pk["ratio"])
        self.assertGreater(pk["ratio"]["ci90"][0], 1.0)
        self.assertTrue(contains(pk["columns"]["off_peak"], RATE), pk["columns"]["off_peak"])
        self.assertTrue(contains(pk["columns"]["peak"], 1.5 * RATE), pk["columns"]["peak"])
        self.assertIn("America/Los_Angeles", pk["definition"])


class TestRecoverAlpha(ScenarioCase):
    params = {"alpha": 0.05}
    seed = 1

    def test_unattributed_drain_recovered(self):
        f = self.d["fits"]["pooled"]
        self.assertTrue(contains(f["alpha"], 0.05), f["alpha"])
        self.assertGreater(f["alpha"]["ci90"][0], 0.0)
        self.assertTrue(contains(f["rate"], RATE), f["rate"])
        self.assertIn("unattributed", self.text)


def used_share(rep):
    """``(used, total)`` over the grid intervals that carry tokens (the active hours)."""
    active = [iv for iv in rep.intervals if iv["list_usd"] > 0]
    return sum(iv["used"] for iv in active), len(active)


class TestRecoverLaggedMultiMachine(ScenarioCase):
    """Architecture 6.2 rev 2 on realistic samples: three machines whose fresh values lag the
    true crossing by 0-45 s (``call_gap``), so machines disagree by 0.1 now and then."""

    params = {"call_gap": 45, "alpha": 0.05}
    seed = 1

    def test_pooled_rate_and_alpha_recovered_with_lagged_fresh_samples(self):
        f = self.d["fits"]["pooled"]
        self.assertTrue(contains(f["rate"], RATE), f["rate"])
        self.assertTrue(contains(f["alpha"], 0.05), f["alpha"])
        self.assertGreater(f["alpha"]["ci90"][0], 0.0)
        used, total = used_share(self.rep)
        inv = self.d["coverage"]["inversions"]
        sys.stderr.write(f"\n[55-04 lagged] seed {self.seed}: {used}/{total} = {used / total:.3f} of the"
                         f" intervals with tokens used; inversions {inv}\n")
        self.assertGreaterEqual(used / total, 0.8)
        self.assertGreater(inv["samples"], 0)        # samples below the running max do occur
        self.assertEqual(inv["intervals"], 0)        # ... and drop nothing


class TestRecoverLaggedClassWeights(ScenarioCase):
    params = {"call_gap": 45, "alpha": 0.05, "weights": {"cache_write_1h": 1.5}}
    seed = 1

    def test_class_weights_wr15_and_alpha_recovered_with_lagged_fresh_samples(self):
        w = self.truth["weights"]
        f = self.d["fits"]["by_class"]
        for c in CLASSES:
            self.assertTrue(contains(f["columns"][c], RATE * w[c]), (c, f["columns"][c]))
        wr = self.d["class_weights"]["wr15"]
        self.assertTrue(contains(wr, 2.4), wr)
        self.assertGreater(wr["ci90"][0], 1.6)
        self.assertTrue(contains(f["alpha"], 0.05), f["alpha"])
        used, total = used_share(self.rep)
        sys.stderr.write(f"\n[55-04 lagged class] seed {self.seed}: {used}/{total} = {used / total:.3f}"
                         f" of the intervals with tokens used; inversions {self.d['coverage']['inversions']}\n")
        self.assertGreaterEqual(used / total, 0.8)


class TestCoverageAcrossSeeds(unittest.TestCase):
    """The intervals are calibrated, not lucky: coverage over several generator seeds.

    The fixed-seed tests above prove recovery; with many 90 % intervals checked at
    once, a seed misses some truth by chance, so calibration is shown here:
    nominal coverage is 0.9. The quantized meter leaves a sub-1 % timing bias
    (end-of-activity drain after the last heartbeat lands in the following idle
    hours, which alpha absorbs); in this noise-free generator some intervals are
    about that narrow, so coverage runs a little under nominal (see the 55-04
    implementation report).
    """

    SEEDS = range(2, 8)
    SCENARIOS = (("pooled", {}), ("class", {"weights": {"cache_write_1h": 1.5}}),
                 ("alpha", {"alpha": 0.05}), ("peak", {"peak_mult": 1.5}),
                 ("lagged", {"call_gap": 45, "alpha": 0.05}))

    def test_interval_coverage_is_near_nominal(self):
        tmp = Path(tempfile.mkdtemp(prefix="coverage-", dir=str(_ISOLATED)))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        hits, consistent, peak_err = {}, [], []

        def hit(key, e, truth):
            hits.setdefault(key, []).append(contains(e, truth))

        for sd in self.SEEDS:
            for name, params in self.SCENARIOS:
                samples, buckets, truth = generate(sd, **params)
                path = tmp / f"{name}-{sd}.sqlite"
                write_mirror(path, samples, buckets)
                d = json.loads(lr.render_json(build(path, T0, truth["end"], bootstrap=200)))
                w = truth["weights"]
                f = d["fits"]
                if name == "pooled":
                    hit("rate", f["pooled"]["rate"], RATE)
                    hit("alpha=0", f["pooled"]["alpha"], 0.0)
                    for fit in ("by_model", "by_machine"):
                        for col, e in f[fit]["columns"].items():
                            hit(fit, e, RATE)
                    for row in d["tables"]["hour_of_day"] + d["tables"]["weekday"]:
                        if row["rate"]["status"] == "ok":
                            hit("hour/weekday", row["rate"], RATE)
                    consistent.append(d["attribution"]["list_price_consistent"]["status"] == "yes")
                elif name == "class":
                    for c in CLASSES:
                        hit("class", f["by_class"]["columns"][c], RATE * w[c])
                    hit("wr15", d["class_weights"]["wr15"], 2.4)
                elif name in ("alpha", "lagged"):
                    hit(f"alpha=0.05 ({name})", f["pooled"]["alpha"], 0.05)
                    hit(f"rate ({name})", f["pooled"]["rate"], RATE)
                else:
                    hit("peak ratio", f["peak"]["ratio"], 1.5)
                    peak_err.append(f["peak"]["ratio"]["est"] / 1.5 - 1.0)
        total = sum(sum(v) for v in hits.values())
        n = sum(len(v) for v in hits.values())
        sys.stderr.write(f"\n[55-04 coverage] {total}/{n} = {total / n:.2f}; "
                         + ", ".join(f"{k} {sum(v)}/{len(v)}" for k, v in hits.items())
                         + f"; list-price verdict 'yes' at list weights {sum(consistent)}/{len(consistent)}"
                         + f"; peak ratio errors {[round(e, 4) for e in peak_err]}\n")
        self.assertGreaterEqual(total / n, 0.75)
        for k, v in hits.items():
            self.assertGreaterEqual(sum(v) / len(v), 0.5, k)
        self.assertGreaterEqual(sum(consistent), len(consistent) // 2)
        self.assertTrue(all(abs(e) < 0.02 for e in peak_err), peak_err)


# ── Degenerate data ───────────────────────────────────────────────────────────


class TestCollinearMix(ScenarioCase):
    params = {"mix": "collinear"}
    seed = 1

    def test_collinear_classes_are_flagged_and_never_given_a_number(self):
        col = self.d["collinearity"]
        pair = [p for p in col["pairs"] if {p[0], p[1]} == {"cache_write_5m", "cache_write_1h"}]
        self.assertEqual(len(pair), 1, col["pairs"])
        self.assertGreater(abs(pair[0][2]), 0.95)
        self.assertIn("cannot be separated", col["warning"])
        cols = self.d["fits"]["by_class"]["columns"]
        for c in ("cache_write_5m", "cache_write_1h"):
            self.assertEqual(cols[c]["status"], "not_separable", cols[c])
            self.assertIsNone(cols[c]["est"])
            self.assertIsNone(cols[c]["ci90"])
            self.assertEqual(cols[c]["relative_to_rate"]["est"], None)
        wr = self.d["class_weights"]["wr15"]
        self.assertEqual((wr["status"], wr["est"], wr["ci90"]), ("not_separable", None, None))
        for c in ("cache_write_5m", "cache_write_1h"):
            e = self.d["class_weights"]["per_token"][0]["weights"][c]
            self.assertEqual((e["status"], e["est"]), ("not_separable", None))
        # The pooled rate is still fine.
        self.assertEqual(self.d["fits"]["pooled"]["rate"]["status"], "ok")
        wr_line = next(line for line in self.text.splitlines() if line.strip().startswith("WR-15"))
        self.assertIn("not separable", wr_line)
        self.assertNotRegex(wr_line.split("=", 1)[1].split("(list")[0], r"\d\.\d")
        self.assertIn("WARNING: these class pairs cannot be separated", self.text)
        lc = self.d["attribution"]["list_price_consistent"]
        self.assertNotEqual(lc["status"], "yes")
        self.assertTrue({"cache_write_5m", "cache_write_1h"} <= set(lc["classes_unknown"]), lc)


class TestTooFewDays(ScenarioCase):
    params = {"days": 2}
    seed = 1

    def test_fewer_than_three_days_is_insufficient_data(self):
        for name in ("pooled", "by_class", "by_model", "by_machine", "peak"):
            f = self.d["fits"][name]
            self.assertEqual(f["status"], "insufficient_data", name)
            self.assertEqual(f["n_days"], 2)
            for e in list(f["columns"].values()) + [f["alpha"]]:
                self.assertIn(e["status"], ("insufficient_data", "no_data"))
                self.assertIsNone(e["est"])
        self.assertEqual(self.d["fits"]["pooled"]["rate"]["status"], "insufficient_data")
        self.assertEqual(self.d["class_weights"]["wr15"]["status"], "insufficient_data")
        self.assertEqual(self.d["attribution"]["status"], "insufficient_data")
        rate_line = next(line for line in self.text.splitlines() if line.strip().startswith("rate  "))
        self.assertIn("insufficient data", rate_line)
        self.assertIn("2 days", rate_line)
        # Window to date still answers on day 1 (its own interval: the meter bounds).
        self.assertEqual(self.d["window_to_date"][0]["rate"]["status"], "ok")


class TestTablesObeyTheGate(ScenarioCase):
    """55-04 fix: the global gate governs the tables and per-day rates (2 days: below it)."""

    params = {"days": 2}
    seed = 1

    def test_no_table_or_day_rate_carries_a_number_below_the_gate(self):
        rows = (self.d["tables"]["hour_of_day"] + self.d["tables"]["weekday"]
                + [r for r in self.d["drain"]["days"]])
        self.assertTrue(rows)
        self.assertTrue(any(r["rate"]["n_intervals"] for r in self.d["drain"]["days"]))
        for r in rows:
            e = r["rate"]
            self.assertNotEqual(e["status"], "ok", r)
            self.assertIsNone(e["est"], r)
            self.assertIsNone(e["ci90"], r)
        for r in self.d["drain"]["days"]:
            if r["rate"]["n_intervals"]:
                self.assertEqual(r["rate"]["status"], "insufficient_data", r)
        day_lines = [ln for ln in self.text.splitlines() if ln.strip().startswith("2026-")]
        self.assertTrue(day_lines)
        self.assertTrue(all("insufficient data" in ln for ln in day_lines), day_lines)


class TestTableBinThresholds(unittest.TestCase):
    """55-04 fix: above the gate, thin bins and day rows are n/a, with their counts.

    The generated data has no thin bin of its own, so the thresholds are raised
    in turn and every row that passed must flip.
    """

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="bins-", dir=str(_ISOLATED)))
        samples, buckets, cls.truth = generate(1, days=21)
        cls.path = cls.dir / "mirror.sqlite"
        write_mirror(cls.path, samples, buckets)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def report(self, **patches):
        with patch.multiple(lr, **patches):
            rep = build(self.path, T0, self.truth["end"], bootstrap=50)
        return json.loads(lr.render_json(rep)), lr.render_text(rep)

    def rows(self, d):
        return (d["tables"]["hour_of_day"], d["tables"]["weekday"], d["drain"]["days"])

    def test_baseline_has_ok_rows(self):
        d, _ = self.report(MIN_BIN_USD=1.0)
        self.assertEqual(d["fits"]["pooled"]["status"], "ok")
        for rows in self.rows(d):
            self.assertTrue(any(r["rate"]["status"] == "ok" for r in rows))

    def test_bins_and_days_with_too_few_positive_intervals_are_na(self):
        d, text = self.report(MIN_BIN_POSITIVE=10 ** 6)
        for rows in self.rows(d):
            for r in rows:
                self.assertNotEqual(r["rate"]["status"], "ok", r)
                self.assertIsNone(r["rate"]["est"])
        hour = next(r for r in d["tables"]["hour_of_day"] if r["rate"]["n_intervals"])
        self.assertEqual(hour["rate"]["status"], "n/a")
        self.assertIn("n/a (n = ", next(ln for ln in text.splitlines()
                                       if ln.startswith(f"  {hour['bin']} ")))

    def test_hour_and_weekday_bins_on_too_few_days_are_na(self):
        d, _ = self.report(MIN_BIN_DAYS=10 ** 6)
        for r in d["tables"]["hour_of_day"] + d["tables"]["weekday"]:
            self.assertNotEqual(r["rate"]["status"], "ok", r)
        # day rows are single days by construction: that threshold does not apply
        self.assertTrue(any(r["rate"]["status"] == "ok" for r in d["drain"]["days"]))


class TestCraftedThinBins(unittest.TestCase):
    """55-04 review pass 2: genuinely thin bins, no threshold patching.

    Hour 09 UTC keeps its meter samples on the first day only (so it has used
    intervals on one day); hour 15 UTC loses every token (sum of list-$ = 0).
    Both must read ``n/a`` with their counts and no rate, while the rest of the
    table stays ``ok``.
    """

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="thin-", dir=str(_ISOLATED)))
        samples, buckets, cls.truth = generate(1, days=21)
        day0 = iso(T0)[:10]

        def hour(ts):
            return int(ts[11:13])

        samples = [s for s in samples
                   if not (hour(s["observed_at"]) in (6, 7, 8, 9, 10, 11) and s["observed_at"][:10] != day0)]
        buckets = [b for b in buckets if hour(b["bucket_start"]) != 15]
        # Wednesdays after the first: no samples, so the Wed bin has used intervals on one day
        # only, and plenty of them (the days rule alone must make it n/a).
        samples = [s for s in samples if s["observed_at"][:10] not in ("2026-10-14", "2026-10-21")]
        cls.path = cls.dir / "mirror.sqlite"
        write_mirror(cls.path, samples, buckets)
        rep = build(cls.path, T0, cls.truth["end"], bootstrap=100)
        cls.d = json.loads(lr.render_json(rep))
        cls.text = lr.render_text(rep)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def row(self, h):
        return next(r for r in self.d["tables"]["hour_of_day"] if r["bin"] == h)

    def test_gate_passes_and_other_hours_are_ok(self):
        self.assertEqual(self.d["fits"]["pooled"]["status"], "ok")
        self.assertTrue(any(r["rate"]["status"] == "ok" for r in self.d["tables"]["hour_of_day"]))

    def test_hour_on_one_day_is_na_with_counts_and_no_rate(self):
        e = self.row("09")["rate"]
        self.assertEqual(e["n_days"], 1, e)
        self.assertGreater(e["n_intervals"], 0)
        self.assertEqual(e["status"], "n/a")
        self.assertIsNone(e["est"])
        self.assertIsNone(e["ci90"])
        line = next(ln for ln in self.text.splitlines() if ln.startswith("  09 "))
        self.assertIn("n/a (n = ", line)
        self.assertIn("1 day)", line)

    def test_weekday_on_one_day_with_many_intervals_is_na_by_the_days_rule(self):
        r = next(r for r in self.d["tables"]["weekday"] if r["bin"] == "Wed")
        e = r["rate"]
        self.assertEqual(e["n_days"], 1, e)
        self.assertGreaterEqual(e["n_intervals"], 6, e)
        self.assertGreater(r["list_usd"], 1.0)
        self.assertEqual(e["status"], "n/a")
        self.assertIsNone(e["est"])
        self.assertIsNone(e["ci90"])
        line = next(ln for ln in self.text.splitlines() if ln.startswith("  Wed "))
        self.assertIn("n/a (n = ", line)

    def test_hour_with_no_list_dollars_is_na_with_counts_and_no_rate(self):
        r = self.row("15")
        self.assertLess(r["list_usd"], 1.0)
        e = r["rate"]
        self.assertEqual(e["status"], "n/a")
        self.assertGreater(e["n_intervals"], 0)
        self.assertIsNone(e["est"])
        self.assertIsNone(e["ci90"])
        line = next(ln for ln in self.text.splitlines() if ln.startswith("  15 "))
        self.assertIn("n/a (n = ", line)


class TestUnboundedRatios(ScenarioCase):
    """55-04 fix: an unbounded ratio carries no point estimate."""

    params = {"weights": {"cache_write_5m": 0.0}}
    seed = 1

    def test_wr15_is_unbounded_with_no_number(self):
        wr = self.d["class_weights"]["wr15"]
        self.assertEqual(wr["status"], "unbounded", wr)
        self.assertIsNone(wr["est"])
        self.assertIsNone(wr["ci90"])
        line = next(ln for ln in self.text.splitlines() if ln.strip().startswith("WR-15"))
        self.assertIn("not determined (interval unbounded; n = ", line)
        self.assertNotRegex(line.split("(list")[0], r"\d+\.\d")

    def test_no_ok_ratio_has_an_open_interval(self):
        def walk(o):
            if isinstance(o, dict):
                if o.get("status") == "ok" and o.get("ci90") and o["ci90"][1] is None:
                    yield o
                for v in o.values():
                    yield from walk(v)
            elif isinstance(o, list):
                for v in o:
                    yield from walk(v)
        ratios = [self.d["class_weights"], self.d["fits"]["peak"]["ratio"],
                  self.d["fits"]["pooled"]["implied_limit_usd"]]
        for grp in self.d["fits"].values():
            for e in grp.get("columns", {}).values():
                if "relative_to_rate" in e:
                    ratios.append(e["relative_to_rate"])
        self.assertEqual(list(walk(ratios)), [])


class TestWidenCombinesStatuses(unittest.TestCase):
    def est(self, status, ci=None):
        return {"status": status, "est": 1.0 if ci else None, "ci90": ci, "n_intervals": 5,
                "n_days": 3}

    def test_ok_with_a_non_ok_twin_is_never_a_narrow_ok(self):
        for other in ("insufficient_data", "unbounded", "not_identified"):
            a = {"x": self.est("ok", [1.0, 2.0])}
            lr._widen(a, {"x": self.est(other)})
            self.assertEqual(a["x"]["status"], other)
            self.assertIsNone(a["x"]["est"])
            self.assertIsNone(a["x"]["ci90"])

    def test_two_ok_twins_still_union(self):
        a = {"x": self.est("ok", [1.0, 2.0])}
        lr._widen(a, {"x": self.est("ok", [0.5, 1.5])})
        self.assertEqual(a["x"]["ci90"], [0.5, 2.0])
        self.assertEqual(a["x"]["status"], "ok")


class TestEmptyMirror(ReportCase):
    def test_no_mirror_file(self):
        r = self.run_cli("--offline")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("does not exist (no data)", r.stdout)
        self.assertIn("meter samples     NONE", r.stdout)
        self.assertIn("insufficient data", r.stdout)
        self.assertFalse(self.mirror.exists())                # --offline creates nothing
        r = self.run_cli("--offline", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertFalse(d["coverage"]["mirror"]["exists"])
        self.assertEqual(d["coverage"]["accounts"], [])
        self.assertEqual(d["fits"]["pooled"]["rate"]["status"], "insufficient_data")

    def test_empty_tables(self):
        write_mirror(self.mirror)
        r = self.run_cli("--offline")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("accounts          none: no samples and no buckets", r.stdout)
        self.assertIn("the mirror holds no samples and no buckets", r.stdout)

    def test_tokens_but_no_samples(self):
        """The dry-run shape: real buckets, no meter samples yet."""
        now = T0 + 3 * DAY
        write_mirror(self.mirror, [], [B(T0 + h * HOUR, input=100000, output=2000) for h in range(30)])
        rep = build(self.mirror, T0, now)
        cov = rep.data["coverage"]
        self.assertEqual(cov["meter_samples"]["total"], 0)
        self.assertEqual(cov["meter_blind_days"], ["2026-10-05", "2026-10-06"])
        self.assertTrue(any("no seven_day meter samples" in n for n in cov["notes"]))
        self.assertEqual(rep.data["window_to_date"], [])
        for _p, e in estimates(rep.data):
            self.assertIsNone(e["est"], _p)
        text = lr.render_text(rep)
        self.assertIn("meter samples     NONE", text)
        self.assertIn("meter blind       2 days", text)
        self.assertEqual(rep.data["class_weights"]["wr15"]["status"], "insufficient_data")
        self.assertEqual(rep.data["fits"]["peak"]["ratio"]["status"], "insufficient_data")
        lines = [line for line in text.splitlines() if "insufficient data" in line]
        self.assertGreater(len(lines), 15)
        for line in lines:
            if "Every estimate" not in line and "cannot be checked" not in line:
                self.assertIn("n = 0 intervals / 0 days", line)
        self.assertNotIn("no data", text)


# ── Pricing (architecture 6.1) ────────────────────────────────────────────────


class TestPricing(ReportCase):
    def test_variants_flags_and_exclusions(self):
        t = T0 + 2 * HOUR
        M = 1_000_000
        buckets = [
            B(t, variant="fast", input=M, output=M, cache_read=M),                 # 8 + 40 + 0.40
            B(t, model="claude-haiku-5-5", variant="long", input=M, cache_write_1h=M),  # 0.50 + 1.00
            B(t, variant="standard-us", input=M, web_searches=10),                 # 4.40 + 0.10
            B(t, model="claude-sonnet-5-5", cache_write_other=M),                   # 2.50 (as 5 m)
            B(t, model="claude-opus-4-1", input=M, messages=3),                     # not in PRICING
            B(t, model="claude-sonnet-5-5", variant="fast", input=M),               # no fast tier
            B(t, account=OTHER_ACCOUNT, input=M),
        ]
        samples = [S(t, 1.0, resets=T0 + 7 * DAY), S(t + 60, 1.0, resets=T0 + 7 * DAY)]
        write_mirror(self.mirror, samples, buckets)
        rep = build(self.mirror, T0, T0 + DAY)
        cov = rep.data["coverage"]
        lu = cov["list_usd"]
        self.assertAlmostEqual(lu["by_variant"]["fast"], 48.40)
        self.assertAlmostEqual(lu["by_variant"]["long"], 1.50)
        self.assertAlmostEqual(lu["by_variant"]["standard-us"], 4.50)
        self.assertAlmostEqual(lu["by_variant"]["standard"], 2.50)
        self.assertAlmostEqual(lu["total"], 56.90)
        self.assertAlmostEqual(lu["by_model"]["claude-opus-5-5"], 52.90)
        self.assertAlmostEqual(lu["by_class"]["cache_write_5m"], 2.50)     # other folded in
        self.assertAlmostEqual(lu["by_class"]["web_searches"], 0.10)
        self.assertEqual(cov["cache_write_other"], {"tokens": M, "list_usd": 2.5, "flagged": True})
        self.assertEqual(cov["web_searches"], 10)
        ex = {e["model"]: e for e in cov["excluded_models"]}
        self.assertEqual(sorted(ex), ["claude-opus-4-1", "claude-sonnet-5-5 [fast]"])
        self.assertEqual(ex["claude-opus-4-1"]["messages"], 3)
        self.assertEqual(ex["claude-opus-4-1"]["tokens"]["input"], M)
        accounts = {a["account"]: a for a in cov["accounts"]}
        self.assertTrue(cov["multiple_accounts"])
        self.assertTrue(accounts[ACCOUNT]["chosen"])          # the most samples
        self.assertEqual(accounts[OTHER_ACCOUNT]["buckets"], 1)
        text = lr.render_text(rep)
        self.assertIn("FLAGGED: no TTL breakdown, priced as 5-minute writes", text)
        self.assertIn("claude-opus-4-1: 3 messages", text)
        self.assertIn("[more than one account]", text)
        rep2 = build(self.mirror, T0, T0 + DAY, account=OTHER_ACCOUNT)
        self.assertAlmostEqual(rep2.data["coverage"]["list_usd"]["total"], 4.0)
        self.assertEqual(rep2.data["coverage"]["excluded_models"], [])

    def test_meter_blind_and_uninstrumented_days(self):
        R = T0 + 7 * DAY
        write_mirror(self.mirror, [S(T0 + DAY + 600, 2.0, resets=R)],
                     [B(T0 + 600, input=1000), B(T0 + 2 * DAY + 600, input=1000)])
        cov = build(self.mirror, T0, T0 + 3 * DAY).data["coverage"]
        self.assertEqual(cov["meter_blind_days"], ["2026-10-05", "2026-10-07"])
        self.assertEqual(cov["uninstrumented_days"], ["2026-10-06"])


# ── The output contract ───────────────────────────────────────────────────────


TOP_KEYS = ["schema", "kind", "options", "pricing", "method", "thresholds", "coverage", "window_to_date", "fits",
            "class_weights", "collinearity", "drain", "attribution", "tables", "footer"]


class TestOutputContract(ScenarioCase):
    params = {"days": 7}
    seed = 2
    bootstrap = 100

    def test_json_keys_are_stable(self):
        self.assertEqual(list(self.d), TOP_KEYS)
        self.assertEqual(self.d["schema"], 1)
        self.assertEqual(list(self.d["fits"]), ["pooled", "by_class", "by_model", "by_machine", "peak"])
        self.assertEqual(sorted(self.d["coverage"]), sorted([
            "mirror", "accounts", "multiple_accounts", "machines", "meter_samples", "boundaries",
            "intervals", "inversions", "list_usd", "excluded_models", "cache_write_other",
            "web_searches", "meter_blind_days", "uninstrumented_days", "notes"]))
        self.assertEqual(sorted(self.d["options"]), sorted([
            "since", "until", "account", "meter", "interval_minutes", "tz", "bootstrap", "seed"]))
        for name, f in self.d["fits"].items():
            for k in ("status", "n_intervals", "n_positive", "n_days", "columns", "alpha",
                      "collinear_pairs"):
                self.assertIn(k, f, name)
        self.assertIn("rate", self.d["fits"]["pooled"])
        self.assertIn("ratio", self.d["fits"]["peak"])
        doc = lr.__doc__
        for k in TOP_KEYS:
            self.assertIn(f"``{k}``", doc)

    def test_no_estimate_without_its_interval_and_n(self):
        found = list(estimates(self.d))
        self.assertGreater(len(found), 50)
        for path, e in found:
            if e["status"] == "ok":
                interval = e.get("ci90") or e.get("bounds")
                self.assertIsNotNone(e["est"], path)
                self.assertIsNotNone(interval, path)
                self.assertIsNotNone(interval[0], path)
                self.assertGreater(e["n_intervals"], 0, path)
                self.assertGreater(e["n_days"], 0, path)
            else:
                self.assertIsNone(e["est"], path)
                self.assertIsNone(e.get("ci90"), path)
        for line in self.text.splitlines():
            if "insufficient data" in line and "Every estimate" not in line:
                self.assertIn("n = ", line)
            if "[" in line and "%/list-$" in line and "n = " not in line:
                self.fail(f"an interval without n: {line}")

    def test_text_sections_in_order(self):
        heads = ["COVERAGE", "WINDOW TO DATE", "POOLED RATE", "DRAIN", "ATTRIBUTION", "CLASS WEIGHTS",
                 "MODEL AND MACHINE FITS", "HOUR OF DAY", "WEEKDAY", "PEAK", "MEASURED vs ESTIMATED"]
        lines = self.text.splitlines()
        pos = [next(i for i, line in enumerate(lines) if line.startswith(h)) for h in heads]
        self.assertEqual(pos, sorted(pos))
        self.assertIn("the meter being linear in tokens within a window", self.text)
        self.assertIn("estimated by list-price share", self.text)
        self.assertIn("correlation of the class columns", self.text)

    def test_csv_intervals(self):
        out = self.dir / "iv.csv"
        n = lr.write_csv(self.rep, str(out))
        lines = out.read_text().splitlines()
        self.assertEqual(n, 7 * 24)
        self.assertEqual(len(lines), n + 1)
        head = lines[0].split(",")
        for col in ("a", "b", "window", "used", "reason", "m_a", "m_b", "delta", "hours", "day", "hour",
                    "weekday", "peak", "list_usd", "usd_cache_write_1h", "usd_kind:main",
                    "usd_machine:m1"):
            self.assertIn(col, head)


# ── CLI, options, determinism, performance ────────────────────────────────────


class TestCli(ReportCase):
    def setUp(self):
        super().setUp()
        samples, buckets, self.truth = generate(5, days=5)
        write_mirror(self.mirror, samples, buckets,
                     meta={"last_pull_at": T0 + 5 * DAY, "last_pull_result": "ok"})
        self.span = ["--since", "2026-10-05", "--until", iso(self.truth["end"])]

    def test_same_seed_gives_byte_identical_json(self):
        a = self.run_cli("--offline", "--json", "--seed", "7", "--bootstrap", "200", *self.span)
        b = self.run_cli("--offline", "--json", "--seed", "7", "--bootstrap", "200", *self.span)
        c = self.run_cli("--offline", "--json", "--seed", "8", "--bootstrap", "200", *self.span)
        self.assertEqual(a.returncode, 0, a.stderr)
        self.assertEqual(a.stdout.encode(), b.stdout.encode())
        self.assertNotEqual(a.stdout, c.stdout)
        d = json.loads(a.stdout)
        self.assertEqual((d["options"]["seed"], d["options"]["bootstrap"]), (7, 200))
        self.assertEqual(a.stderr, "")

    def test_options_and_aliases(self):
        r = self.run_cli("--offline", "--json", "--from", "2026-10-06", "--to", "2026-10-09T12:00:00Z",
                         "--interval", "30", "--tz", "Europe/Berlin", "--meter", "seven_day",
                         "--account", ACCOUNT, "--bootstrap", "50")
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(r.stdout)["options"]
        self.assertEqual((o["since"], o["until"], o["interval_minutes"], o["tz"], o["account"]),
                         ("2026-10-06T00:00:00Z", "2026-10-09T12:00:00Z", 30, "Europe/Berlin", ACCOUNT))
        r = self.run_cli("--offline", "--meter", "five_hour", *self.span, "--bootstrap", "50")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("meter samples     NONE for five_hour", r.stdout)
        for bad in (["--interval", "7"], ["--interval", "0"], ["--tz", "Mars/Olympus"],
                    ["--since", "yesterday"], ["--since", "1d", "--until", "2d"],
                    ["--bootstrap", "5"], ["--meter", "daily"], ["--account", "nope"],
                    ["--no-such-option"]):
            r = self.run_cli("--offline", *bad)
            self.assertEqual(r.returncode, 2, (bad, r.stdout, r.stderr))
            self.assertEqual(r.stdout, "")

    def test_pulls_first_unless_offline(self):
        r = self.run_cli("--offline", *self.span, "--bootstrap", "50")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("pull", r.stderr)
        self.assertIn("last pull 2026-10-10T00:00:00Z (ok)", r.stdout)
        r = self.run_cli(*self.span, "--bootstrap", "50", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("report: pull: no relay config", r.stderr)
        self.assertIn("reporting from the mirror as it is", r.stderr)
        d = json.loads(r.stdout)                                # stdout stays one JSON object
        self.assertEqual(d["coverage"]["mirror"]["last_pull_result"], "no_relay")

    def test_csv_intervals_option(self):
        out = self.tmp / "intervals.csv"
        r = self.run_cli("--offline", *self.span, "--bootstrap", "50", "--csv-intervals", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"wrote {5 * 24} intervals", r.stderr)
        self.assertEqual(len(out.read_text().splitlines()), 5 * 24 + 1)
        r = self.run_cli("--offline", *self.span, "--csv-intervals", str(self.tmp / "no" / "x.csv"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("claude-limits report: error", r.stderr)

    def test_parse_when(self):
        now = T0 + 10 * DAY
        self.assertEqual(lr.parse_when("28d", now), now - 28 * DAY)
        self.assertEqual(lr.parse_when("6h", now), now - 6 * HOUR)
        self.assertEqual(lr.parse_when("2026-10-06", now), T0 + DAY)
        self.assertEqual(lr.parse_when("2026-10-06T01:00:00+01:00", now), T0 + DAY)
        self.assertEqual(lr.parse_when("now", now), now)
        with self.assertRaises(lr.ReportError):
            lr.parse_when("2026-13-01", now)


class TestPerformance(unittest.TestCase):
    def test_28_days_3_machines_500_replicates(self):
        tmp = Path(tempfile.mkdtemp(prefix="perf-", dir=str(_ISOLATED)))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        samples, buckets, truth = generate(11, days=28, rate=0.045, weights={"cache_write_1h": 1.5},
                                           peak_mult=1.3, alpha=0.02)
        path = tmp / "mirror.sqlite"
        write_mirror(path, samples, buckets)
        t0 = time.monotonic()
        rep = build(path, T0, truth["end"], bootstrap=500)
        text = lr.render_text(rep)
        out = lr.render_json(rep)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 15.0)
        self.assertEqual(rep.data["fits"]["pooled"]["n_days"], 28)
        self.assertTrue(text and out)
        sys.stderr.write(f"\n[55-04 perf] 28 days x 3 machines ({len(buckets)} buckets, {len(samples)}"
                         f" samples), 500 replicates: report built and rendered in {elapsed:.2f} s\n")


if __name__ == "__main__":
    unittest.main()
