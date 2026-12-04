#!/usr/bin/env python3
"""Tests for the plan-meter sampler (task 55-02).

Run: python3 .claude/statusline/test_limits_sampler.py -v
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
SCRIPT = os.path.join(HERE, "statusline.py")

import limits_sampler as ls  # noqa: E402

T0 = 1_800_000_000.0
SAMPLE_KEYS = ["sample_id", "observed_at", "session_key", "account", "fresh", "changed",
               "five_hour_pct", "five_hour_resets_at", "seven_day_pct",
               "seven_day_resets_at", "cc_version"]


def payload(sid="sess-1", api_ms=1000, cost=0.5, seven=41.3, five=12.0, version="2.1.335"):
    rl = {}
    if five is not None:
        rl["five_hour"] = {"used_percentage": five, "resets_at": 1796600000}
    if seven is not None:
        rl["seven_day"] = {"used_percentage": seven, "resets_at": 1796688000}
    p = {"rate_limits": rl, "cost": {"total_api_duration_ms": api_ms, "total_cost_usd": cost},
         "version": version}
    if sid is not None:
        p["session_id"] = sid
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.claude_json = os.path.join(self.tmp.name, "claude.json")
        with open(self.claude_json, "w") as f:
            json.dump({"oauthAccount": {"accountUuid": "uuid-1"}}, f)
        patcher = mock.patch.dict(os.environ, {
            "CLAUDE_LIMITS_STATE_DIR": self.state,
            "CLAUDE_LIMITS_CLAUDE_JSON": self.claude_json,
            "CLAUDE_LIMITS_MACHINE": "testbox",
            "CLAUDE_LIMITS_CLI": os.path.join(self.tmp.name, "no-such-cli"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def obs(self, p, now):
        ls.observe(p, "claude", "subscription", now=now)

    def lines(self):
        path = os.path.join(self.state, "samples.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def session_files(self):
        d = os.path.join(self.state, "sessions")
        return os.listdir(d) if os.path.isdir(d) else []


class TestBaselineAndClassification(Base):
    def test_first_refresh_sets_baseline_only(self):
        self.obs(payload(), T0)
        self.assertEqual(self.lines(), [])
        self.assertEqual(len(self.session_files()), 1)

    def test_idle_session_writes_nothing(self):
        self.obs(payload(), T0)
        sf = os.path.join(self.state, "sessions", self.session_files()[0])
        m = os.stat(sf).st_mtime_ns
        os.utime(sf, ns=(m - 10**9, m - 10**9))
        before = os.stat(sf).st_mtime_ns
        self.obs(payload(), T0 + 30)
        self.assertEqual(self.lines(), [])
        self.assertEqual(os.stat(sf).st_mtime_ns, before)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sampler.json")))

    def test_fresh_unchanged_and_machine_gate(self):
        self.obs(payload(api_ms=1000), T0)
        self.obs(payload(api_ms=2000), T0 + 30)
        rows = self.lines()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["fresh"])
        self.assertFalse(rows[0]["changed"])
        self.obs(payload(api_ms=3000), T0 + 60)       # same values within 300 s
        self.assertEqual(len(self.lines()), 1)
        self.obs(payload(api_ms=4000), T0 + 30 + 299)
        self.assertEqual(len(self.lines()), 1)
        self.obs(payload(api_ms=5000), T0 + 30 + 300)
        self.assertEqual(len(self.lines()), 2)

    def test_cost_growth_alone_is_fresh(self):
        self.obs(payload(cost=0.5), T0)
        self.obs(payload(cost=0.6), T0 + 30)
        self.assertTrue(self.lines()[0]["fresh"])

    def test_changed_without_mark_growth(self):
        self.obs(payload(seven=41.3), T0)
        self.obs(payload(seven=41.4), T0 + 30)
        rows = self.lines()
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["fresh"])
        self.assertTrue(rows[0]["changed"])
        self.assertEqual(rows[0]["seven_day_pct"], 41.4)

    def test_distinct_values_pass_gate_at_once(self):
        self.obs(payload(seven=41.3), T0)
        self.obs(payload(seven=41.4), T0 + 1)
        self.obs(payload(seven=41.5), T0 + 2)
        self.assertEqual(len(self.lines()), 2)

    def test_other_session_with_same_values_is_gated(self):
        self.obs(payload(sid="a", api_ms=1), T0)
        self.obs(payload(sid="b", api_ms=1), T0)
        self.obs(payload(sid="a", api_ms=2), T0 + 10)
        self.obs(payload(sid="b", api_ms=2), T0 + 11)
        self.assertEqual(len(self.lines()), 1)


class TestFields(Base):
    def assertNoSampleState(self):
        # Rev 3: the root registry is written before the rate_limits check, so the
        # state dir may exist; nothing else may be in it.
        names = set(os.listdir(self.state)) if os.path.isdir(self.state) else set()
        self.assertLessEqual(names, {"roots.json", "samples.lock"})

    def _two(self, p1, p2):
        self.obs(p1, T0)
        self.obs(p2, T0 + 30)
        return self.lines()

    def test_ultra_missing_five_hour_records_nulls(self):
        rows = self._two(payload(five=None, api_ms=1), payload(five=None, api_ms=2))
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["five_hour_pct"])
        self.assertIsNone(rows[0]["five_hour_resets_at"])
        self.assertEqual(rows[0]["seven_day_resets_at"], 1796688000)

    def test_missing_rate_limits_inert(self):
        p = payload()
        del p["rate_limits"]
        self.obs(p, T0)
        self.obs(p, T0 + 30)
        self.assertNoSampleState()

    def test_missing_session_id_inert(self):
        self.obs(payload(sid=None), T0)
        self.obs(payload(sid=None, api_ms=9), T0 + 30)
        self.assertNoSampleState()

    def test_non_numeric_pcts_inert(self):
        p = payload(five="x", seven="y")
        self.obs(p, T0)
        self.obs(p, T0 + 30)
        self.assertNoSampleState()
        p = payload(five=True, seven=None)
        self.obs(p, T0)
        self.assertNoSampleState()

    def test_inert_for_other_provider_or_billing(self):
        ls.observe(payload(), "glm", "subscription", now=T0)
        ls.observe(payload(), "claude", "api", now=T0)
        self.assertFalse(os.path.exists(self.state))

    def test_garbage_inputs_do_not_raise(self):
        for bad in (None, [], "x", {"rate_limits": []}, {"rate_limits": {"seven_day": 3}}):
            ls.observe(bad, "claude", "subscription", now=T0)


class TestLineFormat(Base):
    def test_keys_exact_and_account(self):
        self.obs(payload(), T0)
        self.obs(payload(api_ms=2000), T0 + 30)
        row = self.lines()[0]
        self.assertEqual(list(row.keys()), SAMPLE_KEYS)
        import hashlib
        self.assertEqual(row["account"], hashlib.sha256(b"uuid-1").hexdigest()[:12])
        self.assertEqual(row["session_key"], hashlib.sha256(b"sess-1").hexdigest()[:12])
        self.assertEqual(row["observed_at"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T0 + 30)))
        self.assertEqual(row["cc_version"], "2.1.335")
        self.assertEqual(len(row["sample_id"]), 24)

    def test_account_unknown_when_file_missing(self):
        os.environ["CLAUDE_LIMITS_CLAUDE_JSON"] = os.path.join(self.tmp.name, "nope.json")
        self.obs(payload(), T0)
        self.obs(payload(api_ms=2000), T0 + 30)
        self.assertEqual(self.lines()[0]["account"], "unknown")

    def _sample_id(self, sid="sess-1", seven=41.3, t=T0 + 30, machine="testbox"):
        os.environ["CLAUDE_LIMITS_MACHINE"] = machine
        with tempfile.TemporaryDirectory() as d:
            os.environ["CLAUDE_LIMITS_STATE_DIR"] = d
            self.obs(payload(sid=sid, seven=seven, api_ms=1), T0)
            self.obs(payload(sid=sid, seven=seven, api_ms=2), t)
            with open(os.path.join(d, "samples.jsonl")) as f:
                return json.loads(f.readline())["sample_id"]

    def test_sample_id_deterministic_and_input_sensitive(self):
        base = self._sample_id()
        self.assertEqual(base, self._sample_id())
        self.assertNotEqual(base, self._sample_id(sid="sess-2"))
        self.assertNotEqual(base, self._sample_id(seven=42.0))
        self.assertNotEqual(base, self._sample_id(t=T0 + 31))
        self.assertNotEqual(base, self._sample_id(machine="other"))


class TestMarkFreshness(Base):
    def test_decreasing_mark_is_not_fresh(self):
        self.obs(payload(api_ms=5000, cost=0.5), T0)
        self.obs(payload(api_ms=100, cost=0.5), T0 + 30)     # api component down
        self.assertEqual(self.lines(), [])
        self.obs(payload(api_ms=100, cost=0.1), T0 + 60)     # cost component down
        self.assertEqual(self.lines(), [])

    def test_grew_unit(self):
        self.assertTrue(ls._grew(2, 1))
        self.assertFalse(ls._grew(1, 2))
        self.assertFalse(ls._grew(1, 1))
        self.assertFalse(ls._grew(1, None))
        self.assertFalse(ls._grew(None, 1))
        self.assertFalse(ls._grew(True, 0))
        self.assertFalse(ls._grew(2, False))

    def test_previously_missing_component_is_not_fresh(self):
        p = payload(cost=0.5)
        del p["cost"]["total_cost_usd"]
        self.obs(p, T0)
        self.obs(payload(cost=0.5), T0 + 30)      # cost appears, nothing grew
        self.assertEqual(self.lines(), [])


class TestStampAndCli(Base):
    def stub(self):
        cli = os.path.join(self.tmp.name, "stub-cli")
        open(cli, "w").close()
        return cli

    def test_state_dir_without_cli_never_spawns(self):
        del os.environ["CLAUDE_LIMITS_CLI"]
        home = os.path.join(self.tmp.name, "home")
        os.makedirs(os.path.join(home, ".claude", "bin"))
        real = os.path.join(home, ".claude", "bin", "claude-limits")
        open(real, "w").close()
        with mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch("subprocess.Popen") as popen:
            self.obs(payload(), T0)
            self.obs(payload(api_ms=5), T0 + 400)
            self.assertEqual(popen.call_count, 0)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sync.stamp")))

    def test_future_stamp_is_stale(self):
        os.environ["CLAUDE_LIMITS_CLI"] = self.stub()
        os.makedirs(self.state)
        stamp = os.path.join(self.state, "sync.stamp")
        open(stamp, "w").close()
        os.utime(stamp, (T0 + 100000, T0 + 100000))
        with mock.patch("subprocess.Popen") as popen:
            self.obs(payload(), T0)
            self.assertEqual(popen.call_count, 1)
            self.assertEqual(os.stat(stamp).st_mtime, T0)

    def test_slightly_future_stamp_still_suppresses(self):
        os.environ["CLAUDE_LIMITS_CLI"] = self.stub()
        os.makedirs(self.state)
        stamp = os.path.join(self.state, "sync.stamp")
        open(stamp, "w").close()
        os.utime(stamp, (T0 + 30, T0 + 30))
        with mock.patch("subprocess.Popen") as popen:
            self.obs(payload(), T0)
            self.assertEqual(popen.call_count, 0)


class TestLocation(Base):
    """Architecture 2 rev 2: when the module is active without a state-dir override."""

    def fake(self, root, rel):
        d = os.path.join(root, rel)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "limits_sampler.py")

    def test_installed_under_home_with_git_is_active(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".git"))
            f = self.fake(home, ".claude/statusline")
            with mock.patch.dict(os.environ, {"HOME": home}):
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                self.assertTrue(ls._is_installed_copy(f))

    def test_other_path_is_inert(self):
        with tempfile.TemporaryDirectory() as home:
            f = self.fake(home, "elsewhere/statusline")
            with mock.patch.dict(os.environ, {"HOME": home}):
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                self.assertFalse(ls._is_installed_copy(f))

    def test_config_dir_variant(self):
        with tempfile.TemporaryDirectory() as home:
            f = self.fake(home, "cfg/statusline")
            g = self.fake(home, ".claude/statusline")
            with mock.patch.dict(os.environ, {"HOME": home,
                                              "CLAUDE_CONFIG_DIR": os.path.join(home, "cfg")}):
                self.assertTrue(ls._is_installed_copy(f))
                # Rev 3: the shared install is accepted too (second config dir).
                self.assertTrue(ls._is_installed_copy(g))

    def test_symlinked_dir_compares_by_realpath(self):
        with tempfile.TemporaryDirectory() as home:
            real = self.fake(home, "real/statusline")
            os.makedirs(os.path.join(home, ".claude"))
            os.symlink(os.path.join(home, "real", "statusline"),
                       os.path.join(home, ".claude", "statusline"))
            with mock.patch.dict(os.environ, {"HOME": home}):
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                self.assertTrue(ls._is_installed_copy(real))

    def run_copy(self, home, where, extra=None):
        import shutil
        d = os.path.join(home, where)
        os.makedirs(d)
        shutil.copy(os.path.join(HERE, "limits_sampler.py"), d)
        code = ("import sys, json; sys.path.insert(0, %r); import limits_sampler as m;"
                "p=json.loads(sys.stdin.read());"
                "m.observe(p,'claude','subscription',now=1.8e9);"
                "p['cost']['total_api_duration_ms']+=1;"
                "m.observe(p,'claude','subscription',now=1.8e9+30)" % d)
        env = {"PATH": "", "HOME": home, "CLAUDE_LIMITS_CLI": os.path.join(home, "nocli")}
        env.update(extra or {})
        subprocess.run([sys.executable, "-c", code], input=json.dumps(payload()),
                       env=env, capture_output=True, text=True, timeout=30, check=True)
        return os.path.join(home, ".local", "state", "claude-limits", "samples.jsonl")

    def test_simulated_install_with_home_git_samples(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".git"))
            self.assertTrue(os.path.exists(self.run_copy(home, ".claude/statusline")))

    def test_simulated_copy_elsewhere_is_inert(self):
        with tempfile.TemporaryDirectory() as home:
            self.run_copy(home, "other/statusline")
            self.assertFalse(os.path.exists(os.path.join(home, ".local")))

    def test_simulated_config_dir_install_samples(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = os.path.join(home, "cfg")
            path = self.run_copy(home, "cfg/statusline", {"CLAUDE_CONFIG_DIR": cfg})
            self.assertTrue(os.path.exists(path))

    def test_shared_install_active_under_config_dir(self):
        # Rev 3: a second config dir whose statusLine points at ~/.claude/statusline.
        with tempfile.TemporaryDirectory() as home:
            cfg = os.path.join(home, "B")
            path = self.run_copy(home, ".claude/statusline", {"CLAUDE_CONFIG_DIR": cfg})
            self.assertTrue(os.path.exists(path))

    def test_config_dir_own_install_active_under_temp_home(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = os.path.join(home, "B")
            path = self.run_copy(home, "B/statusline", {"CLAUDE_CONFIG_DIR": cfg})
            self.assertTrue(os.path.exists(path))

    def test_copy_in_another_config_dir_is_inert(self):
        with tempfile.TemporaryDirectory() as home:
            self.run_copy(home, "C/statusline", {"CLAUDE_CONFIG_DIR": os.path.join(home, "B")})
            self.assertFalse(os.path.exists(os.path.join(home, ".local")))


class TestLockedGate(Base):
    def test_gate_read_append_and_write_are_under_the_lock(self):
        # A deterministic race is not feasible without threads and sleeps; instead
        # assert the ordering: the lock is held across read, append and rewrite.
        events = []
        real_read, real_append, real_write = ls._read_json, ls._append_sample, ls._write_json_atomic
        class L(ls._Lock):
            def __enter__(s):
                events.append("lock"); return super().__enter__()
            def __exit__(s, *a):
                events.append("unlock"); return super().__exit__(*a)
        def rd(path):
            if path.endswith("sampler.json"): events.append("gate-read")
            return real_read(path)
        def ap(*a):
            events.append("append"); return real_append(*a)
        def wr(path, d):
            if path.endswith("sampler.json"): events.append("gate-write")
            return real_write(path, d)
        self.obs(payload(), T0)
        with mock.patch.object(ls, "_Lock", L), mock.patch.object(ls, "_read_json", rd), \
                mock.patch.object(ls, "_append_sample", ap), \
                mock.patch.object(ls, "_write_json_atomic", wr):
            self.obs(payload(api_ms=2000), T0 + 30)
        i = events.index("lock")
        self.assertEqual(events[i:i + 5], ["lock", "gate-read", "append", "gate-write", "unlock"])
        self.assertEqual(len(self.lines()), 1)


class TestLockedRegistry(Base):
    def test_registry_read_and_write_are_under_the_lock(self):
        # Same ordering check as the gate test: the lock spans the fresh read
        # and the atomic write of roots.json.
        events = []
        real_read, real_write = ls._read_json, ls._write_json_atomic

        class L(ls._Lock):
            def __enter__(s):
                events.append("lock"); return super().__enter__()
            def __exit__(s, *a):
                events.append("unlock"); return super().__exit__(*a)

        def rd(path):
            if path.endswith("roots.json"): events.append("roots-read")
            return real_read(path)

        def wr(path, d):
            if path.endswith("roots.json"): events.append("roots-write")
            return real_write(path, d)

        with mock.patch.object(ls, "_Lock", L), mock.patch.object(ls, "_read_json", rd), \
                mock.patch.object(ls, "_write_json_atomic", wr):
            ls._register_root(self.state, T0)
        self.assertIn("lock", events)
        i = events.index("lock")
        self.assertEqual(events[i:i + 4], ["lock", "roots-read", "roots-write", "unlock"])
        self.assertTrue(os.path.exists(os.path.join(self.state, "roots.json")))


class TestSpawn(Base):
    def make_cli(self):
        cli = os.path.join(self.tmp.name, "stub-cli")
        marker = os.path.join(self.tmp.name, "marker")
        with open(cli, "w") as f:
            f.write("import sys, os\nopen(%r, 'w').write(' '.join(sys.argv[1:]) + '|' + str(os.getsid(0) == os.getpid()))\n" % marker)
        os.environ["CLAUDE_LIMITS_CLI"] = cli
        return cli, marker

    def test_spawn_once_and_stamp(self):
        cli, _ = self.make_cli()
        with mock.patch("subprocess.Popen") as popen:
            self.obs(payload(), T0)
            self.assertEqual(popen.call_count, 1)
            args, kwargs = popen.call_args
            self.assertEqual(args[0], [sys.executable, cli, "sync", "--quiet"])
            self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(kwargs["close_fds"])
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            stamp = os.path.join(self.state, "sync.stamp")
            self.assertEqual(os.stat(stamp).st_mtime, T0)
            self.obs(payload(api_ms=5), T0 + 299)
            self.assertEqual(popen.call_count, 1)
            self.obs(payload(api_ms=6), T0 + 300)
            self.assertEqual(popen.call_count, 2)

    def test_missing_cli_does_not_spawn(self):
        with mock.patch("subprocess.Popen") as popen:
            self.obs(payload(), T0)
            self.assertEqual(popen.call_count, 0)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sync.stamp")))

    def test_real_stub_runs_detached(self):
        cli, marker = self.make_cli()
        self.obs(payload(), time.time())
        def read():
            if not os.path.exists(marker):
                return ""
            with open(marker) as f:
                return f.read()
        for _ in range(100):
            if read():
                break
            time.sleep(0.05)
        self.assertEqual(read(), "sync --quiet|True")


class TestInertRepoCopy(Base):
    def stdin(self):
        return json.dumps(payload(api_ms=1))

    def run_sl(self, home, extra):
        env = {"PATH": "", "HOME": home, "CC_STATUS_PROVIDER": "claude",
               "CC_STATUS_BILLING": "subscription"}
        env.update(extra)
        return subprocess.run([sys.executable, SCRIPT], input=self.stdin(), env=env,
                              capture_output=True, text=True, timeout=30)

    def test_repo_copy_writes_nothing_under_home(self):
        self.assertFalse(ls._INSTALLED)
        with tempfile.TemporaryDirectory() as home:
            self.run_sl(home, {})
            self.run_sl(home, {})
            leaked = [os.path.join(r, f) for r, _, fs in os.walk(home) for f in fs
                      if "claude-limits" in r or "samples" in f or "sync.stamp" in f]
            self.assertEqual(leaked, [])
            self.assertFalse(os.path.exists(os.path.join(home, ".local", "state", "claude-limits")))

    def test_repo_copy_writes_nothing_with_config_dir(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = os.path.join(home, "B")
            os.makedirs(os.path.join(cfg, "statusline"))   # an installed dir that is not this file
            for _ in range(2):
                r = self.run_sl(home, {"CLAUDE_CONFIG_DIR": cfg})
                self.assertEqual(r.returncode, 0)
            leaked = [os.path.join(r_, f) for r_, _, fs in os.walk(home) for f in fs]
            self.assertEqual(leaked, [])
            self.assertFalse(os.path.exists(os.path.join(home, ".local")))

    def test_output_byte_identical(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as st:
            off = self.run_sl(home, {})
            on = self.run_sl(home, {"CLAUDE_LIMITS_STATE_DIR": st,
                                    "CLAUDE_LIMITS_CLI": os.path.join(st, "nope")})
            self.assertEqual(off.returncode, 0)
            self.assertEqual(off.stdout, on.stdout)
            self.assertTrue(off.stdout.strip())
            self.assertTrue(os.listdir(os.path.join(st, "sessions")))  # sampler ran

    def test_output_unchanged_when_module_absent(self):
        # Copy statusline.py alone so `import limits_sampler` fails.
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as home:
            import shutil
            shutil.copy(SCRIPT, os.path.join(d, "statusline.py"))
            shutil.copy(os.path.join(HERE, "pricing.default.json"), d)
            env = {"PATH": "", "HOME": home, "CC_STATUS_PROVIDER": "claude",
                   "CC_STATUS_BILLING": "subscription"}
            absent = subprocess.run([sys.executable, os.path.join(d, "statusline.py")],
                                    input=self.stdin(), env=env, capture_output=True, text=True)
            present = self.run_sl(home, {})
            self.assertEqual(absent.stdout, present.stdout)


class TestErrorsSwallowed(Base):
    def test_unwritable_state_dir(self):
        blocker = os.path.join(self.tmp.name, "file")
        open(blocker, "w").close()
        os.environ["CLAUDE_LIMITS_STATE_DIR"] = os.path.join(blocker, "sub")
        self.obs(payload(), T0)
        self.obs(payload(api_ms=9), T0 + 30)

    def test_corrupt_session_file(self):
        self.obs(payload(), T0)
        sf = os.path.join(self.state, "sessions", self.session_files()[0])
        with open(sf, "w") as f:
            f.write("{not json")
        self.obs(payload(api_ms=9), T0 + 30)
        self.assertEqual(self.lines(), [])          # treated as first sight
        self.obs(payload(api_ms=10), T0 + 60)
        self.assertEqual(len(self.lines()), 1)

    def test_corrupt_sampler_json(self):
        self.obs(payload(), T0)
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "sampler.json"), "w") as f:
            f.write("\x00garbage")
        self.obs(payload(api_ms=2000), T0 + 30)
        self.assertEqual(len(self.lines()), 1)

    def test_statusline_prints_with_broken_state(self):
        blocker = os.path.join(self.tmp.name, "file")
        open(blocker, "w").close()
        env = {"PATH": "", "HOME": self.tmp.name, "CC_STATUS_PROVIDER": "claude",
               "CC_STATUS_BILLING": "subscription",
               "CLAUDE_LIMITS_STATE_DIR": os.path.join(blocker, "x")}
        r = subprocess.run([sys.executable, SCRIPT], input=json.dumps(payload()), env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.strip())
        self.assertEqual(r.stderr, "")


def _two_account_files(case):
    """Two account files (A, B) with different accounts, under the case's temp dir."""
    files = []
    for name, uuid in (("a.json", "uuid-A"), ("b.json", "uuid-B")):
        path = os.path.join(case.tmp.name, name)
        with open(path, "w") as f:
            json.dump({"oauthAccount": {"accountUuid": uuid}}, f)
        files.append(path)
    return files


class TestGatePerAccountFile(Base):
    def switch(self, path):
        os.environ["CLAUDE_LIMITS_CLAUDE_JSON"] = path

    def gate(self):
        with open(os.path.join(self.state, "sampler.json")) as f:
            return json.load(f)

    def test_two_account_files_same_values_both_sampled(self):
        a, b = _two_account_files(self)
        for path, sid in ((a, "a"), (b, "b")):
            self.switch(path)
            self.obs(payload(sid=sid, api_ms=1), T0)
        for path, sid in ((a, "a"), (b, "b")):
            self.switch(path)
            self.obs(payload(sid=sid, api_ms=2), T0 + 10)
        rows = self.lines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({r["account"] for r in rows}), 2)
        self.assertEqual(set(self.gate()), {"by_account_file"})
        self.assertEqual(set(self.gate()["by_account_file"]), {a, b})

    def test_alternating_values_then_identical_refresh_is_suppressed(self):
        a, b = _two_account_files(self)
        for path, sid in ((a, "a"), (b, "b")):
            self.switch(path)
            self.obs(payload(sid=sid, seven=10.0), T0)
        self.switch(a)
        self.obs(payload(sid="a", seven=11.0), T0 + 10)    # A: 11
        self.switch(b)
        self.obs(payload(sid="b", seven=22.0), T0 + 20)    # B: 22
        self.assertEqual(len(self.lines()), 2)
        self.switch(a)
        self.obs(payload(sid="a", seven=11.0, api_ms=2000), T0 + 30)   # identical refresh from A
        self.switch(b)
        self.obs(payload(sid="b", seven=22.0, api_ms=2000), T0 + 40)   # identical refresh from B
        self.assertEqual(len(self.lines()), 2)
        self.assertEqual(set(self.gate()["by_account_file"]), {a, b})

    def test_rewriting_one_entry_keeps_the_others(self):
        a, b = _two_account_files(self)
        os.makedirs(self.state)
        with open(os.path.join(self.state, "sampler.json"), "w") as f:
            json.dump({"by_account_file": {b: {"values": [1, 2, 3, 4], "written_at": 5}}}, f)
        self.switch(a)
        self.obs(payload(), T0)
        self.obs(payload(api_ms=2000), T0 + 30)
        entries = self.gate()["by_account_file"]
        self.assertEqual(entries[b], {"values": [1, 2, 3, 4], "written_at": 5})
        self.assertEqual(entries[a]["written_at"], T0 + 30)

    def test_old_format_reads_as_empty(self):
        self.assertEqual(ls._gate_entries({"values": [12.0, 1, 41.3, 2], "written_at": T0}), {})
        os.makedirs(self.state)
        with open(os.path.join(self.state, "sampler.json"), "w") as f:
            json.dump({"values": [12.0, 1796600000, 41.3, 1796688000], "written_at": T0 + 25}, f)
        self.obs(payload(), T0)
        self.obs(payload(api_ms=2000), T0 + 30)       # same values, within 300 s of the old entry
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(set(self.gate()), {"by_account_file"})

    def test_corrupt_or_odd_gate_is_swallowed(self):
        for junk in ("\x00garbage", "[]", json.dumps({"by_account_file": [1]}), "null"):
            with self.subTest(junk=junk):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                os.environ["CLAUDE_LIMITS_STATE_DIR"] = os.path.join(tmp.name, "s")
                os.makedirs(os.environ["CLAUDE_LIMITS_STATE_DIR"])
                with open(os.path.join(os.environ["CLAUDE_LIMITS_STATE_DIR"], "sampler.json"), "w") as f:
                    f.write(junk)
                self.state = os.environ["CLAUDE_LIMITS_STATE_DIR"]
                self.obs(payload(), T0)
                self.obs(payload(api_ms=2000), T0 + 30)
                self.assertEqual(len(self.lines()), 1)

    def test_gate_does_not_read_the_account_file(self):
        # A suppressed refresh must not open .claude.json (225 KB on h02).
        self.obs(payload(), T0)
        self.obs(payload(api_ms=2000), T0 + 30)
        real_open = open
        opened = []
        def spy(path, *a, **k):
            opened.append(str(path))
            return real_open(path, *a, **k)
        with mock.patch("builtins.open", spy):
            self.obs(payload(api_ms=3000), T0 + 60)
        self.assertEqual(len(self.lines()), 1)
        self.assertNotIn(self.claude_json, opened)


class TestRootRegistration(Base):
    def setUp(self):
        super().setUp()
        self.projects = os.path.join(self.tmp.name, "projects")
        os.environ["CLAUDE_LIMITS_PROJECTS_DIR"] = self.projects
        self.roots_path = os.path.join(self.state, "roots.json")

    def roots(self):
        with open(self.roots_path) as f:
            return json.load(f)["roots"]

    def test_first_refresh_without_rate_limits_registers_the_pair(self):
        p = payload()
        del p["rate_limits"]
        self.obs(p, T0)
        self.assertEqual(self.roots(), [{"projects_dir": self.projects,
                                         "account_file": self.claude_json, "last_seen": T0}])
        self.assertEqual(self.lines(), [])

    def test_paths_follow_config_dir_without_overrides(self):
        cfg = os.path.join(self.tmp.name, "B")
        del os.environ["CLAUDE_LIMITS_PROJECTS_DIR"]
        del os.environ["CLAUDE_LIMITS_CLAUDE_JSON"]
        os.environ["CLAUDE_CONFIG_DIR"] = cfg
        self.obs(payload(), T0)
        self.assertEqual(self.roots()[0]["projects_dir"], os.path.join(cfg, "projects"))
        self.assertEqual(self.roots()[0]["account_file"], os.path.join(cfg, ".claude.json"))

    def test_second_refresh_within_a_day_does_not_rewrite(self):
        self.obs(payload(), T0)
        m = os.stat(self.roots_path).st_mtime_ns
        os.utime(self.roots_path, ns=(m - 10**9, m - 10**9))
        before = os.stat(self.roots_path).st_mtime_ns
        self.obs(payload(api_ms=2), T0 + 86400 - 1)
        self.assertEqual(os.stat(self.roots_path).st_mtime_ns, before)
        self.assertEqual(self.roots()[0]["last_seen"], T0)

    def test_after_a_day_last_seen_is_refreshed(self):
        self.obs(payload(), T0)
        self.obs(payload(api_ms=2), T0 + 86400 + 1)
        self.assertEqual(len(self.roots()), 1)
        self.assertEqual(self.roots()[0]["last_seen"], T0 + 86401)

    def test_two_pairs_back_to_back_both_survive(self):
        a, b = _two_account_files(self)
        os.environ["CLAUDE_LIMITS_CLAUDE_JSON"] = a
        self.obs(payload(sid="a"), T0)
        os.environ["CLAUDE_LIMITS_CLAUDE_JSON"] = b
        os.environ["CLAUDE_LIMITS_PROJECTS_DIR"] = self.projects + "-b"
        self.obs(payload(sid="b"), T0 + 1)
        self.assertEqual({(r["projects_dir"], r["account_file"]) for r in self.roots()},
                         {(self.projects, a), (self.projects + "-b", b)})

    def test_corrupt_registry_is_rewritten_and_raises_nothing(self):
        for junk in ("\x00garbage", "[]", json.dumps({"roots": "x"}),
                     json.dumps({"roots": [{"projects_dir": 1}]})):
            with self.subTest(junk=junk):
                os.makedirs(self.state, exist_ok=True)
                with open(self.roots_path, "w") as f:
                    f.write(junk)
                self.obs(payload(), T0)
                self.assertEqual([r["projects_dir"] for r in self.roots()], [self.projects])

    def test_unwritable_state_dir_raises_nothing(self):
        blocker = os.path.join(self.tmp.name, "file")
        open(blocker, "w").close()
        os.environ["CLAUDE_LIMITS_STATE_DIR"] = os.path.join(blocker, "sub")
        self.obs(payload(), T0)

    def test_roots_registered_before_the_session_check_but_not_for_other_providers(self):
        ls.observe(payload(), "claude", "api", now=T0)
        ls.observe(payload(), "glm", "subscription", now=T0)
        self.assertFalse(os.path.exists(self.roots_path))
        ls.observe("not a dict", "claude", "subscription", now=T0)   # never raises


class TestBudget(Base):
    N = 1000
    BOUND_MS = 10.0   # generous; the spec target is 2 ms / 5 ms, measured and printed below

    def test_common_case_budget(self):
        # The registry is present: roots.json is read on every call (rev 3).
        stamp_dir = self.state
        os.makedirs(stamp_dir)
        open(os.path.join(stamp_dir, "sync.stamp"), "w").close()
        self.obs(payload(), time.time())
        self.assertTrue(os.path.exists(os.path.join(self.state, "roots.json")))
        p = payload()
        start = time.perf_counter()
        for i in range(self.N):
            ls.observe(p, "claude", "subscription", now=time.time())
        per = (time.perf_counter() - start) / self.N * 1000
        print(f"\n[budget] common case (no write, no spawn): {per:.3f} ms/call (target 2 ms)")
        self.assertLess(per, self.BOUND_MS)

    def test_write_case_budget(self):
        open_stamp = os.path.join(self.state, "sync.stamp")
        os.makedirs(self.state)
        open(open_stamp, "w").close()
        self.obs(payload(seven=0.0), T0)
        start = time.perf_counter()
        for i in range(1, self.N + 1):
            ls.observe(payload(seven=float(i) / 10), "claude", "subscription", now=T0 + i)
        per = (time.perf_counter() - start) / self.N * 1000
        self.assertEqual(len(self.lines()), self.N)
        print(f"\n[budget] write case (session + sample + gate): {per:.3f} ms/call (target 5 ms)")
        self.assertLess(per, self.BOUND_MS)


if __name__ == "__main__":
    unittest.main()
