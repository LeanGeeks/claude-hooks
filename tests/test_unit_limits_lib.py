#!/usr/bin/env python3
"""Unit tests for epic 55-03: ``limits_lib`` and the ``claude-limits`` CLI.

What is pinned:

- paths and identity agree with the status line's ``limits_sampler`` (one set
  of environment names, one set of rules);
- the price table and ``price()``;
- the scanner (architecture 2.2): dedupe by ``message.id``, kinds, token
  classes and variants, the 45-day guard, ``<synthetic>``, worktree projects,
  300 s buckets, incremental and partial-line reads, restart on shrink or a new
  inode, the backfill horizon, the unknown account, housekeeping;
- privacy (architecture 8): a marker planted in every content field and in the
  ``cwd`` prefix reaches neither a bucket row nor a POST body;
- push (2.3): offsets, dirty flags with the version check, failures that lose
  nothing, outbox truncation past 1 MiB, batch limits and the 20-batch cap,
  no relay config, redirects refused, and the token in no log or status;
- ``sync.lock``; pull and the mirror (2.4); status (2.6); the CLI;
- a replay end to end (sampler lines + transcripts -> relay -> mirror);
- performance: a 50 MB transcript set and a no-op sync.

Every fixture is synthetic, in a temp dir. The relay is a fake ``http.server``
on 127.0.0.1:0 with the 55-01 semantics; nothing touches another host, the
real relay or the real HOME.
"""

import calendar
import fcntl
import hashlib
import http.server
import importlib.util
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parent.parent
_HOOKS = _REPO / ".claude" / "hooks"
_SAMPLER = _REPO / ".claude" / "statusline" / "limits_sampler.py"
_CLI = _REPO / ".claude" / "bin" / "claude-limits"
sys.path.insert(0, str(_HOOKS))

_ISOLATED = Path(tempfile.mkdtemp(prefix="limits-lib-test-"))
os.environ.setdefault("CLAUDE_LIMITS_STATE_DIR", str(_ISOLATED / "state-default"))

import limits_lib as ll  # noqa: E402


def _load_sampler():
    spec = importlib.util.spec_from_file_location("limits_sampler_55_03", str(_SAMPLER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


limits_sampler = _load_sampler()


def tearDownModule():
    shutil.rmtree(_ISOLATED, ignore_errors=True)


TOKEN = "tok-limits-SECRET-4b1d9e77"
MARK = "PRIVMARK7q"
ACCOUNT_UUID = "6f1c2d3e-aaaa-bbbb-cccc-0123456789ab"
ACCOUNT = hashlib.sha256(ACCOUNT_UUID.encode()).hexdigest()[:12]
NOW = float(int(time.time()))
BASE = (int(NOW) // 300) * 300 - 6 * 3600   # a 300 s boundary, 6 h ago
DAY = 86400
COUNTS = ll.COUNT_COLS
KEYS = ll.BUCKET_KEY_COLS


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def iso_ms(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".250Z"


def usage(inp=10, out=20, cr=300, w5=0, w1=0, other=0, speed="standard", geo="global", ws=0,
          breakdown=True):
    u = {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": w5 + w1 + other,
        "speed": speed,
        "service_tier": "standard",
        "inference_geo": geo,
        "server_tool_use": {"web_search_requests": ws, "web_fetch_requests": 0},
        "iterations": [{"input_tokens": inp, "output_tokens": out}],
    }
    if breakdown:
        u["cache_creation"] = {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}
    return u


def asst(mid, t, model="claude-opus-5-5", u=None, sidechain=False, cwd="/home/user/work/proj",
         entrypoint="cli", content=None, session="sess-a", **extra):
    rec = {
        "parentUuid": None,
        "isSidechain": sidechain,
        "userType": "external",
        "cwd": cwd,
        "sessionId": session,
        "version": "2.1.335",
        "entrypoint": entrypoint,
        "type": "assistant",
        "uuid": f"u-{mid}-{t}-{random.random()}",
        "timestamp": iso_ms(t),
        "message": {
            "id": mid,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content if content is not None else [{"type": "text", "text": "ok"}],
            "stop_reason": None,
            "usage": u if u is not None else usage(),
        },
    }
    rec.update(extra)
    return rec


def user(t, text, cwd="/home/user/work/proj", session="sess-a"):
    return {"type": "user", "timestamp": iso_ms(t), "cwd": cwd, "sessionId": session,
            "message": {"role": "user", "content": text}}


def sample(n=1, **over):
    d = {
        "sample_id": f"{n:024x}",
        "observed_at": iso(NOW - 600),
        "session_key": "a1b2c3d4e5f6",
        "account": ACCOUNT,
        "fresh": True,
        "changed": False,
        "five_hour_pct": None,
        "five_hour_resets_at": None,
        "seven_day_pct": 41.3,
        "seven_day_resets_at": 1796688000,
        "cc_version": "2.1.335",
    }
    d.update(over)
    return d


# ── The fake relay (55-01 semantics) ──────────────────────────────────────────

_R_HEX24 = re.compile(r"^[0-9a-f]{24}$")
_R_KEY12 = re.compile(r"^([0-9a-f]{12}|unknown)$")
_R_MODEL = re.compile(r"^[A-Za-z0-9._:\-\[\]]{0,64}$")
_R_VARIANT = re.compile(r"^(standard|fast|long)(-us)?$")
_R_ENTRY = re.compile(r"^[a-z0-9_\-]{0,32}$")
_R_MACHINE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
_R_CCV = re.compile(r"^[0-9A-Za-z.+\-]{1,32}$")
_S_REQUIRED = {"sample_id", "observed_at", "session_key", "account", "fresh", "changed"}
_S_OPTIONAL = {"five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at",
               "cc_version"}


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _utc(v):
    try:
        return calendar.timegm(time.strptime(v, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def validate_batch(b):
    """The relay's pydantic rules (relay_server/usage.py), as an error string or None."""
    if not isinstance(b, dict):
        return "body is not an object"
    if set(b) - {"schema", "machine", "samples", "buckets"}:
        return f"extra top-level fields {sorted(set(b) - {'schema', 'machine', 'samples', 'buckets'})}"
    if not _is_int(b.get("schema")) or b.get("schema") != 1:
        return "schema"
    if not isinstance(b.get("machine"), str) or not _R_MACHINE.match(b["machine"]):
        return "machine"
    samples, buckets = b.get("samples", []), b.get("buckets", [])
    if not isinstance(samples, list) or len(samples) > 2000:
        return "samples"
    if not isinstance(buckets, list) or len(buckets) > 5000:
        return "buckets"
    for s in samples:
        if not isinstance(s, dict):
            return "sample not an object"
        if set(s) - _S_REQUIRED - _S_OPTIONAL:
            return f"sample extra fields {sorted(set(s) - _S_REQUIRED - _S_OPTIONAL)}"
        if _S_REQUIRED - set(s):
            return "sample missing fields"
        if not isinstance(s["sample_id"], str) or not _R_HEX24.match(s["sample_id"]):
            return "sample_id"
        t = _utc(s["observed_at"])
        if t is None or t > time.time() + 86400:
            return "observed_at"
        for k in ("session_key", "account"):
            if not isinstance(s[k], str) or not _R_KEY12.match(s[k]):
                return k
        for k in ("fresh", "changed"):
            if not isinstance(s[k], bool):
                return k
        for k in ("five_hour_pct", "seven_day_pct"):
            v = s.get(k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                                  or not 0 <= v <= 100):
                return k
        for k in ("five_hour_resets_at", "seven_day_resets_at"):
            v = s.get(k)
            if v is not None and (not _is_int(v) or not 0 <= v <= 2**62):
                return k
        v = s.get("cc_version")
        if v is not None and (not isinstance(v, str) or not _R_CCV.match(v)):
            return "cc_version"
    for k in buckets:
        if not isinstance(k, dict) or set(k) != set(KEYS + COUNTS):
            return f"bucket fields {sorted(k) if isinstance(k, dict) else k}"
        t = _utc(k["bucket_start"])
        if t is None or t % 300:
            return "bucket_start"
        if not isinstance(k["account"], str) or not _R_KEY12.match(k["account"]):
            return "account"
        if not isinstance(k["model"], str) or not _R_MODEL.match(k["model"]):
            return "model"
        if k["kind"] not in ("main", "subagent"):
            return "kind"
        if not isinstance(k["variant"], str) or not _R_VARIANT.match(k["variant"]):
            return "variant"
        if (not isinstance(k["project"], str) or len(k["project"]) > 128
                or any(c in k["project"] for c in "/\\\x00")):
            return "project"
        if not isinstance(k["entrypoint"], str) or not _R_ENTRY.match(k["entrypoint"]):
            return "entrypoint"
        for c in COUNTS:
            if not _is_int(k[c]) or k[c] < 0:
                return c
    return None


class FakeRelay:
    """POST /v1/usage/batch and GET /v1/usage/export on 127.0.0.1:0, in a thread."""

    def __init__(self, token=TOKEN, label="test-inst"):
        self.token = token
        self.label = label
        self.lock = threading.Lock()
        self.seq = 0
        self.samples = {}
        self.buckets = {}
        self.requests = []
        self.fail_queue = []
        self.fail_if = None
        self.on_batch = None
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, body, headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                relay._handle(self, "POST")

            def do_GET(self):
                relay._handle(self, "GET")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def fail(self, status=500, times=1, body=b'{"detail":"boom"}', headers=None):
        self.fail_queue.extend([(status, body, headers)] * times)

    def posts(self):
        return [r for r in self.requests if r["method"] == "POST"]

    def gets(self):
        return [r for r in self.requests if r["method"] == "GET"]

    def _handle(self, h, method):
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        with self.lock:
            self.requests.append({"method": method, "path": h.path,
                                  "headers": dict(h.headers), "body": body})
            failure = self.fail_queue.pop(0) if self.fail_queue else None
        if h.headers.get("Authorization") != "Bearer " + self.token:
            return h.send(401, {"detail": "invalid token"})
        if failure is not None:
            return h.send(failure[0], failure[1], failure[2])
        parsed = urllib.parse.urlsplit(h.path)
        if method == "POST" and parsed.path == "/v1/usage/batch":
            try:
                payload = json.loads(body)
            except ValueError:
                return h.send(422, {"detail": "invalid json"})
            err = validate_batch(payload)
            if err:
                return h.send(422, {"detail": err})
            if self.fail_if is not None:
                status = self.fail_if(payload)
                if status:
                    return h.send(status, {"detail": "told to fail"})
            if self.on_batch is not None:
                self.on_batch(payload)
            with self.lock:
                return h.send(200, self._write(payload))
        if method == "GET" and parsed.path == "/v1/usage/export":
            q = urllib.parse.parse_qs(parsed.query)
            try:
                after = int(q.get("after_seq", ["0"])[0])
                limit = int(q.get("limit", ["5000"])[0])
            except ValueError:
                return h.send(422, {"detail": "query"})
            with self.lock:
                return h.send(200, self._export(after, limit))
        return h.send(404, {"detail": "not found"})

    def _write(self, req):
        now = iso(time.time())
        acc = dup = up = unch = 0
        for s in req["samples"]:
            if s["sample_id"] in self.samples:
                dup += 1
                continue
            self.seq += 1
            row = {"installation_id": 1, "machine": req["machine"]}
            for k in sorted(_S_REQUIRED | _S_OPTIONAL):
                row[k] = s.get(k)
            row.update(received_at=now, seq=self.seq)
            self.samples[s["sample_id"]] = row
            acc += 1
        for b in req["buckets"]:
            key = (req["machine"],) + tuple(b[k] for k in KEYS)
            old = self.buckets.get(key)
            if old is not None and all(old[c] == b[c] for c in COUNTS):
                unch += 1
                continue
            self.seq += 1
            row = {"installation_id": 1, "machine": req["machine"]}
            row.update({k: b[k] for k in KEYS + COUNTS})
            row.update(updated_at=now, seq=self.seq)
            self.buckets[key] = row
            up += 1
        return {"accepted_samples": acc, "duplicate_samples": dup, "upserted_buckets": up,
                "unchanged_buckets": unch, "seq": self.seq}

    def _export(self, after, limit):
        after = min(max(0, after), 2**62)
        limit = min(max(1, limit), 20000)
        rows = [(r["seq"], "samples", r) for r in self.samples.values() if r["seq"] > after]
        rows += [(r["seq"], "buckets", r) for r in self.buckets.values() if r["seq"] > after]
        rows.sort(key=lambda t: t[0])
        more = len(rows) > limit
        rows = rows[:limit]
        out = {"samples": [], "buckets": []}
        for _, kind, r in rows:
            d = dict(r)
            d["installation_label"] = self.label
            out[kind].append(d)
        out["next_seq"] = rows[-1][0] if rows else after
        out["more"] = more
        return out


def closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


# ── Base case ──────────────────────────────────────────────────────────────────


class LimitsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="case-", dir=str(_ISOLATED)))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.state = self.tmp / "state"
        self.projects = self.tmp / "projects"
        self.projects.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.claude_json = self.tmp / "claude.json"
        self.claude_json.write_text(json.dumps(
            {"oauthAccount": {"accountUuid": ACCOUNT_UUID, "emailAddress": "x@example.invalid"}}))
        self.relay_cfg = self.tmp / "relay.toml"
        self.env = {
            "CLAUDE_LIMITS_STATE_DIR": str(self.state),
            "CLAUDE_LIMITS_PROJECTS_DIR": str(self.projects),
            "CLAUDE_LIMITS_CLAUDE_JSON": str(self.claude_json),
            "CLAUDE_LIMITS_RELAY_CONFIG": str(self.relay_cfg),
            "CLAUDE_LIMITS_MACHINE": "testbox",
            "CLAUDE_LIMITS_CLI": str(self.tmp / "no-such-cli"),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "ccfg"),
            "HOME": str(self.home),   # the shared-install check reads ~/.claude/statusline
        }
        envpatch = patch.dict(os.environ, self.env)
        envpatch.start()
        self.addCleanup(envpatch.stop)

    # relay
    def start_relay(self, **kw):
        relay = FakeRelay(**kw)
        self.addCleanup(relay.close)
        self.write_relay_config(relay.url)
        return relay

    def write_relay_config(self, url, token=TOKEN):
        self.relay_cfg.write_text(
            f'server_url = "{url}"\ninstallation_token = "{token}"\n\n[roles]\nux = "other"\n')

    # transcripts
    def main_path(self, slug="-home-user-work-proj", session="sess-a"):
        d = self.projects / slug
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{session}.jsonl"

    def sub_path(self, slug="-home-user-work-proj", session="sess-a", agent="agent-1"):
        d = self.projects / slug / session / "subagents"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{agent}.jsonl"

    @staticmethod
    def write(path, records, mode="w"):
        with open(path, mode, encoding="utf-8") as f:
            for r in records:
                f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")

    def write_outbox(self, lines, mode="w"):
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.state / "samples.jsonl", mode, encoding="utf-8") as f:
            for line in lines:
                f.write((line if isinstance(line, str) else json.dumps(line)) + "\n")

    def scan(self, **kw):
        return ll.scan(now=kw.pop("now", NOW), **kw)

    def rows(self):
        conn = ll.open_local()
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM buckets ORDER BY " + ", ".join(KEYS))]
        finally:
            conn.close()

    def totals(self, **match):
        out = dict.fromkeys(COUNTS, 0)
        for r in self.rows():
            if all(r[k] == v for k, v in match.items()):
                for c in COUNTS:
                    out[c] += r[c]
        return out

    def meta(self, key):
        conn = ll.open_local()
        try:
            return ll._meta_get(conn, key)
        finally:
            conn.close()

    def run_cli(self, *args, timeout=120):
        env = dict(os.environ)
        env["HOME"] = str(self.home)
        return subprocess.run([sys.executable, str(_CLI), *args], env=env, capture_output=True,
                              text=True, timeout=timeout)


# ── Paths, identity, pricing ──────────────────────────────────────────────────


class TestPathsAndIdentity(LimitsCase):
    def test_overrides(self):
        p = ll.paths()
        self.assertEqual(p.state_dir, str(self.state))
        self.assertEqual(p.projects_dir, str(self.projects))
        self.assertEqual(p.claude_json, str(self.claude_json))
        self.assertEqual(p.relay_config, str(self.relay_cfg))
        self.assertEqual(p.cli, str(self.tmp / "no-such-cli"))
        self.assertEqual(p.local_db, str(self.state / "local.sqlite"))
        self.assertEqual(p.samples, str(self.state / "samples.jsonl"))
        self.assertEqual(p.sync_lock, str(self.state / "sync.lock"))

    def test_defaults_under_home_and_claude_config_dir(self):
        cleared = {k: "" for k in self.env}
        with patch.dict(os.environ, cleared):
            for k in self.env:
                del os.environ[k]
            os.environ["HOME"] = str(self.home)
            p = ll.paths()
            h = str(self.home)
            self.assertEqual(p.state_dir, os.path.join(h, ".local", "state", "claude-limits"))
            self.assertEqual(p.projects_dir, os.path.join(h, ".claude", "projects"))
            self.assertEqual(p.claude_json, os.path.join(h, ".claude.json"))
            self.assertEqual(p.relay_config, os.path.join(h, ".config", "claude-tg-relay", "config.toml"))
            self.assertEqual(p.cli, os.path.join(h, ".claude", "bin", "claude-limits"))
            self.assertEqual(p.statusline_dir, os.path.join(h, ".claude", "statusline"))
            os.environ["CLAUDE_CONFIG_DIR"] = "/cfg"
            p = ll.paths()
            self.assertEqual(p.projects_dir, "/cfg/projects")
            self.assertEqual(p.claude_json, "/cfg/.claude.json")
            self.assertEqual(p.statusline_dir, "/cfg/statusline")

    def test_machine_agrees_with_sampler(self):
        for name in ("h02", "h02.lan", "my host!", "x" * 90, "ünï"):
            with self.subTest(name=name), patch.dict(os.environ, {"CLAUDE_LIMITS_MACHINE": name}):
                self.assertEqual(ll.machine(), limits_sampler._machine())
        self.assertEqual(ll.machine(), "testbox")
        with patch.dict(os.environ, {"CLAUDE_LIMITS_MACHINE": "!!!"}):
            self.assertEqual(ll.machine(), "unknown")

    def test_account_agrees_with_sampler(self):
        self.assertEqual(ll.account(), ACCOUNT)
        self.assertEqual(limits_sampler._account(), ACCOUNT)
        for content in ("{}", '{"oauthAccount": {"accountUuid": 7}}', "not json"):
            with self.subTest(content=content):
                self.claude_json.write_text(content)
                self.assertEqual(ll.account(), "unknown")
                self.assertEqual(limits_sampler._account(), "unknown")
        self.claude_json.unlink()
        self.assertEqual(ll.account(), "unknown")
        self.assertEqual(limits_sampler._account(), "unknown")

    def test_state_dir_agrees_with_sampler(self):
        self.assertEqual(limits_sampler._state_dir(), ll.paths().state_dir)


class TestPricing(unittest.TestCase):
    def test_metadata(self):
        self.assertEqual(ll.PRICING["source"], "https://platform.claude.com/docs/en/about-claude/pricing")
        self.assertEqual(ll.PRICING["retrieved_at"], "2026-12-03")
        self.assertEqual(ll.PRICING["us_multiplier"], 1.1)

    def test_standard_prices_brd_f7(self):
        table = {
            "claude-opus-5-5": (4, 5, 8, 0.20, 20),
            "claude-sonnet-5-5": (2, 2.50, 4, 0.10, 10),
            "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
            "claude-fable-5-2": (8, 10, 16, 0.20, 40),
        }
        for model, prices in table.items():
            got = tuple(ll.price(model, "standard", c) for c in
                        ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output"))
            self.assertEqual(got, prices, model)

    def test_tiers_and_multipliers(self):
        self.assertEqual(ll.price("claude-haiku-5-5", "long", "input"), 0.50)
        self.assertEqual(ll.price("claude-haiku-5-5", "long", "cache_write_1h"), 1.0)
        self.assertEqual(ll.price("claude-haiku-5-5", "long", "output"), 2.50)
        self.assertEqual(ll.price("claude-opus-5-5", "fast", "input"), 8)
        self.assertEqual(ll.price("claude-opus-5-5", "fast", "output"), 40)
        self.assertEqual(ll.price("claude-opus-5-5", "fast", "cache_write_5m"), 10)
        self.assertEqual(ll.price("claude-opus-5-5", "fast", "cache_write_1h"), 16)
        self.assertEqual(ll.price("claude-opus-5-5", "fast", "cache_read"), 0.4)
        self.assertEqual(ll.price("claude-fable-5-2", "fast", "output"), 80)
        self.assertEqual(ll.price("claude-sonnet-5-5", "standard-us", "input"), 2.2)
        self.assertEqual(ll.price("claude-opus-5-5", "fast-us", "output"), 44)
        self.assertEqual(ll.price("claude-haiku-5-5", "long-us", "input"), 0.55)
        self.assertEqual(ll.price("claude-opus-5-5", "standard", "cache_write_other"), 5)
        self.assertEqual(ll.price("claude-opus-5-5", "standard", "web_searches"), 10000)
        self.assertEqual(ll.price("claude-opus-5-5", "standard-us", "web_searches"), 10000)

    def test_unknown_model_variant_or_class(self):
        self.assertIsNone(ll.price("claude-opus-5", "standard", "input"))
        self.assertIsNone(ll.price("gpt-x", "standard", "input"))
        self.assertIsNone(ll.price("claude-sonnet-5-5", "fast", "input"))
        self.assertIsNone(ll.price("claude-sonnet-5-5", "fast", "web_searches"))
        self.assertIsNone(ll.price("claude-opus-5-5", "long", "input"))
        self.assertIsNone(ll.price("claude-opus-5-5", "turbo", "input"))
        self.assertEqual(ll.price("claude-opus-5-5[1m]", "standard", "input"), 4)
        self.assertEqual(ll.price("claude-opus-5-5-20261101", "standard", "input"), 4)
        self.assertIsNone(ll.price("claude-opus-5-55", "standard", "input"))
        with self.assertRaises(ValueError):
            ll.price("claude-opus-5-5", "standard", "tokens")


# ── Scanner ────────────────────────────────────────────────────────────────────


class TestScanner(LimitsCase):
    def test_records_sharing_message_id_count_once(self):
        u = usage(inp=7, out=11, cr=100, w1=50)
        self.write(self.main_path(), [asst("m1", BASE + 1, u=u), asst("m1", BASE + 2, u=u),
                                      asst("m1", BASE + 3, u=u)])
        s = self.scan()
        self.assertEqual(s["messages"], 1)
        t = self.totals()
        self.assertEqual((t["messages"], t["input"], t["output"], t["cache_read"], t["cache_write_1h"]),
                         (1, 7, 11, 100, 50))

    def test_usage_signature_conflicts_counted_but_bucket_unchanged(self):
        u = usage(inp=7, out=11)
        path = self.main_path()
        self.write(path, [asst("m1", BASE + 1, u=u), asst("m1", BASE + 2, u=u)])
        self.scan()
        self.assertIsNone(self.meta("usage_conflicts"))          # identical duplicates: no drift
        self.assertEqual(ll.status(now=NOW)["usage_conflicts"], 0)
        self.assertNotIn("different usage", ll.format_status(ll.status(now=NOW)))
        self.write(path, [asst("m1", BASE + 3, u=usage(inp=7, out=40))], mode="a")   # across scans
        self.write(path, [asst("m2", BASE + 4, u=u), asst("m2", BASE + 5, u=usage(inp=1, out=1))],
                   mode="a")                                                          # same batch
        self.scan()
        self.assertEqual(self.meta("usage_conflicts"), 2)
        t = self.totals()
        self.assertEqual((t["messages"], t["input"], t["output"]), (2, 14, 22))
        st = ll.status(now=NOW)
        self.assertEqual(st["usage_conflicts"], 2)
        self.assertIn("2 repeated records with different usage", ll.format_status(st))

    def test_old_local_sqlite_without_sig_column_is_upgraded(self):
        self.state.mkdir()
        conn = sqlite3.connect(str(self.state / "local.sqlite"))
        conn.execute("CREATE TABLE seen(message_id TEXT PRIMARY KEY, bucket_start INTEGER NOT NULL)")
        conn.execute("INSERT INTO seen VALUES ('m1', %d)" % BASE)
        conn.commit()
        conn.close()
        self.write(self.main_path(), [asst("m1", BASE + 1), asst("m2", BASE + 2)])
        self.assertEqual(self.scan()["messages"], 1)             # m1 known (sig unknown): no conflict
        self.assertIsNone(self.meta("usage_conflicts"))
        self.assertEqual(ll.status(now=NOW)["messages_seen"], 2)

    def test_first_sight_skip_resumes_on_a_line_boundary(self):
        old = self.main_path(session="old")
        whole = json.dumps(asst("o1", NOW - 9 * DAY)) + "\n"
        partial = json.dumps(asst("o2", BASE + 2))
        old.write_text(whole + partial[:30])
        os.utime(old, (NOW - 9 * DAY, NOW - 9 * DAY))
        empty = self.main_path(session="empty")
        empty.write_text("")
        os.utime(empty, (NOW - 9 * DAY, NOW - 9 * DAY))
        self.assertEqual(self.scan()["skipped_backfill"], 2)
        conn = ll.open_local()
        offs = {os.path.basename(r[0]): r[1] for r in conn.execute("SELECT path, offset FROM files")}
        conn.close()
        self.assertEqual((offs["old.jsonl"], offs["empty.jsonl"]), (len(whole), 0))
        self.assertEqual(self.scan()["read"], 0)                  # nothing grew: not reopened
        with open(old, "a") as f:
            f.write(partial[30:] + "\n")
        self.assertEqual(self.scan()["messages"], 1)              # the completed line is not lost
        self.assertEqual(self.totals()["messages"], 1)

    def test_kinds_main_subagent_and_sidechain(self):
        self.write(self.main_path(), [asst("m1", BASE + 1), asst("m2", BASE + 2, sidechain=True)])
        self.write(self.sub_path(), [asst("s1", BASE + 3, sidechain=True),
                                     asst("s2", BASE + 4, sidechain=False)])
        self.scan()
        self.assertEqual(self.totals(kind="main")["messages"], 1)
        self.assertEqual(self.totals(kind="subagent")["messages"], 3)
        conn = ll.open_local()
        kinds = dict(conn.execute("SELECT path, kind FROM files").fetchall())
        conn.close()
        self.assertEqual(sorted(kinds.values()), ["main", "subagent"])

    def test_cache_classes_and_variants(self):
        recs = [
            asst("a", BASE + 1, u=usage(inp=1, out=1, cr=0, w5=100)),
            asst("b", BASE + 2, u=usage(inp=1, out=1, cr=0, w1=200)),
            asst("c", BASE + 3, u=usage(inp=1, out=1, cr=0, other=50, breakdown=False)),
            asst("d", BASE + 4, u=usage(inp=1, out=1, cr=0, w5=100, w1=200, other=100)),
            asst("e", BASE + 5, u=usage(speed="fast", ws=2)),
            asst("f", BASE + 6, u=usage(geo="us")),
            asst("g", BASE + 7, u=usage(speed="fast", geo="us")),
            asst("h", BASE + 8, model="claude-haiku-5-5", u=usage(inp=50_000, cr=50_000, w5=1)),
            asst("i", BASE + 9, model="claude-haiku-5-5", u=usage(inp=100_000, cr=0)),
            asst("j", BASE + 10, model="claude-haiku-5-5", u=usage(inp=200_000, geo="us")),
            asst("k", BASE + 11, model="claude-sonnet-5-5", u=usage(inp=300_000)),
        ]
        self.write(self.main_path(), recs)
        self.scan()
        std = self.totals(model="claude-opus-5-5", variant="standard")
        self.assertEqual((std["messages"], std["cache_write_5m"], std["cache_write_1h"],
                          std["cache_write_other"]), (4, 200, 400, 150))
        self.assertEqual(self.totals(variant="fast")["messages"], 1)
        self.assertEqual(self.totals(variant="fast")["web_searches"], 2)
        self.assertEqual(self.totals(model="claude-opus-5-5", variant="standard-us")["messages"], 1)
        self.assertEqual(self.totals(variant="fast-us")["messages"], 1)
        self.assertEqual(self.totals(model="claude-haiku-5-5", variant="long")["messages"], 1)
        self.assertEqual(self.totals(model="claude-haiku-5-5", variant="standard")["messages"], 1)
        self.assertEqual(self.totals(model="claude-haiku-5-5", variant="long-us")["messages"], 1)
        self.assertEqual(self.totals(model="claude-sonnet-5-5", variant="standard")["messages"], 1)

    def test_synthetic_and_too_old_skipped(self):
        self.write(self.main_path(), [
            asst("syn", BASE + 1, model="<synthetic>"),
            asst("old", NOW - 46 * DAY),
            asst("edge", NOW - 44 * DAY),
            asst("ok", BASE + 2),
            {"type": "assistant", "message": {"id": "nousage", "model": "claude-opus-5-5"},
             "timestamp": iso_ms(BASE)},
            dict(asst("badts", BASE + 3), timestamp="yesterday"),
        ])
        s = self.scan()
        self.assertEqual(s["messages"], 2)
        self.assertEqual(s["old_records"], 1)
        self.assertNotIn("<synthetic>", {r["model"] for r in self.rows()})

    def test_project_and_entrypoint(self):
        self.write(self.main_path(), [
            asst("w", BASE + 1, cwd="/home/u/src/repo/.claude/worktrees/feature-x"),
            asst("ws", BASE + 2, cwd="/home/u/src/repo/.claude/worktrees/feature-x/sub/dir"),
            asst("p", BASE + 3, cwd="/home/u/src/other/"),
            asst("n", BASE + 4, cwd=None, entrypoint=None),
            asst("e", BASE + 5, entrypoint="SDK Py!"),
            asst("m", BASE + 6, model="weird model/x"),
        ])
        self.scan()
        projects = {r["project"] for r in self.rows()}
        self.assertEqual(projects, {"repo", "other", "unknown", "proj"})
        self.assertEqual(self.totals(project="repo")["messages"], 2)
        self.assertEqual({r["entrypoint"] for r in self.rows()}, {"cli", "unknown", "sdkpy"})
        self.assertIn("weirdmodelx", {r["model"] for r in self.rows()})

    def test_project_name_rules(self):
        self.assertEqual(ll.project_name("/a/b/repo"), "repo")
        self.assertEqual(ll.project_name("/a/repo/.claude/worktrees/x"), "repo")
        self.assertEqual(ll.project_name("C:\\work\\proj"), "proj")
        self.assertEqual(ll.project_name("/"), "unknown")
        self.assertEqual(ll.project_name(""), "unknown")
        self.assertEqual(ll.project_name(5), "unknown")
        self.assertEqual(len(ll.project_name("/x/" + "a" * 300)), 128)

    def test_bucket_boundaries_at_300_s(self):
        self.write(self.main_path(), [asst("a", BASE), asst("b", BASE + 299.9),
                                      asst("c", BASE + 300), asst("d", BASE - 0.5)])
        self.scan()
        starts = {r["bucket_start"]: r["messages"] for r in self.rows()}
        self.assertEqual(starts, {BASE - 300: 1, BASE: 2, BASE + 300: 1})

    def test_append_only_and_partial_line(self):
        path = self.main_path()
        self.write(path, [asst("m1", BASE + 1), asst("m2", BASE + 2)])
        self.assertEqual(self.scan()["messages"], 2)
        self.assertEqual(self.scan()["read"], 0)              # nothing new: not even opened
        self.write(path, [asst("m2", BASE + 3), asst("m3", BASE + 4)], mode="a")
        self.assertEqual(self.scan()["messages"], 1)
        partial = json.dumps(asst("m4", BASE + 5))
        with open(path, "a") as f:
            f.write(partial[:40])
        self.assertEqual(self.scan()["messages"], 0)
        with open(path, "a") as f:
            f.write(partial[40:])
        self.assertEqual(self.scan()["messages"], 0)          # complete JSON, no newline yet
        with open(path, "a") as f:
            f.write("\n")
        self.assertEqual(self.scan()["messages"], 1)
        # A complete line and a partial one in the same read: only the first counts now.
        partial = json.dumps(asst("m6", BASE + 7))
        with open(path, "a") as f:
            f.write(json.dumps(asst("m5", BASE + 6)) + "\n" + partial[:50])
        self.assertEqual(self.scan()["messages"], 1)
        with open(path, "a") as f:
            f.write(partial[50:] + "\n")
        self.assertEqual(self.scan()["messages"], 1)
        self.assertEqual(self.totals()["messages"], 6)
        conn = ll.open_local()
        offset = conn.execute("SELECT offset FROM files").fetchone()[0]
        conn.close()
        self.assertEqual(offset, path.stat().st_size)

    def test_truncated_or_replaced_file_rescanned_without_double_count(self):
        path = self.main_path()
        big = [{"type": "text", "text": "z" * 5000}]
        self.write(path, [asst("m1", BASE + 1, content=big), asst("m2", BASE + 2, content=big)])
        self.assertEqual(self.scan()["messages"], 2)
        # Shrunk in place: same inode, size < offset.
        self.write(path, [asst("m1", BASE + 1), asst("m3", BASE + 3)])
        s = self.scan()
        self.assertEqual((s["restarted"], s["messages"]), (1, 1))
        # Replaced by a new inode, longer than the old offset.
        tmp = path.with_suffix(".tmp")
        self.write(tmp, [asst("m1", BASE + 1, content=big), asst("m2", BASE + 2, content=big),
                         asst("m3", BASE + 3, content=big), asst("m4", BASE + 4)])
        os.replace(tmp, path)
        s = self.scan()
        self.assertEqual((s["restarted"], s["messages"]), (1, 1))
        self.assertEqual(self.totals()["messages"], 4)

    def test_backfill_horizon(self):
        old = self.main_path(session="old")
        self.write(old, [asst("o1", NOW - 9 * DAY)])
        os.utime(old, (NOW - 9 * DAY, NOW - 9 * DAY))
        self.write(self.main_path(session="new"), [asst("n1", BASE + 1)])
        s = self.scan()
        self.assertEqual((s["messages"], s["tracked"], s["skipped_backfill"]), (1, 2, 1))
        self.write(old, [asst("o2", BASE + 2)], mode="a")    # a later append is scanned
        s = self.scan()
        self.assertEqual((s["messages"], s["skipped_backfill"]), (1, 0))
        self.assertEqual(self.totals()["messages"], 2)
        conn = ll.open_local()
        self.assertIsNone(conn.execute("SELECT 1 FROM seen WHERE message_id = 'o1'").fetchone())
        conn.close()

    def test_backfill_days_override(self):
        old = self.main_path(session="old")
        self.write(old, [asst("o1", NOW - 9 * DAY)])
        os.utime(old, (NOW - 9 * DAY, NOW - 9 * DAY))
        s = self.scan(backfill_days=10)
        self.assertEqual((s["messages"], s["skipped_backfill"]), (1, 0))

    def test_account_unknown_without_account_file(self):
        self.claude_json.unlink()
        self.write(self.main_path(), [asst("m1", BASE)])
        self.scan()
        self.assertEqual({r["account"] for r in self.rows()}, {"unknown"})

    def test_account_at_scan_time(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.scan()
        self.assertEqual({r["account"] for r in self.rows()}, {ACCOUNT})

    def test_versions_and_dirty(self):
        path = self.main_path()
        self.write(path, [asst("m1", BASE + 1)])
        self.scan()
        r = self.rows()[0]
        self.assertEqual((r["version"], r["dirty"]), (1, 1))
        self.write(self.main_path(session="b"), [asst("m2", BASE + 2, session="b")])
        self.scan()
        r = self.rows()[0]
        self.assertEqual((r["messages"], r["version"], r["dirty"]), (2, 2, 1))

    def test_housekeeping(self):
        path = self.main_path()
        self.write(path, [asst("m1", BASE)])
        conn = ll.open_local()
        old_b = int((NOW - 46 * DAY) // 300) * 300
        recent_b = int((NOW - 44 * DAY) // 300) * 300
        conn.executemany("INSERT INTO seen(message_id, bucket_start) VALUES (?, ?)", [("old", old_b), ("recent", recent_b)])
        conn.commit()
        conn.close()
        sessions = self.state / "sessions"
        sessions.mkdir()
        (sessions / "aaaaaaaaaaaa.json").write_text("{}")
        (sessions / "bbbbbbbbbbbb.json").write_text("{}")
        os.utime(sessions / "aaaaaaaaaaaa.json", (NOW - 4 * DAY, NOW - 4 * DAY))
        os.utime(sessions / "bbbbbbbbbbbb.json", (NOW - 1 * DAY, NOW - 1 * DAY))
        self.scan()
        conn = ll.open_local()
        ids = {r[0] for r in conn.execute("SELECT message_id FROM seen")}
        conn.close()
        self.assertEqual(ids, {"recent", "m1"})
        self.assertEqual(sorted(p.name for p in sessions.iterdir()), ["bbbbbbbbbbbb.json"])
        path.unlink()
        s = self.scan()
        self.assertEqual((s["removed"], s["tracked"]), (1, 0))
        self.assertEqual(self.totals()["messages"], 1)       # forgetting a file keeps its counts

    def test_missing_root_forgets_nothing(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.scan()
        with patch.dict(os.environ, {"CLAUDE_LIMITS_PROJECTS_DIR": str(self.tmp / "gone")}):
            s = self.scan()
        # Rev 3: the default root is registered, so it is still scanned and kept.
        self.assertEqual((s["files"], s["tracked"], s["removed"]), (1, 1, 0))

    def test_ignores_other_files(self):
        d = self.projects / "-p"
        (d / "sess" / "tool-results").mkdir(parents=True)
        self.write(d / "sess" / "tool-results" / "x.jsonl", [asst("t1", BASE)])
        self.write(d / "notes.txt", [asst("t2", BASE)])
        self.write(self.projects / "-p" / ".hidden.jsonl", [asst("t3", BASE)])
        self.write(d / "ok.jsonl", [asst("t4", BASE)])
        s = self.scan()
        self.assertEqual((s["files"], s["messages"]), (1, 1))

    def test_first_scan_wall_time_is_logged(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.scan()
        log = (self.state / "sync.log").read_text()
        self.assertIn("first scan (backfill 8 d)", log)
        self.scan()
        self.assertEqual(log, (self.state / "sync.log").read_text())   # errors only afterwards


# ── Privacy (architecture 8) ──────────────────────────────────────────────────


class TestSeveralRoots(LimitsCase):
    """Architecture 2.7 (rev 3, 55-08): more than one config dir."""

    UUID_B = "b2b2b2b2-0000-1111-2222-333333333333"
    ACCOUNT_B = hashlib.sha256(UUID_B.encode()).hexdigest()[:12]

    def setUp(self):
        super().setUp()
        self.b_projects = self.tmp / "B" / "projects"
        self.b_projects.mkdir(parents=True)
        self.b_json = self.tmp / "B" / ".claude.json"
        self.b_json.write_text(json.dumps({"oauthAccount": {"accountUuid": self.UUID_B}}))

    def env_b(self):
        return patch.dict(os.environ, {"CLAUDE_LIMITS_PROJECTS_DIR": str(self.b_projects),
                                       "CLAUDE_LIMITS_CLAUDE_JSON": str(self.b_json)})

    def register_b(self, last_seen=None):
        with self.env_b():
            self.assertTrue(ll.register_root(NOW if last_seen is None else last_seen))

    def b_path(self, slug="-home-user-work-b", session="sess-b"):
        d = self.b_projects / slug
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{session}.jsonl"

    def tracked(self):
        conn = ll.open_local()
        try:
            return sorted(r[0] for r in conn.execute("SELECT path FROM files"))
        finally:
            conn.close()

    # registry helpers

    def test_registry_missing_or_corrupt_reads_empty(self):
        self.assertEqual(ll.read_roots(), [])
        self.state.mkdir(parents=True, exist_ok=True)
        for junk in ("\x00junk", "[]", '{"roots": 3}', '{"roots": [{"projects_dir": 1}]}'):
            (self.state / "roots.json").write_text(junk)
            self.assertEqual(ll.read_roots(), [], junk)
        # ... and the next registration rewrites it.
        self.assertTrue(ll.register_root(NOW))
        self.assertEqual([r["projects_dir"] for r in ll.read_roots()], [str(self.projects)])

    def test_register_root_blocks_while_samples_lock_is_held(self):
        # The registry write is under samples.lock (2.7): hold the lock from
        # another fd; register_root must wait for it and write after release.
        self.state.mkdir(parents=True, exist_ok=True)
        done = threading.Event()
        result = []

        def run():
            result.append(ll.register_root(NOW))
            done.set()

        with ll._FileLock(str(self.state / "samples.lock")):
            t = threading.Thread(target=run, daemon=True)
            t.start()
            self.assertFalse(done.wait(0.4), "register_root ran without samples.lock")
            self.assertEqual(ll.read_roots(), [])
        self.assertTrue(done.wait(10))
        t.join(10)
        self.assertEqual(result, [True])
        self.assertEqual([r["projects_dir"] for r in ll.read_roots()], [str(self.projects)])

    def test_register_root_rereads_the_registry_inside_the_lock(self):
        # A pair another writer adds between the pre-lock read and the locked
        # write must survive: the write uses a fresh read, not the snapshot.
        other = {"projects_dir": str(self.b_projects), "account_file": str(self.b_json),
                 "last_seen": NOW}
        real_read = ll.read_roots
        calls = []

        def racing_read(p=None):
            snapshot = real_read(p) if p is not None else real_read()
            calls.append(1)
            if len(calls) == 1:
                # the concurrent writer lands right after our first (stale) read
                self.state.mkdir(parents=True, exist_ok=True)
                ll._write_roots(p or ll.paths(), snapshot + [other])
            return snapshot

        with patch.object(ll, "read_roots", racing_read):
            self.assertTrue(ll.register_root(NOW))
        self.assertGreaterEqual(len(calls), 2)
        dirs = sorted(r["projects_dir"] for r in real_read())
        self.assertEqual(dirs, sorted([str(self.projects), str(self.b_projects)]))

    def test_register_rule_one_day_and_back_to_back_pairs(self):
        self.assertTrue(ll.register_root(NOW))
        self.assertFalse(ll.register_root(NOW + DAY - 1))
        self.assertTrue(ll.register_root(NOW + DAY + 1))
        self.assertEqual(ll.read_roots()[0]["last_seen"], NOW + DAY + 1)
        self.register_b(NOW + DAY + 2)
        self.assertEqual(len(ll.read_roots()), 2)

    def test_sampler_and_lib_share_one_format(self):
        # The sampler cannot import the lib: each reads what the other wrote.
        limits_sampler.observe({"session_id": "s"}, "claude", "subscription", now=NOW)
        mine = ll.read_roots()
        self.assertEqual([(r["projects_dir"], r["account_file"]) for r in mine],
                         [(str(self.projects), str(self.claude_json))])
        with self.env_b():
            self.assertTrue(ll.register_root(NOW))
        raw = json.loads((self.state / "roots.json").read_text())
        self.assertEqual(limits_sampler._roots_list(raw), ll._roots_list(raw))
        self.assertEqual(len(limits_sampler._roots_list(raw)), 2)
        # The sampler leaves the lib's entry alone and does not rewrite a fresh pair.
        before = (self.state / "roots.json").read_bytes()
        limits_sampler.observe({"session_id": "s"}, "claude", "subscription", now=NOW + 5)
        self.assertEqual((self.state / "roots.json").read_bytes(), before)

    def test_sampler_registers_the_same_pair_the_lib_would(self):
        with self.env_b():
            limits_sampler.observe({"session_id": "s"}, "claude", "subscription", now=NOW)
            self.assertFalse(ll.register_root(NOW + 1))   # already there: no write

    def test_scan_registers_its_own_pair(self):
        self.scan()
        self.assertEqual([(r["projects_dir"], r["account_file"]) for r in ll.read_roots()],
                         [(str(self.projects), str(self.claude_json))])

    # scan

    def test_two_roots_tag_each_roots_account(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.write(self.b_path(), [asst("b1", BASE), asst("b2", BASE + 300)])
        self.register_b()
        s = self.scan()
        self.assertEqual(s["roots"], 2)
        self.assertEqual(self.totals(account=ACCOUNT)["messages"], 1)
        self.assertEqual(self.totals(account=self.ACCOUNT_B)["messages"], 2)
        self.assertIn("2 transcript roots", ll.format_scan(s))

    def test_scan_from_the_other_root_does_not_forget_the_default_root(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.write(self.b_path(), [asst("b1", BASE)])
        self.scan()                                  # default: registers itself
        with self.env_b():
            s = self.scan()                          # a sync started by the B session
        self.assertEqual(s["removed"], 0)
        self.assertEqual(s["tracked"], 2)
        again = self.scan()                          # next default scan
        self.assertEqual((again["new"], again["read"], again["messages"], again["removed"]),
                         (0, 0, 0, 0))
        self.assertEqual(self.totals()["messages"], 2)

    def test_unlistable_root_forgets_nothing(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.write(self.b_path(), [asst("b1", BASE)])
        self.register_b()
        self.scan()
        shutil.rmtree(self.b_projects)
        s = self.scan()
        self.assertEqual(s["removed"], 0)
        self.assertEqual(len(self.tracked()), 2)
        # The listable root still forgets its own vanished file.
        self.main_path().unlink()
        s = self.scan()
        self.assertEqual(s["removed"], 1)
        self.assertEqual(len(self.tracked()), 1)

    def test_file_under_no_current_root_is_forgotten(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.scan()
        conn = ll.open_local()
        conn.execute("INSERT INTO files(path, dev, ino, size, offset, mtime, kind, skipped)"
                     " VALUES (?, 1, 1, 0, 0, 0, 'main', 0)", ("/nowhere/p/x.jsonl",))
        conn.commit()
        conn.close()
        s = self.scan()
        self.assertEqual(s["removed"], 1)
        self.assertEqual(len(self.tracked()), 1)

    def test_symlinked_projects_are_scanned_once(self):
        self.write(self.main_path(), [asst("m1", BASE), asst("m2", BASE + 300)])
        shutil.rmtree(self.b_projects)
        os.symlink(self.projects, self.b_projects)
        self.register_b()
        s = self.scan()
        self.assertEqual(s["roots"], 1)
        self.assertEqual(self.totals()["messages"], 2)
        self.assertEqual(len(self.tracked()), 1)
        # The smallest projects_dir string is kept, whoever started the sync.
        kept = min(str(self.projects), str(self.b_projects))
        self.assertTrue(all(t.startswith(kept) for t in self.tracked()))
        with self.env_b():
            self.scan()
        self.assertEqual(self.totals()["messages"], 2)
        self.assertEqual(len(self.tracked()), 1)

    def test_status_warns_when_shared_transcripts_have_two_accounts(self):
        shutil.rmtree(self.b_projects)
        os.symlink(self.projects, self.b_projects)
        self.register_b()
        self.scan()
        st = ll.status(now=NOW)
        self.assertEqual(len(st["roots"]), 1)
        self.assertTrue(st["roots_warning"])
        self.assertIn("warning", ll.format_status(st))
        # Same account on both: no warning.
        self.b_json.write_text(self.claude_json.read_text())
        self.assertIsNone(ll.status(now=NOW)["roots_warning"])

    def test_expired_registry_entry_is_dropped_and_not_scanned(self):
        self.write(self.b_path(), [asst("b1", BASE)])
        self.register_b(NOW - (ll.RETENTION_DAYS + 1) * DAY)
        s = self.scan()
        self.assertEqual(s["roots"], 1)
        self.assertEqual(self.tracked(), [])
        self.assertEqual([r["projects_dir"] for r in ll.read_roots()], [str(self.projects)])
        # An entry just inside the window is kept and scanned.
        self.register_b(NOW - (ll.RETENTION_DAYS - 1) * DAY)
        s = self.scan()
        self.assertEqual(s["roots"], 2)
        self.assertEqual(len(self.tracked()), 1)

    # status

    def test_status_lists_roots_with_accounts_and_counts(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.write(self.b_path(), [asst("b1", BASE)])
        self.write(self.b_path(session="sess-b2"), [asst("b2", BASE)])
        self.register_b()
        self.scan()
        st = ll.status(now=NOW)
        by_dir = {r["projects_dir"]: r for r in st["roots"]}
        self.assertEqual(by_dir[str(self.projects)],
                         {"projects_dir": str(self.projects), "account": ACCOUNT, "files_tracked": 1})
        self.assertEqual(by_dir[str(self.b_projects)],
                         {"projects_dir": str(self.b_projects), "account": self.ACCOUNT_B,
                          "files_tracked": 2})
        self.assertIsNone(st["roots_warning"])
        self.assertEqual(st["files_tracked"], 3)
        self.assertEqual(st["account"], ACCOUNT)
        self.assertEqual(st["projects_dir"], str(self.projects))
        text = ll.format_status(st)
        self.assertEqual(sum(1 for line in text.splitlines() if line.startswith("transcripts")), 2)
        self.assertIn(self.ACCOUNT_B, text)

    def test_status_before_any_scan_lists_own_root(self):
        st = ll.status(now=NOW)
        self.assertEqual([r["projects_dir"] for r in st["roots"]], [str(self.projects)])
        self.assertFalse((self.state / "roots.json").exists())   # status creates nothing

    def test_sampler_installed_for_the_shared_install(self):
        shared = self.home / ".claude" / "statusline"
        shared.mkdir(parents=True)
        (shared / "statusline.py").write_text("")
        self.assertFalse(ll.status(now=NOW)["sampler_installed"])
        (shared / "limits_sampler.py").write_text("")
        # CLAUDE_CONFIG_DIR is ccfg, which has no statusline of its own.
        self.assertFalse((self.tmp / "ccfg" / "statusline").exists())
        self.assertTrue(ll.status(now=NOW)["sampler_installed"])

    # privacy

    def test_no_root_path_reaches_a_pushed_sample_or_bucket(self):
        relay = self.start_relay()
        self.write(self.main_path(), [asst("m1", BASE)])
        self.write(self.b_path(), [asst("b1", BASE)])
        self.register_b()
        self.write_outbox([sample(1)])
        self.scan()
        res = ll.push(now=NOW)
        self.assertEqual(res["result"], "ok", res)
        bodies = [r["body"] for r in relay.posts()]
        self.assertTrue(bodies)
        for b in bodies:
            for needle in (str(self.projects), str(self.b_projects), str(self.tmp),
                           str(self.claude_json), str(self.b_json)):
                self.assertNotIn(needle.encode(), b)
        conn = ll.open_local()
        dump = json.dumps([conn.execute(f"SELECT * FROM {t}").fetchall()
                           for t in ("seen", "meta", "buckets")])
        conn.close()
        self.assertNotIn(str(self.b_projects), dump)


class TestPrivacy(LimitsCase):
    def test_marker_never_reaches_buckets_or_post_bodies(self):
        relay = self.start_relay()
        cwd = f"/home/{MARK}/work/proj"
        slug = f"-home-{MARK}-work-proj"
        content = [
            {"type": "text", "text": f"assistant says {MARK}"},
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": f"echo {MARK}"}},
            {"type": "thinking", "thinking": f"thinking about {MARK}"},
        ]
        main = self.main_path(slug=slug)
        self.write(main, [
            user(BASE, f"prompt with {MARK}", cwd=cwd),
            asst("m1", BASE + 1, cwd=cwd, content=content, gitBranch=MARK, slug=MARK),
            {"type": "user", "timestamp": iso_ms(BASE + 2), "cwd": cwd,
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "toolu_1", "content": f"{MARK} output"}]},
             "toolUseResult": {"stdout": MARK}},
            {"type": "api-request", "timestamp": iso_ms(BASE + 3),
             "request": {"messages": [{"role": "assistant", "content": MARK}]}},
            {"type": "api-request-blob", "blob": f'"assistant" {MARK}'},
            {"type": "attachment", "content": f'"assistant" {MARK}'},
            {"type": "cost-state", "note": f'"assistant" {MARK}'},
            f'{{"type": "assistant", broken json {MARK}',
        ])
        self.write(self.sub_path(slug=slug), [
            asst("s1", BASE + 4, cwd=cwd, sidechain=True, content=content)])
        self.write_outbox([sample(1)])
        self.scan()
        res = ll.push(now=NOW)
        self.assertEqual(res["result"], "ok", res)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        for r in rows:
            self.assertNotIn(MARK, json.dumps(r))
            self.assertEqual(r["project"], "proj")
        bodies = [r["body"] for r in relay.posts()]
        self.assertTrue(bodies)
        for b in bodies:
            self.assertNotIn(MARK.encode(), b)
        self.assertTrue(any(b'"project":"proj"' in b for b in bodies))
        # Bucket items carry exactly the section 4.2 fields.
        for b in bodies:
            for item in json.loads(b)["buckets"]:
                self.assertEqual(list(item), list(KEYS + COUNTS))
        conn = ll.open_local()
        for table in ("seen", "meta", "buckets"):
            dump = json.dumps(conn.execute(f"SELECT * FROM {table}").fetchall())
            self.assertNotIn(MARK, dump, table)
        conn.close()


# ── Push ───────────────────────────────────────────────────────────────────────


class TestPush(LimitsCase):
    def _transcripts(self):
        self.write(self.main_path(), [asst("m1", BASE + 1), asst("m2", BASE + 301)])

    def test_samples_and_buckets_arrive(self):
        relay = self.start_relay()
        self._transcripts()
        self.write_outbox([sample(1), sample(2)])
        self.scan()
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["samples_sent"], res["buckets_sent"]), ("ok", 2, 2))
        self.assertEqual(len(relay.samples), 2)
        self.assertEqual(len(relay.buckets), 2)
        outbox_size = (self.state / "samples.jsonl").stat().st_size
        self.assertGreater(outbox_size, 0)                  # under 1 MiB: sent, not truncated
        self.assertEqual(self.meta("spool_offset"), outbox_size)
        self.assertEqual({r["dirty"] for r in self.rows()}, {0})
        for r in relay.posts():
            self.assertEqual(r["headers"]["Authorization"], "Bearer " + TOKEN)
            body = json.loads(r["body"])
            self.assertEqual((body["schema"], body["machine"]), (1, "testbox"))
        posted = sorted(relay.buckets.values(), key=lambda r: r["bucket_start"])
        self.assertEqual([b["bucket_start"] for b in posted], [iso(BASE), iso(BASE + 300)])
        # Nothing pending: a second push sends nothing at all.
        n = len(relay.requests)
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["batches"], len(relay.requests)), ("ok", 0, n))

    def test_bearer_not_sent_over_plain_http_to_a_remote_host(self):
        self._transcripts()
        self.write_outbox([sample(1)])
        self.scan()
        self.write_relay_config("http://relay.example.invalid:8000")
        with patch.object(ll, "_OPENER") as opener:
            res = ll.push(now=NOW)
            self.assertEqual((res["result"], res["ok"], res["error"]), ("error", False, "insecure_relay_url"))
            pulled = ll.pull(now=NOW)
            self.assertEqual((pulled["result"], pulled["error"]), ("error", "insecure_relay_url"))
            opener.open.assert_not_called()
        self.assertEqual(self.meta("last_error"), "insecure_relay_url")
        st = ll.status(now=NOW)
        self.assertEqual(st["last_error"]["message"], "insecure_relay_url")
        self.assertEqual(st["mirror"]["last_pull_error"], "insecure_relay_url")
        self.assertEqual({r["dirty"] for r in self.rows()}, {1})   # still queued
        # Look-alike hosts: refused for push and pull, nothing sent.
        for bad in ("http://localhost.evil.com", "http://127.0.0.1.nip.io",
                    "http://127.0.0.1@evil.com/", "http://evil.com#@127.0.0.1"):
            with self.subTest(url=bad):
                self.write_relay_config(bad)
                with patch.object(ll, "_OPENER") as opener:
                    res = ll.push(now=NOW)
                    self.assertEqual((res["result"], res["error"]), ("error", "insecure_relay_url"))
                    pulled = ll.pull(now=NOW)
                    self.assertEqual((pulled["result"], pulled["error"]), ("error", "insecure_relay_url"))
                    opener.open.assert_not_called()
        self.assertTrue(ll._insecure_url("http://10.0.0.5"))
        for ok in ("https://relay.example.invalid", "http://127.0.0.1:1", "http://localhost:1",
                   "http://[::1]:1"):
            self.assertFalse(ll._insecure_url(ok), ok)

    def test_http_loopback_relay_still_works(self):
        relay = self.start_relay()
        self._transcripts()
        self.scan()
        self.assertEqual(ll.push(now=NOW)["result"], "ok")
        self.assertEqual(len(relay.buckets), 2)

    def test_500_loses_nothing_and_next_push_resends(self):
        relay = self.start_relay()
        self._transcripts()
        self.write_outbox([sample(1)])
        self.scan()
        relay.fail(500)
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["ok"]), ("error", False))
        self.assertIn("HTTP 500", res["error"])
        self.assertEqual(self.meta("spool_offset"), None)
        self.assertEqual({r["dirty"] for r in self.rows()}, {1})
        self.assertEqual(self.meta("last_push_result"), "error")
        self.assertIn("HTTP 500", self.meta("last_error"))
        res = ll.push(now=NOW)
        self.assertEqual(res["result"], "ok")
        self.assertEqual((len(relay.samples), len(relay.buckets)), (1, 2))
        self.assertEqual({r["dirty"] for r in self.rows()}, {0})

    def test_500_on_buckets_keeps_buckets_dirty(self):
        relay = self.start_relay()
        self._transcripts()
        self.write_outbox([sample(1)])
        self.scan()
        relay.fail_if = lambda payload: 503 if payload["buckets"] else None
        res = ll.push(now=NOW)
        self.assertEqual(res["result"], "error")
        self.assertEqual(len(relay.samples), 1)
        self.assertEqual(self.meta("spool_offset"), (self.state / "samples.jsonl").stat().st_size)
        self.assertEqual({r["dirty"] for r in self.rows()}, {1})
        relay.fail_if = None
        self.assertEqual(ll.push(now=NOW)["result"], "ok")
        self.assertEqual(len(relay.buckets), 2)

    def test_connection_refused_then_resend(self):
        relay = FakeRelay()
        self.addCleanup(relay.close)
        self.write_relay_config(closed_port_url())
        self._transcripts()
        self.write_outbox([sample(1)])
        self.scan()
        res = ll.push(now=NOW)
        self.assertEqual(res["result"], "error")
        self.assertIn("network error", res["error"])
        self.assertEqual({r["dirty"] for r in self.rows()}, {1})
        self.write_relay_config(relay.url)
        self.assertEqual(ll.push(now=NOW)["result"], "ok")
        self.assertEqual((len(relay.samples), len(relay.buckets)), (1, 2))

    def test_bucket_modified_between_read_and_ack_stays_dirty(self):
        relay = self.start_relay()
        path = self.main_path()
        self.write(path, [asst("m1", BASE + 10)])
        self.scan()
        fired = []

        def modify(payload):
            if payload["buckets"] and not fired:
                fired.append(True)
                self.write(path, [asst("m2", BASE + 20)], mode="a")
                ll.scan(now=NOW)
        relay.on_batch = modify
        res = ll.push(now=NOW, max_batches=1)
        self.assertTrue(fired)
        self.assertEqual(res["result"], "partial")
        r = self.rows()[0]
        self.assertEqual((r["messages"], r["version"], r["dirty"]), (2, 2, 1))
        self.assertEqual(list(relay.buckets.values())[0]["messages"], 1)
        self.assertEqual(ll.push(now=NOW)["result"], "ok")
        self.assertEqual(self.rows()[0]["dirty"], 0)
        self.assertEqual(list(relay.buckets.values())[0]["messages"], 2)

    def _fill_outbox_past_1mib(self):
        lines, n = [], 0
        size = 0
        while size <= int(1.1 * (1 << 20)):
            line = json.dumps(sample(n, observed_at=iso(NOW - 3600 + n % 3000)), separators=(",", ":"))
            lines.append(line)
            size += len(line) + 1
            n += 1
        self.write_outbox(lines)
        return n

    def test_outbox_truncated_past_1mib(self):
        relay = self.start_relay()
        n = self._fill_outbox_past_1mib()
        outbox = self.state / "samples.jsonl"
        ino = outbox.stat().st_ino
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["samples_sent"]), ("ok", n))
        self.assertEqual([len(json.loads(r["body"])["samples"]) for r in relay.posts()],
                         [2000] * (n // 2000) + ([n % 2000] if n % 2000 else []))
        self.assertEqual(outbox.stat().st_size, 0)
        self.assertEqual(outbox.stat().st_ino, ino)          # truncated in place, not replaced
        self.assertEqual(self.meta("spool_offset"), 0)
        self.assertEqual(len(relay.samples), n)
        self.write_outbox([sample(10**6)], mode="a")
        self.assertEqual(ll.push(now=NOW)["samples_sent"], 1)
        self.assertEqual(len(relay.samples), n + 1)

    def test_no_truncation_while_a_line_is_pending(self):
        self.start_relay()
        self._fill_outbox_past_1mib()
        outbox = self.state / "samples.jsonl"
        partial = json.dumps(sample(10**7))
        with open(outbox, "a") as f:
            f.write(partial[:30])
        ll.push(now=NOW)
        size = outbox.stat().st_size
        self.assertGreater(size, 1 << 20)
        self.assertEqual(self.meta("spool_offset"), size - 30)
        with open(outbox, "a") as f:
            f.write(partial[30:] + "\n")
        self.assertEqual(ll.push(now=NOW)["samples_sent"], 1)
        self.assertEqual(outbox.stat().st_size, 0)

    def test_outbox_replaced_or_shrunk_restarts_at_zero(self):
        relay = self.start_relay()
        self.write_outbox([sample(1), sample(2)])
        ll.push(now=NOW)
        outbox = self.state / "samples.jsonl"
        tmp = self.state / "x.tmp"
        tmp.write_text(json.dumps(sample(3)) + "\n" + json.dumps(sample(4)) + "\n"
                       + json.dumps(sample(5)) + "\n")
        os.replace(tmp, outbox)                               # a new inode, longer than the offset
        self.assertEqual(ll.push(now=NOW)["samples_sent"], 3)
        self.write_outbox([sample(6)])                        # shrunk in place
        self.assertEqual(ll.push(now=NOW)["samples_sent"], 1)
        self.assertEqual(len(relay.samples), 6)

    def test_no_relay_config_keeps_everything_queued(self):
        self._transcripts()
        self.write_outbox([sample(1)])
        self.scan()
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["ok"]), ("no_relay", False))
        self.assertIn("no relay config", res["error"])
        self.assertIsNone(self.meta("spool_offset"))
        self.assertEqual({r["dirty"] for r in self.rows()}, {1})
        st = ll.status(now=NOW)
        self.assertEqual(st["last_push"]["result"], "no_relay")
        self.assertFalse(st["relay"]["configured"])
        self.assertEqual(st["outbox"]["lines"], 1)
        self.assertIn("no_relay", ll.format_status(st))
        self.assertIn("not configured", ll.format_status(st))
        for bad in ('server_url = "http://x"\n', 'installation_token = "t"\n', "not toml [",
                    'server_url = "ftp://x"\ninstallation_token = "t"\n'):
            with self.subTest(config=bad):
                self.relay_cfg.write_text(bad)
                self.assertEqual(ll.push(now=NOW)["result"], "no_relay")

    def test_malformed_outbox_lines_are_skipped_and_counted(self):
        relay = self.start_relay()
        self.write_outbox([
            "not json",
            sample(1),
            dict(sample(2), extra_field="x", prompt=MARK),
            sample(3, sample_id="xyz"),
            sample(4, seven_day_pct=101),
            sample(5, seven_day_pct=True),
            sample(6, observed_at=iso(NOW + 2 * DAY)),
            sample(7, cc_version="2.1.335 (beta)"),
            sample(8, fresh="yes"),
            sample(9, seven_day_resets_at=1.5),
            "",
            "[1, 2]",
        ])
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["samples_sent"], res["malformed_samples"]), ("ok", 3, 8))
        self.assertEqual(sorted(relay.samples), [f"{n:024x}" for n in (1, 2, 7)])
        self.assertIsNone(relay.samples[f"{7:024x}"]["cc_version"])
        for r in relay.posts():
            self.assertNotIn(b"extra_field", r["body"])
            self.assertNotIn(MARK.encode(), r["body"])
        self.assertEqual(ll.status(now=NOW)["malformed_samples"], 8)

    def test_batch_limits_and_20_batch_cap(self):
        relay = self.start_relay()
        self.write_outbox([sample(i) for i in range(100)])
        with patch.object(ll, "MAX_SAMPLES_PER_BATCH", 3):
            res = ll.push(now=NOW)
            self.assertEqual((res["result"], res["batches"], res["samples_sent"]),
                             ("partial", ll.MAX_BATCHES, 60))
            self.assertEqual(ll.MAX_BATCHES, 20)
            res = ll.push(now=NOW)
            self.assertEqual((res["result"], res["batches"], res["samples_sent"]), ("ok", 14, 40))
        self.assertEqual(len(relay.samples), 100)
        self.assertTrue(all(len(json.loads(r["body"])["samples"]) <= 3 for r in relay.posts()))

    def test_5000_bucket_batch_limit(self):
        relay = self.start_relay()
        conn = ll.open_local()
        cols = KEYS + COUNTS + ("version", "dirty")
        conn.executemany(
            f"INSERT INTO buckets({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [(BASE - i * 300, ACCOUNT, "claude-opus-5-5", "main", "standard", "p", "cli",
              1, 1, 1, 1, 0, 0, 0, 0, 1, 1) for i in range(5001)])
        conn.commit()
        conn.close()
        res = ll.push(now=NOW)
        self.assertEqual((res["result"], res["buckets_sent"], res["batches"]), ("ok", 5001, 2))
        self.assertEqual([len(json.loads(r["body"])["buckets"]) for r in relay.posts()], [5000, 1])
        self.assertEqual(len(relay.buckets), 5001)

    def test_redirect_is_not_followed(self):
        """The bearer header must never follow a redirect to another host."""
        relay = self.start_relay()
        other = FakeRelay()
        self.addCleanup(other.close)
        self.write_outbox([sample(1)])
        for status in (302, 307):
            with self.subTest(post=status):
                relay.fail(status, headers={"Location": other.url + "/v1/usage/batch"})
                res = ll.push(now=NOW)
                self.assertEqual(res["result"], "error")
                self.assertIn(f"HTTP {status}", res["error"])
        for status in (302, 307):
            with self.subTest(get=status):
                relay.fail(status, headers={"Location": other.url + "/v1/usage/export?after_seq=0"})
                res = ll.pull(now=NOW)
                self.assertEqual(res["result"], "error")
                self.assertIn(f"HTTP {status}", res["error"])
        self.assertEqual(other.requests, [])

    def test_timeout_and_auth(self):
        self.assertEqual(ll.HTTP_TIMEOUT, 10)
        relay = self.start_relay()
        self.write_relay_config(relay.url, token="wrong-token")
        self.write_outbox([sample(1)])
        res = ll.push(now=NOW)
        self.assertEqual(res["result"], "error")
        self.assertIn("HTTP 401", res["error"])
        self.assertNotIn("wrong-token", res["error"])

    def test_token_never_logged_printed_or_stored(self):
        relay = self.start_relay()
        self._transcripts()
        self.write_outbox([sample(1)])
        relay.fail(500, body=json.dumps({"detail": f"echo Authorization: Bearer {TOKEN}"}).encode())
        res = ll.sync(verbose=True, now=NOW)
        self.assertEqual(res["push"]["result"], "error")
        self.assertNotIn(TOKEN, res["push"]["error"])
        self.assertIn("[token]", res["push"]["error"])
        self.write_relay_config(closed_port_url())
        self.assertEqual(ll.sync(verbose=True, now=NOW)["push"]["result"], "error")
        self.write_relay_config(relay.url)
        self.assertEqual(ll.sync(verbose=True, now=NOW)["push"]["result"], "ok")
        relay.fail(500, body=TOKEN.encode())
        self.assertEqual(ll.pull(verbose=True, now=NOW)["result"], "error")
        self.assertEqual(ll.pull(verbose=True, now=NOW)["result"], "ok")
        texts = [(self.state / "sync.log").read_text()]
        st = ll.status(now=NOW)
        texts += [json.dumps(st), ll.format_status(st)]
        self.assertEqual(st["relay"]["host"], urllib.parse.urlsplit(relay.url).netloc)
        for args in (("status",), ("status", "--json"), ("push", "-v"), ("pull", "-v"),
                     ("sync", "-v"), ("scan", "-v")):
            r = self.run_cli(*args)
            self.assertEqual(r.returncode, 0, (args, r.stdout, r.stderr))
            texts += [r.stdout, r.stderr]
        for t in texts:
            self.assertNotIn(TOKEN, t)
        for name in os.listdir(self.state):
            if name != "relay.toml":
                data = (self.state / name).read_bytes() if (self.state / name).is_file() else b""
                self.assertNotIn(TOKEN.encode(), data, name)
        self.assertIn("error push: HTTP 500", texts[0])


# ── sync, lock and CLI ─────────────────────────────────────────────────────────


class TestSyncAndCli(LimitsCase):
    def test_sync_runs_scan_then_push(self):
        relay = self.start_relay()
        self.write(self.main_path(), [asst("m1", BASE)])
        self.write_outbox([sample(1)])
        res = ll.sync(now=NOW)
        self.assertEqual((res["result"], res["ok"], res["scan"]["messages"]), ("ok", True, 1))
        self.assertEqual((len(relay.samples), len(relay.buckets)), (1, 1))

    def test_second_sync_while_lock_held_exits_0_at_once(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        self.state.mkdir(parents=True)
        holder = open(self.state / "sync.lock", "a")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX)
        self.assertEqual(ll.sync(now=NOW), {"result": "locked", "ok": True})
        t0 = time.monotonic()
        r = self.run_cli("sync")
        elapsed = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("another sync is running", r.stdout)
        self.assertLess(elapsed, 10)
        r = self.run_cli("sync", "--quiet")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertFalse((self.state / "local.sqlite").exists())    # no scan ran
        r = self.run_cli("scan")
        self.assertEqual(r.returncode, 1)
        holder.close()
        r = self.run_cli("scan")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_sync_quiet_prints_nothing_and_exits_0_on_failure(self):
        self.write_relay_config(closed_port_url())
        self.write(self.main_path(), [asst("m1", BASE)])
        r = self.run_cli("sync", "--quiet")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = self.run_cli("sync", "--quiet", "--backfill-days", "nonsense")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = self.run_cli("sync")
        self.assertEqual(r.returncode, 1)
        self.assertIn("push: failed", r.stdout)
        self.assertIn("error push: network error", (self.state / "sync.log").read_text())

    def test_report_runs_from_the_mirror_without_a_relay(self):
        # 55-04 replaced the stub; test_unit_limits_report covers the report itself.
        r = self.run_cli("report", "--json", "--since", "7d", "--bootstrap", "20")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pull: no relay config", r.stderr)
        self.assertEqual(json.loads(r.stdout)["schema"], 1)

    def test_cli_scan_push_pull_status(self):
        self.write(self.main_path(), [asst("m1", BASE)])
        r = self.run_cli("scan")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"scan: 1 files tracked \(0 skipped as older than the backfill\), "
                                   r"1 read, 1 new messages in 1 buckets")
        r = self.run_cli("push")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no relay config", r.stdout)
        r = self.run_cli("pull")
        self.assertEqual(r.returncode, 1)
        r = self.run_cli("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual((d["machine"], d["account"], d["files_tracked"], d["dirty_buckets"]),
                         ("testbox", ACCOUNT, 1, 1))
        r = self.run_cli("status")
        self.assertIn("machine", r.stdout)
        self.assertIn("testbox", r.stdout)
        relay = self.start_relay()
        r = self.run_cli("push")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("push: 0 samples and 1 buckets in 1 batches", r.stdout)
        r = self.run_cli("pull")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("pull: 1 pages, 0 samples, 1 buckets; cursor 1", r.stdout)
        self.assertEqual(len(relay.buckets), 1)

    def test_cli_usage_errors(self):
        self.assertEqual(self.run_cli().returncode, 2)
        self.assertEqual(self.run_cli("bogus").returncode, 2)
        self.assertEqual(self.run_cli("scan", "--backfill-days", "-1").returncode, 2)


# ── Pull and mirror ───────────────────────────────────────────────────────────


def mirror_dump(path):
    conn = sqlite3.connect(path)
    try:
        return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall())
                for t in ("samples", "buckets")}
    finally:
        conn.close()


class TestPull(LimitsCase):
    def _seed(self, relay):
        self.write(self.main_path(), [asst("m1", BASE + 1), asst("m2", BASE + 301),
                                      asst("m3", BASE + 601)])
        self.write_outbox([sample(1), sample(2)])
        self.assertEqual(ll.sync(now=NOW)["result"], "ok")
        self.assertEqual(relay.seq, 5)

    def test_paging_cursor_and_noop_repull(self):
        relay = self.start_relay()
        self._seed(relay)
        res = ll.pull(now=NOW, limit=2)
        self.assertEqual((res["result"], res["pages"], res["samples"], res["buckets"], res["cursor"]),
                         ("ok", 3, 2, 3, 5))
        afters = [urllib.parse.parse_qs(urllib.parse.urlsplit(r["path"]).query)["after_seq"][0]
                  for r in relay.gets()]
        self.assertEqual(afters, ["0", "2", "4"])
        mirror = self.state / "mirror.sqlite"
        before = mirror_dump(mirror)
        self.assertEqual((len(before["samples"]), len(before["buckets"])), (2, 3))
        conn = ll.open_mirror(str(mirror))
        self.assertEqual(ll._meta_get(conn, "cursor"), 5)
        conn.close()
        res = ll.pull(now=NOW, limit=2)
        self.assertEqual((res["pages"], res["samples"], res["buckets"], res["cursor"]), (1, 0, 0, 5))
        self.assertTrue(relay.gets()[-1]["path"].endswith("after_seq=5&limit=2"))
        self.assertEqual(mirror_dump(mirror), before)
        st = ll.status(now=NOW)
        self.assertEqual((st["mirror"]["cursor"], st["mirror"]["last_pull_result"]), (5, "ok"))

    def test_default_page_size(self):
        relay = self.start_relay()
        self._seed(relay)
        ll.pull(now=NOW)
        self.assertIn("limit=5000", relay.gets()[0]["path"])

    def test_mirror_upsert_replaces_bucket_values(self):
        relay = self.start_relay()
        self._seed(relay)
        ll.pull(now=NOW)
        self.write(self.main_path(session="b"), [asst("m4", BASE + 2, session="b")])
        ll.sync(now=NOW)
        res = ll.pull(now=NOW)
        self.assertEqual((res["buckets"], res["cursor"]), (1, 6))
        conn = sqlite3.connect(self.state / "mirror.sqlite")
        rows = conn.execute("SELECT bucket_start, messages, seq FROM buckets ORDER BY bucket_start").fetchall()
        conn.close()
        self.assertEqual(rows, [(iso(BASE), 2, 6), (iso(BASE + 300), 1, 4), (iso(BASE + 600), 1, 5)])

    def test_pull_failure_keeps_cursor(self):
        relay = self.start_relay()
        self._seed(relay)
        relay.fail(500)
        res = ll.pull(now=NOW, limit=2)
        self.assertEqual(res["result"], "error")
        self.assertEqual(ll.status(now=NOW)["mirror"]["cursor"], 0)
        self.assertEqual(ll.pull(now=NOW, limit=2)["cursor"], 5)
        self.write(self.main_path(session="c"), [asst("m9", BASE + 900, session="c")])
        ll.sync(now=NOW)
        relay.fail(502)
        self.assertEqual(ll.pull(now=NOW)["result"], "error")
        self.assertEqual(ll.status(now=NOW)["mirror"]["cursor"], 5)
        self.assertEqual(ll.pull(now=NOW)["cursor"], 6)

    def test_pull_without_relay(self):
        res = ll.pull(now=NOW)
        self.assertEqual((res["result"], res["ok"]), ("no_relay", False))


# ── Status ─────────────────────────────────────────────────────────────────────


class TestStatus(LimitsCase):
    def test_empty_state_creates_nothing(self):
        st = ll.status(now=NOW)
        self.assertFalse(self.state.exists())
        self.assertEqual((st["files_tracked"], st["last_scan_at"], st["outbox"]["lines"]),
                         (0, None, 0))
        self.assertEqual(st["machine"], "testbox")
        self.assertEqual(st["account"], ACCOUNT)
        self.assertIsNone(st["newest_sample_age_seconds"])
        self.assertFalse(st["sampler_installed"])
        ll.format_status(st)

    def test_fields(self):
        old = self.main_path(session="old")
        self.write(old, [asst("o1", NOW - 9 * DAY)])
        os.utime(old, (NOW - 9 * DAY, NOW - 9 * DAY))
        self.write(self.main_path(), [asst("m1", BASE), asst("m2", BASE + 300)])
        self.scan()
        self.write_outbox([sample(1), sample(2)])
        (self.state / "sampler.json").write_text(json.dumps(
            {"by_account_file": {"/a/.claude.json": {"values": [], "written_at": NOW - 30}}}))
        sl = self.tmp / "ccfg" / "statusline"
        sl.mkdir(parents=True)
        (sl / "statusline.py").write_text("")
        st = ll.status(now=NOW)
        self.assertFalse(st["sampler_installed"])
        (sl / "limits_sampler.py").write_text("")
        st = ll.status(now=NOW)
        self.assertTrue(st["sampler_installed"])
        self.assertEqual((st["files_tracked"], st["files_skipped_backfill"]), (2, 1))
        self.assertEqual((st["messages_seen"], st["messages_counted"]), (2, 2))
        self.assertEqual((st["buckets"], st["dirty_buckets"]), (2, 2))
        self.assertEqual(st["last_scan_at"], iso(NOW))
        self.assertEqual(st["outbox"], {"lines": 2, "bytes": (self.state / "samples.jsonl").stat().st_size})
        self.assertEqual(st["newest_sample_age_seconds"], 30)
        self.assertEqual(st["state_dir"], str(self.state))
        text = ll.format_status(st)
        for needle in ("2 tracked, 1 skipped as older than the backfill", "2, 2 dirty",
                       "2 lines", "30 s ago", "installed next to statusline.py", "never pulled"):
            self.assertIn(needle, text)

    def test_newest_sample_from_outbox_without_gate(self):
        self.write_outbox([sample(1, observed_at=iso(NOW - 7200))])
        self.assertEqual(ll.status(now=NOW)["newest_sample_age_seconds"], 7200)


# ── End to end ─────────────────────────────────────────────────────────────────


class TestEndToEnd(LimitsCase):
    def test_replay_sampler_and_transcripts_through_relay_to_mirror(self):
        relay = self.start_relay()

        def payload(dur, pct):
            return {"session_id": "sess-e2e", "version": "2.1.335",
                    "rate_limits": {"seven_day": {"used_percentage": pct, "resets_at": 1796688000}},
                    "cost": {"total_api_duration_ms": dur, "total_cost_usd": dur / 1000}}

        limits_sampler.observe(payload(1000, 41.3), "claude", "subscription", now=NOW - 100)
        limits_sampler.observe(payload(2000, 41.3), "claude", "subscription", now=NOW - 90)
        limits_sampler.observe(payload(2000, 41.3), "claude", "subscription", now=NOW - 85)
        limits_sampler.observe(payload(3000, 41.4), "claude", "subscription", now=NOW - 80)
        outbox = [json.loads(x) for x in (self.state / "samples.jsonl").read_text().splitlines()]
        self.assertEqual(len(outbox), 2)

        cwd = "/home/user/code/alpha"
        slug = "-home-user-code-alpha"
        u1 = usage(inp=5, out=50, cr=1000, w1=200)
        u2 = usage(inp=7, out=70, cr=2000)
        u3 = usage(inp=3, out=30, cr=500, w5=100)
        self.write(self.main_path(slug=slug), [
            user(BASE, "hi", cwd=cwd),
            asst("m1", BASE + 10, u=u1, cwd=cwd), asst("m1", BASE + 11, u=u1, cwd=cwd),
            asst("m1", BASE + 12, u=u1, cwd=cwd),
            asst("m2", BASE + 400, u=u2, cwd=cwd),
        ])
        self.write(self.sub_path(slug=slug), [
            asst("s1", BASE + 20, model="claude-sonnet-5-5", u=u3, cwd=cwd, sidechain=True),
            asst("s1", BASE + 21, model="claude-sonnet-5-5", u=u3, cwd=cwd, sidechain=True),
        ])
        res = ll.sync(now=NOW)
        self.assertEqual(res["result"], "ok", res)

        def b(start, model, kind, counts):
            return dict(zip(KEYS + COUNTS, (iso(start), ACCOUNT, model, kind, "standard", "alpha",
                                            "cli") + counts))
        expected = [
            b(BASE, "claude-opus-5-5", "main", (1, 5, 50, 1000, 0, 200, 0, 0)),
            b(BASE + 300, "claude-opus-5-5", "main", (1, 7, 70, 2000, 0, 0, 0, 0)),
            b(BASE, "claude-sonnet-5-5", "subagent", (1, 3, 30, 500, 100, 0, 0, 0)),
        ]
        got = [{k: r[k] for k in KEYS + COUNTS} for r in relay.buckets.values()]
        key = lambda d: (d["bucket_start"], d["model"])  # noqa: E731
        self.assertEqual(sorted(got, key=key), sorted(expected, key=key))
        self.assertEqual({r["machine"] for r in relay.buckets.values()}, {"testbox"})
        relay_samples = {s["sample_id"]: {k: s[k] for k in ll.SAMPLE_FIELDS}
                         for s in relay.samples.values()}
        self.assertEqual(relay_samples, {s["sample_id"]: s for s in outbox})

        self.assertEqual(ll.pull(now=NOW)["result"], "ok")
        conn = sqlite3.connect(self.state / "mirror.sqlite")
        conn.row_factory = sqlite3.Row
        mirror_b = [dict(r) for r in conn.execute("SELECT * FROM buckets")]
        mirror_s = [dict(r) for r in conn.execute("SELECT * FROM samples")]
        conn.close()
        relay_b = [dict(r, installation_label="test-inst") for r in relay.buckets.values()]
        relay_s = [dict(r, installation_label="test-inst", fresh=int(r["fresh"]),
                        changed=int(r["changed"])) for r in relay.samples.values()]
        by = lambda d: d["seq"]  # noqa: E731
        self.assertEqual(sorted(mirror_b, key=by), sorted(relay_b, key=by))
        self.assertEqual(sorted(mirror_s, key=by), sorted(relay_s, key=by))
        # A second round is a no-op everywhere.
        seq = relay.seq
        self.assertEqual(ll.sync(now=NOW)["push"]["batches"], 0)
        self.assertEqual(relay.seq, seq)
        self.assertEqual(ll.pull(now=NOW)["samples"] + ll.pull(now=NOW)["buckets"], 0)


# ── Performance ────────────────────────────────────────────────────────────────


def make_corpus(root, target_bytes):
    """Synthetic transcripts: 40 sessions, a sub-agent file every 4th, ~4 KB per message."""
    rng = random.Random(55)
    files = []
    for i in range(40):
        slug = root / f"-home-user-proj{i % 5}"
        slug.mkdir(parents=True, exist_ok=True)
        files.append((slug / f"sess-{i:03d}.jsonl", False, f"/home/user/proj{i % 5}"))
        if i % 4 == 0:
            sd = slug / f"sess-{i:03d}" / "subagents"
            sd.mkdir(parents=True, exist_ok=True)
            files.append((sd / "agent-0.jsonl", True, f"/home/user/proj{i % 5}"))
    handles = [open(f[0], "w") for f in files]
    models = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
    total = n = 0
    try:
        while total < target_bytes:
            idx = n % len(files)
            _, side, cwd = files[idx]
            t = NOW - rng.uniform(60, 7 * DAY)
            u = usage(inp=rng.randint(1, 50), out=rng.randint(10, 3000), cr=rng.randint(0, 200_000),
                      w5=rng.randint(0, 5000) if side else 0, w1=0 if side else rng.randint(0, 5000))
            content = [{"type": "text", "text": "a" * 300},
                       {"type": "tool_use", "id": "t", "name": "Read", "input": {"p": "b" * 100}}]
            chunk = json.dumps(user(t, "u" * 1500, cwd=cwd)) + "\n" + "".join(
                json.dumps(asst(f"msg_{n:08d}", t + k, model=models[n % 3], u=u, cwd=cwd,
                                sidechain=side, content=content)) + "\n" for k in range(3))
            handles[idx].write(chunk)
            total += len(chunk)
            n += 1
    finally:
        for h in handles:
            h.close()
    return n, total


class TestPerformance(LimitsCase):
    def test_50mb_scan_and_noop_sync(self):
        n, size = make_corpus(self.projects, 50 * (1 << 20))
        t0 = time.monotonic()
        s = self.scan()
        scan_s = time.monotonic() - t0
        self.assertEqual(s["messages"], n)
        self.assertLess(scan_s, 10.0)
        relay = self.start_relay()
        first = ll.sync(now=NOW)
        self.assertEqual(first["result"], "ok", first)
        self.assertEqual(sum(r["messages"] for r in relay.buckets.values()), n)
        t0 = time.monotonic()
        noop = ll.sync(now=NOW)
        noop_s = time.monotonic() - t0
        self.assertEqual((noop["scan"]["read"], noop["push"]["batches"]), (0, 0))
        self.assertLess(noop_s, 1.0)
        sys.stderr.write(f"\n[55-03 perf] scan {size / (1 << 20):.1f} MB ({len(list(self.projects.rglob('*.jsonl')))}"
                         f" files, {n} messages, {s['buckets']} buckets): {scan_s:.2f} s;"
                         f" no-op sync: {noop_s * 1000:.0f} ms\n")


if __name__ == "__main__":
    unittest.main()
