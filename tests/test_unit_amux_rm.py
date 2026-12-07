#!/usr/bin/env python3
"""Unit tests for ``amux-spawn rm`` (task 10-06), ``stop`` and ``gc`` (task 58).

Covers refuse-live, force-kill, idle-reap, unknown-handle, terminated-reap,
and JSON output — with ``tmux has-session`` and ``_amux_rm`` stubbed.
No real amux/tmux calls, no network, no real ``~/.amux`` / ``~/.claude``.

Mirrors the existing suite conventions in ``test_unit_amux_reads.py``:
isolated AMUX_HOME via patch.multiple, tmpdir per test, tmux/amux stubbed.

Done-criteria coverage (task 10-06):
- rm on idle/terminated: registry file gone; ls --all no longer lists it; exit 0.
- rm on running/stuck: refuses without --force; with --force kills and removes.
- rm on unknown handle: exit 1 with a stderr message.

Task 58 (stop, part B): the handle/registration/meta survive a stop; a live
session is refused without --force; the ``stopped`` lifecycle event records the
caller; a terminated session is a no-op success.

Task 58 (gc, part C): only stopped handles older than the cutoff go; orphan
logs go; plain registrations go only with --registrations; nothing with a tmux
session and nothing an enabled driver run lists as live is ever touched;
--dry-run changes nothing.
"""

import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

_HOOKS = Path(__file__).parent.parent / ".claude" / "hooks"
_BIN = Path(__file__).parent.parent / ".claude" / "bin" / "amux-spawn"
sys.path.insert(0, str(_HOOKS))

import amux_spawn_lib as lib  # noqa: E402
import lifecycle_events  # noqa: E402


def _load_cli():
    spec = importlib.util.spec_from_loader(
        "amux_spawn_cli",
        importlib.machinery.SourceFileLoader("amux_spawn_cli", str(_BIN)),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = _load_cli()


def _redirect_amux_home(tmp: Path):
    return patch.multiple(
        lib,
        AMUX_HOME=tmp,
        AMUX_SESSIONS_DIR=tmp / "sessions",
        SPAWN_DIR=tmp / "spawn",
        SPAWN_LOCK=tmp / "spawn" / ".lock",
    )


def _seed_handle(name: str, abs_dir: str, transcript_path: str, **overrides) -> dict:
    h = lib.new_handle(
        name=name,
        session_id="11111111-2222-3333-4444-555555555555",
        run_id="rid",
        abs_dir=abs_dir,
        transcript_path=transcript_path,
        stuck_after_s=600,
    )
    h.update(overrides)
    lib.write_handle(name, h)
    return h


def _write_transcript(path: Path, lines: list, mtime: float | None = None) -> float:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return os.path.getmtime(path)


def _assistant_text(text: str) -> dict:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


# ── Refuse live (no --force) ──────────────────────────────────────────────────


class TestRmRefuseLive(unittest.TestCase):
    """rm on a running or stuck session refuses without --force."""

    def test_refuses_running_session_without_force(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                bg = [{"type": "shell", "status": "running", "id": "t1",
                       "command": "sleep 30"}]
                m = _write_transcript(tpath, [_assistant_text("kicked off")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="running", mtime_at_stop=m, background_tasks=bg)
                stdout = io.StringIO()
                stderr = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                        rc = cli.main(["rm", "p-2"])
                self.assertEqual(rc, 1)
                # Error message must name the derived state.
                self.assertIn("running", stderr.getvalue())
                # Handle still exists — nothing was deleted.
                self.assertTrue(lib.handle_path("p-2").exists())
                # Nothing on stdout.
                self.assertEqual(stdout.getvalue().strip(), "")

    def test_refuses_stuck_session_without_force(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                old = time.time() - 1000
                bg = [{"type": "shell", "status": "running", "id": "t1",
                       "command": "sleep 9999"}]
                m = _write_transcript(tpath, [_assistant_text("kicked off")], mtime=old)
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="running", mtime_at_stop=m,
                             background_tasks=bg, stuck_after_s=600)
                stdout = io.StringIO()
                stderr = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                        rc = cli.main(["rm", "p-2"])
                self.assertEqual(rc, 1)
                self.assertIn("stuck", stderr.getvalue())
                self.assertTrue(lib.handle_path("p-2").exists())


# ── Force-kill (--force on a live session) ────────────────────────────────────


class TestRmForceKill(unittest.TestCase):
    """rm --force kills and removes a running/stuck session."""

    def test_force_kills_running_session(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                bg = [{"type": "shell", "status": "running", "id": "t1",
                       "command": "sleep 30"}]
                m = _write_transcript(tpath, [_assistant_text("kicked off")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="running", mtime_at_stop=m, background_tasks=bg)
                amux_calls: list[str] = []

                def fake_amux_rm(name: str) -> None:
                    amux_calls.append(name)

                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm", side_effect=fake_amux_rm):
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2", "--force"])
                self.assertEqual(rc, 0)
                # Handle deleted from registry.
                self.assertFalse(lib.handle_path("p-2").exists())
                # amux rm was invoked.
                self.assertIn("p-2", amux_calls)

    def test_force_json_killed_true_for_running(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                bg = [{"type": "shell", "status": "running", "id": "t1"}]
                m = _write_transcript(tpath, [_assistant_text("running")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="running", mtime_at_stop=m, background_tasks=bg)
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm"):
                        with patch("sys.stdout", stdout), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2", "--force", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(stdout.getvalue())
                self.assertEqual(data["name"], "p-2")
                self.assertIn(data["state_at_rm"], ("running", "stuck"))
                self.assertTrue(data["killed"])

    def test_force_json_killed_true_for_stuck(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                old = time.time() - 1000
                bg = [{"type": "shell", "status": "running", "id": "t1",
                       "command": "sleep 9999"}]
                m = _write_transcript(tpath, [_assistant_text("kicked off")], mtime=old)
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="running", mtime_at_stop=m,
                             background_tasks=bg, stuck_after_s=600)
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm"):
                        with patch("sys.stdout", stdout), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2", "--force", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(stdout.getvalue())
                self.assertEqual(data["state_at_rm"], "stuck")
                self.assertTrue(data["killed"])


# ── Idle / terminated reap ────────────────────────────────────────────────────


class TestRmIdleReap(unittest.TestCase):
    """rm on an idle/terminated handle removes it cleanly (exit 0)."""

    def test_idle_reap_removes_handle_file(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="idle", mtime_at_stop=m, background_tasks=[])
                self.assertTrue(lib.handle_path("p-2").exists())
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm"):
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2"])
                self.assertEqual(rc, 0)
                self.assertFalse(lib.handle_path("p-2").exists())

    def test_idle_reap_not_listed_in_ls_all(self):
        """After rm, ls --all must no longer list the reaped session."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="idle", mtime_at_stop=m, background_tasks=[])

                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm"):
                        # Confirm it appears before rm.
                        buf = io.StringIO()
                        with patch("sys.stdout", buf):
                            cli.main(["ls", "--json", "--all"])
                        names_before = [
                            s["name"]
                            for s in json.loads(buf.getvalue())["sessions"]
                        ]
                        self.assertIn("p-2", names_before)

                        # rm it.
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2"])
                        self.assertEqual(rc, 0)

                        # Confirm it is gone from ls --all.
                        buf2 = io.StringIO()
                        with patch("sys.stdout", buf2):
                            cli.main(["ls", "--json", "--all"])
                        names_after = [
                            s["name"]
                            for s in json.loads(buf2.getvalue())["sessions"]
                        ]
                        self.assertNotIn("p-2", names_after)

    def test_terminated_reap_removes_handle_file(self):
        """A session whose tmux is gone (terminated) is still reaped cleanly."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="idle", last_state="idle", mtime_at_stop=m)
                # tmux_has_session=False -> derived state == terminated
                with patch.object(lib, "tmux_has_session", return_value=False):
                    with patch.object(cli, "_amux_rm"):
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2"])
                self.assertEqual(rc, 0)
                self.assertFalse(lib.handle_path("p-2").exists())

    def test_idle_reap_json_output(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="idle", mtime_at_stop=m, background_tasks=[])
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm"):
                        with patch("sys.stdout", stdout), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(stdout.getvalue())
                self.assertEqual(data["name"], "p-2")
                self.assertEqual(data["state_at_rm"], "idle")
                # idle reap does NOT kill anything.
                self.assertFalse(data["killed"])

    def test_terminated_reap_json_killed_false(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="idle", last_state="idle", mtime_at_stop=m)
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=False):
                    with patch.object(cli, "_amux_rm"):
                        with patch("sys.stdout", stdout), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-2", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(stdout.getvalue())
                self.assertEqual(data["state_at_rm"], "terminated")
                self.assertFalse(data["killed"])

    def test_amux_rm_called_for_idle_session(self):
        """Even for an idle session, amux rm is called to clean up amux state."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-2", "/ws/p", str(tpath),
                             state="idle", mtime_at_stop=m, background_tasks=[])
                amux_calls: list[str] = []

                def fake_amux_rm(name: str) -> None:
                    amux_calls.append(name)

                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_rm", side_effect=fake_amux_rm):
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", io.StringIO()):
                            cli.main(["rm", "p-2"])
                self.assertIn("p-2", amux_calls)


# ── Unknown handle ────────────────────────────────────────────────────────────


class TestRmUnknownHandle(unittest.TestCase):
    """rm on an unknown handle exits 1 with a descriptive stderr message."""

    def test_unknown_handle_exit_1(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                stdout = io.StringIO()
                stderr = io.StringIO()
                with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                    rc = cli.main(["rm", "nosuchsession"])
                self.assertEqual(rc, 1)
                # Session name must appear in the error message.
                self.assertIn("nosuchsession", stderr.getvalue())
                # Nothing on stdout.
                self.assertEqual(stdout.getvalue().strip(), "")

    def test_unknown_handle_no_crash(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                with patch("sys.stdout", io.StringIO()), \
                        patch("sys.stderr", io.StringIO()):
                    rc = cli.main(["rm", "does-not-exist"])
                self.assertEqual(rc, 1)

    def test_unknown_handle_json_arg_still_exits_1(self):
        """Even with --json, an unknown handle exits 1 (parity with status/last)."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                stderr = io.StringIO()
                with patch("sys.stdout", io.StringIO()), patch("sys.stderr", stderr):
                    rc = cli.main(["rm", "ghost-session", "--json"])
                self.assertEqual(rc, 1)
                self.assertIn("ghost-session", stderr.getvalue())


# ── _amux_rm warning behavior (Fix 1 / task 10-06 review) ────────────────────


class TestAmuxRmWarningBehavior(unittest.TestCase):
    """_amux_rm surfaces unexpected failures as STDERR warnings; tolerates
    the 'unknown session' case silently; handle is always deleted afterwards.
    """

    # -- Direct _amux_rm unit tests (subprocess.run stubbed) ------------------

    def test_unknown_session_stays_silent(self):
        """amux exits 1 with 'not found' on stderr → no warning emitted."""
        result = subprocess.CompletedProcess(
            args=["amux", "rm", "gone"],
            returncode=1,
            stdout="",
            stderr="error: session 'gone' not found",
        )
        stderr = io.StringIO()
        with patch("subprocess.run", return_value=result):
            with patch("sys.stderr", stderr):
                cli._amux_rm("gone")
        self.assertEqual(stderr.getvalue(), "")

    def test_non_zero_non_unknown_warns(self):
        """amux exits non-zero with unrecognised stderr → warning on stderr."""
        result = subprocess.CompletedProcess(
            args=["amux", "rm", "live"],
            returncode=1,
            stdout="",
            stderr="error: permission denied",
        )
        stderr = io.StringIO()
        with patch("subprocess.run", return_value=result):
            with patch("sys.stderr", stderr):
                cli._amux_rm("live")
        self.assertIn("warning", stderr.getvalue())
        self.assertIn("1", stderr.getvalue())  # returncode in message

    def test_non_zero_no_stderr_warns(self):
        """amux exits non-zero with empty stderr → warning that includes returncode."""
        result = subprocess.CompletedProcess(
            args=["amux", "rm", "x"],
            returncode=2,
            stdout="",
            stderr="",
        )
        stderr = io.StringIO()
        with patch("subprocess.run", return_value=result):
            with patch("sys.stderr", stderr):
                cli._amux_rm("x")
        self.assertIn("warning", stderr.getvalue())
        self.assertIn("2", stderr.getvalue())

    def test_file_not_found_warns(self):
        """amux binary not on PATH → warning on stderr, no raise."""
        stderr = io.StringIO()
        with patch("subprocess.run", side_effect=FileNotFoundError("amux: not found")):
            with patch("sys.stderr", stderr):
                cli._amux_rm("anyname")
        self.assertIn("warning", stderr.getvalue())

    def test_timeout_warns(self):
        """amux times out → warning on stderr, no raise."""
        stderr = io.StringIO()
        with patch("subprocess.run",
                   side_effect=subprocess.TimeoutExpired(cmd="amux", timeout=10)):
            with patch("sys.stderr", stderr):
                cli._amux_rm("anyname")
        self.assertIn("warning", stderr.getvalue())

    def test_success_no_warning(self):
        """amux exits 0 → no output at all."""
        result = subprocess.CompletedProcess(
            args=["amux", "rm", "ok"],
            returncode=0,
            stdout="removed ok",
            stderr="",
        )
        stderr = io.StringIO()
        with patch("subprocess.run", return_value=result):
            with patch("sys.stderr", stderr):
                cli._amux_rm("ok")
        self.assertEqual(stderr.getvalue(), "")

    # -- Full cmd_rm integration: handle deleted in both warning cases ---------

    def test_handle_deleted_on_unknown_session(self):
        """Handle is deleted even when amux reports 'not found' (tolerated)."""
        amux_result = subprocess.CompletedProcess(
            args=["amux", "rm", "p-gone"],
            returncode=1,
            stdout="",
            stderr="error: session 'p-gone' not found",
        )
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-gone", "/ws/p", str(tpath),
                             state="idle", mtime_at_stop=m, background_tasks=[])
                self.assertTrue(lib.handle_path("p-gone").exists())
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch("subprocess.run", return_value=amux_result):
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["rm", "p-gone"])
                self.assertEqual(rc, 0)
                self.assertFalse(lib.handle_path("p-gone").exists())

    def test_handle_deleted_on_amux_failure(self):
        """Handle is deleted even when amux exits with unexpected non-zero."""
        amux_result = subprocess.CompletedProcess(
            args=["amux", "rm", "p-fail"],
            returncode=2,
            stdout="",
            stderr="error: socket permission denied",
        )
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                m = _write_transcript(tpath, [_assistant_text("done")])
                _seed_handle("p-fail", "/ws/p", str(tpath),
                             state="idle", mtime_at_stop=m, background_tasks=[])
                self.assertTrue(lib.handle_path("p-fail").exists())
                stderr = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch("subprocess.run", return_value=amux_result):
                        with patch("sys.stdout", io.StringIO()), \
                                patch("sys.stderr", stderr):
                            rc = cli.main(["rm", "p-fail"])
                self.assertEqual(rc, 0)
                self.assertFalse(lib.handle_path("p-fail").exists())
                # Warning must have been emitted.
                self.assertIn("warning", stderr.getvalue())


# ── stop (task 58, part B) ─────────────────────────────────────────────────────


def _iso_old(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class TestStop(unittest.TestCase):
    """``stop`` retires a session: the process ends, everything resumable stays."""

    def _idle_handle(self, tmp: Path, name="p-2"):
        tpath = tmp / "p" / "sid.jsonl"
        m = _write_transcript(tpath, [_assistant_text("done")])
        return _seed_handle(name, "/ws/p", str(tpath), state="idle",
                            mtime_at_stop=m, background_tasks=[])

    def test_stop_keeps_handle_registration_and_meta(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                self._idle_handle(tmp)
                (tmp / "sessions").mkdir(exist_ok=True)
                (tmp / "sessions" / "p-2.env").write_text('CC_NAME="p-2"\n')
                (tmp / "sessions" / "p-2.meta.json").write_text("{}\n")
                live = {"p-2"}
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", side_effect=lambda n: n in live), \
                        patch.object(cli, "_amux_stop", side_effect=lambda n: live.discard(n)):
                    with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
                        rc = cli.main(["stop", "p-2", "--by", "epic-driver"])
                self.assertEqual(rc, 0)
                self.assertTrue(lib.handle_path("p-2").exists())          # the handle stays
                self.assertTrue((tmp / "sessions" / "p-2.env").exists())   # so does the registration
                self.assertTrue((tmp / "sessions" / "p-2.meta.json").exists())
                events = lifecycle_events.read_events(lib.SPAWN_DIR, "p-2")
                self.assertEqual([e.get("event") for e in events[-1:]], ["stopped"])
                self.assertEqual(events[-1].get("by"), "epic-driver")

    def test_stop_json_output(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                self._idle_handle(tmp)
                live = {"p-2"}
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", side_effect=lambda n: n in live), \
                        patch.object(cli, "_amux_stop", side_effect=lambda n: live.discard(n)):
                    with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
                        rc = cli.main(["stop", "p-2", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(stdout.getvalue())
                self.assertEqual(data, {"name": "p-2", "state_at_stop": "idle", "stopped": True})

    def test_stop_refuses_running_without_force(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                bg = [{"type": "shell", "status": "running", "id": "t1", "command": "sleep 30"}]
                m = _write_transcript(tpath, [_assistant_text("working")])
                _seed_handle("p-2", "/ws/p", str(tpath), state="running",
                             mtime_at_stop=m, background_tasks=bg)
                stderr = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=True):
                    with patch.object(cli, "_amux_stop") as amux_stop:
                        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", stderr):
                            rc = cli.main(["stop", "p-2"])
                self.assertEqual(rc, 1)
                self.assertIn("running", stderr.getvalue())
                amux_stop.assert_not_called()
                self.assertTrue(lib.handle_path("p-2").exists())
                self.assertEqual(lifecycle_events.read_events(lib.SPAWN_DIR, "p-2"), [])

    def test_stop_force_stops_a_running_session(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                tpath = tmp / "p" / "sid.jsonl"
                bg = [{"type": "shell", "status": "running", "id": "t1", "command": "sleep 30"}]
                m = _write_transcript(tpath, [_assistant_text("working")])
                _seed_handle("p-2", "/ws/p", str(tpath), state="running",
                             mtime_at_stop=m, background_tasks=bg)
                live = {"p-2"}
                with patch.object(lib, "tmux_has_session", side_effect=lambda n: n in live), \
                        patch.object(cli, "_amux_stop", side_effect=lambda n: live.discard(n)):
                    with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                        rc = cli.main(["stop", "p-2", "--force", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(lib.handle_path("p-2").exists())
                self.assertEqual(lifecycle_events.read_events(lib.SPAWN_DIR, "p-2")[-1].get("event"),
                                 "stopped")

    def test_stop_writes_no_lifecycle_marker_for_a_codex_handle(self):
        """Review 58-2: the lifecycle log is a Claude artifact — a Codex stop must not
        create one where none exists."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                log = tmp / "codex" / "cx-1.jsonl"
                log.parent.mkdir(parents=True)
                # A failed turn: the derived state (terminated) passes the refusal gate,
                # so the stop really goes through the marker's write path.
                log.write_text('{"type":"thread.started","thread_id":"th-1"}\n'
                               '{"type":"turn.started"}\n'
                               '{"type":"turn.failed","error":{"message":"boom"}}\n')
                _seed_handle("cx-1", "/ws/cx", None, provider="codex", session_id=None,
                             activity_path=str(log),
                             result_path=str(tmp / "codex" / "cx-1.txt"), state="running")
                live = {"cx-1"}
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", side_effect=lambda n: n in live), \
                        patch.object(cli, "_amux_stop", side_effect=lambda n: live.discard(n)):
                    with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
                        rc = cli.main(["stop", "cx-1", "--json"])
                self.assertEqual(rc, 0)
                self.assertTrue(lib.handle_path("cx-1").exists())       # the handle still stays
                self.assertFalse((lib.SPAWN_DIR / "cx-1.lifecycle.jsonl").exists())

    def test_stop_on_a_terminated_session_is_a_no_op_success(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                self._idle_handle(tmp)
                stdout = io.StringIO()
                with patch.object(lib, "tmux_has_session", return_value=False):
                    with patch.object(cli, "_amux_stop") as amux_stop:
                        with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
                            rc = cli.main(["stop", "p-2", "--json"])
                self.assertEqual(rc, 0)
                amux_stop.assert_not_called()
                data = json.loads(stdout.getvalue())
                self.assertEqual((data["state_at_stop"], data["stopped"]), ("terminated", False))
                self.assertEqual(lifecycle_events.read_events(lib.SPAWN_DIR, "p-2"), [])

    def test_stop_falls_back_to_killing_the_pane(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                self._idle_handle(tmp)
                live = {"p-2"}

                def fake_kill(name):
                    live.discard(name)

                with patch.object(lib, "tmux_has_session", side_effect=lambda n: n in live), \
                        patch.object(cli, "_amux_stop"), \
                        patch.object(lib, "tmux_kill_session", side_effect=fake_kill) as kill:
                    with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                        rc = cli.main(["stop", "p-2"])
                self.assertEqual(rc, 0)
                kill.assert_called_once_with("p-2")
                self.assertTrue(lib.handle_path("p-2").exists())

    def test_stop_unknown_handle_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with _redirect_amux_home(tmp):
                lib.ensure_dirs()
                stderr = io.StringIO()
                with patch("sys.stdout", io.StringIO()), patch("sys.stderr", stderr):
                    rc = cli.main(["stop", "ghost"])
                self.assertEqual(rc, 1)
                self.assertIn("ghost", stderr.getvalue())


# ── gc (task 58, part C) ───────────────────────────────────────────────────────


class TestGc(unittest.TestCase):
    """``gc`` prunes the three stores; never a live session, never a driver's."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._redirect = _redirect_amux_home(self.tmp)
        self._redirect.start()
        lib.ensure_dirs()
        (self.tmp / "sessions").mkdir(exist_ok=True)
        # an isolated epic-driver state root: no run is enabled unless a test writes one
        self._env = patch.dict(os.environ, {cli.EPIC_DRIVER_STATE_ROOT_ENV: str(self.tmp / "ed-state")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._redirect.stop()
        self._tmp.cleanup()

    # -- staging helpers -------------------------------------------------------

    def stage_handle(self, name, *, days_old=20.0, transcript_days=None, last_event_days=None,
                     run_id="rid"):
        tpath = self.tmp / "t" / f"{name}.jsonl"
        m = _write_transcript(tpath, [_assistant_text("x")])
        os.utime(tpath, (tpath.stat().st_mtime - (transcript_days if transcript_days is not None
                                                  else days_old) * 86400,) * 2)
        h = _seed_handle(name, "/ws/x", str(tpath), state="idle", run_id=run_id)
        if last_event_days is not None:
            lifecycle_events.append_event(
                lib.SPAWN_DIR, name, event="stop", state="idle",
                session_id=h["session_id"],
                last_message=None)
            # rewrite the event's ts: append_event stamps now, the test wants an age
            path = lib.SPAWN_DIR / f"{name}.lifecycle.jsonl"
            lines = path.read_text().splitlines()
            record = json.loads(lines[-1])
            record["ts"] = _iso_old(last_event_days)
            lines[-1] = json.dumps(record)
            path.write_text("\n".join(lines) + "\n")
        hp = lib.handle_path(name)
        os.utime(hp, (hp.stat().st_mtime - days_old * 86400,) * 2)
        return h

    def stage_registration(self, name, *, days_old=20.0, meta=True):
        env = self.tmp / "sessions" / f"{name}.env"
        env.write_text(f'CC_NAME="{name}"\nCC_DIR="/ws/{name}"\n')
        os.utime(env, (env.stat().st_mtime - days_old * 86400,) * 2)
        if meta:
            mp = self.tmp / "sessions" / f"{name}.meta.json"
            mp.write_text("{}\n")
            os.utime(mp, (mp.stat().st_mtime - days_old * 86400,) * 2)

    def stage_driver_run(self, live=(), any_record=()):
        """An enabled epic-driver run whose state.json lists these session names."""
        root = self.tmp / "ed-state"
        (root / "epic-t").mkdir(parents=True, exist_ok=True)
        sessions = {}
        for name in set(live) | set(any_record):
            sessions[f"s:{name}"] = {"name": name, "gen": 1,
                                     "status": "live" if name in live else "dead"}
        (root / "active.json").write_text(json.dumps(
            {"run_id": "epic-t", "ledger": "/x", "state_dir": str(root / "epic-t")}))
        (root / "epic-t" / "state.json").write_text(json.dumps({"sessions": sessions}))

    def run_gc(self, *args, live_tmux=(), attached=None):
        live = set(live_tmux)
        attached_map = dict(attached or {})

        def fake_attached(name):
            return attached_map.get(name, 0)

        with patch.object(lib, "tmux_has_session", side_effect=lambda n: n in live), \
                patch.object(cli, "_tmux_attached", side_effect=fake_attached), \
                patch.object(cli, "_amux_rm") as amux_rm:
            stdout = io.StringIO()
            with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
                rc = cli.main(["gc", "--json", *args])
        return rc, json.loads(stdout.getvalue()), amux_rm

    # -- the three stores ------------------------------------------------------

    def test_removes_only_stopped_handles_past_the_cutoff(self):
        self.stage_handle("old-dead", days_old=20)
        self.stage_handle("recent-dead", days_old=2)
        self.stage_handle("old-live", days_old=20)
        rc, data, _ = self.run_gc(live_tmux=("old-live",))
        self.assertEqual(rc, 0)
        self.assertEqual(data["removed"], ["old-dead"])
        self.assertFalse(lib.handle_path("old-dead").exists())
        self.assertTrue(lib.handle_path("recent-dead").exists())
        self.assertTrue(lib.handle_path("old-live").exists())

    def test_handle_activity_is_the_newest_of_the_three_clocks(self):
        # an old file mtime but a RECENT lifecycle event and transcript: still active
        self.stage_handle("recent-event", days_old=20, last_event_days=0.1)
        self.stage_handle("recent-transcript", days_old=20, transcript_days=0.1)
        rc, data, _ = self.run_gc()
        self.assertEqual(rc, 0)
        self.assertEqual(data["removed"], [])

    def test_deletes_orphan_logs_past_the_cutoff(self):
        log = lib.SPAWN_DIR / "gone.lifecycle.jsonl"
        log.write_text(json.dumps({"seq": 1, "ts": _iso_old(30), "event": "stop",
                                   "state": "idle", "session_id": None}) + "\n")
        os.utime(log, (log.stat().st_mtime - 30 * 86400,) * 2)
        fresh = lib.SPAWN_DIR / "fresh.lifecycle.jsonl"
        fresh.write_text(json.dumps({"seq": 1, "ts": _iso_old(1), "event": "stop",
                                     "state": "idle", "session_id": None}) + "\n")
        # a log WITH a handle is not an orphan, however old
        self.stage_handle("tracked", days_old=30, last_event_days=30)
        rc, data, _ = self.run_gc()
        self.assertEqual(rc, 0)
        self.assertEqual(data["orphans"], ["gone"])
        self.assertFalse(log.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue((lib.SPAWN_DIR / "tracked.lifecycle.jsonl").exists())

    def test_registrations_only_with_the_flag(self):
        self.stage_registration("plain-old", days_old=20)
        rc, data, amux_rm = self.run_gc()
        self.assertEqual(rc, 0)
        self.assertEqual(data["registrations"], [])          # the key is always there
        self.assertTrue((self.tmp / "sessions" / "plain-old.env").exists())
        amux_rm.assert_not_called()
        rc, data, amux_rm = self.run_gc("--registrations")
        self.assertEqual(data["registrations"], ["plain-old"])
        amux_rm.assert_called_with("plain-old")

    def test_a_registration_with_a_live_tmux_session_is_never_pruned(self):
        self.stage_registration("plain-live", days_old=20)
        rc, data, amux_rm = self.run_gc("--registrations", live_tmux=("plain-live",))
        self.assertEqual(data["registrations"], [])
        amux_rm.assert_not_called()

    def test_a_handle_a_live_driver_run_lists_is_never_removed(self):
        self.stage_handle("drv-live", days_old=20)
        self.stage_handle("drv-dead", days_old=20)
        self.stage_registration("plain-drv", days_old=20)
        self.stage_driver_run(live=("drv-live", "plain-drv"),
                              any_record=("drv-live", "drv-dead"))
        rc, data, amux_rm = self.run_gc("--registrations")
        self.assertEqual(data["removed"], ["drv-dead"])      # dead-listed: fair game
        self.assertEqual(data["registrations"], [])          # live-listed: protected
        self.assertTrue(lib.handle_path("drv-live").exists())

    def test_dry_run_changes_nothing(self):
        self.stage_handle("old-dead", days_old=20)
        self.stage_registration("plain-old", days_old=20)
        log = lib.SPAWN_DIR / "gone.lifecycle.jsonl"
        log.write_text(json.dumps({"seq": 1, "ts": _iso_old(30), "event": "stop",
                                   "state": "idle", "session_id": None}) + "\n")
        os.utime(log, (log.stat().st_mtime - 30 * 86400,) * 2)
        rc, data, amux_rm = self.run_gc("--dry-run", "--registrations")
        self.assertEqual(rc, 0)
        self.assertEqual(data["removed"], ["old-dead"])
        self.assertEqual(data["registrations"], ["plain-old"])
        self.assertEqual(data["orphans"], ["gone"])
        self.assertTrue(data["dry_run"])
        self.assertTrue(lib.handle_path("old-dead").exists())
        self.assertTrue((self.tmp / "sessions" / "plain-old.env").exists())
        self.assertTrue((lib.SPAWN_DIR / "gone.lifecycle.jsonl").exists())
        amux_rm.assert_not_called()

    def test_the_idle_report_names_detached_idle_sessions(self):
        self.stage_handle("sleeper", days_old=2)
        self.stage_handle("attached-one", days_old=2)
        self.stage_handle("busy-recent", days_old=0.1)
        self.stage_registration("plain-idle", days_old=3)
        self.stage_driver_run(any_record=("sleeper",))
        rc, data, _ = self.run_gc(live_tmux=("sleeper", "attached-one", "busy-recent", "plain-idle"),
                                  attached={"attached-one": 1})
        self.assertEqual(rc, 0)
        names = {e["name"]: e for e in data["idle"]}
        self.assertEqual(set(names), {"sleeper", "plain-idle"})
        self.assertEqual(names["sleeper"]["driver_owned"], True)
        self.assertEqual(names["plain-idle"]["driver_owned"], False)
        self.assertEqual(names["plain-idle"]["workspace"], "/ws/plain-idle")
        self.assertGreater(names["sleeper"]["idle_s"], 24 * 3600)

    def test_nothing_to_do_exits_0(self):
        rc, data, amux_rm = self.run_gc()
        self.assertEqual(rc, 0)
        self.assertEqual(data, {"removed": [], "orphans": [], "registrations": [],
                                "idle": [], "dry_run": False})
        amux_rm.assert_not_called()

    def test_a_bad_duration_is_a_usage_error(self):
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            rc = cli.main(["gc", "--older-than", "bogus"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
