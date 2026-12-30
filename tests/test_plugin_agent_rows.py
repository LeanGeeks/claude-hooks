#!/usr/bin/env python3
"""
Tests for the agent-rows mod (plugins/agent-rows, epic 54).

Two halves:

1. The mod through the `claude` CLI: `claude plugin validate` on the plugin
   and on the repository's marketplace, and `claude plugin test` on the mod's
   own *.test.ts files. Without `claude` on PATH these are skipped with a
   visible reason, never passed silently.
2. The Python side of the provider/model-name parity fixture
   (.claude/statusline/fixtures/model_names.json): statusline.py must give
   every case's provider and label, and the mod's copy of the cases
   (hooks/model-names.cases.ts, which a mod test can read where it cannot read
   a repo file) must equal the fixture. names.test.ts feeds the same cases to
   the TypeScript port, so the two implementations cannot drift apart.

None of this installs anything: validate and test only read the folder.

Run this module alone:
    python3 tests/run_all_tests.py --module plugin_agent_rows
"""

import importlib.util
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO / "plugins" / "agent-rows"
FIXTURE = REPO / ".claude" / "statusline" / "fixtures" / "model_names.json"
CASES_TS = PLUGIN_DIR / "hooks" / "model-names.cases.ts"
STATUSLINE = REPO / ".claude" / "statusline" / "statusline.py"

CLI_TIMEOUT = 300

# What the hooks module may reach through `$`, as validate reads it from the
# source. Anything more (a network call, a process, a write) is a change to
# review, not a passing test. The auth token is read for its ccr- prefix only.
EXPECTED_CALLS = ["agent.list", "clock.now", "env.get", "state.get", "ui.invalidate"]
EXPECTED_ENV_READS = ["ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CC_STATUS_NO_COLOR", "NO_COLOR"]


def _claude():
    return shutil.which("claude")


def _run(*args):
    return subprocess.run(
        [_claude(), *args],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT,
    )


def _load_statusline():
    spec = importlib.util.spec_from_file_location("statusline_for_agent_rows", str(STATUSLINE))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cases_ts_literal():
    """The JSON array assigned to MODEL_NAME_CASES in model-names.cases.ts."""
    source = CASES_TS.read_text(encoding="utf-8")
    match = re.search(r"MODEL_NAME_CASES[^=]*=\s*(\[.*\])\s*$", source, re.DOTALL)
    if match is None:
        raise AssertionError(f"no MODEL_NAME_CASES array literal in {CASES_TS}")
    return json.loads(match.group(1))


class AgentRowsCliTest(unittest.TestCase):
    """The mod as the claude CLI reads and tests it."""

    def setUp(self):
        if _claude() is None:
            self.skipTest("claude CLI not on PATH: agent-rows mod validate/test NOT run")

    def _assert_ok(self, result, what):
        self.assertEqual(
            result.returncode, 0,
            f"{what} exited {result.returncode}\n--- stdout\n{result.stdout}\n--- stderr\n{result.stderr}",
        )

    def test_plugin_validates(self):
        result = _run("plugin", "validate", "--strict", str(PLUGIN_DIR))
        self._assert_ok(result, "claude plugin validate plugins/agent-rows")
        self.assertIn("Validation passed", result.stdout)

    def test_marketplace_validates(self):
        result = _run("plugin", "validate", "--strict", ".")
        self._assert_ok(result, "claude plugin validate .")
        self.assertIn("marketplace", result.stdout.lower())
        self.assertIn("Validation passed", result.stdout)

    def test_module_reaches_only_what_it_needs(self):
        result = _run("plugin", "validate", "--json", str(PLUGIN_DIR))
        self._assert_ok(result, "claude plugin validate --json plugins/agent-rows")
        report = json.loads(result.stdout)
        modules = [m for c in report["contents"] for m in c.get("modules", [])]
        self.assertEqual([m["module"] for m in modules], ["./register.ts"])
        uses = modules[0]["uses"]
        self.assertEqual(uses["events"], ["ui.render"])
        self.assertEqual(sorted(uses["calls"]), EXPECTED_CALLS)
        self.assertEqual(sorted(uses["env"]["reads"]), EXPECTED_ENV_READS)
        self.assertEqual(uses["env"]["writes"], [])
        self.assertEqual(uses["state"]["writes"], [])
        self.assertEqual(uses["state"]["reads"], [{"plugin": "session-hud", "key": "agentWarmth"}])

    def test_mod_tests_pass(self):
        result = _run("plugin", "test", str(PLUGIN_DIR))
        output = result.stdout + result.stderr
        self._assert_ok(result, "claude plugin test plugins/agent-rows")
        passed = re.search(r"^\s*(\d+) pass\s*$", output, re.MULTILINE)
        failed = re.search(r"^\s*(\d+) fail\s*$", output, re.MULTILINE)
        self.assertIsNotNone(passed, output)
        self.assertIsNotNone(failed, output)
        self.assertEqual(int(failed.group(1)), 0, output)
        self.assertGreater(int(passed.group(1)), 0, output)
        for name in ("names.test.ts", "rows.test.ts", "register.test.ts"):
            self.assertIn(name, output)


class MarketplaceManifestTest(unittest.TestCase):
    """The repository's marketplace: its mods, read from this checkout (brd D2)."""

    def test_marketplace_lists_the_mods_from_this_checkout(self):
        marketplace = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(marketplace["name"], "claude-hooks")
        self.assertEqual(
            [(p["name"], p["source"]) for p in marketplace["plugins"]],
            [("agent-rows", "./plugins/agent-rows"), ("session-hud", "./plugins/session-hud")],
        )
        manifest = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "agent-rows")
        hooks = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(hooks, {"modules": ["./register.ts"]})


class ModelNameParityTest(unittest.TestCase):
    """The parity fixture, Python side (architecture §3)."""

    @classmethod
    def setUpClass(cls):
        cls.statusline = _load_statusline()
        cls.cases = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_fixture_has_cases_of_the_expected_shape(self):
        self.assertGreater(len(self.cases), 20)
        for case in self.cases:
            self.assertEqual(set(case), {"base_url", "token", "model", "provider", "label"}, case)

    def test_fixture_tokens_are_fake(self):
        self.assertEqual({c["token"] for c in self.cases} - {None}, {"ccr-test", "not-ccr"})

    def test_statusline_infers_every_provider(self):
        for case in self.cases:
            with self.subTest(base_url=case["base_url"], token=case["token"]):
                provider, _ = self.statusline._infer_provider_billing(case["base_url"], case["token"])
                self.assertEqual(provider, case["provider"])

    def test_statusline_normalizes_every_model_name(self):
        for case in self.cases:
            with self.subTest(model=case["model"], provider=case["provider"]):
                self.assertEqual(
                    self.statusline._normalize_model_name(case["model"], case["provider"]),
                    case["label"],
                )

    def test_mod_cases_equal_the_fixture(self):
        self.assertEqual(_cases_ts_literal(), self.cases)


if __name__ == "__main__":
    unittest.main(verbosity=2)
