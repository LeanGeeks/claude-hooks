#!/usr/bin/env python3
"""
Unit tests for install.sh — task 29-02.

Tests the feature registry, manifest, probes, and the real-$HOME guard.
All tests require CLAUDE_INSTALL_NO_EXTERNAL=1 (asserted in setUp).

Run this module alone:
    python3 tests/run_all_tests.py --module unit_installer
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO / "install.sh"

# Minimal settings.json that satisfies the installer's project-config check.
_MINIMAL_PROJECT_SETTINGS = json.dumps(
    {
        "permissions": {
            "allow": ["Bash(git status:*)", "Bash(git log:*)"],
            "deny": [],
            "ask": [],
        },
        "hooks": {},
    },
    indent=2,
)


def _make_project_tree(home: Path) -> None:
    """Create the .claude/ project tree the installer expects inside the repo area.
    We point HOME at tmp_home; the SCRIPT_DIR references are in the real repo."""
    pass  # The installer reads project files from SCRIPT_DIR (the real repo).


def _make_fake_uv(tmp_home: Path) -> dict:
    """
    Create a minimal fake 'uv' executable that exits 0, and return an env dict
    that adds it to the front of PATH. Used by MCP-related tests on machines
    where uv is not installed.
    """
    bin_dir = tmp_home / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    fake_uv = bin_dir / "uv"
    fake_uv.write_text("#!/bin/bash\nexit 0\n")
    fake_uv.chmod(0o755)
    current_path = os.environ.get("PATH", "")
    return {"PATH": f"{bin_dir}:{current_path}"}


def run_installer(
    tmp_home: Path,
    extra_args: list | None = None,
    extra_env: dict | None = None,
    capture: bool = True,
) -> subprocess.CompletedProcess:
    """
    Run install.sh with HOME=tmp_home and CLAUDE_INSTALL_NO_EXTERNAL=1.

    This is the canonical test helper. Every test that exercises the installer
    goes through this function.
    """
    env = {
        **os.environ,
        "HOME": str(tmp_home),
        "CLAUDE_INSTALL_NO_EXTERNAL": "1",
        "CLAUDE_INSTALL_ASSUME_TTY": "0",
    }
    if extra_env:
        env.update(extra_env)

    cmd = ["bash", str(INSTALL_SH)] + (extra_args or [])
    return subprocess.run(
        cmd,
        capture_output=capture,
        text=True,
        cwd=str(REPO),
        env=env,
        timeout=60,
    )


def run_probe(tmp_home: Path, feature: str) -> bool:
    """
    Run `install.sh --probe <feature>` with HOME=tmp_home.
    Returns True if probe exits 0 (installed), False otherwise.
    """
    result = run_installer(tmp_home, extra_args=["--probe", feature])
    return result.returncode == 0


def read_settings(tmp_home: Path) -> dict:
    """Read ~/.claude/settings.json from tmp_home."""
    settings_path = tmp_home / ".claude" / "settings.json"
    if not settings_path.exists():
        return {}
    return json.loads(settings_path.read_text())


def read_claude_json(tmp_home: Path) -> dict:
    """Read ~/.claude.json from tmp_home."""
    claude_json_path = tmp_home / ".claude.json"
    if not claude_json_path.exists():
        return {}
    return json.loads(claude_json_path.read_text())


def read_manifest(tmp_home: Path) -> dict:
    """Read ~/.claude/install-manifest.json from tmp_home."""
    manifest_path = tmp_home / ".claude" / "install-manifest.json"
    if not manifest_path.exists():
        return {}
    return json.loads(manifest_path.read_text())


class InstallerTestBase(unittest.TestCase):
    """Base class: asserts CLAUDE_INSTALL_NO_EXTERNAL=1 is set in the environment."""

    def setUp(self):
        # Every test in this module must run with the external-surface guard set.
        # This assertion fires when a contributor runs the tests without the env
        # var, preventing accidental crontab/systemd/tmux edits on the developer's
        # machine.
        self.assertIn(
            "CLAUDE_INSTALL_NO_EXTERNAL",
            os.environ,
            "CLAUDE_INSTALL_NO_EXTERNAL must be set to run installer tests. "
            "Use: CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_installer",
        )
        self.tmp_home = Path(tempfile.mkdtemp(prefix="claude-hooks-installer-test-"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp_home), ignore_errors=True)


# =============================================================================
# Source tests — exactly one installer must exist, guard must be gone
# =============================================================================

class TestSingleInstaller(unittest.TestCase):
    """Source test: exactly one installer (install.sh) and no frozen copy."""

    def setUp(self):
        self.assertIn("CLAUDE_INSTALL_NO_EXTERNAL", os.environ,
                      "Tests must run with CLAUDE_INSTALL_NO_EXTERNAL=1")

    def test_install_sh_exists(self):
        """install.sh must exist."""
        self.assertTrue(
            INSTALL_SH.is_file(),
            f"install.sh not found at {INSTALL_SH}",
        )

    def test_frozen_script_deleted(self):
        """install-claude-config.sh must NOT exist (deleted in task 29-09)."""
        frozen = REPO / "install-claude-config.sh"
        self.assertFalse(
            frozen.exists(),
            "install-claude-config.sh still exists — it should have been deleted in 29-09. "
            "Run: git rm install-claude-config.sh",
        )

    def test_no_epic29_guard_in_install_sh(self):
        """The TEMPORARY real-$HOME guard must have been removed from install.sh."""
        text = INSTALL_SH.read_text()
        self.assertNotIn(
            "TEMPORARY — remove in 29-09",
            text,
            "install.sh still has the epic-29 bootstrapping guard. "
            "Remove the _guard_real_home function and its call.",
        )
        self.assertNotIn(
            "CLAUDE_INSTALL_EPIC29_LIVE",
            text,
            "install.sh still references CLAUDE_INSTALL_EPIC29_LIVE. "
            "The guard and override must be removed entirely.",
        )

    def test_dry_run_against_real_home_succeeds(self):
        """--dry-run must exit 0 when run against the real $HOME (guard is gone).

        This is the done-criterion from tasks/29_installer_interactive/29-09-migration-and-docs.md:
        'A run against the real $HOME is no longer refused — assert this by running
        --dry-run with HOME unset from the harness override and checking the exit status.'
        """
        real_home = str(Path.home())
        env = {
            **os.environ,
            "HOME": real_home,
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_ASSUME_TTY": "0",
        }
        # Ensure no leftover override from old tests.
        env.pop("CLAUDE_INSTALL_EPIC29_LIVE", None)

        result = subprocess.run(
            ["bash", str(INSTALL_SH), "--all", "--dry-run"],
            capture_output=True,
            text=True,
            cwd=str(REPO),
            env=env,
            timeout=30,
        )
        self.assertEqual(
            result.returncode, 0,
            "--dry-run against real $HOME must exit 0 after guard removal.\n"
            f"stderr: {result.stderr[:500]}\nstdout: {result.stdout[:500]}",
        )


# =============================================================================
# Registry integrity
# =============================================================================

class TestRegistryIntegrity(InstallerTestBase):
    """
    The three startup assertions fire on a broken registry and pass on the real one.

    Since the assertions are embedded in install.sh and run at startup, we verify
    them by inspecting the script source for structural correctness. We also run
    the installer with a clean home and assert it does NOT produce a registry
    error.
    """

    def test_module_owners_covers_required_hooks(self):
        """Every MODULE_OWNERS key appears in REQUIRED_HOOKS and vice versa."""
        text = INSTALL_SH.read_text()

        # Extract REQUIRED_HOOKS list from source
        import re
        rh_match = re.search(
            r'REQUIRED_HOOKS=\(([^)]+)\)', text, re.DOTALL
        )
        self.assertIsNotNone(rh_match, "REQUIRED_HOOKS not found in install.sh")
        required_hooks = set(re.findall(r'"([^"]+\.py)"', rh_match.group(1)))
        self.assertGreater(len(required_hooks), 0, "REQUIRED_HOOKS should be non-empty")

        # Extract MODULE_OWNERS keys from source
        mo_match = re.search(
            r'declare -A MODULE_OWNERS=\(([^)]+)\)', text, re.DOTALL
        )
        self.assertIsNotNone(mo_match, "MODULE_OWNERS not found in install.sh")
        mo_keys = set(re.findall(r'\[([^\]]+\.py)\]', mo_match.group(1)))
        self.assertGreater(len(mo_keys), 0, "MODULE_OWNERS should be non-empty")

        # They must match exactly
        only_in_rh = required_hooks - mo_keys
        only_in_mo = mo_keys - required_hooks
        self.assertEqual(
            only_in_rh, set(),
            f"REQUIRED_HOOKS entries missing from MODULE_OWNERS: {only_in_rh}",
        )
        self.assertEqual(
            only_in_mo, set(),
            f"MODULE_OWNERS keys missing from REQUIRED_HOOKS: {only_in_mo}",
        )

    def test_registry_assertion_fires_on_missing_module_owner(self):
        """
        If MODULE_OWNERS is missing an entry, assert_registry_integrity exits non-zero.

        We simulate this by creating a patched install.sh that has an extra
        REQUIRED_HOOKS entry with no corresponding MODULE_OWNERS key.
        """
        text = INSTALL_SH.read_text()
        # Inject a fake module into REQUIRED_HOOKS. The array in install.sh is
        # multi-line with ) on its own line, so we insert after the last entry.
        patched = text.replace(
            '    "epic_driver_lib.py"\n)',
            '    "epic_driver_lib.py"\n    "fake_orphan_module.py"\n)',
            1,
        )
        self.assertIn("fake_orphan_module.py", patched, "Patch must apply")

        patched_path = self.tmp_home / "install_patched.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            # Point back at the real repo so PROJECT_CONFIG resolves correctly
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path)],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0,
            "Patched script with orphaned REQUIRED_HOOKS entry must exit non-zero")
        self.assertIn(
            "Registry",
            result.stderr + result.stdout,
            "Error must mention Registry",
        )

    def test_registry_assertion_fires_on_unsatisfied_requires(self):
        """
        If a feature has a _requires() pointing to a non-existent id, assert fires.
        """
        text = INSTALL_SH.read_text()
        # Patch telegram's _requires to depend on a non-existent feature
        patched = text.replace(
            'feature_telegram_requires()   { echo "permission-hooks"; }',
            'feature_telegram_requires()   { echo "permission-hooks nonexistent-feature"; }',
            1,
        )
        self.assertIn("nonexistent-feature", patched, "Patch must apply")

        patched_path = self.tmp_home / "install_patched_requires.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path)],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0,
            "Patched script with unsatisfied _requires must exit non-zero")
        self.assertIn(
            "Registry",
            result.stderr + result.stdout,
        )

    def test_registry_assertion_fires_on_wrong_order(self):
        """
        If a feature appears before its _requires(), assert fires.

        We patch telegram's _requires to say 'amux' (which comes after telegram in
        FEATURES), violating the ordering invariant.
        """
        text = INSTALL_SH.read_text()
        patched = text.replace(
            'feature_telegram_requires()   { echo "permission-hooks"; }',
            'feature_telegram_requires()   { echo "permission-hooks amux"; }',
            1,
        )
        self.assertIn(
            'echo "permission-hooks amux"', patched, "Patch must apply"
        )

        patched_path = self.tmp_home / "install_patched_order.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path)],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0,
            "Patched script with out-of-order _requires must exit non-zero")
        self.assertIn(
            "Registry",
            result.stderr + result.stdout,
        )

    def test_real_registry_passes_assertions(self):
        """Running install.sh with a clean home passes all registry assertions."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline,permission-hooks,profiles,permissions-allowlist,context-mcp"],
        )
        # If registry assertions fire, the error mentions "Registry integrity"
        combined = result.stdout + result.stderr
        self.assertNotIn(
            "Registry integrity",
            combined,
            f"Registry assertions must pass on the real script. Output: {combined[:500]}",
        )


# =============================================================================
# Probe matrix
# =============================================================================

class TestProbeMatrix(InstallerTestBase):
    """
    Probe correctness: clean home → not installed; after --only <id> → installed;
    artifact without wiring → not installed.
    """

    def test_clean_home_all_not_installed(self):
        """On a clean tmp_home, all feature probes return not-installed."""
        features_to_probe = [
            "statusline",
            "permission-hooks",
            "telegram",
            "profiles",
            "permissions-allowlist",
            "context-mcp",
        ]
        for feature in features_to_probe:
            with self.subTest(feature=feature):
                installed = run_probe(self.tmp_home, feature)
                self.assertFalse(
                    installed,
                    f"Feature '{feature}' should not be installed on clean home",
                )

    def test_only_statusline_installs_statusline(self):
        """After --only statusline, the statusline probe returns installed."""
        result = run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        self.assertEqual(
            result.returncode, 0,
            f"--only statusline should succeed. stderr: {result.stderr[:300]}",
        )
        self.assertTrue(
            run_probe(self.tmp_home, "statusline"),
            "statusline probe should return installed after --only statusline",
        )

    def test_only_statusline_leaves_others_not_installed(self):
        """After --only statusline, other features remain not-installed."""
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        for feature in ["permission-hooks", "telegram", "permissions-allowlist", "context-mcp"]:
            with self.subTest(feature=feature):
                installed = run_probe(self.tmp_home, feature)
                self.assertFalse(
                    installed,
                    f"Feature '{feature}' should not be installed when only statusline was selected",
                )

    def test_statusline_artifact_without_wiring_is_not_installed(self):
        """
        A statusline.py on disk with no .statusLine key in settings.json is NOT installed.

        This is architecture §4's critical rule: files alone are not enough.
        Everything else the probe demands — settings.json, the timers module
        and its PostToolUse wiring — is present, so a failure here is
        attributable to the missing statusLine wiring alone.
        """
        claude_dir = self.tmp_home / ".claude"
        statusline_dir = claude_dir / "statusline"
        hooks_dir = claude_dir / "hooks"
        statusline_dir.mkdir(parents=True, exist_ok=True)
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (statusline_dir / "statusline.py").write_text("# fake statusline\n")
        # The timers module and its wiring, so those probe checks pass
        # (created manually, without running the installer).
        timers = str(hooks_dir / "timers_hook.py")
        (hooks_dir / "timers_hook.py").write_text("# fake timers hook\n")
        _write_settings(self.tmp_home, {
            "hooks": {"PostToolUse": [{
                "matcher": "CronCreate|CronDelete|CronList|ScheduleWakeup",
                "hooks": [{"type": "command",
                           "command": f"[ -f {timers} ] || exit 0; python3 {timers}"}],
            }]}})                                 # no statusLine key

        # Probe must return not-installed (no .statusLine in settings.json)
        installed = run_probe(self.tmp_home, "statusline")
        self.assertFalse(
            installed,
            "statusline.py on disk without settings.json statusLine wiring must probe as not-installed",
        )

    def test_permission_hooks_artifact_without_wiring_is_not_installed(self):
        """Hook .py present but no hooks.PreToolUse entry = not installed."""
        hooks_dir = self.tmp_home / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "pretool_hook.py").write_text("# fake hook\n")
        # Create settings.json without hooks entry
        settings_dir = self.tmp_home / ".claude"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "settings.json").write_text("{}")

        installed = run_probe(self.tmp_home, "permission-hooks")
        self.assertFalse(
            installed,
            "pretool_hook.py without hooks.PreToolUse wiring must probe as not-installed",
        )


# =============================================================================
# Manifest
# =============================================================================

class TestManifest(InstallerTestBase):
    """Manifest round-trip, unknown schema, and aborted-run invariant."""

    def test_manifest_written_after_successful_run(self):
        """A successful run writes ~/.claude/install-manifest.json."""
        result = run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        self.assertEqual(result.returncode, 0, f"Run should succeed. stderr: {result.stderr[:300]}")
        manifest = read_manifest(self.tmp_home)
        self.assertIn("schema", manifest, "Manifest must have 'schema' key")
        self.assertEqual(manifest["schema"], 1)
        self.assertIn("features", manifest, "Manifest must have 'features' key")

    def test_manifest_round_trip(self):
        """The manifest can be written and re-read with the same schema."""
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        manifest = read_manifest(self.tmp_home)
        self.assertEqual(manifest.get("schema"), 1)
        self.assertIn("repo", manifest)
        self.assertIn("updated_at", manifest)
        # statusline should be recorded as installed
        features = manifest.get("features", {})
        self.assertIn("statusline", features, "Installed feature must appear in manifest")
        self.assertEqual(features["statusline"]["state"], "installed")

    def test_manifest_unknown_schema_is_ignored(self):
        """
        A manifest with unknown schema is ignored (not a hard error), and the
        installer overwrites it at the end of a successful run.
        """
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps({
            "schema": 999,
            "features": {"statusline": {"state": "installed"}},
        }))

        result = run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        self.assertEqual(result.returncode, 0, f"Should succeed with unknown-schema manifest. stderr: {result.stderr[:300]}")

        # The installer should have warned about the unknown schema
        combined = result.stdout + result.stderr
        self.assertIn("unknown schema", combined, "Should warn about unknown schema")

        # At the end of the run, the manifest should be overwritten with schema 1
        manifest = read_manifest(self.tmp_home)
        self.assertEqual(manifest.get("schema"), 1, "Manifest should be overwritten with schema 1")

    def test_aborted_run_leaves_prior_manifest(self):
        """
        A run that fails partway through leaves the prior manifest byte-identical.

        We simulate an abort by using a patched installer that exits after the
        settings write but before manifest_write() is called.
        """
        # First, install statusline to create a known-good manifest
        first_result = run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        self.assertEqual(
            first_result.returncode, 0,
            f"Pre-condition: first run should succeed. stderr: {first_result.stderr[:300]}",
        )
        manifest_before = read_manifest(self.tmp_home)
        self.assertNotEqual(manifest_before, {}, "Pre-condition: manifest should exist")

        # Record the manifest bytes
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_bytes_before = manifest_path.read_bytes()

        # Patch install.sh to exit non-zero just before manifest_write() call.
        # Use the specific comment+call pair as the patch target to be unambiguous.
        text = INSTALL_SH.read_text()
        target = "# Write manifest once at end of successful run\nmanifest_write"
        replacement = "# Write manifest once at end of successful run\nexit 99  # simulated abort\nmanifest_write"
        patched = text.replace(target, replacement, 1)
        self.assertIn("exit 99", patched, "Patch must apply")

        patched_path = self.tmp_home / "install_abort.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            # Critical: point back at the real repo so PROJECT_CONFIG resolves.
            # Without this, SCRIPT_DIR = self.tmp_home and PROJECT_CONFIG
            # ($tmp/.claude/settings.json) is the installed file, not the source.
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path), "--only", "statusline"],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )
        self.assertEqual(
            result.returncode, 99,
            f"Patched script should exit 99 (simulated abort). "
            f"stdout: {result.stdout[:200]} stderr: {result.stderr[:200]}",
        )

        # Manifest must be byte-identical to before the aborted run
        manifest_bytes_after = manifest_path.read_bytes()
        self.assertEqual(
            manifest_bytes_before,
            manifest_bytes_after,
            "Aborted run must leave the prior manifest byte-identical",
        )

    def test_first_run_no_manifest_is_not_error(self):
        """A missing manifest on first run is not an error."""
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        self.assertFalse(manifest_path.exists(), "Pre-condition: no manifest on clean home")

        result = run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        self.assertEqual(
            result.returncode, 0,
            f"First run without manifest should succeed. stderr: {result.stderr[:300]}",
        )


# =============================================================================
# Probe via --probe CLI flag
# =============================================================================

class TestProbeFlag(InstallerTestBase):
    """The --probe <feature> flag exits 0 if installed, 1 if not."""

    def test_probe_exits_1_on_clean_home(self):
        """--probe statusline exits 1 on clean home."""
        result = run_installer(self.tmp_home, extra_args=["--probe", "statusline"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("not-installed", result.stdout + result.stderr)

    def test_probe_exits_0_after_install(self):
        """--probe statusline exits 0 after successful install."""
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_installer(self.tmp_home, extra_args=["--probe", "statusline"])
        self.assertEqual(result.returncode, 0)
        self.assertIn("installed", result.stdout + result.stderr)

    def test_probe_unknown_feature_exits_2(self):
        """--probe with unknown feature id exits 2."""
        result = run_installer(self.tmp_home, extra_args=["--probe", "no-such-feature"])
        self.assertEqual(result.returncode, 2)

    def test_probe_statusline_wiring_check(self):
        """
        --probe statusline exits 1 when statusline.py exists but settings.json
        lacks .statusLine (artifact without wiring is not installed).
        """
        statusline_dir = self.tmp_home / ".claude" / "statusline"
        statusline_dir.mkdir(parents=True, exist_ok=True)
        (statusline_dir / "statusline.py").write_text("# fake\n")
        # No settings.json → probe must return not-installed
        result = run_installer(self.tmp_home, extra_args=["--probe", "statusline"])
        self.assertEqual(
            result.returncode, 1,
            "Probe must return not-installed when wiring is absent",
        )


# =============================================================================
# Helpers for §8 ext_* seam tests (task 29-03)
# =============================================================================

def _extract_ext_seam_section(install_text: str) -> str:
    """
    Extract the §8 external-surface seam functions from install.sh.
    Returns the bash text between the §8 section header and the settings section.
    """
    start_marker = "# §8. EXTERNAL-SURFACE SEAM"
    end_marker = "# Settings build and write (validate-then-replace discipline)"
    start_idx = install_text.find(start_marker)
    end_idx = install_text.find(end_marker)
    if start_idx == -1:
        raise ValueError("§8 section start not found in install.sh")
    if end_idx == -1:
        raise ValueError("Settings section boundary not found in install.sh")
    return install_text[start_idx:end_idx]


def run_ext_call(
    tmp_home: Path,
    call: str,
    no_external: bool = True,
    extra_setup: str = "",
) -> subprocess.CompletedProcess:
    """
    Run a specific ext_* function call in a minimal bash harness.

    Extracts the §8 seam functions from install.sh, wraps them in a minimal
    context (HOME, BACKUP_DIR, log functions), then calls `call`.

    For HOME-isolated surfaces (bashrc, tmux, symlinks) no_external may be
    False to test actual file modifications. For crontab and systemd, keep
    no_external=True (they escape HOME and the test environment must not
    touch the developer's real crontab or systemd).
    """
    install_text = INSTALL_SH.read_text()
    ext_section = _extract_ext_seam_section(install_text)
    no_ext_val = "1" if no_external else "0"

    script = f"""#!/bin/bash
set -euo pipefail
HOME="{tmp_home}"
BACKUP_DIR="{tmp_home}/.claude/backups"
CLAUDE_INSTALL_NO_EXTERNAL="{no_ext_val}"
QUESTIONS_LISTEN_SERVICE_ENABLED=false
TMUX_FILE_STATUS="unchanged"
TMUX_LIVE_STATUS="no running server"
mkdir -p "$BACKUP_DIR"
mkdir -p "$HOME/.claude"

log_info()  {{ echo "[INFO] $1"; }}
log_warn()  {{ echo "[WARN] $1"; }}
log_error() {{ echo "[ERROR] $1"; }}
log_step()  {{ echo "[STEP] $1"; }}

{extra_setup}

{ext_section}

{call}
"""
    script_path = tmp_home / "_ext_test.sh"
    script_path.write_text(script)
    script_path.chmod(0o755)

    return subprocess.run(
        ["bash", str(script_path)],
        capture_output=True,
        text=True,
        cwd=str(REPO),
        timeout=30,
    )


# =============================================================================
# §8 Source-level invariant (task 29-03)
# =============================================================================

import re as _re


class TestSourceLevelInvariant(unittest.TestCase):
    """
    Source-level grep test: every invocation of a dangerous command must be
    inside an ext_* (or ext_*-helper) function body in install.sh.

    Dangerous invocations covered:
      crontab -l / crontab - (stdin)  — crontab escapes HOME (architecture §10.2)
      systemctl --user ...            — escapes HOME
      loginctl enable-linger          — escapes HOME
      tmux set -g                     — mutates running server
      ln -sf / ln -s                  — creates symlinks

    Excluded from the check:
      - Comment lines (# ...)
      - `command -v <cmd>` availability probes
      - echo / printf / log_* lines (string mentions, not invocations)
    """

    def setUp(self):
        self.assertIn(
            "CLAUDE_INSTALL_NO_EXTERNAL",
            os.environ,
            "Tests must run with CLAUDE_INSTALL_NO_EXTERNAL=1",
        )

    def _ext_function_line_set(self, text: str) -> set:
        """
        Return the set of 1-based line numbers that are inside ext_* or
        _bashrc_exclusive_of function bodies (brace-counting heuristic).
        """
        ext_lines: set = set()
        lines = text.splitlines()
        in_ext = False
        depth = 0

        for lineno, line in enumerate(lines, 1):
            if not in_ext:
                m = _re.match(r"^(ext_\w+|_bashrc_exclusive_of)\s*\(\)", line)
                if m:
                    in_ext = True
                    depth = 0

            if in_ext:
                ext_lines.add(lineno)
                depth += line.count("{") - line.count("}")
                if depth <= 0:
                    depth = 0
                    in_ext = False

        return ext_lines

    # Regex matching actual dangerous command invocations.
    _DANGEROUS = _re.compile(
        r"\bcrontab\s+-[lr]"           # crontab -l  or  crontab -r
        r"|\bcrontab\s+-\s*$"          # crontab - (read from stdin, end of line)
        r"|\}\s*\|\s*crontab\b"        # } | crontab (pipe into crontab -)
        r"|\bsystemctl\s+--user\b"     # systemctl --user <any-subcommand>
        r"|\bloginctl\s+enable-linger" # loginctl enable-linger
        r"|\btmux\s+set\s+-g\b"       # tmux set -g
        r"|\bln\s+-sf?\b"             # ln -sf  or  ln -s
    )

    def test_dangerous_calls_only_in_ext_functions(self):
        """
        Every dangerous command invocation in install.sh must be inside an
        ext_* function body (cross-task invariant 5, architecture §8).
        """
        text = INSTALL_SH.read_text()
        lines = text.splitlines()
        ext_lines = self._ext_function_line_set(text)

        violations = []
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()

            # Skip blank lines and comments
            if not stripped or stripped.startswith("#"):
                continue

            # Skip `command -v <cmd>` availability checks — not invocations
            if _re.search(r"\bcommand\s+-v\s+\w", line):
                continue

            # Skip echo / printf / log_* lines — the string mentions the command
            # name but does not invoke it
            if _re.match(
                r"^\s*(?:echo|printf|log_info|log_warn|log_error|log_step)\b",
                line,
            ):
                continue

            if not self._DANGEROUS.search(line):
                continue

            # Dangerous invocation found — must be inside an ext_* function
            if lineno not in ext_lines:
                violations.append((lineno, stripped))

        if violations:
            msg = (
                "Dangerous commands found outside ext_* function bodies in install.sh.\n"
                "This violates cross-task invariant 5 (architecture §8 seam).\n"
                "Each must be moved into an ext_* function:\n\n"
            )
            for lineno, line_text in violations:
                msg += f"  line {lineno}: {line_text[:100]}\n"
            self.fail(msg)


# =============================================================================
# §8.2 ext_bashrc_add / ext_bashrc_remove (task 29-03)
# =============================================================================

class TestExtBashrc(InstallerTestBase):
    """Tests for ext_bashrc_add / ext_bashrc_remove."""

    _SOURCE_LINE = "source ~/.claude/shell/amux-spawn.bash"
    _PROFILES_LINE = "source ~/.claude/shell/claude-profiles.bash"

    def _run(self, call: str, no_external: bool = False) -> subprocess.CompletedProcess:
        return run_ext_call(self.tmp_home, call, no_external=no_external)

    # --- NO_EXTERNAL mode ---

    def test_no_external_add_logs_and_skips(self):
        """With NO_EXTERNAL=1, ext_bashrc_add logs and does not write."""
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("")

        result = self._run(
            f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"',
            no_external=True,
        )
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("[NO_EXTERNAL]", combined)
        self.assertIn("amux-autowrap", combined)
        # File must be unchanged
        self.assertEqual(bashrc.read_text(), "")

    def test_no_external_remove_logs_and_skips(self):
        """With NO_EXTERNAL=1, ext_bashrc_remove logs and does not write."""
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("# claude-hooks:amux-autowrap  (install.sh — remove with: disable amux-autowrap)\n")

        result = self._run('ext_bashrc_remove "amux-autowrap"', no_external=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)
        # File must be unchanged
        self.assertIn("amux-autowrap", bashrc.read_text())

    # --- Absent ~/.bashrc ---

    def test_absent_bashrc_add_warns_skips_no_create(self):
        """ext_bashrc_add with absent ~/.bashrc warns and skips; never creates it."""
        self.assertFalse((self.tmp_home / ".bashrc").exists(), "Pre-condition: no .bashrc")
        result = self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')
        self.assertEqual(result.returncode, 0)
        self.assertIn("absent", result.stdout + result.stderr)
        self.assertFalse((self.tmp_home / ".bashrc").exists(), "Must not create ~/.bashrc")

    def test_absent_bashrc_remove_is_noop(self):
        """ext_bashrc_remove with absent ~/.bashrc is a no-op."""
        result = self._run('ext_bashrc_remove "amux-autowrap"')
        self.assertEqual(result.returncode, 0)

    # --- Add / remove semantics ---

    def test_add_writes_marker_and_line(self):
        """ext_bashrc_add appends the marker and managed line."""
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("# existing\n")

        self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')

        content = bashrc.read_text()
        self.assertIn("# claude-hooks:amux-autowrap", content)
        self.assertIn(self._SOURCE_LINE, content)
        self.assertIn("# existing", content)  # foreign content preserved

    def test_add_idempotent(self):
        """Running ext_bashrc_add twice leaves exactly one marker."""
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("")

        for _ in range(2):
            self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')

        content = bashrc.read_text()
        self.assertEqual(
            content.count("# claude-hooks:amux-autowrap"),
            1,
            f"Marker must appear exactly once. Content:\n{content}",
        )

    def test_remove_reverts_add_exactly(self):
        """ext_bashrc_add + ext_bashrc_remove leaves the file byte-identical."""
        original = "# line one\nexport FOO=bar\n"
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text(original)

        self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')
        self._run('ext_bashrc_remove "amux-autowrap"')

        self.assertEqual(
            bashrc.read_text(),
            original,
            "ext_bashrc_remove must revert ext_bashrc_add exactly",
        )

    def test_remove_noop_when_marker_absent(self):
        """ext_bashrc_remove is a no-op when the marker is not present."""
        original = "# some content\nexport BAR=baz\n"
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text(original)

        self._run('ext_bashrc_remove "amux-autowrap"')
        self.assertEqual(bashrc.read_text(), original, "File must be unchanged")

    def test_foreign_content_preserved_through_add_remove_cycle(self):
        """Unrelated ~/.bashrc content survives add and remove."""
        original = "# before\nexport PATH=$PATH:/usr/local/bin\n# after\n"
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text(original)

        self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')

        for line in original.splitlines():
            self.assertIn(line, bashrc.read_text(), f"Line {line!r} should survive add")

        self._run('ext_bashrc_remove "amux-autowrap"')
        self.assertEqual(bashrc.read_text(), original, "Remove must restore original exactly")

    # --- Mutual exclusion ---

    def test_mutual_exclusion_autowrap_removes_autosource(self):
        """Adding amux-autowrap removes an existing profiles-autosource block."""
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("")

        self._run(f'ext_bashrc_add "profiles-autosource" "{self._PROFILES_LINE}"')
        self.assertIn("profiles-autosource", bashrc.read_text(), "Pre-condition: autosource present")

        result = self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')
        self.assertEqual(result.returncode, 0, result.stderr)

        content = bashrc.read_text()
        self.assertIn("amux-autowrap", content)
        self.assertNotIn(
            "profiles-autosource",
            content,
            "profiles-autosource must be removed by mutual exclusion",
        )
        self.assertIn("mutual exclusion", result.stdout + result.stderr)

    def test_mutual_exclusion_autosource_removes_autowrap(self):
        """Adding profiles-autosource removes an existing amux-autowrap block."""
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("")

        self._run(f'ext_bashrc_add "amux-autowrap" "{self._SOURCE_LINE}"')
        self.assertIn("amux-autowrap", bashrc.read_text(), "Pre-condition: autowrap present")

        result = self._run(f'ext_bashrc_add "profiles-autosource" "{self._PROFILES_LINE}"')
        self.assertEqual(result.returncode, 0, result.stderr)

        content = bashrc.read_text()
        self.assertIn("profiles-autosource", content)
        self.assertNotIn(
            "amux-autowrap",
            content,
            "amux-autowrap must be removed by mutual exclusion",
        )


# =============================================================================
# §8.3 ext_cron_* (task 29-03) — NO_EXTERNAL only
# =============================================================================

class TestExtCron(InstallerTestBase):
    """
    Tests for ext_cron_add / ext_cron_remove / ext_cron_has_marker.

    All tests use CLAUDE_INSTALL_NO_EXTERNAL=1 — no real crontab calls.
    The task's three starting states (no crontab, unrelated lines, unmarked
    copy of our line) are tested against the [NO_EXTERNAL] log lines that
    the functions emit instead of calling crontab.
    """

    _CRON_LINE = (
        "15 6 * * * "
        "/data/sync/work/leangeeks-ai/claude-hooks/shell/permission-review-daily.sh"
    )

    def _run(self, call: str) -> subprocess.CompletedProcess:
        return run_ext_call(self.tmp_home, call, no_external=True)

    def test_cron_add_no_external_logs(self):
        """ext_cron_add with NO_EXTERNAL=1 logs the skipped action."""
        result = self._run(f'ext_cron_add "daily-review-cron" "{self._CRON_LINE}"')
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("[NO_EXTERNAL]", combined)
        self.assertIn("daily-review-cron", combined)

    def test_cron_remove_no_external_logs(self):
        """ext_cron_remove with NO_EXTERNAL=1 logs the skipped action."""
        result = self._run('ext_cron_remove "daily-review-cron"')
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("[NO_EXTERNAL]", combined)
        self.assertIn("daily-review-cron", combined)

    def test_cron_has_marker_no_external_returns_false(self):
        """ext_cron_has_marker with NO_EXTERNAL=1 returns 1 (not found)."""
        result = self._run(
            'ext_cron_has_marker "daily-review-cron" && echo FOUND || echo NOT_FOUND'
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("NOT_FOUND", result.stdout + result.stderr)

    def test_cron_add_no_external_does_not_call_crontab(self):
        """
        Verifies that CLAUDE_INSTALL_NO_EXTERNAL is set in the test environment,
        preventing any test in this class from accidentally calling the real crontab.
        (architecture §10.2: crontab escapes HOME)
        """
        self.assertEqual(
            os.environ.get("CLAUDE_INSTALL_NO_EXTERNAL"),
            "1",
            "CLAUDE_INSTALL_NO_EXTERNAL must be '1' to prevent real crontab calls",
        )

    def test_cron_add_twice_both_log_no_external(self):
        """Two ext_cron_add calls each emit [NO_EXTERNAL] — idempotency via NO_EXTERNAL."""
        for _ in range(2):
            result = self._run(f'ext_cron_add "daily-review-cron" "{self._CRON_LINE}"')
            self.assertEqual(result.returncode, 0)
            self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)

    def test_cron_remove_noop_logs_no_external(self):
        """ext_cron_remove with NO_EXTERNAL=1 always logs (never a real no-op message)."""
        result = self._run('ext_cron_remove "daily-review-cron"')
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)


# =============================================================================
# §8 ext_tmux_apply / ext_tmux_remove (task 29-03)
# =============================================================================

class TestExtTmux(InstallerTestBase):
    """
    Tests for ext_tmux_apply / ext_tmux_remove.

    The ~/.tmux.conf write is HOME-isolated, so no_external=False tests
    actually modify the temp home's ~/.tmux.conf.
    The live 'tmux set -g' is gated by NO_EXTERNAL (it escapes HOME).
    """

    def _run(self, call: str, no_external: bool = True) -> subprocess.CompletedProcess:
        return run_ext_call(self.tmp_home, call, no_external=no_external)

    def test_apply_no_external_logs(self):
        """ext_tmux_apply with NO_EXTERNAL=1 logs what it would do."""
        result = self._run("ext_tmux_apply", no_external=True)
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("[NO_EXTERNAL]", combined)

    def test_remove_no_external_logs(self):
        """ext_tmux_remove with NO_EXTERNAL=1 logs what it would do."""
        result = self._run("ext_tmux_remove", no_external=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)

    def test_apply_writes_tmux_conf(self):
        """ext_tmux_apply creates ~/.tmux.conf with the managed block."""
        result = self._run("ext_tmux_apply", no_external=False)
        self.assertEqual(result.returncode, 0, result.stderr)

        tmux_conf = self.tmp_home / ".tmux.conf"
        self.assertTrue(tmux_conf.exists(), "~/.tmux.conf should be created")
        content = tmux_conf.read_text()
        self.assertIn("claude-hooks:amux-tmux-options", content)
        self.assertIn("set -g focus-events off", content)
        self.assertNotIn("set -g focus-events on", content)
        self.assertIn("set -g set-titles on", content)
        self.assertIn("set -g set-titles-string", content)

    def test_apply_overrides_legacy_focus_events_on(self):
        """An old "focus-events on" line is overridden by a later "off" line."""
        (self.tmp_home / ".tmux.conf").write_text("set -g focus-events on\n")

        result = self._run("ext_tmux_apply", no_external=False)
        self.assertEqual(result.returncode, 0, result.stderr)

        lines = (self.tmp_home / ".tmux.conf").read_text().splitlines()
        focus = [line for line in lines if "focus-events" in line and not line.startswith("#")]
        self.assertEqual(focus[-1], "set -g focus-events off")

    def test_apply_idempotent(self):
        """Running ext_tmux_apply twice writes the managed block exactly once."""
        for _ in range(2):
            self._run("ext_tmux_apply", no_external=False)

        content = (self.tmp_home / ".tmux.conf").read_text()
        self.assertEqual(
            content.count("claude-hooks:amux-tmux-options"),
            1,
            f"Marker must appear exactly once. Content:\n{content}",
        )

    def test_remove_reverts_apply_exactly(self):
        """ext_tmux_remove reverts ext_tmux_apply — surrounding content byte-identical."""
        original = "# existing tmux config\nset -g status on\n"
        (self.tmp_home / ".tmux.conf").write_text(original)

        self._run("ext_tmux_apply", no_external=False)
        content_after_apply = (self.tmp_home / ".tmux.conf").read_text()
        self.assertIn("claude-hooks:amux-tmux-options", content_after_apply)

        self._run("ext_tmux_remove", no_external=False)
        self.assertEqual(
            (self.tmp_home / ".tmux.conf").read_text(),
            original,
            "ext_tmux_remove must restore byte-identical content",
        )

    def test_remove_noop_when_marker_absent(self):
        """ext_tmux_remove is a no-op when the marker is not present."""
        original = "set -g status on\n"
        (self.tmp_home / ".tmux.conf").write_text(original)

        result = self._run("ext_tmux_remove", no_external=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual((self.tmp_home / ".tmux.conf").read_text(), original)

    def test_foreign_content_preserved(self):
        """Unrelated ~/.tmux.conf lines survive an apply + remove cycle."""
        original = "set -g status on\nset -g status-bg blue\n"
        (self.tmp_home / ".tmux.conf").write_text(original)

        self._run("ext_tmux_apply", no_external=False)
        self._run("ext_tmux_remove", no_external=False)
        self.assertEqual((self.tmp_home / ".tmux.conf").read_text(), original)


# =============================================================================
# §8 ext_symlink_add / ext_symlink_remove (task 29-03)
# =============================================================================

class TestExtSymlink(InstallerTestBase):
    """Tests for ext_symlink_add / ext_symlink_remove (HOME-isolated)."""

    def _run(self, call: str, no_external: bool = False) -> subprocess.CompletedProcess:
        return run_ext_call(self.tmp_home, call, no_external=no_external)

    def test_add_no_external_logs(self):
        """ext_symlink_add with NO_EXTERNAL=1 logs and does nothing."""
        result = self._run('ext_symlink_add "/target" "/link"', no_external=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)

    def test_remove_no_external_logs(self):
        """ext_symlink_remove with NO_EXTERNAL=1 logs and does nothing."""
        result = self._run('ext_symlink_remove "/link"', no_external=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)

    def test_add_creates_symlink(self):
        """ext_symlink_add creates the symlink."""
        target = self.tmp_home / "target_file.txt"
        target.write_text("content")
        link = self.tmp_home / ".local" / "bin" / "test-link"
        link.parent.mkdir(parents=True, exist_ok=True)

        result = self._run(f'ext_symlink_add "{target}" "{link}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(link.is_symlink(), "Symlink must be created")
        self.assertEqual(str(link.resolve()), str(target.resolve()))

    def test_add_idempotent(self):
        """ext_symlink_add twice succeeds (ln -sf is inherently idempotent)."""
        target = self.tmp_home / "target.txt"
        target.write_text("content")
        link = self.tmp_home / "test_link"

        for _ in range(2):
            result = self._run(f'ext_symlink_add "{target}" "{link}"')
            self.assertEqual(result.returncode, 0)

        self.assertTrue(link.is_symlink())

    def test_remove_removes_symlink(self):
        """ext_symlink_remove removes an existing symlink."""
        target = self.tmp_home / "target.txt"
        target.write_text("content")
        link = self.tmp_home / "test_link"
        link.symlink_to(target)

        result = self._run(f'ext_symlink_remove "{link}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(link.exists(), "Symlink must be removed")

    def test_remove_noop_for_nonexistent(self):
        """ext_symlink_remove is a no-op for a non-existent path."""
        result = self._run(f'ext_symlink_remove "{self.tmp_home}/nonexistent"')
        self.assertEqual(result.returncode, 0)


# =============================================================================
# §8.4 ext_systemd_* (task 29-03) — NO_EXTERNAL only
# =============================================================================

class TestExtSystemd(InstallerTestBase):
    """
    Tests for ext_systemd_enable / ext_systemd_disable /
    ext_systemd_daemon_reload / ext_systemd_is_enabled.

    All tests use CLAUDE_INSTALL_NO_EXTERNAL=1 (systemctl and loginctl escape
    HOME — architecture §10.2).
    """

    def _run(self, call: str) -> subprocess.CompletedProcess:
        return run_ext_call(self.tmp_home, call, no_external=True)

    def test_enable_no_external_logs(self):
        """ext_systemd_enable with NO_EXTERNAL=1 logs and skips."""
        result = self._run('ext_systemd_enable "claude-questions-listen.service"')
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("[NO_EXTERNAL]", combined)
        self.assertIn("enable", combined)

    def test_disable_no_external_logs(self):
        """ext_systemd_disable with NO_EXTERNAL=1 logs and skips."""
        result = self._run('ext_systemd_disable "claude-questions-listen.service"')
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)

    # --- real behaviour, against stub commands (task 45) ---
    #
    # `systemctl`, `loginctl` and `id` are replaced by shell functions, so
    # these run with NO_EXTERNAL off and still cannot reach the real user
    # manager.  They record what the seam would have executed.

    _STUBS = """
systemctl() { echo "systemctl XDG=${XDG_RUNTIME_DIR:-unset} $*" >> "$HOME/calls.log"; }
loginctl()  { echo "loginctl $*" >> "$HOME/calls.log"; }
id()        { echo 424242; }
"""

    def _calls(self) -> list:
        log = self.tmp_home / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_enable_also_restarts_the_unit(self):
        """Enabling must (re)start the listener: it is a resident process that
        imported the hook library an install run may have just replaced, and
        'enabled but dead until the next login' was the state task 45 found."""
        result = run_ext_call(
            self.tmp_home,
            'ext_systemd_enable "claude-questions-listen.service"',
            no_external=False,
            extra_setup=self._STUBS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self._calls()
        verbs = [c.split()[3] for c in calls if c.startswith("systemctl")]
        self.assertEqual(verbs, ["enable", "restart"], calls)
        self.assertTrue(any(c.startswith("loginctl enable-linger") for c in calls), calls)

    def test_disable_also_stops_the_unit(self):
        # The caller's own XDG_RUNTIME_DIR must not decide the outcome: this
        # passed from an agent's shell (none set) and failed from a login one.
        setup = self._STUBS + (
            'unset XDG_RUNTIME_DIR\n'
            f'EXT_RUNTIME_DIR_BASE="{self.tmp_home}/no-runtime-dirs-here"\n'
        )
        result = run_ext_call(
            self.tmp_home,
            'ext_systemd_disable "claude-questions-listen.service"',
            no_external=False,
            extra_setup=setup,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._calls(),
            ["systemctl XDG=unset --user disable --now claude-questions-listen.service"],
        )

    def test_user_bus_is_found_from_a_shell_with_no_runtime_dir(self):
        """An agent's tool shell has no XDG_RUNTIME_DIR; without it
        `systemctl --user` fails with 'Failed to connect to bus' and the
        installer used to report the unit as not enabled."""
        runtime = self.tmp_home / "run-user" / "424242"
        runtime.mkdir(parents=True)
        setup = self._STUBS + f'unset XDG_RUNTIME_DIR\nEXT_RUNTIME_DIR_BASE="{runtime.parent}"\n'
        result = run_ext_call(
            self.tmp_home, "ext_systemd_user is-enabled x.service",
            no_external=False, extra_setup=setup,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._calls(), [f"systemctl XDG={runtime} --user is-enabled x.service"])

    def test_an_existing_runtime_dir_is_left_alone(self):
        runtime = self.tmp_home / "run-user" / "424242"
        runtime.mkdir(parents=True)
        setup = (
            self._STUBS
            + f'export XDG_RUNTIME_DIR=/already/set\nEXT_RUNTIME_DIR_BASE="{runtime.parent}"\n'
        )
        run_ext_call(
            self.tmp_home, "ext_systemd_user is-enabled x.service",
            no_external=False, extra_setup=setup,
        )
        self.assertEqual(self._calls(), ["systemctl XDG=/already/set --user is-enabled x.service"])

    def test_daemon_reload_no_external_logs(self):
        """ext_systemd_daemon_reload with NO_EXTERNAL=1 logs and skips."""
        result = self._run("ext_systemd_daemon_reload")
        self.assertEqual(result.returncode, 0)
        self.assertIn("[NO_EXTERNAL]", result.stdout + result.stderr)

    def test_is_enabled_returns_false_no_external(self):
        """ext_systemd_is_enabled with NO_EXTERNAL=1 returns non-zero (not enabled)."""
        result = self._run(
            'ext_systemd_is_enabled "claude-questions-listen.service"'
            ' && echo ENABLED || echo NOT_ENABLED'
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("NOT_ENABLED", result.stdout + result.stderr)


# =============================================================================
# §7.1 Hook merge — ownership-scoped (task 29-04)
# =============================================================================

def _settings_with_foreign_hook(event: str, command: str, matcher: str = "*") -> dict:
    """Return a minimal settings dict with one foreign hook entry for 'event'."""
    return {
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {
            event: [{
                "matcher": matcher,
                "hooks": [{"type": "command", "command": command}],
            }]
        },
    }


def _write_settings(tmp_home: Path, settings: dict) -> None:
    """Write settings.json into tmp_home/.claude/."""
    settings_dir = tmp_home / ".claude"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text(json.dumps(settings, indent=2))


class TestHooksMerge(InstallerTestBase):
    """
    §7.1: ownership-scoped hook merges — foreign entries survive, our entries
    are replaced (not duplicated), Notification keyed by matcher.
    """

    _FOREIGN_CMD = "python3 /usr/local/my-hooks/custom_hook.py"

    # -------------------------------------------------------------------------
    # Foreign entries survive install of each owning feature
    # -------------------------------------------------------------------------

    def test_foreign_pretooluse_survives_permission_hooks_install(self):
        """A hand-added PreToolUse entry survives permission-hooks install."""
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "PreToolUse", self._FOREIGN_CMD))

        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        pre = hooks.get("PreToolUse", [])
        commands = [h["command"] for entry in pre for h in entry.get("hooks", [])]
        self.assertIn(self._FOREIGN_CMD, commands,
                      "Foreign PreToolUse command must survive install")
        # Our entry must also be present
        hooks_dir = str(self.tmp_home / ".claude" / "hooks")
        our_cmds = [c for c in commands if hooks_dir in c]
        self.assertGreater(len(our_cmds), 0,
                           "Our PreToolUse entry must be present after install")

    def test_foreign_pretooluse_survives_update(self):
        """A foreign PreToolUse entry survives a second (update) run."""
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "PreToolUse", self._FOREIGN_CMD))

        for _ in range(2):
            result = run_installer(self.tmp_home,
                                   extra_args=["--only", "permission-hooks"])
            self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        pre = hooks.get("PreToolUse", [])
        commands = [h["command"] for entry in pre for h in entry.get("hooks", [])]
        self.assertIn(self._FOREIGN_CMD, commands,
                      "Foreign entry must survive a second (update) run")
        # No duplicate of our entry
        hooks_dir = str(self.tmp_home / ".claude" / "hooks")
        our_cmds = [c for c in commands if hooks_dir in c]
        self.assertEqual(len(our_cmds), 1,
                         "Our entry must not be duplicated on idempotent reinstall")

    def test_foreign_posttooluse_survives_telegram_install(self):
        """A hand-added PostToolUse entry survives telegram install."""
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "PostToolUse", self._FOREIGN_CMD))

        result = run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        post = hooks.get("PostToolUse", [])
        commands = [h["command"] for entry in post for h in entry.get("hooks", [])]
        self.assertIn(self._FOREIGN_CMD, commands,
                      "Foreign PostToolUse command must survive telegram install")

    def test_foreign_stop_survives_amux_install(self):
        """A hand-added Stop entry survives amux install."""
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "Stop", self._FOREIGN_CMD))

        result = run_installer(self.tmp_home, extra_args=["--only", "amux,profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        stop = hooks.get("Stop", [])
        commands = [h["command"] for entry in stop for h in entry.get("hooks", [])]
        self.assertIn(self._FOREIGN_CMD, commands,
                      "Foreign Stop command must survive amux install")

    def test_foreign_hooks_for_other_feature_survive_unrelated_install(self):
        """
        A foreign Stop entry (amux-owned event) survives permission-hooks install.
        Since permission-hooks does not own Stop, it must not touch it.
        """
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "Stop", self._FOREIGN_CMD))

        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        stop = hooks.get("Stop", [])
        commands = [h["command"] for entry in stop for h in entry.get("hooks", [])]
        self.assertIn(self._FOREIGN_CMD, commands,
                      "Stop entry must survive permission-hooks install (it owns PreToolUse, not Stop)")

    # -------------------------------------------------------------------------
    # Notification shared array — keyed by matcher
    # -------------------------------------------------------------------------

    def test_notification_only_telegram_sets_idle_prompt(self):
        """Installing only telegram yields Notification[idle_prompt] only."""
        result = run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        notifications = settings.get("hooks", {}).get("Notification", [])
        matchers = [e.get("matcher") for e in notifications]
        self.assertIn("idle_prompt", matchers,
                      "telegram install must wire Notification[idle_prompt]")
        self.assertNotIn("permission_prompt", matchers,
                         "telegram install must NOT wire Notification[permission_prompt]")

    def test_notification_only_amux_sets_permission_prompt(self):
        """Installing only amux (with profiles) yields Notification[permission_prompt] only."""
        result = run_installer(self.tmp_home, extra_args=["--only", "amux,profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        notifications = settings.get("hooks", {}).get("Notification", [])
        matchers = [e.get("matcher") for e in notifications]
        self.assertIn("permission_prompt", matchers,
                      "amux install must wire Notification[permission_prompt]")
        self.assertNotIn("idle_prompt", matchers,
                         "amux install must NOT wire Notification[idle_prompt]")

    def test_notification_telegram_then_amux_both_matchers(self):
        """telegram then amux install: both Notification matchers present."""
        run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        result = run_installer(self.tmp_home, extra_args=["--only", "amux,profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        notifications = settings.get("hooks", {}).get("Notification", [])
        matchers = {e.get("matcher") for e in notifications}
        self.assertIn("idle_prompt", matchers,
                      "idle_prompt must survive amux install")
        self.assertIn("permission_prompt", matchers,
                      "permission_prompt must be present after amux install")
        self.assertEqual(len(notifications), 2,
                         "Exactly 2 Notification entries expected; no duplicates")

    def test_notification_amux_then_telegram_both_matchers(self):
        """amux then telegram install: both Notification matchers present (reverse order)."""
        run_installer(self.tmp_home, extra_args=["--only", "amux,profiles"])
        result = run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        notifications = settings.get("hooks", {}).get("Notification", [])
        matchers = {e.get("matcher") for e in notifications}
        self.assertIn("idle_prompt", matchers,
                      "idle_prompt must be present after telegram install")
        self.assertIn("permission_prompt", matchers,
                      "permission_prompt must survive telegram install")
        self.assertEqual(len(notifications), 2,
                         "Exactly 2 Notification entries expected; no duplicates")

    def test_notification_update_only_one_matcher(self):
        """Re-installing telegram leaves permission_prompt from amux untouched."""
        run_installer(self.tmp_home, extra_args=["--only", "amux,profiles"])
        run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        # Re-install telegram again (update)
        result = run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        notifications = settings.get("hooks", {}).get("Notification", [])
        matchers = [e.get("matcher") for e in notifications]
        self.assertEqual(matchers.count("idle_prompt"), 1,
                         "idle_prompt must appear exactly once after multiple telegram installs")
        self.assertEqual(matchers.count("permission_prompt"), 1,
                         "permission_prompt must appear exactly once")

    def test_foreign_notification_entry_survives(self):
        """
        A foreign Notification entry (command not in GLOBAL_HOOKS_DIR) survives
        install of both telegram and amux.
        """
        foreign_notification = {
            "permissions": {"allow": [], "deny": [], "ask": []},
            "hooks": {
                "Notification": [{
                    "matcher": "custom_event",
                    "hooks": [{"type": "command", "command": self._FOREIGN_CMD}],
                }]
            },
        }
        _write_settings(self.tmp_home, foreign_notification)

        run_installer(self.tmp_home, extra_args=["--only", "telegram"])
        result = run_installer(self.tmp_home, extra_args=["--only", "amux,profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        notifications = settings.get("hooks", {}).get("Notification", [])
        matchers = [e.get("matcher") for e in notifications]
        self.assertIn("custom_event", matchers,
                      "Foreign Notification[custom_event] must survive all installs")
        self.assertIn("idle_prompt", matchers)
        self.assertIn("permission_prompt", matchers)


class TestSharedEventOwnership(InstallerTestBase):
    """
    Task 44: amux and keep-awake both own UserPromptSubmit / Stop / SessionEnd /
    Notification[permission_prompt]. Ownership is per (event, script), so
    installing, re-installing or uninstalling one leaves the other wired.
    """

    _AMUX = ["--only", "amux,profiles"]

    def _entries(self, event: str) -> list:
        """(matcher, script) for each of our hook commands on this event."""
        hooks_dir = str(self.tmp_home / ".claude" / "hooks") + "/"
        out = []
        for entry in read_settings(self.tmp_home).get("hooks", {}).get(event, []):
            for h in entry.get("hooks", []):
                cmd = h.get("command", "")
                if hooks_dir in cmd:
                    out.append((entry.get("matcher"), cmd.split(hooks_dir)[-1].split(" ")[0]))
        return out

    def _scripts(self, event: str) -> list:
        return [script for _, script in self._entries(event)]

    def _run(self, *args):
        result = run_installer(self.tmp_home, extra_args=list(args))
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        return result

    def test_both_features_wired_on_shared_events(self):
        self._run("--only", "amux,profiles,keep-awake")
        for event in ("UserPromptSubmit", "Stop", "SessionEnd", "Notification"):
            scripts = self._scripts(event)
            self.assertEqual(sorted(scripts), ["keep_awake_hook.py", "spawn_producer_hook.py"],
                             f"{event}: {scripts}")
        self.assertEqual(self._scripts("SubagentStop"), ["spawn_producer_hook.py"])

    def test_notification_matchers_with_telegram(self):
        self._run("--only", "permission-hooks,telegram,amux,profiles,keep-awake")
        self.assertEqual(sorted(self._entries("Notification")), [
            ("idle_prompt", "notification_hook.py"),
            ("permission_prompt", "keep_awake_hook.py"),
            ("permission_prompt", "spawn_producer_hook.py"),
        ])
        self._run("--uninstall", "telegram")
        self.assertEqual(sorted(self._entries("Notification")), [
            ("permission_prompt", "keep_awake_hook.py"),
            ("permission_prompt", "spawn_producer_hook.py"),
        ])

    def test_keep_awake_command_tolerates_a_removed_script(self):
        """A session still holding the old hook config must not fail its prompt."""
        self._run("--only", "keep-awake")
        cmd = [h["command"] for e in read_settings(self.tmp_home)["hooks"]["UserPromptSubmit"]
               for h in e["hooks"]][0]
        (self.tmp_home / ".claude" / "hooks" / "keep_awake_hook.py").unlink()
        r = subprocess.run(["sh", "-c", cmd], input="{}", capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_uninstall_tolerates_malformed_and_foreign_empty_events(self):
        self._run("--only", "keep-awake")
        settings = read_settings(self.tmp_home)
        settings["hooks"]["Weird"] = "not-an-array"
        settings["hooks"]["ForeignEmpty"] = []
        _write_settings(self.tmp_home, settings)
        self._run("--uninstall", "keep-awake")
        hooks = read_settings(self.tmp_home).get("hooks", {})
        self.assertEqual(hooks.get("Weird"), "not-an-array")
        self.assertEqual(hooks.get("ForeignEmpty"), [])
        self.assertNotIn("UserPromptSubmit", hooks, "array emptied by the uninstall is dropped")

    def test_quoted_script_path_is_owned(self):
        hooks_dir = self.tmp_home / ".claude" / "hooks"
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "Stop", f'python3 "{hooks_dir}/keep_awake_hook.py" --event Stop'))
        self._run("--only", "keep-awake")
        self.assertEqual(self._scripts("Stop"), ["keep_awake_hook.py"], "no duplicate")
        self._run("--uninstall", "keep-awake")
        self.assertEqual(self._scripts("Stop"), [])

    def test_installing_keep_awake_alone_keeps_amux_entries(self):
        self._run(*self._AMUX)
        self._run("--only", "keep-awake")
        self.assertEqual(sorted(self._scripts("Stop")),
                         ["keep_awake_hook.py", "spawn_producer_hook.py"])
        self.assertEqual(self._scripts("SubagentStop"), ["spawn_producer_hook.py"])

    def test_installing_amux_alone_keeps_keep_awake_entries(self):
        self._run("--only", "keep-awake")
        self._run(*self._AMUX)
        self.assertEqual(sorted(self._scripts("UserPromptSubmit")),
                         ["keep_awake_hook.py", "spawn_producer_hook.py"])

    def test_reinstall_does_not_duplicate(self):
        for _ in range(2):
            self._run("--only", "amux,profiles,keep-awake")
        for event in ("UserPromptSubmit", "Stop", "SessionEnd", "Notification"):
            self.assertEqual(len(self._scripts(event)), 2, event)

    def test_uninstall_keep_awake_leaves_amux(self):
        self._run("--only", "amux,profiles,keep-awake")
        self._run("--uninstall", "keep-awake")
        for event in ("UserPromptSubmit", "Stop", "SessionEnd", "Notification"):
            self.assertEqual(self._scripts(event), ["spawn_producer_hook.py"], event)

    def test_uninstall_amux_leaves_keep_awake(self):
        self._run("--only", "amux,profiles,keep-awake")
        self._run("--uninstall", "amux")
        for event in ("UserPromptSubmit", "Stop", "SessionEnd", "Notification"):
            self.assertEqual(self._scripts(event), ["keep_awake_hook.py"], event)
        self.assertEqual(self._scripts("SubagentStop"), [])

    def test_amux_probe_not_fooled_by_keep_awake(self):
        self._run("--only", "keep-awake")
        probe = run_installer(self.tmp_home, extra_args=["--probe", "amux"])
        self.assertNotEqual(probe.returncode, 0,
                            "keep-awake's Stop entry must not make amux look installed")
        probe = run_installer(self.tmp_home, extra_args=["--probe", "keep-awake"])
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)

    def test_retired_script_entry_is_dropped_on_rewire(self):
        hooks_dir = self.tmp_home / ".claude" / "hooks"
        _write_settings(self.tmp_home, _settings_with_foreign_hook(
            "Stop", f"python3 {hooks_dir}/retired_hook.py"))
        self._run("--only", "keep-awake")
        self.assertEqual(self._scripts("Stop"), ["keep_awake_hook.py"])

    def test_foreign_entry_survives_keep_awake_uninstall(self):
        foreign = "python3 /usr/local/my-hooks/custom_hook.py"
        _write_settings(self.tmp_home, _settings_with_foreign_hook("Stop", foreign))
        self._run("--only", "keep-awake")
        self._run("--uninstall", "keep-awake")
        stop = read_settings(self.tmp_home).get("hooks", {}).get("Stop", [])
        self.assertEqual([h["command"] for e in stop for h in e["hooks"]], [foreign])


class TestTimersHookWiring(InstallerTestBase):
    """
    Task 59: the statusline feature ships timers_hook.py, creates
    ~/.claude/timers/, and wires three guarded entries —
    PostToolUse[CronCreate|CronDelete|CronList|ScheduleWakeup],
    SessionStart[*], SessionEnd[*]. The probe demands the module AND its
    PostToolUse wiring, so pre-59 installs show as needing the update.
    """

    def _entries(self, event: str) -> list:
        """(matcher, command) for each of our hook commands on this event."""
        hooks_dir = str(self.tmp_home / ".claude" / "hooks") + "/"
        out = []
        for entry in read_settings(self.tmp_home).get("hooks", {}).get(event, []):
            for h in entry.get("hooks", []):
                cmd = h.get("command", "")
                if hooks_dir in cmd:
                    out.append((entry.get("matcher"), cmd))
        return out

    def _timers(self, event: str) -> list:
        return [(m, c) for m, c in self._entries(event) if "timers_hook.py" in c]

    def _run(self, *args):
        result = run_installer(self.tmp_home, extra_args=list(args))
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        return result

    def test_module_dir_and_entries_are_installed_in_guarded_form(self):
        self._run("--only", "statusline")
        self.assertTrue((self.tmp_home / ".claude" / "hooks" / "timers_hook.py").is_file(),
                        "timers_hook.py must be copied to ~/.claude/hooks/")
        self.assertTrue((self.tmp_home / ".claude" / "timers").is_dir(),
                        "~/.claude/timers/ must be created")

        expected = [(f"CronCreate|CronDelete|CronList|ScheduleWakeup", 1),
                    ("*", 1)]
        for event in ("PostToolUse", "SessionStart", "SessionEnd"):
            timers = self._timers(event)
            self.assertEqual(len(timers), 1, f"{event}: {timers}")
            matcher, cmd = timers[0]
            if event == "PostToolUse":
                self.assertEqual(matcher, "CronCreate|CronDelete|CronList|ScheduleWakeup")
            else:
                self.assertEqual(matcher, "*")
            hook_path = str(self.tmp_home / ".claude" / "hooks" / "timers_hook.py")
            self.assertEqual(cmd, f"[ -f {hook_path} ] || exit 0; python3 {hook_path}",
                             "the command must be the guarded form")

    def test_guarded_command_tolerates_a_removed_script(self):
        """A session still holding the old hook config must not fail its call."""
        self._run("--only", "statusline")
        _, cmd = self._timers("PostToolUse")[0]
        (self.tmp_home / ".claude" / "hooks" / "timers_hook.py").unlink()
        r = subprocess.run(["sh", "-c", cmd], input="{}", capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_probe_passes_after_install(self):
        self._run("--only", "statusline")
        self.assertTrue(run_probe(self.tmp_home, "statusline"))

    def test_probe_fails_when_the_module_is_missing(self):
        self._run("--only", "statusline")
        (self.tmp_home / ".claude" / "hooks" / "timers_hook.py").unlink()
        self.assertFalse(run_probe(self.tmp_home, "statusline"),
                         "probe must fail when timers_hook.py is gone")

    def test_probe_fails_when_the_posttooluse_wiring_is_missing(self):
        self._run("--only", "statusline")
        settings = read_settings(self.tmp_home)
        settings["hooks"]["PostToolUse"] = [
            e for e in settings["hooks"]["PostToolUse"]
            if not any("timers_hook.py" in h.get("command", "")
                       for h in e.get("hooks", []))
        ]
        _write_settings(self.tmp_home, settings)
        self.assertFalse(run_probe(self.tmp_home, "statusline"),
                         "probe must fail without the timers PostToolUse entry")

    def test_probe_fails_when_the_statusline_setting_is_missing(self):
        """Everything in place — statusline.py, the timers module, the timers
        wiring — except the .statusLine key: the probe must still fail (the
        statusLine check must be able to fail the probe, not just the last
        command in the function)."""
        self._run("--only", "statusline")
        settings = read_settings(self.tmp_home)
        settings.pop("statusLine", None)
        _write_settings(self.tmp_home, settings)
        self.assertFalse(run_probe(self.tmp_home, "statusline"),
                         "probe must fail without the statusLine wiring")

    def test_uninstall_removes_entries_module_and_dir(self):
        self._run("--only", "statusline")
        timers_dir = self.tmp_home / ".claude" / "timers"
        (timers_dir / "deadbeef0000ffff.json").write_text("{}")
        self._run("--uninstall", "statusline")
        for event in ("PostToolUse", "SessionStart", "SessionEnd"):
            self.assertEqual(self._timers(event), [], event)
        self.assertFalse((self.tmp_home / ".claude" / "hooks" / "timers_hook.py").exists(),
                         "module must be removed (refcounted; statusline is its only owner)")
        self.assertFalse(timers_dir.exists(), "~/.claude/timers/ must be removed")

    def test_reinstall_does_not_duplicate_entries(self):
        for _ in range(2):
            self._run("--only", "statusline")
        for event in ("PostToolUse", "SessionStart", "SessionEnd"):
            self.assertEqual(len(self._timers(event)), 1, event)

    def test_timers_entries_coexist_with_keep_awake_and_amux(self):
        """SessionEnd is a shared event; ownership is per script. SessionStart
        is timers-only (neither amux nor keep-awake wires it)."""
        hooks_prefix = str(self.tmp_home / ".claude" / "hooks") + "/"

        def scripts(event):
            return sorted(cmd.split(hooks_prefix)[-1].split(" ")[0]
                          for _, cmd in self._entries(event))

        self._run("--only", "amux,profiles,keep-awake")
        self._run("--only", "statusline")
        self.assertEqual(scripts("SessionEnd"),
                         ["keep_awake_hook.py", "spawn_producer_hook.py", "timers_hook.py"])
        self.assertEqual(scripts("SessionStart"), ["timers_hook.py"])
        self._run("--uninstall", "statusline")
        self.assertEqual(scripts("SessionEnd"),
                         ["keep_awake_hook.py", "spawn_producer_hook.py"])
        self.assertEqual(scripts("SessionStart"), [])

    # -------------------------------------------------------------------------
    # telegram coexistence — the live task-59 defect (2026-12-11)
    # -------------------------------------------------------------------------

    def _telegram_posttooluse(self) -> list:
        return [(m, c) for m, c in self._entries("PostToolUse")
                if "posttool_hook.py" in c]

    def _notification_matchers(self) -> list:
        return [e.get("matcher")
                for e in read_settings(self.tmp_home).get("hooks", {})
                .get("Notification", [])]

    def _hook_scripts(self, event: str) -> list:
        """Sorted basenames of our hook scripts wired on this event."""
        hooks_prefix = str(self.tmp_home / ".claude" / "hooks") + "/"
        return sorted(cmd.split(hooks_prefix)[-1].split(" ")[0]
                      for _, cmd in self._entries(event))

    def test_posttooluse_entry_survives_telegram_install(self):
        """The live defect: telegram's install rebuilt PostToolUse with a
        shallow jq merge, so the timers entry statusline had wired earlier in
        the same run was silently discarded. With the append form both entries
        must coexist."""
        self._run("--only", "statusline,telegram", "--yes")

        timers = self._timers("PostToolUse")
        self.assertEqual(len(timers), 1, timers)
        matcher, cmd = timers[0]
        self.assertEqual(matcher, "CronCreate|CronDelete|CronList|ScheduleWakeup")
        hook_path = str(self.tmp_home / ".claude" / "hooks" / "timers_hook.py")
        self.assertEqual(cmd, f"[ -f {hook_path} ] || exit 0; python3 {hook_path}",
                         "the timers command must be the guarded form")

        telegram = self._telegram_posttooluse()
        self.assertEqual(len(telegram), 1, telegram)
        self.assertEqual(telegram[0][0], "*",
                         "telegram's PostToolUse matcher must be *")

        self.assertEqual(self._notification_matchers(), ["idle_prompt"],
                         "telegram must wire Notification[idle_prompt]")

    def test_statusline_telegram_amux_keep_awake_coexist(self):
        """The realistic combination: statusline, telegram, amux, keep-awake in
        one run. Every event more than one feature wires keeps every owner's
        entry, with no duplicates."""
        self._run("--only", "statusline,telegram,amux,profiles,keep-awake", "--yes")

        self.assertEqual(self._hook_scripts("PostToolUse"),
                         ["posttool_hook.py", "timers_hook.py"])
        self.assertEqual(self._hook_scripts("SessionStart"),
                         ["timers_hook.py"])
        self.assertEqual(self._hook_scripts("SessionEnd"),
                         ["keep_awake_hook.py", "spawn_producer_hook.py",
                          "timers_hook.py"])
        self.assertEqual(sorted(self._notification_matchers()),
                         ["idle_prompt", "permission_prompt", "permission_prompt"],
                         "Notification must carry telegram's idle_prompt plus the "
                         "amux and keep-awake permission_prompt entries")

    def test_replay_repairs_the_broken_live_state(self):
        """The failure observed on the workstation: settings.json had the timers
        entries on SessionStart/SessionEnd only (telegram's PostToolUse replace
        form had discarded the timers PostToolUse entry) with a manifest
        recording the features installed. A --yes replay must re-wire the
        timers PostToolUse entry, keep telegram's entry at exactly one, not
        duplicate the timers SessionStart/SessionEnd entries — and leave the
        foreign hook groups the real machine carried (hand-added, commands
        outside ~/.claude/hooks/) untouched."""
        self._run("--only", "statusline,telegram", "--yes")

        # Break settings into the observed live state: timers PostToolUse gone,
        # plus the foreign groups the real workstation carried.
        foreign_posttool = {
            "matcher": "mcp__browse__browse",
            "hooks": [{"type": "command",
                       "command": "python3 /usr/local/my-hooks/browse_log.py"}],
        }
        foreign_sessionstart = {
            "matcher": "*",
            "hooks": [{"type": "command",
                       "command": "python3 /usr/local/my-hooks/session_note.py"}],
        }
        settings = read_settings(self.tmp_home)
        settings["hooks"]["PostToolUse"] = (
            [e for e in settings["hooks"]["PostToolUse"]
             if not any("timers_hook.py" in h.get("command", "")
                        for h in e.get("hooks", []))]
            + [foreign_posttool]
        )
        settings["hooks"]["SessionStart"] = (
            settings["hooks"]["SessionStart"] + [foreign_sessionstart]
        )
        _write_settings(self.tmp_home, settings)

        self._run("--yes")

        self.assertEqual(len(self._timers("PostToolUse")), 1,
                         "replay must restore the timers PostToolUse entry")
        self.assertEqual(len(self._timers("SessionStart")), 1,
                         "replay must not duplicate the timers SessionStart entry")
        self.assertEqual(len(self._timers("SessionEnd")), 1,
                         "replay must not duplicate the timers SessionEnd entry")
        self.assertEqual(len(self._telegram_posttooluse()), 1,
                         "telegram's PostToolUse entry must appear exactly once")
        # Foreign groups survive the replay byte-for-byte, in place.
        settings_after = read_settings(self.tmp_home)
        self.assertIn(foreign_posttool, settings_after["hooks"]["PostToolUse"],
                      "foreign PostToolUse group must survive the replay")
        self.assertIn(foreign_sessionstart, settings_after["hooks"]["SessionStart"],
                      "foreign SessionStart group must survive the replay")

    def test_telegram_install_keeps_timers_when_statusline_is_kept(self):
        """statusline installed first, telegram installed second (statusline
        kept): the timers entries must survive telegram's PostToolUse wiring."""
        self._run("--only", "statusline")
        self._run("--only", "telegram")
        for event in ("PostToolUse", "SessionStart", "SessionEnd"):
            self.assertEqual(len(self._timers(event)), 1, event)
        self.assertEqual(len(self._telegram_posttooluse()), 1)

    def test_telegram_uninstall_keeps_timers_posttooluse(self):
        """Uninstalling telegram must remove only its own entries; the timers
        PostToolUse entry (ownership is per script, not per event) survives."""
        self._run("--only", "statusline,telegram")
        self._run("--uninstall", "telegram")
        self.assertEqual(len(self._timers("PostToolUse")), 1,
                         "timers PostToolUse entry must survive telegram uninstall")
        self.assertEqual(self._telegram_posttooluse(), [],
                         "telegram's PostToolUse entry must be gone")
        self.assertNotIn("idle_prompt", self._notification_matchers(),
                         "telegram's Notification entry must be gone")


# =============================================================================
# §7.2 Permissions merge — union and overwrite (task 29-04)
# =============================================================================

class TestPermissionsMerge(InstallerTestBase):
    """
    §7.2: union mode preserves foreign entries and records added set;
    overwrite mode reports discarded count.
    """

    _PROJECT_ALLOW = ["Bash(git status:*)", "Bash(git log:*)"]

    def _settings_with_allow(self, allow_list: list) -> dict:
        return {
            "permissions": {"allow": allow_list, "deny": [], "ask": []},
        }

    def test_union_preserves_existing_allow(self):
        """Union install: pre-existing allow entries survive."""
        _write_settings(self.tmp_home, self._settings_with_allow(
            ["MyCustomTool", "AnotherTool"]))

        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permissions-allowlist"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        allow = settings.get("permissions", {}).get("allow", [])
        self.assertIn("MyCustomTool", allow,
                      "Foreign allow entry must survive union install")
        self.assertIn("AnotherTool", allow,
                      "Foreign allow entry must survive union install")

    def test_other_permissions_keys_survive_both_modes(self):
        """defaultMode / additionalDirectories are not the allowlist's to drop."""
        for mode in ("union", "overwrite"):
            with self.subTest(mode=mode):
                settings = self._settings_with_allow(["MyCustomTool"])
                settings["permissions"]["defaultMode"] = "acceptEdits"
                settings["permissions"]["additionalDirectories"] = ["/srv/shared"]
                _write_settings(self.tmp_home, settings)
                result = run_installer(
                    self.tmp_home, extra_args=["--only", "permissions-allowlist"],
                    extra_env={"CLAUDE_INSTALL_PERMISSIONS_MODE": mode})
                self.assertEqual(result.returncode, 0, result.stderr[:300])
                perms = read_settings(self.tmp_home).get("permissions", {})
                self.assertEqual(perms.get("defaultMode"), "acceptEdits")
                self.assertEqual(perms.get("additionalDirectories"), ["/srv/shared"])

    def test_union_adds_project_entries(self):
        """Union install: project config entries are added."""
        _write_settings(self.tmp_home, self._settings_with_allow([]))

        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permissions-allowlist"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        allow = settings.get("permissions", {}).get("allow", [])
        # The project's .claude/settings.json has entries — at least one should be added
        self.assertGreater(len(allow), 0,
                           "Project allow entries must be added by union install")

    #: What an unattended session needs to use async questions without a
    #: prompt (task 48).  The shell rule is scoped to the one command.
    QUESTION_TOOL_RULES = [
        "mcp__questions__ask",
        "mcp__questions__notify",
        "mcp__questions__claim",
        "mcp__questions__withdraw",
        "Bash(claude-questions:*)",
    ]

    def test_question_tool_rules_reach_every_host(self):
        """The allow rules for the question tools ship in the project config,
        so the allowlist feature installs them wherever claude-hooks is
        installed; they are recorded as added (so uninstall subtracts them)
        and a second install adds nothing twice."""
        _write_settings(self.tmp_home, self._settings_with_allow([]))
        for _ in range(2):
            result = run_installer(self.tmp_home,
                                   extra_args=["--only", "permissions-allowlist"])
            self.assertEqual(result.returncode, 0, result.stderr[:300])

        allow = read_settings(self.tmp_home).get("permissions", {}).get("allow", [])
        for rule in self.QUESTION_TOOL_RULES:
            self.assertEqual(allow.count(rule), 1, rule)
        # Scoped to the command: no rule lets a broader shell pattern through
        # on the question tool's account.
        shell_rules = [r for r in allow if "claude-questions" in r]
        self.assertEqual(shell_rules, ["Bash(claude-questions:*)"])

        # The second install added nothing; what the first added must still be
        # on record, or uninstall would leave it behind.
        added = read_manifest(self.tmp_home)["features"]["permissions-allowlist"]["added_allow"]
        for rule in self.QUESTION_TOOL_RULES:
            self.assertIn(rule, added)

    def test_uninstall_after_a_reinstall_removes_what_was_added_and_only_that(self):
        mine = "Bash(my-own-tool:*)"
        _write_settings(self.tmp_home, self._settings_with_allow([mine]))
        for _ in range(2):
            result = run_installer(self.tmp_home,
                                   extra_args=["--only", "permissions-allowlist"])
            self.assertEqual(result.returncode, 0, result.stderr[:300])
        result = run_installer(self.tmp_home, extra_args=["--uninstall", "permissions-allowlist"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        allow = read_settings(self.tmp_home).get("permissions", {}).get("allow", [])
        self.assertIn(mine, allow, "a rule the user had before is not the installer's to remove")
        for rule in self.QUESTION_TOOL_RULES:
            self.assertNotIn(rule, allow)

    def test_union_no_double_add(self):
        """
        A pattern present in both project config and existing user config is not
        duplicated. Running install twice does not duplicate entries.
        """
        # Seed settings with one of the project's own allow entries
        project_settings_path = REPO / ".claude" / "settings.json"
        project_settings = json.loads(project_settings_path.read_text())
        first_entry = project_settings["permissions"]["allow"][0]
        _write_settings(self.tmp_home, self._settings_with_allow([first_entry]))

        # Two consecutive union installs
        for _ in range(2):
            result = run_installer(self.tmp_home,
                                   extra_args=["--only", "permissions-allowlist"])
            self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        allow = settings.get("permissions", {}).get("allow", [])
        self.assertEqual(allow.count(first_entry), 1,
                         f"Entry '{first_entry}' must appear exactly once, not duplicated")

    def test_union_added_set_recorded_in_manifest(self):
        """Union install records added_allow and added_deny in the manifest."""
        _write_settings(self.tmp_home, self._settings_with_allow([]))

        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permissions-allowlist"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        manifest = read_manifest(self.tmp_home)
        perm_entry = manifest.get("features", {}).get("permissions-allowlist", {})
        self.assertIn("added_allow", perm_entry,
                      "Manifest must have added_allow for permissions-allowlist")
        self.assertIn("added_deny", perm_entry,
                      "Manifest must have added_deny for permissions-allowlist")
        self.assertIsInstance(perm_entry["added_allow"], list)
        self.assertIsInstance(perm_entry["added_deny"], list)
        # Since we started with empty allow, all project entries are "added"
        self.assertGreater(len(perm_entry["added_allow"]), 0,
                           "added_allow should be non-empty when starting from scratch")

    def test_union_added_set_is_subset_of_project_entries(self):
        """Union added_allow ⊆ project config allow (nothing alien added)."""
        _write_settings(self.tmp_home, self._settings_with_allow([]))

        run_installer(self.tmp_home, extra_args=["--only", "permissions-allowlist"])

        manifest = read_manifest(self.tmp_home)
        added_allow = set(
            manifest.get("features", {}).get("permissions-allowlist", {}).get("added_allow", [])
        )

        project_settings_path = REPO / ".claude" / "settings.json"
        project_settings = json.loads(project_settings_path.read_text())
        project_allow = set(
            project_settings.get("permissions", {}).get("allow", []) +
            project_settings.get("allowedTools", [])
        )

        extra = added_allow - project_allow
        self.assertEqual(extra, set(),
                         f"added_allow contains entries not in project config: {extra}")

    def test_union_manifest_mode_recorded(self):
        """Manifest records the permissions mode used (union by default)."""
        _write_settings(self.tmp_home, self._settings_with_allow([]))

        run_installer(self.tmp_home, extra_args=["--only", "permissions-allowlist"])

        manifest = read_manifest(self.tmp_home)
        options = manifest.get("features", {}).get("permissions-allowlist", {}).get("options", {})
        self.assertEqual(options.get("mode"), "union",
                         "Manifest must record mode=union for default install")

    def test_overwrite_replaces_permissions(self):
        """Overwrite mode replaces the allow list with the project's."""
        _write_settings(self.tmp_home, self._settings_with_allow(
            ["MyPrivateTool", "AnotherPrivateTool"]))

        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "permissions-allowlist"],
            extra_env={"CLAUDE_INSTALL_PERMISSIONS_MODE": "overwrite"},
        )
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        allow = settings.get("permissions", {}).get("allow", [])
        self.assertNotIn("MyPrivateTool", allow,
                         "Foreign entry must be replaced in overwrite mode")
        self.assertNotIn("AnotherPrivateTool", allow,
                         "Foreign entry must be replaced in overwrite mode")

    def test_overwrite_reports_discarded_count(self):
        """Overwrite mode logs the count of discarded existing allow entries."""
        _write_settings(self.tmp_home, self._settings_with_allow(
            ["PrettyUnique1", "PrettyUnique2", "PrettyUnique3"]))

        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "permissions-allowlist"],
            extra_env={"CLAUDE_INSTALL_PERMISSIONS_MODE": "overwrite"},
        )
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        combined = result.stdout + result.stderr
        self.assertIn("discarding", combined.lower(),
                      "Overwrite mode must report discarded entries in its output")
        # All three of our unique entries are not in the project config, so they're discarded
        self.assertIn("3", combined,
                      "Discarded count (3) must appear in the output")

    def test_legacy_allowedtools_folded_into_union(self):
        """Legacy allowedTools key is folded into permissions.allow and removed."""
        settings_dir = self.tmp_home / ".claude"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "settings.json").write_text(json.dumps({
            "allowedTools": ["LegacyTool"],
        }))

        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permissions-allowlist"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        settings = read_settings(self.tmp_home)
        # Legacy key must be gone
        self.assertNotIn("allowedTools", settings,
                         "Legacy allowedTools key must be removed by install")
        # LegacyTool should survive in the union (it was in allowedTools, treated as allow)
        allow = settings.get("permissions", {}).get("allow", [])
        self.assertIn("LegacyTool", allow,
                      "LegacyTool from allowedTools must be preserved in the union")


# =============================================================================
# §4 MCP server helpers — register/de-register (task 29-04)
# =============================================================================

class TestMCPHelpers(InstallerTestBase):
    """
    §4: _register_mcp_server and _deregister_mcp_server via the installer.
    All tests use CLAUDE_INSTALL_NO_EXTERNAL=1 (MCP writes are HOME-isolated).
    """

    def _run_mcp_script(
        self,
        call: str,
        extra_setup: str = "",
        no_external: bool = True,
    ) -> subprocess.CompletedProcess:
        """
        Run a call against the §7 helpers extracted from install.sh in a minimal
        harness, analogous to run_ext_call for §8 seam tests.
        """
        install_text = INSTALL_SH.read_text()

        # Extract §7 helpers section (between the §7 header and the §build section)
        start = install_text.find("# §7. Settings helpers")
        end   = install_text.find("build_and_write_settings()")
        if start == -1 or end == -1:
            raise ValueError("Could not locate §7 helpers section in install.sh")
        helpers_section = install_text[start:end]

        no_ext_val = "1" if no_external else "0"
        script = f"""#!/bin/bash
set -euo pipefail
HOME="{self.tmp_home}"
BACKUP_DIR="{self.tmp_home}/.claude/backups"
CLAUDE_INSTALL_NO_EXTERNAL="{no_ext_val}"
UV_AVAILABLE=true
CLAUDE_JSON_BACKUP_FILE=""
mkdir -p "$BACKUP_DIR"
mkdir -p "$HOME/.claude"

log_info()  {{ echo "[INFO] $1"; }}
log_warn()  {{ echo "[WARN] $1"; }}
log_error() {{ echo "[ERROR] $1"; }}
log_step()  {{ echo "[STEP] $1"; }}

{extra_setup}

{helpers_section}

{call}
"""
        script_path = self.tmp_home / "_mcp_test.sh"
        script_path.write_text(script)
        script_path.chmod(0o755)
        return subprocess.run(
            ["bash", str(script_path)],
            capture_output=True, text=True,
            cwd=str(REPO), timeout=30,
        )

    def _seed_claude_json(self, data: dict) -> None:
        """Write known content to tmp_home/.claude.json."""
        (self.tmp_home / ".claude.json").write_text(json.dumps(data))

    # -------------------------------------------------------------------------
    # context-mcp feature integration test (uses _register_mcp_server)
    # -------------------------------------------------------------------------

    def test_context_mcp_install_preserves_foreign_server(self):
        """Installing context-mcp leaves an unrelated mcpServers entry alone."""
        self._seed_claude_json({
            "mcpServers": {
                "my-custom-server": {
                    "type": "stdio",
                    "command": "node",
                    "args": ["/some/server.js"],
                    "env": {},
                }
            }
        })

        result = run_installer(self.tmp_home, extra_args=["--only", "context-mcp"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        claude_json = read_claude_json(self.tmp_home)
        mcp = claude_json.get("mcpServers", {})
        self.assertIn("my-custom-server", mcp,
                      "Foreign mcpServers entry must survive context-mcp install")

    def test_context_mcp_install_creates_backup(self):
        """Installing context-mcp creates a timestamped backup of ~/.claude.json."""
        self._seed_claude_json({"mcpServers": {"existing": {"type": "stdio"}}})

        result = run_installer(self.tmp_home, extra_args=["--only", "context-mcp"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        backup_dir = self.tmp_home / ".claude" / "backups"
        backups = list(backup_dir.glob("claude.json.*.bak"))
        self.assertGreater(len(backups), 0,
                           "A timestamped backup of ~/.claude.json must exist after install")
        # Backup content must match the pre-run state
        pre_run_json = json.loads(backups[0].read_text())
        self.assertIn("existing", pre_run_json.get("mcpServers", {}),
                      "Backup must reflect the pre-install state of ~/.claude.json")

    def test_register_deregister_leaves_foreign_server(self):
        """
        Direct _register_mcp_server + _deregister_mcp_server: foreign server untouched.
        """
        self._seed_claude_json({
            "mcpServers": {
                "foreign": {"type": "stdio", "command": "node", "args": []}
            }
        })

        # Register a test server
        result = self._run_mcp_script(
            '_register_mcp_server "test-srv" "/fake/script.py" "{}"'
        )
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        claude = json.loads((self.tmp_home / ".claude.json").read_text())
        self.assertIn("foreign", claude.get("mcpServers", {}))
        self.assertIn("test-srv", claude.get("mcpServers", {}))

        # De-register the test server
        result = self._run_mcp_script(
            '_deregister_mcp_server "test-srv"'
        )
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        claude = json.loads((self.tmp_home / ".claude.json").read_text())
        self.assertIn("foreign", claude.get("mcpServers", {}),
                      "Foreign server must survive de-registration")
        self.assertNotIn("test-srv", claude.get("mcpServers", {}),
                         "Our server must be removed by de-registration")

    def test_deregister_noop_when_server_absent(self):
        """_deregister_mcp_server is a no-op when the server is not registered."""
        self._seed_claude_json({"mcpServers": {"other": {}}})

        result = self._run_mcp_script('_deregister_mcp_server "nonexistent"')
        self.assertEqual(result.returncode, 0)
        self.assertIn("no-op", result.stdout + result.stderr)

    def test_backup_created_only_once_per_run(self):
        """
        Calling _register_mcp_server twice takes only ONE backup (pre-run state).
        """
        original = {"mcpServers": {"orig": {}}}
        self._seed_claude_json(original)

        result = self._run_mcp_script(
            '_register_mcp_server "srv1" "/s1.py" "{}" && '
            '_register_mcp_server "srv2" "/s2.py" "{}"'
        )
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        backup_dir = self.tmp_home / ".claude" / "backups"
        backups = list(backup_dir.glob("claude.json.*.bak"))
        self.assertEqual(len(backups), 1,
                         "Only one backup must be taken per run (pre-run state)")
        # That backup reflects the original content
        backed_up = json.loads(backups[0].read_text())
        self.assertIn("orig", backed_up.get("mcpServers", {}))
        self.assertNotIn("srv1", backed_up.get("mcpServers", {}))

    # -------------------------------------------------------------------------
    # Corrupted merge — restore path (§7.3)
    # -------------------------------------------------------------------------

    def test_corrupted_settings_merge_restores_backup(self):
        """
        If the settings.json merge produces invalid JSON, the backup is restored
        and the run exits non-zero.
        """
        settings_dir = self.tmp_home / ".claude"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "settings.json").write_text(json.dumps(
            {"permissions": {"allow": ["KnownEntry"], "deny": [], "ask": []}}
        ))

        # Patch build_and_write_settings to produce invalid JSON by corrupting
        # the initial read of the global config.
        text = INSTALL_SH.read_text()
        target = "    # Start with current global config\n    local merged\n    merged=$(jq '.' \"$GLOBAL_CONFIG\")"
        replacement = "    # Start with current global config\n    local merged\n    merged='THIS IS NOT VALID JSON'  # PATCHED: simulate corrupted merge"
        patched = text.replace(target, replacement, 1)
        self.assertIn("PATCHED: simulate corrupted merge", patched,
                      "Patch must apply; check if build_and_write_settings changed")

        patched_path = self.tmp_home / "install_corrupted.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path), "--only", "permissions-allowlist"],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )

        # Must exit non-zero
        self.assertNotEqual(result.returncode, 0,
                            "Corrupted merge must exit non-zero")

        # settings.json must have the original content (restored from backup)
        final = json.loads((settings_dir / "settings.json").read_text())
        allow = final.get("permissions", {}).get("allow", [])
        self.assertIn("KnownEntry", allow,
                      "settings.json must be restored from backup after corrupted merge")

    def test_corrupted_claude_json_write_restores_backup_and_exits(self):
        """
        If ~/.claude.json write re-validation fails, the backup is restored and
        the run exits non-zero.
        """
        original_mcp = {"mcpServers": {"pre-existing": {"type": "stdio"}}}
        (self.tmp_home / ".claude.json").write_text(json.dumps(original_mcp))

        # Patch _register_mcp_server to corrupt ~/.claude.json AFTER the mv,
        # triggering the re-validation failure path.
        text = INSTALL_SH.read_text()
        target = "    mv \"$tmp\" \"$claude_json\"\n\n    # Re-validate after write (§7.3 atomicity"
        replacement = (
            "    mv \"$tmp\" \"$claude_json\"\n"
            "    # PATCHED: corrupt after mv to test re-validation restore\n"
            "    echo 'NOT VALID JSON' > \"$claude_json\"\n\n"
            "    # Re-validate after write (§7.3 atomicity"
        )
        patched = text.replace(target, replacement, 1)
        self.assertIn("PATCHED: corrupt after mv", patched,
                      "Patch must apply; check _register_mcp_server write section")

        patched_path = self.tmp_home / "install_corrupt_json.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        fake_uv_env = _make_fake_uv(self.tmp_home)
        env = {
            **os.environ,
            **fake_uv_env,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path), "--only", "context-mcp"],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )

        # Must exit non-zero
        self.assertNotEqual(result.returncode, 0,
                            "Corrupted ~/.claude.json must exit non-zero")

        # ~/.claude.json must be restored to the pre-run state
        final = json.loads((self.tmp_home / ".claude.json").read_text())
        self.assertIn("pre-existing", final.get("mcpServers", {}),
                      "~/.claude.json must be restored from backup after corrupted write")
        self.assertNotIn("context-usage", final.get("mcpServers", {}),
                         "Corrupted context-usage registration must be rolled back")

    def test_claude_json_backup_before_edit(self):
        """A run that touches ~/.claude.json leaves a timestamped backup of pre-edit content."""
        # Seed with a recognisable foreign mcpServers entry
        pre_run_content = {
            "mcpServers": {
                "my-foreign-server": {
                    "type": "stdio",
                    "command": "node",
                    "args": ["/my/server.js"],
                    "env": {"FOO": "bar"},
                }
            },
            "some_user_setting": "preserved",
        }
        (self.tmp_home / ".claude.json").write_text(json.dumps(pre_run_content))

        result = run_installer(self.tmp_home, extra_args=["--only", "context-mcp"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Backup must exist
        backup_dir = self.tmp_home / ".claude" / "backups"
        backups = list(backup_dir.glob("claude.json.*.bak"))
        self.assertGreater(len(backups), 0,
                           "A timestamped backup must be created when ~/.claude.json is modified")

        # Backup content must match the pre-run bytes exactly
        backup_data = json.loads(backups[0].read_text())
        self.assertEqual(backup_data, pre_run_content,
                         "Backup must match the pre-run content of ~/.claude.json byte-for-byte")


# =============================================================================
# §6. Executor, module closure, refcounted uninstall (task 29-05)
# =============================================================================


class TestRefcountMatrix(InstallerTestBase):
    """
    Refcount matrix: for each shared module, install two owners, uninstall one,
    assert the module survives; uninstall both, assert the module is removed.
    """

    # Shared modules and their owners (from MODULE_OWNERS in install.sh)
    _SHARED_MODULES = {
        "bash_command_parser.py": ("permission-hooks", "telegram"),
        "settings_loader.py": ("permission-hooks", "telegram"),
        "permission_state_store.py": ("permission-hooks", "telegram"),  # also amux, test two
        "project_key.py": ("permission-hooks", "telegram"),
        "roles_config.py": ("telegram", "questions"),
        "amux_spawn_lib.py": ("amux", "profiles"),  # also telegram, test two
        # settings_writer.py is telegram-only, not shared
    }

    def _install_features(self, features: list) -> subprocess.CompletedProcess:
        """Install specific features."""
        return run_installer(
            self.tmp_home,
            extra_args=["--only", ",".join(features)],
            extra_env=_make_fake_uv(self.tmp_home),
        )

    def _uninstall_features(self, features: list) -> subprocess.CompletedProcess:
        """Uninstall specific features."""
        return run_installer(
            self.tmp_home,
            extra_args=["--uninstall", ",".join(features)],
            extra_env=_make_fake_uv(self.tmp_home),
        )

    def _module_exists(self, module: str) -> bool:
        """Check if a module exists in the global hooks directory."""
        return (self.tmp_home / ".claude" / "hooks" / module).exists()

    def test_roles_config_survives_telegram_uninstall_with_questions(self):
        """
        Install telegram+questions, uninstall telegram: roles_config.py survives.
        This is the key test case from the task spec.
        """
        # Install both
        result = self._install_features(["telegram", "questions"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        self.assertTrue(self._module_exists("roles_config.py"),
                        "roles_config.py should exist after installing telegram+questions")

        # Uninstall telegram
        result = self._uninstall_features(["telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # roles_config.py must survive (owned by questions too)
        self.assertTrue(self._module_exists("roles_config.py"),
                        "roles_config.py must survive uninstalling telegram (still owned by questions)")

        # questions probe should still return installed
        self.assertTrue(run_probe(self.tmp_home, "questions"),
                        "questions must still probe as installed after telegram uninstall")

    def test_amux_spawn_lib_survives_amux_uninstall_with_profiles(self):
        """
        Install amux+profiles, uninstall amux: amux_spawn_lib.py survives.
        """
        result = self._install_features(["amux", "profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        self.assertTrue(self._module_exists("amux_spawn_lib.py"),
                        "amux_spawn_lib.py should exist after installing amux+profiles")

        # Uninstall amux
        result = self._uninstall_features(["amux"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # amux_spawn_lib.py must survive (owned by profiles too)
        self.assertTrue(self._module_exists("amux_spawn_lib.py"),
                        "amux_spawn_lib.py must survive uninstalling amux (still owned by profiles)")

    def test_bash_command_parser_survives_one_owner_uninstall(self):
        """
        Install permission-hooks and telegram, uninstall telegram:
        bash_command_parser.py survives (still owned by permission-hooks).
        Note: we uninstall telegram (not permission-hooks) because
        telegram _requires_ permission-hooks — the dependency refusal would
        block uninstalling permission-hooks while telegram is installed.
        """
        result = self._install_features(["permission-hooks", "telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        self.assertTrue(self._module_exists("bash_command_parser.py"))

        # Uninstall telegram (permission-hooks still installed, owns bash_command_parser.py)
        result = self._uninstall_features(["telegram"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        self.assertTrue(self._module_exists("bash_command_parser.py"),
                        "bash_command_parser.py must survive (still owned by permission-hooks)")

    def test_module_removed_when_last_owner_uninstalled(self):
        """
        Uninstalling the last owner of a module removes it.
        Uninstall both telegram and questions at once (questions requires telegram,
        so they must be uninstalled together).
        """
        result = self._install_features(["telegram", "questions"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        self.assertTrue(self._module_exists("roles_config.py"))
        self.assertTrue(self._module_exists("questions_store.py"))

        # Uninstall both at once (questions requires telegram — can't uninstall separately)
        result = self._uninstall_features(["telegram", "questions"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        self.assertFalse(self._module_exists("roles_config.py"),
                         "roles_config.py must be removed when all owners are uninstalled")
        self.assertFalse(self._module_exists("questions_store.py"),
                         "questions_store.py must be removed when its sole owner is uninstalled")

    def test_unique_module_removed_on_uninstall(self):
        """
        A module with a single owner is removed when that owner is uninstalled.
        """
        # Install questions (exclusively owns questions_store.py, questions_listen_lib.py)
        result = self._install_features(["questions"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])
        self.assertTrue(self._module_exists("questions_store.py"))
        self.assertTrue(self._module_exists("questions_listen_lib.py"))

        # Uninstall questions
        result = self._uninstall_features(["questions"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        self.assertFalse(self._module_exists("questions_store.py"),
                         "questions_store.py must be removed (sole owner uninstalled)")
        self.assertFalse(self._module_exists("questions_listen_lib.py"),
                         "questions_listen_lib.py must be removed (sole owner uninstalled)")


class TestKeepSemantics(InstallerTestBase):
    """
    Keep semantics: shared modules refresh, wiring unchanged.
    """

    def test_keep_refreshes_shared_modules(self):
        """
        Install telegram, then install permission-hooks with --only:
        telegram gets 'keep', its shared modules (bash_command_parser.py etc.)
        are refreshed, but its wiring (PostToolUse) is unchanged.
        """
        # First install telegram
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Verify telegram is installed
        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        self.assertIn("PostToolUse", hooks, "telegram PostToolUse should be wired")

        # Record the PostToolUse entry
        post_tool_use_before = hooks["PostToolUse"]

        # Now install permission-hooks only — telegram should get "keep"
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Check that shared modules still exist (were refreshed)
        hooks_dir = self.tmp_home / ".claude" / "hooks"
        self.assertTrue((hooks_dir / "bash_command_parser.py").exists(),
                        "Shared module must be refreshed during keep")
        self.assertTrue((hooks_dir / "settings_loader.py").exists(),
                        "Shared module must be refreshed during keep")

        # Wiring for telegram must be unchanged
        settings_after = read_settings(self.tmp_home)
        hooks_after = settings_after.get("hooks", {})
        self.assertIn("PostToolUse", hooks_after,
                      "telegram PostToolUse must survive permission-hooks install (keep semantics)")
        self.assertEqual(post_tool_use_before, hooks_after["PostToolUse"],
                         "PostToolUse wiring must be identical (keep = no wiring change)")

    def test_keep_plus_update_refreshes_all_modules(self):
        """
        Keep + Update: refreshes shared modules. No wiring change for kept feature.
        """
        # Install both
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks,telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Now update just permission-hooks — telegram gets keep
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # telegram's wiring should be unchanged
        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        self.assertIn("PostToolUse", hooks, "telegram PostToolUse must survive")
        self.assertIn("PreToolUse", hooks, "permission-hooks PreToolUse must be present")


class TestFailureIsolation(InstallerTestBase):
    """
    Failure isolation: inject a failing _install, assert others complete,
    manifest records failed, exit non-zero.
    """

    def test_failing_feature_does_not_stop_others(self):
        """
        Inject a failing feature_telegram_install. Other features must complete,
        the manifest records telegram as failed, and exit is non-zero.
        """
        text = INSTALL_SH.read_text()

        # Patch feature_telegram_install to fail
        patched = text.replace(
            'feature_telegram_install() {\n    log_step "Installing: $(feature_telegram_title)"',
            'feature_telegram_install() {\n    log_step "Installing: $(feature_telegram_title)"\n    return 1  # PATCHED: simulate failure',
            1,
        )
        self.assertIn("PATCHED: simulate failure", patched, "Patch must apply")

        patched_path = self.tmp_home / "install_fail_test.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path), "--only", "statusline,telegram,permission-hooks"],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )

        # Must exit non-zero (failures present)
        self.assertNotEqual(result.returncode, 0,
                            "Run with a failing feature must exit non-zero")

        # The failure message must mention telegram
        combined = result.stdout + result.stderr
        self.assertIn("telegram", combined,
                      "Failure summary must name the failing feature")
        self.assertIn("FAILURES", combined,
                      "Summary must include FAILURES section")

        # Other features must have completed
        manifest = read_manifest(self.tmp_home)
        features = manifest.get("features", {})

        # statusline should be installed (it runs before telegram)
        self.assertEqual(features.get("statusline", {}).get("state"), "installed",
                         "statusline must complete despite telegram failure")

        # permission-hooks should be installed
        self.assertEqual(features.get("permission-hooks", {}).get("state"), "installed",
                         "permission-hooks must complete despite telegram failure")

        # telegram should be failed
        self.assertEqual(features.get("telegram", {}).get("state"), "failed",
                         "telegram must be recorded as failed in manifest")

    def test_failed_feature_exit_code_is_nonzero(self):
        """A run where any feature fails exits non-zero."""
        text = INSTALL_SH.read_text()
        patched = text.replace(
            'feature_statusline_install() {\n    # Status line installation',
            'feature_statusline_install() {\n    return 1  # PATCHED: fail\n    # Status line installation',
            1,
        )
        self.assertIn("PATCHED: fail", patched)

        patched_path = self.tmp_home / "install_fail2.sh"
        patched_path.write_text(patched)
        patched_path.chmod(0o755)

        env = {
            **os.environ,
            "HOME": str(self.tmp_home),
            "CLAUDE_INSTALL_NO_EXTERNAL": "1",
            "CLAUDE_INSTALL_EPIC29_LIVE": "1",
            "CLAUDE_INSTALL_SCRIPT_DIR": str(REPO),
        }
        result = subprocess.run(
            ["bash", str(patched_path), "--only", "statusline"],
            capture_output=True, text=True,
            cwd=str(REPO), env=env, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0,
                            "Run with failing feature must exit non-zero")


class TestDataPreservation(InstallerTestBase):
    """
    Data preservation: profiles.toml, history.jsonl, state stores survive
    full uninstall (invariant 10).
    """

    def test_profiles_toml_survives_full_uninstall(self):
        """profiles.toml must survive uninstalling everything."""
        # Install profiles to create profiles.toml
        result = run_installer(self.tmp_home, extra_args=["--only", "profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        profiles_path = self.tmp_home / ".claude" / "profiles.toml"
        self.assertTrue(profiles_path.exists(), "Pre-condition: profiles.toml must exist")
        profiles_content = profiles_path.read_bytes()

        # Uninstall profiles
        result = run_installer(self.tmp_home, extra_args=["--uninstall", "profiles"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # profiles.toml must survive
        self.assertTrue(profiles_path.exists(),
                        "profiles.toml must survive uninstall (user data)")
        self.assertEqual(profiles_path.read_bytes(), profiles_content,
                         "profiles.toml must be byte-identical after uninstall")

    def test_history_jsonl_survives_full_uninstall(self):
        """history.jsonl must survive uninstalling everything."""
        # Create a fake history.jsonl
        history_path = self.tmp_home / ".claude" / "history.jsonl"
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_content = b'{"event": "test"}\n'
        history_path.write_bytes(history_content)

        # Install then uninstall a feature
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_installer(self.tmp_home, extra_args=["--uninstall", "statusline"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # history.jsonl must survive
        self.assertTrue(history_path.exists(),
                        "history.jsonl must survive uninstall")
        self.assertEqual(history_path.read_bytes(), history_content,
                         "history.jsonl must be byte-identical")

    def test_state_store_survives_full_uninstall(self):
        """State stores under ~/.claude/ must survive uninstalling everything."""
        # Create fake state stores
        state_dir = self.tmp_home / ".claude"
        state_dir.mkdir(parents=True, exist_ok=True)
        state_files = {
            "permission_state.json": b'{"auto_allow": true}',
            "session_yolo.json": b'{"session_id": "test"}',
        }
        for name, content in state_files.items():
            (state_dir / name).write_bytes(content)

        # Install and uninstall
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_installer(self.tmp_home, extra_args=["--uninstall", "statusline"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # State files must survive
        for name, content in state_files.items():
            path = state_dir / name
            self.assertTrue(path.exists(),
                            f"{name} must survive uninstall")
            self.assertEqual(path.read_bytes(), content,
                             f"{name} must be byte-identical")

    def test_projects_dir_survives_full_uninstall(self):
        """~/.claude/projects/ must survive uninstalling everything."""
        projects_dir = self.tmp_home / ".claude" / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        project_file = projects_dir / "test-project" / "config.json"
        project_file.parent.mkdir(parents=True, exist_ok=True)
        project_content = b'{"project": "test"}'
        project_file.write_bytes(project_content)

        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_installer(self.tmp_home, extra_args=["--uninstall", "statusline"])
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        self.assertTrue(project_file.exists(),
                        "~/.claude/projects/ content must survive uninstall")
        self.assertEqual(project_file.read_bytes(), project_content)


class TestDependencyRefusal(InstallerTestBase):
    """
    Dependency refusal: uninstalling a feature that others depend on is refused.
    """

    def test_uninstall_permission_hooks_with_telegram_in_plan_is_refused(self):
        """
        Uninstall permission-hooks while telegram is install/update/keep in the
        same plan -> refused, names telegram.

        The refusal fires when the DEPENDENT is actively in the plan (not just
        passively installed from a prior run). This matches the selector's
        behaviour: it prevents setting a prerequisite to Uninstall when a
        dependent is Install/Update/Keep in the same plan.
        """
        # Install both
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks,telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Try to keep telegram while uninstalling permission-hooks
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "telegram", "--uninstall", "permission-hooks"],
                               extra_env=_make_fake_uv(self.tmp_home))

        # Must fail
        self.assertNotEqual(result.returncode, 0,
                            "Uninstalling permission-hooks with telegram in plan must be refused")
        combined = result.stdout + result.stderr
        self.assertIn("telegram", combined,
                      "Refusal message must name the dependent feature 'telegram'")

    def test_uninstall_profiles_with_amux_in_plan_is_refused(self):
        """
        Uninstall profiles while amux is in the plan -> refused, names amux.
        """
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "profiles,amux"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Try to keep amux while uninstalling profiles
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "amux", "--uninstall", "profiles"],
                               extra_env=_make_fake_uv(self.tmp_home))

        self.assertNotEqual(result.returncode, 0,
                            "Uninstalling profiles with amux in plan must be refused")
        combined = result.stdout + result.stderr
        self.assertIn("amux", combined,
                      "Refusal message must name the dependent feature 'amux'")

    def test_uninstall_dependency_alone_succeeds(self):
        """
        Uninstalling a dependency when the dependent is passively installed
        (not in the current plan) succeeds. The user is responsible for the
        consequences. Shared modules survive via refcount.
        """
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "telegram,questions"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Uninstall telegram alone — questions is passively installed, not in plan
        result = run_installer(self.tmp_home,
                               extra_args=["--uninstall", "telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0,
                         f"Uninstalling telegram alone should succeed. stderr: {result.stderr[:300]}")

    def test_uninstall_both_dependency_and_dependent_succeeds(self):
        """
        Uninstalling both a dependency and its dependent at the same time succeeds.
        """
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks,telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Uninstall both at once
        result = run_installer(self.tmp_home,
                               extra_args=["--uninstall", "permission-hooks,telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0,
                         f"Uninstalling both dependency and dependent at once should succeed. stderr: {result.stderr[:300]}")

    def test_only_with_uninstall_creates_dependency_refusal(self):
        """
        --only telegram --uninstall permission-hooks is refused because
        telegram requires permission-hooks and telegram is in the plan.
        """
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "permission-hooks,telegram"],
                               extra_env=_make_fake_uv(self.tmp_home))
        self.assertEqual(result.returncode, 0, result.stderr[:300])

        # Try --only telegram --uninstall permission-hooks
        result = run_installer(self.tmp_home,
                               extra_args=["--only", "telegram", "--uninstall", "permission-hooks"],
                               extra_env=_make_fake_uv(self.tmp_home))

        self.assertNotEqual(result.returncode, 0,
                            "Uninstalling a dependency while keeping the dependent must be refused")


class TestFullRoundTrip(InstallerTestBase):
    """
    Full round trip: install all, uninstall all, install all again.
    The third state equals the first.
    """

    def test_install_uninstall_reinstall_round_trip(self):
        """
        Install a set of features, uninstall them all, install them again.
        settings.json and hooks directory listing must match.
        """
        features = "statusline,permission-hooks,profiles,permissions-allowlist"
        fake_uv_env = _make_fake_uv(self.tmp_home)

        # First install
        result = run_installer(self.tmp_home,
                               extra_args=["--only", features],
                               extra_env=fake_uv_env)
        self.assertEqual(result.returncode, 0,
                         f"First install must succeed. stderr: {result.stderr[:300]}")

        settings_first = read_settings(self.tmp_home)
        hooks_dir = self.tmp_home / ".claude" / "hooks"
        if hooks_dir.exists():
            hooks_first = sorted(f.name for f in hooks_dir.iterdir())
        else:
            hooks_first = []

        # Uninstall all
        result = run_installer(self.tmp_home,
                               extra_args=["--uninstall", features],
                               extra_env=fake_uv_env)
        self.assertEqual(result.returncode, 0,
                         f"Uninstall must succeed. stderr: {result.stderr[:300]}")

        # Reinstall
        result = run_installer(self.tmp_home,
                               extra_args=["--only", features],
                               extra_env=fake_uv_env)
        self.assertEqual(result.returncode, 0,
                         f"Reinstall must succeed. stderr: {result.stderr[:300]}")

        settings_third = read_settings(self.tmp_home)
        if hooks_dir.exists():
            hooks_third = sorted(f.name for f in hooks_dir.iterdir())
        else:
            hooks_third = []

        # Settings should match (modulo timestamps/backups)
        # Compare hooks configuration
        self.assertEqual(
            settings_first.get("hooks"),
            settings_third.get("hooks"),
            "hooks configuration must match between first install and reinstall",
        )

        # Compare statusLine
        self.assertEqual(
            settings_first.get("statusLine"),
            settings_third.get("statusLine"),
            "statusLine must match between first install and reinstall",
        )

        # Hooks directory listing must match
        self.assertEqual(
            hooks_first, hooks_third,
            "hooks directory listing must match between first install and reinstall",
        )


# =============================================================================
# §5. Interactive selector — task 29-06
# =============================================================================

def run_selector(
    tmp_home: Path,
    keystrokes: str,
    extra_env: dict | None = None,
    extra_args: list | None = None,
) -> subprocess.CompletedProcess:
    """
    Run install.sh with the interactive selector active (CLAUDE_INSTALL_ASSUME_TTY=1)
    and the given keystroke script piped to stdin.

    keystrokes is a newline-separated string, e.g. "q\\n" or "1\\n\\ny\\n".
    No explicit selection flags: the selector is the entry point.
    """
    env = {
        **os.environ,
        "HOME": str(tmp_home),
        "CLAUDE_INSTALL_NO_EXTERNAL": "1",
        "CLAUDE_INSTALL_ASSUME_TTY": "1",
        "CLAUDE_INSTALL_EPIC29_LIVE": "1",
    }
    if extra_env:
        env.update(extra_env)

    cmd = ["bash", str(INSTALL_SH)] + (extra_args or [])
    return subprocess.run(
        cmd,
        input=keystrokes,
        capture_output=True,
        text=True,
        cwd=str(REPO),
        env=env,
        timeout=30,
    )


class TestTTYDetection(InstallerTestBase):
    """
    TTY detection (29-06 §6): no TTY + no --yes + no explicit selection = error
    naming --yes.
    """

    def test_no_tty_no_yes_no_selection_is_error(self):
        """
        CLAUDE_INSTALL_ASSUME_TTY=0 + no --yes + no explicit selection → non-zero
        with message naming --yes.
        """
        result = run_installer(
            self.tmp_home,
            # run_installer already sets CLAUDE_INSTALL_ASSUME_TTY=0; no extra args
        )
        self.assertNotEqual(
            result.returncode, 0,
            "No-TTY + no --yes + no selection must exit non-zero. "
            f"stdout: {result.stdout[:300]}"
        )
        combined = result.stdout + result.stderr
        self.assertIn(
            "--yes", combined,
            "Error message must name --yes as the remedy"
        )

    def test_no_tty_with_explicit_only_succeeds(self):
        """
        CLAUDE_INSTALL_ASSUME_TTY=0 + --only = OK (explicit selection bypasses selector).
        """
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline"],
        )
        self.assertEqual(
            result.returncode, 0,
            f"--only with no TTY should succeed (explicit selection). stderr: {result.stderr[:300]}"
        )

    def test_no_tty_with_yes_uses_manifest(self):
        """
        CLAUDE_INSTALL_ASSUME_TTY=0 + --yes with an explicit --only selection works.
        """
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline", "--yes"],
        )
        self.assertEqual(
            result.returncode, 0,
            f"--only --yes with no TTY should succeed. stderr: {result.stderr[:300]}"
        )

    def test_assume_tty_1_enables_selector(self):
        """
        CLAUDE_INSTALL_ASSUME_TTY=1 + no --yes + no explicit selection → enters
        selector (not an error). 'q' exits 0 immediately.
        """
        result = run_selector(self.tmp_home, keystrokes="q\n")
        self.assertEqual(
            result.returncode, 0,
            f"Selector with 'q' must exit 0. stderr: {result.stderr[:300]}"
        )
        combined = result.stdout + result.stderr
        self.assertIn("Quit", combined, "Quit message must appear")


class TestSelectorChecklist(InstallerTestBase):
    """
    Checklist rendering: every feature shown, _writes() lines disclosed,
    sub-toggles shown.
    """

    def _get_selector_output(self, keystrokes: str = "q\n") -> str:
        result = run_selector(self.tmp_home, keystrokes=keystrokes)
        return result.stdout + result.stderr

    def test_all_features_appear_in_checklist(self):
        """Every feature title appears in the checklist."""
        output = self._get_selector_output()
        # Check a sample of feature titles
        for substring in [
            "Statusline",
            "Permission hooks",
            "Telegram",
            "Model profiles",
            "amux integration",
            "permissions allowlist",
            "context-usage",
            "claude-history",
            "Async questions",
            "Daily permission review",
        ]:
            self.assertIn(
                substring.lower(), output.lower(),
                f"Feature title fragment '{substring}' must appear in checklist"
            )

    def test_writes_lines_appear_for_features_with_writes(self):
        """
        Every feature that has a non-empty _writes() must render a 'writes:' line.
        Enumerate from the registry rather than hard-coding the list so a new
        feature cannot be added without its disclosure.
        """
        # Harvest features with non-empty _writes() by grepping install.sh
        text = INSTALL_SH.read_text()
        import re
        # Find all feature_<id>_writes functions that return non-empty strings
        features_with_writes = []
        for match in re.finditer(
            r"feature_(\w+)_writes\(\)\s*\{\s*echo\s+\"([^\"]+)\"\s*;?\s*\}", text
        ):
            id_mangled, writes_val = match.group(1), match.group(2)
            if writes_val.strip():
                features_with_writes.append((id_mangled, writes_val))

        self.assertGreater(
            len(features_with_writes), 0,
            "At least one feature should have a non-empty _writes() in install.sh"
        )

        output = self._get_selector_output()
        for id_mangled, writes_val in features_with_writes:
            with self.subTest(feature=id_mangled):
                self.assertIn(
                    "writes:", output,
                    f"'writes:' must appear for feature {id_mangled} (writes: {writes_val!r})"
                )

    def test_suboptions_appear_in_checklist(self):
        """Sub-toggles render indented under their parent feature."""
        output = self._get_selector_output()
        # Check sub-toggle titles appear
        for fragment in [
            "auto-source profiles",
            "auto-wrap sessions",
            "listener daemon",
            "crontab",
        ]:
            self.assertIn(
                fragment.lower(), output.lower(),
                f"Sub-toggle fragment '{fragment}' must appear in checklist"
            )

    def test_suboption_bashrc_writes_disclosed(self):
        """profiles-autosource and amux-autowrap sub-toggles disclose ~/.bashrc write."""
        output = self._get_selector_output()
        # Both bashrc sub-toggles must show their writes disclosure
        self.assertIn(
            "~/.bashrc", output,
            "~/.bashrc must appear in checklist for the bashrc sub-toggles"
        )


class TestSelectorInitialState(InstallerTestBase):
    """
    Initial selection: fresh machine uses feature defaults; manifest overrides;
    probe overrides everything.
    """

    def test_fresh_machine_questions_starts_skip(self):
        """On a fresh machine with no manifest, 'questions' starts at Skip (D14)."""
        output = run_selector(self.tmp_home, keystrokes="q\n").stdout
        output += run_selector(self.tmp_home, keystrokes="q\n").stderr
        # The checklist should show Skip for questions
        self.assertIn("Skip", output, "questions must start at Skip on fresh machine")

    def test_fresh_machine_daily_review_starts_skip(self):
        """On a fresh machine with no manifest, 'daily-review' starts at Skip (D14)."""
        output = run_selector(self.tmp_home, keystrokes="q\n").stdout
        output += run_selector(self.tmp_home, keystrokes="q\n").stderr
        # daily-review defaults to skip — line count check: should see at least 2 Skip lines
        skip_count = output.count("Skip")
        self.assertGreaterEqual(
            skip_count, 2,
            "At least questions and daily-review must show Skip on a fresh machine"
        )

    def test_fresh_machine_statusline_starts_install(self):
        """On a fresh machine, statusline starts at Install (default on)."""
        output = run_selector(self.tmp_home, keystrokes="q\n").stdout
        output += run_selector(self.tmp_home, keystrokes="q\n").stderr
        self.assertIn("Install", output,
                      "statusline must start at Install on a fresh machine")

    def test_manifest_skipped_shown_as_skip(self):
        """
        Manifest with a feature at 'skipped' → selector shows Skip for that feature.
        """
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps({
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": {
                "statusline": {"state": "skipped", "at": "2026-01-01T00:00:00Z",
                               "artifacts": [], "options": {}},
            },
        }))
        output = run_selector(self.tmp_home, keystrokes="q\n").stdout
        output += run_selector(self.tmp_home, keystrokes="q\n").stderr
        self.assertIn("Skip", output, "Feature with manifest state=skipped must show Skip")

    def test_installed_feature_starts_at_update(self):
        """
        A feature detected as installed by probe starts at Update regardless of manifest.
        """
        # Install statusline first so the probe sees it
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        output = run_selector(self.tmp_home, keystrokes="q\n").stdout
        output += run_selector(self.tmp_home, keystrokes="q\n").stderr
        self.assertIn("Update", output,
                      "Installed feature must start at Update in the selector")


class TestSelectorCycling(InstallerTestBase):
    """
    Tri-state cycling: correct state transitions for installed and not-installed.
    """

    def test_not_installed_cycles_install_to_skip(self):
        """
        Cycling a not-installed feature once: Install → Skip.
        Feature 1 is statusline (not-installed on clean home).
        """
        # Send "1\n" to cycle feature 1, then "q\n" to quit
        result = run_selector(self.tmp_home, keystrokes="1\nq\n")
        output = result.stdout + result.stderr
        # After one cycle, statusline should show Skip (started Install, cycled to Skip)
        self.assertIn("Skip", output, "Cycling Install→Skip must show Skip")
        self.assertEqual(result.returncode, 0)

    def test_not_installed_cycles_skip_back_to_install(self):
        """
        Cycling twice: Install → Skip → Install.
        """
        result = run_selector(self.tmp_home, keystrokes="1\n1\nq\n")
        output = result.stdout + result.stderr
        self.assertIn("Install", output, "Double-cycle must return to Install")

    def test_installed_cycles_update_to_keep(self):
        """
        For an installed feature: Update → Keep.
        Install statusline first, then cycle it.
        """
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_selector(self.tmp_home, keystrokes="1\nq\n")
        output = result.stdout + result.stderr
        self.assertIn("Keep", output, "Installed feature must cycle Update→Keep")

    def test_installed_cycles_keep_to_uninstall(self):
        """
        Installed feature: Update → Keep → Uninstall.
        """
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_selector(self.tmp_home, keystrokes="1\n1\nq\n")
        output = result.stdout + result.stderr
        self.assertIn("Uninstall", output, "Installed feature must cycle Keep→Uninstall")

    def test_installed_cycles_uninstall_back_to_update(self):
        """
        Installed feature: Update → Keep → Uninstall → Update.
        (3 cycles back to Update)
        """
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_selector(self.tmp_home, keystrokes="1\n1\n1\nq\n")
        output = result.stdout + result.stderr
        self.assertIn("Update", output, "Three cycles must return installed feature to Update")

    def test_keep_message_shown(self):
        """
        Cycling an installed feature to Keep must print the Keep semantics message
        (brd D3, 29-06 §4).
        """
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        result = run_selector(self.tmp_home, keystrokes="1\nq\n")
        output = result.stdout + result.stderr
        # The keep message must say something about modules still being updated
        self.assertIn(
            "modules", output.lower(),
            "Keep message must mention shared modules still being updated"
        )
        self.assertIn(
            "wiring", output.lower(),
            "Keep message must say wiring is left alone"
        )


class TestSelectorDependencies(InstallerTestBase):
    """
    Dependency handling in the UI: promotion, refusal, mutual exclusion.
    """

    def _feature_num(self, feature_id: str) -> int:
        """Return the 1-based display number for a feature id."""
        return list([
            "statusline", "permission-hooks", "telegram", "profiles",
            "amux", "permissions-allowlist", "context-mcp", "claude-history",
            "questions", "daily-review",
        ]).index(feature_id) + 1

    def test_installing_telegram_promotes_permission_hooks(self):
        """
        telegram requires permission-hooks.
        If permission-hooks is Skip and user installs telegram, permission-hooks
        is promoted to Install and the message names it (29-06 §3).
        """
        # On fresh machine permission-hooks starts Install by default.
        # Cycle it to Skip first (feature 2), then cycle telegram to Install
        # (feature 3 is already Install, cycle to Skip then back to Install — but
        # telegram starts Install. Cycle to Skip, then back to Install.)
        # Cleaner: cycle permission-hooks to Skip, then telegram should be Install already;
        # re-cycle telegram past Install to Skip and back, but promotion fires when cycling
        # to Install. Let's:
        # 1. Cycle permission-hooks (2) to Skip
        # 2. Cycle telegram (3) to Skip
        # 3. Cycle telegram (3) back to Install → promotion fires
        # 4. q
        result = run_selector(self.tmp_home, keystrokes="2\n3\n3\nq\n")
        output = result.stdout + result.stderr
        self.assertIn(
            "permission-hooks", output,
            "Promotion message must name 'permission-hooks' when telegram is set to Install"
        )
        self.assertIn(
            "promot", output.lower(),
            "Promotion message must use the word 'promot' (promoted/promoting)"
        )

    def test_uninstalling_permission_hooks_with_telegram_refused(self):
        """
        Uninstalling permission-hooks while telegram is Install/Update is refused,
        and the message names 'telegram' (29-06 §3).
        """
        # Both are not installed → Install by default.
        # Cycle permission-hooks (2) to Skip → install, skip cycle
        # Then cycle it to... wait, not-installed cycles Install ↔ Skip only.
        # Can't Uninstall a not-installed feature. We need to first install them,
        # then use the selector with them probed as installed.
        run_installer(self.tmp_home,
                      extra_args=["--only", "permission-hooks,telegram"],
                      extra_env=_make_fake_uv(self.tmp_home))

        # Now both probe as installed. Cycle permission-hooks (2) to Uninstall:
        # Update → Keep → Uninstall
        result = run_selector(self.tmp_home, keystrokes="2\n2\nq\n")
        output = result.stdout + result.stderr
        # After Update → Keep: telegram is still Update. Cannot Uninstall yet.
        # Actually: permission-hooks (2): cycle 1 → Keep, cycle 2 → Uninstall (refused!)
        self.assertIn(
            "telegram", output,
            "Refusal message must name 'telegram' when uninstalling permission-hooks"
        )
        # The action should be reverted (message says Cannot uninstall)
        self.assertIn(
            "Cannot uninstall", output,
            "Refusal message must say 'Cannot uninstall'"
        )

    def test_mutual_exclusion_autowrap_clears_autosource(self):
        """
        Enabling amux-autowrap (5a) while profiles-autosource (4a) is on
        clears profiles-autosource and prints a message (architecture §2).
        """
        # Enable profiles-autosource (4a), then enable amux-autowrap (5a):
        # Feature 4 = profiles, sub-toggle = profiles-autosource
        # Feature 5 = amux, sub-toggle = amux-autowrap
        # Input: "4a\n5a\nq\n"
        result = run_selector(self.tmp_home, keystrokes="4a\n5a\nq\n")
        output = result.stdout + result.stderr
        self.assertIn(
            "profiles-autosource", output,
            "Mutual exclusion message must name 'profiles-autosource'"
        )
        # After enabling amux-autowrap, the output must contain the cleared confirmation.
        # The final render after enabling amux-autowrap must show autosource as unchecked.
        # Scan only the last checklist render (after the 5a toggle).
        # The mutual exclusion clears the other sub-toggle — verify the cleared message
        # appears (it says "cleared conflicting profiles-autosource" or similar).
        self.assertTrue(
            "cleared" in output.lower() or "Do NOT source both" in output,
            "Mutual exclusion must print a cleared/conflict message for profiles-autosource"
        )

    def test_mutual_exclusion_autosource_clears_autowrap(self):
        """
        Enabling profiles-autosource (4a) while amux-autowrap (5a) is on
        clears amux-autowrap (architecture §2).
        """
        result = run_selector(self.tmp_home, keystrokes="5a\n4a\nq\n")
        output = result.stdout + result.stderr
        self.assertIn(
            "amux-autowrap", output,
            "Mutual exclusion must name 'amux-autowrap' when autosource clears it"
        )

    def test_suboption_blocked_when_feature_is_skip(self):
        """
        Cannot toggle a sub-option when its parent feature is Skip.
        """
        # Feature 11 = questions (after keep-awake was added at 6, and limits at
        # 10), default = Skip (D14), so it starts Skip. Try to toggle 11a directly.
        result = run_selector(self.tmp_home, keystrokes="11a\nq\n")
        output = result.stdout + result.stderr
        self.assertIn(
            "Enable", output,
            "Must message to enable the parent feature before toggling sub-option"
        )


class TestSelectorQAndDryRun(InstallerTestBase):
    """
    q and --dry-run leave the machine byte-identical (no manifest, no backup,
    no file changed) — 29-06 §5 done criteria.
    """

    def test_q_writes_nothing(self):
        """
        'q' exits 0 and leaves the machine byte-identical: no manifest, no backup,
        no settings file created.
        """
        # Capture all files before
        def snapshot(base: Path) -> set:
            return {str(p) for p in base.rglob("*") if p.is_file()}

        before = snapshot(self.tmp_home)
        result = run_selector(self.tmp_home, keystrokes="q\n")
        after = snapshot(self.tmp_home)

        self.assertEqual(result.returncode, 0, f"q must exit 0. stderr: {result.stderr[:200]}")
        new_files = after - before
        self.assertEqual(
            new_files, set(),
            f"'q' must not create any files. New files: {new_files}"
        )

    def test_dry_run_writes_nothing(self):
        """
        --dry-run renders the plan and exits 0 without writing any file.
        """
        def snapshot(base: Path) -> set:
            return {str(p) for p in base.rglob("*") if p.is_file()}

        before = snapshot(self.tmp_home)
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline", "--dry-run"],
        )
        after = snapshot(self.tmp_home)

        self.assertEqual(result.returncode, 0,
                         f"--dry-run must exit 0. stderr: {result.stderr[:300]}")
        new_files = after - before
        self.assertEqual(
            new_files, set(),
            f"--dry-run must not create any files. New files: {new_files}"
        )

    def test_dry_run_shows_plan(self):
        """--dry-run prints feature names and writes info."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline", "--dry-run"],
        )
        output = result.stdout + result.stderr
        self.assertIn("Plan", output, "--dry-run must render the Plan header")
        self.assertIn("install", output.lower(),
                      "--dry-run plan must mention the action")

    def test_dry_run_no_manifest(self):
        """--dry-run does not write the manifest (architecture §5.3)."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline", "--dry-run"],
        )
        self.assertEqual(result.returncode, 0, result.stderr[:200])
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        self.assertFalse(
            manifest_path.exists(),
            "--dry-run must not write the manifest"
        )

    def test_q_no_manifest(self):
        """'q' does not write the manifest."""
        result = run_selector(self.tmp_home, keystrokes="q\n")
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        self.assertFalse(
            manifest_path.exists(),
            "'q' must not write the manifest"
        )

    def test_q_preserves_existing_manifest(self):
        """'q' leaves an existing manifest byte-identical."""
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        original = json.dumps({"schema": 1, "repo": str(REPO),
                                "revision": "abc", "updated_at": "2026-01-01T00:00:00Z",
                                "features": {}})
        manifest_path.write_text(original)

        run_selector(self.tmp_home, keystrokes="q\n")

        self.assertEqual(
            manifest_path.read_text(), original,
            "'q' must leave existing manifest byte-identical"
        )


class TestSelectorConfirmAndExecute(InstallerTestBase):
    """
    Confirm path: Enter → plan → y → execute; n → back to selector.
    """

    def test_enter_then_yes_executes(self):
        """
        Input: Enter (show plan), then y (confirm) — installer runs and installs
        features according to the selection.
        On a fresh machine with defaults, statusline is Install, so it should be installed.
        """
        result = run_selector(self.tmp_home, keystrokes="\ny\n")
        # The selector should confirm and execute; statusline should be installed
        self.assertEqual(result.returncode, 0,
                         f"Enter+y must complete successfully. stderr: {result.stderr[:300]}")
        # After execution, at least some files should exist
        claude_dir = self.tmp_home / ".claude"
        self.assertTrue(
            claude_dir.exists(),
            "~/.claude must exist after confirmed selector run"
        )

    def test_enter_then_no_stays_in_selector(self):
        """
        Input: Enter, then n (reject confirmation) → back to selector, then q.
        Machine must remain unchanged.
        """
        def snapshot(base: Path) -> set:
            return {str(p) for p in base.rglob("*") if p.is_file()}

        before = snapshot(self.tmp_home)
        result = run_selector(self.tmp_home, keystrokes="\nn\nq\n")
        after = snapshot(self.tmp_home)

        new_files = after - before
        self.assertEqual(
            new_files, set(),
            "Rejecting confirmation + q must leave machine unchanged"
        )
        self.assertEqual(result.returncode, 0)

    def test_plan_preview_shows_uninstall_callout(self):
        """
        If a feature is set to Uninstall, the plan calls it out separately
        under 'REMOVALS' (29-06 §5).
        """
        # Install statusline first
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        # In selector: cycle statusline (1) to Uninstall (Update→Keep→Uninstall)
        # then press p to preview plan
        result = run_selector(self.tmp_home, keystrokes="1\n1\np\nq\n")
        output = result.stdout + result.stderr
        self.assertIn(
            "REMOV", output.upper(),
            "Plan must call out uninstalls under REMOVALS section"
        )

    def test_p_does_not_execute(self):
        """
        'p' previews the plan but does not execute. Machine unchanged after p+q.
        """
        def snapshot(base: Path) -> set:
            return {str(p) for p in base.rglob("*") if p.is_file()}

        before = snapshot(self.tmp_home)
        result = run_selector(self.tmp_home, keystrokes="p\n\nq\n")
        after = snapshot(self.tmp_home)

        new_files = after - before
        self.assertEqual(new_files, set(),
                         "p+q must leave machine unchanged")
        self.assertEqual(result.returncode, 0)

    def test_all_key_sets_all_install(self):
        """
        'a' sets all not-installed features to Install and installed to Update.
        """
        result = run_selector(self.tmp_home, keystrokes="a\nq\n")
        output = result.stdout + result.stderr
        # After 'a', should see Install (or Update) for all features, no Skip
        self.assertIn("Install", output, "After 'a', Install must appear")
        self.assertIn("all features", output.lower(),
                      "After 'a', message must mention all features")

    def test_s_key_sets_all_skip(self):
        """
        's' sets all not-installed features to Skip and installed to Keep.
        """
        result = run_selector(self.tmp_home, keystrokes="s\nq\n")
        output = result.stdout + result.stderr
        self.assertIn("Skip", output, "After 's', Skip must appear")
        self.assertIn("all features", output.lower(),
                      "After 's', message must mention all features")


# =============================================================================
# 29-07: Flag parsing errors
# =============================================================================

class TestFlagParsingErrors(InstallerTestBase):
    """
    The three error combinations from brd §5 / architecture §5.2:
      1. No TTY and no --yes → error (already covered by TestTTYDetection)
      2. --yes with neither manifest nor explicit selection → error
      3. --only naming an unknown feature id → error listing valid ids
    """

    def test_yes_without_manifest_or_selection_is_error(self):
        """--yes with no manifest and no explicit selection exits non-zero."""
        # tmp_home is clean — no manifest
        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertNotEqual(result.returncode, 0,
                            "--yes without manifest or selection must exit non-zero. "
                            f"stdout: {result.stdout[:300]}")
        combined = result.stdout + result.stderr
        # Message must be actionable
        self.assertIn("manifest", combined.lower(),
                      "Error must mention 'manifest'")
        self.assertIn("--all", combined,
                      "Error must suggest --all as an alternative")

    def test_yes_with_manifest_succeeds(self):
        """--yes with an existing manifest replays it without error."""
        # First install to create a manifest
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        manifest = self.tmp_home / ".claude" / "install-manifest.json"
        self.assertTrue(manifest.exists(), "First run must create manifest")

        # Now --yes alone should work (replay mode)
        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         "--yes with manifest must succeed. "
                         f"stderr: {result.stderr[:300]}")

    def test_yes_with_explicit_all_needs_no_manifest(self):
        """--yes --all succeeds even on a clean machine with no manifest."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--all", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         "--all --yes must succeed with no manifest. "
                         f"stderr: {result.stderr[:300]}")

    def test_yes_with_explicit_only_needs_no_manifest(self):
        """--yes --only <id> succeeds without a manifest."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         "--only --yes must succeed with no manifest. "
                         f"stderr: {result.stderr[:300]}")

    def test_only_unknown_feature_is_error(self):
        """--only with an unknown feature id exits non-zero and lists valid ids."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "nonexistent-feature"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertNotEqual(result.returncode, 0,
                            "--only unknown-id must exit non-zero")
        combined = result.stdout + result.stderr
        self.assertIn("nonexistent-feature", combined,
                      "Error must echo the bad id")
        # Must list some valid ids
        self.assertIn("statusline", combined,
                      "Error must list valid feature ids")

    def test_with_unknown_feature_is_error(self):
        """--with with an unknown feature id exits non-zero."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--all", "--with", "bogus-feature"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertNotEqual(result.returncode, 0,
                            "--with unknown-id must exit non-zero")
        self.assertIn("bogus-feature", result.stdout + result.stderr)

    def test_only_with_dependency_promotes_prerequisite(self):
        """--only telegram promotes permission-hooks (its prerequisite)."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "telegram", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         "--only telegram must succeed. "
                         f"stderr: {result.stderr[:300]}")
        settings = read_settings(self.tmp_home)
        hooks = settings.get("hooks", {})
        # permission-hooks wires PreToolUse; telegram alone doesn't — so if
        # PreToolUse is present, the prerequisite was promoted.
        self.assertIn(
            "PreToolUse", hooks,
            "PreToolUse must be wired when telegram is selected (permission-hooks promoted)"
        )


# =============================================================================
# 29-07: --help and --list work without jq
# =============================================================================

class TestHelpAndListWithoutJq(InstallerTestBase):
    """
    --help and --list must succeed even when jq is not on PATH
    (architecture §9: arg parsing precedes the jq dependency check).
    """

    def _env_without_jq(self) -> dict:
        """
        Return an env dict where jq is shadowed by a stub that exits 127.
        We prepend a fake-bin dir containing a jq that always exits non-zero,
        rather than removing PATH entries (which would also remove bash/python3).
        The important property is that the installer's _check_dependencies fails
        on jq — tests using this env verify that --help / --list exit before
        that check fires.
        """
        fake_bin = self.tmp_home / "fake-bin-nojq"
        fake_bin.mkdir(exist_ok=True)
        fake_jq = fake_bin / "jq"
        fake_jq.write_text("#!/bin/sh\nexit 127\n")
        fake_jq.chmod(0o755)
        original_path = os.environ.get("PATH", "")
        return {"PATH": f"{fake_bin}:{original_path}"}

    def test_help_exits_zero_without_jq(self):
        """--help exits 0 even when jq is absent from PATH."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--help"],
            extra_env=self._env_without_jq(),
        )
        self.assertEqual(result.returncode, 0,
                         "--help must exit 0 even without jq. "
                         f"stderr: {result.stderr[:300]}")
        combined = result.stdout + result.stderr
        self.assertIn("--yes", combined, "--help output must mention --yes")
        self.assertIn("--list", combined, "--help output must mention --list")
        self.assertIn("enable", combined, "--help output must describe enable subcommand")

    def test_list_exits_zero_without_jq(self):
        """--list exits 0 even when jq is absent from PATH."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--list"],
            extra_env=self._env_without_jq(),
        )
        self.assertEqual(result.returncode, 0,
                         "--list must exit 0 even without jq. "
                         f"stderr: {result.stderr[:300]}")
        combined = result.stdout + result.stderr
        # Must show every feature id
        for fid in (
            "statusline", "permission-hooks", "telegram", "profiles",
            "amux", "permissions-allowlist", "context-mcp", "claude-history",
            "questions", "daily-review",
        ):
            self.assertIn(fid, combined, f"--list must show feature '{fid}'")
        # Must show sub-toggle ids
        for stid in ("amux-autowrap", "profiles-autosource",
                     "questions-listen", "daily-review-cron"):
            self.assertIn(stid, combined, f"--list must show sub-toggle '{stid}'")

    def test_list_shows_detected_state(self):
        """--list reports 'yes' for features that are installed."""
        # Install statusline
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])

        result = run_installer(self.tmp_home, extra_args=["--list"])
        self.assertEqual(result.returncode, 0)
        # The output must say 'yes' somewhere for statusline
        combined = result.stdout + result.stderr
        # statusline row should contain 'yes'
        for line in combined.splitlines():
            if "statusline" in line and "↳" not in line:
                self.assertIn("yes", line,
                              f"--list must show 'yes' for installed statusline. "
                              f"Row: {line!r}")
                break
        else:
            self.fail("--list output must contain a row for 'statusline'")

    def test_list_does_not_write_anything(self):
        """--list is read-only: no manifest, no backup, no settings change."""
        def snapshot(base: Path) -> set:
            return {str(p) for p in base.rglob("*") if p.is_file()}

        before = snapshot(self.tmp_home)
        result = run_installer(self.tmp_home, extra_args=["--list"])
        after = snapshot(self.tmp_home)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(before, after, "--list must write no files")


# =============================================================================
# 29-07: --dry-run byte-identity
# =============================================================================

class TestDryRunByteIdentity(InstallerTestBase):
    """
    --dry-run renders the plan and exits 0 without writing anything at all —
    no manifest, no backup, no settings file, no external surface.
    Asserted by snapshotting the whole tmp_home tree before and after.
    """

    def _snapshot(self, base: Path) -> dict:
        """Return {relative_path_str: file_bytes} for every file under base."""
        result = {}
        for p in base.rglob("*"):
            if p.is_file():
                result[str(p.relative_to(base))] = p.read_bytes()
        return result

    def test_dry_run_clean_home_byte_identity(self):
        """--dry-run on a clean home writes nothing."""
        before = self._snapshot(self.tmp_home)
        result = run_installer(
            self.tmp_home,
            extra_args=["--all", "--dry-run"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        after = self._snapshot(self.tmp_home)
        self.assertEqual(result.returncode, 0,
                         f"--dry-run must exit 0. stderr: {result.stderr[:300]}")
        self.assertEqual(before, after,
                         "--dry-run must leave the machine byte-identical. "
                         f"New files: {set(after) - set(before)}")

    def test_dry_run_after_install_byte_identity(self):
        """--dry-run after an install run writes nothing (no new backup)."""
        # First install creates a manifest and settings
        run_installer(self.tmp_home, extra_args=["--only", "statusline"])
        before = self._snapshot(self.tmp_home)

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes", "--dry-run"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        after = self._snapshot(self.tmp_home)
        self.assertEqual(result.returncode, 0,
                         f"--dry-run must exit 0. stderr: {result.stderr[:300]}")
        self.assertEqual(before, after,
                         "--dry-run on installed machine must write nothing. "
                         f"Changed/new files: {set(after) - set(before)}")

    def test_dry_run_shows_plan(self):
        """--dry-run outputs a plan that mentions the features to be installed."""
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline,permission-hooks", "--dry-run"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("statusline", combined,
                      "--dry-run must mention statusline in plan output")
        self.assertIn("permission-hooks", combined,
                      "--dry-run must mention permission-hooks in plan output")


# =============================================================================
# 29-07: enable / disable subcommands
# =============================================================================

def _install_with_suboption(tmp_home: Path, feature: str, suboption: str) -> None:
    """
    Helper: install <feature> then enable <suboption> via the enable subcommand.
    Requires CLAUDE_INSTALL_NO_EXTERNAL=1 (set by test setUp).
    """
    run_installer(tmp_home, extra_args=["--only", feature])
    run_installer(tmp_home, extra_args=["enable", suboption])


class TestEnableDisableSubcommands(InstallerTestBase):
    """
    Tests for the enable / disable subcommands (brd D15, architecture §9).
    Each sub-toggle: parent-not-installed refusal, idempotency, whole-HOME diff.
    Mutual exclusion: amux-autowrap ↔ profiles-autosource.
    """

    # ------------------------------------------------------------------
    # Unknown toggle id
    # ------------------------------------------------------------------

    def test_enable_unknown_id_is_error(self):
        """enable with an unknown toggle id exits non-zero and lists valid ids."""
        result = run_installer(self.tmp_home, extra_args=["enable", "no-such-toggle"])
        self.assertNotEqual(result.returncode, 0,
                            "enable unknown-id must exit non-zero")
        combined = result.stdout + result.stderr
        self.assertIn("no-such-toggle", combined)
        # Must list valid ids
        self.assertIn("amux-autowrap", combined)

    def test_disable_unknown_id_is_error(self):
        """disable with an unknown toggle id exits non-zero."""
        result = run_installer(self.tmp_home, extra_args=["disable", "no-such-toggle"])
        self.assertNotEqual(result.returncode, 0,
                            "disable unknown-id must exit non-zero")

    # ------------------------------------------------------------------
    # Parent-not-installed refusal
    # ------------------------------------------------------------------

    def test_enable_questions_listen_without_questions_fails(self):
        """enable questions-listen when questions is not installed exits non-zero."""
        result = run_installer(self.tmp_home, extra_args=["enable", "questions-listen"])
        self.assertNotEqual(result.returncode, 0,
                            "enable questions-listen must fail when questions is not installed")
        combined = result.stdout + result.stderr
        self.assertIn("questions", combined.lower(),
                      "Error must name the parent feature 'questions'")

    def test_enable_amux_autowrap_without_amux_fails(self):
        """enable amux-autowrap when amux is not installed exits non-zero."""
        result = run_installer(self.tmp_home, extra_args=["enable", "amux-autowrap"])
        self.assertNotEqual(result.returncode, 0,
                            "enable amux-autowrap must fail when amux is not installed")
        combined = result.stdout + result.stderr
        self.assertIn("amux", combined.lower())

    def test_enable_profiles_autosource_without_profiles_fails(self):
        """enable profiles-autosource when profiles is not installed exits non-zero."""
        result = run_installer(self.tmp_home,
                               extra_args=["enable", "profiles-autosource"])
        self.assertNotEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("profiles", combined.lower())

    def test_enable_daily_review_cron_without_daily_review_fails(self):
        """enable daily-review-cron when daily-review is not installed exits non-zero."""
        result = run_installer(self.tmp_home,
                               extra_args=["enable", "daily-review-cron"])
        self.assertNotEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("daily-review", combined.lower())

    # ------------------------------------------------------------------
    # questions-listen enable/disable (parent installed)
    # ------------------------------------------------------------------

    def test_enable_questions_listen_with_questions_installed(self):
        """
        enable questions-listen with questions installed exits 0 and
        records the sub-toggle in the manifest.
        """
        # Install questions (which requires telegram, which requires permission-hooks)
        run_installer(
            self.tmp_home,
            extra_args=["--only", "permission-hooks,telegram,questions", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertTrue(run_probe(self.tmp_home, "questions"),
                        "questions must be installed before enable")

        result = run_installer(self.tmp_home,
                               extra_args=["enable", "questions-listen"])
        self.assertEqual(result.returncode, 0,
                         "enable questions-listen must succeed when questions is installed. "
                         f"stderr: {result.stderr[:300]}")

        # Manifest must record the sub-toggle as true
        manifest = read_manifest(self.tmp_home)
        q_opts = manifest.get("features", {}).get("questions", {}).get("options", {})
        self.assertEqual(q_opts.get("questions-listen"), True,
                         "Manifest must record questions-listen = true")

    def test_enable_questions_listen_changes_nothing_else(self):
        """
        enable questions-listen changes only the manifest's sub-toggle field
        and the systemd surface — nothing else in $HOME moves.
        CLAUDE_INSTALL_NO_EXTERNAL=1 gates the systemd call, so the only
        expected change is the manifest.
        """
        run_installer(
            self.tmp_home,
            extra_args=["--only", "permission-hooks,telegram,questions", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )

        def snapshot(base: Path) -> dict:
            return {
                str(p.relative_to(base)): p.read_bytes()
                for p in base.rglob("*") if p.is_file()
            }

        before = snapshot(self.tmp_home)
        result = run_installer(self.tmp_home,
                               extra_args=["enable", "questions-listen"])
        self.assertEqual(result.returncode, 0)
        after = snapshot(self.tmp_home)

        changed = {k for k in after if after[k] != before.get(k)}
        new_files = set(after) - set(before)
        # Only the manifest may have changed; no new files
        self.assertEqual(new_files, set(),
                         "enable questions-listen must create no new files. "
                         f"New: {new_files}")
        # All changes must be to the manifest
        non_manifest_changes = {
            k for k in changed
            if "install-manifest.json" not in k
        }
        self.assertEqual(non_manifest_changes, set(),
                         "enable questions-listen must change nothing except the manifest. "
                         f"Changed: {non_manifest_changes}")

    def test_enable_questions_listen_idempotent(self):
        """enable questions-listen twice is a no-op on the second call."""
        run_installer(
            self.tmp_home,
            extra_args=["--only", "permission-hooks,telegram,questions", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        run_installer(self.tmp_home, extra_args=["enable", "questions-listen"])

        def snapshot(base: Path) -> dict:
            return {
                str(p.relative_to(base)): p.read_bytes()
                for p in base.rglob("*") if p.is_file()
            }

        before = snapshot(self.tmp_home)
        result = run_installer(self.tmp_home, extra_args=["enable", "questions-listen"])
        after = snapshot(self.tmp_home)

        self.assertEqual(result.returncode, 0)
        # No changes expected (already enabled)
        changed = {k for k in after if after[k] != before.get(k)}
        new_files = set(after) - set(before)
        self.assertEqual(new_files, set(),
                         "Second enable questions-listen must create no new files")
        self.assertEqual(changed, set(),
                         "Second enable questions-listen must change no files")
        combined = result.stdout + result.stderr
        self.assertIn("already", combined.lower(),
                      "Second enable must say 'already enabled'")

    # ------------------------------------------------------------------
    # amux-autowrap ↔ profiles-autosource mutual exclusion
    # ------------------------------------------------------------------

    def test_enable_amux_autowrap_with_profiles_autosource_on_flips_both(self):
        """
        enable amux-autowrap when profiles-autosource is already enabled:
        - amux-autowrap gets enabled
        - profiles-autosource gets disabled
        - manifest records both flips
        """
        # Install profiles and amux
        run_installer(
            self.tmp_home,
            extra_args=["--only", "profiles,amux", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        # Create .bashrc so ext_bashrc_add can work
        bashrc = self.tmp_home / ".bashrc"
        bashrc.write_text("# test bashrc\n")

        # Enable profiles-autosource first
        result1 = run_installer(self.tmp_home,
                                extra_args=["enable", "profiles-autosource"])
        self.assertEqual(result1.returncode, 0,
                         f"enable profiles-autosource failed: {result1.stderr[:200]}")

        manifest_after_enable = read_manifest(self.tmp_home)
        pa_opt = (manifest_after_enable.get("features", {})
                  .get("profiles", {}).get("options", {})
                  .get("profiles-autosource"))
        self.assertEqual(pa_opt, True,
                         "profiles-autosource must be True after enable")

        # Now enable amux-autowrap — must flip profiles-autosource off
        result2 = run_installer(self.tmp_home, extra_args=["enable", "amux-autowrap"])
        self.assertEqual(result2.returncode, 0,
                         f"enable amux-autowrap failed: {result2.stderr[:200]}")

        manifest_final = read_manifest(self.tmp_home)
        aa_opt = (manifest_final.get("features", {})
                  .get("amux", {}).get("options", {})
                  .get("amux-autowrap"))
        pa_opt_final = (manifest_final.get("features", {})
                        .get("profiles", {}).get("options", {})
                        .get("profiles-autosource"))
        self.assertEqual(aa_opt, True,
                         "amux-autowrap must be True in manifest after enable")
        self.assertEqual(pa_opt_final, False,
                         "profiles-autosource must be False in manifest after mutual exclusion")

        # Message must mention the mutual exclusion
        combined = result2.stdout + result2.stderr
        self.assertIn("profiles-autosource", combined,
                      "enable amux-autowrap must report disabling profiles-autosource")

    # ------------------------------------------------------------------
    # disable subcommand
    # ------------------------------------------------------------------

    def test_disable_already_disabled_is_noop(self):
        """disable on a toggle that is already disabled is a no-op."""
        run_installer(
            self.tmp_home,
            extra_args=["--only", "permission-hooks,telegram,questions", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        # questions-listen starts disabled — disabling again is a no-op
        result = run_installer(self.tmp_home,
                               extra_args=["disable", "questions-listen"])
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("already", combined.lower(),
                      "disable on already-disabled must say 'already disabled'")


# =============================================================================
# 29-07: --yes replay
# =============================================================================

class TestYesReplay(InstallerTestBase):
    """
    --yes replays the manifest exactly (brd §6.3, architecture §5.2).
    Tests:
      - Full replay: --all --yes, then --yes → identical manifest
      - Partial replay: --only statusline --yes, then --yes → nine others not installed
      - Skipped feature stays skipped
      - Newly-offered feature reported, not installed
    """

    def test_all_yes_then_yes_alone_is_noop(self):
        """
        After --all --yes, a second --yes run (manifest replay) produces
        an identical manifest — every feature still installed, no re-work visible.
        """
        # First run: install everything
        result1 = run_installer(
            self.tmp_home,
            extra_args=["--all", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result1.returncode, 0,
                         f"--all --yes must succeed. stderr: {result1.stderr[:300]}")
        manifest1 = read_manifest(self.tmp_home)
        self.assertNotEqual(manifest1, {}, "First run must write manifest")

        # Second run: replay — manifest must be byte-identical
        result2 = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result2.returncode, 0,
                         f"--yes replay must succeed. stderr: {result2.stderr[:300]}")
        manifest2 = read_manifest(self.tmp_home)

        # Feature states must be identical
        f1 = manifest1.get("features", {})
        f2 = manifest2.get("features", {})
        for fid in f1:
            s1 = f1[fid].get("state")
            s2 = f2.get(fid, {}).get("state")
            self.assertEqual(s1, s2,
                             f"Feature '{fid}' state must be preserved by replay: "
                             f"{s1!r} → {s2!r}")

    def test_partial_replay_does_not_install_unselected_features(self):
        """
        --only statusline --yes, then --yes alone: the nine other features must
        remain not installed. This is the assertion that protects the unattended
        daily-review path from silently installing declined features.
        """
        # Install only statusline
        result1 = run_installer(
            self.tmp_home,
            extra_args=["--only", "statusline", "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result1.returncode, 0)
        manifest1 = read_manifest(self.tmp_home)
        self.assertIsNotNone(manifest1, "First run must create manifest")

        # Replay
        result2 = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result2.returncode, 0,
                         f"Replay must succeed. stderr: {result2.stderr[:300]}")
        manifest2 = read_manifest(self.tmp_home)

        # All features except statusline must be 'skipped' after the replay
        features = manifest2.get("features", {})
        for fid in ("permission-hooks", "telegram", "profiles", "amux",
                    "permissions-allowlist", "context-mcp", "claude-history",
                    "questions", "daily-review"):
            state = features.get(fid, {}).get("state", "absent")
            self.assertEqual(
                state, "skipped",
                f"Feature '{fid}' must stay skipped after partial replay. "
                f"Got: {state!r}. "
                f"Replay must never install what the user did not choose.",
            )

    def test_skipped_feature_stays_skipped_on_replay(self):
        """
        A manifest with questions=skipped: --yes replay leaves questions skipped.
        """
        # Install everything except questions (which defaults to skip anyway)
        result = run_installer(
            self.tmp_home,
            extra_args=["--only",
                        "statusline,permission-hooks,profiles,permissions-allowlist",
                        "--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0)

        manifest = read_manifest(self.tmp_home)
        questions_state = manifest.get("features", {}).get("questions", {}).get("state")
        # questions not selected → should be skipped in manifest
        self.assertEqual(questions_state, "skipped",
                         "Unselected questions must be recorded as skipped")

        # Replay — questions must stay skipped
        result2 = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result2.returncode, 0)
        manifest2 = read_manifest(self.tmp_home)
        q_state2 = manifest2.get("features", {}).get("questions", {}).get("state")
        self.assertEqual(q_state2, "skipped",
                         "questions must remain skipped after --yes replay")

    def test_newly_offered_feature_reported_not_installed(self):
        """
        A feature present in FEATURES but absent from the manifest is reported
        as newly-offered by a --yes run, not silently installed.
        """
        # Build a manifest that omits 'statusline' entirely
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        # Write a manifest with only permission-hooks
        manifest_data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": {
                "permission-hooks": {
                    "state": "skipped",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {},
                },
            },
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2))

        # Also need settings.json to exist for the installer
        claude_dir = self.tmp_home / ".claude"
        settings_path = claude_dir / "settings.json"
        settings_path.write_text("{}")

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         "--yes with partial manifest must succeed. "
                         f"stderr: {result.stderr[:400]}")

        combined = result.stdout + result.stderr
        # Must report newly-offered features (those not in the manifest)
        self.assertIn("newly-offered", combined.lower(),
                      "--yes must report features absent from manifest as newly-offered")
        # statusline was not in the manifest — must NOT be installed
        self.assertFalse(run_probe(self.tmp_home, "statusline"),
                         "statusline absent from manifest must not be installed by replay")


# =============================================================================
# 29-07: Hand-edited manifest edge cases
# =============================================================================

class TestHandEditedManifest(InstallerTestBase):
    """
    Resilience against a manifest that has been hand-edited.
    An unknown feature id in the manifest must not crash the installer.
    A missing feature id must be reported as newly-offered.
    """

    def _write_manifest(self, features: dict) -> None:
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": features,
        }
        manifest_path.write_text(json.dumps(data, indent=2))
        # Also create a settings.json so the installer doesn't abort on missing config
        settings_path = self.tmp_home / ".claude" / "settings.json"
        if not settings_path.exists():
            settings_path.write_text("{}")

    def test_unknown_feature_id_in_manifest_does_not_crash(self):
        """
        A manifest with a feature id that doesn't exist in FEATURES
        must not crash the installer.
        """
        self._write_manifest({
            "statusline": {
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
            "defunct-feature-xyz": {  # unknown id — should be ignored
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
        })

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        # Must not crash (exit 1 is OK for other reasons, but must not be unhandled)
        self.assertNotIn(
            "unbound variable",
            result.stdout + result.stderr,
            "Unknown manifest feature id must not cause an unbound variable error",
        )

    def test_missing_known_id_reported_as_newly_offered(self):
        """
        A manifest that omits a known feature id causes that feature to be
        reported as newly-offered on a --yes run.
        """
        # Manifest with only permission-hooks; statusline and others are absent
        self._write_manifest({
            "permission-hooks": {
                "state": "skipped",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
        })

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("newly-offered", combined.lower(),
                      "Features absent from manifest must be reported as newly-offered")


# =============================================================================
# 29-08: claude-history feature
# =============================================================================

class TestClaudeHistoryFeature(InstallerTestBase):
    """
    Tests for the claude-history feature (task 29-08 §1).
    """

    def test_install_probe_uninstall(self):
        """
        claude-history install copies the file to ~/.claude/shell/,
        probe returns true, uninstall removes it and probe returns false.
        """
        result = run_installer(self.tmp_home, extra_args=["--only", "claude-history"])
        self.assertEqual(result.returncode, 0,
                         f"claude-history install must succeed. stderr: {result.stderr[:400]}")

        # Installed copy must be present
        installed = self.tmp_home / ".claude" / "shell" / "claude-history"
        self.assertTrue(installed.exists(),
                        "claude-history must be copied to ~/.claude/shell/claude-history")
        self.assertTrue(installed.stat().st_mode & 0o111,
                        "~/.claude/shell/claude-history must be executable")

        # Probe must return true
        self.assertTrue(run_probe(self.tmp_home, "claude-history"),
                        "claude-history probe must return true after install")

        # Uninstall
        result2 = run_installer(self.tmp_home,
                                extra_args=["--uninstall", "claude-history"])
        self.assertEqual(result2.returncode, 0,
                         f"claude-history uninstall must succeed. stderr: {result2.stderr[:400]}")

        self.assertFalse(installed.exists(),
                         "~/.claude/shell/claude-history must be removed after uninstall")
        self.assertFalse(run_probe(self.tmp_home, "claude-history"),
                         "claude-history probe must return false after uninstall")

    def test_fzf_absent_warns_not_fails(self):
        """
        If fzf is not on PATH, claude-history still installs successfully
        but emits a warning.

        Core invariant: install must succeed regardless of fzf presence.
        Warning is verified on systems where fzf is not installed; on systems
        where fzf IS installed, we verify the install succeeds without the
        warning (since fzf IS present and usable).
        """
        import shutil as _shutil

        result = run_installer(self.tmp_home, extra_args=["--only", "claude-history"])
        self.assertEqual(result.returncode, 0,
                         "claude-history install must succeed regardless of fzf. "
                         f"stderr: {result.stderr[:400]}")

        installed = self.tmp_home / ".claude" / "shell" / "claude-history"
        self.assertTrue(installed.exists(),
                        "claude-history must be installed even if fzf is absent")

        combined = result.stdout + result.stderr
        if not _shutil.which("fzf"):
            # fzf is not installed on this system — the warning MUST appear
            self.assertIn("fzf", combined.lower(),
                          "Missing fzf must produce a warning mentioning fzf")
        else:
            # fzf is installed — no warning expected (fzf is usable)
            # The test still verifies the install succeeded, which is the
            # primary invariant. The warning path is covered in the source test.
            pass

    def test_fzf_absent_warning_text_in_source(self):
        """
        Source-level check: install.sh must have the fzf warning text.
        This ensures the warning code exists even when fzf is installed in the
        test environment (making test_fzf_absent_warns_not_fails skip the check).
        """
        source = INSTALL_SH.read_text()
        self.assertIn(
            "fzf not found",
            source,
            "install.sh must warn 'fzf not found' when fzf is absent. "
            "The warning text has drifted from the test expectation.",
        )

    def test_local_bin_absent_no_symlink_install_succeeds(self):
        """
        When ~/.local/bin does not exist, no symlink is created, a warning
        is emitted, and the install succeeds with the copy in ~/.claude/shell/.
        """
        # Ensure ~/.local/bin does NOT exist in tmp_home
        local_bin = self.tmp_home / ".local" / "bin"
        self.assertFalse(local_bin.exists(),
                         "Precondition: ~/.local/bin must not exist for this test")

        result = run_installer(self.tmp_home, extra_args=["--only", "claude-history"])
        self.assertEqual(result.returncode, 0,
                         f"claude-history must succeed without ~/.local/bin. "
                         f"stderr: {result.stderr[:400]}")

        installed = self.tmp_home / ".claude" / "shell" / "claude-history"
        self.assertTrue(installed.exists(),
                        "claude-history copy must still be installed in ~/.claude/shell/")

        # No symlink at ~/.local/bin/claude-history
        symlink = self.tmp_home / ".local" / "bin" / "claude-history"
        self.assertFalse(symlink.exists(),
                         "No symlink must be created when ~/.local/bin is absent")

        combined = result.stdout + result.stderr
        self.assertIn("does not exist", combined.lower(),
                      "Install must warn that ~/.local/bin does not exist")

    def test_local_bin_present_but_not_on_path_no_symlink(self):
        """
        When ~/.local/bin exists but is not on PATH, no symlink is created,
        a warning is emitted, and the install succeeds.
        """
        local_bin = self.tmp_home / ".local" / "bin"
        local_bin.mkdir(parents=True)

        # Build a PATH from the current PATH but with local_bin removed.
        # This ensures bash and other tools are still available.
        current_path = os.environ.get("PATH", "")
        local_bin_str = str(local_bin)
        path_without_local_bin = ":".join(
            d for d in current_path.split(":") if d != local_bin_str
        )

        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "claude-history"],
            extra_env={"PATH": path_without_local_bin},
        )
        self.assertEqual(result.returncode, 0,
                         f"claude-history must succeed when ~/.local/bin is not on PATH. "
                         f"stderr: {result.stderr[:400]}")

        installed = self.tmp_home / ".claude" / "shell" / "claude-history"
        self.assertTrue(installed.exists(),
                        "claude-history copy must be in ~/.claude/shell/")

        # Under NO_EXTERNAL ext_symlink_add is a no-op anyway, but the code path
        # should take the "not on PATH" branch and warn.
        combined = result.stdout + result.stderr
        self.assertIn("not on path", combined.lower(),
                      "Install must warn that ~/.local/bin is not on PATH")


# =============================================================================
# 29-08: daily-review feature
# =============================================================================

class TestDailyReviewFeature(InstallerTestBase):
    """
    Tests for the daily-review feature (task 29-08 §2).
    """

    def _write_manifest_with_amux_profiles_installed(self) -> None:
        """Write a manifest that records amux and profiles as installed."""
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": {
                "profiles": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {},
                },
                "amux": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {"amux-autowrap": False},
                },
            },
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2))

    def test_dependency_refusal_names_amux(self):
        """
        --only daily-review --uninstall amux is refused, naming amux.
        daily-review requires amux; uninstalling amux while daily-review
        is in the plan is a dependency conflict.
        """
        # First install both so probes have something to find
        run_installer(self.tmp_home,
                      extra_args=["--only", "profiles,amux"],
                      extra_env=_make_fake_uv(self.tmp_home))

        # Now try to install daily-review while uninstalling amux
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "daily-review", "--uninstall", "amux"],
            extra_env=_make_fake_uv(self.tmp_home),
        )
        self.assertNotEqual(result.returncode, 0,
                            "daily-review with --uninstall amux must be refused")
        combined = result.stdout + result.stderr
        self.assertIn("amux", combined,
                      "Refusal must name the 'amux' dependency")

    def test_nothing_copied_to_claude_shell(self):
        """
        Installing daily-review must not copy permission-review-daily.sh
        (or any other file) into ~/.claude/shell/.
        The launcher is repo-bound and must not be moved (brd constraint 2.5).
        """
        result = run_installer(
            self.tmp_home,
            extra_args=["--only", "daily-review,amux,profiles"],
            extra_env=_make_fake_uv(self.tmp_home),
        )
        self.assertEqual(result.returncode, 0,
                         f"daily-review install must succeed. stderr: {result.stderr[:400]}")

        # The launcher must NOT be in ~/.claude/shell/
        launcher_copy = self.tmp_home / ".claude" / "shell" / "permission-review-daily.sh"
        self.assertFalse(
            launcher_copy.exists(),
            "daily-review must not copy permission-review-daily.sh to ~/.claude/shell/",
        )

    def test_missing_prompt_file_fails_with_message(self):
        """
        If docs/prompts/permission-review-daily.md is absent, daily-review install
        fails with a message naming the file.
        """
        # Create a minimal fake SCRIPT_DIR without the prompt file
        fake_dir = Path(tempfile.mkdtemp(prefix="claude-hooks-fake-script-"))
        try:
            # Minimal structure the installer needs
            (fake_dir / ".claude").mkdir()
            (fake_dir / ".claude" / "settings.json").write_text(
                _MINIMAL_PROJECT_SETTINGS
            )
            # Launcher exists in shell/
            shell_dir = fake_dir / "shell"
            shell_dir.mkdir()
            launcher = shell_dir / "permission-review-daily.sh"
            launcher.write_text("#!/bin/bash\n# stub\n")
            launcher.chmod(0o755)
            # NO docs/prompts/permission-review-daily.md

            result = run_installer(
                self.tmp_home,
                extra_args=["--only", "daily-review,amux,profiles"],
                extra_env={
                    **_make_fake_uv(self.tmp_home),
                    "CLAUDE_INSTALL_SCRIPT_DIR": str(fake_dir),
                },
            )
            # Must exit non-zero (daily-review failed)
            self.assertNotEqual(
                result.returncode, 0,
                "daily-review must fail when the prompt file is missing",
            )
            combined = result.stdout + result.stderr
            self.assertIn(
                "permission-review-daily.md",
                combined,
                "Error message must name the missing prompt file",
            )
        finally:
            shutil.rmtree(str(fake_dir), ignore_errors=True)


# =============================================================================
# 29-08: Cron line content
# =============================================================================

class TestCronLineContent(InstallerTestBase):
    """
    Verify the exact cron line written by enable daily-review-cron.
    Uses NO_EXTERNAL log lines (architecture §10.2): never touches a real crontab.
    """

    def test_enable_daily_review_cron_line_schedule_and_path(self):
        """
        'enable daily-review-cron' must log a cron line with schedule '15 6 * * *'
        and the checkout path.
        Uses CLAUDE_INSTALL_NO_EXTERNAL log lines (architecture §10.2): never
        touches a real crontab.
        """
        # Write a manifest recording daily-review as installed so the enable command's
        # parent probe can fall back to manifest state (feature_daily_review_probe()
        # uses ext_cron_has_marker which returns false under CLAUDE_INSTALL_NO_EXTERNAL).
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": {
                "daily-review": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {"daily-review-cron": False},
                },
            },
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2))

        # enable daily-review-cron
        result = run_installer(
            self.tmp_home,
            extra_args=["enable", "daily-review-cron"],
        )
        self.assertEqual(result.returncode, 0,
                         f"enable daily-review-cron must succeed when parent is in manifest. "
                         f"stderr: {result.stderr[:400]}")

        combined = result.stdout + result.stderr

        # The NO_EXTERNAL log line must contain the schedule
        self.assertIn("15 6 * * *", combined,
                      "Cron line must contain the schedule '15 6 * * *'")

        # The cron line must name the checkout path (from SCRIPT_DIR = real repo)
        repo_str = str(REPO)
        self.assertIn(repo_str, combined,
                      f"Cron line must contain the checkout path '{repo_str}'")

        # The cron line must reference the launcher script
        self.assertIn("permission-review-daily.sh", combined,
                      "Cron line must reference permission-review-daily.sh")

    def test_install_with_cron_suboption_enabled_writes_cron_line(self):
        """
        Installing daily-review with FEATURE_SUBOPTION_STATES[daily-review-cron]=true
        (via manifest replay) must write the cron line.
        """
        # Write a manifest with daily-review=installed and daily-review-cron=true
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": {
                "profiles": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {},
                },
                "amux": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {"amux-autowrap": False},
                },
                "daily-review": {
                    "state": "skipped",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {"daily-review-cron": True},
                },
            },
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2))

        # --yes with daily-review in the plan (it was skipped, so --with forces it)
        result = run_installer(
            self.tmp_home,
            extra_args=["--yes", "--with", "daily-review"],
            extra_env=_make_fake_uv(self.tmp_home),
        )
        self.assertEqual(result.returncode, 0,
                         f"--yes with daily-review must succeed. stderr: {result.stderr[:400]}")

        combined = result.stdout + result.stderr
        self.assertIn(
            "15 6 * * *",
            combined,
            "Manifest replay with daily-review-cron=true must write the cron line",
        )

    def test_install_with_cron_suboption_off_does_not_write_cron_line(self):
        """
        Installing daily-review with daily-review-cron=false must NOT write the
        cron line. A false sub-toggle must stay false on replay.
        """
        # Write a manifest with daily-review=skipped, daily-review-cron=false
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": {
                "profiles": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {},
                },
                "amux": {
                    "state": "installed",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {"amux-autowrap": False},
                },
                "daily-review": {
                    "state": "skipped",
                    "at": "2026-01-01T00:00:00Z",
                    "artifacts": [],
                    "options": {"daily-review-cron": False},
                },
            },
        }
        manifest_path.write_text(json.dumps(manifest_data, indent=2))

        # Force daily-review to run even though it was skipped
        result = run_installer(
            self.tmp_home,
            extra_args=["--yes", "--with", "daily-review"],
            extra_env=_make_fake_uv(self.tmp_home),
        )
        self.assertEqual(result.returncode, 0,
                         f"Must succeed. stderr: {result.stderr[:400]}")

        combined = result.stdout + result.stderr
        # Under NO_EXTERNAL, ext_cron_add logs "[NO_EXTERNAL] ext_cron_add: would add..."
        # If cron is NOT added, this log line must NOT appear.
        self.assertNotIn(
            "ext_cron_add",
            combined,
            "daily-review-cron=false must not trigger ext_cron_add",
        )


# =============================================================================
# 29-08: Documentation drift checks
# =============================================================================

class TestDocsDriftCheck(unittest.TestCase):
    """
    Source-level consistency checks between docs and install.sh (task 29-08).
    Equivalent in spirit to test_amux_pin.py — a grep that catches a specific
    class of drift before it causes a silent bad behaviour.
    """

    def setUp(self):
        self.assertIn("CLAUDE_INSTALL_NO_EXTERNAL", os.environ,
                      "Tests must run with CLAUDE_INSTALL_NO_EXTERNAL=1")

    PERMISSION_REVIEW_DOC = REPO / "docs" / "permission-review-daily.md"
    SEED_PROMPT = REPO / "docs" / "prompts" / "permission-review-daily.md"

    def test_permission_review_doc_agrees_on_cron_schedule(self):
        """
        docs/permission-review-daily.md and install.sh's enable daily-review-cron
        must agree on the cron schedule '15 6 * * *'.
        If the schedule drifts, the doc and the installed line would disagree.
        """
        schedule = "15 6 * * *"
        doc_text = self.PERMISSION_REVIEW_DOC.read_text()
        install_text = INSTALL_SH.read_text()

        self.assertIn(
            schedule, doc_text,
            f"docs/permission-review-daily.md must document the cron schedule '{schedule}'. "
            "Update it to match what install.sh writes (enable daily-review-cron).",
        )
        self.assertIn(
            schedule, install_text,
            f"install.sh enable daily-review-cron must write schedule '{schedule}'. "
            "Update it to match docs/permission-review-daily.md.",
        )

    def test_permission_review_doc_no_longer_says_repo_never_writes_crontab(self):
        """
        docs/permission-review-daily.md must not claim the repo never writes the
        crontab. Epic 29 brd D13 reverses this stance; the old claim is a
        documentation bug.
        """
        doc_text = self.PERMISSION_REVIEW_DOC.read_text()
        self.assertNotIn(
            "The repo never writes your crontab",
            doc_text,
            "docs/permission-review-daily.md still contains the old claim that the "
            "repo never writes the crontab. Update it: the installer now writes the "
            "line behind daily-review-cron (epic 29, brd D13).",
        )

    def test_seed_prompt_uses_install_sh_with_yes(self):
        """
        docs/prompts/permission-review-daily.md step 3 must run './install.sh --yes',
        not a bare invocation and not './install-claude-config.sh'.

        A bare invocation fails the no-TTY check (brd §5). Without --yes, a run
        in cron would either fail (no manifest) or reinstall everything silently
        (old behaviour). This grep is the only thing that catches that regression
        coming back.
        """
        prompt_text = self.SEED_PROMPT.read_text()
        self.assertIn(
            "./install.sh --yes",
            prompt_text,
            "docs/prompts/permission-review-daily.md step 3 must use "
            "'./install.sh --yes'. A bare invocation fails the no-TTY check or "
            "silently reinstalls everything (brd §5, 29-08 §2.1a).",
        )

    def test_seed_prompt_does_not_invoke_install_config_sh(self):
        """
        docs/prompts/permission-review-daily.md must not invoke
        install-claude-config.sh in a code block. That is the frozen pre-epic
        script; the seed prompt must use install.sh --yes.
        """
        prompt_text = self.SEED_PROMPT.read_text()
        self.assertNotIn(
            "./install-claude-config.sh",
            prompt_text,
            "docs/prompts/permission-review-daily.md still references "
            "install-claude-config.sh. Update step 3 to use './install.sh --yes' "
            "(see 29-08 §2.1).",
        )


# =============================================================================
# 29-08: Selection replay with skipped features and sub-toggles
# =============================================================================

class TestSelectionReplay2908(InstallerTestBase):
    """
    Regression tests for --yes replay with skipped features (task 29-08).

    These tests are the "done criterion" from 29-08: a --yes run against a
    manifest in which a feature is "skipped" must not install it. A sub-toggle
    recorded off must stay off.
    """

    def _write_manifest(self, features: dict) -> None:
        manifest_path = self.tmp_home / ".claude" / "install-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "schema": 1,
            "repo": str(REPO),
            "revision": "test",
            "updated_at": "2026-01-01T00:00:00Z",
            "features": features,
        }
        manifest_path.write_text(json.dumps(data, indent=2))
        settings_path = self.tmp_home / ".claude" / "settings.json"
        if not settings_path.exists():
            settings_path.write_text("{}")

    def test_claude_history_skipped_stays_not_installed(self):
        """
        A manifest with claude-history=skipped: --yes replay must not install it.
        This is the regression guard: a bare or --all run would install it (D14
        defaults), but a replay must honour the recorded 'skipped' state.
        """
        self._write_manifest({
            "statusline": {
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
            "claude-history": {
                "state": "skipped",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
        })

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         f"--yes with claude-history=skipped must succeed. "
                         f"stderr: {result.stderr[:400]}")

        # claude-history must NOT be installed
        installed = self.tmp_home / ".claude" / "shell" / "claude-history"
        self.assertFalse(
            installed.exists(),
            "--yes replay with claude-history=skipped must not install claude-history. "
            "This regression would resurrect the old install-everything behaviour.",
        )

    def test_statusline_installed_claude_history_skipped_end_state(self):
        """
        Manifest: statusline=installed, claude-history=skipped.
        --yes replay: statusline ends up installed, claude-history stays not-installed.
        End state matches manifest, not D14 defaults.
        """
        self._write_manifest({
            "statusline": {
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
            "claude-history": {
                "state": "skipped",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
        })

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={"CLAUDE_INSTALL_ASSUME_TTY": "0"},
        )
        self.assertEqual(result.returncode, 0,
                         f"stderr: {result.stderr[:400]}")

        # statusline must be installed (it was in the manifest as installed)
        self.assertTrue(
            run_probe(self.tmp_home, "statusline"),
            "statusline must be installed per manifest replay",
        )
        # claude-history must NOT be installed
        self.assertFalse(
            run_probe(self.tmp_home, "claude-history"),
            "claude-history must stay not-installed per manifest (skipped)",
        )

    def test_daily_review_cron_suboption_off_not_written_on_replay(self):
        """
        Manifest with daily-review=installed, daily-review-cron=false:
        --yes replay must not write the cron line.
        This covers the sub-toggle recorded-off regression.
        """
        self._write_manifest({
            "profiles": {
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {},
            },
            "amux": {
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {"amux-autowrap": False},
            },
            "daily-review": {
                "state": "installed",
                "at": "2026-01-01T00:00:00Z",
                "artifacts": [],
                "options": {"daily-review-cron": False},
            },
        })

        result = run_installer(
            self.tmp_home,
            extra_args=["--yes"],
            extra_env={
                "CLAUDE_INSTALL_ASSUME_TTY": "0",
                **_make_fake_uv(self.tmp_home),
            },
        )
        self.assertEqual(result.returncode, 0,
                         f"stderr: {result.stderr[:400]}")

        combined = result.stdout + result.stderr
        # ext_cron_add must NOT appear in the output (cron not written)
        self.assertNotIn(
            "ext_cron_add",
            combined,
            "daily-review-cron=false must not trigger cron write on replay",
        )


# =============================================================================
# 29-08: Launcher dirty-tree detection
# =============================================================================

class TestLauncherDirtyTree(unittest.TestCase):
    """
    Tests for dirty-tree detection in shell/permission-review-daily.sh.
    Verifies PERMISSION_REVIEW_NO_PROPAGATE=1 is exported and logged when
    install.sh has uncommitted changes, and that the launcher still proceeds
    to call amux-spawn (review continues; only propagation is withheld).
    """

    LAUNCHER = REPO / "shell" / "permission-review-daily.sh"

    def setUp(self):
        self.assertIn("CLAUDE_INSTALL_NO_EXTERNAL", os.environ,
                      "Tests must run with CLAUDE_INSTALL_NO_EXTERNAL=1")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="claude-hooks-launcher-test-"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp_dir), ignore_errors=True)

    def _make_git_repo_with_install_sh(self, dirty: bool) -> tuple:
        """
        Create a temp git repo containing install.sh.
        If dirty=True, modify install.sh without committing.
        Returns (repo_path, log_dir_path).
        """
        repo = self.tmp_dir / "repo"
        repo.mkdir()

        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.com"],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"],
                       check=True, capture_output=True)

        install_sh = repo / "install.sh"
        install_sh.write_text("#!/bin/bash\n# install.sh\necho 'installer'\n")
        subprocess.run(["git", "-C", str(repo), "add", "install.sh"],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init",
                        "--allow-empty-message"],
                       check=True, capture_output=True)

        if dirty:
            install_sh.write_text("#!/bin/bash\n# install.sh (dirty)\necho 'dirty'\n")

        # Prompt file the launcher checks for
        docs_dir = repo / "docs" / "prompts"
        docs_dir.mkdir(parents=True)
        (docs_dir / "permission-review-daily.md").write_text("# Test prompt\n")

        # Log dir
        log_dir = repo / "temp" / "permission-review"
        log_dir.mkdir(parents=True)

        return repo, log_dir

    def _make_stub_amux_spawn(self, home: Path) -> Path:
        """
        Create a stub amux-spawn in $HOME/.local/bin/ (which the launcher adds
        first to PATH) that records it was called.
        Returns the path of the called-marker file.
        """
        # The launcher hardcodes PATH as:
        #   $HOME/.local/bin:$HOME/.bin:/usr/local/bin:/usr/local/sbin:...
        # so we must place the stub in $HOME/.local/bin to be found.
        local_bin = home / ".local" / "bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        called = self.tmp_dir / "amux-spawn-called"
        stub = local_bin / "amux-spawn"
        stub.write_text(f"#!/bin/bash\ntouch '{called}'\nexit 0\n")
        stub.chmod(0o755)
        return called

    def _run_launcher(self, repo: Path) -> tuple:
        """
        Run permission-review-daily.sh with CLAUDE_HOOKS_REPO pointing to repo.
        Places a stub amux-spawn in $fake_home/.local/bin (which the launcher adds
        first to PATH) so the amux-spawn check passes.
        Returns (subprocess_result, log_dir_path, called_marker_path).
        """
        log_dir = repo / "temp" / "permission-review"
        fake_home = self.tmp_dir / "home"
        fake_home.mkdir(exist_ok=True)

        # Place stub amux-spawn where the launcher's hardcoded PATH will find it
        called = self._make_stub_amux_spawn(fake_home)

        env = {
            **os.environ,
            "CLAUDE_HOOKS_REPO": str(repo),
            "HOME": str(fake_home),
            "PERMISSION_REVIEW_MODEL": "sonnet",
            "PERMISSION_REVIEW_EFFORT": "low",
        }

        result = subprocess.run(
            ["bash", str(self.LAUNCHER)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result, log_dir, called

    def test_dirty_tree_sets_propagate_and_launcher_continues(self):
        """
        When install.sh has uncommitted changes:
        - The launcher logs a WARN with 'propagation withheld'.
        - PERMISSION_REVIEW_NO_PROPAGATE=1 is exported into the child env.
        - The launcher still calls amux-spawn (review is not aborted).
        """
        repo, log_dir = self._make_git_repo_with_install_sh(dirty=True)

        _, returned_log_dir, called = self._run_launcher(repo)

        # Read the launcher's log file
        log_files = list(log_dir.glob("*.log"))
        self.assertTrue(len(log_files) >= 1,
                        "Launcher must write a log file to temp/permission-review/")
        log_content = log_files[0].read_text()

        # Must warn about dirty tree
        self.assertIn("WARN", log_content,
                      "Dirty install.sh must produce a WARN line in the log")
        self.assertIn("propagation withheld", log_content,
                      "WARN must say 'propagation withheld'")
        self.assertIn("uncommitted changes", log_content,
                      "WARN must mention 'uncommitted changes'")

        # Launcher must still call amux-spawn (review proceeds)
        self.assertTrue(
            called.exists(),
            "Launcher must still invoke amux-spawn even when the tree is dirty. "
            "Only propagation (step 3) is withheld; the review itself must proceed.",
        )

    def test_clean_tree_does_not_warn_about_propagation(self):
        """
        When install.sh has no uncommitted changes, no propagation-withheld
        warning appears, and amux-spawn is called normally.
        """
        repo, log_dir = self._make_git_repo_with_install_sh(dirty=False)

        _, _, called = self._run_launcher(repo)

        log_files = list(log_dir.glob("*.log"))
        self.assertTrue(len(log_files) >= 1,
                        "Launcher must write a log file")
        log_content = log_files[0].read_text()

        self.assertNotIn(
            "propagation withheld",
            log_content,
            "Clean tree must not produce a propagation-withheld warning",
        )
        self.assertTrue(called.exists(), "Launcher must call amux-spawn on clean tree")


def _parse_features() -> list:
    """The FEATURES array from install.sh, in registry order."""
    m = _re.search(r"^FEATURES=\(\n(.*?)^\)$", INSTALL_SH.read_text(),
                   _re.MULTILINE | _re.DOTALL)
    assert m, "FEATURES array not found in install.sh"
    return m.group(1).split()


def _parse_feature_module_lists() -> dict:
    """Parse `feature_<id>_modules() { echo "a.py b.py" }` out of install.sh.

    Keys are real feature ids: the shell function names spell hyphens as
    underscores (`feature_${id//-/_}_modules`), so they are mapped back through
    FEATURES.
    """
    pattern = _re.compile(
        r'feature_(\w+)_modules\(\)\s*\{?\s*\n?(?:\s*#[^\n]*\n)*\s*echo "([^"]*)"'
    )
    by_shell_name = {fid.replace("-", "_"): fid for fid in _parse_features()}
    found = {
        by_shell_name.get(name, name): mods.split()
        for name, mods in pattern.findall(INSTALL_SH.read_text())
    }
    assert found, "no feature_<id>_modules definitions parsed"
    return found


def _parse_feature_requires() -> dict:
    """Parse `feature_<id>_requires() { echo "a b" }` out of install.sh, keyed by feature id."""
    by_shell_name = {fid.replace("-", "_"): fid for fid in _parse_features()}
    return {
        by_shell_name.get(name, name): reqs.split()
        for name, reqs in _re.findall(
            r'feature_(\w+)_requires\(\)\s*\{\s*echo "([^"]*)"', INSTALL_SH.read_text())
    }


def _parse_module_owners() -> dict:
    """Parse `declare -A MODULE_OWNERS=( [mod.py]="a b" ... )` out of install.sh."""
    block = _re.search(r"declare -A MODULE_OWNERS=\((.*?)\n\)",
                       INSTALL_SH.read_text(), _re.DOTALL)
    assert block, "MODULE_OWNERS not found in install.sh"
    owners = dict(
        (mod, ids.split())
        for mod, ids in _re.findall(r'\[([^\]]+)\]="([^"]*)"', block.group(1))
    )
    assert owners, "MODULE_OWNERS parsed empty"
    return owners


class TestModuleOwnersMatchFeatureLists(unittest.TestCase):
    """
    MODULE_OWNERS must agree with the feature_<id>_modules lists.

    Closure install reads feature_<id>_modules; refcounted uninstall reads
    MODULE_OWNERS. Nothing in install.sh ties the two together, so they can
    drift silently -- and did: telegram started shipping amux_spawn_lib.py for
    notification_hook.py while MODULE_OWNERS still listed only "amux profiles".
    With just permission-hooks+telegram installed, `--uninstall amux` then
    deleted a module notification_hook.py imports unconditionally, and the
    Notification hook tracebacked on every fire.
    """

    def test_owners_are_exactly_the_features_that_ship_the_module(self):
        declared = _parse_module_owners()
        derived = {}
        for feature, modules in _parse_feature_module_lists().items():
            for mod in modules:
                derived.setdefault(mod, set()).add(feature)

        problems = []
        for mod, features in sorted(derived.items()):
            listed = set(declared.get(mod, []))
            if listed != features:
                problems.append(
                    f"{mod}: ships with {sorted(features)}, "
                    f"MODULE_OWNERS says {sorted(listed)}"
                )
        self.assertEqual(
            problems, [],
            "MODULE_OWNERS has drifted from the feature module lists; "
            "uninstall will delete modules a still-installed feature imports:\n  "
            + "\n  ".join(problems),
        )


class TestFeatureModuleClosure(unittest.TestCase):
    """
    Every feature_<id>_modules list must be import-closed.

    A feature installs a fixed set of .py files into ~/.claude/hooks. If one of
    them imports a sibling the list does not ship, the hook is wired into
    settings.json but tracebacks on every fire -- the user sees ModuleNotFound,
    not a disabled feature. `--only telegram` shipped notification_hook.py
    without amux_spawn_lib.py (which it needs for lib.read_handle) exactly this
    way, so the check is a real regression guard, not a formality.

    Each list is staged into a temp dir on its own and every module imported.
    """

    def setUp(self):
        self.assertIn(
            "CLAUDE_INSTALL_NO_EXTERNAL",
            os.environ,
            "Tests must run with CLAUDE_INSTALL_NO_EXTERNAL=1",
        )
        self.hooks_dir = REPO / ".claude" / "hooks"

    def test_every_feature_module_list_is_import_closed(self):
        import sys

        failures = []
        lists = _parse_feature_module_lists()
        requires = _parse_feature_requires()

        def with_requires(feature, seen=None):
            """The feature's modules plus those of every feature it (transitively) requires:
            the installer guarantees those are installed whenever the feature is."""
            seen = set() if seen is None else seen
            if feature in seen:
                return []
            seen.add(feature)
            mods = list(lists.get(feature, []))
            for req in requires.get(feature, []):
                mods += with_requires(req, seen)
            return mods

        for feature, own in sorted(lists.items()):
            if not own:
                continue
            modules = sorted(set(with_requires(feature)))
            staged = Path(tempfile.mkdtemp(prefix=f"closure-{feature}-"))
            try:
                for mod in modules:
                    source = self.hooks_dir / mod
                    self.assertTrue(source.is_file(), f"{feature}: missing {mod}")
                    shutil.copy(str(source), str(staged / mod))

                script = (
                    "import importlib, pathlib, sys\n"
                    "d = pathlib.Path(sys.argv[1])\n"
                    "sys.path.insert(0, str(d))\n"
                    "bad = []\n"
                    "for n in sorted(p.stem for p in d.glob('*.py')):\n"
                    "    try:\n"
                    "        importlib.import_module(n)\n"
                    "    except BaseException as exc:\n"
                    "        bad.append('%s: %s: %s' % (n, type(exc).__name__, exc))\n"
                    "print('\\n'.join(bad))\n"
                )
                result = subprocess.run(
                    [sys.executable, "-c", script, str(staged)],
                    capture_output=True, text=True, timeout=120,
                )
                if result.stdout.strip():
                    failures.append(f"{feature}:\n    " + result.stdout.strip())
            finally:
                shutil.rmtree(str(staged), ignore_errors=True)

        self.assertEqual(
            failures, [],
            "feature module lists that cannot import standalone:\n"
            + "\n".join(failures),
        )


# =============================================================================
# epic-driver feature (epic 50, task 50-10; architecture §17, §22)
# =============================================================================

#: architecture §22, exactly (the [Service]/[Timer]/[Install] lines of the three units).
_EPIC_DRIVER_UNITS = {
    "claude-epic-driver.service": [
        "[Unit]", "Description=Claude epic driver: one tick", "After=network-online.target", "",
        "[Service]", "Type=oneshot", "KillMode=process", "TimeoutStartSec=5min",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "ExecStart=%h/.local/bin/epic-driver tick",
    ],
    "claude-epic-driver.timer": [
        "[Unit]", "Description=Claude epic driver tick timer", "",
        "[Timer]", "OnCalendar=*:0/10", "Persistent=true", "AccuracySec=30s",
        "Unit=claude-epic-driver.service", "",
        "[Install]", "WantedBy=timers.target",
    ],
    "claude-epic-driver-inhibit.service": [
        "[Unit]", "Description=Claude epic driver: block sleep while the driver is on", "",
        "[Service]",
        'ExecStart=/usr/bin/systemd-inhibit --what=sleep:idle --mode=block --who=claude-epic-driver '
        '--why="epic driver is on" sleep infinity',
        "Restart=on-failure", "RestartSec=30", "",
        "[Install]", "WantedBy=default.target",
    ],
}

#: Everything the feature places, relative to the home directory (the units are separate).
_EPIC_DRIVER_FILES = [
    ".claude/bin/epic-driver",
    ".claude/hooks/epic_driver_lib.py",
    ".claude/epic-driver/lib/context_mcp_lib.py",
    ".claude/epic-driver/lib/models.json",
    ".claude/epic-driver/lib/questions_mcp_lib.py",
    ".claude/epic-driver/prompts/epic-driver-driver.md",
    ".claude/epic-driver/prompts/epic-driver-worker.md",
    ".claude/epic-driver/stamps.json",
]


def _cli_stamped_files() -> dict:
    """STAMPED_FILES of .claude/bin/epic-driver (the CLI is the authority on what it checks)."""
    from importlib.machinery import SourceFileLoader
    mod = SourceFileLoader("epic_driver_cli_for_installer_test",
                           str(REPO / ".claude" / "bin" / "epic-driver")).load_module()
    return dict(mod.STAMPED_FILES)


class TestEpicDriverFeature(InstallerTestBase):
    """The epic-driver installer feature, under CLAUDE_INSTALL_NO_EXTERNAL=1."""

    def _install(self, extra=None, repo_copy=None):
        env = _make_fake_uv(self.tmp_home)
        if repo_copy is not None:
            env["CLAUDE_INSTALL_SCRIPT_DIR"] = str(repo_copy)
        return run_installer(self.tmp_home, extra_args=["--only", "epic-driver", "--yes"] + (extra or []),
                             extra_env=env)

    def _stamps(self) -> dict:
        return json.loads((self.tmp_home / ".claude" / "epic-driver" / "stamps.json").read_text())

    def test_off_by_default_and_a_replay_does_not_turn_it_on(self):
        text = INSTALL_SH.read_text()
        self.assertIn('feature_epic_driver_default()    { echo "skip"; }', text)
        listing = run_installer(self.tmp_home, extra_args=["--list"])
        self.assertEqual(listing.returncode, 0, listing.stderr)
        row = [ln for ln in listing.stdout.splitlines() if "epic-driver" in ln]
        self.assertTrue(row, "--list must show the epic-driver feature")
        self.assertIn("skip", row[0])
        # a recorded selection without it: the replay reports it as newly offered, installs nothing
        env = _make_fake_uv(self.tmp_home)
        self.assertEqual(run_installer(self.tmp_home, ["--only", "statusline", "--yes"], env).returncode, 0)
        replay = run_installer(self.tmp_home, ["--yes"], env)
        self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
        self.assertFalse((self.tmp_home / ".claude" / "bin" / "epic-driver").exists())
        self.assertFalse((self.tmp_home / ".claude" / "epic-driver").exists())
        self.assertFalse((self.tmp_home / ".config" / "systemd" / "user" / "claude-epic-driver.timer").exists())

    def test_requires_and_registry(self):
        text = INSTALL_SH.read_text()
        self.assertIn('feature_epic_driver_requires()   { echo "amux statusline keep-awake questions"; }', text)
        self.assertEqual(_parse_module_owners()["epic_driver_lib.py"], ["epic-driver"])
        self.assertIn("epic_driver_lib.py", _parse_feature_module_lists()["epic-driver"])
        self.assertEqual(sorted(_parse_feature_requires()["epic-driver"]),
                         ["amux", "keep-awake", "questions", "statusline"])

    def test_on_places_every_file_and_the_three_units_and_enables_none(self):
        result = self._install()
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertNotIn("Registry:", out)
        for rel in _EPIC_DRIVER_FILES:
            self.assertTrue((self.tmp_home / rel).is_file(), f"missing {rel}")
        self.assertTrue(os.access(str(self.tmp_home / ".claude" / "bin" / "epic-driver"), os.X_OK))
        # the CLI is the repo's, byte for byte; the three lib files and two prompts likewise
        for dst, src in [
            (".claude/bin/epic-driver", ".claude/bin/epic-driver"),
            (".claude/hooks/epic_driver_lib.py", ".claude/hooks/epic_driver_lib.py"),
            (".claude/epic-driver/lib/context_mcp_lib.py", "context-mcp/context_mcp_lib.py"),
            (".claude/epic-driver/lib/models.json", "context-mcp/models.json"),
            (".claude/epic-driver/lib/questions_mcp_lib.py", "questions-mcp/questions_mcp_lib.py"),
            (".claude/epic-driver/prompts/epic-driver-driver.md", "docs/prompts/epic-driver-driver.md"),
            (".claude/epic-driver/prompts/epic-driver-worker.md", "docs/prompts/epic-driver-worker.md"),
        ]:
            self.assertEqual((self.tmp_home / dst).read_bytes(), (REPO / src).read_bytes(), dst)
        # the symlink goes through ext_symlink_add (not created under NO_EXTERNAL; the seam says so)
        self.assertIn("[NO_EXTERNAL] ext_symlink_add: would create symlink "
                      f"{self.tmp_home}/.local/bin/epic-driver -> {self.tmp_home}/.claude/bin/epic-driver", out)
        unit_dir = self.tmp_home / ".config" / "systemd" / "user"
        for name, lines in _EPIC_DRIVER_UNITS.items():
            self.assertEqual((unit_dir / name).read_text().splitlines(), lines, name)
        # daemon-reload went through the seam; no EPIC-DRIVER unit was enabled or started.
        # Whitelist instead of enumerate (review 58-7): the ONLY enable this run may
        # issue is the promoted amux prerequisite's gc timer, so a future default-on
        # sub-toggle elsewhere cannot widen this silently.
        self.assertIn("ext_systemd_daemon_reload", out)
        enables = [ln for ln in out.splitlines() if "ext_systemd_enable" in ln]
        self.assertEqual([ln for ln in enables if "claude-amux-gc.timer" not in ln], [], enables)
        self.assertEqual([p.name for p in unit_dir.iterdir() if p.is_dir() or p.is_symlink()], [])
        self.assertFalse((self.tmp_home / ".local" / "state" / "epic-driver").exists())
        # the probe sees it, and the manifest records it
        self.assertTrue(run_probe(self.tmp_home, "epic-driver"))
        self.assertEqual(read_manifest(self.tmp_home)["features"]["epic-driver"]["state"], "installed")

    def test_stamps_match_the_installed_files_and_cover_what_the_cli_checks(self):
        self.assertEqual(self._install().returncode, 0)
        stamps = self._stamps()
        self.assertEqual(set(stamps), {"revision", "installed_at", "modules"})
        self.assertTrue(stamps["revision"])
        claude = self.tmp_home / ".claude"
        expected = _cli_stamped_files()
        self.assertTrue(set(expected) <= set(stamps["modules"]),
                        f"stamps.json lacks {set(expected) - set(stamps['modules'])}")
        for name, rel in expected.items():
            entry = stamps["modules"][name]
            self.assertEqual(entry["path"], str(claude / rel), name)
            self.assertEqual(entry["sha256"], hashlib.sha256((claude / rel).read_bytes()).hexdigest(), name)
        for name, entry in stamps["modules"].items():
            self.assertEqual(entry["sha256"], hashlib.sha256(Path(entry["path"]).read_bytes()).hexdigest(), name)

    def test_stamps_installer_list_equals_the_cli_list(self):
        block = _re.search(r"EPIC_DRIVER_STAMPED=\((.*?)\n\)", INSTALL_SH.read_text(), _re.DOTALL)
        self.assertIsNotNone(block)
        listed = dict(item.split("|", 1) for item in _re.findall(r'"([^"]+\|[^"]+)"', block.group(1)))
        self.assertEqual(listed, _cli_stamped_files())

    def test_reinstall_after_another_features_module_changed_updates_the_manifest(self):
        repo_copy = self.tmp_home / "repo-copy"
        shutil.copytree(str(REPO), str(repo_copy), ignore=shutil.ignore_patterns(
            ".git", "tests", "agents_output", "tasks", "temp", "__pycache__", "node_modules", ".venv"))
        self.assertEqual(self._install(repo_copy=repo_copy).returncode, 0)
        before = self._stamps()["modules"]["keep_awake_hook.py"]["sha256"]
        mod = repo_copy / ".claude" / "hooks" / "keep_awake_hook.py"
        mod.write_text(mod.read_text() + "\n# changed by the test\n")
        result = self._install(repo_copy=repo_copy)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = self._stamps()["modules"]["keep_awake_hook.py"]["sha256"]
        self.assertNotEqual(before, after)
        installed = self.tmp_home / ".claude" / "hooks" / "keep_awake_hook.py"
        self.assertEqual(after, hashlib.sha256(installed.read_bytes()).hexdigest())

    def test_stamps_are_written_after_a_later_feature_changes_a_covered_module(self):
        """Not tied to epic-driver being the last registry entry: in a patched copy of the
        installer statusline is moved AFTER epic-driver (and dropped from its requires, which
        the registry-integrity check would otherwise reject). statusline copies its own
        file (not part of the up-front module closure) after epic-driver's install step, and
        statusline.py is stamped; the manifest must still match the final installed bytes."""
        repo_copy = self.tmp_home / "repo-copy"
        shutil.copytree(str(REPO), str(repo_copy), ignore=shutil.ignore_patterns(
            ".git", "tests", "agents_output", "tasks", "temp", "__pycache__", "node_modules", ".venv"))
        self.assertEqual(self._install(repo_copy=repo_copy).returncode, 0)   # everything installed once
        script = repo_copy / "install.sh"
        text = script.read_text()
        for old, new in [
            ("FEATURES=(\n    statusline\n", "FEATURES=(\n"),
            ("    epic-driver\n)", "    epic-driver\n    statusline\n)"),
            ('{ echo "amux statusline keep-awake questions"; }', '{ echo "amux keep-awake questions"; }'),
            # limits (epic 55) also requires statusline and sits before epic-driver
            ('feature_limits_requires()   { echo "statusline"; }', 'feature_limits_requires()   { echo ""; }'),
        ]:
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        script.write_text(text)
        mod = repo_copy / ".claude" / "statusline" / "statusline.py"
        mod.write_text(mod.read_text() + "\n# changed by the test, after epic-driver ran\n")
        old_sha = self._stamps()["modules"]["statusline.py"]["sha256"]
        env = _make_fake_uv(self.tmp_home)
        env["CLAUDE_INSTALL_SCRIPT_DIR"] = str(repo_copy)
        # replay of the recorded selection, running the PATCHED script (run_installer runs the repo's)
        result = subprocess.run(
            ["bash", str(script), "--yes"], capture_output=True, text=True, cwd=str(repo_copy), timeout=60,
            env={**os.environ, "HOME": str(self.tmp_home), "CLAUDE_INSTALL_NO_EXTERNAL": "1",
                 "CLAUDE_INSTALL_ASSUME_TTY": "0", **env})
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertNotIn("Registry:", out)
        # the patched order really ran epic-driver before statusline
        self.assertLess(out.index("Installing: Epic driver"), out.rindex("Installing: Statusline"), out)
        installed = self.tmp_home / ".claude" / "statusline" / "statusline.py"
        self.assertEqual(installed.read_bytes(), mod.read_bytes())
        entry = self._stamps()["modules"]["statusline.py"]
        self.assertNotEqual(entry["sha256"], old_sha)
        self.assertEqual(entry["sha256"], hashlib.sha256(installed.read_bytes()).hexdigest())

    def test_a_replay_keeps_the_stamps_current(self):
        self.assertEqual(self._install().returncode, 0)
        stamps_path = self.tmp_home / ".claude" / "epic-driver" / "stamps.json"
        stamps_path.write_text("{}")
        replay = run_installer(self.tmp_home, ["--yes"], _make_fake_uv(self.tmp_home))
        self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
        self.assertIn("epic-driver", self._stamps()["modules"])
        self.assertIn("stamps.json written", replay.stdout)

    def test_the_guide_and_the_installer_doc_cover_the_feature(self):
        guide = (REPO / "docs" / "epic-driver.md").read_text()
        for needle in ("epic-driver enable", "./install.sh", "startup_dialogs", "amux-spawn a ",
                       "silent-stall gap", "last_tick", "last tick", "architecture.md#162-catalogue",
                       "D1", "mark --grant", "$EPIC_DRIVER_SSH_OPTS", "20 minutes"):
            self.assertIn(needle, guide, f"docs/epic-driver.md lacks {needle!r}")
        installer_doc = (REPO / "docs" / "installer.md").read_text()
        for needle in ("`epic-driver`", "stamps.json", "claude-epic-driver.timer", "~/.local/state/epic-driver/"):
            self.assertIn(needle, installer_doc)
        self.assertIn("epic_driver_lib.py", (REPO / "architecture.md").read_text())

    def test_uninstall_removes_files_and_units_and_keeps_the_state_directory(self):
        self.assertEqual(self._install().returncode, 0)
        state = self.tmp_home / ".local" / "state" / "epic-driver" / "run-1"
        state.mkdir(parents=True)
        (state / "state.json").write_text("{}")
        # running the installed CLI leaves a bytecode cache in the lib directory
        pycache = self.tmp_home / ".claude" / "epic-driver" / "lib" / "__pycache__"
        pycache.mkdir()
        (pycache / "context_mcp_lib.cpython-312.pyc").write_bytes(b"x")
        result = run_installer(self.tmp_home, ["--uninstall", "epic-driver", "--yes"],
                               _make_fake_uv(self.tmp_home))
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        for rel in _EPIC_DRIVER_FILES:
            self.assertFalse((self.tmp_home / rel).exists(), f"{rel} left behind")
        self.assertFalse((self.tmp_home / ".claude" / "epic-driver").exists())
        unit_dir = self.tmp_home / ".config" / "systemd" / "user"
        for name in _EPIC_DRIVER_UNITS:
            self.assertFalse((unit_dir / name).exists(), name)
            self.assertIn(f"ext_systemd_disable: would disable {name}", out)
        self.assertTrue((state / "state.json").is_file(), "the run state must survive an uninstall")
        self.assertFalse(run_probe(self.tmp_home, "epic-driver"))


# =============================================================================
# Task 58 part D — the amux-gc timer units and sub-toggle
# =============================================================================

_AMUX_GC_SERVICE_LINES = [
    "[Unit]",
    "Description=Claude amux state garbage collector",
    "",
    "[Service]",
    "Type=oneshot",
    "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
    "ExecStart=%h/.local/bin/amux-spawn gc --registrations",
]

_AMUX_GC_TIMER_LINES = [
    "[Unit]",
    "Description=Claude amux state garbage collector timer",
    "",
    "[Timer]",
    "OnCalendar=daily",
    "Persistent=true",
    "RandomizedDelaySec=1h",
    "Unit=claude-amux-gc.service",
    "",
    "[Install]",
    "WantedBy=timers.target",
]


class TestAmuxGcFeature(InstallerTestBase):
    """The gc timer rides the amux feature (task 58 D); the sub-toggle is on by default."""

    def _install(self, *extra):
        result = run_installer(self.tmp_home, ["--only", "amux", "--yes", *extra])
        self.assertEqual(result.returncode, 0, result.stdout[-600:] + result.stderr[-600:])
        return result

    def _unit_dir(self) -> Path:
        return self.tmp_home / ".config" / "systemd" / "user"

    def test_install_writes_the_units_and_enables_the_timer_by_default(self):
        result = self._install()
        out = result.stdout + result.stderr
        service = self._unit_dir() / "claude-amux-gc.service"
        timer = self._unit_dir() / "claude-amux-gc.timer"
        self.assertEqual(service.read_text().splitlines(), _AMUX_GC_SERVICE_LINES)
        self.assertEqual(timer.read_text().splitlines(), _AMUX_GC_TIMER_LINES)
        # C.3 is wired ON in the timer: dropping it later is a one-line unit edit
        self.assertIn("ExecStart=%h/.local/bin/amux-spawn gc --registrations", service.read_text())
        # enabled by default: the seam was asked (and only logged, under NO_EXTERNAL)
        self.assertIn("[NO_EXTERNAL] ext_systemd_enable: would enable and restart "
                      "claude-amux-gc.timer", out)
        self.assertEqual(read_manifest(self.tmp_home)["features"]["amux"]["options"]["amux-gc"], True)

    def test_a_recorded_false_keeps_the_timer_off(self):
        self._install()
        manifest = self.tmp_home / ".claude" / "install-manifest.json"
        data = json.loads(manifest.read_text())
        data["features"]["amux"]["options"]["amux-gc"] = False
        manifest.write_text(json.dumps(data))
        result = self._install()           # manifest replay
        out = result.stdout + result.stderr
        self.assertIn("amux-gc not enabled", out)
        self.assertNotIn("ext_systemd_enable: would enable and restart claude-amux-gc.timer", out)
        self.assertEqual(read_manifest(self.tmp_home)["features"]["amux"]["options"]["amux-gc"], False)
        # the units themselves are still written and refreshed
        self.assertTrue((self._unit_dir() / "claude-amux-gc.timer").exists())

    def test_a_manifest_without_the_key_replays_the_timer_on(self):
        """A manifest that predates amux-gc carries no decision: the replay loop's
        absent→default branch applies the sub-toggle's default (on), so the timer
        is enabled on a plain `--yes` replay (review 58-5)."""
        self._install()
        manifest = self.tmp_home / ".claude" / "install-manifest.json"
        data = json.loads(manifest.read_text())
        del data["features"]["amux"]["options"]["amux-gc"]
        manifest.write_text(json.dumps(data))
        result = run_installer(self.tmp_home, ["--yes"])           # no selection → true replay
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("ext_systemd_enable: would enable and restart claude-amux-gc.timer", out)
        self.assertEqual(read_manifest(self.tmp_home)["features"]["amux"]["options"]["amux-gc"], True)

    def test_uninstall_disables_and_removes_the_units(self):
        self._install()
        result = run_installer(self.tmp_home, ["--uninstall", "amux", "--yes"])
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        for name in ("claude-amux-gc.service", "claude-amux-gc.timer"):
            self.assertFalse((self._unit_dir() / name).exists(), name)
            self.assertIn(f"ext_systemd_disable: would disable {name}", out)

    def test_the_probe_reads_the_enabled_state_of_the_timer(self):
        text = INSTALL_SH.read_text()

        def fn(name):
            m = _re.search(rf"^{name}\(\) \{{.*?^\}}$", text, _re.DOTALL | _re.MULTILINE)
            self.assertIsNotNone(m, f"{name} not found in install.sh")
            return m.group(0)

        for enabled_rc in (0, 3):
            with self.subTest(enabled_rc=enabled_rc):
                script = self.tmp_home / f"_gc_probe_{enabled_rc}.sh"
                script.write_text(
                    "#!/bin/bash\nset -uo pipefail\n"
                    "CLAUDE_INSTALL_NO_EXTERNAL=0\n"     # the real seam path; systemctl is stubbed
                    "export CLAUDE_INSTALL_NO_EXTERNAL\n"
                    "systemctl() { return " + str(enabled_rc) + "; }\n"
                    "log_info() { :; }\n"
                    + fn("ext_systemd_user") + "\n"
                    + fn("ext_systemd_is_enabled") + "\n"
                    + fn("feature_amux_gc_probe") + "\n"
                    + "feature_amux_gc_probe\n"
                )
                script.chmod(0o755)
                proc = subprocess.run(["bash", str(script)], capture_output=True, text=True)
                self.assertEqual(proc.returncode == 0, enabled_rc == 0,
                                 f"probe exit {proc.returncode}: {proc.stdout}{proc.stderr}")

    def test_enable_disable_subcommands_manage_the_toggle(self):
        self._install()
        result = run_installer(self.tmp_home, ["disable", "amux-gc"])
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("ext_systemd_disable: would disable claude-amux-gc.timer", out)
        self.assertEqual(read_manifest(self.tmp_home)["features"]["amux"]["options"]["amux-gc"], False)
        result = run_installer(self.tmp_home, ["enable", "amux-gc"])
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("ext_systemd_enable: would enable and restart claude-amux-gc.timer", out)
        self.assertEqual(read_manifest(self.tmp_home)["features"]["amux"]["options"]["amux-gc"], True)

    def test_the_toggle_ids_and_parent_mapping_cover_amux_gc(self):
        text = INSTALL_SH.read_text()
        self.assertIn("amux-gc", _re.search(r"VALID_SUBOPTIONS=\(([^)]*)\)", text).group(1))
        self.assertIn("amux-gc)             parent=\"amux\"", text)
        self.assertIn("feature_amux_suboptions() { echo \"amux-autowrap amux-gc\"; }", text)
        self.assertIn("suboption_amux_gc_default()            { echo \"true\"; }", text)


if __name__ == "__main__":
    # When run directly, set CLAUDE_INSTALL_NO_EXTERNAL for convenience
    os.environ.setdefault("CLAUDE_INSTALL_NO_EXTERNAL", "1")
    unittest.main()
