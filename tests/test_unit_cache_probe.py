#!/usr/bin/env python3
"""
Unit tests: cache-probe (``cache_probe_lib``)

The engine (transcript → requests → pairs), the passive report, the run plan, the
worker and the CLI.

Nothing here calls the real ``claude`` or touches the network. A ``FakeWorld`` writes
the transcript entries the real harness writes and answers like a provider whose cache
lifetime the test chooses.

Run alone:
    python3 tests/run_all_tests.py --module unit_cache_probe
"""

import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / ".claude" / "hooks"))

import cache_probe_lib as cpl  # noqa: E402

T0 = 1_800_000_000.0          # the epoch every synthetic entry is offset from
SECRET = "sk-ant-secret-token-0123456789"


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def api_request(n, epoch, ttl=None, model="m-1", shape="s-1", betas=(), **extra):
    """One ``api-request`` entry, shaped like the ones Claude Code 2.1.337 writes."""
    marker = {"type": "ephemeral"}
    if ttl:
        marker["ttl"] = ttl
    entry = {"type": "api-request", "id": f"req{n}", "timestamp": iso(epoch), "querySource": "sdk",
             "shapeHash": shape, "cacheControl": [{"path": ["system", 0], "value": marker}],
             "params": {"model": model, "betas": list(betas)}}
    entry.update(extra)
    return entry


def assistant(n, epoch, message_id, fresh, read, out=5, creation=0, side=False, model="m-1",
              request_ref=None, ledger=None):
    """One assistant entry. ``request_ref`` and ``ledger`` are the two fields Claude Code
    2.1.337 writes on it: the request it answers and the harness's own TTL claim."""
    entry = {"type": "assistant", "isSidechain": side, "timestamp": iso(epoch),
             "message": {"id": message_id, "role": "assistant", "model": model,
                         "usage": {"input_tokens": fresh, "cache_read_input_tokens": read,
                                   "cache_creation_input_tokens": creation, "output_tokens": out,
                                   "cache_creation": {"ephemeral_5m_input_tokens": creation}}}}
    if request_ref is not None:
        entry["requestRef"] = request_ref
    if ledger is not None:
        entry["promptCacheRequested"] = ledger
    return entry


def write_lines(path, entries):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def epoch_of(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


class FakeWorld:
    """The effects of ``run_worker``, in front of a provider with a chosen cache lifetime.

    ``ttl_s`` is how long the provider keeps a prefix (``ttl_of(env)`` overrides it per
    turn environment); ``wire_ttl(env)`` is the TTL the fake harness puts on the wire
    (by default what ``expected_ttl`` says the knobs ask for). ``broken_prefix`` makes
    every ping read like a cold one whatever the clock says. ``fail_warm`` names
    sessions, by label, whose warm turn the API refuses. ``crash_after`` kills the worker
    after that many turns. ``stop_at`` raises the stop file once the clock passes it.
    A shared ``store`` lets a second world continue where the first one stopped.
    """

    STARTUP, RESPONSE, STATIC, PROMPT = 0.8, 1.5, 600, 10100
    #: Fields of the ``api-request`` entry a turn of that kind writes, over the usual ones.
    REQUEST_FIELDS = {}

    def __init__(self, projects, work_dir, ttl_s=1500.0, ttl_of=None, wire_ttl=None,
                 broken_prefix=False, fail_warm=(), crash_after=None, stop_at=None, store=None):
        self.projects, self.work_dir = Path(projects), Path(work_dir)
        self.store = store if store is not None else {"clock": T0, "cache": {}, "labels": {}, "n": 0}
        self.ttl_s, self.ttl_of = ttl_s, ttl_of
        self.wire_ttl = wire_ttl or cpl.expected_ttl
        self.broken_prefix, self.fail_warm = broken_prefix, set(fail_warm)
        self.crash_after, self.stop_at, self.calls = crash_after, stop_at, []

    @property
    def clock(self):
        return self.store["clock"]

    def now(self):
        return self.clock

    def wait_until(self, due, stop_path):
        self.store["clock"] = max(self.clock, due)
        if self.stop_at is not None and self.clock >= self.stop_at:
            stop_path.parent.mkdir(parents=True, exist_ok=True)
            stop_path.touch()
        return stop_path.exists()

    def transcript(self, session_id):
        return self.projects / "fake-project" / f"{session_id}.jsonl"

    def find_transcript(self, session_id):
        path = self.transcript(session_id)
        return path if path.exists() else None

    def _append(self, session_id, entry):
        self.transcript(session_id).parent.mkdir(parents=True, exist_ok=True)
        with open(self.transcript(session_id), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def usage(self, fresh, read):
        """How the provider reports a turn: (plain input tokens, tokens read back, tokens written
        to the cache). z.ai's way: a miss is plain input, and no write is ever reported."""
        return fresh, read, 0

    def run(self, cmd, input_text, env, timeout):
        kind = "warm" if "--session-id" in cmd else "ping"
        session_id = cmd[cmd.index("--session-id" if kind == "warm" else "--resume") + 1]
        self.calls.append({"kind": kind, "sid": session_id, "env": dict(env), "prompt": input_text})
        if self.crash_after is not None and len(self.calls) > self.crash_after:
            raise RuntimeError("worker killed")
        if kind == "warm":
            label = re.search(r'<cache-probe marker="v1:[^:]+:(.+)" />', input_text).group(1)
            self.store["labels"][session_id] = label
        self.store["clock"] += self.STARTUP                    # process start → request sent
        self.store["n"] += 1
        ttl = self.wire_ttl(env)
        marker = {"type": "ephemeral", "ttl": "1h"} if ttl == "1h" else {"type": "ephemeral"}
        fields = {"cacheControl": [{"path": ["system", 0], "value": marker},
                                   {"path": ["messages", 1, "content", 0], "value": marker}]}
        fields.update(self.REQUEST_FIELDS.get(kind, {}))
        self._append(session_id, api_request(
            self.store["n"], self.clock, betas=[cpl.TTL_1H_BETA] if ttl == "1h" else [], **fields))
        if kind == "warm" and self.store["labels"][session_id] in self.fail_warm:
            # The harness logged the request; the API answered with an error and no usage.
            return 1, json.dumps({"type": "result", "is_error": True, "result": "API error: 400 bad ttl"}), ""
        if kind == "warm":
            fresh, read = self.PROMPT, 0
        else:
            touch, previous = self.store["cache"][session_id]
            lifetime = self.ttl_of(env) if self.ttl_of else self.ttl_s
            if not self.broken_prefix and self.clock - touch <= lifetime:
                fresh, read = 20, previous - 20
            else:
                fresh, read = previous - self.STATIC, self.STATIC
        self.store["cache"][session_id] = (self.clock, self.PROMPT)
        fresh, read, creation = self.usage(fresh, read)
        for _ in range(2):                                     # a streamed message: two entries, one usage
            self._append(session_id, assistant(self.store["n"], self.clock, f"msg_{self.store['n']}", fresh, read,
                                               creation=creation, request_ref=f"req{self.store['n']}",
                                               ledger=ttl or "5m"))
        self.store["clock"] += self.RESPONSE
        return 0, json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK"}), ""


class RetryingWorld(FakeWorld):
    """A harness that sends a second request right after a ping (a retry, a warm-up)."""

    def run(self, cmd, input_text, env, timeout):
        result = super().run(cmd, input_text, env, timeout)
        if "--resume" in cmd:
            self._append(cmd[cmd.index("--resume") + 1], api_request(99, self.now()))
        return result


class TooSmallWorld(FakeWorld):
    """A provider that does not cache a prompt this short at all: nothing is ever read back."""

    STATIC = 0


class ReportingWorld(FakeWorld):
    """A provider that reports a cache write the way Anthropic does: the tokens z.ai counts as
    plain input are a short uncached tail and ``cache_creation_input_tokens``."""

    def usage(self, fresh, read):
        return min(fresh, 20), read, max(0, fresh - 20)


class ResettingWorld(FakeWorld):
    """A connection that drops on the warm request; the harness retries a second later."""

    def run(self, cmd, input_text, env, timeout):
        if "--session-id" in cmd:
            session_id = cmd[cmd.index("--session-id") + 1]
            self.transcript(session_id).parent.mkdir(parents=True, exist_ok=True)
            self._append(session_id, api_request(1, self.now() - 0.5))
            self._append(session_id, {"type": "system", "subtype": "api_error", "level": "error",
                                      "error": {"formatted": "Connection dropped (ECONNRESET)"}})
        return super().run(cmd, input_text, env, timeout)


class ChangedWorld(FakeWorld):
    """A ping whose request differs from the warm one in shape, model and TTL."""

    REQUEST_FIELDS = {"ping": {"shape": "s-2", "model": "m-2", "cacheControl": [
        {"path": ["system", 0], "value": {"type": "ephemeral", "ttl": "1h"}}]}}


class UnmarkedWorld(FakeWorld):
    """A harness that asks for no caching at all: requests without a ``cache_control`` marker."""

    REQUEST_FIELDS = {"warm": {"cacheControl": []}, "ping": {"cacheControl": []}}


class TornWorld(FakeWorld):
    """A provider that evicts one replicate and keeps its twin: the pings of the sessions named
    in ``COLD`` read nothing of the conversation back, whatever the clock says."""

    COLD = {"default/20m/2"}

    def run(self, cmd, input_text, env, timeout):
        sid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
        self.broken_prefix = sid is not None and self.store["labels"].get(sid) in self.COLD
        return super().run(cmd, input_text, env, timeout)


class LeakyWorld(FakeWorld):
    """A gateway that quotes the rejected key: in the error it hands back and on stderr. The key
    is whatever the turn was given — a token variable, or the key inside a header line."""

    def run(self, cmd, input_text, env, timeout):
        rc, stdout, stderr = super().run(cmd, input_text, env, timeout)
        if '"is_error": true' in stdout:
            key = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_CUSTOM_HEADERS", "").partition(": ")[2]
            return (rc, json.dumps({"type": "result", "is_error": True, "result": f"API error: 400 bad key {key}"}),
                    f"request rejected for key {key}\n")
        return rc, stdout, stderr


def make_run(root, arms=None, gaps="1.5,20", replicates=1, gaps_for=None, **extra):
    """A run directory with a state file laid out exactly as ``cmd_run`` writes it. ``gaps_for`` is
    the plan's ``--gaps-for``, per arm."""
    arms = arms or [("default", {})]
    run_id = "20260101T000000Z-test"
    gaps_by_arm = {name: cpl.parse_gaps(gaps) for name, _ in arms}
    for name, text in (gaps_for or {}).items():
        gaps_by_arm[name] = cpl.parse_gaps(text)
    run_dir = Path(root) / "runs" / run_id
    state = {"version": cpl.RUN_VERSION, "run_id": run_id, "status": "running", "started_ts": 0.0,
             "profile": None, "model": "fake-model", "upstream": "fake.test", "claude_bin": "claude",
             "claude_version": "0",
             "arms": {name: {"env": cpl.public_env(env), "expected_ttl": cpl.expected_ttl(env)}
                      for name, env in arms},
             "gaps_by_arm": gaps_by_arm, "replicates": replicates, "stagger_s": 0.0, "blob_words": 24,
             "turn_timeout_s": 30, "base_env": {}, "sessions": cpl.build_plan(run_id, arms, gaps_by_arm, replicates),
             "worker": None}
    state.update(extra)
    cpl.save_state(run_dir, state)
    return run_dir, dict(arms)


def drive(run_dir, root, arms, world_class=FakeWorld, **world_args):
    """Run the worker against a fresh fake world; (state, summary, world)."""
    world = world_class(Path(root) / "projects", Path(run_dir) / "work", **world_args)
    cpl.run_worker(run_dir, world=world, base={"PATH": "/bin", "HOME": str(root)}, arm_envs=arms)
    state = cpl.load_state(run_dir)
    return state, cpl.summarize(state), world


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cache-probe-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_requests_pair_with_their_usage_and_streamed_duplicates_merge(self):
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "msg_1", 10100, 0, out=1),
            assistant(1, T0 + 1.2, "msg_1", 10100, 0, out=40), assistant(1, T0 + 1.4, "msg_1", 10100, 0, out=55),
            api_request(2, T0 + 90), assistant(2, T0 + 92, "msg_2", 20, 10080),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual([r["prompt_tokens"] for r in main], [10100, 10100])
        self.assertEqual([r["output_tokens"] for r in main], [55, 5])        # the last entry of the message
        self.assertEqual([r["cache_read"] for r in main], [0, 10080])
        pairs, skipped = cpl.request_pairs(main)
        self.assertEqual((skipped, len(pairs)), (0, 1))
        pair = pairs[0]
        self.assertAlmostEqual(pair["idle_s"], 90, places=3)               # request start to request start
        self.assertEqual(pair["verdict"], "warm")
        self.assertAlmostEqual(pair["coverage"], 10080 / 10100, places=4)  # all but the ping's own tokens
        self.assertAlmostEqual(pair["fresh_ratio"], 20 / 10100, places=4)
        self.assertEqual((pair["flags"], pair["ttl"], pair["prev_ttl"]), ([], "5m", "5m"))

    def test_a_prefix_written_again_is_new_not_served(self):
        # Anthropic-style accounting: an expired prefix comes back as cache_creation_input_tokens
        # with a few plain input tokens, where z.ai counts the same tokens as plain input. By
        # input tokens alone every miss would read as a hit.
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 20, 0, creation=10080),
            api_request(2, T0 + 3600), assistant(2, T0 + 3601, "m2", 20, 0, creation=10080),
            api_request(3, T0 + 3602), assistant(3, T0 + 3603, "m3", 20, 10080),
            api_request(4, T0 + 7202), assistant(4, T0 + 7203, "m4", 20, 6000, creation=4080),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual([r["prompt_tokens"] for r in main], [10100] * 4)
        probe = [(p["fresh"], p["fresh_ratio"], p["verdict"]) for p in cpl.request_pairs(main, criterion="fresh")[0]]
        self.assertEqual(probe, [(10100, 1.0, "cold"), (20, 0.002, "warm"), (4100, 0.4059, "partial")])
        # A hit right after the write (2 s), a partial one an hour later: both criteria agree.
        self.assertEqual([p["verdict"] for p in cpl.request_pairs(main)[0]], ["cold", "warm", "partial"])

    def test_sidechain_entries_are_another_conversation(self):
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "msg_1", 10100, 0),
            assistant(1, T0 + 2, "msg_side", 3000, 0, side=True),
            api_request(2, T0 + 50), assistant(2, T0 + 51, "msg_2", 20, 10080),
        ])
        seqs = cpl.read_requests(path)
        self.assertEqual([r["cache_read"] for r in seqs["main"]], [0, 10080])
        self.assertEqual(seqs["side"], [])        # sidechain entries without their own request pair with nothing

    def test_a_request_without_usage_is_skipped_and_counted_once(self):
        def answered(ts, prompt):
            return {"ts": ts, "prompt_tokens": prompt, "cache_read": 0, "input_tokens": prompt}
        refused = {"ts": T0 + 10, "prompt_tokens": None}                   # refused by the API, then retried
        # It costs two pairs, and it is one request: the report counts requests.
        self.assertEqual(cpl.request_pairs([answered(T0, 100), refused, answered(T0 + 12, 120)]), ([], 1))
        # Two in a row are two requests; the pair between them is nobody's and is not counted.
        twice = [answered(T0, 100), refused, dict(refused, ts=T0 + 11), answered(T0 + 12, 120)]
        self.assertEqual(cpl.request_pairs(twice), ([], 2))

    def test_a_prompt_that_shrank_is_flagged_and_explains_a_miss(self):
        # Seen live: 37 seconds after a 71K-token request, a 37K one read back 19K. The conversation
        # was cut, not the cache: coverage of the earlier prompt cannot exceed 37/71 however warm it is.
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 71176, 0),
            api_request(2, T0 + 37), assistant(2, T0 + 38, "m2", 18483, 19056),
            api_request(3, T0 + 60), assistant(3, T0 + 61, "m3", 30, 37509),
        ])
        pairs, _ = cpl.request_pairs(cpl.read_requests(path)["main"])
        self.assertEqual([(p["request_id"], p["verdict"], p["flags"]) for p in pairs],
                         [("req2", "cold", ["prompt_shrank"]), ("req3", "warm", [])])
        os.utime(path, (T0 + 100, T0 + 100))
        dropped = cpl.analyze_transcripts(self.tmp, now=T0 + 100)
        self.assertEqual((dropped["stats"]["excluded_flagged"], [p["request_id"] for p in dropped["pairs"]]),
                         (1, ["req3"]))
        kept = cpl.analyze_transcripts(self.tmp, include_flagged=True, now=T0 + 100)
        self.assertEqual([p["request_id"] for p in kept["pairs"]], ["req2", "req3"])

    def test_the_prefix_floor_is_measured_on_the_earlier_prompt(self):
        # The earlier prompt is what the cache was asked to keep: a 15K one is too small to tell a
        # cold cache from a warm shared system prompt, however large the request after it.
        small = write_lines(self.tmp / "small.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 15000, 0),
            api_request(2, T0 + 600), assistant(2, T0 + 601, "m2", 10030, 14970)])
        edge = write_lines(self.tmp / "edge.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 20000, 0),
            api_request(2, T0 + 600), assistant(2, T0 + 601, "m2", 1030, 19970)])
        result = cpl.analyze_transcripts(self.tmp, now=T0, files=[small, edge])
        self.assertEqual((result["stats"]["excluded_small"], [p["prev_prompt"] for p in result["pairs"]]),
                         (1, [20000]))

    def test_a_probe_ping_is_judged_on_the_fresh_ratio(self):
        # 95 % of the warm prompt read back, and 1500 new tokens in a ping that adds a dozen: coverage
        # calls that warm, the fresh ratio sees the 14 % the provider had to read again.
        warm = {"ts": T0, "prompt_tokens": 10000, "cache_read": 0, "input_tokens": 10000, "cache_creation": 0}
        ping = {"ts": T0 + 90, "prompt_tokens": 11000, "cache_read": 9500, "input_tokens": 1500, "cache_creation": 0}
        self.assertEqual(cpl.request_pairs([warm, ping])[0][0]["verdict"], "warm")
        pair = cpl.session_pair({"warm": {"request": warm}, "ping": {"request": ping}})
        self.assertEqual((pair["coverage"], pair["fresh_ratio"], pair["verdict"]), (0.95, 0.1364, "partial"))
        self.assertIsNone(cpl.session_pair({"warm": {"request": warm}, "ping": {}}))

    def test_a_subagent_request_between_two_requests_is_neither_a_pair_nor_a_break(self):
        # The parent transcript logs the agent's requests; the agent's answers are in its own file.
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 50000, 0),
            api_request(2, T0 + 30, querySource="agent:builtin:Explore"),
            api_request(3, T0 + 40, querySource="agent:builtin:Explore"),
            api_request(4, T0 + 50, querySource="agent:builtin:general-purpose"),
            api_request(5, T0 + 720), assistant(5, T0 + 722, "m5", 30, 49970),
            api_request(6, T0 + 800, querySource="agent:builtin:Explore"), assistant(6, T0 + 801, "m6", 30, 49970),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual([r["prompt_tokens"] for r in main], [50000, None, None, None, 50000, None])
        self.assertIsNone(main[5]["prompt_tokens"])                    # an agent request never takes an answer
        pairs, skipped = cpl.request_pairs(main)
        self.assertEqual((skipped, len(pairs)), (0, 1))                 # the 12-minute pair survives; nothing to skip
        self.assertEqual((round(pairs[0]["idle_s"]), pairs[0]["verdict"], pairs[0]["query_source"]),
                         (720, "warm", "sdk"))

    def test_pairs_of_two_conversations_in_one_file_stay_apart_and_come_out_in_time_order(self):
        chat, tool = {"querySource": "repl_main_thread"}, {"querySource": "sdk"}
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0, **chat), assistant(1, T0 + 1, "m1", 50000, 0),
            api_request(2, T0 + 100, **chat), assistant(2, T0 + 101, "m2", 20, 49980),
            api_request(3, T0 + 150, **tool), assistant(3, T0 + 151, "m3", 4000, 0),
            api_request(4, T0 + 200, **chat), assistant(4, T0 + 201, "m4", 50000, 0),
            api_request(5, T0 + 950, **tool), assistant(5, T0 + 951, "m5", 10, 3990),
        ])
        pairs, skipped = cpl.request_pairs(cpl.read_requests(path)["main"])
        self.assertEqual((skipped, [(p["request_id"], round(p["idle_s"]), p["verdict"]) for p in pairs]),
                         (0, [("req2", 100, "warm"), ("req4", 100, "cold"), ("req5", 800, "warm")]))

    def test_the_ttl_asked_for_is_read_from_the_markers(self):
        def asked(*values):
            return cpl._markers_summary([{"path": ["system", 0], "value": v} for v in values])[0]
        self.assertIsNone(cpl._markers_summary([])[0])
        self.assertEqual(asked({"type": "ephemeral"}), "5m")                # no ttl: the five-minute default
        self.assertEqual(asked({"type": "ephemeral", "ttl": "5m"}), "5m")
        self.assertEqual(asked({"type": "ephemeral", "ttl": "1h", "scope": "global"}), "1h")
        self.assertEqual(asked({"type": "ephemeral", "ttl": "1h"}, {"type": "ephemeral"}), "mixed")
        self.assertEqual(cpl._markers_summary([{"path": ["p"], "value": {"type": "ephemeral", "scope": "global"}}]),
                         ("5m", True))

    def test_the_ttl_reported_comes_from_the_usage_buckets(self):
        one_hour = assistant(1, T0, "m", 0, 0, creation=50)
        one_hour["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 50}
        path = write_lines(self.tmp / "a.jsonl", [api_request(1, T0), one_hour])
        self.assertEqual(cpl.read_requests(path)["main"][0]["reported_ttl"], "1h")
        path = write_lines(self.tmp / "b.jsonl", [api_request(1, T0), assistant(1, T0, "m", 0, 0, creation=50)])
        request = cpl.read_requests(path)["main"][0]
        self.assertEqual((request["reported_ttl"], request["cache_creation"], request["prompt_tokens"]), ("5m", 50, 50))
        path = write_lines(self.tmp / "c.jsonl", [api_request(1, T0), assistant(1, T0, "m", 10, 0)])
        request = cpl.read_requests(path)["main"][0]
        self.assertEqual((request["reported_ttl"], request["prompt_tokens"]), (None, 10))

    def test_usage_follows_the_request_ref_even_when_another_request_is_logged_first(self):
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), api_request(2, T0 + 1, querySource="title"),
            assistant(1, T0 + 2, "m1", 50000, 0, request_ref="req1", ledger="5m"),
            assistant(2, T0 + 3, "m2", 900, 0, request_ref="req2", ledger="5m"),
            assistant(3, T0 + 4, "m3", 5, 5, request_ref="req-never-logged"),   # an answer nobody here asked for
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual([(r["input_tokens"], r["cache_read"], r["ledger_ttl"]) for r in main],
                         [(50000, 0, "5m"), (900, 0, "5m")])

    def test_a_ledger_that_disagrees_with_the_wire_is_flagged_and_kept(self):
        # The status line shows the harness ledger; the request is what left. They can differ.
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 50000, 0, request_ref="req1", ledger="1h"),
            api_request(2, T0 + 4000, ttl="1h"), assistant(2, T0 + 4001, "m2", 30, 49970, request_ref="req2", ledger="1h"),
            api_request(3, T0 + 4100, ttl="1h"), assistant(3, T0 + 4101, "m3", 20, 49980, request_ref="req3", ledger="5m"),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual([r["ledger_ttl"] for r in main], ["1h", "1h", "5m"])   # the ledger, not the wire
        pairs, _ = cpl.request_pairs(main)
        self.assertEqual([p["flags"] for p in pairs], [["ttl_changed"], ["ledger_disagrees"]])
        os.utime(path, (T0 + 5000, T0 + 5000))                         # recent as of the analysis clock
        result = cpl.analyze_transcripts(self.tmp, min_prefix=0, now=T0 + 5000)
        self.assertEqual((result["stats"]["excluded_flagged"], result["stats"]["pairs"]), (0, 2))
        self.assertEqual((result["stats"]["ledger_checked"], result["stats"]["ledger_disagrees"]), (3, 2))
        self.assertIn("2 disagreement(s) over 3 requests", cpl.render_transcripts(result))

    def test_flags_for_every_other_reason_a_prefix_can_break(self):
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0, model="a"), assistant(1, T0 + 1, "m1", 10100, 0),
            {"type": "system", "subtype": "stop_hook_summary"},
            {"type": "system", "subtype": "compact_boundary", "timestamp": iso(T0 + 2)},
            api_request(2, T0 + 30, ttl="1h", model="b", shape="s-2"), assistant(2, T0 + 31, "m2", 40000, 0),
            api_request(3, T0 + 60, ttl="1h", model="b", shape="s-2"), assistant(3, T0 + 61, "m3", 30, 39970),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual(main[1]["between"], ["stop_hook_summary", "compact_boundary"])
        self.assertEqual(main[2]["between"], [])                  # a request starts the notes over
        first, second = cpl.request_pairs(main)[0]
        self.assertEqual(first["flags"], ["model_changed", "shape_changed", "boundary", "ttl_changed"])
        self.assertEqual((first["verdict"], first["prev_prompt"], first["prompt"]), ("cold", 10100, 40000))
        self.assertEqual((second["flags"], second["verdict"]), ([], "warm"))

    def test_a_boundary_written_after_the_request_belongs_before_it(self):
        # Claude Code 2.1.316 to 2.1.322 log the compaction note right after the first post-compaction
        # request instead of before it. Taken by position, it lands on the innocent pair after it.
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 50000, 0, request_ref="req1"),
            api_request(2, T0 + 60), {"type": "system", "subtype": "compact_boundary"},
            assistant(2, T0 + 61, "m2", 40000, 0, request_ref="req2"),
            api_request(3, T0 + 90), assistant(3, T0 + 91, "m3", 30, 39970, request_ref="req3"),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertEqual([r["between"] for r in main], [[], [], []])
        pairs = cpl.request_pairs(main)[0]
        self.assertEqual([(p["request_id"], p["flags"]) for p in pairs],     # a compaction shrinks the prompt too
                         [("req2", ["boundary", "prompt_shrank"]), ("req3", [])])

    def test_an_agents_own_transcript_is_one_conversation_with_its_own_notes(self):
        # The real layout, as in the fixture under TestRealTranscripts: requests with no isSidechain,
        # answers and system notes with it. Here without requestRef, as the oldest transcripts are.
        agent = write_lines(self.tmp / "session" / "subagents" / "agent-1.jsonl", [
            api_request(1, T0, querySource="agent:builtin:Explore"),
            dict(assistant(1, T0 + 1, "m1", 50000, 0), isSidechain=True),
            api_request(2, T0 + 30, querySource="agent:builtin:Explore"),
            dict(assistant(2, T0 + 31, "m2", 50000, 0), isSidechain=True),
            {"type": "system", "subtype": "compact_boundary", "isSidechain": True},
            api_request(3, T0 + 720, querySource="agent:builtin:Explore"),
            dict(assistant(3, T0 + 722, "m3", 49000, 600), isSidechain=True),
        ])
        main = cpl.read_requests(agent)["main"]
        self.assertEqual([r["prompt_tokens"] for r in main], [50000, 50000, 49600])
        self.assertEqual([r["between"] for r in main], [[], [], ["compact_boundary"]])
        pairs, skipped = cpl.request_pairs(main)
        self.assertEqual((skipped, [(p["request_id"], p["flags"]) for p in pairs]),
                         (0, [("req2", []), ("req3", ["boundary", "prompt_shrank"])]))

    def test_an_agents_request_logged_by_the_parent_does_not_break_its_parents_notes(self):
        path = write_lines(self.tmp / "a.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m1", 50000, 0),
            {"type": "system", "subtype": "compact_boundary"},
            api_request(2, T0 + 30, querySource="agent:builtin:Explore"),
            api_request(3, T0 + 720), assistant(3, T0 + 722, "m3", 40000, 0),
        ])
        main = cpl.read_requests(path)["main"]
        self.assertIsNone(main[1]["prompt_tokens"])
        self.assertEqual(main[2]["between"], ["compact_boundary"])
        self.assertEqual(cpl.request_pairs(main)[0][0]["flags"], ["boundary", "prompt_shrank"])

    def test_parse_iso_epoch_accepts_the_transcript_shapes(self):
        base = cpl.parse_iso_epoch("2026-12-05T15:29:20.149Z")
        self.assertEqual(base, cpl.parse_iso_epoch("2026-12-05T15:29:20.149000+00:00"))
        for text in ("2026-12-05T18:29:20.149123+03:00",        # microseconds behind an offset
                     "2026-12-05T18:29:20.149123456+03:00"):    # nanoseconds, cut to microseconds
            self.assertAlmostEqual(cpl.parse_iso_epoch(text), base + 0.000123, places=6)
        self.assertEqual(cpl.parse_iso_epoch("2026-12-05T15:29:20Z"),
                         cpl.parse_iso_epoch("2026-12-05T15:29:20.5Z") - 0.5)
        self.assertEqual(cpl.parse_iso_epoch("2026-12-05T15:29:20"), cpl.parse_iso_epoch("2026-12-05T15:29:20Z"))
        for bad in (None, "", "yesterday", "2026-13-05T15:29:20Z"):
            self.assertIsNone(cpl.parse_iso_epoch(bad))

    def test_classify_thresholds(self):
        self.assertEqual(cpl.classify(0.95, 0.9), "warm")
        self.assertEqual(cpl.classify(0.36, 0.0), "partial")
        self.assertEqual(cpl.classify(0.35, 0.0), "cold")
        self.assertEqual(cpl.classify(0.0, 0.10, "fresh"), "warm")
        self.assertEqual(cpl.classify(0.0, 0.11, "fresh"), "partial")
        self.assertEqual(cpl.classify(0.0, 0.50, "fresh"), "cold")

    def test_model_family_and_idle_buckets(self):
        self.assertEqual(cpl.model_family("zai-glm-5.3-flash[1m]"), "zai-glm-5.3-flash")
        self.assertEqual(cpl.model_family("claude-opus-4-5-20251101"), "claude-opus-4-5")
        self.assertEqual(cpl.model_family(None), "?")
        self.assertEqual([cpl.idle_bucket(s) for s in (299, 300, 3600, 3601, 99999)],
                         ["<5m", "5-10m", "1-1.5h", "1-1.5h", ">6h"])

    def test_a_probe_session_is_recognised_and_an_unreadable_file_is_empty(self):
        probe = write_lines(self.tmp / "p.jsonl", [{"type": "user", "message": {"content": "x"}}])
        self.assertFalse(cpl.is_probe_transcript(probe))
        write_lines(probe, [{"type": "user", "message": {"content": '<cache-probe marker="v1:r:l" /> blob'}}])
        self.assertTrue(cpl.is_probe_transcript(probe))
        self.assertEqual(cpl.read_requests(self.tmp / "missing.jsonl"), {"main": [], "side": []})

    def test_a_session_is_a_probe_only_if_its_first_message_starts_with_the_marker(self):
        # A real session that has read this tool's source quotes the marker in a later entry, and one
        # that asks about the tool can quote it in its first: neither is a session this tool made.
        probe = write_lines(self.tmp / "probe.jsonl", [
            {"type": "file-history-snapshot", "sessionId": "p", "snapshot": {}},
            {"type": "user", "isMeta": True, "message": {"role": "user", "content": "x"}},
            {"type": "user", "message": {"role": "user", "content": '<cache-probe marker="v1:r:l" />\nword ' * 3}},
        ])
        listed = write_lines(self.tmp / "listed.jsonl", [                 # the harness can wrap the prompt in a list
            {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": '<cache-probe marker="v1:r:l" />'}]}},
        ])
        real = write_lines(self.tmp / "real.jsonl", [
            {"type": "user", "message": {"role": "user", "content": 'what does <cache-probe marker="v1:x:y" /> mean?'}},
            {"type": "assistant", "message": {"role": "assistant", "model": "m", "content": [
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}},
            {"type": "user", "message": {"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": "t1",
                "content": 'PROBE_MARKER_PREFIX = b"<cache-probe marker="'}]}},
        ])
        self.assertTrue(cpl.is_probe_transcript(probe))     # entries before the first user message do not hide it
        self.assertTrue(cpl.is_probe_transcript(listed))
        self.assertFalse(cpl.is_probe_transcript(real))
        self.assertFalse(cpl.is_probe_transcript(self.tmp / "missing.jsonl"))
        result = cpl.analyze_transcripts(self.tmp, min_prefix=0, now=T0 + 100, files=[probe, listed, real])
        self.assertEqual((result["stats"]["files"], result["stats"]["probe_files"]), (3, 2))


class TestTranscripts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cache-probe-test-"))
        self.now = T0 + 100.0
        # glm: warm at 12 min of idle, cold at 92 min. claude: 1h markers, buckets reported.
        glm = [api_request(1, T0), assistant(1, T0 + 1, "g1", 50000, 0),
               api_request(2, T0 + 720), assistant(2, T0 + 722, "g2", 30, 49970),
               api_request(3, T0 + 5520), assistant(3, T0 + 5522, "g3", 49400, 600)]
        one_hour = assistant(4, T0, "c1", 0, 0, creation=40000)
        one_hour["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 40000}
        claude = [api_request(4, T0, ttl="1h", model="claude-opus-5-5", betas=[cpl.TTL_1H_BETA]), one_hour]
        tiny = [api_request(5, T0, model="tiny-model"), assistant(5, T0 + 1, "t1", 900, 0),
                api_request(6, T0 + 4000, model="tiny-model"), assistant(6, T0 + 4001, "t2", 800, 100)]
        probe = [api_request(7, T0), {"type": "user", "message": {"content": '<cache-probe marker="v1:r:x" />'}}]
        self.files = [write_lines(self.tmp / f"{name}.jsonl", entries)
                      for name, entries in (("glm", glm), ("claude", claude), ("tiny", tiny), ("probe", probe))]
        for path in self.files:                                        # recent as of the test's clock
            os.utime(path, (self.now, self.now))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pairs_statistics_and_the_default_filters(self):
        result = cpl.analyze_transcripts(self.tmp, now=self.now)
        self.assertEqual(result["stats"], {"files": 4, "probe_files": 1, "no_request_records": 0, "pairs": 2,
                                           "requests_without_usage": 0, "excluded_flagged": 0, "excluded_small": 1,
                                           "excluded_model": 0, "ledger_checked": 0, "ledger_disagrees": 0})
        self.assertEqual(sorted(result["families"]), ["claude-opus-5-5", "m-1", "tiny-model"])
        glm = result["families"]["m-1"]
        self.assertEqual((glm["requests"], dict(glm["ttl"]), dict(glm["reported"]), glm["extended_beta"]),
                         (3, {"5m": 3}, {"none": 3}, 0))            # z.ai's signature: asked 5m, reported nothing
        claude = result["families"]["claude-opus-5-5"]
        self.assertEqual((dict(claude["ttl"]), dict(claude["reported"]), claude["extended_beta"]),
                         ({"1h": 1}, {"1h": 1}, 1))
        glm_pairs = sorted((p for p in result["pairs"] if p["model"] == "m-1"), key=lambda p: p["idle_s"])
        self.assertEqual([(round(p["idle_s"]), p["verdict"], p["coverage"]) for p in glm_pairs],
                         [(720, "warm", 0.9994), (4800, "cold", 0.012)])   # 12 min later; 80 min after that one
        self.assertEqual([p["source"] for p in glm_pairs],
                         [str(self.tmp / "glm.jsonl") + "#main:3", str(self.tmp / "glm.jsonl") + "#main:5"])

    def test_filters_are_switches(self):
        self.assertEqual(cpl.analyze_transcripts(self.tmp, min_prefix=0, now=self.now)["stats"]["pairs"], 3)
        only_glm = cpl.analyze_transcripts(self.tmp, model_subs=["M-1"], now=self.now)
        self.assertEqual((only_glm["stats"]["pairs"], only_glm["stats"]["excluded_model"], list(only_glm["families"])),
                         (2, 1, ["m-1"]))
        with_probe = cpl.analyze_transcripts(self.tmp, include_probe=True, now=self.now)
        self.assertEqual((with_probe["stats"]["probe_files"], with_probe["stats"]["requests_without_usage"]), (0, 0))
        flagged = cpl.analyze_transcripts(self.tmp, min_prefix=0, now=self.now)
        write_lines(self.files[0], [api_request(1, T0, shape="s1"), assistant(1, T0 + 1, "g1", 50000, 0),
                                    api_request(2, T0 + 720, shape="s2"), assistant(2, T0 + 722, "g2", 30, 49970)])
        os.utime(self.files[0], (self.now, self.now))
        dropped = cpl.analyze_transcripts(self.tmp, now=self.now)
        self.assertEqual((dropped["stats"]["pairs"], dropped["stats"]["excluded_flagged"]), (0, 1))
        kept = cpl.analyze_transcripts(self.tmp, include_flagged=True, now=self.now)
        self.assertEqual((kept["stats"]["pairs"], kept["pairs"][0]["flags"]), (1, ["shape_changed"]))
        self.assertEqual(flagged["stats"]["excluded_flagged"], 0)

    def test_only_files_modified_within_the_window(self):
        stale = write_lines(self.tmp / "old.jsonl", [api_request(1, T0), assistant(1, T0 + 1, "o1", 50000, 0)])
        age = self.now - 40 * 86400
        os.utime(stale, (age, age))
        self.assertEqual(sorted(p.name for p in cpl.iter_transcripts(self.tmp, 30, self.now)),
                         ["claude.jsonl", "glm.jsonl", "probe.jsonl", "tiny.jsonl"])

    def test_report_names_each_family_and_its_buckets(self):
        text = cpl.render_transcripts(cpl.analyze_transcripts(self.tmp, now=self.now), listing=True)
        self.assertIn("probe sessions skipped 1", text)
        self.assertRegex(text, r"m-1 +3 +3/0/0 +0 +0")                   # z.ai's signature: asked 5m, reported nothing
        self.assertRegex(text, r"claude-opus-5-5 +1 +0/1/0 +1 +1")
        self.assertIn("10-20m", text)                                 # the warm pair, after 12 min
        self.assertIn("1-1.5h", text)                                 # the cold one, after 92 min
        self.assertIn("every pair with at least 5m of idle", text)
        self.assertRegex(text, r"12m +warm +coverage +1\.00 +earlier prompt +50000 +ttl 5m +m-1 ")
        self.assertRegex(text, r"80m +cold +coverage +0\.01 +earlier prompt +50000 +ttl 5m +m-1 ")

    def test_the_listing_starts_at_min_idle_inclusive(self):
        result = cpl.analyze_transcripts(self.tmp, now=self.now)          # glm pairs at 720 s and 4800 s
        def listed(min_idle):
            text = cpl.render_transcripts(result, min_idle=min_idle, listing=True)
            return re.findall(r"^ +(\S+) +(?:warm|cold|partial) ", text.split("every pair", 1)[1], re.M)
        self.assertEqual(listed(720), ["12m", "80m"])
        self.assertEqual(listed(721), ["80m"])
        self.assertIn("every pair with at least 2h00m of idle: none",
                      cpl.render_transcripts(result, min_idle=7200, listing=True))
        self.assertNotIn("every pair", cpl.render_transcripts(result, min_idle=0))


class TestRealTranscripts(unittest.TestCase):
    """Genuine Claude Code 2.1.337 transcripts — two probe sessions and an agent's own — with the
    model reply, the agent's id and the working directory removed: the reader's contract with the
    real format, as opposed to the one the synthetic entries above imitate. A Claude Code release
    that moves a field these tests depend on fails here first."""

    FIXTURES = _REPO / "tests" / "fixtures" / "cache-probe"

    def test_two_turns_of_a_default_session(self):
        main = cpl.read_requests(self.FIXTURES / "probe-default-two-turns-2.1.337.jsonl")["main"]
        self.assertEqual(len(main), 2)
        warm, ping = main
        self.assertEqual((warm["query_source"], warm["model"], warm["ttl"], warm["ledger_ttl"], warm["markers"]),
                         ("sdk", "zai-glm-5.4", "5m", "5m", 3))
        self.assertNotIn(cpl.TTL_1H_BETA, warm["betas"])
        self.assertEqual((warm["prompt_tokens"], warm["cache_read"], warm["reported_ttl"]), (11622, 0, None))
        self.assertEqual((ping["prompt_tokens"], ping["cache_read"], ping["input_tokens"]), (11636, 11584, 52))
        self.assertEqual((warm["shape"] == ping["shape"], ping["between"]), (True, []))
        pairs, skipped = cpl.request_pairs(main, criterion="fresh")
        self.assertEqual((skipped, len(pairs)), (0, 1))
        self.assertEqual((pairs[0]["verdict"], pairs[0]["flags"]), ("warm", []))
        self.assertAlmostEqual(pairs[0]["idle_s"], 90.437, places=2)     # asked 1.5 minutes, got 1.5 minutes

    def test_the_one_hour_knob_on_a_real_request(self):
        main = cpl.read_requests(self.FIXTURES / "probe-one-hour-turn-2.1.337.jsonl")["main"]
        self.assertEqual(len(main), 1)
        request = main[0]
        self.assertEqual((request["ttl"], request["ledger_ttl"], request["markers"]), ("1h", "1h", 3))
        self.assertIn(cpl.TTL_1H_BETA, request["betas"])
        self.assertEqual((request["prompt_tokens"], request["cache_read"], request["reported_ttl"]),
                         (11603, 0, None))                          # written, and attributed to no bucket

    def test_an_agent_transcript_pairs_its_requests_with_their_answers(self):
        # In an agent's own transcript the requests carry no isSidechain and the answers that name
        # them do. Filed by their own flag, the two never meet and the agent's requests stay unused.
        main = cpl.read_requests(self.FIXTURES / "agent-two-requests-2.1.337.jsonl")["main"]
        self.assertEqual([(r["cache_read"], r["prompt_tokens"], r["ledger_ttl"]) for r in main],
                         [(0, 13483, "5m"), (13440, 15018, "5m")])
        self.assertEqual(main[1]["query_source"], "agent:builtin:general-purpose")
        pairs, skipped = cpl.request_pairs(main)
        self.assertEqual((skipped, len(pairs)), (0, 1))
        self.assertEqual((pairs[0]["verdict"], pairs[0]["coverage"], pairs[0]["flags"]), ("warm", 0.9968, []))


class TestPlan(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cache-probe-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_arm_presets_and_explicit_knobs(self):
        self.assertEqual(cpl.parse_arm("default"), ("default", {}))
        self.assertEqual(cpl.parse_arm("1h")[1]["CLAUDE_CODE_PROMPT_CACHE_TTL"], "1h")
        self.assertEqual(cpl.parse_arm(" slow ; KNOB_A=1 ;KNOB_B=x=y "), ("slow", {"KNOB_A": "1", "KNOB_B": "x=y"}))
        self.assertEqual(cpl.parse_arm("default;"), ("default", {}))
        # not a preset and no knob is not an arm, with or without a trailing ';'
        for bad in ("hour", "hour;", "hour;;", "x;lower=1", "x;NOVALUE", "bad name;a=1"):
            with self.assertRaises(ValueError):
                cpl.parse_arm(bad)

    def test_expected_ttl_follows_the_knobs_in_order(self):
        self.assertIsNone(cpl.expected_ttl({}))
        self.assertIsNone(cpl.expected_ttl({"ENABLE_PROMPT_CACHING_1H": "0"}))
        self.assertIsNone(cpl.expected_ttl({"CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h"}))   # not read in print mode
        self.assertEqual(cpl.expected_ttl({"ENABLE_PROMPT_CACHING_1H": "1"}), "1h")
        self.assertEqual(cpl.expected_ttl({"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}), "1h")
        self.assertEqual(cpl.expected_ttl({"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m", "ENABLE_PROMPT_CACHING_1H": "1"}), "5m")
        self.assertEqual(cpl.expected_ttl({"FORCE_PROMPT_CACHING_5M": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}), "5m")

    def test_gaps(self):
        self.assertEqual(cpl.parse_gaps("20, 1.5,6 1.5"), [1.5, 6, 20])
        for bad in ("", "0", "-3", "abc", "2000"):
            with self.assertRaises(ValueError):
                cpl.parse_gaps(bad)

    def test_plan_is_reproducible_and_complete(self):
        arms = [("default", {}), ("1h", dict(cpl.ARM_PRESETS["1h"]))]
        plan = {"default": [1.5, 20], "1h": [20]}
        first = cpl.build_plan("run-a", arms, plan, replicates=2)
        self.assertEqual(first, cpl.build_plan("run-a", arms, plan, replicates=2))
        self.assertEqual([s["label"] for s in first],
                         ["default/1.5m/1", "default/1.5m/2", "default/20m/1", "default/20m/2", "1h/20m/1", "1h/20m/2"])
        self.assertEqual(len({s["id"] for s in first}), 6)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", s["id"]) for s in first))
        self.assertNotEqual(first[0]["id"], cpl.build_plan("run-b", arms, plan)[0]["id"])
        self.assertTrue(all(s["warm"] == {"status": "pending"} and s["ping"] == {"status": "pending"} for s in first))

    def test_secrets_are_masked_in_public_and_redacted_in_text(self):
        env = {"ANTHROPIC_AUTH_TOKEN": SECRET, "ANTHROPIC_BASE_URL": "https://router.example", "A_TINY_KEY": "abc"}
        self.assertEqual(cpl.public_env(env), {"A_TINY_KEY": "abc", "ANTHROPIC_AUTH_TOKEN": "***",
                                               "ANTHROPIC_BASE_URL": "https://router.example"})
        self.assertEqual(cpl.secret_values(env, {"OTHER": SECRET}), [SECRET])
        self.assertEqual(cpl.redact(f"Authorization: Bearer {SECRET} ok", [SECRET]), "Authorization: Bearer *** ok")
        # A secret is also one inside another variable: a key in the URL, a header line, a password.
        inside = {"ANTHROPIC_AUTH_TOKEN": SECRET, "API_TIMEOUT_MS": "600000",
                  "ANTHROPIC_BASE_URL": f"https://anton:{SECRET}@router.example/v1",
                  "ANTHROPIC_CUSTOM_HEADERS": "x-api-key: other-key-0123456789"}
        self.assertEqual(cpl.public_env(inside), {"ANTHROPIC_AUTH_TOKEN": "***", "ANTHROPIC_BASE_URL": "***",
                                                  "ANTHROPIC_CUSTOM_HEADERS": "***", "API_TIMEOUT_MS": "600000"})
        self.assertEqual(cpl.public_env({"ANTHROPIC_BASE_URL": "https://anton:pw@router.example:8443/v1"}),
                         {"ANTHROPIC_BASE_URL": "***"})
        self.assertEqual(cpl.public_env({"ANTHROPIC_BASE_URL": "https://router.example:8443/v1"}),
                         {"ANTHROPIC_BASE_URL": "https://router.example:8443/v1"})
        self.assertEqual(cpl.upstream_of(inside), "router.example")
        self.assertEqual(cpl.upstream_of({"ANTHROPIC_BASE_URL": "https://anton:pw@router.example:8443/v1"}),
                         "router.example:8443")
        self.assertEqual(cpl.upstream_of({}), "(Claude Code's own endpoint)")
        # What redaction knows: not only the whole value of a secret-named key, but the key inside
        # a header line and a password inside a URL — a gateway can quote the bare key back.
        self.assertEqual(cpl.secret_values({"ANTHROPIC_CUSTOM_HEADERS": "X-Api-Key: other-key-0123456789"}),
                         ["X-Api-Key: other-key-0123456789", "other-key-0123456789"])
        self.assertEqual(cpl.secret_values({"ANTHROPIC_BASE_URL": "https://anton:pw-secret-99@r.example/v1"}),
                         ["pw-secret-99"])
        # A known secret inside a variable that is neither a header line nor a URL with a password.
        route = {"ANTHROPIC_AUTH_TOKEN": SECRET, "EXTRA_URL": f"https://router.example/{SECRET}"}
        self.assertEqual(cpl.public_env(route), {"ANTHROPIC_AUTH_TOKEN": "***", "EXTRA_URL": "***"})

    def test_base_env_keeps_the_harmless_drops_the_session_and_takes_the_profile(self):
        profiles = self.tmp / "profiles.toml"
        profiles.write_text(
            '[all-profiles]\nCLAUDE_CODE_DISABLE_ARTIFACT = "1"\n\n[profile.x]\n'
            'ANTHROPIC_BASE_URL = "https://r.example"\n'
            f'ANTHROPIC_AUTH_TOKEN = "{SECRET}"\nAPI_TIMEOUT_MS = "600000"\n', encoding="utf-8")
        noisy = {"PATH": "/bin", "HOME": "/home/u", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s",
                 "CLAUDE_CODE_MESSAGING_TOKEN": "m", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h", "TERM": "xterm",
                 "ANTHROPIC_AUTH_TOKEN": "other-token-123456"}
        inherited = cpl.base_env(noisy)
        self.assertEqual(sorted(inherited), ["ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                                             "HOME", "PATH", "TERM"])
        self.assertNotIn("CLAUDE_CODE_PROMPT_CACHE_TTL", inherited)      # a parent's knob is not the probe's
        profiled = cpl.base_env(noisy, "x", profiles)
        self.assertEqual((profiled["ANTHROPIC_AUTH_TOKEN"], profiled["ANTHROPIC_BASE_URL"],
                          profiled["CLAUDE_CODE_DISABLE_ARTIFACT"]), (SECRET, "https://r.example", "1"))
        self.assertNotIn("CLAUDECODE", profiled)
        with self.assertRaises(ValueError):
            cpl.base_env(noisy, "nope", profiles)

    def test_blob_is_unique_to_its_seed_and_the_prompt_carries_the_marker(self):
        one, two = cpl.make_blob("a", 30), cpl.make_blob("b", 30)
        self.assertEqual((len(one.split()), len(two.split()), len(cpl.make_blob("a", 25).split())), (30, 30, 25))
        self.assertNotEqual(one, two)
        self.assertEqual(one, cpl.make_blob("a", 30))
        self.assertEqual(cpl.make_blob("a", 0).split(), [])               # asked for nothing, got nothing
        prompt = cpl.warm_prompt("run", "arm/20m/1", 30)
        self.assertTrue(prompt.encode().startswith(cpl.PROBE_MARKER_PREFIX))
        self.assertIn('<cache-probe marker="v1:run:arm/20m/1" />', prompt)
        self.assertIn(cpl.make_blob("run:arm/20m/1", 30), prompt)

    def test_both_turns_run_the_same_flags(self):
        warm = cpl.turn_command("claude", "sid", "warm", "m[1m]")
        ping = cpl.turn_command("claude", "sid", "ping", "m[1m]")
        self.assertEqual(warm[:4], ["claude", "-p", "--session-id", "sid"])
        self.assertEqual(ping[:4], ["claude", "-p", "--resume", "sid"])
        self.assertEqual(warm[4:], ping[4:])
        self.assertEqual(warm[4:6], ["--model", "m[1m]"])
        for flag in ("--tools", "--setting-sources", "--strict-mcp-config", "--max-turns", "--output-format"):
            self.assertIn(flag, warm)
        self.assertEqual(cpl.turn_command("claude", "sid", "warm", None), warm[:4] + warm[6:])


class TestWorker(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="cache-probe-test-"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_a_run_measures_the_idle_it_was_asked_for(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20", replicates=2)
        state, summary, world = drive(run_dir, self.root, arms)
        self.assertEqual((state["status"], len(world.calls)), ("done", 8))
        self.assertEqual((summary["control_ok"], summary["checks"], summary["incomplete"]), (True, [], []))
        default = summary["arms"]["default"]
        self.assertEqual((default["sessions"], len(default["warm"]), default["cold"]), (4, 4, []))
        self.assertAlmostEqual(default["warm_through_s"], 20 * 60, delta=2)
        for row in summary["rows"]:
            self.assertAlmostEqual(row["idle_s"], row["gap_min"] * 60, delta=2)    # the startup is taken into account
            self.assertEqual((row["verdict"], row["ttl"], row["flags"]), ("warm", "5m", []))
        report = cpl.render_report(state)
        self.assertIn("still served from cache after 20m", report)
        self.assertIn("checks\n  all passed", report)
        self.assertEqual((run_dir / "report.txt").read_text(), report + "\n")
        self.assertEqual(len((run_dir / "events.jsonl").read_text().splitlines()), 8)

    def test_cold_verdicts_bracket_the_lifetime(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20,60")
        state, summary, _ = drive(run_dir, self.root, arms, ttl_s=600)     # the provider keeps a prefix 10 min
        default = summary["arms"]["default"]
        self.assertEqual((default["warm_through_s"], default["cold_from_s"], default["mixed"]), (90, 1200, False))
        self.assertIn("served from cache through 1.5m of idle, gone by 20m", cpl.render_report(state))

    def test_a_miss_reported_as_a_cache_write_is_cold(self):
        # A provider that reports a miss the way Anthropic does. The control is warm either way, so
        # nothing but the verdict rule stands between an expired cache and a report of "still warm".
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        state, summary, _ = drive(run_dir, self.root, arms, world_class=ReportingWorld, ttl_s=600)
        default = summary["arms"]["default"]
        self.assertEqual((summary["control_ok"], default["warm"], default["cold"]), (True, [90], [1200]))
        self.assertEqual([(row["read"], row["fresh"]) for row in summary["rows"]], [(10080, 20), (600, 9500)])
        self.assertIn("served from cache through 1.5m of idle, gone by 20m", cpl.render_report(state))

    def test_an_arm_whose_knob_reaches_the_wire_can_outlive_the_default(self):
        arms = [("default", {}), ("1h", dict(cpl.ARM_PRESETS["1h"]))]
        run_dir, arm_envs = make_run(self.root, arms=arms, gaps="1.5,20,60")
        honours = lambda env: 5000 if env.get("CLAUDE_CODE_PROMPT_CACHE_TTL") == "1h" else 600  # noqa: E731
        state, summary, _ = drive(run_dir, self.root, arm_envs, ttl_s=600, ttl_of=honours)
        self.assertEqual((summary["arms"]["default"]["cold"], summary["arms"]["default"]["ttl_on_wire"]),
                         ([1200, 3600], {"5m": 3}))
        self.assertEqual((summary["arms"]["1h"]["cold"], summary["arms"]["1h"]["ttl_on_wire"]), ([], {"1h": 3}))
        self.assertIn("1h was still warm where default was cold: after 20m, 60m of idle", cpl.render_report(state))

    def test_arms_that_behaved_alike_are_said_to(self):
        arms = [("default", {}), ("1h", dict(cpl.ARM_PRESETS["1h"]))]
        run_dir, arm_envs = make_run(self.root, arms=arms, gaps="1.5,20")
        state, summary, _ = drive(run_dir, self.root, arm_envs, ttl_s=600)  # the provider ignores the ttl
        self.assertIn("default and 1h behaved alike at the gaps both measured: 1.5m, 20m", cpl.render_report(state))

    def test_an_arm_with_both_verdicts_at_one_gap_says_so(self):
        # Seen live, direct to z.ai: at 55 minutes one replicate of the 1h arm was warm, one cold.
        summary = {"sessions": 2, "warm": [3300.2], "partial": [], "cold": [3300.4], "ttl_on_wire": {"1h": 2},
                   "expected_ttl": "1h", "control": "warm", "warm_through_s": 3300.2, "cold_from_s": 3300.4,
                   "mixed": True}
        self.assertEqual(cpl._arm_lines("1h", summary)[1:], [
            "  both warm and cold after 55m of idle",
            "  samples disagree at about 55m of idle (1 warm, 1 cold): eviction is not a fixed timer, or that is the edge"])

    def test_the_longest_gap_measured_is_said_only_when_it_is_the_longest(self):
        def summary(warm, partial, cold):
            return {"sessions": len(warm + partial + cold), "warm": warm, "partial": partial, "cold": cold,
                    "ttl_on_wire": {"5m": 1}, "control": "warm", "warm_through_s": max(warm) if warm else None,
                    "cold_from_s": min(cold) if cold else None, "mixed": False}
        self.assertIn("still served from cache after 20m of idle — the longest gap measured; nothing showed the cache dying",
                      cpl._arm_lines("default", summary([90.0, 1200.0], [], []))[1])
        line = cpl._arm_lines("default", summary([90.0, 1200.0], [3300.0], []))[1]
        self.assertIn("still served from cache after 20m of idle", line)
        self.assertNotIn("the longest gap measured", line)

    def test_an_arm_line_does_not_contradict_itself_when_the_cold_reading_came_first(self):
        # Seen live: an arm cold at 11 minutes and warm at 20. "Gone by 11m" would be false.
        summary = {"sessions": 2, "warm": [1200.0], "partial": [], "cold": [660.0], "ttl_on_wire": {"5m": 2},
                   "control": "warm", "warm_through_s": 1200.0, "cold_from_s": 660.0, "mixed": True}
        self.assertEqual(cpl._arm_lines("default", summary)[1:], [
            "  warm as late as 20m of idle and cold as early as 11m",
            "  samples disagree between 11m and 20m of idle (1 warm, 1 cold): eviction is not a fixed timer, "
            "or that is the edge"])

    def test_between_arms_an_arm_is_cold_only_when_every_replicate_is(self):
        def row(arm, gap_min, verdict):
            return {"arm": arm, "gap_min": gap_min, "idle_s": gap_min * 60, "verdict": verdict, "label": f"{arm}/{gap_min}m/1"}
        base = [{"warm": [], "partial": [], "cold": [], "control": "warm"},
                {"warm": [], "partial": [], "cold": [], "control": "warm"}]
        rows = [row("default", 20, "cold"), row("default", 20, "cold"), row("1h", 20, "warm"), row("1h", 20, "cold")]
        self.assertEqual(cpl._comparison_lines({"arms": dict(zip(["default", "1h"], base)), "rows": rows}),
                         ["1h was still warm where default was cold: after 20m of idle"])
        rows = [row("default", 20, "warm"), row("default", 20, "cold"), row("1h", 20, "warm"), row("1h", 20, "warm")]
        self.assertEqual(cpl._comparison_lines({"arms": dict(zip(["default", "1h"], base)), "rows": rows}),
                         ["default and 1h differ only where a replicate disagrees with its twin (20m): "
                          "measure those gaps again before concluding anything"])
        # One replicate each: no twin to disagree with. A partial reading is what differs.
        rows = [row("default", 20, "warm"), row("1h", 20, "partial"), row("default", 6, "cold"), row("1h", 6, "cold")]
        self.assertEqual(cpl._comparison_lines({"arms": dict(zip(["default", "1h"], base)), "rows": rows}),
                         ["default and 1h differ only by a partial reading after 20m of idle (default warm, 1h partial): "
                          "neither a lifetime nor a death"])

    def test_arms_are_compared_at_the_idle_that_happened_not_the_one_asked_for(self):
        # A worker that dies and is resumed two hours later leaves a pending ping at 2h50. It is a
        # reading at that idle, not a sample of the 55 minutes the other arm was measured at.
        def row(arm, idle_s, verdict):
            return {"arm": arm, "gap_min": 55.0, "idle_s": idle_s, "verdict": verdict, "label": f"{arm}/55m/1"}
        arms = {"default": {"control": "warm"}, "1h": {"control": "warm"}}
        rows = [row("default", 3300.0, "warm"), row("1h", 10200.0, "cold")]
        self.assertEqual(cpl._late_lines({"rows": rows}), [
            "1h/55m/1: pinged after 2h50m of idle, asked 55m — a reading at that idle, "
            "not a sample of the gap it was asked for"])
        self.assertEqual(cpl._comparison_lines({"arms": arms, "rows": rows}), [])   # nothing left to compare at
        rows = [row("default", 3300.0, "warm"), row("1h", 3340.0, "cold")]        # 40 s late is still at the gap
        self.assertEqual(cpl._comparison_lines({"arms": arms, "rows": rows}),
                         ["default was still warm where 1h was cold: after 55m of idle"])

    def test_a_knob_that_did_not_reach_the_wire_is_called_out(self):
        # The arm asks for 5m; the harness puts 1h on the wire anyway.
        asks = [("asks", {"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"})]
        run_dir, arms = make_run(self.root, arms=asks, gaps="1.5")
        state, summary, world = drive(run_dir, self.root, arms, wire_ttl=lambda env: "1h")
        self.assertTrue(all(c["env"]["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "5m" for c in world.calls))
        self.assertEqual(summary["arms"]["asks"]["ttl_on_wire"], {"1h": 1})
        self.assertTrue(any("TTL on the wire ['1h'], expected 5m from the knobs" in c for c in summary["checks"]))

    def test_an_arm_with_only_the_subagent_knob_promises_nothing(self):
        run_dir, arms = make_run(self.root, arms=[("sub", {"CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h"})], gaps="1.5")
        state, summary, world = drive(run_dir, self.root, arms)
        self.assertTrue(all(c["env"]["CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"] == "1h" for c in world.calls))
        self.assertEqual((summary["arms"]["sub"]["expected_ttl"], summary["checks"]), (None, []))

    def test_a_failed_control_makes_the_whole_run_inconclusive(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        state, summary, _ = drive(run_dir, self.root, arms, broken_prefix=True)
        self.assertIs(summary["control_ok"], False)
        self.assertTrue(any(c.startswith("control failed: default/1.5m/1") for c in summary["checks"]))
        self.assertFalse(any("below the provider's minimum" in c for c in summary["checks"]))   # something was read
        self.assertIn("inconclusive: the control session was not warm", cpl.render_report(state))

    def test_a_prompt_too_small_for_the_provider_is_recognised(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        state, summary, _ = drive(run_dir, self.root, arms, world_class=TooSmallWorld, broken_prefix=True)
        self.assertIs(summary["control_ok"], False)
        self.assertTrue(any("not one request in this run read a token back from cache" in c
                            and "at 10100 tokens it may be below the provider's minimum cacheable size" in c
                            for c in summary["checks"]))

    def test_without_a_control_session_the_report_says_so(self):
        run_dir, arms = make_run(self.root, gaps="20")
        state, summary, _ = drive(run_dir, self.root, arms, ttl_s=600)
        self.assertIsNone(summary["control_ok"])
        self.assertTrue(any(c.startswith("no control session") for c in summary["checks"]))
        self.assertEqual(summary["arms"]["default"]["control"], "none")

    def test_an_arm_with_no_control_of_its_own_gets_no_conclusion(self):
        # `--gaps-for mine=55` leaves that arm nothing pinged within 3 minutes. The other arm's control
        # says whether a prefix comes back on resume under its knobs, not under this arm's.
        arms = [("default", {}), ("mine", {"KNOB": "1"})]
        run_dir, arm_envs = make_run(self.root, arms=arms, gaps="1.5,55", gaps_for={"mine": "55"})
        dead_for_mine = lambda env: 0 if env.get("KNOB") else 1500                # noqa: E731
        state, summary, _ = drive(run_dir, self.root, arm_envs, ttl_of=dead_for_mine)
        self.assertEqual((summary["control_ok"], summary["arms"]["default"]["control"], summary["arms"]["mine"]["control"]),
                         (True, "warm", "none"))
        self.assertTrue(any(c.startswith("no control session in arm mine") for c in summary["checks"]))
        report = cpl.render_report(state)
        self.assertIn("already cold at 55m of idle — no control session in this arm", report)
        self.assertIn("default and mine are not compared: mine has no warm control session of its own", report)
        self.assertNotIn("default was still warm where mine was cold", report)

    def test_a_control_pushed_late_by_an_interruption_is_an_ordinary_reading(self):
        # The control session is warmed, the worker dies, and the run is resumed 20 minutes later:
        # its ping goes out after about 21.5 minutes of idle. That is a reading, not a failed control.
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        killed = FakeWorld(self.root / "projects", run_dir / "work", crash_after=1)
        with self.assertRaises(RuntimeError):
            cpl.run_worker(run_dir, world=killed, base={}, arm_envs=arms)
        killed.store["clock"] += 1200
        again = FakeWorld(self.root / "projects", run_dir / "work", store=killed.store, ttl_s=600)
        cpl.run_worker(run_dir, world=again, base={}, arm_envs=arms)
        summary = cpl.summarize(cpl.load_state(run_dir))
        late = [row for row in summary["rows"] if row["label"] == "default/1.5m/1"][0]
        self.assertEqual((late["verdict"], late["gap_min"] * 60 < late["idle_s"]), ("cold", True))
        self.assertEqual(summary["arms"]["default"]["control"], "none")
        self.assertFalse(any(c.startswith("control failed") for c in summary["checks"]))
        self.assertTrue(any(c.startswith("no control session in arm default") for c in summary["checks"]))
        # … and the report names the late ping, in a run with a single arm too.
        report = cpl.render_report(cpl.load_state(run_dir))
        self.assertIn("default/1.5m/1: pinged after 20.", report)
        self.assertIn("a reading at that idle, not a sample of the gap it was asked for", report)

    def test_a_partial_control_fails_its_arm(self):
        # A control that read barely two thirds of the prefix back is no proof it is reproduced.
        class SharedPrefix(FakeWorld):
            STATIC = 7000                           # a miss still reads the shared part: coverage 0.69
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        state, summary, _ = drive(run_dir, self.root, arms, world_class=SharedPrefix, broken_prefix=True)
        self.assertEqual((summary["arms"]["default"]["control"], summary["control_ok"]), ("failed", False))
        self.assertTrue(any(c.startswith("control failed: default/1.5m/1") for c in summary["checks"]))
        self.assertIn("inconclusive: the control session was not warm", cpl.render_report(state))

    def test_a_refused_warm_turn_skips_the_ping_and_is_listed(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        state, summary, world = drive(run_dir, self.root, arms, fail_warm=["default/20m/1"])
        self.assertEqual(sorted(c["kind"] for c in world.calls), ["ping", "warm", "warm"])
        refused = [s for s in state["sessions"] if s["label"] == "default/20m/1"][0]
        self.assertEqual(refused["warm"]["status"], "failed")
        self.assertEqual(refused["warm"]["error"], "the request was sent and no usage came back: API error: 400 bad ttl")
        self.assertEqual(refused["ping"], {"status": "skipped", "error": "warm turn failed"})
        self.assertEqual((summary["arms"]["default"]["sessions"], summary["incomplete"]),
                         (1, ["default/20m/1: warm turn failed — the request was sent and no usage came back: "
                              "API error: 400 bad ttl"]))
        self.assertIn("\n  not measured — default/20m/1: warm turn failed — the request was sent and no usage came "
                      "back: API error: 400 bad ttl\n", cpl.render_report(state))

    def test_a_change_between_the_warm_and_the_ping_request_is_a_check(self):
        run_dir, arms = make_run(self.root, gaps="1.5")
        state, summary, _ = drive(run_dir, self.root, arms, world_class=ChangedWorld)
        self.assertEqual(summary["checks"], [
            f"default/1.5m/1: {flag} between the warm and the ping request"
            for flag in ("model_changed", "shape_changed", "ttl_changed", "ledger_disagrees")])
        self.assertIn("  ! default/1.5m/1: shape_changed between the warm and the ping request",
                      cpl.render_report(state))

    def test_requests_without_a_cache_marker_are_a_check(self):
        run_dir, arms = make_run(self.root, gaps="1.5")
        state, summary, _ = drive(run_dir, self.root, arms, world_class=UnmarkedWorld)
        self.assertEqual(summary["arms"]["default"]["ttl_on_wire"], {"None": 1})
        self.assertEqual(summary["checks"],
                         ["default: the requests carried no cache_control marker — caching was never asked for"])

    def test_replicates_that_disagree_in_a_real_run_are_said_to(self):
        # Two sessions pinged after the same 20 minutes land on the same second of idle: one warm,
        # one cold. The arm line must not pick one, and "samples disagree" must be said.
        run_dir, arms = make_run(self.root, gaps="1.5,20", replicates=2)
        state, summary, _ = drive(run_dir, self.root, arms, world_class=TornWorld)
        default = summary["arms"]["default"]
        self.assertEqual((default["warm"][-1], default["cold"], default["mixed"]), (1200, [1200], True))
        report = cpl.render_report(state)
        self.assertIn("  both warm and cold after 20m of idle\n", report)
        self.assertIn("  samples disagree at about 20m of idle (3 warm, 1 cold)", report)

    def test_the_arms_reach_the_worker_through_its_environment_and_no_turn_further(self):
        # A detached worker gets every arm's real values in one variable. Each turn gets its own
        # arm's knobs and not that variable: no turn sees another arm's values.
        arms = [("a", {"KNOB_A": "1"}), ("b", {"KNOB_B": "2"})]
        run_dir, arm_envs = make_run(self.root, arms=arms, gaps="1.5")
        world = FakeWorld(self.root / "projects", run_dir / "work")
        carried = json.dumps(arm_envs)
        with mock.patch.dict(os.environ, {cpl.ARMS_ENV: carried}):
            cpl.run_worker(run_dir, world=world, base={"PATH": "/bin", cpl.ARMS_ENV: carried})
        self.assertEqual(cpl.load_state(run_dir)["status"], "done")
        labels = {s["id"]: s["arm"] for s in cpl.load_state(run_dir)["sessions"]}
        seen = sorted((labels[c["sid"]], sorted(k for k in c["env"] if k != "PATH")) for c in world.calls)
        self.assertEqual(seen, [("a", ["KNOB_A"]), ("a", ["KNOB_A"]), ("b", ["KNOB_B"]), ("b", ["KNOB_B"])])

    def test_an_extra_request_between_the_turns_is_flagged(self):
        run_dir, arms = make_run(self.root, gaps="1.5")
        state, summary, _ = drive(run_dir, self.root, arms, world_class=RetryingWorld)
        self.assertEqual(state["status"], "done")
        self.assertTrue(any("3 requests on record after the ping turn, expected 2" in c
                            and "something else called the API in between (a retry, a warm-up)" in c
                            for c in summary["checks"]))

    def test_a_retried_request_is_recognised_and_the_answered_one_is_used(self):
        # Seen live: the router drops a connection now and then; the harness retries within a second.
        run_dir, arms = make_run(self.root, gaps="1.5")
        state, summary, world = drive(run_dir, self.root, arms, world_class=ResettingWorld)
        self.assertEqual((state["status"], summary["arms"]["default"]["warm"], summary["control_ok"]),
                         ("done", [90], True))
        self.assertEqual(state["sessions"][0]["warm"]["request_count"], 2)
        self.assertEqual(state["sessions"][0]["warm"]["request"]["request_id"], "req1")   # the answered request
        self.assertEqual(summary["checks"], [
            "default/1.5m/1: 2 requests on record after the warm turn, expected 1 — a request failed and was "
            "retried; the idle runs to the request that was answered and may be shorter than it looks"])

    def test_stop_ends_the_run_and_a_second_worker_finishes_it(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20,60")
        first = FakeWorld(self.root / "projects", run_dir / "work", stop_at=T0 + 20 * 60 + 30)   # after the 20m ping
        cpl.run_worker(run_dir, world=first, base={}, arm_envs=arms)
        state = cpl.load_state(run_dir)
        self.assertEqual(state["status"], "stopped")
        self.assertEqual([s["ping"]["status"] for s in state["sessions"]], ["done", "done", "pending"])
        self.assertEqual((run_dir / "report.txt").exists(), True)
        self.assertTrue((run_dir / "STOP").exists())
        state["status"] = "running"                                     # what `resume` does
        cpl.save_state(run_dir, state)
        (run_dir / "STOP").unlink()
        second = FakeWorld(self.root / "projects", run_dir / "work", store=first.store)
        cpl.run_worker(run_dir, world=second, base={}, arm_envs=arms)
        state = cpl.load_state(run_dir)
        self.assertEqual((state["status"], len(first.calls) + len(second.calls)), ("done", 6))
        self.assertEqual({c["sid"] for c in first.calls + second.calls}, {s["id"] for s in state["sessions"]})

    def test_a_killed_worker_leaves_a_run_that_can_be_picked_up(self):
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        killed = FakeWorld(self.root / "projects", run_dir / "work", crash_after=2)
        with self.assertRaises(RuntimeError):
            cpl.run_worker(run_dir, world=killed, base={}, arm_envs=arms)
        state = cpl.load_state(run_dir)
        self.assertEqual(state["status"], "running")                   # not done: the plan is not finished
        self.assertEqual([s["warm"]["status"] for s in state["sessions"]], ["done", "done"])
        self.assertTrue((run_dir / "report.txt").exists() is False)
        killed.store["clock"] += 1200                                   # the downtime before anyone noticed
        again = FakeWorld(self.root / "projects", run_dir / "work", store=killed.store)
        cpl.run_worker(run_dir, world=again, base={}, arm_envs=arms)
        state = cpl.load_state(run_dir)
        self.assertEqual((state["status"], len(killed.calls), len(again.calls)), ("done", 3, 2))
        self.assertTrue(all(idle > 1200 for idle in cpl.summarize(state)["arms"]["default"]["warm"]))

    def test_the_secret_is_passed_to_the_turns_and_written_nowhere(self):
        run_dir, arms = make_run(self.root, gaps="1.5")
        world = FakeWorld(self.root / "projects", run_dir / "work")
        cpl.run_worker(run_dir, world=world,
                       base={"PATH": "/bin", "HOME": str(self.root), "ANTHROPIC_AUTH_TOKEN": SECRET}, arm_envs=arms)
        state = cpl.load_state(run_dir)
        self.assertEqual(state["status"], "done")
        self.assertTrue(all(c["env"]["ANTHROPIC_AUTH_TOKEN"] == SECRET for c in world.calls))
        for path in sorted(p for p in run_dir.rglob("*") if p.is_file()):
            self.assertNotIn(SECRET.encode(), path.read_bytes(), f"the token leaked into {path.name}")
        self.assertNotIn(SECRET, cpl.render_report(state))
        self.assertNotIn("env", state["sessions"][0]["warm"]["request"])

    def test_a_key_the_gateway_quotes_back_is_redacted_too(self):
        # The failed turn's text held the same error as its `error`, and only `error` was redacted.
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        world = LeakyWorld(self.root / "projects", run_dir / "work", fail_warm=["default/20m/1"])
        cpl.run_worker(run_dir, world=world,
                       base={"PATH": "/bin", "HOME": str(self.root), "ANTHROPIC_AUTH_TOKEN": SECRET}, arm_envs=arms)
        failed = [s for s in cpl.load_state(run_dir)["sessions"] if s["label"] == "default/20m/1"][0]["warm"]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["text"], "API error: 400 bad key ***")
        self.assertIn("request rejected for key ***", failed["stderr_tail"])
        for path in sorted(p for p in run_dir.rglob("*") if p.is_file()):
            self.assertNotIn(SECRET.encode(), path.read_bytes(), f"the token leaked into {path.name}")

    def test_a_key_carried_in_a_header_variable_is_redacted_too(self):
        # Auth through a header line rather than a token variable. The run directory shows the
        # line as `***`; redaction must also know the bare key inside it, or an error that quotes
        # the bare key writes it in clear into three run files.
        run_dir, arms = make_run(self.root, gaps="1.5,20")
        world = LeakyWorld(self.root / "projects", run_dir / "work", fail_warm=["default/20m/1"])
        cpl.run_worker(run_dir, world=world,
                       base={"PATH": "/bin", "HOME": str(self.root), "ANTHROPIC_CUSTOM_HEADERS": f"X-Api-Key: {SECRET}"},
                       arm_envs=arms)
        self.assertIn("API error: 400 bad key ***", cpl.load_state(run_dir)["sessions"][1]["warm"]["text"])
        for path in sorted(p for p in run_dir.rglob("*") if p.is_file()):
            self.assertNotIn(SECRET.encode(), path.read_bytes(), f"the key leaked into {path.name}")

    def test_a_second_worker_is_refused_and_a_finished_run_does_nothing(self):
        run_dir, arms = make_run(self.root, gaps="1.5")
        state, _, world = drive(run_dir, self.root, arms)
        self.assertEqual(len(world.calls), 2)
        self.assertEqual(cpl.run_worker(run_dir, world=world, base={}, arm_envs=arms), 0)      # already done
        self.assertEqual(len(world.calls), 2)                                                 # and it ran nothing
        self.assertFalse(cpl.worker_alive(state))                                             # its worker ended on its own
        other, other_arms = make_run(self.root / "elsewhere", gaps="1.5")
        world = FakeWorld(self.root / "elsewhere" / "projects", other / "work")
        lock = os.open(str(other / "run.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cpl.run_worker(other, world=world, base={}, arm_envs=other_arms), 3)
            self.assertEqual(world.calls, [])
        finally:
            os.close(lock)                                                                    # the lock went with the descriptor
        cpl.run_worker(other, world=world, base={}, arm_envs=other_arms)
        self.assertEqual(cpl.load_state(other)["status"], "done")

    def test_a_live_pid_is_the_worker_only_if_it_started_when_the_worker_did(self):
        mine = cpl.proc_start_ticks(os.getpid())
        state = {"worker": {"pid": os.getpid(), "pid_start": mine}}
        self.assertTrue(cpl.worker_alive(state))
        state["worker"]["pid_start"] = str(int(mine) + 1)         # the pid now belongs to a newer process
        self.assertFalse(cpl.worker_alive(state))

    def test_stagger_spreads_the_warm_turns(self):
        run_dir, arms = make_run(self.root, gaps="1.5", replicates=3, stagger_s=8.0, started_ts=T0)
        state, _, world = drive(run_dir, self.root, arms)
        sent = [epoch_of(entry_time(self.root, c["sid"])) for c in world.calls if c["kind"] == "warm"]
        self.assertEqual(state["status"], "done")
        self.assertEqual([round(b - a, 1) for a, b in zip(sent, sent[1:])], [8.0, 8.0])


class TestRealWorld(unittest.TestCase):
    """The effects the worker uses in a real run, on real processes and files."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cache-probe-test-"))
        self.world = cpl.RealWorld(self.tmp / "projects", self.tmp / "work")
        (self.tmp / "work").mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_find_transcript_looks_one_project_deep_for_the_session(self):
        self.assertIsNone(self.world.find_transcript("sid"))                 # no projects directory yet
        agent = write_lines(self.tmp / "projects" / "p" / "sid" / "subagents" / "agent-1.jsonl", [{}])
        self.assertIsNone(self.world.find_transcript("sid"))                 # an agent's file is not the session
        write_lines(self.tmp / "projects" / "p" / "other.jsonl", [{}])
        self.assertIsNone(self.world.find_transcript("sid"))
        found = write_lines(self.tmp / "projects" / "-tmp-work" / "sid.jsonl", [{}])
        self.assertEqual(self.world.find_transcript("sid"), found)
        self.assertTrue(agent.exists())

    def test_run_feeds_the_prompt_in_the_work_directory_with_only_the_env_given(self):
        script = "import os, sys; print(os.getcwd()); print(sys.stdin.read()); print(sorted(os.environ))"
        rc, out, err = self.world.run([sys.executable, "-c", script], "the prompt", {"ONLY": "1"}, 30)
        lines = out.splitlines()
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(Path(lines[0]).resolve(), (self.tmp / "work").resolve())
        self.assertEqual(lines[1], "the prompt")
        self.assertNotIn("HOME", lines[-1])                                 # nothing of the caller's environment
        self.assertIn("'ONLY'", lines[-1])
        with self.assertRaises(subprocess.TimeoutExpired):                   # execute_turn records it as a failure
            self.world.run([sys.executable, "-c", "import time; time.sleep(10)"], "", {}, 0.3)

    def test_wait_until_returns_at_the_due_time_or_at_the_stop_file(self):
        stop = self.tmp / "STOP"
        start = time.monotonic()
        self.assertFalse(self.world.wait_until(self.world.now() + 0.2, stop))
        self.assertGreaterEqual(time.monotonic() - start, 0.2)
        self.assertFalse(self.world.wait_until(self.world.now() - 10, stop))  # overdue: at once
        stop.touch()
        start = time.monotonic()
        self.assertTrue(self.world.wait_until(self.world.now() + 3600, stop))
        self.assertLess(time.monotonic() - start, 1.0)


def entry_time(root, session_id):
    """When the first request of a fake session was sent."""
    lines = (Path(root) / "projects" / "fake-project" / f"{session_id}.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if json.loads(line).get("type") == "api-request"][0]["timestamp"]


class TestCli(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="cache-probe-test-"))
        self.projects = Path(tempfile.mkdtemp(prefix="cache-probe-projects-"))
        self.environ = {"PATH": os.environ.get("PATH", "/bin"), "HOME": str(self.root),
                        "CLAUDE_CACHE_PROBE_DIR": str(self.root / "state"),
                        "CLAUDE_CONFIG_DIR": str(self.root / "claude"), "LANG": "C.UTF-8"}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.projects, ignore_errors=True)

    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cpl.cli(list(argv), self.environ)
        return code, out.getvalue(), err.getvalue()

    def finished_run(self, **world_args):
        run_dir, arms = make_run(self.root / "state", gaps="1.5,20")
        world = FakeWorld(self.root / "claude" / "projects", run_dir / "work", **world_args)
        cpl.run_worker(run_dir, world=world, base={"PATH": "/bin"}, arm_envs=arms)
        return run_dir

    def test_dry_run_prints_the_plan_and_starts_nothing(self):
        code, out, err = self.call("run", "--gaps", "1.5,20", "--arm", "default", "--arm", "1h", "--replicates", "1",
                                   "--claude-bin", "/nonexistent/claude", "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("4 sessions, 8 turns, wall about 20.5m", out)       # the longest gap, plus the warm stagger
        self.assertIn("model (the harness default; --model pins it)", out)
        self.assertIn("default: nothing → TTL expected on the wire: automatic; gaps 1.5m, 20m", out)
        self.assertIn("1h: CLAUDE_CODE_PROMPT_CACHE_TTL=1h, CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL=1h → "
                      "TTL expected on the wire: 1h", out)
        self.assertIn("default/1.5m/1 ", out)
        self.assertFalse((self.root / "state").exists())

    def test_usage_errors_exit_2_and_name_the_problem(self):
        for argv in (["run", "--gaps", "0"], ["run", "--arm", "hour"], ["run", "--gaps-for", "nope=3"],
                     ["run", "--gaps-for", "default"], ["run", "--blob-words", "0"], ["run", "--blob-words", "-5"],
                     ["status", "bad/id"]):
            code, out, err = self.call(*argv)
            self.assertEqual((code, out), (2, ""), argv)
            self.assertTrue(err.startswith("cache-probe " + argv[0] + ": "), argv)
        with self.assertRaises(SystemExit) as raised:                   # argparse' own usage errors
            self.call("transcripts", "--min-prefix", "x")
        self.assertEqual(raised.exception.code, 2)

    def test_status_report_and_wait_of_a_run(self):
        run_dir = self.finished_run(ttl_s=600)
        run_id = run_dir.name
        code, out, err = self.call("status", run_id[:17])               # a unique prefix will do
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"run {run_id} — done", out)
        self.assertIn("sessions: 2 total · 2 measured · 0 failed · 0 still to go", out)
        self.assertIn("worker: not running (resume continues the run)", out)
        self.assertNotIn("next:", out)
        code, out, _ = self.call("report", run_id)
        self.assertEqual(code, 0)
        self.assertIn("served from cache through 1.5m of idle, gone by 20m", out)
        code, out, _ = self.call("wait", run_id)
        self.assertEqual(code, 0)
        self.assertIn("checks", out)
        code, out, _ = self.call("list")
        self.assertEqual((code, out.count(chr(10))), (0, 1))
        self.assertIn(f"{run_id:22} done", out)
        code, out, err = self.call("status", "20990101T000000Z-none")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no run '20990101T000000Z-none'", err)

    def test_status_while_a_run_is_open_names_what_is_due_next(self):
        run_dir, arms = make_run(self.root / "state", gaps="1.5,20")
        state = cpl.load_state(run_dir)
        state["worker"] = {"pid": os.getpid(), "pid_start": cpl.proc_start_ticks(os.getpid())}
        cpl.save_state(run_dir, state)
        code, out, _ = self.call("status", run_dir.name)
        self.assertEqual(code, 0)
        self.assertIn(f"run {run_dir.name} — running", out)
        self.assertIn("sessions: 2 total · 0 measured · 0 failed · 2 still to go", out)
        self.assertRegex(out, r"next: warm of default/1\.5m/1 in [0-9]+s · everything done in about 2[0-9](\.0)?m")

    def test_status_json(self):
        run_dir = self.finished_run()
        code, out, _ = self.call("status", "--json", run_dir.name)
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual((data["status"], data["measured"], data["sessions"], data["worker_alive"]),
                         ("done", 2, 2, False))

    def test_stop_without_a_worker_closes_the_run_and_clean_removes_only_the_sessions(self):
        run_dir, arms = make_run(self.root / "state", gaps="1.5,20")
        world = FakeWorld(self.root / "claude" / "projects", run_dir / "work", stop_at=T0 + 30)
        cpl.run_worker(run_dir, world=world, base={"PATH": "/bin"}, arm_envs=arms)
        project = self.root / "claude" / "projects" / "fake-project"
        self.assertEqual(len(list(project.glob("*.jsonl"))), 2)         # both sessions were warmed, none pinged
        write_lines(project / "unrelated.jsonl", [api_request(1, T0)])
        state = cpl.load_state(run_dir)
        state["status"], state["worker"] = "running", None              # as a detached worker leaves it
        cpl.save_state(run_dir, state)
        code, out, _ = self.call("stop", run_dir.name)
        self.assertEqual((code, cpl.load_state(run_dir)["status"]), (0, "stopped"))
        self.assertIn("(its worker was not running)", out)
        code, out, _ = self.call("clean", run_dir.name)
        self.assertEqual(code, 0)
        self.assertIn("removed 2 probe transcripts", out)
        self.assertEqual(sorted(p.name for p in project.iterdir()), ["unrelated.jsonl"])   # another file keeps the dir
        self.assertFalse((run_dir / "work").exists())
        self.assertTrue((run_dir / "state.json").exists())                                 # the evidence stays

    def test_stop_with_a_worker_says_a_turn_in_flight_runs_to_its_end(self):
        run_dir, _ = make_run(self.root / "state", gaps="1.5")          # turn timeout 30 s
        state = cpl.load_state(run_dir)
        state["worker"] = {"pid": os.getpid(), "pid_start": cpl.proc_start_ticks(os.getpid())}
        cpl.save_state(run_dir, state)
        code, out, _ = self.call("stop", run_dir.name)
        self.assertEqual((code, cpl.load_state(run_dir)["status"]), (0, "running"))   # the worker closes it
        self.assertTrue((run_dir / "STOP").exists())
        self.assertIn("a turn in flight first finishes (up to its 30s timeout)", out)

    def test_clean_removes_an_emptied_project_directory_and_repeats_cleanly(self):
        self.finished_run()
        project = self.root / "claude" / "projects" / "fake-project"
        (project / "memory").mkdir()                                  # auto-memory's empty home
        code, out, _ = self.call("clean")
        self.assertEqual(code, 0)
        self.assertIn("removed 2 probe transcripts; emptied project directories removed: 1", out)
        self.assertFalse(project.exists())
        code, out, _ = self.call("clean")                             # a second pass finds nothing
        self.assertIn("removed 0 probe transcripts; emptied project directories removed: 0", out)
        self.assertFalse(cpl._rmdir_if_empty(project))                # gone is gone, not an error

    def test_clean_finds_a_work_directory_project_by_its_run_id(self):
        run_dir = self.finished_run()
        project = self.root / "claude" / "projects" / f"-tmp-cache-probe-runs-{run_dir.name}-work"
        (project / "memory").mkdir(parents=True)
        code, out, _ = self.call("clean")
        self.assertEqual((code, project.exists()), (0, False))

    def test_clean_leaves_a_running_run_alone(self):
        run_dir, arms = make_run(self.root / "state", gaps="1.5")
        state = cpl.load_state(run_dir)
        state["worker"] = {"pid": os.getpid(), "pid_start": cpl.proc_start_ticks(os.getpid())}
        cpl.save_state(run_dir, state)
        write_lines(self.root / "claude" / "projects" / "fake-project" / f"{state['sessions'][0]['id']}.jsonl",
                    [api_request(1, T0)])
        code, out, _ = self.call("clean")
        self.assertEqual(code, 0)
        self.assertIn("skipped 20260101T000000Z-test: still running (stop it first)", out)
        self.assertEqual(len(list((self.root / "claude" / "projects").rglob("*.jsonl"))), 1)

    def test_clean_sweeps_finished_runs_only_and_deletes_an_unfinished_one_when_it_is_named(self):
        # A stopped or an interrupted run can still be resumed, and its warmed sessions are the
        # transcripts: a sweep leaves them alone; a run named on the command line is the operator's call.
        run_dir, arms = make_run(self.root / "state", gaps="1.5,20")
        world = FakeWorld(self.root / "claude" / "projects", run_dir / "work", stop_at=T0 + 30)
        cpl.run_worker(run_dir, world=world, base={"PATH": "/bin"}, arm_envs=arms)   # both warmed, neither pinged
        project = self.root / "claude" / "projects" / "fake-project"
        self.assertEqual(len(list(project.glob("*.jsonl"))), 2)
        state = cpl.load_state(run_dir)
        state["status"] = "running"                                   # what a killed worker leaves behind
        cpl.save_state(run_dir, state)
        code, out, _ = self.call("clean")
        self.assertEqual((code, len(list(project.glob("*.jsonl")))), (0, 2))
        self.assertIn("skipped 20260101T000000Z-test: running, not finished", out)
        state["status"] = "stopped"                                   # and one the operator stopped by hand
        cpl.save_state(run_dir, state)
        self.assertIn("skipped 20260101T000000Z-test: stopped, not finished", self.call("clean")[1])
        self.assertTrue((run_dir / "work").exists())
        code, out, _ = self.call("clean", run_dir.name)
        self.assertEqual((code, len(list(project.glob("*.jsonl")))), (0, 0))
        self.assertIn("removed 2 probe transcripts", out)
        self.assertIn("`resume` cannot continue their warmed sessions: 20260101T000000Z-test (stopped)", out)

    def test_resume_refuses_a_live_worker_and_continues_a_stopped_run(self):
        run_dir, _ = make_run(self.root / "state", gaps="1.5,20")
        state = cpl.load_state(run_dir)
        state["worker"] = {"pid": os.getpid(), "pid_start": cpl.proc_start_ticks(os.getpid())}
        cpl.save_state(run_dir, state)
        code, out, err = self.call("resume", run_dir.name)
        self.assertEqual((code, out), (3, ""))
        self.assertEqual(err.strip(), f"cache-probe resume: run {run_dir.name} already has a worker")
        state["status"] = "stopped"                                 # as a real stop leaves it: the old worker's record
        state["worker"] = {"pid": 999999, "pid_start": "1", "exited_ts": 2}
        cpl.save_state(run_dir, state)
        (run_dir / "STOP").touch()
        # The run measured fake.test. A shell that would send elsewhere does not get to resume it:
        # its warmed sessions would read cold for a reason that has nothing to do with the clock.
        self.environ["ANTHROPIC_BASE_URL"] = "https://other.example"
        with mock.patch.object(cpl, "spawn_worker", return_value=4242) as spawn:
            code, out, err = self.call("resume", run_dir.name)
        self.assertEqual((code, out, spawn.called), (2, "", False))
        self.assertIn("measured fake.test", err)
        self.environ["ANTHROPIC_BASE_URL"] = "https://fake.test/v1"            # the same host: the run continues
        with mock.patch.object(cpl, "spawn_worker", return_value=4242) as spawn:
            code, out, _ = self.call("resume", run_dir.name)
        self.assertEqual((code, out.strip()), (0, f"run {run_dir.name} resumed: worker pid 4242"))
        self.assertEqual(spawn.call_args.args[2], {"default": {}})
        self.assertFalse((run_dir / "STOP").exists())
        self.assertEqual(cpl.load_state(run_dir)["status"], "running")
        # Right after the spawn the worker has not written its record yet. `status` and `wait` must
        # not take that for a worker that is gone, and a second `resume` must not start a second one.
        resumed_at = cpl.load_state(run_dir)["worker_spawned_ts"]
        clock = [resumed_at]

        def advance(seconds):                                        # the worker never comes: time passes
            clock[0] += seconds
        with mock.patch.object(cpl.time, "time", side_effect=lambda: clock[0]), \
                mock.patch.object(cpl.time, "sleep", side_effect=advance):
            self.assertIn("worker: starting", self.call("status", run_dir.name)[1])
            self.assertEqual(self.call("resume", run_dir.name)[0], 3)
            code, out, _ = self.call("wait", run_dir.name)
        self.assertEqual((code, clock[0] - resumed_at), (1, 90.0))   # the whole grace, and the guide says 90 s
        self.assertIn("the worker is gone while the run is still open", out)

    def test_resume_reads_a_knob_masked_by_its_name_back_from_the_environment(self):
        # `CLAUDE_CODE_MAX_OUTPUT_TOKENS` is no secret, but its name says TOKEN, so the run directory
        # keeps only `***`. On resume the value comes from the environment, or the run is refused.
        knob = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
        run_dir, _ = make_run(self.root / "state", gaps="1.5", arms=[("cap", {knob: "32000"})])
        state = cpl.load_state(run_dir)
        state["status"], state["worker"] = "stopped", None
        cpl.save_state(run_dir, state)
        self.environ["ANTHROPIC_BASE_URL"] = "https://fake.test/v1"
        code, out, err = self.call("resume", run_dir.name)
        self.assertEqual((code, out), (2, ""))
        self.assertIn(knob, err)
        self.environ[knob] = "32000"
        with mock.patch.object(cpl, "spawn_worker", return_value=4242) as spawn:
            code, out, _ = self.call("resume", run_dir.name)
        self.assertEqual((code, spawn.call_args.args[2]), (0, {"cap": {knob: "32000"}}))

    def test_spawned_worker_gets_the_arms_and_the_secret_through_its_environment(self):
        run_dir, _ = make_run(self.root / "state", gaps="1.5")
        base = {"PATH": "/bin", "HOME": str(self.root), "ANTHROPIC_AUTH_TOKEN": SECRET}
        with mock.patch.object(cpl.subprocess, "Popen", return_value=mock.Mock(pid=77)) as popen:
            pid = cpl.spawn_worker(run_dir, base, {"1h": {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}}, self.environ)
        self.assertEqual(pid, 77)
        kwargs = popen.call_args.kwargs
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], cpl.subprocess.DEVNULL)
        self.assertEqual(json.loads(kwargs["env"][cpl.ARMS_ENV]), {"1h": {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}})
        self.assertEqual((kwargs["env"]["ANTHROPIC_AUTH_TOKEN"], kwargs["env"]["HOME"]), (SECRET, str(self.root)))
        self.assertEqual((kwargs["env"]["CLAUDE_CONFIG_DIR"], kwargs["env"]["CLAUDE_CACHE_PROBE_DIR"]),
                         (self.environ["CLAUDE_CONFIG_DIR"], self.environ["CLAUDE_CACHE_PROBE_DIR"]))
        self.assertEqual(popen.call_args.args[0][-2:], ["--worker", str(run_dir)])

    def test_foreground_turns_get_the_config_dir_the_worker_reads_from(self):
        # Detached, spawn_worker hands the worker CLAUDE_CONFIG_DIR and the worker's turns inherit
        # it. In the foreground the worker looked under it while the turns, without it, would have
        # written their transcripts to the default directory: every turn pays and is recorded failed.
        self.environ["ANTHROPIC_AUTH_TOKEN"] = SECRET
        made = []

        def world(projects, work_dir):
            made.append(Path(projects))              # where the worker would look for the transcripts
            # … but a fake harness writes only inside the temp dir, whatever the worker answered
            return FakeWorld(self.root / "harness" / "projects", work_dir)
        with mock.patch.object(cpl, "RealWorld", side_effect=world) as factory:
            code, out, err = self.call("run", "--foreground", "--gaps", "1.5", "--claude-bin", "claude")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(made, [self.root / "claude" / "projects"])
        self.assertTrue(all(c["env"].get("CLAUDE_CONFIG_DIR") == str(self.root / "claude")
                            for c in factory.return_value.calls))

    def test_transcripts_verb_on_given_files(self):
        path = write_lines(self.projects / "s.jsonl",
                           [api_request(1, T0), assistant(1, T0 + 1, "m", 50000, 0),
                            api_request(2, T0 + 1300), assistant(2, T0 + 1301, "m", 30, 49970)])
        code, out, err = self.call("transcripts", "--file", str(path))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("20-30m", out)                                    # the request came 21.7 min later
        self.assertRegex(out, r"20-30m +1 +1 +0 +0 +1\.00")
        code, out, _ = self.call("transcripts", "--file", str(path), "--json")
        self.assertEqual((code, json.loads(out)["stats"]["pairs"]), (0, 1))

    def test_the_bucket_table_counts_verdicts_so_one_cold_pair_is_not_rounded_away(self):
        # Seen live: one cold pair among 223 printed as "100% warm, 0% cold".
        path = write_lines(self.projects / "s.jsonl", [
            api_request(1, T0), assistant(1, T0 + 1, "m", 50000, 0),
            api_request(2, T0 + 100), assistant(2, T0 + 101, "m", 50000, 0),     # cold: nothing read back
            api_request(3, T0 + 200), assistant(3, T0 + 201, "m", 30, 49970),    # warm
        ])
        text = cpl.render_transcripts(cpl.analyze_transcripts(self.projects, files=[path]))
        self.assertRegex(text, r"<5m +2 +1 +0 +1 +0\.50")                    # and a true median, not the upper one

    def test_the_bin_is_the_documented_entry_point(self):
        result = subprocess.run([sys.executable, str(_REPO / ".claude" / "bin" / "cache-probe"), "--help"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("transcripts", result.stdout)
        self.assertTrue(os.access(_REPO / ".claude" / "bin" / "cache-probe", os.X_OK))


if __name__ == "__main__":
    unittest.main()
