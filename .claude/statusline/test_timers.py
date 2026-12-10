#!/usr/bin/env python3
"""Tests for the pending-timers segment (statusline.py, task 59).

timers_hook.py mirrors CronCreate jobs and the /loop ScheduleWakeup into
~/.claude/timers/<key>.json; this segment reads that mirror plus the
transcript tail (fired timers are ``turnOrigin: "scheduled"`` user entries,
§Facts F3) and renders one ``⏰`` segment. Pruning is in memory only — the
mirror on disk belongs to the hook.

Run: python3 .claude/statusline/test_timers.py -v
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
STATUSLINE = os.path.join(HERE, "statusline.py")

sys.path.insert(0, HERE)

import statusline  # noqa: E402

SESSION = "59ee1111-2222-3333-4444-555555555555"

# §Facts F3 record shapes, verbatim fields.
FIRED_CRON = {"type": "user", "timestamp": "2026-12-10T20:36:02.000Z",
              "turnOrigin": "scheduled", "isMeta": True,
              "wakeupSource": "schedule_wakeup", "scheduledTaskId": "948e8ae7"}
FIRED_WAKEUP = {"type": "user", "timestamp": "2026-12-10T20:42:00.255Z",
                "turnOrigin": "scheduled", "isMeta": True,
                "wakeupSource": "loop_wakeup", "scheduledTaskId": "bacb9244"}


def local_epoch(*args) -> float:
    """Epoch of a local wall-clock time — the renderer works in local time."""
    return datetime.datetime(*args).timestamp()


class TimersTestBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._old_state_dir = os.environ.get("CLAUDE_TIMERS_STATE_DIR")
        os.environ["CLAUDE_TIMERS_STATE_DIR"] = self.dir
        self.transcript = os.path.join(self.dir, "t.jsonl")
        self.key = statusline._safe_session_key(SESSION)

    def tearDown(self):
        if self._old_state_dir is None:
            os.environ.pop("CLAUDE_TIMERS_STATE_DIR", None)
        else:
            os.environ["CLAUDE_TIMERS_STATE_DIR"] = self._old_state_dir
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- fixtures -----------------------------------------------------------
    def mirror(self, crons=None, wakeup=None, **extra):
        data = {"v": 1, "session_id": SESSION, "updated_at": time.time(),
                "crons": crons or [], "wakeup": wakeup}
        data.update(extra)
        with open(os.path.join(self.dir, f"{self.key}.json"), "w") as f:
            json.dump(data, f)

    def oneshot(self, job_id="948e8ae7", fire_at=None, label="Dec 7 release, sheet step A-recheck"):
        return {"id": job_id, "cron": "2 17 7 12 *", "human": "Dec 7 at 5:02 PM",
                "recurring": False, "durable": False,
                "next_fire_at": fire_at, "created_at": time.time(),
                "expires_at": None, "label": label}

    def recurring(self, cron="7 3 * * 1", fire_at=None, expires_at=None, job_id="370da734"):
        return {"id": job_id, "cron": cron, "human": "Every Monday at 3:07 AM",
                "recurring": True, "durable": False, "next_fire_at": fire_at,
                "created_at": time.time(), "expires_at": expires_at,
                "label": "Weekly report"}

    def wakeup(self, fire_at, set_at, label="Fallback heartbeat while deploy finishes"):
        return {"fire_at": fire_at, "set_at": set_at, "label": label}

    def transcript_with(self, *entries):
        with open(self.transcript, "w") as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")

    def payload(self, **overrides):
        base = {"session_id": SESSION, "transcript_path": self.transcript}
        base.update(overrides)
        return base

    def segment(self, now, **payload_overrides):
        return statusline.format_timers_segment(self.payload(**payload_overrides), now=now)


class MirrorReadingTest(TimersTestBase):
    def test_no_file_means_no_segment(self):
        self.assertEqual(self.segment(now=time.time()), [])

    def test_corrupt_file_means_no_segment(self):
        with open(os.path.join(self.dir, f"{self.key}.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.segment(now=time.time()), [])

    def test_wrong_version_means_no_segment(self):
        self.mirror(v=2)
        self.assertEqual(self.segment(now=time.time()), [])

    def test_missing_session_id_means_no_segment(self):
        self.mirror(crons=[self.oneshot(fire_at=time.time() + 600)])
        self.assertEqual(self.segment(now=time.time(), session_id=None), [])
        self.assertEqual(self.segment(now=time.time(), session_id=42), [])

    def test_float_next_fire_at_is_read_as_seconds(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=now + 600.25)])
        self.assertEqual(self.segment(now),
                         [f'⏰ {datetime.datetime.fromtimestamp(now + 600.25).strftime("%H:%M")} "Dec 7 release, sheet st…"'])


class RenderingTest(TimersTestBase):
    def test_one_timer_shows_time_and_truncated_label(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=local_epoch(2027, 3, 5, 10, 30))])
        self.assertEqual(self.segment(now), ['⏰ 10:30 "Dec 7 release, sheet st…"'])

    def test_several_timers_show_the_count_and_the_soonest(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(job_id="a", fire_at=local_epoch(2027, 3, 5, 10, 30)),
                           self.oneshot(job_id="b", fire_at=local_epoch(2027, 3, 5, 10, 25),
                                        label="soonest one")])
        self.assertEqual(self.segment(now), ['⏰ 2 · next 10:25 "soonest one"'])

    def test_an_overdue_timer_shows_due(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=now - 300)])
        self.assertEqual(self.segment(now), ['⏰ due "Dec 7 release, sheet st…"'])

    def test_due_sorts_before_future_timers(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(job_id="later", fire_at=local_epoch(2027, 3, 5, 10, 25),
                                        label="later one"),
                           self.oneshot(job_id="due", fire_at=now - 300, label="the overdue one")])
        self.assertEqual(self.segment(now), ['⏰ 2 · due "the overdue one"'])

    def test_an_overdue_timer_is_dropped_after_six_hours(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=now - 6 * 3600 - 60)])
        self.assertEqual(self.segment(now), [])

    def test_an_overdue_timer_stays_due_inside_six_hours(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=now - 6 * 3600 + 60)])
        self.assertEqual(self.segment(now), ['⏰ due "Dec 7 release, sheet st…"'])

    def test_a_time_beyond_24h_renders_as_a_date(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=local_epoch(2027, 4, 1, 23, 7))])
        self.assertEqual(self.segment(now), ['⏰ Apr 1 23:07 "Dec 7 release, sheet st…"'])

    def test_a_wakeup_counts_as_a_timer_with_its_reason_as_label(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(wakeup=self.wakeup(fire_at=local_epoch(2027, 3, 5, 10, 30),
                                        set_at=local_epoch(2027, 3, 5, 10, 20)))
        self.assertEqual(self.segment(now),
                         ['⏰ 10:30 "Fallback heartbeat whil…"'])

    def test_the_label_is_truncated_to_24_chars_with_an_ellipsis(self):
        self.assertEqual(len(statusline._truncate_label("x" * 100)), 24)
        self.assertEqual(statusline._truncate_label("x" * 100), "x" * 23 + "…")
        self.assertEqual(statusline._truncate_label("short"), "short")

    def test_a_corrupt_record_is_skipped_and_the_good_timers_render(self):
        # A hand-edited mirror with one semantically corrupt record (Issue 10)
        # must not blank the segment: the corrupt record is skipped, the good
        # timer still renders.
        now = local_epoch(2027, 3, 5, 10, 20)
        corrupt = self.recurring(cron="7 3 * * *", job_id="corrupt1")
        corrupt["expires_at"] = "corrupt"          # non-numeric expiry
        corrupt["next_fire_at"] = "corrupt"        # non-numeric next fire
        self.mirror(crons=[corrupt,
                           self.oneshot(fire_at=local_epoch(2027, 3, 5, 10, 30))])
        self.assertEqual(self.segment(now), ['⏰ 10:30 "Dec 7 release, sheet st…"'])

    def test_a_malformed_wakeup_does_not_blank_the_good_timers(self):
        # fire_at is a non-numeric string AND a loop-wakeup firing exists in
        # the tail, so the fired-check itself would raise on this record;
        # the malformed wakeup is skipped and the good timer still renders.
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=local_epoch(2027, 3, 5, 10, 30))],
                    wakeup={"fire_at": "corrupt", "set_at": now, "label": "w"})
        stamp = datetime.datetime.fromtimestamp(now - 60, datetime.timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript_with(dict(FIRED_WAKEUP, timestamp=stamp))
        self.assertEqual(self.segment(now), ['⏰ 10:30 "Dec 7 release, sheet st…"'])


class FiredDetectionTest(TimersTestBase):
    def test_a_fired_one_shot_is_dropped_by_scheduled_task_id(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        fire_at = now - 60
        self.mirror(crons=[self.oneshot(fire_at=fire_at)])
        stamp = datetime.datetime.fromtimestamp(fire_at, datetime.timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript_with(dict(FIRED_CRON, timestamp=stamp))
        self.assertEqual(self.segment(now), [])

    def test_a_fired_wakeup_is_dropped_by_loop_wakeup_and_time(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        fire_at = now - 60
        self.mirror(wakeup=self.wakeup(fire_at=fire_at, set_at=now - 120))
        stamp = datetime.datetime.fromtimestamp(now - 55, datetime.timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript_with(dict(FIRED_WAKEUP, timestamp=stamp))
        self.assertEqual(self.segment(now), [])

    def test_an_older_loop_wakeup_firing_does_not_clear_a_newer_wakeup(self):
        # A firing stamped before this wakeup was set belongs to the previous
        # wakeup (O1: replaced), not this one.
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(wakeup=self.wakeup(fire_at=now + 120, set_at=now - 30))
        stamp = datetime.datetime.fromtimestamp(now - 60, datetime.timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript_with(dict(FIRED_WAKEUP, timestamp=stamp))
        self.assertEqual(self.segment(now),
                         ['⏰ 10:22 "Fallback heartbeat whil…"'])

    def test_a_loop_wakeup_firing_more_than_five_seconds_early_is_not_the_fire(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(wakeup=self.wakeup(fire_at=now + 600, set_at=now - 700))
        stamp = datetime.datetime.fromtimestamp(now - 30, datetime.timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript_with(dict(FIRED_WAKEUP, timestamp=stamp))
        self.assertEqual(self.segment(now),
                         ['⏰ 10:30 "Fallback heartbeat whil…"'])

    def test_no_transcript_path_still_renders_the_timers(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=local_epoch(2027, 3, 5, 10, 30))])
        self.assertEqual(self.segment(now, transcript_path=None), ['⏰ 10:30 "Dec 7 release, sheet st…"'])


class RecurringTest(TimersTestBase):
    def test_next_fire_at_in_the_future_wins_over_the_cron_expression(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.recurring(cron="* * * * *", fire_at=local_epoch(2027, 3, 5, 11, 20))])
        self.assertEqual(self.segment(now), ['⏰ 11:20 "Weekly report"'])

    def test_next_fire_recomputes_from_the_cron_across_midnight(self):
        # Stale next_fire_at (an hour ago, the job fired while busy): the cron
        # "7 3 * * *" gives tomorrow 03:07.
        now = local_epoch(2027, 3, 5, 23, 0)
        self.mirror(crons=[self.recurring(cron="7 3 * * *", fire_at=now - 3600)])
        self.assertEqual(self.segment(now), ['⏰ 03:07 "Weekly report"'])

    def test_a_fired_recurring_job_is_not_dropped_by_its_scheduled_task_id(self):
        # A recurring job's firing record carries its job id as
        # scheduledTaskId (F3), but only ONE-SHOTS are dropped by id (§B2-3):
        # a recurring job whose recorded next_fire_at has gone stale must be
        # re-planned from its cron, not disappear.
        now = local_epoch(2027, 3, 5, 10, 20)
        fire_at = now - 3600                       # stale: fired while busy
        self.mirror(crons=[self.recurring(cron="7 3 * * *", fire_at=fire_at)])
        stamp = datetime.datetime.fromtimestamp(fire_at, datetime.timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.transcript_with(dict(FIRED_CRON, scheduledTaskId="370da734",
                                  timestamp=stamp))
        self.assertEqual(self.segment(now), ['⏰ 03:07 "Weekly report"'])

    def test_next_fire_recomputes_across_month_end(self):
        now = local_epoch(2027, 1, 31, 23, 0)
        self.mirror(crons=[self.recurring(cron="1 0 1 * *", fire_at=None)])
        self.assertEqual(self.segment(now), ['⏰ 00:01 "Weekly report"'])

    def test_day_of_month_and_day_of_week_are_ored(self):
        # Vixie semantics: with both fields restricted, either may match.
        # Independent oracle: the first day from March 1st, 2027 that is the
        # 13th of its month OR a Friday (never a day matching neither).
        now = local_epoch(2027, 3, 1, 10, 0)
        expected_day = next(
            datetime.date(2027, 3, 1) + datetime.timedelta(days=d)
            for d in range(35)
            if ((datetime.date(2027, 3, 1) + datetime.timedelta(days=d)).day == 13
                or (datetime.date(2027, 3, 1) + datetime.timedelta(days=d)).weekday() == 4))
        self.mirror(crons=[self.recurring(cron="0 12 13 * 5", fire_at=None)])
        self.assertEqual(self.segment(now),
                         [f'⏰ {expected_day.strftime("%b")} {expected_day.day} 12:00 "Weekly report"'])

    def test_an_expired_recurring_job_is_dropped(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.recurring(fire_at=now + 600, expires_at=now - 10)])
        self.assertEqual(self.segment(now), [])

    def test_an_unparseable_cron_falls_back_to_the_human_schedule(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.recurring(cron="not a cron", fire_at=None)])
        self.assertEqual(self.segment(now), ['⏰ "Every Monday at 3:07 AM"'])

    def test_a_cron_that_matches_nothing_within_the_horizon_falls_back(self):
        # February 30th never exists; the day-skipping search stays cheap.
        now = local_epoch(2027, 3, 5, 10, 20)
        start = time.perf_counter()
        self.assertIsNone(statusline._next_cron_fire("0 0 30 2 *", now, now + 31 * 86400))
        self.assertLess(time.perf_counter() - start, 0.25,
                        "a never-matching cron must not walk 45k minutes")
        self.mirror(crons=[self.recurring(cron="0 0 30 2 *", fire_at=None)])
        self.assertEqual(self.segment(now), ['⏰ "Every Monday at 3:07 AM"'])

    def test_a_one_shot_without_next_fire_at_falls_back_to_human(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=None)])
        self.assertEqual(self.segment(now), ['⏰ "Dec 7 at 5:02 PM"'])


class CronMatcherTest(unittest.TestCase):
    def test_field_syntax(self):
        self.assertIsNone(statusline._parse_cron_field("*", 0, 59))
        self.assertEqual(statusline._parse_cron_field("7", 0, 59), frozenset({7}))
        self.assertEqual(statusline._parse_cron_field("1,7,30", 0, 59),
                         frozenset({1, 7, 30}))
        self.assertEqual(statusline._parse_cron_field("10-12", 0, 59),
                         frozenset({10, 11, 12}))
        self.assertEqual(statusline._parse_cron_field("*/15", 0, 59),
                         frozenset({0, 15, 30, 45}))
        self.assertEqual(statusline._parse_cron_field("20-40/10", 0, 59),
                         frozenset({20, 30, 40}))
        with self.assertRaises(ValueError):
            statusline._parse_cron_field("60", 0, 59)
        with self.assertRaises(ValueError):
            statusline._parse_cron_field("5-1", 0, 59)

    def test_expressions_with_wrong_shape_do_not_parse(self):
        for expr in ("* * * *", "* * * * * *", "not a cron", "@daily", "",
                     "60 * * * *", "* * * JAN *"):
            with self.subTest(expr=expr):
                # _parse_cron returns None or raises; both mean "no schedule".
                try:
                    parsed = statusline._parse_cron(expr)
                except (ValueError, TypeError):
                    parsed = None
                self.assertIsNone(parsed)

    def test_friday_noon_matches_the_next_friday(self):
        now = local_epoch(2027, 3, 2, 10, 0)      # some Tuesday
        expected = next(datetime.datetime(2027, 3, 2, 12, 0) + datetime.timedelta(days=d)
                        for d in range(7)
                        if (datetime.date(2027, 3, 2) + datetime.timedelta(days=d)).weekday() == 4)
        self.assertEqual(statusline._next_cron_fire("0 12 * * 5", now, now + 31 * 86400),
                         expected.timestamp())

    def test_sunday_is_dow_zero(self):
        now = local_epoch(2027, 3, 2, 10, 0)
        expected = next(datetime.datetime(2027, 3, 2, 12, 0) + datetime.timedelta(days=d)
                        for d in range(7)
                        if (datetime.date(2027, 3, 2) + datetime.timedelta(days=d)).weekday() == 6)
        self.assertEqual(statusline._next_cron_fire("0 12 * * 0", now, now + 31 * 86400),
                         expected.timestamp())

    def test_the_horizon_caps_the_search(self):
        # Next Jan 1st is ~10 months out; a 31-day horizon finds nothing.
        now = local_epoch(2027, 3, 2, 10, 0)
        self.assertIsNone(statusline._next_cron_fire("0 0 1 1 *", now, now + 31 * 86400))


class SegmentPlacementTest(TimersTestBase):
    def env(self):
        return statusline.StatusEnvironment(provider="claude", billing="subscription",
                                            profile="claude-max", model="Opus")

    def payload(self):
        return {"session_id": SESSION, "transcript_path": self.transcript,
                "model": {"id": "claude-opus-5", "display_name": "Opus"},
                "context_window": {"used_percentage": 61},
                "rate_limits": {"five_hour": {"used_percentage": 43,
                                              "resets_at": time.time() + 4320}},
                "prompt_cache": {"warm": True, "caching_observed": True, "ttl": "1h",
                                 "expires_at": time.time() + 3510}}

    def test_the_segment_sits_between_cache_and_quota(self):
        now = local_epoch(2027, 3, 5, 10, 20)
        self.mirror(crons=[self.oneshot(fire_at=local_epoch(2027, 3, 5, 10, 30))])
        line = statusline.render_status_line(self.payload(), self.env())
        self.assertIn(" | ⏰ Mar 5 10:30 ", line)
        # exact placement: model | ctx | warm | timers | 5h
        self.assertTrue(line.index("warm ") < line.index("⏰ ") < line.index("5h "),
                        line)

    def test_nothing_pending_leaves_no_segment(self):
        self.mirror(crons=[], wakeup=None)
        line = statusline.render_status_line(self.payload(), self.env())
        self.assertNotIn("⏰", line)

    def test_an_exception_inside_the_segment_leaves_the_line_intact(self):
        self.mirror(crons=[self.oneshot(fire_at=time.time() + 600)])

        def explode():
            raise RuntimeError("boom")

        original = statusline._timers_state_dir
        statusline._timers_state_dir = explode
        try:
            line = statusline.render_status_line(self.payload(), self.env())
        finally:
            statusline._timers_state_dir = original
        self.assertNotIn("⏰", line)
        self.assertTrue(line.startswith("Opus | ctx 61% | warm "), line)
        self.assertIn("5h 43%", line)


class EndToEndTest(TimersTestBase):
    """The whole script, as Claude Code runs it."""

    def render(self, payload: dict) -> str:
        result = subprocess.run(
            [sys.executable, STATUSLINE], input=json.dumps(payload),
            env={"PATH": "", "HOME": self.dir,
                 "CLAUDE_TIMERS_STATE_DIR": self.dir},
            capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_segment_reaches_stdout(self):
        self.mirror(wakeup=self.wakeup(fire_at=time.time() + 120, set_at=time.time()))
        line = self.render({"session_id": SESSION, "transcript_path": self.transcript,
                            "model": {"id": "claude-opus-5", "display_name": "Opus"},
                            "context_window": {"used_percentage": 61}})
        self.assertIn("⏰", line)

    def test_a_garbage_mirror_does_not_break_the_line(self):
        with open(os.path.join(self.dir, f"{self.key}.json"), "w") as f:
            f.write("}{")
        line = self.render({"session_id": SESSION, "transcript_path": self.transcript,
                            "model": {"id": "claude-opus-5", "display_name": "Opus"},
                            "context_window": {"used_percentage": 61}})
        self.assertEqual(line, "Opus | ctx 61%")


if __name__ == "__main__":
    unittest.main(verbosity=2)
