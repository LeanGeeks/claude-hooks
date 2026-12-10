#!/usr/bin/env python3
"""Tests for timers_hook.py (task 59).

The hook mirrors CronCreate jobs and the /loop ScheduleWakeup into
~/.claude/timers/<key>.json for the status line to read. These tests feed the
F2 payload shapes verbatim (captured on Claude Code 2.1.340/341, see
tasks/59_timers_in_statusline.md §Facts) plus the O1–O3 follow-up payloads,
drive the hook as the installer wires it (bare ``python3 <script>``, JSON on
stdin), and inspect the mirror files directly.

Run alone:
    python3 tests/run_all_tests.py --module unit_timers_hook
"""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / ".claude" / "hooks" / "timers_hook.py"

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "99999999-8888-7777-6666-555555555555"

# F2 payloads, verbatim shapes (task 59 §Facts).
CREATE_ONESHOT = {
    "hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/tmp/proj",
    "tool_name": "CronCreate",
    "tool_input": {"cron": "7 23 31 12 *",
                   "prompt": "Dec 31 release check\nsecond line ignored",
                   "recurring": False},
    "tool_response": {"id": "49ed29a6", "humanSchedule": "7 23 31 12 *",
                      "recurring": False, "durable": False,
                      "nextFireAt": 1798744020000},
}
CREATE_RECURRING = {
    "hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/tmp/proj",
    "tool_name": "CronCreate",
    "tool_input": {"cron": "7 3 * * 1", "prompt": "Weekly report", "recurring": True,
                   "durable": True},
    "tool_response": {"id": "370da734", "humanSchedule": "Every Monday at 3:07 AM",
                      "recurring": True, "durable": False, "nextFireAt": 1797205020000,
                      "maxAgeMs": 2592000000},
}
# O2 live capture: recurring job without humanSchedule, float nextFireAt.
CREATE_FLOAT = {
    "hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/tmp/proj",
    "tool_name": "CronCreate",
    "tool_input": {"cron": "*/2 * * * *", "recurring": True,
                   "prompt": "O2-PROBE: am I still alive"},
    "tool_response": {"id": "0950fb4d", "recurring": True, "durable": False,
                      "nextFireAt": 1796934962183.5159, "maxAgeMs": 2592000000},
}
# Older builds: recurring without nextFireAt / maxAgeMs at all.
CREATE_RECURRING_NO_TIMES = {
    "hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/tmp/proj",
    "tool_name": "CronCreate",
    "tool_input": {"cron": "*/5 * * * *", "prompt": "Old build job", "recurring": True},
    "tool_response": {"id": "oldbui1d", "recurring": True, "durable": False},
}
DELETE_JOB = {
    "hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/tmp/proj",
    "tool_name": "CronDelete",
    "tool_input": {"id": "49ed29a6"},
    "tool_response": {"id": "49ed29a6"},
}
WAKEUP_SET = {
    "hook_event_name": "PostToolUse", "session_id": SID, "cwd": "/tmp/proj",
    "tool_name": "ScheduleWakeup",
    "tool_input": {"delaySeconds": 180, "reason": "O2B-WAKE", "prompt": "O2B-WAKE-PROMPT"},
    "tool_response": {"scheduledFor": 1796936280000, "clampedDelaySeconds": 180,
                      "wasClamped": False},
}
# O2b: the pending wakeup is itself a session-only cron job that CronList
# exposes (same id the firing record carries, fire time as a daily cron).
WAKEUP_OWN_JOB = {"id": "2f23d691", "cron": "58 0 * * *",
                  "humanSchedule": "Every day at 12:58 AM",
                  "prompt": "O2B-WAKE-PROMPT", "durable": False,
                  "nextFireAt": 1796936280000}
ONESHOT_SURVIVED_CLEAR = {"id": "852c5a9e", "cron": "56 0 11 12 *",
                          "humanSchedule": "Dec 11 at 12:56 AM",
                          "prompt": "O2B-ONESHOT: survived /clear",
                          "durable": False, "nextFireAt": 1796936160000}


def cron_list_payload(jobs, session_id=SID):
    return {"hook_event_name": "PostToolUse", "session_id": session_id,
            "cwd": "/tmp/proj", "tool_name": "CronList", "tool_input": {},
            "tool_response": {"jobs": jobs}}


def session_start(source, session_id=SID, cwd="/tmp/proj"):
    return {"hook_event_name": "SessionStart", "session_id": session_id,
            "cwd": cwd, "source": source}


def session_end(reason, session_id=SID, cwd="/tmp/proj"):
    return {"hook_event_name": "SessionEnd", "session_id": session_id,
            "cwd": cwd, "reason": reason}


class TimersHookBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="timers-hook-test-"))
        self.state = self.tmp / "state"
        self.env = {**os.environ,
                    "CLAUDE_TIMERS_STATE_DIR": str(self.state),
                    "HOME": str(self.tmp)}
        self.env.pop("CLAUDE_HOOK_DEBUG", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ------------------------------------------------------------
    def fire(self, payload=None, stdin=None, env=None):
        run_env = dict(self.env)
        if env:
            run_env.update(env)
        data = stdin if stdin is not None else json.dumps(payload or {})
        return subprocess.run([sys.executable, str(HOOK)], input=data, env=run_env,
                              capture_output=True, text=True, timeout=30)

    def fire_ok(self, payload=None, **kw):
        r = self.fire(payload, **kw)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        return r

    def key(self, session_id=SID):
        return hashlib.sha256(session_id.encode()).hexdigest()[:16]

    def path(self, session_id=SID):
        return self.state / f"{self.key(session_id)}.json"

    def pending_path(self, cwd="/tmp/proj"):
        return self.state / f"pending-clear-{hashlib.sha256(cwd.encode()).hexdigest()[:16]}.json"

    def mirror(self, session_id=SID):
        with open(self.path(session_id)) as f:
            return json.load(f)

    def write_mirror(self, data, session_id=SID):
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.path(session_id), "w") as f:
            json.dump(data, f)

    def job(self, mirror, job_id):
        return next(c for c in mirror["crons"] if c["id"] == job_id)


class TestCronCreate(TimersHookBase):
    def test_one_shot_is_mirrored_with_verbatim_fields(self):
        self.fire_ok(CREATE_ONESHOT)
        m = self.mirror()
        self.assertEqual(m["v"], 1)
        self.assertEqual(m["session_id"], SID)
        job = self.job(m, "49ed29a6")
        self.assertEqual(job["cron"], "7 23 31 12 *")
        self.assertEqual(job["human"], "7 23 31 12 *")
        self.assertFalse(job["recurring"])
        self.assertFalse(job["durable"])
        self.assertEqual(job["next_fire_at"], 1798744020.0)
        self.assertIsNone(job["expires_at"])           # one-shot: no expiry
        self.assertEqual(job["label"], "Dec 31 release check")
        self.assertAlmostEqual(job["created_at"], time.time(), delta=5)

    def test_recurring_expiry_comes_from_max_age_ms(self):
        self.fire_ok(CREATE_RECURRING)
        job = self.job(self.mirror(), "370da734")
        self.assertTrue(job["recurring"])
        self.assertEqual(job["next_fire_at"], 1797205020.0)
        self.assertAlmostEqual(job["expires_at"],
                               job["created_at"] + 2592000000 / 1000, delta=0.001)

    def test_float_next_fire_at_is_accepted(self):
        self.fire_ok(CREATE_FLOAT)
        job = self.job(self.mirror(), "0950fb4d")
        self.assertAlmostEqual(job["next_fire_at"], 1796934962183.5159 / 1000, places=6)

    def test_recurring_without_times_gets_seven_day_expiry(self):
        # Older builds sent neither nextFireAt nor maxAgeMs (F2).
        self.fire_ok(CREATE_RECURRING_NO_TIMES)
        job = self.job(self.mirror(), "oldbui1d")
        self.assertIsNone(job["next_fire_at"])
        self.assertAlmostEqual(job["expires_at"], job["created_at"] + 7 * 86400, delta=0.001)

    def test_label_is_the_first_prompt_line_capped_at_60(self):
        payload = json.loads(json.dumps(CREATE_ONESHOT))
        payload["tool_input"]["prompt"] = "x" * 100 + "\nsecond line"
        self.fire_ok(payload)
        self.assertEqual(self.job(self.mirror(), "49ed29a6")["label"], "x" * 60)

    def test_recreate_with_same_id_replaces_and_resets_created_at(self):
        self.fire_ok(CREATE_ONESHOT)
        first = self.job(self.mirror(), "49ed29a6")
        time.sleep(0.02)
        payload = json.loads(json.dumps(CREATE_ONESHOT))
        payload["tool_input"]["prompt"] = "changed label"
        payload["tool_response"]["nextFireAt"] = 1798744030000
        self.fire_ok(payload)
        m = self.mirror()
        self.assertEqual(len(m["crons"]), 1)
        second = self.job(m, "49ed29a6")
        self.assertEqual(second["label"], "changed label")
        self.assertEqual(second["next_fire_at"], 1798744030.0)
        self.assertGreaterEqual(second["created_at"], first["created_at"])


class TestCronDelete(TimersHookBase):
    def test_delete_removes_the_job(self):
        self.fire_ok(CREATE_ONESHOT)
        self.fire_ok(CREATE_RECURRING)
        self.fire_ok(DELETE_JOB)
        m = self.mirror()
        self.assertEqual([c["id"] for c in m["crons"]], ["370da734"])

    def test_delete_of_unknown_id_is_a_noop(self):
        self.fire_ok(CREATE_ONESHOT)
        self.fire_ok({"hook_event_name": "PostToolUse", "session_id": SID,
                      "cwd": "/tmp/proj", "tool_name": "CronDelete",
                      "tool_input": {"id": "nobody"}, "tool_response": {"id": "nobody"}})
        self.assertEqual([c["id"] for c in self.mirror()["crons"]], ["49ed29a6"])

    def test_deleting_the_last_cron_removes_the_mirror_file(self):
        # Nothing left to mirror: the file goes instead of becoming empty.
        self.fire_ok(CREATE_ONESHOT)
        self.assertTrue(self.path().exists())
        self.fire_ok(DELETE_JOB)
        self.assertFalse(self.path().exists())


class TestCronListReconcile(TimersHookBase):
    def test_reconcile_drops_vanished_jobs_and_keeps_created_at(self):
        self.fire_ok(CREATE_ONESHOT)
        self.fire_ok(CREATE_RECURRING)
        before = self.mirror()
        # Only the recurring job is still there, with a refreshed nextFireAt.
        self.fire_ok(cron_list_payload([
            {"id": "370da734", "cron": "7 3 * * 1",
             "humanSchedule": "Every Monday at 3:07 AM", "prompt": "Weekly report",
             "durable": False, "nextFireAt": 1797208600000, "recurring": True},
        ]))
        m = self.mirror()
        self.assertEqual([c["id"] for c in m["crons"]], ["370da734"])
        kept = self.job(m, "370da734")
        self.assertEqual(kept["next_fire_at"], 1797208600.0)      # refreshed
        self.assertEqual(kept["created_at"],
                         self.job(before, "370da734")["created_at"])   # kept
        self.assertEqual(kept["expires_at"],
                         self.job(before, "370da734")["expires_at"])   # kept

    def test_reconcile_adds_missing_jobs(self):
        self.fire_ok(cron_list_payload([ONESHOT_SURVIVED_CLEAR]))
        job = self.job(self.mirror(), "852c5a9e")
        self.assertFalse(job["recurring"])             # missing recurring == one-shot
        self.assertIsNone(job["expires_at"])
        self.assertAlmostEqual(job["created_at"], time.time(), delta=5)
        self.assertEqual(job["label"], "O2B-ONESHOT: survived /clear")

    def test_reconcile_new_recurring_job_gets_seven_day_expiry(self):
        self.fire_ok(cron_list_payload([
            {"id": "newrec1", "cron": "*/5 * * * *", "humanSchedule": "Every 5 minutes",
             "prompt": "p", "durable": False, "nextFireAt": 1796935000000,
             "recurring": True},
        ]))
        job = self.job(self.mirror(), "newrec1")
        self.assertAlmostEqual(job["expires_at"], job["created_at"] + 7 * 86400, delta=0.001)

    def test_reconcile_does_not_add_the_wakeups_own_job(self):
        # A /loop wakeup is itself a session-only cron (O2b): same nextFireAt
        # as the wakeup's scheduledFor. Reconcile must not count it twice.
        self.fire_ok(WAKEUP_SET)                       # scheduledFor 1796936280000
        self.fire_ok(cron_list_payload([WAKEUP_OWN_JOB]))
        m = self.mirror()
        self.assertEqual([c["id"] for c in m["crons"]], [])
        self.assertEqual(m["wakeup"]["fire_at"], 1796936280.0)    # still covered once

    def test_reconcile_keeps_a_user_job_created_for_the_same_minute(self):
        # A user one-shot for the same minute as the wakeup is already in
        # crons by id from its CronCreate, so it survives the guard.
        self.fire_ok(WAKEUP_SET)
        same_minute_create = json.loads(json.dumps(CREATE_ONESHOT))
        same_minute_create["tool_input"] = {"cron": "58 0 * * *", "prompt": "same minute",
                                            "recurring": False}
        same_minute_create["tool_response"] = {"id": "852c5a9e", "recurring": False,
                                               "durable": False, "nextFireAt": 1796936280000}
        self.fire_ok(same_minute_create)
        same_minute = dict(ONESHOT_SURVIVED_CLEAR, nextFireAt=1796936280000)
        self.fire_ok(cron_list_payload([WAKEUP_OWN_JOB, same_minute]))
        self.assertEqual([c["id"] for c in self.mirror()["crons"]], ["852c5a9e"])

    def test_reconcile_with_no_pending_wakeup_adds_every_job(self):
        self.fire_ok(cron_list_payload([WAKEUP_OWN_JOB]))
        self.assertEqual([c["id"] for c in self.mirror()["crons"]], ["2f23d691"])

    def test_a_failed_cron_list_does_not_wipe_crons(self):
        # A failed CronList comes back as a plain error string, not a dict:
        # reconcile has nothing to reconcile against and must not write.
        self.fire_ok(CREATE_ONESHOT)
        before = self.path().read_text()
        failed = {"hook_event_name": "PostToolUse", "session_id": SID,
                  "cwd": "/tmp/proj", "tool_name": "CronList", "tool_input": {},
                  "tool_response": "CronList failed: session store unavailable"}
        self.fire_ok(failed)
        self.assertEqual(self.path().read_text(), before,
                         "a failed CronList must leave the mirror byte-identical")

    def test_a_cron_list_without_jobs_does_not_wipe_crons(self):
        # A dict response without a jobs list is not a reconcile either.
        self.fire_ok(CREATE_ONESHOT)
        before = self.path().read_text()
        self.fire_ok({"hook_event_name": "PostToolUse", "session_id": SID,
                      "cwd": "/tmp/proj", "tool_name": "CronList", "tool_input": {},
                      "tool_response": {"error": "no jobs field"}})
        self.assertEqual(self.path().read_text(), before)

    def test_an_empty_job_list_with_no_mirror_creates_nothing(self):
        # An empty mirror carries no information: no file may be created.
        self.fire_ok(cron_list_payload([]))
        self.assertEqual((self.path().exists(), list(self.state.glob("*.json"))),
                         (False, []))


class TestScheduleWakeup(TimersHookBase):
    def test_wakeup_uses_scheduled_for_not_now_plus_delay(self):
        # scheduledFor is rounded up to the minute even when wasClamped is
        # false (O1 anomaly) — the mirror must carry exactly that value.
        self.fire_ok(WAKEUP_SET)
        w = self.mirror()["wakeup"]
        self.assertEqual(w["fire_at"], 1796936280.0)
        self.assertEqual(w["label"], "O2B-WAKE")
        self.assertAlmostEqual(w["set_at"], time.time(), delta=5)

    def test_second_wakeup_replaces_the_first(self):
        # O1: only the second wakeup ever fires; the mirror keeps one object.
        self.fire_ok(WAKEUP_SET)
        second = json.loads(json.dumps(WAKEUP_SET))
        second["tool_input"] = {"delaySeconds": 60, "reason": "O1-A", "prompt": "x"}
        second["tool_response"] = {"scheduledFor": 1796935260000,
                                   "clampedDelaySeconds": 60, "wasClamped": False}
        self.fire_ok(second)
        w = self.mirror()["wakeup"]
        self.assertEqual(w["fire_at"], 1796935260.0)
        self.assertEqual(w["label"], "O1-A")

    def test_stop_true_clears_the_wakeup(self):
        # With a cron still pending the mirror survives, minus the wakeup.
        self.fire_ok(CREATE_ONESHOT)
        self.fire_ok(WAKEUP_SET)
        stopped = json.loads(json.dumps(WAKEUP_SET))
        stopped["tool_input"] = {"stop": True}
        self.fire_ok(stopped)
        m = self.mirror()
        self.assertIsNone(m["wakeup"])
        self.assertEqual([c["id"] for c in m["crons"]], ["49ed29a6"])

    def test_stop_on_a_wakeup_only_mirror_removes_the_file(self):
        # The wakeup was the only pending timer: nothing is left to mirror.
        self.fire_ok(WAKEUP_SET)
        self.assertTrue(self.path().exists())
        stopped = json.loads(json.dumps(WAKEUP_SET))
        stopped["tool_input"] = {"stop": True}
        self.fire_ok(stopped)
        self.assertFalse(self.path().exists())

    def test_wakeup_label_is_first_line_of_reason(self):
        payload = json.loads(json.dumps(WAKEUP_SET))
        payload["tool_input"]["reason"] = "y" * 80 + "\nmore"
        self.fire_ok(payload)
        self.assertEqual(self.mirror()["wakeup"]["label"], "y" * 60)


class TestSessionLifecycle(TimersHookBase):
    def seeded_mirror(self):
        return {"v": 1, "session_id": SID, "updated_at": time.time(),
                "crons": [
                    {"id": "nondurab", "cron": "*/2 * * * *", "human": "h",
                     "recurring": True, "durable": False, "next_fire_at": time.time() + 60,
                     "created_at": time.time(), "expires_at": None, "label": "session only"},
                    {"id": "durable1", "cron": "0 0 * * *", "human": "h",
                     "recurring": True, "durable": True, "next_fire_at": time.time() + 60,
                     "created_at": time.time(), "expires_at": None, "label": "durable"},
                ],
                "wakeup": {"fire_at": time.time() + 120, "set_at": time.time(),
                           "label": "w"}}

    def test_startup_drops_session_only_timers(self):
        self.write_mirror(self.seeded_mirror())
        self.fire_ok(session_start("startup"))
        m = self.mirror()
        self.assertEqual([c["id"] for c in m["crons"]], ["durable1"])
        self.assertIsNone(m["wakeup"])

    def test_resume_drops_session_only_timers(self):
        self.write_mirror(self.seeded_mirror())
        self.fire_ok(session_start("resume"))
        self.assertEqual([c["id"] for c in self.mirror()["crons"]], ["durable1"])

    def test_compact_keeps_everything(self):
        self.write_mirror(self.seeded_mirror())
        self.fire_ok(session_start("compact"))
        m = self.mirror()
        self.assertEqual([c["id"] for c in m["crons"]], ["nondurab", "durable1"])
        self.assertEqual(m["wakeup"]["label"], "w")

    def test_session_end_deletes_the_mirror(self):
        for reason in ("prompt_input_exit", "other"):   # values seen live (§Facts F8)
            with self.subTest(reason=reason):
                self.write_mirror(self.seeded_mirror())
                self.fire_ok(session_end(reason))
                self.assertFalse(self.path().exists())

    def test_session_end_clear_renames_to_pending_clear(self):
        self.write_mirror(self.seeded_mirror())
        self.fire_ok(session_end("clear"))
        self.assertFalse(self.path().exists())
        pending = self.pending_path("/tmp/proj")
        self.assertTrue(pending.exists(), pending)
        with open(pending) as f:
            data = json.load(f)
        self.assertEqual([c["id"] for c in data["crons"]], ["nondurab", "durable1"])
        self.assertEqual(data["wakeup"]["label"], "w")
        self.assertIn("pending_clear_at", data)
        self.assertAlmostEqual(data["pending_clear_at"], time.time(), delta=5)

    def test_session_end_clear_without_a_mirror_creates_nothing(self):
        self.fire_ok(session_end("clear"))
        self.assertEqual(list(self.state.glob("*.json")), [])   # .lock may exist


class TestClearAdopt(TimersHookBase):
    def clear_cycle(self, old_sid=SID, new_sid=SID2, cwd="/tmp/proj", reason="clear",
                    source="clear"):
        self.fire_ok({"hook_event_name": "PostToolUse", "session_id": old_sid,
                      "cwd": cwd, "tool_name": "CronCreate",
                      "tool_input": {"cron": "56 0 11 12 *",
                                     "prompt": "O2B-ONESHOT: survived /clear",
                                     "recurring": False},
                      "tool_response": {"id": "852c5a9e", "recurring": False,
                                        "durable": False, "nextFireAt": 1796936160000}})
        self.fire_ok({"hook_event_name": "PostToolUse", "session_id": old_sid,
                      "cwd": cwd, "tool_name": "ScheduleWakeup",
                      "tool_input": {"delaySeconds": 180, "reason": "O2B-WAKE",
                                     "prompt": "O2B-WAKE-PROMPT"},
                      "tool_response": {"scheduledFor": 1796936280000,
                                        "clampedDelaySeconds": 180, "wasClamped": False}})
        self.fire_ok(session_end(reason, session_id=old_sid, cwd=cwd))
        self.fire_ok(session_start(source, session_id=new_sid, cwd=cwd))

    def test_clear_adopts_crons_and_wakeup_under_the_new_id(self):
        # O2/O2b: /clear keeps jobs AND the pending wakeup alive, under a new
        # session id, 130-250 ms later.
        self.clear_cycle()
        m = self.mirror(SID2)
        self.assertEqual(m["session_id"], SID2)
        self.assertEqual([c["id"] for c in m["crons"]], ["852c5a9e"])
        self.assertEqual(m["wakeup"]["fire_at"], 1796936280.0)
        self.assertEqual(m["wakeup"]["label"], "O2B-WAKE")
        self.assertNotIn("pending_clear_at", m)
        self.assertFalse(self.pending_path().exists())
        self.assertFalse(self.path(SID).exists())

    def test_adoption_is_refused_after_the_30s_window(self):
        # Park a mirror via SessionEnd clear, age it past the window, then
        # start the new session: too old to adopt.
        self.fire_ok(CREATE_ONESHOT)
        self.fire_ok(session_end("clear"))
        pending = self.pending_path()
        with open(pending) as f:
            data = json.load(f)
        data["pending_clear_at"] = time.time() - 31
        with open(pending, "w") as f:
            json.dump(data, f)
        self.fire_ok(session_start("clear", session_id=SID2))
        self.assertFalse(self.path(SID2).exists())
        self.assertTrue(pending.exists())             # untouched, not adopted

    def test_a_fresh_pending_clear_wins_over_a_second_clear_same_cwd(self):
        # Known weak spot: two sessions in one cwd clearing close together.
        # The first park wins (missing data beats wrong data); the second
        # mirror is dropped rather than overwriting the parked one.
        self.fire_ok(CREATE_ONESHOT)                  # SID parks its mirror
        self.fire_ok(session_end("clear", session_id=SID, cwd="/tmp/proj"))
        parked_before = self.pending_path().read_text()
        self.write_mirror({"v": 1, "session_id": SID2, "updated_at": time.time(),
                           "crons": [], "wakeup": None})
        self.fire_ok(session_end("clear", session_id=SID2, cwd="/tmp/proj"))
        self.assertEqual(self.pending_path().read_text(), parked_before)
        self.assertFalse(self.path(SID2).exists())

    def test_adoption_is_refused_for_another_cwd(self):
        # Mirror parked for /tmp/proj; the new session runs in /elsewhere.
        self.fire_ok({"hook_event_name": "PostToolUse", "session_id": SID,
                      "cwd": "/tmp/proj", "tool_name": "CronCreate",
                      "tool_input": {"cron": "56 0 11 12 *", "prompt": "p",
                                     "recurring": False},
                      "tool_response": {"id": "852c5a9e", "recurring": False,
                                        "durable": False, "nextFireAt": 1796936160000}})
        self.fire_ok(session_end("clear", cwd="/tmp/proj"))
        self.fire_ok(session_start("clear", session_id=SID2, cwd="/elsewhere"))
        self.assertFalse(self.path(SID2).exists())
        self.assertTrue(self.pending_path("/tmp/proj").exists())


class TestSweep(TimersHookBase):
    def test_thirty_day_old_files_are_swept_but_not_fresh_ones_or_the_lock(self):
        self.state.mkdir(parents=True, exist_ok=True)
        old = time.time() - 31 * 86400
        stale = self.state / "deadbeef0000ffff.json"
        stale.write_text("{}")
        os.utime(stale, (old, old))
        stale_pending = self.pending_path()
        stale_pending.write_text("{}")
        os.utime(stale_pending, (old, old))
        fresh = self.state / "aaaabbbbccccdddd.json"
        fresh.write_text("{}")
        lock = self.state / ".lock"
        lock.write_text("")
        os.utime(lock, (old, old))
        lock_before = lock.stat()
        self.fire_ok(session_start("startup", session_id="nobody"))
        self.assertFalse(stale.exists())
        self.assertFalse(stale_pending.exists())
        self.assertTrue(fresh.exists())
        # The sweep must not delete .lock — and because the hook re-creates
        # .lock on its next run, existence alone proves nothing: the same file
        # (same inode, untouched mtime) must have survived the run.
        lock_after = lock.stat()
        self.assertEqual((lock_after.st_ino, lock_after.st_mtime_ns),
                         (lock_before.st_ino, lock_before.st_mtime_ns),
                         "the sweep must leave .lock itself untouched")

    def test_sweep_survives_an_unwritable_directory(self):
        self.state.mkdir(parents=True, exist_ok=True)
        victim = self.state / "deadbeef0000ffff.json"
        victim.write_text("{}")
        os.utime(victim, (time.time() - 40 * 86400,) * 2)
        self.state.chmod(0o555)                      # unlink now fails
        try:
            r = self.fire(session_start("startup", session_id="nobody"))
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        finally:
            self.state.chmod(0o755)


class TestLock(TimersHookBase):
    def test_a_held_lock_is_skipped_within_the_bound_not_blocked(self):
        # A stuck .lock holder must not block the hook: it gives up within
        # the bounded retry, exits 0 with no stdout, writes nothing, and
        # (with CLAUDE_HOOK_DEBUG=1) notes the skip in the debug log.
        self.state.mkdir(parents=True, exist_ok=True)
        self.write_mirror({"v": 1, "session_id": SID, "updated_at": time.time(),
                           "crons": [], "wakeup": None})
        before = self.path().read_text()
        fd = os.open(self.state / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)               # held by this process
        try:
            start = time.monotonic()
            r = self.fire(CREATE_ONESHOT, env={"CLAUDE_HOOK_DEBUG": "1"})
            elapsed = time.monotonic() - start
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual(self.path().read_text(), before,
                         "no write may happen while the lock is held elsewhere")
        # LOCK_WAIT_SECONDS is 2 s; the subprocess adds interpreter start-up.
        self.assertLess(elapsed, 8.0,
                        f"hook must give up on a held lock, not block ({elapsed:.1f}s)")
        log = self.tmp / ".claude" / "timers_hook_debug.log"
        self.assertTrue(log.exists(), "the skip must be noted in the debug log")
        self.assertIn("lock busy", log.read_text())


class TestRobustness(TimersHookBase):
    def test_a_corrupt_mirror_is_rewritten_not_fatal(self):
        self.state.mkdir(parents=True, exist_ok=True)
        self.path().write_text("{not json at all")
        self.fire_ok(CREATE_ONESHOT)
        self.assertEqual([c["id"] for c in self.mirror()["crons"]], ["49ed29a6"])

    def test_unknown_tool_leaves_the_mirror_alone(self):
        self.fire_ok(CREATE_ONESHOT)
        before = self.path().read_text()
        self.fire_ok({"hook_event_name": "PostToolUse", "session_id": SID,
                      "cwd": "/tmp/proj", "tool_name": "Bash",
                      "tool_input": {"command": "ls"},
                      "tool_response": {"stdout": ""}})
        self.assertEqual(self.path().read_text(), before)

    def test_untouched_payloads_never_create_the_state_directory(self):
        # An unknown event, a tool this hook does not mirror, and a payload
        # without a session_id must return before anything is created or
        # locked — on a fresh state dir not even the directory may appear.
        for payload in (
                {"hook_event_name": "SomethingElse", "session_id": SID,
                 "cwd": "/tmp/proj"},
                {"hook_event_name": "PostToolUse", "session_id": SID,
                 "cwd": "/tmp/proj", "tool_name": "Bash",
                 "tool_input": {"command": "ls"}, "tool_response": {}},
                {"hook_event_name": "PostToolUse", "cwd": "/tmp/proj",
                 "tool_name": "CronCreate", "tool_input": {}, "tool_response": {}},
        ):
            with self.subTest(event=payload.get("hook_event_name"),
                              tool=payload.get("tool_name")):
                self.fire_ok(payload)
                self.assertFalse(self.state.exists(),
                                 f"state dir must not be created for {payload}")

    def test_malformed_stdin_exits_zero_silently(self):
        for stdin in ("", "not json", "[1,2]", "null",
                      json.dumps({"hook_event_name": "PostToolUse"})):
            r = self.fire(stdin=stdin)
            self.assertEqual((r.returncode, r.stdout), (0, ""), stdin)

    def test_debug_log_only_with_claude_hook_debug(self):
        bad = "not json"
        self.fire(stdin=bad)                                   # flag off: no log
        self.assertFalse((self.tmp / ".claude" / "timers_hook_debug.log").exists())
        self.fire(stdin=bad, env={"CLAUDE_HOOK_DEBUG": "1"})   # flag on: logged
        log = (self.tmp / ".claude" / "timers_hook_debug.log")
        self.assertTrue(log.exists())
        self.assertIn("error", log.read_text())

    def test_a_subagent_call_lands_in_the_parents_mirror(self):
        # O3: subagent cron calls carry the parent's session_id plus agent_id.
        payload = json.loads(json.dumps(CREATE_ONESHOT))
        payload["agent_id"] = "a909e8c6a740f6861"
        payload["agent_type"] = "general-purpose"
        self.fire_ok(payload)
        self.assertEqual([c["id"] for c in self.mirror(SID)["crons"]], ["49ed29a6"])

    def test_concurrent_writers_serialize_under_the_lock(self):
        payloads = []
        for i in range(8):
            payload = json.loads(json.dumps(CREATE_ONESHOT))
            payload["tool_response"]["id"] = f"conc{i}"
            payloads.append(payload)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda p: self.fire(p), payloads))
        for r in results:
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        ids = sorted(c["id"] for c in self.mirror()["crons"])
        self.assertEqual(ids, [f"conc{i}" for i in range(8)])   # no lost updates


if __name__ == "__main__":
    unittest.main()
