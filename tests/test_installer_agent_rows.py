#!/usr/bin/env python3
"""
Installer tests for the agent-rows mod (epic 54, task 54-03) and session-hud.

install.sh's statusline feature installs the checkout's `agent-rows` and
`session-hud` plugins through `claude plugin ...`, after the settings write, and
retires the old `subagentStatusLine` key and `subagent.py`.

Safety: every run uses a sandboxed HOME and a stub standing in for `claude`
(the CLAUDE_BIN seam). No test path can reach the real claude binary:
  * CLAUDE_BIN is always set explicitly (the stub, or a path that does not exist);
  * a tripwire `claude` is first on PATH and records any call that gets past
    CLAUDE_BIN, and every test asserts the tripwire stayed silent.

The stub keeps marketplace/plugin state in a directory, mutates it on
add/install/remove/uninstall, and logs every call with whether the sandbox's
settings.json already lacked `subagentStatusLine` and already had `statusLine`
(the marker of the settings write) at that moment.

The `list --json` shapes mirror claude 2.1.332:
  marketplace list --json  [{"name", "source": "directory", "path", "installLocation"}]
  plugin list --json       [{"id": "name@marketplace", "scope", "enabled", ...}]

Run this module alone:
    python3 tests/run_all_tests.py --module installer_agent_rows
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO / "install.sh"

STUB = r'''#!/usr/bin/env python3
import json, os, sys
state = os.environ["CLAUDE_STUB_DIR"]
argv = sys.argv[1:]
try:
    s = json.load(open(os.path.join(os.environ["HOME"], ".claude", "settings.json")))
except Exception:
    s = {}
with open(os.path.join(state, "calls.jsonl"), "a") as f:
    f.write(json.dumps({
        "argv": argv,
        "no_subagent_key": "subagentStatusLine" not in s,
        "settings_written": "statusLine" in s,
    }) + "\n")

def load(name):
    return json.load(open(os.path.join(state, name)))

def save(name, data):
    json.dump(data, open(os.path.join(state, name), "w"))

if os.path.exists(os.path.join(state, "garbage")) and argv[-1] == "--json" \
        and open(os.path.join(state, "garbage")).read().strip() == " ".join(argv[:-1]):
    print("this is not json")
    sys.exit(0)
if os.path.exists(os.path.join(state, "fail")) and argv[:3] == ["plugin", "marketplace", "add"]:
    print("boom", file=sys.stderr)
    sys.exit(1)
if argv[:3] == ["plugin", "marketplace", "list"]:
    print(json.dumps(load("mkts.json")))
elif argv[:2] == ["plugin", "list"]:
    print(json.dumps(load("plugins.json")))
elif argv[:3] == ["plugin", "marketplace", "add"]:
    m = load("mkts.json")
    m.append({"name": "claude-hooks", "source": "directory", "path": argv[3],
              "installLocation": argv[3]})
    save("mkts.json", m)
    print(json.dumps({"command": "marketplace-add", "outcome": "ok"}))
elif argv[:3] == ["plugin", "marketplace", "remove"]:
    save("mkts.json", [x for x in load("mkts.json") if x["name"] != argv[3]])
    save("plugins.json", [x for x in load("plugins.json")
                          if not x["id"].endswith("@" + argv[3])])
elif argv[:2] == ["plugin", "install"]:
    p = load("plugins.json")
    p.append({"id": argv[2], "scope": "user", "enabled": True})
    save("plugins.json", p)
elif argv[:2] == ["plugin", "uninstall"]:
    save("plugins.json", [x for x in load("plugins.json") if x["id"] != argv[2]])
else:
    print("stub: unexpected argv %r" % (argv,), file=sys.stderr)
    sys.exit(2)
'''

INSTALL_MODS = [["plugin", "install", f"{mod}@claude-hooks", "--scope", "user"]
                for mod in ("agent-rows", "session-hud")]
LIST_ARGV = (["plugin", "marketplace", "list", "--json"], ["plugin", "list", "--json"])
OLD_SETTING = {"type": "command", "command": "python3 ~/.claude/statusline/subagent.py"}


class AgentRowsInstallerTest(unittest.TestCase):
    def setUp(self):
        self.assertIn("CLAUDE_INSTALL_NO_EXTERNAL", os.environ)
        self.root = Path(tempfile.mkdtemp(prefix="claude-hooks-agent-rows-"))
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.state = self.root / "stub-state"
        self.state.mkdir()
        self.stub = self.root / "bin" / "claude-stub"
        self.stub.parent.mkdir()
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        # Tripwire: a `claude` on PATH that must never run.
        self.tripwire_log = self.root / "tripwire.log"
        trip_dir = self.root / "trip-bin"
        trip_dir.mkdir()
        trip = trip_dir / "claude"
        trip.write_text(f'#!/bin/sh\necho "$@" >> "{self.tripwire_log}"\nexit 97\n')
        trip.chmod(0o755)
        self.path = f"{trip_dir}:{os.environ.get('PATH', '')}"
        self.set_state([], [])

    def tearDown(self):
        shutil.rmtree(str(self.root), ignore_errors=True)
        self.assertFalse(self.tripwire_log.exists(),
                         "a test path reached `claude` on PATH, bypassing CLAUDE_BIN")

    # ----- helpers -----
    def set_state(self, marketplaces, plugins):
        (self.state / "mkts.json").write_text(json.dumps(marketplaces))
        (self.state / "plugins.json").write_text(json.dumps(plugins))

    def seed_old_install(self):
        (self.home / ".claude" / "settings.json").write_text(json.dumps(
            {"subagentStatusLine": OLD_SETTING, "model": "keep-me"}))
        sl = self.home / ".claude" / "statusline"
        sl.mkdir(parents=True, exist_ok=True)
        (sl / "subagent.py").write_text("# old\n")

    def install(self, *args, claude_bin=None, script=None):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": self.path,
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_ASSUME_TTY": "0",
            "CLAUDE_BIN": claude_bin or str(self.stub),
            "CLAUDE_STUB_DIR": str(self.state),
        }
        args = args or ("--only", "statusline", "--yes")
        return subprocess.run(["bash", str(script or INSTALL_SH), *args], capture_output=True,
                              text=True, cwd=str(REPO), env=env, timeout=120)

    def calls(self):
        p = self.state / "calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines()]

    def argvs(self):
        return [c["argv"] for c in self.calls()]

    def changing(self):
        return [a for a in self.argvs() if a not in LIST_ARGV]

    def settings(self):
        return json.loads((self.home / ".claude" / "settings.json").read_text())

    def clear_calls(self):
        (self.state / "calls.jsonl").unlink(missing_ok=True)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, r.stdout[-800:] + r.stderr[-800:])
        return r


class TestAgentRowsInstall(AgentRowsInstallerTest):
    def test_fresh_install(self):
        r = self.ok(self.install())
        self.assertEqual(self.argvs(), [
            ["plugin", "marketplace", "list", "--json"],
            ["plugin", "marketplace", "add", str(REPO), "--scope", "user"],
            ["plugin", "list", "--json"],
            *INSTALL_MODS,
        ])
        self.assertNotIn("subagentStatusLine", self.settings())
        self.assertIn("statusLine", self.settings())
        self.assertIn("Claude Code mods (agent-rows session-hud): installed", r.stdout)
        self.assertFalse((self.home / ".claude" / "statusline" / "subagent.py").exists())

    def test_reinstall_changes_nothing(self):
        self.ok(self.install())
        self.clear_calls()
        r = self.ok(self.install())
        self.assertEqual(self.changing(), [], "second install must not add or install")
        self.assertEqual(self.argvs(), list(LIST_ARGV[:1]) + list(LIST_ARGV[1:]))
        self.assertIn("installed", r.stdout)

    def test_yes_replay_of_the_manifest_covers_the_mod(self):
        """R3: a recorded statusline selection, replayed by a bare --yes, installs the mod."""
        self.ok(self.install())  # records the manifest
        self.set_state([], [])
        self.clear_calls()
        self.ok(self.install("--yes"))
        self.assertEqual(self.argvs()[-2:], INSTALL_MODS)

    def test_moved_checkout_removes_then_adds(self):
        self.set_state(
            [{"name": "claude-hooks", "source": "directory", "path": "/old/checkout",
              "installLocation": "/old/checkout"}],
            [{"id": "agent-rows@claude-hooks", "scope": "user", "enabled": True}])
        self.ok(self.install())
        self.assertEqual(self.changing(), [
            ["plugin", "marketplace", "remove", "claude-hooks"],
            ["plugin", "marketplace", "add", str(REPO), "--scope", "user"],
            # removing the marketplace took its plugin with it, so it is reinstalled
            *INSTALL_MODS,
        ])
        mk = json.loads((self.state / "mkts.json").read_text())
        self.assertEqual([m["path"] for m in mk], [str(REPO)])

    def test_marketplace_present_plugin_missing_installs_only_the_plugin(self):
        self.set_state([{"name": "claude-hooks", "source": "directory", "path": str(REPO),
                         "installLocation": str(REPO)}], [])
        self.ok(self.install())
        self.assertEqual(self.changing(), INSTALL_MODS)

    def test_only_the_missing_mod_is_installed(self):
        """An install from before session-hud gains it, and agent-rows is left alone."""
        self.set_state(self._mkt(str(REPO)), self._plugin()[:1])
        self.ok(self.install())
        self.assertEqual(self.changing(), INSTALL_MODS[1:])

    def _mkt(self, path):
        return [{"name": "claude-hooks", "source": "directory", "path": path,
                 "installLocation": path}]

    def _plugin(self):
        return [{"id": f"{mod}@claude-hooks", "scope": "user", "enabled": True}
                for mod in ("agent-rows", "session-hud")]

    def test_symlinked_checkout_matching_resolved_stored_path_is_not_churned(self):
        link = self.root / "link-to-repo"
        link.symlink_to(REPO)
        self.set_state(self._mkt(str(REPO)), self._plugin())
        self.ok(self.install(script=link / "install.sh"))
        self.assertEqual(self.changing(), [])

    def test_stored_symlink_path_matching_resolved_checkout_is_not_churned(self):
        link = self.root / "link-to-repo"
        link.symlink_to(REPO)
        self.set_state(self._mkt(str(link)), self._plugin())
        self.ok(self.install())
        self.assertEqual(self.changing(), [])

    def test_trailing_slash_in_stored_path_is_not_churned(self):
        self.set_state(self._mkt(str(REPO) + "/"), self._plugin())
        self.ok(self.install())
        self.assertEqual(self.changing(), [])

    def test_unreadable_marketplace_list_warns_and_changes_nothing(self):
        (self.state / "garbage").write_text("plugin marketplace list")
        r = self.ok(self.install())
        self.assertIn("Could not read 'claude plugin marketplace list --json'", r.stdout)
        self.assertEqual(self.changing(), [])
        self.assertIn("not installed (marketplace list failed)", r.stdout)

    def test_unreadable_plugin_list_warns_and_changes_nothing(self):
        self.set_state(self._mkt(str(REPO)), [])
        (self.state / "garbage").write_text("plugin list")
        r = self.ok(self.install())
        self.assertIn("Could not read 'claude plugin list --json'", r.stdout)
        self.assertEqual(self.changing(), [])

    def test_claude_missing_warns_and_install_succeeds(self):
        self.seed_old_install()
        r = self.ok(self.install(claude_bin=str(self.root / "no-such-claude")))
        self.assertIn("claude CLI not found", r.stdout)
        self.assertIn("not installed (claude CLI not found)", r.stdout)
        self.assertEqual(self.calls(), [])
        self.assertNotIn("subagentStatusLine", self.settings())
        self.assertIn("statusLine", self.settings())

    def test_failed_plugin_call_warns_and_keeps_the_settings(self):
        self.seed_old_install()
        (self.state / "fail").write_text("")
        r = self.ok(self.install())
        self.assertIn("failed", r.stdout)
        self.assertIn("not installed (a claude plugin call failed", r.stdout)
        self.assertNotIn("subagentStatusLine", self.settings())
        self.assertEqual(self.settings()["model"], "keep-me")

    def test_migration_removes_old_key_and_script(self):
        self.seed_old_install()
        self.ok(self.install())
        s = self.settings()
        self.assertNotIn("subagentStatusLine", s)
        self.assertEqual(s["model"], "keep-me")
        self.assertFalse((self.home / ".claude" / "statusline" / "subagent.py").exists())
        self.assertTrue((self.home / ".claude" / "statusline" / "statusline.py").exists())

    def test_key_removed_even_when_statusline_is_not_selected(self):
        self.seed_old_install()
        self.ok(self.install("--only", "profiles", "--yes"))
        self.assertNotIn("subagentStatusLine", self.settings())
        self.assertEqual(self.calls(), [], "no plugin call unless the statusline feature acts")

    def test_ordering_settings_are_written_before_the_first_claude_call(self):
        self.seed_old_install()
        self.ok(self.install())
        calls = self.calls()
        self.assertTrue(calls)
        self.assertTrue(calls[0]["no_subagent_key"], "first claude call saw the old key")
        for c in calls:
            self.assertTrue(c["no_subagent_key"], c)
            self.assertTrue(c["settings_written"], f"call before the settings write: {c}")

    def test_no_external_without_claude_bin_never_calls_claude(self):
        env = {**os.environ, "HOME": str(self.home), "PATH": self.path,
               "CLAUDE_INSTALL_NO_EXTERNAL": "1", "CLAUDE_INSTALL_ASSUME_TTY": "0"}
        env.pop("CLAUDE_BIN", None)
        r = subprocess.run(["bash", str(INSTALL_SH), "--only", "statusline", "--yes"],
                           capture_output=True, text=True, cwd=str(REPO), env=env, timeout=120)
        self.ok(r)
        self.assertIn("skipped (CLAUDE_INSTALL_NO_EXTERNAL)", r.stdout)
        # the tripwire assertion in tearDown proves claude was not called


class TestAgentRowsUninstall(AgentRowsInstallerTest):
    def test_uninstall_removes_plugin_then_marketplace(self):
        self.seed_old_install()
        self.ok(self.install())
        self.clear_calls()
        self.ok(self.install("--uninstall", "statusline", "--yes"))
        self.assertEqual(self.argvs(), [
            ["plugin", "list", "--json"],
            ["plugin", "uninstall", "agent-rows@claude-hooks", "--scope", "user"],
            ["plugin", "uninstall", "session-hud@claude-hooks", "--scope", "user"],
            ["plugin", "marketplace", "remove", "claude-hooks"],
        ])
        for c in self.calls():
            self.assertTrue(c["no_subagent_key"])
            self.assertFalse(c["settings_written"], "statusLine still set: the plugin call ran before the settings write")
        s = self.settings()
        self.assertNotIn("statusLine", s)
        self.assertNotIn("subagentStatusLine", s)
        self.assertEqual(json.loads((self.state / "plugins.json").read_text()), [])
        self.assertEqual(json.loads((self.state / "mkts.json").read_text()), [])

    def _uninstall_with(self, plugins):
        self.ok(self.install())
        (self.state / "plugins.json").write_text(plugins)
        self.clear_calls()
        r = self.ok(self.install("--uninstall", "statusline", "--yes"))
        self.assertIn("Claude Code mods (agent-rows session-hud): removed", r.stdout)
        return [a[2] for a in self.argvs() if a[:2] == ["plugin", "uninstall"]]

    def test_uninstall_skips_a_mod_that_was_never_installed(self):
        only = json.dumps([{"id": "agent-rows@claude-hooks", "scope": "user", "enabled": True}])
        self.assertEqual(self._uninstall_with(only), ["agent-rows@claude-hooks"])

    def test_uninstall_tries_every_mod_when_the_list_is_unreadable(self):
        (self.state / "garbage").write_text("")
        self.ok(self.install())
        (self.state / "garbage").write_text("plugin list")
        self.clear_calls()
        self.ok(self.install("--uninstall", "statusline", "--yes"))
        self.assertEqual([a[2] for a in self.argvs() if a[:2] == ["plugin", "uninstall"]],
                         ["agent-rows@claude-hooks", "session-hud@claude-hooks"])


if __name__ == "__main__":
    unittest.main()
