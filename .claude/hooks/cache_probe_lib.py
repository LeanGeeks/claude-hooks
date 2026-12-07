#!/usr/bin/env python3
'''cache_probe_lib — how long does a provider really serve a prompt prefix from cache?

Claude Code asks for a prompt-cache TTL — five minutes by default, an hour for a Claude
subscription or behind a knob — and the status line counts that number down. Nothing on
the client side says the *provider* keeps the promise. z.ai (GLM) reports cache reads but
never a cache write or a TTL bucket, so its real lifetime is invisible to everything that
reads ``usage``. This module measures the fact instead of trusting the claim, two ways,
through one engine.

The engine
----------
A Claude Code transcript records every API request as an ``api-request`` entry — when it
was sent, the ``cache_control`` markers (``ttl`` included) and the betas — and the
provider's ``usage`` on the assistant entry that answers it. Two consecutive requests of
one conversation make a *pair*:

- ``idle``         seconds between the two request starts. A cache entry's clock starts
                   at request start, and every read restarts it.
- ``coverage``     of the tokens the earlier request sent, the share the later one read
                   back from cache.
- ``fresh_ratio``  of the later request's prompt, the share the provider treated as new.

A verdict follows: ``warm`` (coverage >= 0.95, or fresh <= 10 %), ``cold`` (coverage <=
0.35, or fresh >= 50 %), else ``partial``. A pair is flagged when something other than
time can explain a miss — a compaction boundary between the requests, a changed request
shape (``shapeHash``), a model change, a later prompt smaller than the earlier one — and the
reports drop such pairs.

``transcripts``  runs the engine over existing sessions: how long the cache of each model
                 family really survived, from what already happened. Costs nothing.
``run``          makes it happen under control. Headless ``claude -p`` sessions on a real
                 profile, each holding a unique blob of text, are warmed and pinged after
                 chosen idle gaps, on one or more *arms* (an arm is a set of environment
                 knobs, e.g. the 1-hour TTL). The same engine reads the result, and the
                 report states what was on the wire — not what the knobs were meant to do.

Why it is built this way
------------------------
- Headless Claude Code, not raw HTTP. The request is the harness's own: the same
  ``cache_control`` placement as a real session, through the same base URL and router,
  inside the tools a coding plan allows. A raw ``curl`` with the plan key is none of that.
- Turns are short-lived processes on one session (``--session-id``, then ``--resume``),
  not an hour-old process per session: nothing is held open during the idle gaps, so a
  run of any length costs no memory and survives a killed terminal.
- The blob is larger than the static prefix on purpose. Sessions that share a system
  prompt and tool set keep that static part warm for each other, so a cold conversation
  can still read it back. With a blob of several thousand unique tokens that share is
  small, and ``fresh_ratio`` (the probe verdict) sees only the conversation.
- A control session in every arm is what makes its line a conclusion. If a ping ~1.5 min
  after the warm turn is not warm, the prefix was not reproduced on resume and every cold
  verdict in that arm is meaningless; the report says so instead of guessing, and caveats an
  arm that has no control of its own.
- Secrets stay in the environment. The run directory holds env *names* and public values
  only; the auth token is passed to the worker and its children, never written, and an
  error that quotes it is redacted before it is recorded.

Standard library only; Python 3.9+ (the hooks' floor). Run from the checkout::

    .claude/bin/cache-probe transcripts --days 30
    .claude/bin/cache-probe run --profile claude-lg --arm default --arm 1h --gaps 1.5,6,20
    .claude/bin/cache-probe status     # then: report, wait, stop, resume, clean

See docs/cache-probe.md.
'''
from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

__all__ = [
    "ARM_PRESETS", "CONTROL_GAP_S", "IDLE_BUCKETS", "PING_PROMPT", "RealWorld", "analyze_transcripts",
    "base_env", "build_parser", "build_plan", "classify", "cli", "cmd_clean", "cmd_list", "cmd_report",
    "cmd_run", "cmd_status", "cmd_stop", "cmd_transcripts", "cmd_wait", "execute_turn", "expected_ttl",
    "find_run", "idle_bucket", "is_probe_transcript", "load_state", "main", "make_blob", "model_family",
    "parse_arm", "parse_gaps", "parse_iso_epoch", "proc_start_ticks", "projects_dir", "public_env",
    "read_requests", "redact", "render_report", "render_transcripts", "request_pairs", "run_worker",
    "save_state", "secret_values", "session_pair", "spawn_worker", "state_root", "summarize",
    "turn_command", "warm_prompt", "worker_alive", "WORKER_START_GRACE_S",
]

# ── Constants ────────────────────────────────────────────────────────────

STATE_ROOT_ENV = "CLAUDE_CACHE_PROBE_DIR"
RUN_VERSION = 1
TTL_1H_BETA = "extended-cache-ttl-2025-04-11"
KNOB_MAIN_TTL = "CLAUDE_CODE_PROMPT_CACHE_TTL"
KNOB_FORCE_5M = "FORCE_PROMPT_CACHING_5M"
KNOB_1H_ANY = "ENABLE_PROMPT_CACHING_1H"
#: The first user message of every probe session starts with this — in the transcript too,
#: where the quotes around the marker's value come back JSON-escaped, so the prefix stops
#: before them.
PROBE_MARKER = "<cache-probe marker="
PROBE_MARKER_PREFIX = PROBE_MARKER.encode("ascii")
PING_PROMPT = "Reply with the single word PONG."
DEFAULT_GAPS = "1.5,6,20,45,70"                     # minutes; the wall time is the largest
DEFAULT_MIN_PREFIX = 20000

#: Verdict thresholds. ``coverage`` suits conversations, where the new content between two
#: requests can be large (a tool result); ``fresh`` suits a probe ping, which adds nothing.
WARM_COVERAGE = 0.95
COLD_COVERAGE = 0.35
WARM_FRESH = 0.10
COLD_FRESH = 0.50

#: A session asked to be pinged within this many seconds of its warm turn, and pinged on
#: schedule, is a control: it has to come back warm. One that an interruption pushed late is an
#: ordinary reading, at the idle it got.
CONTROL_GAP_S = 180.0

#: A ping is a sample of the gap it was asked for while its actual idle is within this many
#: seconds of it, or within a tenth of it for longer gaps. Arms are compared only at those.
ON_TIME_S = 60.0

#: Pair flags that explain a miss by something other than time. Such a pair is dropped
#: from the passive report; the other flags (``ttl_changed``, ``ledger_disagrees``) only
#: report.
EXPLANATORY_FLAGS = frozenset({"model_changed", "shape_changed", "boundary", "prompt_shrank"})

#: ``NAME`` (a preset) or ``NAME;KEY=VALUE;KEY=VALUE`` on the command line.
ARM_PRESETS: Dict[str, Dict[str, str]] = {
    "default": {},
    # A print-mode request carries query source ``sdk``, which is on Claude Code's 1h
    # allowlist, so the main-conversation knob is the one that reaches a probe.
    "1h": {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h", "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h"},
    "1h-force": {"ENABLE_PROMPT_CACHING_1H": "1"},
}

#: What a turn keeps from the environment ``run`` was started in. Everything else —
#: ``CLAUDECODE``, the session id, the messaging socket, a parent's TTL knobs — is dropped,
#: so a turn sees the profile, the arm and nothing of the session that launched it.
ENV_KEEP = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
    "TERM", "TZ", "TMPDIR", "XDG_RUNTIME_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
)
#: Keys whose value a run directory never holds. A custom header line is one: it carries keys.
SECRET_KEY = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL|HEADER", re.I)

#: Turn flags, and why each is there:
#:   --tools ""                  no tools: the static prefix stays small next to the blob
#:   --setting-sources project,local   no user settings: none of the host's hooks, plugins
#:                               or status line runs (nothing reaches Telegram or the relay)
#:   --strict-mcp-config         no MCP servers (they are configured outside settings files)
#:   --effort low --max-turns 1  one short request per turn
#:   --output-format json        one JSON result, with the usage, on stdout
TURN_FLAGS = ("--tools", "", "--setting-sources", "project,local", "--strict-mcp-config",
              "--effort", "low", "--max-turns", "1", "--output-format", "json")

IDLE_BUCKETS: Tuple[Tuple[float, str], ...] = (
    (300, "<5m"), (600, "5-10m"), (1200, "10-20m"), (1800, "20-30m"), (2700, "30-45m"),
    (3600, "45-60m"), (5400, "1-1.5h"), (10800, "1.5-3h"), (21600, "3-6h"), (float("inf"), ">6h"),
)

_BLOB_WORDS = (
    "river", "stone", "lantern", "harbor", "meadow", "thistle", "copper", "ember", "quartz",
    "willow", "basalt", "juniper", "falcon", "cedar", "marble", "saffron", "velvet", "comet",
    "orchard", "drift", "nimble", "placid", "amber", "bramble", "harvest", "lagoon", "mantle",
    "needle", "osprey", "prairie", "ripple", "saddle", "timber", "umber", "veranda", "wharf",
    "yarn", "zephyr", "anchor", "boulder", "cinder", "dahlia", "engine", "frost", "garnet",
    "hollow", "ivory", "kettle", "ladder", "moss", "nectar", "onyx", "pebble", "quarry",
    "reed", "signal", "tundra", "vista", "wagon", "yeast", "algae", "brick", "cloak", "dune",
)
_WARM_PROMPT = (
    '<cache-probe marker="{marker}" />\n'
    "Below is a reference text. Keep it in mind; you may be asked about it later. "
    "Do not summarize it and do not comment on it. Reply with the single word STORED.\n\n"
    "<reference>\n{blob}\n</reference>\n"
)


# ── Small helpers ────────────────────────────────────────────────────────

def state_root(environ: Optional[Dict[str, str]] = None) -> Path:
    """Where runs live: ``$CLAUDE_CACHE_PROBE_DIR`` or ``~/.cache/claude-cache-probe``."""
    environ = os.environ if environ is None else environ
    return Path(environ.get(STATE_ROOT_ENV) or "~/.cache/claude-cache-probe").expanduser()


def projects_dir(environ: Optional[Dict[str, str]] = None) -> Path:
    """Claude Code's transcript root (``$CLAUDE_CONFIG_DIR/projects``, default ``~/.claude``)."""
    environ = os.environ if environ is None else environ
    return Path(environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "projects"


def parse_iso_epoch(value: Any) -> Optional[float]:
    """Epoch seconds of a transcript ISO-8601 timestamp, or None. Python 3.9's
    ``fromisoformat`` takes neither ``Z`` nor fractions of another length: both are fixed."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    match = re.match(r"^(.*T[0-9][0-9]:[0-9][0-9]:[0-9][0-9])(?:[.]([0-9]+))?(.*)$", text)
    if match:
        head, frac, rest = match.groups()
        text = head + "." + ((frac or "") + "000000")[:6] + rest
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def iso_utc(epoch: Optional[float]) -> str:
    return "?" if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_duration(seconds: float) -> str:
    """``45s`` / ``1.5m`` / ``95m`` / ``2h05m``."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = seconds / 60
    if minutes < 120:
        return (f"{minutes:.1f}").rstrip("0").rstrip(".") + "m"
    return f"{int(minutes // 60)}h{int(minutes % 60):02d}m"


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, str(path))


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() not in ("", "0", "false", "no", "off")


# ── The engine: transcript → requests → pairs ────────────────────────────

def _markers_summary(markers: Any) -> Tuple[Optional[str], bool]:
    """(TTL the request asked for, whether a marker is global-scoped) from ``cacheControl``.

    The field is a list of ``{path, value}``. A marker's ``value.ttl`` is present only when
    the harness chose the 1-hour TTL; a marker without it asks for the five-minute
    default. Markers that disagree give ``mixed``. No markers at all: caching was not
    asked for (``None``).
    """
    if not isinstance(markers, list):
        return None, False
    ttls, count, global_scope = set(), 0, False
    for marker in markers:
        value = marker.get("value") if isinstance(marker, dict) else None
        if not isinstance(value, dict):
            continue
        count += 1
        ttls.add(value["ttl"] if value.get("ttl") in ("1h", "5m") else "5m")
        global_scope = global_scope or value.get("scope") == "global"
    if not count:
        return None, global_scope
    return (ttls.pop() if len(ttls) == 1 else "mixed"), global_scope


def _request_from_entry(entry: Dict[str, Any], line: int) -> Dict[str, Any]:
    params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
    model, betas = params.get("model"), params.get("betas")
    ttl, global_scope = _markers_summary(entry.get("cacheControl"))
    return {
        "ts": parse_iso_epoch(entry.get("timestamp")),
        "iso": entry.get("timestamp"),
        "request_id": entry.get("id"),
        "model": model if isinstance(model, str) else None,
        "query_source": entry.get("querySource"),
        "ttl": ttl,
        "global_scope": global_scope,
        "markers": len(entry["cacheControl"]) if isinstance(entry.get("cacheControl"), list) else 0,
        "betas": [b for b in betas if isinstance(b, str)] if isinstance(betas, list) else [],
        "shape": entry.get("shapeHash") if isinstance(entry.get("shapeHash"), str) else None,
        "line": line,
        "between": [],                  # system subtypes seen since the previous request
        "compaction_before": False,     # a boundary was logged right after this request (older versions)
        "answers": 0,                   # assistant entries of this file that name it
        "ledger_ttl": None,             # the harness's own claim, from the assistant entry
        "usage_line": None, "message_id": None,
        "input_tokens": None, "cache_read": None, "cache_creation": None, "output_tokens": None,
        "bucket_5m": None, "bucket_1h": None, "reported_ttl": None, "prompt_tokens": None,
    }


def _attach_usage(request: Dict[str, Any], usage: Dict[str, Any], line: int, message_id: Any,
                  ledger_ttl: Any = None) -> None:
    """Put the provider's numbers on the request. Called again for every later entry of the
    same streamed message: the input side never changes, ``output_tokens`` only grows."""
    creation = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    request["answers"] = request.get("answers", 0) + 1
    request.update({
        "usage_line": line,
        "message_id": message_id,
        "input_tokens": _int(usage.get("input_tokens")),
        "cache_read": _int(usage.get("cache_read_input_tokens")),
        "cache_creation": _int(usage.get("cache_creation_input_tokens")),
        "output_tokens": _int(usage.get("output_tokens")),
        "bucket_5m": _int(creation.get("ephemeral_5m_input_tokens")),
        "bucket_1h": _int(creation.get("ephemeral_1h_input_tokens")),
    })
    if isinstance(ledger_ttl, str) and ledger_ttl:
        request["ledger_ttl"] = ledger_ttl
    five, one = request["bucket_5m"] or 0, request["bucket_1h"] or 0
    request["reported_ttl"] = "1h" if one > 0 else ("5m" if five > 0 else None)
    parts = [request[k] for k in ("input_tokens", "cache_read", "cache_creation") if request[k] is not None]
    request["prompt_tokens"] = sum(parts) if parts else None


def read_requests(path: Any) -> Dict[str, List[Dict[str, Any]]]:
    """Every API request a transcript records, in order: ``{'main': [...], 'side': [...]}``.

    Requests are filed by their own ``isSidechain``, and requests in different lists are never
    paired with each other. An assistant entry names the request it answers (``requestRef``)
    and carries the harness's own TTL claim (``promptCacheRequested``, the number the status
    line shows); both land on the request. The request is looked up by its id over the whole
    file, not in the entry's own list: in an agent's own transcript the requests carry no
    ``isSidechain`` while the answers that name them do. A ``system`` entry's note belongs to
    the conversation of the request before it, whatever flag the entry itself carries.

    An older transcript has no such link; there the next answer belongs to the last request
    that can have one in this file and in its own list. In a parent transcript a subagent's
    own request (query source ``agent:…``) cannot: its answer is in the agent's file, so it
    neither takes another request's answer nor breaks the parent's notes.

    ``between`` lists the ``system`` subtypes seen since the previous request, so a
    compaction boundary stays visible. Claude Code 2.1.316 to 2.1.322 write that note right
    after the first post-compaction request instead of before it; such a request is marked
    ``compaction_before``. A request with no usage keeps ``prompt_tokens`` None and is
    skipped later. Fail-soft: an unreadable or non-transcript file gives empty lists.
    """
    seqs: Dict[str, List[Dict[str, Any]]] = {"main": [], "side": []}
    pending: Dict[str, Optional[Dict[str, Any]]] = {"main": None, "side": None}
    between: Dict[str, List[str]] = {"main": [], "side": []}
    by_id: Dict[str, Dict[str, Any]] = {}
    own_agent = _own_agent_transcript(path)
    last: Optional[Dict[str, Any]] = None          # the last request that can be answered in this file
    last_chain = "main"
    try:
        handle = open(path, "rb")
    except OSError:
        return seqs
    with handle:
        for line_no, raw in enumerate(handle, 1):
            if not (b'"api-request"' in raw or b'"assistant"' in raw or b'"system"' in raw):
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            chain = "side" if entry.get("isSidechain") else "main"
            kind = entry.get("type")
            if kind == "api-request":
                request = _request_from_entry(entry, line_no)
                request["between"] = list(between[chain])
                seqs[chain].append(request)
                if isinstance(request["request_id"], str):
                    by_id[request["request_id"]] = request
                if _answered_elsewhere(chain, request) and not own_agent:
                    pending[chain] = None
                else:
                    pending[chain] = request
                    between[chain] = []
                    last, last_chain = request, chain
            elif kind == "system":
                subtype = entry.get("subtype")
                if not isinstance(subtype, str):
                    continue
                if subtype.endswith("_boundary") and last is not None and not last["answers"]:
                    last["compaction_before"] = True    # logged after the request it belongs before
                    continue
                between[last_chain].append(subtype)
            elif kind == "assistant":
                message = entry.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
                if not isinstance(usage, dict):
                    continue
                reference = entry.get("requestRef")
                if isinstance(reference, str):
                    request = by_id.get(reference)
                    if request is None:
                        continue                    # an answer to a request this file never logged
                else:
                    request = pending[chain]
                    if request is None and own_agent:  # the agent's answers sit in another list than its requests
                        request = pending["side" if chain == "main" else "main"]
                if request is None:
                    continue
                message_id = message.get("id")
                if request["usage_line"] is None or not request["message_id"] or message_id == request["message_id"]:
                    _attach_usage(request, usage, line_no, message_id, entry.get("promptCacheRequested"))
    return seqs


def _own_agent_transcript(path: Any) -> bool:
    """A subagent's own transcript (``<session>/subagents/agent-….jsonl``). Its requests carry an
    ``agent:…`` query source like the ones a parent logs on the agent's behalf, but their answers
    are in this file."""
    try:
        return "subagents" in Path(path).parts
    except TypeError:
        return False


def _answered_elsewhere(chain: str, request: Dict[str, Any]) -> bool:
    """A subagent's requests are logged in its parent's transcript while its answers are
    written to the agent's own file."""
    return chain == "main" and str(request.get("query_source") or "").startswith("agent")


def is_probe_transcript(path: Any) -> bool:
    """A session this tool created: its first user message starts with the probe marker — it is
    the warm prompt. Only that message is looked at, so a session that quotes the marker later
    (one that has read this tool's source, say) is a real session. Fail-soft: an unreadable
    file, or one with no user message, is not a probe."""
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                if b'"user"' not in raw:                # a cheap pre-filter: the entry type, whatever the key order
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "user" and not entry.get("isMeta"):
                    text = _user_text(entry)
                    return PROBE_MARKER_PREFIX in raw if text is None else text.lstrip().startswith(PROBE_MARKER)
    except OSError:
        return False
    return False


def _user_text(entry: Dict[str, Any]) -> Optional[str]:
    """The text of a user message: a plain string, or the first text block of a list. None when
    the message is shaped like neither (an attachment, a tool result)."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                return block["text"]
    return None


def model_family(model: Any) -> str:
    """``zai-glm-5.3-flash[1m]`` → ``zai-glm-5.3-flash``; a date snapshot suffix (``-20251101``) goes too."""
    return re.sub(r"-[0-9]{8}$", "", str(model or "?").split("[", 1)[0]) or "?"


def classify(coverage: float, fresh_ratio: float, criterion: str = "coverage") -> str:
    """``warm`` / ``cold`` / ``partial``.

    ``coverage`` — for conversations: how much of the *earlier* prompt came back.
    ``fresh`` — for a probe ping, which adds a few tokens: how much of the later prompt
    the provider treated as new.
    """
    if criterion == "fresh":
        if fresh_ratio <= WARM_FRESH:
            return "warm"
        return "cold" if fresh_ratio >= COLD_FRESH else "partial"
    if coverage >= WARM_COVERAGE:
        return "warm"
    return "cold" if coverage <= COLD_COVERAGE else "partial"


def request_pairs(requests: Sequence[Dict[str, Any]], criterion: str = "coverage") -> Tuple[List[Dict[str, Any]], int]:
    """Pairs of consecutive requests *of one conversation*, and how many requests without a
    usage record cost a pair.

    Consecutive means consecutive among requests with the same query source. A parent
    transcript logs a subagent's requests between the main thread's own, and the agent's
    answers are written to the agent's own file: those requests are neither a pair nor a
    break. A pair with one usage record missing — a request the API refused, then its
    retry — is skipped, and the request without usage is counted once, however many pairs
    it cost; two requests without one are somebody else's conversation and are not counted
    at all.
    """
    pairs: List[Dict[str, Any]] = []
    unanswered: set = set()                        # ids of the requests without usage that cost a pair
    previous: Dict[str, Dict[str, Any]] = {}
    for r1 in requests:
        source = r1.get("query_source") or "?"
        r0 = previous.get(source)
        previous[source] = r1
        if r0 is None or r0.get("ts") is None or r1.get("ts") is None:
            continue
        answered0, answered1 = bool(r0.get("prompt_tokens")), bool(r1.get("prompt_tokens"))
        if not answered0 and not answered1:
            continue
        if not (answered0 and answered1):
            unanswered.add(id(r1 if answered0 else r0))
            continue
        base, total = r0["prompt_tokens"], r1["prompt_tokens"]
        # A token the provider wrote to its cache is not one it served from there: a miss reported
        # as ``cache_creation`` is new, like one reported as plain input (z.ai's way).
        read = r1["cache_read"] or 0
        fresh = (r1["input_tokens"] or 0) + (r1["cache_creation"] or 0)
        flags = []
        if r0.get("model") != r1.get("model"):
            flags.append("model_changed")
        if r0.get("shape") and r1.get("shape") and r0["shape"] != r1["shape"]:
            flags.append("shape_changed")
        if (any(isinstance(b, str) and b.endswith("_boundary") for b in r1.get("between") or [])
                or r1.get("compaction_before")):
            flags.append("boundary")
        if total < base:
            # Something was taken out of the conversation (a rewind, an edit, a cleared tool
            # result): what the earlier request cached is no longer this one's prefix, and
            # coverage cannot exceed total/base however warm the cache is.
            flags.append("prompt_shrank")
        if r0.get("ttl") != r1.get("ttl"):
            flags.append("ttl_changed")
        if r1.get("ledger_ttl") and r1.get("ttl") and r1["ledger_ttl"] != r1["ttl"]:
            flags.append("ledger_disagrees")
        coverage = min(1.0, read / base) if base else 0.0
        fresh_ratio = (fresh / total) if total else 1.0
        pairs.append({
            "ts": r1["ts"], "idle_s": round(r1["ts"] - r0["ts"], 3),
            "prev_prompt": base, "prompt": total, "read": read, "fresh": fresh,
            "coverage": round(coverage, 4), "fresh_ratio": round(fresh_ratio, 4),
            "verdict": classify(coverage, fresh_ratio, criterion),
            "flags": flags,
            "model": r1.get("model"), "prev_model": r0.get("model"),
            "ttl": r1.get("ttl"), "prev_ttl": r0.get("ttl"), "reported_ttl": r1.get("reported_ttl"),
            "ledger_ttl": r1.get("ledger_ttl"),
            "betas": r1.get("betas") or [], "request_id": r1.get("request_id"),
            "prev_request_id": r0.get("request_id"), "line": r1.get("line"),
            "query_source": source,
        })
    pairs.sort(key=lambda pair: pair["ts"])
    return pairs, len(unanswered)


def session_pair(session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The (warm → ping) pair of one probe session, or None when a turn recorded no usage."""
    warm, ping = session.get("warm") or {}, session.get("ping") or {}
    if not warm.get("request") or not ping.get("request"):
        return None
    pairs, _ = request_pairs([warm["request"], ping["request"]], criterion="fresh")
    return pairs[0] if pairs else None


# ── transcripts: what already happened ───────────────────────────────────

def idle_bucket(idle_s: float) -> str:
    for limit, label in IDLE_BUCKETS:
        if idle_s < limit:
            return label
    return IDLE_BUCKETS[-1][1]


def iter_transcripts(projects: Any, days: float, now: float) -> List[Path]:
    """``*.jsonl`` under the transcript root, modified within ``days``."""
    since = now - days * 86400
    found: List[Path] = []
    try:
        paths = list(Path(projects).rglob("*.jsonl"))
    except OSError:
        return found
    for path in paths:
        try:
            if path.stat().st_mtime >= since:
                found.append(path)
        except OSError:
            continue
    return found


def analyze_transcripts(projects: Any, days: float = 30.0, model_subs: Sequence[str] = (),
                        min_prefix: int = DEFAULT_MIN_PREFIX, include_flagged: bool = False,
                        include_probe: bool = False, now: Optional[float] = None,
                        files: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """Pairs from every recent transcript, and per-model-family request statistics.

    ``model_subs`` keeps the pairs whose model contains any of them. ``min_prefix`` drops
    pairs whose earlier prompt is smaller: in a short conversation a cold cache and a warm
    shared system prompt read the same. A pair that carries an explanation for a miss — a
    boundary, a changed shape or model between the two requests, a prompt that shrank — is
    dropped unless ``include_flagged``; other flags (``ttl_changed``, ``ledger_disagrees``)
    only report.
    This tool's own probe sessions are skipped unless ``include_probe``.
    """
    now = time.time() if now is None else now
    subs = [s.lower() for s in model_subs if s]
    stats = {"files": 0, "probe_files": 0, "no_request_records": 0, "pairs": 0,
             "requests_without_usage": 0, "excluded_flagged": 0, "excluded_small": 0, "excluded_model": 0,
             "ledger_checked": 0, "ledger_disagrees": 0}
    pairs: List[Dict[str, Any]] = []
    families: Dict[str, Dict[str, Any]] = {}
    home = str(Path.home())
    for path in (files if files is not None else iter_transcripts(projects, days, now)):
        stats["files"] += 1
        if not include_probe and is_probe_transcript(path):
            stats["probe_files"] += 1
            continue
        seqs = read_requests(path)
        requests = seqs["main"] + seqs["side"]
        if not requests:
            stats["no_request_records"] += 1
            continue
        shown = str(path).replace(home, "~", 1) if str(path).startswith(home + os.sep) else str(path)
        for request in requests:
            info = families.setdefault(model_family(request.get("model")), {
                "requests": 0, "ttl": Counter(), "reported": Counter(), "extended_beta": 0})
            info["requests"] += 1
            info["ttl"][request.get("ttl") or "none"] += 1
            info["reported"][request.get("reported_ttl") or "none"] += 1
            info["extended_beta"] += int(TTL_1H_BETA in (request.get("betas") or []))
            if request.get("ledger_ttl") and request.get("ttl"):
                stats["ledger_checked"] += 1
                stats["ledger_disagrees"] += int(request["ledger_ttl"] != request["ttl"])
        for chain in ("main", "side"):
            found, skipped = request_pairs(seqs[chain])
            stats["requests_without_usage"] += skipped
            for pair in found:
                if subs and not any(s in str(pair["model"] or "").lower() for s in subs):
                    stats["excluded_model"] += 1
                    continue
                if pair["prev_prompt"] < min_prefix:
                    stats["excluded_small"] += 1
                    continue
                if set(pair["flags"]) & EXPLANATORY_FLAGS and not include_flagged:
                    stats["excluded_flagged"] += 1
                    continue
                pair["source"] = f"{shown}#{chain}:{pair['line']}"
                pairs.append(pair)
                stats["pairs"] += 1
    families = {name: info for name, info in families.items()
                if not subs or any(s in name.lower() for s in subs)}
    return {"stats": stats, "pairs": pairs,
            "families": {name: dict(info, ttl=dict(info["ttl"]), reported=dict(info["reported"]))
                         for name, info in sorted(families.items())}}


def render_transcripts(result: Dict[str, Any], min_idle: float = 300.0, listing: bool = False) -> str:
    """The ``transcripts`` report: a line per model family, then its survival per idle bucket."""
    stats, pairs = result["stats"], result["pairs"]
    lines = [
        f"files {stats['files']} · probe sessions skipped {stats['probe_files']} · "
        f"without request records {stats['no_request_records']} (an older Claude Code)",
        f"pairs {stats['pairs']} · dropped: flagged {stats['excluded_flagged']}, small {stats['excluded_small']}, "
        f"other model {stats['excluded_model']}, request without usage {stats['requests_without_usage']}",
    ]
    if stats.get("ledger_checked"):
        lines.append(f"harness ledger vs wire (the TTL the status line shows vs the one in cache_control): "
                     f"{stats['ledger_disagrees']} disagreement(s) over {stats['ledger_checked']} requests")
    lines += [
        "",
        f"{'model family':26} {'requests':>8}  {'ttl asked 5m/1h/none':<22} {'buckets reported':>15} {'1h beta':>7}",
    ]
    for name, info in result["families"].items():
        ttl = info["ttl"]
        asked = f"{ttl.get('5m', 0)}/{ttl.get('1h', 0)}/{ttl.get('none', 0)}"
        reported = sum(v for k, v in info["reported"].items() if k != "none")
        lines.append(f"{name:26} {info['requests']:>8}  {asked:<22} {reported:>15} {info['extended_beta']:>7}")
    order = {label: index for index, (_, label) in enumerate(IDLE_BUCKETS)}
    for name in result["families"]:
        mine = [p for p in pairs if model_family(p["model"]) == name]
        if not mine:
            continue
        lines += ["", f"{name} — idle before the request → share of the earlier prompt read back",
                  f"  {'idle before':12} {'n':>5}  {'warm':>5}  {'part':>5}  {'cold':>5}  {'median cov':>10}"]
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for pair in mine:
            grouped.setdefault(idle_bucket(pair["idle_s"]), []).append(pair)
        for label in sorted(grouped, key=lambda item: order.get(item, 99)):
            group = grouped[label]
            counts = Counter(p["verdict"] for p in group)
            # Counts, not shares: one cold pair in 223 must not round away to "0% cold".
            lines.append(f"  {label:12} {len(group):>5}  {counts['warm']:>5}  {counts['partial']:>5}  "
                         f"{counts['cold']:>5}  {statistics.median(p['coverage'] for p in group):>10.2f}")
    if listing:
        rows = sorted((p for p in pairs if p["idle_s"] >= min_idle), key=lambda p: p["idle_s"])
        lines += ["", f"every pair with at least {fmt_duration(min_idle)} of idle" + ("" if rows else ": none")]
        for p in rows:
            flag = f" [{', '.join(p['flags'])}]" if p["flags"] else ""
            lines.append(f"  {fmt_duration(p['idle_s']):>8}  {p['verdict']:7}  coverage {p['coverage']:>5.2f}  "
                         f"earlier prompt {p['prev_prompt']:>7}  ttl {str(p['ttl']):4}  {p['model']}{flag}  {p['source']}")
    return "\n".join(lines)


# ── run: the plan ────────────────────────────────────────────────────────

def parse_arm(spec: str) -> Tuple[str, Dict[str, str]]:
    """``NAME`` (a preset) or ``NAME;KEY=VALUE;KEY=VALUE`` → ``(name, env)``.

    A bare name that is not a preset is an error, not an empty arm: an arm meant to carry
    a knob and carrying nothing would quietly measure the default a second time.
    """
    name, sep, rest = spec.partition(";")
    name = name.strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", name):
        raise ValueError(f"bad arm name in {spec!r}: letters, digits, '.', '_' and '-' only")
    env: Dict[str, str] = {}
    for item in rest.split(";") if sep else ():
        if not item.strip():
            continue
        key, eq, value = item.partition("=")
        key = key.strip()
        if not eq or not re.match(r"^[A-Z_][A-Z0-9_]*$", key):
            raise ValueError(f"bad KEY=VALUE in arm {name!r}: {item.strip()!r}")
        env[key] = value.strip()
    if not env:                                   # `NAME;` with nothing after it is a bare NAME
        if name not in ARM_PRESETS:
            raise ValueError(f"unknown arm {name!r}: not a preset ({', '.join(sorted(ARM_PRESETS))}) "
                             "and no KEY=VALUE given — write NAME;KEY=VALUE")
        return name, dict(ARM_PRESETS[name])
    return name, env


def expected_ttl(env: Dict[str, str]) -> Optional[str]:
    """The TTL Claude Code should put on the wire under these knobs, or None (automatic).

    Follows the explicit knobs only, in the order Claude Code 2.1.337 resolves them for a
    print-mode request: ``FORCE_PROMPT_CACHING_5M``, then ``CLAUDE_CODE_PROMPT_CACHE_TTL``
    (print mode is query source ``sdk``, on the main-thread allowlist), then
    ``ENABLE_PROMPT_CACHING_1H``. The automatic path — 1h for a Claude subscription within
    its limits, 5m otherwise — is left for the wire to show.
    """
    if _truthy(env.get(KNOB_FORCE_5M)):
        return "5m"
    chosen = env.get(KNOB_MAIN_TTL)
    if chosen in ("1h", "5m"):
        return chosen
    return "1h" if _truthy(env.get(KNOB_1H_ANY)) else None


def parse_gaps(text: str) -> List[float]:
    """``'1.5,6, 20'`` → minutes: sorted, de-duplicated, each between 0 and 24 h."""
    gaps = set()
    for token in text.replace(",", " ").split():
        try:
            value = float(token)
        except ValueError:
            raise ValueError(f"bad gap {token!r}: minutes, e.g. 1.5 or 45") from None
        if value <= 0 or value > 24 * 60:
            raise ValueError(f"gap {token!r} is not above 0 and at most 24h")
        gaps.add(value)
    if not gaps:
        raise ValueError("no gaps given")
    return sorted(gaps)


def build_plan(run_id: str, arms: Sequence[Tuple[str, Dict[str, str]]], gaps_by_arm: Dict[str, List[float]],
               replicates: int = 1) -> List[Dict[str, Any]]:
    """One session per (arm, gap, replicate). The session id derives from the run id and
    the label, so planning the same run again gives the same ids: a resumed worker, or a
    ``clean`` after a crash, still knows which sessions are its own."""
    sessions = []
    for name, _env in arms:
        for gap in gaps_by_arm[name]:
            for replicate in range(1, replicates + 1):
                label = f"{name}/{fmt_duration(gap * 60)}/{replicate}"
                sessions.append({
                    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"cache-probe:{run_id}:{label}")),
                    "label": label, "arm": name, "gap_min": gap, "replicate": replicate,
                    "warm": {"status": "pending"}, "ping": {"status": "pending"},
                })
    return sessions


def public_env(env: Dict[str, str]) -> Dict[str, str]:
    """The env as a run directory may hold it: a secret keeps its name only."""
    secrets = secret_values(env)
    return {key: ("***" if _is_secret(key, value, secrets) else str(value)) for key, value in sorted(env.items())}


def _is_secret(key: str, value: Any, secrets: Sequence[str]) -> bool:
    """A value a run directory must not hold: named like a secret (and long enough to be one), a
    known secret inside another string (a key in a URL, a header line), or a URL that carries a
    user and a password."""
    text = str(value)
    if SECRET_KEY.search(key) and len(text) > 3:
        return True
    if any(secret in text for secret in secrets):
        return True
    if "://" in text:
        try:
            split = urlsplit(text)
            return split.username is not None or split.password is not None
        except ValueError:
            return False
    return False


def secret_values(*envs: Dict[str, str]) -> List[str]:
    """What redaction looks for, each long enough to be worth hiding: the value of a
    secret-looking key, the key inside a header line (``X-Api-Key: sk-…``), and the user and the
    password inside a URL — a gateway can quote any of them back on its own."""
    values = set()
    for env in envs:
        for key, value in env.items():
            if not isinstance(value, str):
                continue
            if SECRET_KEY.search(key) and len(value) >= 8:
                values.add(value)
                name, sep, secret = value.partition(": ")
                if sep and len(secret.strip()) >= 8:
                    values.add(secret.strip())
            if "://" in value:
                for part in _url_userinfo(value):
                    if len(part) >= 8:
                        values.add(part)
    return sorted(values)


def _url_userinfo(url: str) -> Tuple[str, ...]:
    """The user and the password of a URL, those that are there."""
    try:
        split = urlsplit(url)
    except ValueError:
        return ()
    return tuple(part for part in (split.username, split.password) if part)


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def base_env(environ: Dict[str, str], profile: Optional[str] = None, profiles_path: Any = None) -> Dict[str, str]:
    """What every turn starts from: the harmless variables of *environ*, then the
    profile's own (``--profile``, read with the profiles loader) or else the caller's
    ``ANTHROPIC_*``, then the one switch that keeps a turn from phoning home."""
    env = {key: value for key, value in environ.items() if key in ENV_KEEP or key.startswith("SSL_CERT_")}
    if profile:
        import amux_spawn_lib  # noqa: PLC0415 - the profiles loader, only when a profile is named

        env.update({key: str(value) for key, value in amux_spawn_lib.resolve_profile(profile, profiles_path).items()})
    else:
        env.update({key: value for key, value in environ.items()
                    if key.startswith("ANTHROPIC_") or key == "API_TIMEOUT_MS"})
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def make_blob(seed: str, words: int) -> str:
    """``words`` pseudo-random words in 12-word lines, unique to the seed: text no other
    session holds, long enough that a cold conversation is unmistakable."""
    rng = random.Random(f"cache-probe/{seed}")
    lines = []
    for start in range(0, words, 12):
        count = min(12, words - start)
        lines.append(" ".join(rng.choice(_BLOB_WORDS) for _ in range(count)))
    return "\n".join(lines)


def warm_prompt(run_id: str, label: str, blob_words: int) -> str:
    return _WARM_PROMPT.format(marker=f"v1:{run_id}:{label}", blob=make_blob(f"{run_id}:{label}", blob_words))


def turn_command(claude_bin: str, session_id: str, kind: str, model: Optional[str]) -> List[str]:
    """The headless command of one turn (``kind`` is ``warm`` or ``ping``). Every other
    flag is the same on both: a flag that differed would change the shape between them."""
    cmd = [claude_bin, "-p", "--session-id" if kind == "warm" else "--resume", session_id]
    if model:
        cmd += ["--model", model]
    return cmd + list(TURN_FLAGS)

# ── run: execution ───────────────────────────────────────────────────────

#: One environment variable carries the arms' real values to the worker; it is dropped
#: again before any turn runs, so no turn (and no file) sees another arm's knobs.
ARMS_ENV = "CACHE_PROBE_ARMS_JSON"


class RealWorld:
    """The effects, behind one object so tests can put their own in place."""

    def __init__(self, projects: Any, work_dir: Any) -> None:
        self.projects = Path(projects)
        self.work_dir = Path(work_dir)

    def now(self) -> float:
        return time.time()

    def run(self, cmd: Sequence[str], input_text: str, env: Dict[str, str],
            timeout: float) -> Tuple[int, str, str]:
        proc = subprocess.run(list(cmd), input=input_text, cwd=str(self.work_dir), env=env,
                              capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr

    def find_transcript(self, session_id: str) -> Optional[Path]:
        hits = sorted(self.projects.glob(f"*/{session_id}.jsonl"))
        return hits[0] if hits else None

    def wait_until(self, due: float, stop_path: Path) -> bool:
        """Sleep until ``due``; True when the stop file appeared first (looked at every 5 s)."""
        while True:
            if stop_path.exists():
                return True
            remaining = due - time.time()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, 5.0) + 0.02)


def _first_json_object(text: str) -> Optional[Dict[str, Any]]:
    for candidate in [text.strip()] + [line for line in text.splitlines() if line.strip().startswith("{")]:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("type") == "result":
            return value
    return None


def execute_turn(world: Any, base: Dict[str, str], session: Dict[str, Any], kind: str,
                 cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Run one headless turn of ``session`` and return its record. Never raises: a failed
    turn is a record with ``status`` ``failed`` and an ``error``.

    Ground truth comes from the transcript, not from stdout: the ``api-request`` record
    (when it was sent, the TTL it asked for) and the usage on the assistant entry. The
    JSON result only says whether the turn succeeded.
    """
    session_id = session["id"]
    env = {**base, **cfg["arms"][session["arm"]]["env"]}
    prompt = warm_prompt(cfg["run_id"], session["label"], cfg["blob_words"]) if kind == "warm" else PING_PROMPT
    cmd = turn_command(cfg["claude_bin"], session_id, kind, cfg.get("model"))
    spawn = world.now()
    record: Dict[str, Any] = {"status": "failed", "spawn_ts": spawn, "wall_s": None, "rc": None,
                              "is_error": None, "text": None, "error": None, "request": None,
                              "request_count": None, "startup_s": None, "stderr_tail": None}
    stderr = ""
    try:
        rc, stdout, stderr = world.run(cmd, prompt, env, cfg["turn_timeout"])
    except subprocess.TimeoutExpired:
        record["error"] = f"timeout after {cfg['turn_timeout']:.0f}s"
    except OSError as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
    else:
        record.update(rc=rc, wall_s=round(world.now() - spawn, 3))
        result = _first_json_object(stdout)
        transcript = world.find_transcript(session_id)
        requests = read_requests(transcript)["main"] if transcript else []
        # The turn's own request is the last one that got a usage record: a request logged
        # after it (a trailing retry, a background call) has none and must not stand in
        # for it — it is counted instead, and the report flags the difference.
        answered = [r for r in requests if r.get("prompt_tokens") is not None]
        record["request_count"] = len(requests)
        record["request"] = answered[-1] if answered else None
        last = record["request"]
        if result is not None:
            record["is_error"] = bool(result.get("is_error"))
            record["text"] = redact(str(result.get("result") or ""), cfg["secrets"])[:200]   # an error can quote the key
        if (rc == 0 and result is not None and not record["is_error"]
                and last is not None and last.get("prompt_tokens") is not None):
            record["status"] = "done"
            if last.get("ts") is not None:
                record["startup_s"] = round(last["ts"] - spawn, 3)
        else:
            record["error"] = _turn_error(rc, result, stdout, stderr, bool(requests) and not answered)
    if stderr:
        record["stderr_tail"] = redact(stderr[-1500:], cfg["secrets"])
    if record["error"]:
        record["error"] = redact(str(record["error"])[:600], cfg["secrets"])
    return record


def _turn_error(rc: Optional[int], result: Optional[Dict[str, Any]], stdout: str, stderr: str,
                sent_without_usage: bool) -> str:
    """Why a turn failed, most informative first: what the harness logged, what claude
    said, and only then the tail of its output."""
    notes = []
    if sent_without_usage:
        notes.append("the request was sent and no usage came back")
    if result is not None and result.get("is_error"):
        notes.append(str(result.get("result") or "").strip()[:300])
    if notes:
        return ": ".join(notes)
    tail = (stderr.strip() or stdout.strip())[-300:]
    return f"claude exited {rc} with no result: {tail}"


def load_state(run_dir: Path) -> Dict[str, Any]:
    with open(run_dir / "state.json", encoding="utf-8") as handle:
        return json.load(handle)


def save_state(run_dir: Path, state: Dict[str, Any]) -> None:
    _atomic_write(run_dir / "state.json", json.dumps(state, indent=1) + "\n")


def _log_event(run_dir: Path, event: Dict[str, Any]) -> None:
    try:
        with open(run_dir / "events.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")
    except OSError:
        pass


def _due_events(state: Dict[str, Any], now: float, stagger: float) -> List[Tuple[float, Dict[str, Any], str]]:
    """(due, session, kind) for every turn still to run, soonest first.

    A ping is due ``gap`` after its warm request was *sent*, less the startup the warm
    turn measured (spawn → request), so the idle that lands is the gap that was asked for.
    A warm turn waits for its place behind the earlier ones of the run. Whatever is
    already overdue is due now: a run resumed hours late still yields samples, each at
    the idle it actually got.
    """
    events = []
    for index, session in enumerate(state["sessions"]):
        warm = session["warm"]
        if warm["status"] == "pending":
            events.append((max(now, state["started_ts"] + index * stagger), session, "warm"))
        if warm["status"] == "done" and session["ping"]["status"] == "pending":
            sent = (warm.get("request") or {}).get("ts")
            startup = warm.get("startup_s") if warm.get("startup_s") is not None else 1.0
            target = now if sent is None else sent + session["gap_min"] * 60 - startup
            events.append((max(now, target), session, "ping"))
    return sorted(events, key=lambda event: (event[0], event[2] != "warm", event[1]["label"]))


def _turn_config(state: Dict[str, Any], base: Dict[str, str], arm_envs: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    return {"run_id": state["run_id"], "model": state.get("model"),
            "arms": {name: {"env": dict(arm_envs.get(name) or {})} for name in state["arms"]},
            "claude_bin": state["claude_bin"], "blob_words": state["blob_words"],
            "turn_timeout": state["turn_timeout_s"],
            "secrets": secret_values(base, *[arm_envs.get(name) or {} for name in state["arms"]])}


def run_worker(run_dir: Any, world: Any = None, base: Optional[Dict[str, str]] = None,
               arm_envs: Optional[Dict[str, Dict[str, str]]] = None) -> int:
    """Every turn of one run, in order, until the plan is empty or the stop file appears.

    Holds ``run.lock`` while it runs (a second worker of the same run is refused, exit 3),
    writes ``state.json`` after every turn, and ends by writing the report. The arms' real
    values arrive in the environment (``ARMS_ENV``) and go into the turn commands only:
    ``state.json`` keeps their public form.
    """
    run_dir = Path(run_dir)
    lock = os.open(str(run_dir / "run.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"cache-probe: run {run_dir.name} already has a worker", file=sys.stderr)
            return 3
        state = load_state(run_dir)
        if state.get("status") != "running":
            return 0
        base = dict(os.environ if base is None else base)
        base.pop(ARMS_ENV, None)
        if arm_envs is None:
            try:
                arm_envs = json.loads(os.environ.get(ARMS_ENV) or "{}")
            except ValueError:
                arm_envs = {}
        world = world or RealWorld(projects_dir(), run_dir / "work")
        Path(world.work_dir).mkdir(parents=True, exist_ok=True)
        state["worker"] = {"pid": os.getpid(), "started_ts": world.now(), "pid_start": proc_start_ticks(os.getpid())}
        save_state(run_dir, state)
        stop_path = run_dir / "STOP"
        cfg = _turn_config(state, base, arm_envs or {})
        while True:
            events = _due_events(state, world.now(), state["stagger_s"])
            if not events:
                state["status"] = "done"
                break
            due, session, kind = events[0]
            if world.wait_until(due, stop_path):
                state["status"] = "stopped"
                break
            record = execute_turn(world, base, session, kind, cfg)
            session[kind] = record
            if kind == "warm" and record["status"] != "done":
                session["ping"] = {"status": "skipped", "error": "warm turn failed"}
            state["worker"]["heartbeat_ts"] = world.now()
            save_state(run_dir, state)
            _log_event(run_dir, {"ts": world.now(), "session": session["label"], "turn": kind,
                                 "status": record["status"], "error": record["error"],
                                 "request_ts": (record["request"] or {}).get("ts")})
            if stop_path.exists():
                state["status"] = "stopped"
                break
        state["finished_ts"] = world.now()
        state["worker"]["exited_ts"] = world.now()
        save_state(run_dir, state)
        _atomic_write(run_dir / "report.txt", render_report(state) + "\n")
        return 0
    finally:
        os.close(lock)


def proc_start_ticks(pid: int) -> Optional[str]:
    """Linux: the kernel's start time of ``pid``, to tell a live worker from a reused pid."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return None
    tail = content.rpartition(")")[2].split()
    return tail[19] if len(tail) > 19 else None


def worker_alive(state: Dict[str, Any]) -> bool:
    """Is the run's worker process still there?

    A worker that ended on its own (``exited_ts``) is not alive, whatever became of its
    pid — a run driven in-process, as the tests do, leaves the pid of a process that is
    still running. Otherwise the kernel's start time of the pid guards against a reused
    pid being taken for the worker.
    """
    worker = state.get("worker") or {}
    pid = worker.get("pid")
    if not pid or worker.get("exited_ts"):
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    start = proc_start_ticks(int(pid))
    return start is None or start == worker.get("pid_start")


def spawn_worker(run_dir: Path, base: Dict[str, str], arm_envs: Dict[str, Dict[str, str]],
                 environ: Dict[str, str]) -> int:
    """Start the run's worker detached: its own session, output in ``worker.log``, so it
    outlives the terminal that asked for it. The profile's secrets reach it through the
    environment and are written nowhere."""
    env = {**base, ARMS_ENV: json.dumps(arm_envs)}
    for key in (STATE_ROOT_ENV, "CLAUDE_CONFIG_DIR"):
        if environ.get(key):
            env[key] = environ[key]
    with open(run_dir / "worker.log", "ab") as log:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--worker", str(run_dir)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                                start_new_session=True, close_fds=True)
    return proc.pid

# ── run: the report ──────────────────────────────────────────────────────

def _session_failure(session: Dict[str, Any]) -> str:
    for kind in ("warm", "ping"):
        turn = session.get(kind) or {}
        if turn.get("status") in ("failed", "skipped"):
            text = f"{session['label']}: {kind} turn {turn['status']}"
            return text + (f" — {turn['error']}" if turn.get("error") else "")
    warm, ping = session.get("warm") or {}, session.get("ping") or {}
    return f"{session['label']}: warm {warm.get('status')}, ping {ping.get('status')}"


def _on_time(row: Dict[str, Any]) -> bool:
    """Was the ping sent at the gap it was asked for? After an interruption a pending ping can
    land hours late: still a reading, at the idle it got."""
    asked = row["gap_min"] * 60.0
    return abs(row["idle_s"] - asked) <= max(ON_TIME_S, asked / 10.0)


def _is_control(row: Dict[str, Any]) -> bool:
    """A ping asked for within the control window and sent on schedule."""
    return row["gap_min"] * 60.0 <= CONTROL_GAP_S and _on_time(row)


def summarize(state: Dict[str, Any]) -> Dict[str, Any]:
    """What the run showed, from the recorded requests alone. ``report`` recomputes it
    every time, so it cannot go stale against the sessions: per arm the idles that came
    back warm, partial and cold; whether the control held; and every check that did not."""
    out: Dict[str, Any] = {"arms": {}, "checks": [], "control_ok": None, "incomplete": [], "rows": []}
    for arm, info in state["arms"].items():
        rows = []
        for session in state["sessions"]:
            if session["arm"] != arm:
                continue
            if session["warm"].get("status") != "done" or session["ping"].get("status") != "done":
                out["incomplete"].append(_session_failure(session))
                continue
            pair = session_pair(session)
            if pair is None:
                out["incomplete"].append(f"{session['label']}: a turn recorded no usage")
                continue
            warm_count = session["warm"].get("request_count")
            for kind, expected in (("warm", 1), ("ping", (warm_count if isinstance(warm_count, int) else 1) + 1)):
                count = session[kind].get("request_count")
                if count != expected:
                    retried = "api_error" in ((session[kind].get("request") or {}).get("between") or [])
                    cause = ("a request failed and was retried" if retried
                             else "something else called the API in between (a retry, a warm-up)")
                    out["checks"].append(
                        f"{session['label']}: {count} requests on record after the {kind} turn, expected {expected} — "
                        f"{cause}; the idle runs to the request that was answered and may be shorter than it looks")
            for flag in pair["flags"]:
                out["checks"].append(f"{session['label']}: {flag} between the warm and the ping request")
            rows.append({**pair, "label": session["label"], "arm": arm, "gap_min": session["gap_min"]})
        by_verdict: Dict[str, List[float]] = {"warm": [], "partial": [], "cold": []}
        for row in rows:
            by_verdict[row["verdict"]].append(row["idle_s"])
        ordered = {key: sorted(value) for key, value in by_verdict.items()}
        wire = Counter(str(row["ttl"]) for row in rows)
        # This arm's controls: its own sessions asked to be pinged within the control window and
        # pinged on schedule. Another arm's control says nothing about this arm's knobs.
        controls = [row for row in rows if _is_control(row)]
        failed = [row for row in controls if row["verdict"] != "warm"]
        out["arms"][arm] = {
            "sessions": len(rows), **ordered,
            "ttl_on_wire": dict(wire), "expected_ttl": info.get("expected_ttl"),
            "control": "none" if not controls else "failed" if failed else "warm", "controls": len(controls),
            "warm_through_s": max(ordered["warm"]) if ordered["warm"] else None,
            "cold_from_s": min(ordered["cold"]) if ordered["cold"] else None,
            # Replicates pinged at the same idle land on the same second: a cold one there disagrees too.
            "mixed": bool(ordered["warm"] and ordered["cold"] and min(ordered["cold"]) <= max(ordered["warm"])),
        }
        for row in failed:
            out["checks"].append(
                f"control failed: {row['label']} — a ping sent {fmt_duration(row['idle_s'])} after the warm turn did "
                f"not read the prefix back. It is not reproduced on resume, and no cold verdict in arm {arm} means "
                "anything")
        if rows and not controls:
            out["checks"].append(
                f"no control session in arm {arm} (no ping within {fmt_duration(CONTROL_GAP_S)} of the warm turn): a "
                "cold verdict may be a prefix that was not reproduced, not an expired cache")
        expected = info.get("expected_ttl")
        if rows and expected is not None and set(wire) != {expected}:
            out["checks"].append(
                f"{arm}: TTL on the wire {sorted(wire)}, expected {expected} from the knobs — the knob did not reach "
                "the request; this arm measured something other than what it was meant to")
        if rows and "None" in wire:
            out["checks"].append(f"{arm}: the requests carried no cache_control marker — caching was never asked for")
        out["rows"].extend(rows)
    controls = [row for row in out["rows"] if _is_control(row)]
    if controls:
        out["control_ok"] = all(row["verdict"] == "warm" for row in controls)
    if out["control_ok"] is False and out["rows"] and max(row["read"] for row in out["rows"]) == 0:
        smallest = min(row["prev_prompt"] for row in out["rows"])
        out["checks"].append(
            f"not one request in this run read a token back from cache. With a control this short that points at "
            f"the prompt, not the clock: at {smallest} tokens it may be below the provider's minimum cacheable size "
            "(z.ai caches nothing under about 4.1K tokens) — raise --blob-words and run again")
    return out


def _arm_lines(arm: str, summary: Dict[str, Any]) -> List[str]:
    """The arm's lines. The verdict is a conclusion only on the strength of this arm's own
    control: a failed one makes it inconclusive, a missing one leaves the cold verdicts caveated."""
    wire = ", ".join(f"{key} x{count}" for key, count in sorted(summary["ttl_on_wire"].items())) or "nothing measured"
    lines = [f"{arm} — {summary['sessions']} session(s) measured · TTL on the wire: {wire}"]
    if not summary["sessions"]:
        lines.append("  no complete session")
        return lines
    warm, cold = summary["warm_through_s"], summary["cold_from_s"]
    control = summary.get("control")
    if control == "failed":
        verdict = "inconclusive: the control session was not warm (see checks)"
    else:
        if warm is not None and cold is None:
            longest = not summary["partial"] or warm >= max(summary["partial"])
            verdict = ((f"still served from cache after {fmt_duration(warm)} of idle — the longest gap measured; "
                        "nothing showed the cache dying") if longest else
                       (f"still served from cache after {fmt_duration(warm)} of idle, partial after that; "
                        "nothing showed the cache dying"))
        elif warm is None and cold is not None:
            verdict = f"already cold at {fmt_duration(cold)} of idle"
        elif warm is not None and cold is not None:
            if abs(warm - cold) < 1.0:
                verdict = f"both warm and cold after {fmt_duration(warm)} of idle"
            elif cold < warm:
                verdict = f"warm as late as {fmt_duration(warm)} of idle and cold as early as {fmt_duration(cold)}"
            else:
                verdict = f"served from cache through {fmt_duration(warm)} of idle, gone by {fmt_duration(cold)}"
        else:
            verdict = "only partial readings"
        if control != "warm" and cold is not None:
            verdict += " — no control session in this arm: a cold verdict may be a prefix that was not reproduced"
    lines.append("  " + verdict)
    if summary["mixed"]:
        span = (f"between {fmt_duration(cold)} and {fmt_duration(warm)} of idle"
                if warm - cold >= 1.0 else f"at about {fmt_duration(warm)} of idle")
        lines.append(f"  samples disagree {span} ({len(summary['warm'])} warm, {len(summary['cold'])} cold): "
                     "eviction is not a fixed timer, or that is the edge")
    if summary["partial"]:
        lines.append("  partial at " + ", ".join(fmt_duration(i) for i in summary["partial"]) + " of idle")
    return lines


def _late_lines(summary: Dict[str, Any]) -> List[str]:
    """The pings that did not land at the gap they were asked for: readings at another idle."""
    return [f"{row['label']}: pinged after {fmt_duration(row['idle_s'])} of idle, asked "
            f"{fmt_duration(row['gap_min'] * 60)} — a reading at that idle, not a sample of the gap it was asked for"
            for row in summary["rows"] if not _on_time(row)]


def _comparison_lines(summary: Dict[str, Any]) -> List[str]:
    """Where two arms were measured at the same gap, which one was still warm.

    Only pings that landed at the gap they were asked for are compared; a late one is a
    reading at another idle and is named by ``_late_lines``. An arm counts as cold at a gap
    only when every replicate there is cold, and as warm when any replicate is: one lucky
    sample is not a lifetime, and one unlucky one is not a death. An arm without a warm
    control of its own is not compared: its cold verdicts are not conclusions."""
    lines = []
    on_time = [row for row in summary["rows"] if _on_time(row)]
    names = list(summary["arms"])
    shown = lambda gaps: ", ".join(fmt_duration(g * 60) for g in gaps)  # noqa: E731
    for index, first in enumerate(names):
        for second in names[index + 1:]:
            gaps = sorted({row["gap_min"] for row in on_time if row["arm"] == first}
                          & {row["gap_min"] for row in on_time if row["arm"] == second})
            if not gaps:
                continue
            uncontrolled = [name for name in (first, second) if summary["arms"][name].get("control") != "warm"]
            if uncontrolled:
                lines.append(f"{first} and {second} are not compared: "
                             f"{uncontrolled[0]} has no warm control session of its own")
                continue
            verdicts: Dict[Tuple[str, float], set] = {}
            for row in on_time:
                verdicts.setdefault((row["arm"], row["gap_min"]), set()).add(row["verdict"])
            second_wins = [g for g in gaps if verdicts[(first, g)] == {"cold"} and "warm" in verdicts[(second, g)]]
            first_wins = [g for g in gaps if verdicts[(second, g)] == {"cold"} and "warm" in verdicts[(first, g)]]
            if second_wins:
                lines.append(f"{second} was still warm where {first} was cold: after {shown(second_wins)} of idle")
            if first_wins:
                lines.append(f"{first} was still warm where {second} was cold: after {shown(first_wins)} of idle")
            if not second_wins and not first_wins:
                split = [g for g in gaps if verdicts[(first, g)] != verdicts[(second, g)]]
                # Not one gap where one arm was all cold and the other warm. What is left of a
                # difference is replicates that disagree, or a partial reading on one side.
                torn = [g for g in split if len(verdicts[(first, g)]) > 1 or len(verdicts[(second, g)]) > 1]
                single = [g for g in split if g not in torn]
                if not split:
                    lines.append(f"{first} and {second} behaved alike at the gaps both measured: {shown(gaps)}")
                if torn:
                    lines.append(f"{first} and {second} differ only where a replicate disagrees with its twin "
                                 f"({shown(torn)}): measure those gaps again before concluding anything")
                for g in single:
                    (one,), (other,) = verdicts[(first, g)], verdicts[(second, g)]
                    lines.append(f"{first} and {second} differ only by a partial reading after {shown([g])} of idle "
                                 f"({first} {one}, {second} {other}): neither a lifetime nor a death")
    return lines


def render_report(state: Dict[str, Any]) -> str:
    """The report of one run: a row per measured session, a verdict per arm, where the
    arms differ, and the checks."""
    summary = summarize(state)
    order = {arm: index for index, arm in enumerate(state["arms"])}
    lines = [
        f"cache-probe run {state['run_id']} — {state['status']}",
        f"profile {state.get('profile') or '(inherited env)'} · model {state.get('model') or '(harness default)'} · "
        f"upstream {state.get('upstream') or '?'} · claude {state.get('claude_version') or '?'}",
        f"started {iso_utc(state.get('started_ts'))} · finished {iso_utc(state.get('finished_ts'))} · "
        f"{len(state['sessions'])} sessions · {state['blob_words']}-word blobs",
        "",
        f"{'arm':10} {'asked gap':>9} {'actual idle':>11} {'warm prompt':>11} {'read back':>9} {'fresh':>6} "
        f"{'coverage':>8} {'verdict':7} {'ttl':4}",
    ]
    for row in sorted(summary["rows"], key=lambda row: (order.get(row["arm"], 99), row["idle_s"])):
        lines.append(f"{row['arm']:10} {fmt_duration(row['gap_min'] * 60):>9} {fmt_duration(row['idle_s']):>11} "
                     f"{row['prev_prompt']:>11} {row['read']:>9} {row['fresh']:>6} {row['coverage']:>8.3f} "
                     f"{row['verdict']:7} {str(row['ttl']):4}")
    for item in summary["incomplete"]:
        lines.append(f"  not measured — {item}")
    lines.append("")
    for arm, arm_summary in summary["arms"].items():
        lines += _arm_lines(arm, arm_summary)
    lines += _late_lines(summary)
    if len(summary["arms"]) > 1:
        lines += _comparison_lines(summary)
    lines += ["", "checks"]
    lines += [f"  ! {check}" for check in summary["checks"]] or ["  all passed"]
    return "\n".join(lines)


def plan_text(state: Dict[str, Any], run_dir: Path) -> str:
    """What ``run --dry-run`` prints: everything the run will do, with no secret in it."""
    sessions = state["sessions"]
    longest = max(s["gap_min"] for s in sessions) * 60
    lines = [
        f"run {state['run_id']}: {len(sessions)} sessions, {2 * len(sessions)} turns, wall about "
        f"{fmt_duration(longest + len(sessions) * state['stagger_s'])}",
        f"profile {state.get('profile') or '(inherited ANTHROPIC_* env)'} · model "
        f"{state.get('model') or '(the harness default; --model pins it)'} · upstream {state['upstream']}",
        f"claude {state['claude_bin']} ({state.get('claude_version') or '?'}) · blobs of {state['blob_words']} words · "
        f"state directory {run_dir}",
        "arms (what a turn's environment gets on top of the profile):",
    ]
    for name, info in state["arms"].items():
        shown = ", ".join(f"{key}={value}" for key, value in info["env"].items()) or "nothing"
        gaps = ", ".join(fmt_duration(g * 60) for g in state["gaps_by_arm"][name])
        lines.append(f"  {name}: {shown} → TTL expected on the wire: {info['expected_ttl'] or 'automatic'}; gaps {gaps}")
    lines.append("sessions:")
    lines += [f"  {s['label']:20} {s['id']}" for s in sessions]
    return "\n".join(lines)


# ── CLI ──────────────────────────────────────────────────────────────────

def find_run(root: Path, run_id: Optional[str]) -> Path:
    """The run directory of ``run_id`` (a unique prefix will do), or of the latest run."""
    runs = root / "runs"
    if not run_id:
        latest = sorted(runs.glob("*/state.json"))
        if not latest:
            raise FileNotFoundError(f"no run under {runs}")
        return latest[-1].parent
    if not re.match(r"^[A-Za-z0-9-]+$", run_id):
        raise ValueError(f"bad run id {run_id!r}")
    exact = runs / run_id
    if exact.is_dir():
        return exact
    hits = sorted(p for p in runs.glob(f"{run_id}*") if p.is_dir())
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise FileNotFoundError(f"no run {run_id!r} under {runs}")
    raise RuntimeError(f"run id {run_id!r} is ambiguous: " + ", ".join(p.name for p in hits))


def upstream_of(env: Dict[str, str]) -> str:
    """Where the requests go: the base URL's host and port — never a user or a password in it —
    or a note that the default is used."""
    url = env.get("ANTHROPIC_BASE_URL") or ""
    secrets = secret_values(env)
    try:
        split = urlsplit(url)
        host = f"{split.hostname}:{split.port}" if split.port is not None else split.hostname
    except ValueError:                             # a port that is not a number
        return "(unparseable base URL)"
    return host or redact(url, secrets) or "(Claude Code's own endpoint)"


def _claude_version(claude_bin: str, base: Dict[str, str]) -> str:
    try:
        proc = subprocess.run([claude_bin, "--version"], capture_output=True, text=True, timeout=60,
                              env={k: v for k, v in base.items() if k in ("PATH", "HOME")})
        return (proc.stdout or proc.stderr).strip().split(" ")[0] or "?"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "?"


def cmd_transcripts(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    files = [Path(f) for f in (ns.file or [])] or None
    projects = ns.projects or projects_dir(environ)
    result = analyze_transcripts(projects, ns.days, ns.model or [], ns.min_prefix, ns.include_flagged,
                                 ns.include_probe, files=files)
    print(json.dumps(result, indent=1) if ns.json else render_transcripts(result, ns.min_idle, ns.list))
    return 0


def cmd_run(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    arms = [parse_arm(spec) for spec in (ns.arm or ["default"])]
    names = [name for name, _ in arms]
    if len(set(names)) != len(names):
        raise ValueError("an arm name is used twice")
    gaps = parse_gaps(ns.gaps)
    gaps_by_arm: Dict[str, List[float]] = {}
    for spec in (ns.gaps_for or []):
        arm, eq, text = spec.partition("=")
        arm = arm.strip()
        if not eq or arm not in names:
            raise ValueError(f"--gaps-for wants ARM=g1,g2 with an arm of this run; got {spec!r}")
        gaps_by_arm[arm] = parse_gaps(text)
    for name in names:
        gaps_by_arm.setdefault(name, list(gaps))
    if ns.replicates < 1:
        raise ValueError("--replicates is at least 1")
    if ns.blob_words < 1:
        # An empty blob leaves only the shared static prefix: nothing of the session's own to measure.
        raise ValueError("--blob-words is at least 1")
    claude_bin = ns.claude_bin or shutil.which("claude")
    if not claude_bin:
        raise ValueError("claude is not on PATH; pass --claude-bin /path/to/claude")
    base = base_env(environ, ns.profile, ns.profiles)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:4]
    state = {
        "version": RUN_VERSION, "run_id": run_id, "status": "running", "started_ts": time.time(),
        "profile": ns.profile, "model": ns.model, "upstream": upstream_of(base),
        "claude_bin": claude_bin, "claude_version": _claude_version(claude_bin, base),
        "arms": {name: {"env": public_env(env), "expected_ttl": expected_ttl({**base, **env})} for name, env in arms},
        "gaps_by_arm": gaps_by_arm, "replicates": ns.replicates, "stagger_s": ns.stagger,
        "blob_words": ns.blob_words, "turn_timeout_s": ns.turn_timeout, "base_env": public_env(base),
        "sessions": build_plan(run_id, arms, gaps_by_arm, ns.replicates), "worker": None,
    }
    run_dir = state_root(environ) / "runs" / run_id
    if ns.dry_run:
        print(plan_text(state, run_dir))
        return 0
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "work").mkdir()
    save_state(run_dir, state)
    if ns.foreground:
        for key in (STATE_ROOT_ENV, "CLAUDE_CONFIG_DIR"):    # as spawn_worker hands them to a detached worker
            if environ.get(key):
                base[key] = environ[key]
        # The worker reads the transcripts where CLAUDE_CONFIG_DIR says; the turns must write there too.
        return run_worker(run_dir, world=RealWorld(projects_dir(environ), run_dir / "work"), base=base,
                          arm_envs=dict(arms))
    # The worker owns state.json from here on: nothing is written after the spawn.
    pid = spawn_worker(run_dir, base, dict(arms), environ)
    print(f"run {run_id} started: worker pid {pid} · {len(state['sessions'])} sessions · state {run_dir}")
    print(f"follow it:  .claude/bin/cache-probe status {run_id}    (also: report · wait · stop · resume · clean)")
    return 0


#: How long after a worker is spawned ``status`` and ``wait`` take a run without a worker record
#: for one that is still starting rather than for one whose worker never came up. A worker writes
#: its record within a second; the first second of a run and of every ``resume`` look the same.
WORKER_START_GRACE_S = 90.0


def _run_open(state: Dict[str, Any]) -> Tuple[bool, bool]:
    """(still in progress, its worker is there or just starting).

    ``worker_spawned_ts`` is written by ``resume``; a run made by ``run`` falls back to
    ``started_ts``, set moments before its worker is spawned.
    """
    open_ = state.get("status") == "running"
    spawned = state.get("worker_spawned_ts") or state.get("started_ts", 0)
    starting = open_ and not state.get("worker") and time.time() - spawned < WORKER_START_GRACE_S
    return open_, worker_alive(state) or starting


def cmd_status(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    run_dir = find_run(state_root(environ), ns.run_id)
    state = load_state(run_dir)
    open_, busy = _run_open(state)
    alive = worker_alive(state)
    if ns.json:
        print(json.dumps({"run_id": state["run_id"], "status": state["status"], "worker_alive": alive,
                          "upstream": state.get("upstream"), "model": state.get("model"),
                          "measured": sum(1 for s in state["sessions"] if s["ping"]["status"] == "done"),
                          "sessions": len(state["sessions"])}, indent=1))
        return 0
    measured = sum(1 for s in state["sessions"] if s["ping"]["status"] == "done")
    broken = sum(1 for s in state["sessions"] if s["warm"]["status"] == "failed" or s["ping"]["status"] == "failed")
    lines = [
        f"run {state['run_id']} — {state['status']}",
        f"profile {state.get('profile') or '(inherited env)'} · model {state.get('model') or '(harness default)'} · "
        f"upstream {state.get('upstream') or '?'} · claude {state.get('claude_version') or '?'}",
        f"started {iso_utc(state.get('started_ts'))} · finished {iso_utc(state.get('finished_ts'))}",
        "worker: " + (f"pid {(state.get('worker') or {}).get('pid')}, running" if alive
                      else "starting" if busy else "not running (resume continues the run)"),
        f"sessions: {len(state['sessions'])} total · {measured} measured · {broken} failed · "
        f"{len(state['sessions']) - measured - broken} still to go",
    ]
    events = _due_events(state, time.time(), state["stagger_s"]) if open_ else []
    if events:
        due, session, kind = events[0]
        lines.append(f"next: {kind} of {session['label']} in {fmt_duration(max(0.0, due - time.time()))} · "
                     f"everything done in about {fmt_duration(max(0.0, _horizon(state, time.time()) - time.time()))}")
    print("\n".join(lines))
    return 0


def _horizon(state: Dict[str, Any], now: float) -> float:
    """When the last turn of the plan is due — counting the ping of a session that is not
    warmed yet as its gap from now, which is the soonest it could be sent."""
    latest = now
    for session in state["sessions"]:
        if session["warm"]["status"] == "pending":
            latest = max(latest, now + session["gap_min"] * 60)
        elif session["ping"]["status"] == "pending":
            sent = (session["warm"].get("request") or {}).get("ts") or now
            latest = max(latest, sent + session["gap_min"] * 60)
    return latest


def cmd_report(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    state = load_state(find_run(state_root(environ), ns.run_id))
    if ns.json:
        print(json.dumps({"run_id": state["run_id"], "status": state["status"], "summary": summarize(state),
                          "sessions": state["sessions"]}, indent=1))
    else:
        print(render_report(state))
    return 0


def cmd_wait(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    """Block until the run ends (done, stopped, failed, or its worker is gone), then report."""
    run_dir = find_run(state_root(environ), ns.run_id)
    while True:
        state = load_state(run_dir)
        open_, alive = _run_open(state)
        if not open_ or not alive:
            break
        time.sleep(5)
    print(render_report(state))
    if open_:
        print(f"\nthe worker is gone while the run is still open — `cache-probe resume {state['run_id']}` continues it")
        return 1
    return 0 if state["status"] == "done" else 1


def cmd_stop(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    run_dir = find_run(state_root(environ), ns.run_id)
    state = load_state(run_dir)
    if state["status"] != "running":
        print(f"run {state['run_id']} is already {state['status']}")
        return 0
    (run_dir / "STOP").touch()
    if not worker_alive(state):
        state["status"] = "stopped"
        save_state(run_dir, state)
        print(f"run {state['run_id']} stopped (its worker was not running)")
    else:
        print(f"run {state['run_id']}: stop requested — a waiting worker ends within seconds, a turn in flight "
              f"first finishes (up to its {state.get('turn_timeout_s', 240):.0f}s timeout); "
              "`cache-probe resume` continues it")
    return 0


def cmd_resume(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    run_dir = find_run(state_root(environ), ns.run_id)
    state = load_state(run_dir)
    if _run_open(state)[1]:                # a worker that is running, winding down, or still starting
        print(f"cache-probe resume: run {state['run_id']} already has a worker", file=sys.stderr)
        return 3
    if state["status"] == "done":
        print(f"run {state['run_id']} is done; there is nothing to resume")
        return 0
    profile = ns.profile or state.get("profile")
    base = base_env(environ, profile, ns.profiles)
    upstream = upstream_of(base)
    if state.get("upstream") and upstream != state["upstream"]:
        # Sessions warmed through one route and pinged through another read cold for a reason that
        # has nothing to do with the clock.
        raise ValueError(f"the run measured {state['upstream']} and this shell would send to {upstream}: resume it "
                         "from the environment or the profile it was started with, or start a new run")
    arms = {}
    for name, info in state["arms"].items():
        arm = {}
        for key, value in info["env"].items():
            if value != "***":
                arm[key] = value
                continue
            # Masked by its name — a knob like CLAUDE_CODE_MAX_OUTPUT_TOKENS as much as a real
            # secret — and kept nowhere else: the environment this shell resumes from must carry it.
            if environ.get(key) is None:
                raise ValueError(f"arm {name!r} keeps {key} masked and this shell does not carry it; export it to "
                                 "resume, or start a new run")
            arm[key] = environ[key]
        arms[name] = arm
    (run_dir / "STOP").unlink(missing_ok=True)
    state["status"] = "running"
    state.pop("finished_ts", None)                     # open again; the worker sets it when it ends
    state["worker"] = None                             # the new worker writes its own record once it is up …
    state["worker_spawned_ts"] = time.time()           # … until then status and wait count the run as starting
    save_state(run_dir, state)
    pid = spawn_worker(run_dir, base, arms, environ)
    print(f"run {state['run_id']} resumed: worker pid {pid}")
    return 0


def cmd_list(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    states = []
    for path in sorted((state_root(environ) / "runs").glob("*/state.json")):
        try:
            states.append(load_state(path.parent))
        except (OSError, ValueError):
            continue
    if not states:
        print("no runs")
    for state in states:
        measured = sum(1 for s in state["sessions"] if s["ping"]["status"] == "done")
        print(f"{state['run_id']:22} {state['status']:8} {len(state['sessions']) - measured:>3} to go · "
              f"profile {state.get('profile') or '(env)'} · model {state.get('model') or '(default)'} · "
              f"{iso_utc(state.get('started_ts'))}")
    return 0


def cmd_clean(ns: argparse.Namespace, environ: Dict[str, str]) -> int:
    """Delete what a run left in Claude Code's own directories: its session transcripts, the
    project directory of its work directory (once it is empty), and the work directory itself.
    The run directory — state, events, report — stays as the evidence. Safe to repeat: a second
    pass finds nothing and says so.

    Without a run id every run is swept, and only finished ones are: a stopped or interrupted
    run can still be resumed, and its warmed sessions are those transcripts. A run named on the
    command line is deleted whatever its status — never under a worker that is running or
    starting."""
    root = state_root(environ)
    runs = [find_run(root, ns.run_id)] if ns.run_id else sorted(p.parent for p in (root / "runs").glob("*/state.json"))
    projects, removed, pruned = projects_dir(environ), 0, 0
    unfinished: List[str] = []
    for run_dir in runs:
        state = load_state(run_dir)
        if _run_open(state)[1]:                # a worker that is running, winding down, or still starting
            print(f"skipped {state['run_id']}: still running (stop it first)")
            continue
        finished = state["status"] == "done"
        if not finished and not ns.run_id:
            print(f"skipped {state['run_id']}: {state['status']}, not finished — `resume` continues it; "
                  f"`cache-probe clean {state['run_id']}` deletes it anyway")
            continue
        touched = set(projects.glob(f"*{state['run_id']}*"))     # the work directory's own project
        for session in state["sessions"]:
            for path in projects.glob(f"*/{session['id']}.jsonl"):
                path.unlink()
                touched.add(path.parent)
                removed += 1
            for path in projects.glob(f"*/{session['id']}"):
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                    touched.add(path.parent)
        shutil.rmtree(run_dir / "work", ignore_errors=True)
        for directory in touched:
            _rmdir_if_empty(directory / "memory")    # auto-memory's home: created empty for any session
            pruned += int(_rmdir_if_empty(directory))
        if not finished:
            unfinished.append(f"{state['run_id']} ({state['status']})")
    print(f"removed {removed} probe transcripts; emptied project directories removed: {pruned}; "
          "the work directories are gone and the run directories stay as evidence")
    if unfinished:
        print("not finished, so `resume` cannot continue their warmed sessions: " + ", ".join(unfinished))
    return 0


def _rmdir_if_empty(directory: Path) -> bool:
    """Remove ``directory`` when it exists and holds nothing. Never raises."""
    try:
        next(directory.iterdir())
    except StopIteration:
        pass
    except OSError:
        return False
    try:
        directory.rmdir()
    except OSError:
        return False
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cache-probe",
        description="How long does a provider really serve a prompt prefix from cache?",
        epilog="exit codes: 0 ok, 1 error or stopped, 2 usage, 3 refused (a worker already has the run)",
    )
    sub = parser.add_subparsers(dest="verb", metavar="VERB")
    sub.required = True

    t = sub.add_parser("transcripts", help="how long caches really lived, from existing sessions (no API calls)")
    t.add_argument("--days", type=float, default=30.0, help="look at transcripts modified within this many days (30)")
    t.add_argument("--model", action="append", help="keep pairs whose model contains this (repeatable)")
    t.add_argument("--min-prefix", type=int, default=DEFAULT_MIN_PREFIX,
                   help="drop pairs whose earlier prompt is smaller than this many tokens (20000)")
    t.add_argument("--min-idle", type=float, default=300.0, help="with --list: the smallest idle to list, seconds (300)")
    t.add_argument("--include-flagged", action="store_true",
                   help="keep pairs with a boundary, a changed shape or model between the requests")
    t.add_argument("--include-probe", action="store_true", help="do not skip this tool's own probe sessions")
    t.add_argument("--list", action="store_true", help="also print every pair with at least --min-idle of idle")
    t.add_argument("--json", action="store_true", help="the pairs and statistics as JSON")
    t.add_argument("--projects", help="Claude Code's projects directory (default ~/.claude/projects)")
    t.add_argument("--file", action="append", help="read this transcript instead of scanning (repeatable)")

    r = sub.add_parser("run", help="warm and ping headless sessions after chosen idle gaps, on one or more arms")
    r.add_argument("--profile", help="a profile of ~/.claude/profiles.toml; without it the caller's ANTHROPIC_* are used")
    r.add_argument("--profiles", help="the profiles TOML to read (default ~/.claude/profiles.toml)")
    r.add_argument("--model", help="the model argument for claude -p (without it the harness picks its default)")
    r.add_argument("--arm", action="append", metavar="NAME[;KEY=VALUE...]",
                   help="an arm: a preset (%s) or NAME;KEY=VALUE;KEY=VALUE (repeatable; default: default)"
                        % ", ".join(sorted(ARM_PRESETS)))
    r.add_argument("--gaps", default=DEFAULT_GAPS, metavar="MINUTES",
                   help="idle gaps in minutes, comma separated (default %s); the wall time is the longest" % DEFAULT_GAPS)
    r.add_argument("--gaps-for", action="append", metavar="ARM=MINUTES", help="other gaps for one arm (repeatable)")
    r.add_argument("--replicates", type=int, default=2, help="sessions per arm and gap (default 2)")
    r.add_argument("--stagger", type=float, default=8.0, help="seconds between the warm turns (default 8)")
    r.add_argument("--blob-words", type=int, default=6000,
                   help="unique words per session, about 1.5 tokens each (6000: a prompt near 11K tokens, well "
                        "above the smallest prompt a provider will cache)")
    r.add_argument("--turn-timeout", type=float, default=240.0, help="seconds a single turn may take (240)")
    r.add_argument("--claude-bin", help="the claude executable (default: the one on PATH)")
    r.add_argument("--dry-run", action="store_true", help="print the plan and start nothing")
    r.add_argument("--foreground", action="store_true",
                   help="run the worker in this process instead of detaching it (for a supervisor)")

    for verb, help_text in (("status", "progress of a run"), ("report", "what a run showed"),
                            ("wait", "block until a run ends, then report"),
                            ("stop", "stop a run (a turn in flight finishes first)"),
                            ("resume", "continue a stopped or interrupted run"),
                            ("clean", "delete a run's transcripts and work directory (no RUN: finished runs only)")):
        p = sub.add_parser(verb, help=help_text)
        p.add_argument("run_id", nargs="?", help="a run id or its unique prefix (default: the latest run)")
        if verb in ("status", "report"):
            p.add_argument("--json", action="store_true")
        if verb == "resume":
            p.add_argument("--profile", help="the profile again, if the run had one and it is not in state")
            p.add_argument("--profiles", help="the profiles TOML to read")
    sub.add_parser("list", help="every run under the state root")
    return parser


def cli(argv: Optional[Sequence[str]] = None, environ: Optional[Dict[str, str]] = None) -> int:
    """The CLI: ``argv`` and ``environ`` are parameters so tests pass their own."""
    environ = os.environ if environ is None else environ
    ns = build_parser().parse_args(list(argv) if argv is not None else None)
    verbs = {"transcripts": cmd_transcripts, "run": cmd_run, "status": cmd_status, "report": cmd_report,
             "wait": cmd_wait, "stop": cmd_stop, "resume": cmd_resume, "list": cmd_list, "clean": cmd_clean}
    try:
        return verbs[ns.verb](ns, environ)
    except KeyboardInterrupt:
        return 130
    except ValueError as exc:
        print(f"cache-probe {ns.verb}: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"cache-probe {ns.verb}: {exc}", file=sys.stderr)
        return 1


main = cli


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        sys.exit(run_worker(sys.argv[2]))
    sys.exit(cli())
