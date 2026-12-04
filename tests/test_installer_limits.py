#!/usr/bin/env python3
"""
Installer tests for the `limits` feature (epic 55, task 55-05).

Every run uses a sandboxed HOME. `claude` is never reached: CLAUDE_BIN points
at a path that does not exist, so the agent-rows step reports "not found".
Most runs set CLAUDE_INSTALL_NO_EXTERNAL=1; the symlink tests set it to 0 so
that ext_symlink_add really creates the link, which is safe because the link
lives under the sandbox HOME and the selection contains only statusline and
limits (neither touches cron, systemd, tmux or a shell profile).

Pinned rule for an unmet `requires`: the installer PROMOTES the prerequisite.
`--only limits` installs `statusline` too, and says so ("Promoted prerequisite").

Run this module alone:
    python3 tests/run_all_tests.py --module installer_limits
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO / "install.sh"


class LimitsInstallerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="claude-hooks-limits-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.addCleanup(shutil.rmtree, str(self.root), True)

    # ----- helpers -----
    def install(self, *args, no_external="1", on_path=False):
        path = os.environ.get("PATH", "")
        if on_path:
            path = f"{self.home / '.local' / 'bin'}:{path}"
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": path,
            "CLAUDE_INSTALL_NO_EXTERNAL": no_external,
            "CLAUDE_INSTALL_ASSUME_TTY": "0",
            "CLAUDE_BIN": str(self.root / "no-such-claude"),
        }
        env.pop("CLAUDE_CONFIG_DIR", None)
        return subprocess.run(["bash", str(INSTALL_SH), *args], capture_output=True,
                              text=True, cwd=str(REPO), env=env, timeout=180)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, r.stdout[-1500:] + r.stderr[-1500:])
        return r

    @property
    def paths(self):
        return {
            "sampler": self.home / ".claude" / "statusline" / "limits_sampler.py",
            "cli": self.home / ".claude" / "bin" / "claude-limits",
            "lib": self.home / ".claude" / "hooks" / "limits_lib.py",
            "report": self.home / ".claude" / "hooks" / "limits_report.py",
            "statusline": self.home / ".claude" / "statusline" / "statusline.py",
        }

    def snapshot(self):
        out = {}
        for name, p in self.paths.items():
            if p.exists():
                out[name] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        return out

    def mkbin(self):
        (self.home / ".local" / "bin").mkdir(parents=True)

    def manifest(self):
        return json.loads((self.home / ".claude" / "install-manifest.json").read_text())


class TestLimitsInstall(LimitsInstallerTest):
    def test_installs_all_paths_and_symlink(self):
        self.mkbin()
        r = self.ok(self.install("--only", "statusline,limits", "--yes",
                                 no_external="0", on_path=True))
        for name, p in self.paths.items():
            self.assertTrue(p.is_file(), f"{name} missing: {p}")
        self.assertTrue(os.access(self.paths["cli"], os.X_OK))
        link = self.home / ".local" / "bin" / "claude-limits"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), self.paths["cli"].resolve())
        self.assertIn("claude-limits status", r.stdout + r.stderr)
        self.assertEqual(self.manifest()["features"]["limits"]["state"], "installed")

    def test_second_identical_run_changes_no_content(self):
        self.mkbin()
        args = ("--only", "statusline,limits", "--yes")
        self.ok(self.install(*args, no_external="0", on_path=True))
        before = self.snapshot()
        self.ok(self.install(*args, no_external="0", on_path=True))
        after = self.snapshot()
        self.assertEqual(set(before), set(after))
        for name in before:
            self.assertEqual(before[name][0], after[name][0], f"{name} content changed")
        link = self.home / ".local" / "bin" / "claude-limits"
        self.assertEqual(link.resolve(), self.paths["cli"].resolve())

    def test_installed_files_match_the_checkout(self):
        self.ok(self.install("--only", "statusline,limits", "--yes"))
        src = {
            "sampler": REPO / ".claude" / "statusline" / "limits_sampler.py",
            "cli": REPO / ".claude" / "bin" / "claude-limits",
            "lib": REPO / ".claude" / "hooks" / "limits_lib.py",
            "report": REPO / ".claude" / "hooks" / "limits_report.py",
        }
        for name, s in src.items():
            self.assertEqual(self.paths[name].read_bytes(), s.read_bytes(), name)

    def test_no_symlink_when_local_bin_missing_or_off_path(self):
        self.ok(self.install("--only", "statusline,limits", "--yes", no_external="0"))
        self.assertFalse((self.home / ".local" / "bin" / "claude-limits").exists())
        self.assertTrue(self.paths["cli"].is_file())
        # exists but not on PATH
        self.mkbin()
        self.ok(self.install("--only", "statusline,limits", "--yes", no_external="0"))
        self.assertFalse((self.home / ".local" / "bin" / "claude-limits").is_symlink())

    def test_unmet_requires_promotes_statusline(self):
        """The installer's existing rule: a missing prerequisite is promoted, not refused."""
        r = self.ok(self.install("--only", "limits", "--yes"))
        out = r.stdout + r.stderr
        self.assertIn("Promoted prerequisite: statusline (required by limits)", out)
        self.assertTrue(self.paths["statusline"].is_file())
        self.assertTrue(self.paths["cli"].is_file())
        feats = self.manifest()["features"]
        self.assertEqual(feats["statusline"]["state"], "installed")
        self.assertEqual(feats["limits"]["state"], "installed")

    def test_installer_import_check_covers_the_modules(self):
        r = self.ok(self.install("--only", "limits", "--yes"))
        self.assertIn("Hook modules are working correctly", r.stdout + r.stderr)
        self.assertTrue(self.paths["lib"].is_file() and self.paths["report"].is_file())

    def test_probe(self):
        self.assertNotEqual(self.install("--probe", "limits").returncode, 0)
        self.ok(self.install("--only", "limits", "--yes"))
        self.assertEqual(self.install("--probe", "limits").returncode, 0)


class TestLimitsUninstall(LimitsInstallerTest):
    def test_uninstall_removes_files_and_symlink_keeps_state(self):
        self.mkbin()
        self.ok(self.install("--only", "statusline,limits", "--yes",
                             no_external="0", on_path=True))
        state = self.home / ".local" / "state" / "claude-limits"
        state.mkdir(parents=True)
        (state / "marker").write_text("keep me")
        r = self.ok(self.install("--uninstall", "limits", no_external="0", on_path=True))
        for name in ("sampler", "cli", "lib", "report"):
            self.assertFalse(self.paths[name].exists(), name)
        self.assertFalse((self.home / ".local" / "bin" / "claude-limits").is_symlink())
        self.assertFalse((self.home / ".local" / "bin" / "claude-limits").exists())
        self.assertEqual((state / "marker").read_text(), "keep me")
        self.assertIn("claude-limits/ left in place", r.stdout + r.stderr)
        # the statusline feature is untouched
        self.assertTrue(self.paths["statusline"].is_file())


class TestLimitsManifest(LimitsInstallerTest):
    """A manifest recorded before `limits` existed, with several features in mixed states."""

    INSTALLED = ("statusline", "claude-history", "profiles")
    SKIPPED = ("questions",)

    def _old_manifest_home(self):
        self.ok(self.install("--only", ",".join(self.INSTALLED), "--yes"))
        mpath = self.home / ".claude" / "install-manifest.json"
        m = json.loads(mpath.read_text())
        m["features"].pop("limits", None)   # a manifest that predates the feature
        for fid in self.SKIPPED:
            m["features"][fid]["state"] = "skipped"   # already skipped by --only; make it explicit
        mpath.write_text(json.dumps(m))
        feats = self.manifest()["features"]
        for fid in self.INSTALLED:
            self.assertEqual(feats[fid]["state"], "installed", fid)
        for fid in self.SKIPPED:
            self.assertEqual(feats[fid]["state"], "skipped", fid)
        self.assertNotIn("limits", feats)

    def _others(self):
        """Recorded state of every feature but limits, plus the content of every file
        under HOME except the manifest and timestamped backups and bytecode caches (the manifest legitimately gains the limits entry)."""
        # `state` and sub-option choices; `at`/artifact stamps legitimately move on a replay
        feats = {k: (v.get("state"), v.get("options"))
                 for k, v in self.manifest()["features"].items() if k != "limits"}
        files = {}
        for p in sorted(self.home.rglob("*")):
            if (p.is_file() and p.name != "install-manifest.json"
                    and not {"backups", "__pycache__"} & set(p.relative_to(self.home).parts)):
                files[str(p.relative_to(self.home))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return feats, files

    def _assert_others_unchanged(self, before):
        feats, files = self._others()
        b_feats, b_files = before
        self.assertEqual(feats, b_feats, "another feature's recorded state changed")
        for fid in self.INSTALLED:
            self.assertEqual(feats[fid][0], "installed", fid)
        for fid in self.SKIPPED:
            self.assertEqual(feats[fid][0], "skipped", fid)
        # nothing that was there changed, and the only new files belong to limits
        for rel, digest in b_files.items():
            self.assertEqual(files.get(rel), digest, f"{rel} changed or vanished")
        for rel in set(files) - set(b_files):
            self.assertIn("limits", rel, f"unexpected new file {rel}")

    def _skipped_not_installed(self):
        for fid in self.SKIPPED:
            self.assertNotEqual(self.install("--probe", fid).returncode, 0, fid)
        self.assertFalse((self.home / ".claude" / "bin" / "claude-questions").exists())

    def test_replay_offers_but_does_not_install(self):
        self._old_manifest_home()
        before = self._others()
        r = self.ok(self.install("--yes"))
        out = r.stdout + r.stderr
        self.assertIn("Newly-offered features", out)
        self.assertIn("limits  (default: install)", out)
        self.assertIn("--yes --with limits", out)
        self.assertFalse(self.paths["cli"].exists())
        self.assertFalse(self.paths["sampler"].exists())
        self.assertNotEqual(self.install("--probe", "limits").returncode, 0)
        self.assertNotEqual(self.manifest()["features"].get("limits", {}).get("state"), "installed")
        self._assert_others_unchanged(before)
        self._skipped_not_installed()

    def test_with_limits_installs_it(self):
        self._old_manifest_home()
        before = self._others()
        self.ok(self.install("--yes", "--with", "limits"))
        self.assertTrue(self.paths["cli"].is_file())
        self.assertTrue(self.paths["sampler"].is_file())
        self.assertEqual(self.manifest()["features"]["limits"]["state"], "installed")
        self._assert_others_unchanged(before)
        self._skipped_not_installed()


class TestLimitsListAndDryRun(LimitsInstallerTest):
    def test_list_shows_limits_between_history_and_questions(self):
        out = self.ok(self.install("--list")).stdout
        self.assertIn("limits", out)
        names = [line.split()[0] for line in out.splitlines() if line.strip()]
        self.assertLess(names.index("claude-history"), names.index("limits"))
        self.assertLess(names.index("limits"), names.index("questions"))
        self.assertIn("~/.local/bin/claude-limits", out)

    def test_dry_run_shows_it_and_writes_nothing(self):
        r = self.ok(self.install("--dry-run", "--only", "limits"))
        out = r.stdout + r.stderr
        self.assertIn("Plan-limits tracking", out)
        self.assertIn("~/.local/bin/claude-limits", out)
        self.assertFalse((self.home / ".claude" / "bin").exists())
        self.assertFalse((self.home / ".claude" / "statusline").exists())


# The sampler runs the CLI as `python <cli> sync --quiet`, so the stub is Python.
STUB_CLI = (
    "import os, sys\n"
    "open(os.environ['CLAUDE_LIMITS_TEST_MARKER'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
)


class TestInstalledSamplerIsActive(LimitsInstallerTest):
    """The one test that proves the installed copy is not inert (architecture §2, rev 2)."""

    def run_statusline(self, api_ms, stub):
        payload = {
            "session_id": "installer-test-session",
            "version": "2.1.335",
            "cost": {"total_api_duration_ms": api_ms, "total_cost_usd": 0.5},
            "rate_limits": {
                "seven_day": {"used_percentage": 41.3, "resets_at": 1796688000},
                "five_hour": {"used_percentage": 12.0, "resets_at": 1796600000},
            },
        }
        env = {
            "PATH": "",
            "HOME": str(self.home),
            "CC_STATUS_PROVIDER": "claude",
            "CC_STATUS_BILLING": "subscription",
            "CLAUDE_LIMITS_CLI": str(stub),
            "CLAUDE_LIMITS_TEST_MARKER": str(self.root / "stub-calls"),
            "CLAUDE_LIMITS_MACHINE": "testbox",
        }
        return subprocess.run([sys.executable, str(self.paths["statusline"])],
                              input=json.dumps(payload), env=env, capture_output=True,
                              text=True, timeout=30)

    def test_installed_statusline_writes_a_sample(self):
        self.ok(self.install("--only", "statusline,limits", "--yes"))
        stub = self.root / "stub-cli"
        stub.write_text(STUB_CLI)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        samples = self.home / ".local" / "state" / "claude-limits" / "samples.jsonl"

        first = self.run_statusline(1000, stub)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse(samples.exists(), "first sight sets the baseline only")
        second = self.run_statusline(2500, stub)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)

        lines = samples.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertTrue(row["fresh"])
        self.assertEqual(row["seven_day_pct"], 41.3)
        self.assertEqual(row["five_hour_pct"], 12.0)

        # the sync spawn went to the stub, detached; wait for its marker
        marker = self.root / "stub-calls"
        for _ in range(100):
            if marker.exists() and marker.read_text().strip():
                break
            time.sleep(0.05)
        self.assertEqual(marker.read_text().strip(), "sync --quiet")

    def test_without_the_sampler_next_to_it_the_statusline_writes_no_state(self):
        """Same installed statusline.py, same payloads; only the sampler file differs."""
        self.ok(self.install("--only", "statusline,limits", "--yes"))
        stub = self.root / "stub-cli"
        stub.write_text(STUB_CLI)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        state = self.home / ".local" / "state" / "claude-limits"
        marker = self.root / "stub-calls"

        away = self.root / "sampler-elsewhere.py"
        shutil.move(str(self.paths["sampler"]), str(away))
        a1 = self.run_statusline(1000, stub)
        a2 = self.run_statusline(2500, stub)
        self.assertEqual((a1.returncode, a2.returncode), (0, 0), a1.stderr + a2.stderr)
        time.sleep(0.3)
        self.assertFalse(state.exists(), "no sampler next to statusline.py, so no state")
        self.assertFalse(marker.exists(), "and no sync spawn")

        shutil.move(str(away), str(self.paths["sampler"]))
        b1 = self.run_statusline(1000, stub)
        b2 = self.run_statusline(2500, stub)
        self.assertEqual((b1.returncode, b2.returncode), (0, 0), b1.stderr + b2.stderr)
        self.assertTrue((state / "samples.jsonl").exists(), "control: with it, a sample is written")
        # The status line itself is identical either way. The reset countdowns read the real clock
        # against fixed resets_at values, so a1 and b1 can straddle a minute tick: mask the clock
        # readings only (h:mm and "in Nd"), and compare everything else exactly.
        def steady(out: str) -> str:
            return re.sub(r"\b\d+d\b", "<d>", re.sub(r"\b\d+:\d{2}\b", "<h:mm>", out))

        self.assertEqual(steady(a1.stdout), steady(b1.stdout))
        self.assertEqual(steady(a2.stdout), steady(b2.stdout))


if __name__ == "__main__":
    unittest.main()
