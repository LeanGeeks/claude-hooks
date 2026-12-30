#!/usr/bin/env python3
"""
Tests for the session-hud mod (plugins/session-hud): `claude plugin validate`
and `claude plugin test`. Skipped with a visible reason without `claude` on
PATH. Nothing is installed: both only read the folder.

Run this module alone:
    python3 tests/run_all_tests.py --module plugin_session_hud
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO / "plugins" / "session-hud"
CLI_TIMEOUT = 300

# What the module may reach through `$`. Anything more (a network call, a
# process, a file write) is a change to review, not a passing test.
EXPECTED_CALLS = [
    "agent.list", "clock.after", "clock.every", "clock.now", "command.register", "model.complete",
    "model.fork", "session.surfaces", "session.usage", "tool.call", "ui.close", "ui.open", "ui.panes", "ui.resolve",
]


class SessionHudCliTest(unittest.TestCase):
    def setUp(self):
        self.claude = shutil.which("claude")
        if self.claude is None:
            self.skipTest("claude CLI not on PATH: session-hud mod validate/test NOT run")

    def _run(self, *args):
        result = subprocess.run(
            [self.claude, "plugin", *args, str(PLUGIN_DIR)],
            cwd=str(REPO), capture_output=True, text=True, timeout=CLI_TIMEOUT,
        )
        output = f"{result.stdout}\n{result.stderr}"
        self.assertEqual(result.returncode, 0, output)
        return result.stdout, output

    def test_plugin_validates(self):
        _, output = self._run("validate", "--strict")
        self.assertIn("Validation passed", output)

    def test_module_reaches_only_what_it_needs(self):
        stdout, _ = self._run("validate", "--json")
        modules = [m for c in json.loads(stdout)["contents"] for m in c.get("modules", [])]
        self.assertEqual([m["module"] for m in modules], ["./register.tsx"])
        calls = [c for c in modules[0]["uses"]["calls"] if not c.startswith("state.")]
        self.assertEqual(sorted(calls), EXPECTED_CALLS)

    def test_mod_tests_pass(self):
        _, output = self._run("test")
        self.assertRegex(output, r"(?m)^\s*0 fail\s*$")
        passed = re.search(r"(?m)^\s*(\d+) pass\s*$", output)
        self.assertIsNotNone(passed, output)
        self.assertGreater(int(passed.group(1)), 0, output)
        for name in ("format.test.ts", "register.test.tsx", "warm-agents.test.ts", "warm.test.ts"):
            self.assertIn(name, output)


if __name__ == "__main__":
    unittest.main()
