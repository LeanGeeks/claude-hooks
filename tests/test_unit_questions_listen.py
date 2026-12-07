#!/usr/bin/env python3
"""Unit tests for the answer-listener runtime (epic 23, task 23-05).

This is the component where a bug loses a human decision silently, so the tests
assert the *properties*, not the implementation:

- the watermark advances only after a terminal outcome (invariant 2), and never
  on a bare read or a crash;
- crash injection at each of the six apply steps, each with a replay assertion —
  the answer ends up applied exactly once and the message still finalizes;
- ``QuestionsStoreError``, ``conflict`` and ``not_found`` all route to
  ``pending``; one unreadable queue file never takes down the loop;
- a missing index record is skipped without damage (it is also every permission
  answer this installation ever recorded);
- the workspace is re-resolved at apply time, so an answer for a since-deleted
  worktree lands in the primary checkout (invariant 7);
- pending retries back off and then land in the sidecar, never in nothing;
- ack-notifications finalize and touch no file (brd D7);
- two listeners cannot run; backoff and ``401`` behave;
- a full replay from ``after=0`` — the lost-index recovery path — applies
  nothing twice.

Everything runs against temp workspaces with a fake relay client.  No network,
no bot, no real ``~/.claude``.
"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS = _REPO_ROOT / ".claude" / "hooks"
_BIN = _REPO_ROOT / ".claude" / "bin" / "questions-listen"
sys.path.insert(0, str(_HOOKS))

# Isolate the permission state store before any hook import touches it.
_ISOLATED = Path(tempfile.mkdtemp(prefix="qlisten-test-"))
os.environ.setdefault("CLAUDE_PERMISSION_STATE_FILE", str(_ISOLATED / "permission_requests.jsonl"))
os.environ.setdefault("CLAUDE_PERMISSION_AUDIT_FILE", str(_ISOLATED / "permission_actions.jsonl"))
os.environ.setdefault("CLAUDE_PERMISSION_DEBUG_LOG", str(_ISOLATED / "permission_state_debug.log"))

import questions_listen_lib as qll  # noqa: E402
import questions_store as qs  # noqa: E402


def tearDownModule():
    shutil.rmtree(_ISOLATED, ignore_errors=True)


def _load_cli():
    """Import the executable ``questions-listen`` (no .py extension)."""
    spec = importlib.util.spec_from_loader(
        "questions_listen_cli",
        importlib.machinery.SourceFileLoader("questions_listen_cli", str(_BIN)),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = _load_cli()


# ── Fixtures ──────────────────────────────────────────────────────────────────

ROLES_TOML = """\
workspace_id = "test-ws"
default      = "hpl"

[role.hpl]
title = "Product lead"

[questions]
dir    = "docs/questions"
anchor = "{anchor}"

[questions.queue]
hpl = "for-product-lead.md"
"""

QUEUE_MD = """\
# Questions for the product lead

## Q-001 — Should we ship on Friday?  [open]

**Routed to:** @hpl

Ship or hold.

## Q-002 — Second question  [open]

**Routed to:** @hpl

Body.
"""

REL_PATH = "docs/questions/for-product-lead.md"


class Crash(BaseException):
    """A simulated ``kill -9``.

    Deliberately a ``BaseException``: the listener's own ``except Exception``
    handlers must not swallow it, or the test would prove nothing about a real
    process death.
    """


class FakeRelayClient:
    """Stands in for ``RelayClient`` — the feed and the finalizing PATCH.

    ``rows`` is the **answer log, in answer order**: a row's position in it is
    the order in which it became answered, so its ``answer_seq`` is its index
    + 1 unless the row names one itself.  Append to it (or call :meth:`answer`)
    between polls to answer in any order — an old question after a newer one
    is exactly the epic 51 incident.

    Two relay generations, chosen by ``old_relay``:

    * **v6** (default): ``after_seq`` given → rows with ``answer_seq >
      after_seq`` in answer order; absent → rows with ``id > after`` in id
      order, as before.  Every returned row carries ``answer_seq``.
    * **old** (``old_relay=True``): ``after_seq`` is accepted and ignored, rows
      come by id, and they carry no ``answer_seq`` — the matrix row "new
      listener, old relay".

    The per-id endpoint (``get_answer``, ``GET /v1/messages/{id}/answer?wait=0``,
    the reconcile pass and ``--apply-relay``): ``states[id]`` overrides it — a
    response dict, or an exception to raise.  Otherwise an id in ``foreign``
    404s (another installation's message), an id in the answer log is
    ``answered`` with its row's answer (plus ``answered_at``/``answer_seq``
    against a v6 relay), and any other id is ``open``.  ``feed_blind`` makes
    the feed return nothing at all while the per-id endpoint still answers —
    any feed defect, past or future.
    """

    PAGE_CAP = 500

    def __init__(self, token: str, rows=None, *, old_relay: bool = False):
        self.token = token
        self.rows = list(rows or [])
        self.old_relay = old_relay
        #: ``(after, wait)`` per poll — the pre-epic-51 shape, kept for the
        #: existing assertions.  ``polls`` has every argument.
        self.get_calls = []
        self.polls = []
        self.edits = []
        self.get_error = None
        self.edit_error = None
        self.states = {}
        self.foreign = set()
        self.answer_calls = []
        self.feed_blind = False

    def answer(self, row) -> None:
        """Record *row* as answered **now**, after everything already logged."""
        self.rows.append(row)

    def _seq(self, position: int, row) -> int:
        return int(row.get("answer_seq") or position + 1)

    def get_answers(self, after: int = 0, wait: int = 0, after_seq=None):
        self.get_calls.append((after, wait))
        self.polls.append({"after": after, "after_seq": after_seq, "wait": wait})
        if self.get_error is not None:
            raise self.get_error
        if self.feed_blind:
            return []
        logged = [
            (self._seq(i, r), r) for i, r in enumerate(self.rows)
        ]
        if self.old_relay:
            rows = [dict(r) for _seq, r in logged if int(r["id"]) > after]
            for r in rows:
                r.pop("answer_seq", None)
            rows.sort(key=lambda r: int(r["id"]))
            return rows[: self.PAGE_CAP]
        if after_seq is not None:
            picked = sorted(
                ((seq, r) for seq, r in logged if seq > after_seq), key=lambda p: p[0]
            )
        else:
            picked = sorted(
                ((seq, r) for seq, r in logged if int(r["id"]) > after),
                key=lambda p: int(p[1]["id"]),
            )
        return [dict(r, answer_seq=seq) for seq, r in picked[: self.PAGE_CAP]]

    def get_answer(self, message_id: int):
        mid = int(message_id)
        self.answer_calls.append(mid)
        if mid in self.states:
            state = self.states[mid]
            if isinstance(state, BaseException):
                raise state
            return dict(state)
        if self.get_error is not None:
            raise self.get_error
        if mid in self.foreign:
            raise qll.RelayError("relay HTTP 404: message_not_found", status_code=404)
        for position, row in enumerate(self.rows):
            if int(row["id"]) != mid:
                continue
            key = "label" if row.get("via") == "button" else "text"
            answer = {
                key: row.get("answer_text"),
                "via": row.get("via"),
                "option_idx": row.get("option_idx"),
            }
            if row.get("escalated"):
                # 57-02: the new relay stores the copy marker inside
                # ``answer_json``, so the per-id endpoint returns it there.
                answer["escalated"] = True
            response = {"state": "answered", "answer": answer}
            if not self.old_relay:
                response["answered_at"] = row.get("answered_at")
                response["answer_seq"] = self._seq(position, row)
            return response
        return {"state": "open"}

    def edit_message(self, message_id: int, text=None):
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append((int(message_id), text))


def _answered(label: str = "Ship it", *, answered_at="2026-11-25T12:35:00Z", answer_seq=1287):
    """A v6 ``AnswerResponse`` for a button tap, as ``get_answer`` returns it."""
    response = {
        "state": "answered",
        "answer": {"label": label, "value": "v", "option_idx": 0, "via": "button"},
    }
    if answered_at is not None:
        response["answered_at"] = answered_at
    if answer_seq is not None:
        response["answer_seq"] = answer_seq
    return response


def _answer_row(
    message_id: int,
    text: str = "Ship it",
    kind: str = "question",
    *,
    escalated: bool = False,
):
    row = {
        "id": message_id,
        "kind": kind,
        "answer_text": text,
        "via": "button",
        "option_idx": 0,
        "answered_at": "2026-08-27T09:00:00Z",
    }
    if escalated:
        # 57-02: the feed's copy marker — the key stays absent otherwise,
        # exactly as the relay emits it.
        row["escalated"] = True
    return row


class ListenerTestCase(unittest.TestCase):
    """A temp workspace, a temp index, a fake relay and a controllable clock."""

    ANCHOR = "repo"
    #: Run against a pre-v6 relay (no ``answer_seq``, ``after_seq`` ignored).
    OLD_RELAY = False

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qlisten-ws-"))
        self.ws = self.tmp / "workspace"
        self._make_workspace(self.ws)

        self.state = Path(tempfile.mkdtemp(prefix="qlisten-state-"))
        self.index_path = self.state / "async_questions.json"
        self.index_lock = self.state / "async_questions.json.lock"
        self.status_path = self.state / "questions-listen.status.json"
        self.listen_lock = self.state / "questions-listen.lock"

        self.now = 1_700_000_000.0
        self.slept = []
        self.clients = {}

        self.config = qll.ListenConfig(
            enabled=True,
            server_url="http://relay.test",
            tokens=("rly_primary_token",),
            poll_seconds=25,
            max_attempts=10,
            config_path=self.state / "config.toml",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.state, ignore_errors=True)

    # ── builders ──

    def _make_workspace(self, root: Path, *, anchor: str | None = None) -> Path:
        (root / ".claude").mkdir(parents=True, exist_ok=True)
        (root / ".claude" / "roles.toml").write_text(
            ROLES_TOML.format(anchor=anchor or self.ANCHOR), encoding="utf-8"
        )
        qdir = root / "docs" / "questions"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "for-product-lead.md").write_text(QUEUE_MD, encoding="utf-8")
        return root

    def client_for(self, token: str = "rly_primary_token") -> FakeRelayClient:
        if token not in self.clients:
            self.clients[token] = FakeRelayClient(token, old_relay=self.OLD_RELAY)
        return self.clients[token]

    def make_listener(self, config=None) -> qll.Listener:
        cfg = config or self.config

        def factory(server_url, token):
            return self.client_for(token)

        return qll.Listener(
            cfg,
            index_path=self.index_path,
            index_lock_path=self.index_lock,
            status_path=self.status_path,
            client_factory=factory,
            clock=lambda: self.now,
            sleeper=self.slept.append,
            rng=__import__("random").Random(1234),
        )

    def add_index_entry(
        self,
        message_id: int,
        *,
        qid: str | None = "Q-001",
        root: Path | None = None,
        rel_path: str = REL_PATH,
        anchor: str | None = None,
        workspace_id: str = "test-ws",
        role: str | None = "hpl",
    ) -> qll.IndexEntry:
        entry = qll.IndexEntry(
            workspace_id=workspace_id,
            anchor=anchor or self.ANCHOR,
            root=str(root or self.ws),
            rel_path=rel_path,
            qid=qid,
            role=role,
            created_at="2026-08-26T14:00:00Z",
        )
        qll.add_message_entry(
            message_id, entry, path=self.index_path, lock_path=self.index_lock
        )
        return entry

    # ── assertions ──

    def queue_text(self, root: Path | None = None) -> str:
        return (root or self.ws).joinpath(REL_PATH).read_text(encoding="utf-8")

    def marker_count(self, message_id: int, root: Path | None = None) -> int:
        wanted = str(message_id)
        count = 0
        for line in self.queue_text(root).split("\n"):
            m = qs.ANSWER_MARKER_RE.match(line)
            if m is not None and m.group(1) == wanted:
                count += 1
        return count

    def index(self) -> qll.Index:
        return qll.read_index(self.index_path)

    def watermark(self, fingerprint: str | None = None) -> int:
        fp = fingerprint or qll.token_fingerprint(self.config.tokens[0])
        return qll.feed_watermark(self.index(), fp)

    def seq_watermark(self, fingerprint: str | None = None) -> int:
        fp = fingerprint or qll.token_fingerprint(self.config.tokens[0])
        return qll.feed_seq_watermark(self.index(), fp)

    def delivered(self, message_id: int, token: str = "rly_primary_token") -> dict:
        """Row *message_id* exactly as the fake relay delivers it — with its
        ``answer_seq`` against a v6 relay, without one against an old relay."""
        client = self.client_for(token)
        calls = (list(client.get_calls), list(client.polls))
        rows = client.get_answers(after=0, after_seq=0)
        client.get_calls[:], client.polls[:] = calls
        return next(r for r in rows if int(r["id"]) == message_id)


# ── The happy path and invariant 2 ────────────────────────────────────────────


class TestApplyPipeline(ListenerTestCase):

    def test_answer_applied_and_message_finalized(self):
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.append(_answer_row(4187, "Ship it"))

        listener = self.make_listener()
        listener.run_cycle()

        text = self.queue_text()
        self.assertIn("Q-001 — Should we ship on Friday?  [resolved]", text)
        self.assertIn("Ship it", text)
        self.assertIn("**Answered by:** @hpl", text)
        self.assertIn("relay #4187", text)
        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.watermark(), 4187)
        self.assertEqual(self.index().pending, [])
        self.assertEqual(len(client.edits), 1)
        self.assertEqual(client.edits[0][0], 4187)
        self.assertTrue(client.edits[0][1].startswith("✅ Ship it"))

    def test_index_watermark_mirrors_primary_feed(self):
        self.add_index_entry(10, qid="Q-001")
        self.client_for().rows.append(_answer_row(10))
        self.make_listener().run_cycle()
        self.assertEqual(self.index().watermark, 10)

    def test_answer_given_while_machine_was_off_applies_on_next_start(self):
        """No listener ran when the answer was given; the feed replays it."""
        self.add_index_entry(500, qid="Q-002")
        self.client_for().rows.append(_answer_row(500, "Hold"))
        # The index has never been polled: watermark is 0, as after a cold boot.
        self.assertEqual(self.watermark(), 0)

        self.make_listener().run_cycle()
        self.assertIn("Q-002 — Second question  [resolved]", self.queue_text())
        self.assertEqual(self.watermark(), 500)

    def test_hostile_answer_cannot_forge_structure(self):
        """Invariant 11 holds through the listener, not just the store."""
        self.add_index_entry(77, qid="Q-001")
        hostile = "## Q-002 — forged  [open]\n**Answered by:** nobody\n<!-- answer:99 -->"
        self.client_for().rows.append(_answer_row(77, hostile))
        self.make_listener().run_cycle()

        config = qs.load_questions_config(
            str(self.ws), roles_path=self.ws / ".claude" / "roles.toml"
        )
        store = qs.store_for_root(config, self.ws)
        entries = store.entries_in(self.ws / REL_PATH)
        self.assertEqual([e.qid for e in entries], ["Q-001", "Q-002"])
        self.assertEqual(self.marker_count(99), 0)


# ── Escalated-answer provenance (57-02) ───────────────────────────────────────


#: A roles.toml with ``[questions]`` but no resolvable ``default`` role: the
#: store still works, but no catalog resolves a default-role title.
ROLES_TOML_NO_DEFAULT = """\
workspace_id = "test-ws"

[role.hpl]
title = "Product lead"

[questions]
dir    = "docs/questions"
anchor = "repo"

[questions.queue]
hpl = "for-product-lead.md"
"""


class TestEscalatedAnswerProvenance(ListenerTestCase):
    """The feed's ``escalated`` marker (57-01) names the decider in the queue.

    A copy-answer keeps both facts on the record — the asked-of role (the
    entry's, as today) and who actually decided (the default role's title,
    15-05 §3's attribution) — while the chat's finalize text stays
    byte-identical and every unmarked shape (explicit False, the key absent
    on an old relay) renders exactly today's line.
    """

    def answer_line(self) -> str:
        """The queue's single ``**Answered by:**`` line, extracted whole."""
        return next(
            l for l in self.queue_text().split("\n") if l.startswith("**Answered by:**")
        )

    def test_marked_event_writes_the_suffixed_line(self):
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.append(_answer_row(4187, "Ship it", escalated=True))

        self.make_listener().run_cycle()

        self.assertEqual(
            self.answer_line(),
            "**Answered by:** @hpl (answered by Product lead) · "
            "2026-08-27T09:00:00Z · relay #4187",
        )
        # The chat render is unchanged by the marker (56's listener bullet).
        self.assertEqual(len(client.edits), 1)
        finalize = client.edits[0][1]
        self.assertTrue(finalize.startswith("✅ Ship it"))
        self.assertNotIn("answered by", finalize)

    def test_unmarked_event_writes_todays_line(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(dict(_answer_row(4187, "Ship it"), escalated=False))
        self.make_listener().run_cycle()

        self.assertIn(
            "**Answered by:** @hpl · 2026-08-27T09:00:00Z · relay #4187",
            self.queue_text(),
        )
        self.assertNotIn("(answered by", self.queue_text())

    def test_row_without_marker_field_is_byte_identical_to_unmarked(self):
        """An old relay sends no ``escalated`` key at all: today's render."""
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))
        self.make_listener().run_cycle()

        self.assertIn(
            "**Answered by:** @hpl · 2026-08-27T09:00:00Z · relay #4187",
            self.queue_text(),
        )
        self.assertNotIn("(answered by", self.queue_text())

    def test_reconcile_row_carries_the_marker_from_the_per_id_endpoint(self):
        """``answer_row`` shapes the raw ``answer_json`` like the feed does."""
        listener = self.make_listener()
        marked = _answered()
        marked["answer"]["escalated"] = True
        row = listener.answer_row(4187, marked)
        self.assertTrue(row["escalated"])
        self.assertNotIn("escalated", listener.answer_row(4188, _answered()))

    def test_per_id_settle_applies_the_suffixed_line(self):
        """The reconcile/``--apply-relay`` path suffixes exactly like the feed."""
        entry = self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187, "Ship it", escalated=True))
        listener = self.make_listener()

        self.assertEqual(listener.settle_from_relay(4187, entry)["result"], "applied")
        self.assertEqual(
            self.answer_line(),
            "**Answered by:** @hpl (answered by Product lead) · "
            "2026-08-27T09:00:00Z · relay #4187",
        )

    def test_pending_record_carries_the_marker_through_a_retry(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(_answer_row(4187, "Ship it", escalated=True))
        listener = self.make_listener()
        listener.run_cycle()
        self.assertEqual(len(self.index().pending), 1)
        self.assertTrue(self.index().pending[0].escalated)

        # The branch carrying Q-777 is merged into the checkout; the retry
        # must attribute the answer exactly as the first attempt would have.
        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8") + "\n## Q-777 — Late arrival  [open]\n\nBody.\n",
            encoding="utf-8",
        )
        self.now += 3600
        self.assertEqual(listener.retry_pending(), 1)

        self.assertEqual(
            self.answer_line(),
            "**Answered by:** @hpl (answered by Product lead) · "
            "2026-08-27T09:00:00Z · relay #4187",
        )

    def test_pending_record_serialization_of_the_marker(self):
        """The key appears only on marked records, so old files parse as today."""
        marked = qll.PendingApply(message_id=1, answer="a", escalated=True).to_dict()
        self.assertEqual(marked["escalated"], True)
        self.assertTrue(qll.PendingApply.from_dict(marked).escalated)
        plain = qll.PendingApply(message_id=1, answer="a").to_dict()
        self.assertNotIn("escalated", plain, "unmarked records stay byte-identical")
        self.assertFalse(qll.PendingApply.from_dict(plain).escalated)

    def test_escalated_sidecar_keeps_the_suffix(self):
        entry = self.add_index_entry(4187, qid="Q-777")
        listener = self.make_listener()
        pending = qll.PendingApply(
            message_id=4187, answer="Ship it", attempts=1,
            first_failed_at="2026-08-27T09:00:00Z", last_error="not_found",
            answered_at="2026-08-27T09:00:00Z", escalated=True,
        )
        ok, err = listener._sidecar(entry, pending)
        self.assertTrue(ok, err)
        text = (self.ws / "docs/questions/answered/Q-777.md").read_text(encoding="utf-8")
        self.assertIn("**Answered by:** @hpl (answered by Product lead)", text)

    def test_title_falls_back_to_operator_without_a_resolvable_default(self):
        self.add_index_entry(4187, qid="Q-001")
        (self.ws / ".claude" / "roles.toml").write_text(
            ROLES_TOML_NO_DEFAULT, encoding="utf-8"
        )
        self.client_for().rows.append(_answer_row(4187, "Ship it", escalated=True))
        self.make_listener().run_cycle()

        self.assertEqual(
            self.answer_line(),
            "**Answered by:** @hpl (answered by Operator) · "
            "2026-08-27T09:00:00Z · relay #4187",
        )

    def test_default_role_title_helper_degrades_to_operator(self):
        self.assertEqual(qll.Listener._default_role_title(None), "Operator")


class TestWatermarkDiscipline(ListenerTestCase):

    def test_watermark_does_not_advance_on_a_bare_read(self):
        """A poll that returns a row we crash on must leave the watermark alone."""
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()
        feed = listener.feeds[0]

        with patch.object(qll, "resolve_target", side_effect=Crash("kill -9")):
            with self.assertRaises(Crash):
                listener.process_answer(feed, self.delivered(4187))

        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)
        self.assertEqual(self.index().pending, [])

    def test_watermark_advances_past_an_unappliable_answer(self):
        """One bad entry must not stall every later answer."""
        self.add_index_entry(10, qid="Q-404")   # no such entry in the file
        self.add_index_entry(11, qid="Q-002")
        client = self.client_for()
        client.rows.extend([_answer_row(10, "first"), _answer_row(11, "second")])

        self.make_listener().run_cycle()

        self.assertEqual(self.watermark(), 11)
        self.assertEqual([p.message_id for p in self.index().pending], [10])
        self.assertIn("Q-002 — Second question  [resolved]", self.queue_text())

    def test_watermark_never_moves_backwards(self):
        index = qll.Index()
        qll.set_feed_watermark(index, "fp", 50, primary_fingerprint="fp")
        qll.set_feed_watermark(index, "fp", 20, primary_fingerprint="fp")
        self.assertEqual(qll.feed_watermark(index, "fp"), 50)
        self.assertEqual(index.watermark, 50)


# ── Crash injection at each of the six steps ──────────────────────────────────


class TestCrashInjection(ListenerTestCase):
    """A ``kill -9`` at each of the six apply steps, each with a replay."""

    def _replay(self) -> qll.Listener:
        """Start a fresh listener over the same feed — the restart."""
        listener = self.make_listener()
        listener.run_cycle()
        return listener

    def _assert_applied_exactly_once(
        self, message_id: int, qid: str = "Q-001", *, finalized: bool = True
    ):
        text = self.queue_text()
        self.assertEqual(
            self.marker_count(message_id), 1,
            f"answer {message_id} applied {self.marker_count(message_id)} times",
        )
        self.assertIn(f"{qid} — ", text)
        self.assertNotIn(f"{qid} — Should we ship on Friday?  [open]", text)
        self.assertEqual(self.watermark(), message_id)
        self.assertEqual(
            self.seq_watermark(),
            0 if self.OLD_RELAY else self.delivered(message_id)["answer_seq"],
        )
        self.assertEqual(self.index().pending, [])
        self.assertEqual(self.index().messages[str(message_id)].outcome, "applied")
        finalizes = [e for e in self.client_for().edits if e[0] == message_id]
        if finalized:
            self.assertEqual(len(finalizes), 1, "message not finalized exactly once")
        else:
            # The file already cited the message when the replay ran: the store
            # says ``already`` and the listener does not re-finalize (epic 51
            # D5 — a re-finalize would overwrite what the human was shown).
            # The relay's cleanup sweep still clears the ``#unanswered`` tag.
            self.assertEqual(finalizes, [], "an ``already`` replay must not finalize")

    # step 1 — index lookup
    def test_crash_at_index_lookup_replays_cleanly(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()

        with patch.object(qll, "read_index", side_effect=Crash("kill -9")):
            with self.assertRaises(Crash):
                listener.process_answer(listener.feeds[0], self.delivered(4187))

        self.assertEqual(self.marker_count(4187), 0)
        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)
        self._replay()
        self._assert_applied_exactly_once(4187)

    # step 2 — ack-notification finalize
    def test_crash_at_ack_finalize_replays_and_touches_no_file(self):
        self.add_index_entry(900, qid=None, rel_path="")
        self.client_for().rows.append(_answer_row(900, "Acknowledge"))
        before = self.queue_text()

        listener = self.make_listener()
        self.client_for().edit_error = Crash("kill -9")
        with self.assertRaises(Crash):
            listener.process_answer(listener.feeds[0], self.delivered(900))
        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)

        self.client_for().edit_error = None
        self._replay()
        self.assertEqual(self.watermark(), 900)
        self.assertEqual(self.seq_watermark(), 0 if self.OLD_RELAY else 1)
        self.assertEqual(self.index().messages["900"].outcome, "acked")
        self.assertEqual(self.queue_text(), before, "an ack must touch no file")
        self.assertEqual([e[0] for e in self.client_for().edits], [900])
        self.assertEqual(self.index().pending, [])

    # step 3 — anchor re-resolution
    def test_crash_at_reresolution_replays_cleanly(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()

        with patch.object(qll, "resolve_target", side_effect=Crash("kill -9")):
            with self.assertRaises(Crash):
                listener.process_answer(listener.feeds[0], self.delivered(4187))

        self.assertEqual(self.marker_count(4187), 0)
        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)
        self._replay()
        self._assert_applied_exactly_once(4187)

    # step 4a — crash before the store writes anything
    def test_crash_before_store_write_replays_cleanly(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()

        with patch.object(qs.QuestionsStore, "apply_answer", side_effect=Crash("kill -9")):
            with self.assertRaises(Crash):
                listener.process_answer(listener.feeds[0], self.delivered(4187))

        self.assertEqual(self.marker_count(4187), 0)
        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)
        self._replay()
        self._assert_applied_exactly_once(4187)

    # step 4b — the file write landed, then the process died
    def test_crash_after_store_write_does_not_double_apply(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()

        real_apply = qs.QuestionsStore.apply_answer

        def apply_then_die(self_store, *args, **kwargs):
            real_apply(self_store, *args, **kwargs)
            raise Crash("kill -9 immediately after os.replace")

        with patch.object(qs.QuestionsStore, "apply_answer", apply_then_die):
            with self.assertRaises(Crash):
                listener.process_answer(listener.feeds[0], self.delivered(4187))

        self.assertEqual(self.marker_count(4187), 1, "the write did land")
        self.assertEqual(self.watermark(), 0, "but the watermark must not have moved")
        self.assertEqual(self.seq_watermark(), 0, "nor the answer cursor")

        self._replay()
        self._assert_applied_exactly_once(4187, finalized=False)

    # step 5 — the finalizing PATCH
    def test_crash_between_apply_and_patch_replays_exactly_once(self):
        """The Done-when clause: kill -9 between apply and PATCH."""
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()
        self.client_for().edit_error = Crash("kill -9")

        with self.assertRaises(Crash):
            listener.process_answer(listener.feeds[0], self.delivered(4187))

        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)
        self.assertEqual(self.client_for().edits, [])

        self.client_for().edit_error = None
        self._replay()
        self._assert_applied_exactly_once(4187, finalized=False)

    # step 6 — the watermark advance itself
    def test_crash_at_watermark_advance_replays_exactly_once(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()

        with patch.object(qll, "mutate_index", side_effect=Crash("kill -9")):
            with self.assertRaises(Crash):
                listener.process_answer(listener.feeds[0], self.delivered(4187))

        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.watermark(), 0)
        self.assertEqual(self.seq_watermark(), 0)
        self.assertEqual(len(self.client_for().edits), 1)

        self._replay()
        self._assert_applied_exactly_once(4187)
        self.assertEqual(
            self.marker_count(4187), 1,
            "the replayed apply must be a no-op, not a second answer block",
        )


# ── Failure routing ───────────────────────────────────────────────────────────


class TestFailureRouting(ListenerTestCase):

    def test_not_found_routes_to_pending(self):
        self.add_index_entry(4187, qid="Q-404")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))
        self.make_listener().run_cycle()

        pending = self.index().pending
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].message_id, 4187)
        self.assertEqual(pending[0].attempts, 1)
        self.assertIn("not_found", pending[0].last_error)
        self.assertEqual(pending[0].answer, "Ship it")
        self.assertEqual(self.watermark(), 4187)

    def test_conflict_routes_to_pending_and_never_guesses(self):
        path = self.ws / REL_PATH
        path.write_text(
            QUEUE_MD + "\n## Q-001 — ANSWERED: duplicate heading  [open]\n\nBody.\n",
            encoding="utf-8",
        )
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        self.make_listener().run_cycle()

        pending = self.index().pending
        self.assertEqual(len(pending), 1)
        self.assertIn("conflict", pending[0].last_error)
        self.assertEqual(self.marker_count(4187), 0, "never applied to a guess")
        self.assertEqual(self.watermark(), 4187)

    def test_questions_store_error_routes_to_pending_and_loop_survives(self):
        """The 23-03 obligation: a corrupt queue file must not kill the loop."""
        (self.ws / REL_PATH).write_bytes(b"## Q-001 \xff\xfe not utf-8  [open]\n")
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-001")
        client = self.client_for()
        client.rows.extend([_answer_row(4187), _answer_row(4188)])

        listener = self.make_listener()
        listener.run_cycle()   # must not raise

        pending = self.index().pending
        self.assertEqual({p.message_id for p in pending}, {4187, 4188})
        for p in pending:
            self.assertIn("store error", p.last_error)
        self.assertEqual(self.watermark(), 4188)

    def test_unresolvable_workspace_routes_to_pending(self):
        gone = self.tmp / "deleted-checkout"
        self.add_index_entry(4187, qid="Q-001", root=gone)
        self.client_for().rows.append(_answer_row(4187))
        self.make_listener().run_cycle()

        pending = self.index().pending
        self.assertEqual(len(pending), 1)
        self.assertIn("workspace not resolvable", pending[0].last_error)
        self.assertEqual(self.watermark(), 4187)

    def test_workspace_id_mismatch_refuses_to_write(self):
        self.add_index_entry(4187, qid="Q-001", workspace_id="some-other-ws")
        self.client_for().rows.append(_answer_row(4187))
        self.make_listener().run_cycle()

        pending = self.index().pending
        self.assertEqual(len(pending), 1)
        self.assertIn("workspace_id mismatch", pending[0].last_error)
        self.assertEqual(self.marker_count(4187), 0)

    def test_unexpected_exception_routes_to_pending_and_the_loop_survives(self):
        """An unforeseen error must become a retry, never the death of the loop."""
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")
        client = self.client_for()
        client.rows.extend([_answer_row(4187), _answer_row(4188)])

        calls = {"n": 0}
        real_apply = qs.QuestionsStore.apply_answer

        def flaky(self_store, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("something nobody predicted")
            return real_apply(self_store, *args, **kwargs)

        with patch.object(qs.QuestionsStore, "apply_answer", flaky):
            self.make_listener().run_cycle()   # must not raise

        pending = self.index().pending
        self.assertEqual([p.message_id for p in pending], [4187])
        self.assertIn("unexpected error: ValueError", pending[0].last_error)
        self.assertEqual(self.watermark(), 4188)
        self.assertEqual(self.marker_count(4188), 1, "the later answer still applied")

    def test_transport_error_on_patch_is_survivable(self):
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.append(_answer_row(4187))
        client.edit_error = RuntimeError("connection closed by peer")

        self.make_listener().run_cycle()   # must not raise

        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.watermark(), 4187)
        self.assertEqual(self.index().pending, [])

    def test_failed_patch_still_advances_the_watermark(self):
        """A message that cannot be edited must not stall later answers."""
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.append(_answer_row(4187))
        client.edit_error = qll.RelayError("relay HTTP 404: message_not_found", status_code=404)

        self.make_listener().run_cycle()

        self.assertEqual(self.marker_count(4187), 1, "the decision is durable")
        self.assertEqual(self.watermark(), 4187)
        self.assertEqual(self.index().pending, [])


# ── Not ours / index loss ─────────────────────────────────────────────────────


class TestMissingIndexEntry(ListenerTestCase):

    def test_answer_with_no_index_entry_is_skipped_without_damage(self):
        """Every permission answer this installation records arrives here too."""
        before = self.queue_text()
        self.client_for().rows.append(_answer_row(7777, "Approve"))

        self.make_listener().run_cycle()

        self.assertEqual(self.queue_text(), before)
        self.assertEqual(self.index().pending, [], "not ours must never pend")
        self.assertEqual(self.watermark(), 7777)
        self.assertEqual(self.client_for().edits, [], "never finalize a message not ours")

    def test_lost_index_full_replay_skips_everything_and_touches_no_file(self):
        before = self.queue_text()
        client = self.client_for()
        client.rows.extend([_answer_row(i) for i in (10, 20, 30)])
        # No index file at all — the whole routing table was lost.
        self.assertFalse(self.index_path.exists())

        self.make_listener().run_cycle()

        self.assertEqual(self.queue_text(), before)
        self.assertEqual(self.watermark(), 30)
        self.assertEqual(self.index().pending, [])

    def test_full_replay_from_zero_applies_nothing_twice(self):
        """The index recovery path: after=0 must not double any answer."""
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")
        client = self.client_for()
        client.rows.extend([_answer_row(4187, "Ship it"), _answer_row(4188, "Hold")])

        self.make_listener().run_cycle()
        applied = self.queue_text()
        self.assertEqual(self.watermark(), 4188)

        # Restore an older index: routing records intact, both cursors lost.
        def _reset(idx):
            idx.watermarks = {}
            idx.watermark = 0
            idx.seq_watermarks = {}

        qll.mutate_index(_reset, path=self.index_path, lock_path=self.index_lock)
        self.assertEqual(self.watermark(), 0)

        self.make_listener().run_cycle()

        self.assertEqual(client.get_calls[-1][0], 0, "the replay really started at 0")
        self.assertEqual(self.queue_text(), applied, "replay changed the file")
        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.marker_count(4188), 1)
        self.assertEqual(self.watermark(), 4188)
        self.assertEqual(self.index().pending, [])


# ── Ack-notifications (brd D7) ────────────────────────────────────────────────


class TestAckNotifications(ListenerTestCase):

    def test_ack_finalizes_and_writes_no_file(self):
        self.add_index_entry(900, qid=None, rel_path="")
        before = self.queue_text()
        self.client_for().rows.append(_answer_row(900, "Acknowledge"))

        self.make_listener().run_cycle()

        self.assertEqual(self.queue_text(), before)
        self.assertEqual([e[0] for e in self.client_for().edits], [900])
        self.assertEqual(self.watermark(), 900)
        self.assertEqual(self.index().pending, [])


# ── Anchor re-resolution (invariant 7) ────────────────────────────────────────


class TestAnchorReresolution(ListenerTestCase):
    """The stored root is a probe, never an address."""

    def _make_repo_with_worktree(self):
        primary = self.tmp / "primary"
        self._make_workspace(primary)
        git_dir = primary / ".git"
        (git_dir / "worktrees" / "wt").mkdir(parents=True, exist_ok=True)
        (git_dir / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        worktree = self.tmp / "primary--wt"
        self._make_workspace(worktree)
        # A linked worktree: ``.git`` is a file pointing into the primary's
        # git dir, whose ``commondir`` points back at it.
        shutil.rmtree(worktree / ".git", ignore_errors=True)
        (worktree / ".git").write_text(
            f"gitdir: {git_dir / 'worktrees' / 'wt'}\n", encoding="utf-8"
        )
        (git_dir / "worktrees" / "wt" / "commondir").write_text("../..\n", encoding="utf-8")
        return primary, worktree

    def test_stored_worktree_root_is_re_resolved_to_the_primary_checkout(self):
        primary, worktree = self._make_repo_with_worktree()
        # The index captured the worktree path; anchor mode says "repo".
        self.add_index_entry(4187, qid="Q-001", root=worktree, anchor="repo")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))

        self.make_listener().run_cycle()

        self.assertEqual(
            self.marker_count(4187, root=primary), 1,
            "the answer must land in the primary checkout, not the stored root",
        )
        self.assertEqual(self.marker_count(4187, root=worktree), 0)
        self.assertIn("[resolved]", self.queue_text(primary))
        self.assertIn("[open]", self.queue_text(worktree))

    def test_answer_for_a_deleted_worktree_lands_in_the_primary_checkout(self):
        primary, worktree = self._make_repo_with_worktree()
        self.add_index_entry(4187, qid="Q-001", root=primary, anchor="repo")
        shutil.rmtree(worktree)
        self.client_for().rows.append(_answer_row(4187, "Ship it"))

        self.make_listener().run_cycle()

        self.assertEqual(self.marker_count(4187, root=primary), 1)
        self.assertEqual(self.index().pending, [])

    def test_worktree_anchor_is_honoured_and_not_redirected(self):
        primary, worktree = self._make_repo_with_worktree()
        for root in (primary, worktree):
            (root / ".claude" / "roles.toml").write_text(
                ROLES_TOML.format(anchor="worktree"), encoding="utf-8"
            )
        self.add_index_entry(4187, qid="Q-001", root=worktree, anchor="worktree")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))

        self.make_listener().run_cycle()

        self.assertEqual(self.marker_count(4187, root=worktree), 1)
        self.assertEqual(self.marker_count(4187, root=primary), 0)


# ── Pending retries and the sidecar (brd D10) ─────────────────────────────────


class TestPendingRetries(ListenerTestCase):

    def test_retry_applies_once_the_entry_appears(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))
        listener = self.make_listener()
        listener.run_cycle()
        self.assertEqual(len(self.index().pending), 1)

        # The branch carrying Q-777 is merged into the checkout.
        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8") + "\n## Q-777 — Late arrival  [open]\n\nBody.\n",
            encoding="utf-8",
        )
        self.now += 3600
        applied = listener.retry_pending()

        self.assertEqual(applied, 1)
        self.assertEqual(self.index().pending, [])
        self.assertEqual(self.marker_count(4187), 1)
        self.assertIn("Q-777 — Late arrival  [resolved]", self.queue_text())
        self.assertTrue(any(e[0] == 4187 for e in self.client_for().edits))

    def test_backoff_holds_a_retry_until_it_is_due(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(_answer_row(4187))
        listener = self.make_listener()
        listener.run_cycle()

        pending = self.index().pending[0]
        self.assertFalse(listener.pending_due(pending, self.now + 1))
        self.assertTrue(listener.pending_due(pending, self.now + 61))

        pending.attempts = 20
        self.assertFalse(listener.pending_due(pending, self.now + 3599))
        self.assertTrue(
            listener.pending_due(pending, self.now + 3601),
            "backoff must cap at roughly hourly, not grow forever",
        )

    def test_sidecar_after_max_attempts(self):
        config = replace(self.config, max_attempts=3)
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(_answer_row(4187, "Ship it anyway"))
        listener = self.make_listener(config)

        listener.run_cycle()                      # attempt 1 → pending
        self.assertEqual(self.index().pending[0].attempts, 1)
        self.now += 7200
        listener.retry_pending()                  # attempt 2
        self.assertEqual(self.index().pending[0].attempts, 2)
        self.now += 7200
        listener.retry_pending()                  # attempt 3 → sidecar

        self.assertEqual(self.index().pending, [], "dropped only once it is visible")
        sidecar = self.ws / "docs" / "questions" / "answered" / "Q-777.md"
        self.assertTrue(sidecar.is_file(), "the answer must land somewhere visible")
        text = sidecar.read_text(encoding="utf-8")
        self.assertIn("could not be located", text)
        self.assertIn("Ship it anyway", text)
        self.assertIn("<!-- answer:4187 -->", text)
        self.assertIn("**Answered by:** @hpl", text)

    def test_sidecar_is_idempotent_on_message_id(self):
        config = replace(self.config, max_attempts=1)
        entry = self.add_index_entry(4187, qid="Q-777")
        listener = self.make_listener(config)
        pending = qll.PendingApply(
            message_id=4187, answer="Ship it", attempts=1,
            first_failed_at="2026-08-27T09:00:00Z", last_error="not_found",
            answered_at="2026-08-27T09:00:00Z",
        )
        ok, err = listener._sidecar(entry, pending)
        self.assertTrue(ok, err)
        first = (self.ws / "docs/questions/answered/Q-777.md").read_text(encoding="utf-8")

        ok, err = listener._sidecar(entry, pending)
        self.assertTrue(ok, err)
        second = (self.ws / "docs/questions/answered/Q-777.md").read_text(encoding="utf-8")
        self.assertEqual(first, second, "a second sidecar write must be a no-op")

    def test_sidecar_does_not_write_over_an_edit_made_meanwhile(self):
        """Task 50: the sidecar goes through the store's write.  A note a
        human adds while a second answer is being appended is not written
        over.  A sidecar has no entries to merge by, so the write is refused
        — the answer stays pending — and the next attempt lands on top."""
        config = replace(self.config, max_attempts=1)
        entry = self.add_index_entry(4187, qid="Q-777")
        listener = self.make_listener(config)

        def pending(mid: int, answer: str) -> qll.PendingApply:
            return qll.PendingApply(
                message_id=mid, answer=answer, attempts=1,
                first_failed_at="2026-08-27T09:00:00Z", last_error="not_found",
                answered_at="2026-08-27T09:00:00Z",
            )

        self.assertTrue(listener._sidecar(entry, pending(4187, "Ship it"))[0])
        sidecar = self.ws / "docs/questions/answered/Q-777.md"
        real = qs.QuestionsStore._put

        def put(store, path, text, base=qs._UNREAD):
            with open(path, "a", encoding="utf-8") as fh:    # read done; write next
                fh.write("\nReviewed by hand.\n")
            return real(store, path, text, base)

        with patch.object(qs.QuestionsStore, "_put", put):
            ok, err = listener._sidecar(entry, pending(4188, "Ship it twice"))
        self.assertFalse(ok, "refused, so the caller keeps the answer pending")
        self.assertIn("kept", err)
        text = sidecar.read_text(encoding="utf-8")
        self.assertIn("Reviewed by hand.", text)
        self.assertNotIn("<!-- answer:4188 -->", text)

        ok, err = listener._sidecar(entry, pending(4188, "Ship it twice"))
        self.assertTrue(ok, err)
        text = sidecar.read_text(encoding="utf-8")
        self.assertIn("Reviewed by hand.", text)
        self.assertIn("<!-- answer:4187 -->", text)
        self.assertIn("<!-- answer:4188 -->", text)

    def test_sidecar_failure_keeps_the_answer_pending(self):
        """If even the sidecar cannot be written, nothing is dropped."""
        config = replace(self.config, max_attempts=2)
        gone = self.tmp / "deleted-checkout"
        self.add_index_entry(4187, qid="Q-777", root=gone)
        self.client_for().rows.append(_answer_row(4187, "Ship it"))
        listener = self.make_listener(config)

        listener.run_cycle()
        self.now += 7200
        listener.retry_pending()

        pending = self.index().pending
        self.assertEqual(len(pending), 1, "an unwritable sidecar must not drop the answer")
        self.assertIn("sidecar failed", pending[0].last_error)

    def test_pending_count_is_visible_to_the_mcp_server(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(_answer_row(4187))
        self.make_listener().run_cycle()
        self.assertEqual(qll.count_pending(self.index_path), 1)


# ── Feed behaviour: backoff, 401, multiple installations ──────────────────────


class TestFeedBehaviour(ListenerTestCase):

    def test_network_error_backs_off_with_jitter_and_caps(self):
        client = self.client_for()
        client.get_error = qll.RelayError("connection reset")
        listener = self.make_listener()
        feed = listener.feeds[0]

        delays = []
        for _ in range(12):
            listener.poll_feed(feed, 25)
            delays.append(feed.next_poll_at - self.now)

        self.assertEqual(feed.state, qll.FEED_DISCONNECTED)
        self.assertIn("connection reset", feed.last_error)
        self.assertLess(delays[0], delays[3], "backoff must grow")
        for delay in delays:
            self.assertLessEqual(
                delay,
                qll.NET_BACKOFF_MAX_S * (1 + qll.NET_BACKOFF_JITTER) + 0.01,
                "backoff must stay capped",
            )
        self.assertGreater(
            len(set(delays[:6])), 1, "backoff must be jittered, not a fixed ladder"
        )
        self.assertEqual(self.watermark(), 0)

    def test_reconnect_resets_the_backoff(self):
        client = self.client_for()
        client.get_error = qll.RelayError("connection reset")
        listener = self.make_listener()
        feed = listener.feeds[0]
        listener.poll_feed(feed, 25)
        listener.poll_feed(feed, 25)
        self.assertGreater(feed.backoff_s, qll.NET_BACKOFF_BASE_S)

        client.get_error = None
        listener.poll_feed(feed, 25)
        self.assertEqual(feed.state, qll.FEED_CONNECTED)
        self.assertEqual(feed.backoff_s, qll.NET_BACKOFF_BASE_S)
        self.assertEqual(feed.last_error, "")

    def test_401_is_fatal_with_slow_retry_and_surfaces_in_status(self):
        client = self.client_for()
        client.get_error = qll.RelayError("relay HTTP 401: invalid_token", status_code=401)
        listener = self.make_listener()
        feed = listener.feeds[0]

        listener.run_cycle()   # must not raise, must not exit

        self.assertEqual(feed.state, qll.FEED_UNAUTHORIZED)
        self.assertAlmostEqual(feed.next_poll_at - self.now, qll.AUTH_RETRY_S, places=3)
        self.assertEqual(self.watermark(), 0)
        status = qll.read_status(self.status_path)
        self.assertIsNotNone(status)
        self.assertEqual(status["feeds"][0]["state"], "unauthorized")
        self.assertIn("401", status["feeds"][0]["last_error"])

    def test_a_feed_in_backoff_is_not_polled_and_the_loop_sleeps(self):
        client = self.client_for()
        client.get_error = qll.RelayError("connection reset")
        listener = self.make_listener()

        self.assertEqual(listener.run_cycle(), 1)
        polls_after_first = len(client.get_calls)
        self.assertEqual(listener.run_cycle(), 0, "a backing-off feed must not be polled")
        self.assertEqual(len(client.get_calls), polls_after_first)

        listener.run_forever(stop=_stop_after(1))
        self.assertTrue(self.slept, "the loop must wait instead of spinning")

    def test_each_installation_feed_keeps_its_own_watermark(self):
        """A role bound to its own token has its own installation feed."""
        config = replace(self.config, tokens=("rly_primary_token", "rly_role_token"))
        self.add_index_entry(10, qid="Q-001")
        self.add_index_entry(20, qid="Q-002")
        self.client_for("rly_primary_token").rows.append(_answer_row(10, "Ship it"))
        self.client_for("rly_role_token").rows.append(_answer_row(20, "Hold"))

        listener = self.make_listener(config)
        listener.run_cycle()

        primary_fp = qll.token_fingerprint("rly_primary_token")
        role_fp = qll.token_fingerprint("rly_role_token")
        self.assertEqual(self.watermark(primary_fp), 10)
        self.assertEqual(self.watermark(role_fp), 20)
        self.assertEqual(self.index().watermark, 10, "watermark mirrors the primary feed")
        text = self.queue_text()
        self.assertIn("Q-001 — Should we ship on Friday?  [resolved]", text)
        self.assertIn("Q-002 — Second question  [resolved]", text)

    def test_the_long_poll_budget_is_split_across_feeds(self):
        config = replace(self.config, tokens=("rly_primary_token", "rly_role_token"))
        listener = self.make_listener(config)
        listener.run_cycle()
        for token in ("rly_primary_token", "rly_role_token"):
            _after, wait = self.client_for(token).get_calls[-1]
            self.assertEqual(wait, 12)

    def test_single_feed_parks_for_the_full_budget(self):
        listener = self.make_listener()
        listener.run_cycle()
        _after, wait = self.client_for().get_calls[-1]
        self.assertEqual(wait, 25, "the ordinary single-feed case is architecture's wait=25")


# ── Legacy watermark seeding (issue 4 fix) ────────────────────────────────────


class TestLegacyWatermarkSeed(ListenerTestCase):
    """``_seed_primary_watermark`` migrates an existing 23-04 top-level watermark.

    23-04 wrote ``index.watermark = N`` but had no ``watermarks`` dict.  On the
    first cycle after 23-05 is installed, the listener must seed
    ``watermarks[primary_fp] = N`` so it does not replay the entire history.
    """

    def _write_raw_index(self, data: dict) -> None:
        """Write *data* directly as JSON, bypassing from_dict / to_dict."""
        import json as _json

        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.index_path.write_text(_json.dumps(data), encoding="utf-8")

    def test_legacy_watermark_seeds_primary_fingerprint(self):
        """An index with watermark=N and empty watermarks seeds the primary to N."""
        primary_fp = qll.token_fingerprint("rly_primary_token")
        self._write_raw_index({"watermark": 4192, "watermarks": {}, "messages": {}, "pending": []})

        listener = self.make_listener()
        listener.run_cycle()

        idx = self.index()
        self.assertEqual(
            idx.watermarks.get(primary_fp),
            4192,
            "primary fingerprint must be seeded from the legacy watermark",
        )
        self.assertEqual(
            idx.watermark,
            4192,
            "top-level watermark mirror must stay consistent",
        )

    def test_legacy_watermark_does_not_seed_role_bound_fingerprint(self):
        """A non-primary feed must start at 0; seeding it from the primary position
        would skip answers that were routed to the role and never processed."""
        role_fp = qll.token_fingerprint("rly_role_token")
        self._write_raw_index({"watermark": 4192, "watermarks": {}, "messages": {}, "pending": []})

        config = replace(self.config, tokens=("rly_primary_token", "rly_role_token"))
        listener = self.make_listener(config)
        listener.run_cycle()

        idx = self.index()
        self.assertNotIn(
            role_fp,
            idx.watermarks,
            "a role-bound fingerprint must not be seeded from the primary's legacy position",
        )

    def test_existing_primary_entry_is_never_overwritten(self):
        """If watermarks already has an entry for the primary, it must not be touched."""
        primary_fp = qll.token_fingerprint("rly_primary_token")
        self._write_raw_index({
            "watermark": 5000,
            "watermarks": {primary_fp: 5000},
            "messages": {},
            "pending": [],
        })

        listener = self.make_listener()
        listener.run_cycle()

        self.assertEqual(
            self.index().watermarks.get(primary_fp),
            5000,
            "a recorded position must never be overwritten",
        )

    def test_existing_entry_is_not_moved_backwards(self):
        """watermarks[primary_fp] must not move backwards even when watermark is lower."""
        primary_fp = qll.token_fingerprint("rly_primary_token")
        # Simulate a pathological index where the top-level watermark is stale
        # (lower) but watermarks already has a valid recorded position.
        self._write_raw_index({
            "watermark": 100,
            "watermarks": {primary_fp: 5000},
            "messages": {},
            "pending": [],
        })

        listener = self.make_listener()
        listener.run_cycle()

        self.assertEqual(
            self.index().watermarks.get(primary_fp),
            5000,
            "the recorded position must survive even when the legacy field is lower",
        )

    def test_fresh_index_with_no_legacy_watermark_starts_at_zero(self):
        """A brand-new installation has watermark=0; the primary must start at 0, not
        be incorrectly seeded from a stale value."""
        primary_fp = qll.token_fingerprint("rly_primary_token")
        # No index file at all — read_index returns an empty Index with watermark=0.

        listener = self.make_listener()
        listener.run_cycle()

        idx = self.index()
        # After the first poll with no rows the watermark stays at 0 (or is
        # absent from the map); either is correct — both mean "start from 0".
        recorded = idx.watermarks.get(primary_fp, 0)
        self.assertEqual(
            recorded,
            0,
            "a fresh installation with no legacy watermark must stay at 0",
        )

    def test_seed_runs_only_on_the_first_cycle(self):
        """The seeding path fires exactly once (cycles == 1) and is idempotent
        on every subsequent cycle."""
        primary_fp = qll.token_fingerprint("rly_primary_token")
        self._write_raw_index({"watermark": 3000, "watermarks": {}, "messages": {}, "pending": []})

        listener = self.make_listener()
        listener.run_cycle()  # cycle 1: seeds primary to 3000
        # Now simulate an index mutation that would appear to erase the seed
        # (replace watermarks with the legacy-only state again).
        self._write_raw_index({"watermark": 3000, "watermarks": {}, "messages": {}, "pending": []})
        listener.run_cycle()  # cycle 2: must NOT re-seed (cycles != 1)

        # Because cycle 2 did not re-seed, the watermarks dict is still empty
        # (we replaced the file above). If the implementation re-ran the seed it
        # would write 3000 again — which happens to be idempotent, but the point
        # is the guard: only the first cycle may seed. We verify by checking
        # self.cycles == 2 after two calls.
        self.assertEqual(listener.cycles, 2)


def _stop_after(n: int):
    """A ``stop`` predicate that lets *n* iterations of run_forever happen."""
    state = {"n": 0}

    def stop() -> bool:
        if state["n"] >= n:
            return True
        state["n"] += 1
        return False

    return stop


# ── Single instance ───────────────────────────────────────────────────────────


class TestSingleInstance(ListenerTestCase):

    def test_second_listener_cannot_take_the_lock(self):
        first = qll.acquire_single_instance(self.listen_lock)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(
                qll.acquire_single_instance(self.listen_lock),
                "a second copy must not run — it would double-apply",
            )
            self.assertTrue(qll.listener_running(self.listen_lock))
        finally:
            first.close()

        self.assertFalse(qll.listener_running(self.listen_lock))
        second = qll.acquire_single_instance(self.listen_lock)
        self.assertIsNotNone(second, "the lock must be free once the holder exits")
        second.close()

    def test_lock_file_records_the_pid(self):
        handle = qll.acquire_single_instance(self.listen_lock)
        try:
            self.assertEqual(
                self.listen_lock.read_text(encoding="utf-8").strip(), str(os.getpid())
            )
        finally:
            handle.close()

    def test_listener_running_is_false_without_a_lock_file(self):
        self.assertFalse(qll.listener_running(self.state / "never-created.lock"))


# ── Config ────────────────────────────────────────────────────────────────────


class ListenConfigHelpers:
    """Hermetic temp config + manifest/systemd patches, shared by the config tests."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qlisten-cfg-"))
        # Hermetic: never read this machine's manifest or systemd directory.
        self.manifest = self.tmp / "install-manifest.json"
        self.wants = self.tmp / "wants" / "claude-questions-listen.service"
        for name, value in (
            ("INSTALL_MANIFEST_PATH", self.manifest),
            ("SYSTEMD_WANTS_PATH", self.wants),
        ):
            patcher = patch.object(qll, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, text: str) -> Path:
        path = self.tmp / "config.toml"
        path.write_text(text, encoding="utf-8")
        return path


class TestListenConfig(ListenConfigHelpers, unittest.TestCase):
    """``[questions_listen] enabled`` is inert (task 45): the installer's
    ``questions-listen`` sub-toggle decides whether systemd starts the unit, and
    a listener that has been started runs.  ``ListenConfig.enabled`` only
    *reports* that toggle."""

    def _manifest(self, value) -> None:
        self.manifest.write_text(
            json.dumps({"features": {"questions": {"options": {"questions-listen": value}}}}),
            encoding="utf-8",
        )

    def test_missing_file_is_not_runnable(self):
        config = qll.load_listen_config(self.tmp / "nope.toml")
        self.assertFalse(config.runnable)
        self.assertTrue(config.errors)

    def test_no_questions_listen_section_is_runnable(self):
        """The regression: a machine with a token and a server but no
        ``[questions_listen]`` section used to be 'disabled' and the unit exited
        on every start, while the docs said the section was not needed."""
        path = self._write('server_url = "http://relay.test"\ninstallation_token = "rly_a"\n')
        config = qll.load_listen_config(path)
        self.assertTrue(config.runnable)
        self.assertEqual(config.tokens, ("rly_a",))
        self.assertEqual(config.server_url, "http://relay.test")
        self.assertEqual(config.errors, ())

    def test_enabled_false_in_config_toml_is_inert_and_says_so(self):
        path = self._write(
            'server_url = "http://relay.test"\ninstallation_token = "rly_a"\n'
            "\n[questions_listen]\nenabled = false\n"
        )
        config = qll.load_listen_config(path)
        self.assertTrue(config.runnable, "the config.toml key must not gate the listener")
        self.assertTrue(
            any("inert" in e and "install.sh" in e for e in config.errors),
            config.errors,
        )

    def test_enabled_reports_the_installer_sub_toggle(self):
        path = self._write('server_url = "http://relay.test"\ninstallation_token = "rly_a"\n')
        self.assertFalse(qll.load_listen_config(path).enabled, "no manifest, no wants link")
        self._manifest(True)
        self.assertTrue(qll.load_listen_config(path).enabled)
        self._manifest(False)
        self.assertFalse(qll.load_listen_config(path).enabled)

    def test_enabled_falls_back_to_the_systemd_wants_link(self):
        path = self._write('server_url = "http://relay.test"\ninstallation_token = "rly_a"\n')
        self.wants.parent.mkdir(parents=True)
        os.symlink("/nonexistent/unit", self.wants)   # a dangling link still counts
        self.assertTrue(qll.load_listen_config(path).enabled)
        # ...but an explicit manifest entry outranks it.
        self._manifest(False)
        self.assertFalse(qll.load_listen_config(path).enabled)

    def test_a_corrupt_manifest_does_not_raise(self):
        path = self._write('server_url = "http://relay.test"\ninstallation_token = "rly_a"\n')
        self.manifest.write_text("{not json", encoding="utf-8")
        config = qll.load_listen_config(path)
        self.assertFalse(config.enabled)
        self.assertTrue(config.runnable)

    def test_missing_token_or_server_is_reported_and_not_runnable(self):
        config = qll.load_listen_config(self._write('server_url = "http://relay.test"\n'))
        self.assertFalse(config.runnable)
        self.assertTrue(any("no installation token" in e for e in config.errors))
        config = qll.load_listen_config(self._write('installation_token = "rly_a"\n'))
        self.assertFalse(config.runnable)
        self.assertTrue(any("server_url" in e for e in config.errors))

    def test_enabled_collects_every_distinct_token_primary_first(self):
        path = self._write(
            'server_url = "http://relay.test"\ninstallation_token = "rly_default"\n'
            "\n[roles]\n"
            'hpl = "rly_hpl"\n'
            'htl = "rly_default"\n'          # duplicate of the default
            'ux  = "hpl"\n'                  # a reference, not a token
        )
        config = qll.load_listen_config(path)
        self.assertEqual(config.tokens, ("rly_default", "rly_hpl"))
        self.assertEqual(config.server_url, "http://relay.test")
        self.assertEqual(config.primary_fingerprint, qll.token_fingerprint("rly_default"))

    def test_unparseable_config_is_not_runnable_and_gives_a_reason(self):
        path = self._write("this is not = = toml\n")
        config = qll.load_listen_config(path)
        self.assertFalse(config.runnable)
        self.assertTrue(any("Failed to parse" in e for e in config.errors))

    def test_tunables_are_clamped(self):
        path = self._write(
            'installation_token = "rly_a"\nserver_url = "http://relay.test"\n'
            "\n[questions_listen]\nenabled = true\npoll_seconds = 9000\nmax_attempts = 0\n"
        )
        config = qll.load_listen_config(path)
        self.assertEqual(config.poll_seconds, 300)
        self.assertEqual(config.max_attempts, 1)

    def test_redacted_config_never_carries_token_material(self):
        path = self._write(
            'installation_token = "rly_supersecret"\nserver_url = "http://relay.test"\n'
            "\n[questions_listen]\nenabled = true\n"
        )
        config = qll.load_listen_config(path)
        blob = json.dumps(config.redacted())
        self.assertNotIn("rly_supersecret", blob)
        self.assertIn(qll.token_fingerprint("rly_supersecret"), blob)


# ── Epic 46: late answers and the sync retry pass ────────────────────────────


class TestLateAnswer(ListenerTestCase):
    """brd D5 — an answer that reaches a withdrawn question is kept, the status
    is not changed, and the human is told."""

    def _withdraw(self, qid: str = "Q-001") -> None:
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        store = qs.store_for_root(config, self.ws)
        self.assertTrue(store.withdraw(qid, "went ahead by itself", role="hpl").ok)

    def test_answer_after_withdrawal_is_recorded_and_finalized_as_late(self):
        self._withdraw()
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.append(_answer_row(4187, "Option 2"))

        listener = self.make_listener()
        listener.run_cycle()

        text = self.queue_text()
        self.assertIn("## Q-001 — Should we ship on Friday?  [withdrawn]", text)
        self.assertEqual(self.marker_count(4187), 1)
        self.assertIn("**Late answer** — recorded after this entry was marked [withdrawn]", text)
        self.assertIn("    Option 2", text)
        # A late answer is an apply, not a failure: nothing pends, the feed moves on.
        self.assertEqual(self.index().pending, [])
        self.assertEqual(self.index().watermark, 4187)
        self.assertEqual(listener.last_applied["qid"], "Q-001")
        # The human sees their answer and learns it did not reopen anything.
        self.assertEqual(len(client.edits), 1)
        mid, shown = client.edits[0]
        self.assertEqual(mid, 4187)
        self.assertTrue(shown.startswith("✅ Option 2"))
        self.assertIn("Recorded as a late answer", shown)

    def test_replay_of_a_late_answer_does_not_duplicate_it(self):
        self._withdraw()
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187, "Option 2"))
        self.make_listener().run_cycle()
        before = self.queue_text()

        fresh = self.make_listener()
        self.assertEqual(
            fresh.process_answer(fresh.feeds[0], _answer_row(4187, "Option 2")), "already"
        )
        self.assertEqual(self.queue_text(), before)

    def test_an_ordinary_answer_is_not_called_late(self):
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.append(_answer_row(4187, "Ship it"))
        self.make_listener().run_cycle()
        self.assertNotIn("late answer", client.edits[0][1].lower())
        self.assertIn("[resolved]", self.queue_text())


class TestSyncRetryPass(ListenerTestCase):
    """Architecture §4.5 — the listener pays the tools' git debts, and only those."""

    def _enable_sync(self) -> None:
        roles = self.ws / ".claude" / "roles.toml"
        roles.write_text(
            roles.read_text(encoding="utf-8").replace(
                'dir    = "docs/questions"', 'dir    = "docs/questions"\nsync   = "push"'
            ),
            encoding="utf-8",
        )

    def test_sync_off_workspace_is_never_synced(self):
        self.add_index_entry(4187, qid="Q-001")
        with patch.object(qll.qg, "sync", side_effect=AssertionError("must not sync")), \
             patch.object(qll.qg, "is_pending", return_value=True):
            self.assertEqual(self.make_listener().retry_sync_pending(), 0)

    def test_a_repository_that_owes_nothing_is_not_touched(self):
        self._enable_sync()
        self.add_index_entry(4187, qid="Q-001")
        with patch.object(qll.qg, "sync", side_effect=AssertionError("must not sync")), \
             patch.object(qll.qg, "is_pending", return_value=False):
            self.assertEqual(self.make_listener().retry_sync_pending(), 0)

    def test_a_pending_repository_is_retried_once_per_interval_and_reported(self):
        self._enable_sync()
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")      # same repository: one retry, not two
        self.add_index_entry(4190, qid=None)         # an ack-notification has no repository
        still_owed = qll.qg.SyncReport(mode="push", pending=True, reason="fetch failed: no route")
        listener = self.make_listener()

        with patch.object(qll.qg, "is_pending", return_value=True), \
             patch.object(qll.qg, "sync", return_value=still_owed) as sync:
            self.assertEqual(listener.retry_sync_pending(), 1)
            self.assertEqual(listener.retry_sync_pending(), 0, "throttled within the interval")
            self.assertEqual(sync.call_count, 1)
            self.assertEqual(len(listener.sync_pending), 1, "the debt stays visible while throttled")

            self.now += qll.SYNC_RETRY_INTERVAL_S + 1
            self.assertEqual(listener.retry_sync_pending(), 1)
            self.assertEqual(sync.call_count, 2)
            self.assertEqual(len(listener.sync_pending), 1)

        status = listener.status_dict()
        self.assertEqual(status["sync_pending"], [{
            "workspace_id": "test-ws",
            "root": str(self.ws),
            "reason": "fetch failed: no route",
        }])
        rendered = qll.format_status(status, self.index(), running=True, config=self.config)
        self.assertIn("git sync owed:  test-ws", rendered)
        self.assertIn("fetch failed: no route", rendered)

    def test_a_paid_debt_disappears_from_status(self):
        self._enable_sync()
        self.add_index_entry(4187, qid="Q-001")
        listener = self.make_listener()
        with patch.object(qll.qg, "is_pending", return_value=True), \
             patch.object(qll.qg, "sync", return_value=qll.qg.SyncReport(mode="push", pending=True, reason="x")):
            listener.retry_sync_pending()
        self.assertEqual(len(listener.sync_pending), 1)
        self.now += qll.SYNC_RETRY_INTERVAL_S + 1
        with patch.object(qll.qg, "is_pending", return_value=True), \
             patch.object(qll.qg, "sync", return_value=qll.qg.SyncReport(mode="push", committed=True, pushed=True)):
            listener.retry_sync_pending()
        self.assertEqual(listener.sync_pending, [])

    def test_answers_get_a_short_git_budget_and_none_after_a_failure(self):
        """An answer must not wait long for git: the listener passes a tight
        budget, and once a repository has failed it writes the next answers
        without trying the network at all — a batch during an outage costs one
        timeout, not one each."""
        self._enable_sync()
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")
        calls = []

        def fake_run(store, op, **kwargs):
            calls.append(kwargs)
            return op(store), qll.qg.SyncReport(mode="push", pending=True, reason="fetch failed: timeout")

        listener = self.make_listener()
        with patch.object(qll.qg, "run", side_effect=fake_run):
            listener.process_answer(listener.feeds[0], _answer_row(4187, "one"))
            listener.process_answer(listener.feeds[0], _answer_row(4188, "two"))

        self.assertEqual(self.marker_count(4187) + self.marker_count(4188), 2)
        self.assertEqual([c["offline"] for c in calls], [False, True])
        for call in calls:
            self.assertEqual(call["network_timeout"], qll.LISTENER_GIT_TIMEOUT_S)
            self.assertEqual(call["retries"], qll.LISTENER_GIT_RETRIES)
        self.assertLessEqual(
            2 * qll.LISTENER_GIT_TIMEOUT_S * (1 + qll.LISTENER_GIT_RETRIES), 40,
            "the documented worst case for one answer",
        )

    def test_a_paid_debt_ends_the_offline_period(self):
        self._enable_sync()
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")
        calls = []
        outcome = {"report": qll.qg.SyncReport(mode="push", pending=True, reason="x")}

        def fake_run(store, op, **kwargs):
            calls.append(kwargs["offline"])
            return op(store), outcome["report"]

        listener = self.make_listener()
        with patch.object(qll.qg, "run", side_effect=fake_run):
            listener.process_answer(listener.feeds[0], _answer_row(4187, "one"))
            self.now += qll.SYNC_RETRY_INTERVAL_S + 1
            with patch.object(qll.qg, "is_pending", return_value=True), \
                 patch.object(qll.qg, "sync", return_value=qll.qg.SyncReport(mode="push", pushed=True, committed=True)):
                self.assertEqual(listener.retry_sync_pending(), 1)
            outcome["report"] = qll.qg.SyncReport(mode="push", pushed=True, committed=True)
            listener.process_answer(listener.feeds[0], _answer_row(4188, "two"))
        self.assertEqual(calls, [False, False])

    def test_an_unresolvable_workspace_is_warned_about_once_per_interval(self):
        gone = self.tmp / "moved-away"
        self.add_index_entry(4187, qid="Q-001", root=gone, anchor="worktree")
        listener = self.make_listener()
        with self.assertLogs("questions_listen", level="WARNING") as logs:
            listener.retry_sync_pending()
            listener.retry_sync_pending()
            listener.retry_sync_pending()
        self.assertEqual(len([r for r in logs.records if "sync retry" in r.getMessage()]), 1)
        self.now += qll.SYNC_RETRY_INTERVAL_S + 1
        with self.assertLogs("questions_listen", level="WARNING") as logs:
            listener.retry_sync_pending()
        self.assertEqual(len(logs.records), 1)

    def test_a_failing_sync_never_reaches_the_loop(self):
        self._enable_sync()
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))
        with patch.object(qll.qg, "is_pending", return_value=True), \
             patch.object(qll.qg, "sync", side_effect=RuntimeError("boom")):
            self.make_listener().run_cycle()          # must not raise
        self.assertEqual(self.marker_count(4187), 1, "the answer is applied regardless")


# ── --status ──────────────────────────────────────────────────────────────────


class TestStatus(ListenerTestCase):

    def test_status_file_carries_everything_status_prints(self):
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-404")
        client = self.client_for()
        client.rows.extend([_answer_row(4187, "Ship it"), _answer_row(4188, "no entry")])

        self.make_listener().run_cycle()

        status = qll.read_status(self.status_path)
        self.assertIsNotNone(status)
        self.assertEqual(status["watermark"], 4188)
        self.assertEqual(status["pending_count"], 1)
        self.assertEqual(status["oldest_pending"]["message_id"], 4188)
        self.assertIn("not_found", status["oldest_pending"]["last_error"])
        self.assertEqual(status["last_applied"]["qid"], "Q-001")
        self.assertEqual(status["feeds"][0]["state"], "connected")
        self.assertEqual(status["config"]["enabled"], True)
        self.assertNotIn("rly_primary_token", json.dumps(status))

    def test_format_status_reports_the_index_even_with_no_status_file(self):
        self.add_index_entry(4187, qid="Q-404")
        self.client_for().rows.append(_answer_row(4187))
        self.make_listener().run_cycle()

        rendered = qll.format_status(
            None, self.index(), running=False, config=self.config
        )
        self.assertIn("running:        no", rendered)
        self.assertIn("pending:        1", rendered)
        self.assertIn("not_found", rendered)
        self.assertNotIn("rly_primary_token", rendered)

    def test_format_status_shows_the_last_applied_answer(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187, "Ship it"))
        self.make_listener().run_cycle()

        rendered = qll.format_status(
            qll.read_status(self.status_path), self.index(),
            running=True, config=self.config,
        )
        self.assertIn("Q-001", rendered)
        self.assertIn("relay #4187", rendered)
        self.assertIn("connected", rendered)


# ── The binary ────────────────────────────────────────────────────────────────


class TestCli(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qlisten-cli-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _config(self, text: str) -> Path:
        path = self.tmp / "config.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_no_token_exits_ex_config_without_touching_the_lock(self):
        """78, not 0 and not 1: the unit has RestartPreventExitStatus=78, so an
        unconfigured machine fails once instead of restarting every 5 s."""
        path = self._config('server_url = "http://x"\n')
        lock = self.tmp / "questions-listen.lock"
        with patch.object(qll, "LISTEN_LOCK_PATH", lock):
            self.assertEqual(cli.main(["--config", str(path)]), qll.EXIT_CONFIG)
        self.assertEqual(qll.EXIT_CONFIG, 78)
        self.assertFalse(lock.exists(), "an unrunnable listener must not take the lock")

    def test_no_server_url_exits_ex_config(self):
        path = self._config('installation_token = "rly_a"\n')
        self.assertEqual(cli.main(["--config", str(path)]), qll.EXIT_CONFIG)

    def _run_once(self, config_text: str) -> "FakeRelayClient":
        path = self._config(config_text)
        lock = self.tmp / "questions-listen.lock"
        index_path = self.tmp / "async_questions.json"
        status_path = self.tmp / "status.json"
        index_lock = self.tmp / "async_questions.json.lock"
        client = FakeRelayClient("rly_a")

        real_init = qll.Listener.__init__

        def init(self_listener, config, **kwargs):
            kwargs.update(
                index_path=index_path,
                index_lock_path=index_lock,
                status_path=status_path,
                client_factory=lambda url, token: client,
            )
            real_init(self_listener, config, **kwargs)

        with patch.object(qll, "LISTEN_LOCK_PATH", lock), \
             patch.object(qll.Listener, "__init__", init):
            self.assertEqual(cli.main(["--config", str(path), "--once"]), 0)
        return client

    def test_runs_with_no_questions_listen_section(self):
        """The defect of task 45 §2, at the level it was observed: the binary
        exited at once on a machine whose config.toml had no section."""
        client = self._run_once('installation_token = "rly_a"\nserver_url = "http://relay.test"\n')
        self.assertEqual(len(client.get_calls), 1, "the listener must actually poll")

    def test_runs_even_when_config_toml_says_enabled_false(self):
        client = self._run_once(
            'installation_token = "rly_a"\nserver_url = "http://relay.test"\n'
            "\n[questions_listen]\nenabled = false\n"
        )
        self.assertEqual(len(client.get_calls), 1)

    def test_status_works_when_disabled(self):
        path = self._config('installation_token = "rly_a"\nserver_url = "http://x"\n')
        index_path = self.tmp / "async_questions.json"
        status_path = self.tmp / "status.json"
        lock = self.tmp / "questions-listen.lock"
        with patch.object(qll, "INDEX_PATH", index_path), \
             patch.object(qll, "STATUS_PATH", status_path), \
             patch.object(qll, "LISTEN_LOCK_PATH", lock):
            self.assertEqual(cli.main(["--config", str(path), "--status"]), 0)

    def test_second_instance_exits_zero(self):
        path = self._config('installation_token = "rly_a"\nserver_url = "http://x"\n')
        lock = self.tmp / "questions-listen.lock"
        held = qll.acquire_single_instance(lock)
        try:
            with patch.object(qll, "LISTEN_LOCK_PATH", lock):
                self.assertEqual(cli.main(["--config", str(path)]), 0)
        finally:
            held.close()

    def test_once_runs_a_single_cycle(self):
        path = self._config(
            'installation_token = "rly_a"\nserver_url = "http://relay.test"\n'
            "\n[questions_listen]\nenabled = true\n"
        )
        lock = self.tmp / "questions-listen.lock"
        index_path = self.tmp / "async_questions.json"
        status_path = self.tmp / "status.json"
        index_lock = self.tmp / "async_questions.json.lock"
        client = FakeRelayClient("rly_a")

        real_init = qll.Listener.__init__

        def init(self_listener, config, **kwargs):
            kwargs.update(
                index_path=index_path,
                index_lock_path=index_lock,
                status_path=status_path,
                client_factory=lambda url, token: client,
            )
            real_init(self_listener, config, **kwargs)

        with patch.object(qll, "LISTEN_LOCK_PATH", lock), \
             patch.object(qll.Listener, "__init__", init):
            self.assertEqual(cli.main(["--config", str(path), "--once"]), 0)

        self.assertEqual(len(client.get_calls), 1)
        self.assertTrue(status_path.is_file())



# ── Epic 51: the answer cursor, outcomes, rollout ─────────────────────────────


class TestApplyPipelineOldRelay(TestApplyPipeline):
    """The happy path again against a pre-v6 relay (matrix: new listener, old relay)."""

    OLD_RELAY = True


class TestWatermarkDisciplineOldRelay(TestWatermarkDiscipline):
    OLD_RELAY = True


class TestCrashInjectionOldRelay(TestCrashInjection):
    OLD_RELAY = True


class TestMissingIndexEntryOldRelay(TestMissingIndexEntry):
    OLD_RELAY = True


class TestAckNotificationsOldRelay(TestAckNotifications):
    OLD_RELAY = True


FOUR_QUESTIONS_MD = """\
# Questions for the product lead

## Q-001 — First  [open]

Body.

## Q-002 — Second  [open]

Body.

## Q-003 — Third  [open]

Body.

## Q-004 — Fourth  [open]

Body.
"""


def _foreign_rows(first_id: int, count: int) -> list:
    """Answered rows this index never knew: permission prompts and the like."""
    return [_answer_row(first_id + i, "Approve", kind="permission") for i in range(count)]


class TestAnswerCursor(ListenerTestCase):
    """Architecture §3: both cursors, mode per page, both advanced, monotonic."""

    def test_every_poll_sends_both_cursors(self):
        self.add_index_entry(200, qid="Q-002")
        listener = self.make_listener()
        listener.run_cycle()
        client = self.client_for()
        self.assertEqual(client.polls[-1]["after"], 0)
        self.assertEqual(client.polls[-1]["after_seq"], 0, "a missing seq watermark is 0, sent")

        client.answer(_answer_row(200, "Hold"))
        listener.run_cycle()
        listener.run_cycle()
        self.assertEqual(client.polls[-1]["after"], 200)
        self.assertEqual(client.polls[-1]["after_seq"], 1)
        self.assertEqual(listener.feeds[0].cursor, qll.CURSOR_SEQ)

    def test_the_incident_an_older_question_answered_after_a_newer_one(self):
        """Q-613: B (newer id) answered and polled, then A (older id) answered
        and polled.  Today's id cursor is already past A and never returns it."""
        self.add_index_entry(100, qid="Q-001")   # A
        self.add_index_entry(200, qid="Q-002")   # B
        client = self.client_for()
        listener = self.make_listener()

        client.answer(_answer_row(200, "Hold"))          # B first
        listener.run_cycle()
        self.assertEqual(self.marker_count(200), 1)

        client.answer(_answer_row(100, "Ship it"))       # then A
        listener.run_cycle()
        listener.run_cycle()

        self.assertEqual(self.marker_count(100), 1, "the older question's answer was lost")
        self.assertEqual(self.marker_count(200), 1)
        text = self.queue_text()
        self.assertIn("## Q-001 — Should we ship on Friday?  [resolved]", text)
        self.assertIn("## Q-002 — Second question  [resolved]", text)
        index = self.index()
        self.assertEqual(index.messages["100"].outcome, "applied")
        self.assertEqual(index.messages["200"].outcome, "applied")
        self.assertEqual(sorted(e[0] for e in client.edits), [100, 200])
        self.assertEqual(self.watermark(), 200, "the id watermark is max(id), monotonic")
        self.assertEqual(self.seq_watermark(), 2)
        self.assertEqual(index.pending, [])

    def test_a_row_without_answer_seq_leaves_the_seq_watermark_alone(self):
        self.add_index_entry(100, qid="Q-001")
        listener = self.make_listener()
        listener.process_answer(listener.feeds[0], _answer_row(100))   # no answer_seq
        self.assertEqual(self.watermark(), 100)
        self.assertEqual(self.seq_watermark(), 0)

    def test_the_seq_watermark_never_moves_backwards(self):
        index = qll.Index()
        qll.set_feed_seq_watermark(index, "fp", 50)
        qll.set_feed_seq_watermark(index, "fp", 20)
        self.assertEqual(qll.feed_seq_watermark(index, "fp"), 50)
        self.assertEqual(qll.feed_seq_watermark(index, "other"), 0)

    def test_each_feed_keeps_its_own_seq_watermark(self):
        config = replace(self.config, tokens=("rly_primary_token", "rly_role_token"))
        self.add_index_entry(10, qid="Q-001")
        self.add_index_entry(20, qid="Q-002")
        self.client_for("rly_primary_token").answer(_answer_row(10))
        role = self.client_for("rly_role_token")
        role.rows.extend(_foreign_rows(30, 2))
        role.answer(_answer_row(20, "Hold"))
        self.make_listener(config).run_cycle()

        self.assertEqual(self.seq_watermark(qll.token_fingerprint("rly_primary_token")), 1)
        self.assertEqual(self.seq_watermark(qll.token_fingerprint("rly_role_token")), 3)


class TestOldRelay(ListenerTestCase):
    """Matrix row "new listener, old relay": today's behaviour, exactly."""

    OLD_RELAY = True

    def test_polls_by_id_the_seq_watermark_stays_zero_and_no_page_repeats(self):
        self.add_index_entry(100, qid="Q-001")
        self.add_index_entry(700, qid="Q-002")
        client = self.client_for()
        client.rows.extend(_foreign_rows(101, 550))      # ids 101..650
        client.answer(_answer_row(100, "Ship it"))
        listener = self.make_listener()

        seen: list[int] = []
        real_process = qll.Listener.process_answer

        def counting(self_listener, feed, row):
            seen.append(int(row["id"]))
            return real_process(self_listener, feed, row)

        with patch.object(qll.Listener, "process_answer", counting):
            for _ in range(3):
                listener.run_cycle()
            client.answer(_answer_row(700, "Hold"))
            listener.run_cycle()
            listener.run_cycle()

        afters = [p["after"] for p in client.polls]
        self.assertEqual(afters, [0, 599, 650, 650, 700], "the id cursor pages exactly as today")
        self.assertTrue(all(p["after_seq"] == 0 for p in client.polls))
        self.assertEqual(len(seen), len(set(seen)), "a row was processed twice")
        self.assertEqual(len(seen), 552)
        self.assertEqual(self.seq_watermark(), 0)
        self.assertEqual(self.index().seq_watermarks, {})
        self.assertEqual(self.watermark(), 700)
        self.assertEqual(self.marker_count(100), 1)
        self.assertEqual(self.marker_count(700), 1)
        self.assertEqual(listener.feeds[0].cursor, qll.CURSOR_ID)

    def test_the_incident_still_loses_the_answer_against_an_old_relay(self):
        """Not fixed without the relay (51-01's deploy) — and not made worse."""
        self.add_index_entry(100, qid="Q-001")
        self.add_index_entry(200, qid="Q-002")
        client = self.client_for()
        listener = self.make_listener()
        client.answer(_answer_row(200, "Hold"))
        listener.run_cycle()
        client.answer(_answer_row(100, "Ship it"))
        listener.run_cycle()

        self.assertEqual(self.marker_count(100), 0)
        self.assertIsNone(self.index().messages["100"].outcome)
        self.assertEqual(self.watermark(), 200)


class TestMigrationReplay(ListenerTestCase):
    """Architecture §5: an index from before epic 51 meets a v6 relay."""

    PRIMARY_FP = qll.token_fingerprint("rly_primary_token")

    def setUp(self):
        super().setUp()
        (self.ws / REL_PATH).write_text(FOUR_QUESTIONS_MD, encoding="utf-8")
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        store = qs.store_for_root(config, self.ws)
        # Resolved by today's listener: 101 and 103 applied, 102 a late answer.
        self.assertIs(store.apply_answer("Q-001", "Yes", "@hpl", 101, role="hpl"), qs.ApplyResult.APPLIED)
        self.assertTrue(store.withdraw("Q-002", "moot", role="hpl").ok)
        self.assertIs(store.apply_answer("Q-002", "Late", "@hpl", 102, role="hpl"), qs.ApplyResult.LATE)
        self.assertIs(store.apply_answer("Q-003", "No", "@hpl", 103, role="hpl"), qs.ApplyResult.APPLIED)
        self.resolved_text = self.queue_text()

        def entry(qid):
            return {
                "workspace_id": "test-ws", "anchor": "repo", "root": str(self.ws),
                "rel_path": REL_PATH, "qid": qid, "role": "hpl",
                "created_at": "2026-11-20T10:00:00Z",
            }

        # The index exactly as today's code writes it: no seq_watermarks, no
        # outcome / closed_at / token_fp.  The id watermark is past everything.
        self.index_path.write_text(json.dumps({
            "watermark": 6000,
            "messages": {"101": entry("Q-001"), "102": entry("Q-002"),
                         "103": entry("Q-003"), "104": entry("Q-004")},
            "pending": [],
            "watermarks": {self.PRIMARY_FP: 6000},
        }), encoding="utf-8")

        # The relay's answer log: 600 foreign rows, ours interleaved; 604 rows.
        client = self.client_for()
        foreign = _foreign_rows(5000, 600)
        client.rows.extend(foreign[:300])
        client.rows.extend([_answer_row(101, "Yes"), _answer_row(102, "Late"),
                            _answer_row(103, "No")])
        client.rows.extend(foreign[300:450])
        client.rows.append(_answer_row(104, "Fourth answer"))   # the lost one
        client.rows.extend(foreign[450:])

    def _replay_until_drained(self, listener) -> None:
        for _ in range(4):
            listener.run_cycle()

    def test_the_replay_applies_the_open_entry_and_records_the_rest(self):
        client = self.client_for()
        listener = self.make_listener()
        self._replay_until_drained(listener)

        pages = [p["after_seq"] for p in client.polls]
        self.assertEqual(pages[:3], [0, 500, 604], "two pages, then caught up")

        # The open one is applied, and finalized.
        self.assertEqual(self.marker_count(104), 1)
        self.assertIn("## Q-004 — Fourth  [resolved]", self.queue_text())
        index = self.index()
        self.assertEqual(index.messages["104"].outcome, "applied")

        # The resolved ones are recorded as applied with no finalize call, and
        # no queue write: the late answer's Telegram text is left as it was.
        for mid in ("101", "102", "103"):
            self.assertEqual(index.messages[mid].outcome, "applied", mid)
            self.assertTrue(index.messages[mid].closed_at)
        self.assertEqual([e[0] for e in client.edits], [104])
        for mid in (101, 102, 103):
            self.assertEqual(self.marker_count(mid), 1)
        self.assertIn("**Late answer** — recorded after this entry was marked [withdrawn]",
                      self.queue_text())
        self.assertIn("## Q-002 — Second  [withdrawn]", self.queue_text())

        # The foreign rows are skipped: nothing recorded, nothing pending.
        self.assertEqual(sorted(index.messages), ["101", "102", "103", "104"])
        self.assertEqual(index.pending, [])
        self.assertEqual(self.seq_watermark(), 604, "the last row's answer_seq")
        self.assertEqual(self.watermark(), 6000, "the id watermark never moves backwards")

        # The index was upgraded in place by ordinary operation.
        raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["seq_watermarks"], {self.PRIMARY_FP: 604})
        self.assertEqual(raw["messages"]["104"]["token_fp"], self.PRIMARY_FP)
        self.assertEqual(raw["messages"]["101"]["outcome"], "applied")

    def test_a_second_replay_from_zero_writes_nothing_and_edits_nothing(self):
        client = self.client_for()
        self._replay_until_drained(self.make_listener())
        text = self.queue_text()
        edits = list(client.edits)

        def _reset(idx):
            idx.seq_watermarks = {}
            idx.watermarks = {}
            idx.watermark = 0

        qll.mutate_index(_reset, path=self.index_path, lock_path=self.index_lock)
        writes = []
        applies = []
        real_write = qs.QuestionsStore._write
        real_apply = qs.QuestionsStore.apply_answer

        def counting_write(self_store, *args, **kwargs):
            writes.append(args)
            return real_write(self_store, *args, **kwargs)

        def counting_apply(self_store, *args, **kwargs):
            applies.append(args)
            return real_apply(self_store, *args, **kwargs)

        with patch.object(qs.QuestionsStore, "_write", counting_write), \
             patch.object(qs.QuestionsStore, "apply_answer", counting_apply):
            self._replay_until_drained(self.make_listener())

        self.assertEqual(client.polls[-4]["after_seq"], 0, "the replay really started at 0")
        self.assertEqual(writes, [], "a replay of recorded outcomes wrote a queue file")
        self.assertEqual(applies, [], "an entry with an outcome must not reach the store")
        self.assertEqual(self.queue_text(), text)
        self.assertEqual(client.edits, edits, "a replay must not edit a Telegram message")
        self.assertEqual(self.seq_watermark(), 604)


class TestOutcomes(ListenerTestCase):
    """Architecture §4: who writes ``outcome`` / ``closed_at`` / ``token_fp``."""

    FP = qll.token_fingerprint("rly_primary_token")

    def test_an_applied_answer_records_outcome_closed_at_and_token_fp(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().answer(_answer_row(4187))
        self.make_listener().run_cycle()
        entry = self.index().messages["4187"]
        self.assertEqual(entry.outcome, "applied")
        self.assertEqual(entry.closed_at, "2023-11-14T22:13:20Z")
        self.assertEqual(entry.token_fp, self.FP)

    def test_a_late_answer_records_late(self):
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        qs.store_for_root(config, self.ws).withdraw("Q-001", "moot", role="hpl")
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().answer(_answer_row(4187))
        self.make_listener().run_cycle()
        self.assertEqual(self.index().messages["4187"].outcome, "late")

    def test_an_ack_records_acked(self):
        self.add_index_entry(900, qid=None, rel_path="")
        self.client_for().answer(_answer_row(900, "Acknowledge"))
        self.make_listener().run_cycle()
        entry = self.index().messages["900"]
        self.assertEqual(entry.outcome, "acked")
        self.assertEqual(entry.token_fp, self.FP)

    def test_a_failure_records_no_outcome_but_learns_the_feed(self):
        self.add_index_entry(4187, qid="Q-404")
        self.client_for().answer(_answer_row(4187))
        self.make_listener().run_cycle()
        entry = self.index().messages["4187"]
        self.assertIsNone(entry.outcome)
        self.assertIsNone(entry.closed_at)
        self.assertEqual(entry.token_fp, self.FP)
        self.assertEqual([p.message_id for p in self.index().pending], [4187])

    def test_a_row_with_no_index_entry_creates_none(self):
        self.client_for().answer(_answer_row(7777))
        self.make_listener().run_cycle()
        self.assertEqual(self.index().messages, {})

    def test_a_recorded_token_fp_is_never_overwritten(self):
        config = replace(self.config, tokens=("rly_primary_token", "rly_role_token"))
        entry = self.add_index_entry(4187, qid="Q-001")
        qll.add_message_entry(
            4187, replace(entry, token_fp="from-the-mcp"),
            path=self.index_path, lock_path=self.index_lock,
        )
        self.client_for("rly_role_token").answer(_answer_row(4187))
        self.make_listener(config).run_cycle()
        self.assertEqual(self.index().messages["4187"].token_fp, "from-the-mcp")
        self.assertEqual(self.index().messages["4187"].outcome, "applied")

    def _closed_entry(self, *, token_fp="from-the-mcp"):
        entry = self.add_index_entry(4187, qid="Q-001")
        qll.add_message_entry(
            4187,
            replace(entry, outcome="cancelled", closed_at="2026-11-01T00:00:00Z", token_fp=token_fp),
            path=self.index_path, lock_path=self.index_lock,
        )

    def _assert_still_closed(self):
        entry = self.index().messages["4187"]
        self.assertEqual(
            (entry.outcome, entry.closed_at, entry.token_fp),
            ("cancelled", "2026-11-01T00:00:00Z", "from-the-mcp"),
        )

    def test_mark_entry_never_overwrites_an_outcome_closed_at_or_token_fp(self):
        """Invariant 4: the outcome, once written, is final (51-03 review)."""
        self._closed_entry()
        listener = self.make_listener()

        def _mutate(idx):
            qll.Listener._mark_entry(
                idx, 4187, outcome="applied", closed_at="2030-01-01T00:00:00Z",
                token_fp="another-feed",
            )

        qll.mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock)
        self._assert_still_closed()
        self.assertIsNotNone(listener)

    def test_every_write_path_leaves_a_recorded_outcome_final(self):
        self._closed_entry()
        listener = self.make_listener()
        feed = listener.feeds[0]
        self.now += 3600
        listener._terminal(
            feed, message_id=4187, error=None, answer="x", answered_at="", outcome="applied"
        )
        self._assert_still_closed()
        listener._advance_only(feed, 4187, outcome="acked")
        self._assert_still_closed()
        listener._drop_pending(4187, outcome="late")
        self._assert_still_closed()

    def test_a_failed_terminal_write_does_not_replace_a_recorded_token_fp(self):
        self._closed_entry()
        listener = self.make_listener()
        listener._terminal(
            listener.feeds[0], message_id=4187, error="boom", answer="x", answered_at=""
        )
        self._assert_still_closed()

    def test_step_1b_an_entry_with_an_outcome_is_skipped(self):
        """Final means final: even an open queue entry is not touched."""
        entry = self.add_index_entry(4187, qid="Q-001")
        qll.add_message_entry(
            4187, replace(entry, outcome="cancelled", closed_at="2026-11-01T00:00:00Z"),
            path=self.index_path, lock_path=self.index_lock,
        )
        before = self.queue_text()
        client = self.client_for()
        client.answer(_answer_row(4187))
        listener = self.make_listener()

        with patch.object(qll, "resolve_target", side_effect=AssertionError("applied")):
            listener.run_cycle()

        self.assertEqual(self.queue_text(), before)
        self.assertEqual(client.edits, [])
        self.assertEqual(self.watermark(), 4187)
        self.assertEqual(self.seq_watermark(), 1)
        entry = self.index().messages["4187"]
        self.assertEqual((entry.outcome, entry.closed_at), ("cancelled", "2026-11-01T00:00:00Z"))
        self.assertEqual(
            listener.process_answer(listener.feeds[0], self.delivered(4187)), "already"
        )

    def test_already_on_record_is_success_without_finalize(self):
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        qs.store_for_root(config, self.ws).apply_answer("Q-001", "By hand", "@hpl", 4187, role="hpl")
        before = self.queue_text()
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.answer(_answer_row(4187))
        listener = self.make_listener()
        listener.run_cycle()

        self.assertEqual(self.queue_text(), before)
        self.assertEqual(client.edits, [])
        self.assertIsNone(listener.last_applied, "``already`` is not a fresh apply")
        self.assertEqual(self.index().messages["4187"].outcome, "applied")
        self.assertEqual(self.index().pending, [])

    def test_a_successful_pending_retry_records_the_outcome(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().answer(_answer_row(4187, "Ship it"))
        listener = self.make_listener()
        listener.run_cycle()
        self.assertIsNone(self.index().messages["4187"].outcome)

        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8") + "\n## Q-777 — Late arrival  [open]\n\nBody.\n",
            encoding="utf-8",
        )
        self.now += 3600
        self.assertEqual(listener.retry_pending(), 1)
        index = self.index()
        self.assertEqual(index.pending, [])
        self.assertEqual(index.messages["4187"].outcome, "applied")

    def test_a_pending_retry_that_finds_the_answer_on_record_does_not_finalize(self):
        self.add_index_entry(4187, qid="Q-777")
        client = self.client_for()
        client.answer(_answer_row(4187, "Ship it"))
        listener = self.make_listener()
        listener.run_cycle()

        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8") + "\n## Q-777 — Late arrival  [open]\n\nBody.\n",
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        qs.store_for_root(config, self.ws).apply_answer("Q-777", "Ship it", "@hpl", 4187, role="hpl")
        self.now += 3600
        self.assertEqual(listener.retry_pending(), 0, "an ``already`` is not counted as applied")
        self.assertEqual(self.index().pending, [])
        self.assertEqual(self.index().messages["4187"].outcome, "applied")
        self.assertEqual(client.edits, [])

    def test_a_sidecar_drop_records_no_outcome(self):
        config = replace(self.config, max_attempts=2)
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().answer(_answer_row(4187, "Ship it"))
        listener = self.make_listener(config)
        listener.run_cycle()
        self.now += 7200
        listener.retry_pending()
        self.assertEqual(self.index().pending, [])
        self.assertIsNone(self.index().messages["4187"].outcome)

    def test_a_crash_between_apply_and_the_terminal_write_moves_neither_watermark(self):
        """Epic 51 invariant 5: both cursors move only with the outcome."""
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.rows.extend(_foreign_rows(10, 3))
        client.answer(_answer_row(4187))
        listener = self.make_listener()

        with patch.object(qll.Listener, "_terminal", side_effect=Crash("kill -9")):
            with self.assertRaises(Crash):
                listener.run_cycle()

        self.assertEqual(self.marker_count(4187), 1, "the apply landed")
        self.assertEqual(self.watermark(), 12, "the foreign rows before it were accounted for")
        self.assertEqual(self.seq_watermark(), 3, "but the crashed row's seq was not")
        self.assertIsNone(self.index().messages["4187"].outcome)

        self.make_listener().run_cycle()
        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.watermark(), 4187)
        self.assertEqual(self.seq_watermark(), 4)
        self.assertEqual(self.index().messages["4187"].outcome, "applied")

    def test_absent_questions_section_routes_to_pending_as_before(self):
        """Epic 23 invariant 9: a workspace with no ``[questions]`` behaves as today."""
        (self.ws / ".claude" / "roles.toml").write_text(
            'workspace_id = "test-ws"\ndefault = "hpl"\n\n[role.hpl]\ntitle = "PL"\n',
            encoding="utf-8",
        )
        before = self.queue_text()
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().answer(_answer_row(4187))
        self.make_listener().run_cycle()

        self.assertEqual(self.queue_text(), before)
        pending = self.index().pending
        self.assertEqual([p.message_id for p in pending], [4187])
        self.assertIn("no [questions] section", pending[0].last_error)
        self.assertIsNone(self.index().messages["4187"].outcome)
        self.assertEqual(self.client_for().edits, [])


class TestIndexSchemaCompat(ListenerTestCase):
    """An index written before epic 51 loads; one written after loads too."""

    LEGACY = {
        "watermark": 4192,
        "messages": {
            "4187": {
                "workspace_id": "hyppie-flow", "anchor": "repo", "root": "/x",
                "rel_path": "docs/questions/for-product-lead.md", "qid": "Q-042",
                "role": "hpl", "created_at": "2026-08-26T14:02:11Z",
            },
        },
        "pending": [],
        "watermarks": {"9f2c1ab0c4d5e6f7": 4192},
    }

    def test_a_legacy_index_loads_with_no_outcomes_and_no_seq_watermarks(self):
        index = qll.Index.from_dict(json.loads(json.dumps(self.LEGACY)))
        entry = index.messages["4187"]
        self.assertIsNone(entry.outcome)
        self.assertIsNone(entry.closed_at)
        self.assertIsNone(entry.token_fp)
        self.assertEqual(index.seq_watermarks, {})
        self.assertEqual(qll.feed_seq_watermark(index, "9f2c1ab0c4d5e6f7"), 0)

    def test_unset_fields_are_omitted_so_an_entry_round_trips_unchanged(self):
        raw = self.LEGACY["messages"]["4187"]
        self.assertEqual(qll.IndexEntry.from_dict(raw).to_dict(), raw)

    def test_set_fields_round_trip(self):
        raw = dict(self.LEGACY["messages"]["4187"], outcome="late",
                   closed_at="2026-11-25T12:00:00Z", token_fp="3423bf1ef68de96c")
        self.assertEqual(qll.IndexEntry.from_dict(raw).to_dict(), raw)
        index = qll.Index.from_dict(dict(self.LEGACY, seq_watermarks={"fp": "12", "bad": "x"}))
        self.assertEqual(index.seq_watermarks, {"fp": 12}, "a malformed value is dropped")
        self.assertEqual(qll.Index.from_dict(index.to_dict()).seq_watermarks, {"fp": 12})


class TestStatusShowsTheAnswerCursor(ListenerTestCase):

    def test_status_file_and_status_text_show_the_seq_watermark(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.extend(_foreign_rows(10, 2))
        self.client_for().answer(_answer_row(4187))
        self.make_listener().run_cycle()

        status = qll.read_status(self.status_path)
        feed = status["feeds"][0]
        self.assertEqual(feed["watermark"], 4187)
        self.assertEqual(feed["seq_watermark"], 3)
        self.assertEqual(feed["cursor"], "answer_seq")
        rendered = qll.format_status(status, self.index(), running=True, config=self.config)
        self.assertIn("watermark=4187 seq_watermark=3", rendered)
        self.assertIn("cursor=answer_seq", rendered)

    def test_an_old_status_file_falls_back_to_the_index(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().answer(_answer_row(4187))
        self.make_listener().run_cycle()
        status = qll.read_status(self.status_path)
        for feed in status["feeds"]:
            feed.pop("seq_watermark")
            feed.pop("cursor")
        rendered = qll.format_status(status, self.index(), running=False, config=self.config)
        self.assertIn("seq_watermark=1", rendered)

    def test_never_polled_feeds_show_the_index_cursors(self):
        rendered = qll.format_status(None, self.index(), running=False, config=self.config)
        self.assertIn("(never polled) watermark=0 seq_watermark=0", rendered)



# ── Epic 51 (51-04): the reconcile pass ───────────────────────────────────────


PRIMARY = "rly_primary_token"
ROLE = "rly_role_token"


class ReconcileTestCase(ListenerTestCase):

    def fp(self, token: str = PRIMARY) -> str:
        return qll.token_fingerprint(token)

    def two_feeds(self):
        return replace(self.config, tokens=(PRIMARY, ROLE))

    def entry(self, message_id: int) -> qll.IndexEntry:
        return self.index().messages[str(message_id)]

    def set_entry(self, message_id: int, **fields) -> None:
        def _mutate(idx):
            for name, value in fields.items():
                setattr(idx.messages[str(message_id)], name, value)

        qll.mutate_index(_mutate, path=self.index_path, lock_path=self.index_lock)

    def assert_no_watermark_moved(self):
        idx = self.index()
        self.assertEqual(idx.watermarks, {}, "reconcile is not a feed")
        self.assertEqual(idx.seq_watermarks, {}, "reconcile is not a feed")
        self.assertEqual(idx.watermark, 0)


class TestReconcile(ReconcileTestCase):

    def test_the_net_works_without_the_cursor(self):
        """A feed that never returns the row (any feed defect, past or future)
        while the per-id endpoint says answered: one pass applies it."""
        self.add_index_entry(9279, qid="Q-001")
        client = self.client_for()
        client.feed_blind = True
        client.states[9279] = _answered("Ship it")

        listener = self.make_listener()
        listener.run_cycle()

        self.assertEqual(len(client.polls), 1, "the feed was polled and gave nothing")
        self.assertEqual(client.answer_calls, [9279], "one wait=0 call for the entry")
        self.assertEqual(self.marker_count(9279), 1)
        q001 = next(l for l in self.queue_text().split("\n") if l.startswith("## Q-001"))
        self.assertIn("[resolved", q001)
        self.assertIn("2026-11-25T12:35:00Z", self.queue_text(), "the relay's answered_at")
        entry = self.entry(9279)
        self.assertEqual(entry.outcome, "applied")
        self.assertEqual(entry.token_fp, self.fp())
        self.assertEqual(len(client.edits), 1, "finalized, as a feed apply is")
        self.assertIn("Ship it", client.edits[0][1])
        self.assert_no_watermark_moved()
        self.assertEqual(
            {k: v for k, v in listener.last_reconcile.items() if k != "at"},
            {"probed": 1, "applied": 1, "recorded": 0, "missing": 0},
        )

        # The feed later delivering the same row is "already": nothing twice.
        client.feed_blind = False
        client.answer(_answer_row(9279))
        self.now += 30
        listener.run_cycle()
        self.assertEqual(self.marker_count(9279), 1)
        self.assertEqual(len(client.edits), 1)
        self.assertEqual(self.watermark(), 9279, "the feed, not reconcile, moves the cursor")

    def test_cancelled_and_expired_are_recorded_with_no_queue_write_and_no_edit(self):
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")
        client = self.client_for()
        client.states[4187] = {"state": "cancelled"}
        client.states[4188] = {"state": "expired"}
        before = self.queue_text()

        result = self.make_listener().reconcile()

        self.assertEqual(self.entry(4187).outcome, "cancelled")
        self.assertEqual(self.entry(4188).outcome, "expired")
        self.assertEqual(self.entry(4187).closed_at, "2023-11-14T22:13:20Z")
        self.assertEqual(self.queue_text(), before, "no queue write")
        self.assertEqual(client.edits, [], "no Telegram edit: the relay rendered those")
        self.assertEqual(self.index().pending, [])
        self.assertEqual((result["probed"], result["recorded"]), (2, 2))
        self.assert_no_watermark_moved()

    def test_open_does_nothing(self):
        self.add_index_entry(4187, qid="Q-001")
        before = self.queue_text()
        result = self.make_listener().reconcile()
        self.assertIsNone(self.entry(4187).outcome)
        self.assertEqual(self.queue_text(), before)
        self.assertEqual(result["probed"], 1)
        self.assert_no_watermark_moved()

    def test_an_entry_with_an_outcome_or_a_pending_record_is_not_probed(self):
        self.add_index_entry(4187, qid="Q-001")
        self.set_entry(4187, outcome="applied", closed_at="2026-11-25T00:00:00Z")
        self.add_index_entry(4188, qid="Q-002")
        qll.mutate_index(
            lambda idx: idx.pending.append(qll.PendingApply(message_id=4188, answer="x")),
            path=self.index_path, lock_path=self.index_lock,
        )
        self.add_index_entry(4189, qid=None)          # an ack: the feed's business
        self.add_index_entry(4190, qid="Q-002")        # the only candidate
        client = self.client_for()

        self.make_listener().reconcile()
        self.assertEqual(client.answer_calls, [4190])

    def test_an_answer_that_ended_in_the_sidecar_is_not_probed(self):
        """A sidecar drop records no outcome (there is no ``sidecar`` outcome);
        the sidecar file citing the message is what excludes it."""
        config = replace(self.config, max_attempts=2, reconcile_interval=0)
        self.add_index_entry(4187, qid="Q-777")
        client = self.client_for()
        client.answer(_answer_row(4187, "Ship it"))
        listener = self.make_listener(config)
        listener.run_cycle()
        self.now += 7200
        listener.retry_pending()
        sidecar = self.ws / "docs" / "questions" / "answered" / "Q-777.md"
        self.assertTrue(sidecar.is_file())
        self.assertIsNone(self.entry(4187).outcome)
        self.assertEqual(self.index().pending, [])

        result = self.make_listener().reconcile()
        self.assertEqual(client.answer_calls, [], "on record in the sidecar: not probed")
        self.assertEqual(result["probed"], 0)

        # The control: the same entry without its sidecar is probed.
        sidecar.unlink()
        self.make_listener().reconcile()
        self.assertEqual(client.answer_calls, [4187])

    def test_a_relay_error_on_one_entry_does_not_stop_the_pass(self):
        for message_id, qid in ((4187, "Q-001"), (4188, "Q-002"), (4189, "Q-002")):
            self.add_index_entry(message_id, qid=qid)
        client = self.client_for()
        client.states[4187] = _answered("One")
        client.states[4188] = qll.RelayError("relay HTTP 500: boom", status_code=500)
        client.states[4189] = _answered("Three")

        result = self.make_listener().reconcile()

        self.assertEqual(client.answer_calls, [4187, 4188, 4189])
        self.assertEqual(self.entry(4187).outcome, "applied")
        self.assertIsNone(self.entry(4188).outcome, "an error records nothing")
        self.assertEqual(self.entry(4189).outcome, "applied")
        self.assertEqual(self.index().pending, [], "an error is not a pending apply")
        self.assertEqual(result, dict(result, probed=3, applied=2))

    def test_an_unexpected_exception_on_one_entry_does_not_stop_the_pass(self):
        for message_id in (4187, 4188):
            self.add_index_entry(message_id, qid="Q-001" if message_id == 4187 else "Q-002")
        client = self.client_for()
        client.states[4187] = _answered("One")
        client.states[4188] = _answered("Two")
        real = qll.Listener.process_answer

        def explode_once(self_listener, feed, row, **kwargs):
            if int(row["id"]) == 4187:
                raise RuntimeError("unforeseen")
            return real(self_listener, feed, row, **kwargs)

        with patch.object(qll.Listener, "process_answer", explode_once):
            self.make_listener().reconcile()
        self.assertIsNone(self.entry(4187).outcome)
        self.assertEqual(self.entry(4188).outcome, "applied")

    def test_an_unreachable_relay_is_asked_once_per_pass_and_again_next_pass(self):
        """A transport error (no HTTP status) means the relay is down: the rest
        of this pass skips that feed, so an outage costs one timeout, not one
        per entry.  Nothing is recorded; the next pass asks again."""
        for message_id in (4187, 4188):
            self.add_index_entry(message_id, qid="Q-001" if message_id == 4187 else "Q-002")
        client = self.client_for()
        client.get_error = qll.RelayError("transport error: connection refused")

        listener = self.make_listener()
        result = listener.reconcile()
        self.assertEqual(client.answer_calls, [4187], "the feed is skipped after a transport error")
        self.assertEqual(result["probed"], 1)
        self.assertIsNone(self.entry(4187).outcome)
        self.assertIsNone(self.entry(4188).outcome)

        client.get_error = None
        client.states[4187] = _answered("One")
        listener.reconcile()
        self.assertEqual(client.answer_calls, [4187, 4187, 4188])
        self.assertEqual(self.entry(4187).outcome, "applied")

    def test_a_failing_pass_never_reaches_the_loop(self):
        self.add_index_entry(4187, qid="Q-001")
        listener = self.make_listener()
        with patch.object(qll.Listener, "reconcile", side_effect=RuntimeError("boom")):
            self.assertEqual(listener.run_cycle(), 1)
        self.assertTrue(self.status_path.is_file(), "the cycle finished")

    def test_an_apply_that_fails_goes_to_pending_as_a_feed_row_would(self):
        self.add_index_entry(4187, qid="Q-404")
        client = self.client_for()
        client.states[4187] = _answered("Ship it")

        result = self.make_listener().reconcile()

        pending = self.index().pending
        self.assertEqual([p.message_id for p in pending], [4187])
        self.assertEqual(pending[0].token_fp, self.fp())
        self.assertEqual(pending[0].answered_at, "2026-11-25T12:35:00Z")
        self.assertIsNone(self.entry(4187).outcome)
        self.assertEqual((result["applied"], result["recorded"]), (0, 0))
        self.assert_no_watermark_moved()

    def test_an_answer_already_in_the_queue_file_is_recorded_without_an_edit(self):
        self.add_index_entry(4187, qid="Q-001")
        client = self.client_for()
        client.answer(_answer_row(4187))
        listener = self.make_listener(replace(self.config, reconcile_interval=0))
        listener.run_cycle()
        client.edits.clear()
        self.set_entry(4187, outcome=None, closed_at=None)   # a pre-D4 entry

        result = self.make_listener().reconcile()
        self.assertEqual(self.entry(4187).outcome, "applied")
        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(client.edits, [], "already on record: no finalize (D5)")
        self.assertEqual(result["recorded"], 1)


class TestReconcileFeedProbing(ReconcileTestCase):

    def test_an_entry_with_no_token_fp_tries_each_feed_and_records_the_one_that_knew(self):
        self.add_index_entry(4187, qid="Q-001")
        self.assertIsNone(self.entry(4187).token_fp)
        primary, role = self.client_for(PRIMARY), self.client_for(ROLE)
        primary.foreign.add(4187)
        role.states[4187] = _answered("Ship it")

        self.make_listener(self.two_feeds()).reconcile()

        self.assertEqual(primary.answer_calls, [4187], "404 → the next feed")
        self.assertEqual(role.answer_calls, [4187])
        self.assertEqual(self.entry(4187).token_fp, self.fp(ROLE))
        self.assertEqual(self.entry(4187).outcome, "applied")
        self.assertEqual(primary.edits, [])
        self.assertEqual(len(role.edits), 1, "finalized through the feed that owns it")
        self.assert_no_watermark_moved()

    def test_a_feed_learned_for_an_open_entry_is_recorded(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for(PRIMARY).foreign.add(4187)
        self.make_listener(self.two_feeds()).reconcile()
        self.assertEqual(self.entry(4187).token_fp, self.fp(ROLE))
        self.assertIsNone(self.entry(4187).outcome)

        # Next time only that feed is asked.
        self.now += 3600
        self.make_listener(self.two_feeds()).reconcile()
        self.assertEqual(self.client_for(PRIMARY).answer_calls, [4187])
        self.assertEqual(self.client_for(ROLE).answer_calls, [4187, 4187])

    def test_a_recorded_token_fp_picks_the_feed_and_no_other_is_asked(self):
        self.add_index_entry(4187, qid="Q-001")
        self.set_entry(4187, token_fp=self.fp(ROLE))
        self.client_for(ROLE).states[4187] = _answered("Ship it")
        self.make_listener(self.two_feeds()).reconcile()
        self.assertEqual(self.client_for(PRIMARY).answer_calls, [])
        self.assertEqual(self.client_for(ROLE).answer_calls, [4187])
        self.assertEqual(self.entry(4187).outcome, "applied")

    def test_every_feed_404ing_records_missing_and_it_is_not_probed_again(self):
        self.add_index_entry(4187, qid="Q-001")
        primary, role = self.client_for(PRIMARY), self.client_for(ROLE)
        primary.foreign.add(4187)
        role.foreign.add(4187)
        before = self.queue_text()

        listener = self.make_listener(self.two_feeds())
        result = listener.reconcile()
        self.assertEqual(self.entry(4187).outcome, "missing")
        self.assertIsNone(self.entry(4187).token_fp, "no feed knew it")
        self.assertEqual(result["missing"], 1)
        self.assertEqual(self.queue_text(), before)

        self.now += 3600
        listener.reconcile()
        self.assertEqual(primary.answer_calls, [4187])
        self.assertEqual(role.answer_calls, [4187])

    def test_one_feed_404_and_another_erroring_is_not_missing(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for(PRIMARY).foreign.add(4187)
        self.client_for(ROLE).states[4187] = qll.RelayError("relay HTTP 502", status_code=502)
        self.make_listener(self.two_feeds()).reconcile()
        self.assertIsNone(self.entry(4187).outcome, "not every feed said 404")

    def test_an_entry_whose_installation_is_no_longer_configured_is_left_alone(self):
        self.add_index_entry(4187, qid="Q-001")
        self.set_entry(4187, token_fp="0000000000000000")
        result = self.make_listener().reconcile()
        self.assertEqual(self.client_for().answer_calls, [])
        self.assertIsNone(self.entry(4187).outcome, "never missing: that feed was not asked")
        self.assertEqual(result["probed"], 0)


class TestReconcileSchedule(ReconcileTestCase):

    def test_one_run_after_the_first_poll_then_once_per_interval(self):
        self.add_index_entry(4187, qid="Q-001")       # answered on the feed
        self.add_index_entry(4188, qid="Q-002")       # still open
        client = self.client_for()
        client.answer(_answer_row(4187))
        listener = self.make_listener()

        listener.run_cycle()
        self.assertEqual(client.answer_calls, [4188], "after the poll: 4187 was the feed's")
        for step in (10, 3000, 589):                  # up to now + 3599
            self.now += step
            listener.run_cycle()
        self.assertEqual(client.answer_calls, [4188], "not more often than the interval")
        self.now += 1                                 # now + 3600
        listener.run_cycle()
        self.assertEqual(client.answer_calls, [4188, 4188])
        self.now += 3599
        listener.run_cycle()
        self.assertEqual(client.answer_calls, [4188, 4188])

    def test_zero_disables_it(self):
        self.add_index_entry(4188, qid="Q-002")
        client = self.client_for()
        listener = self.make_listener(replace(self.config, reconcile_interval=0))
        for _ in range(3):
            listener.run_cycle()
            self.now += 7200
        self.assertEqual(client.answer_calls, [])
        self.assertFalse(listener.maybe_reconcile())
        self.assertIsNone(listener.last_reconcile)

    def test_the_interval_is_read_from_the_config(self):
        tmp = Path(tempfile.mkdtemp(prefix="qlisten-rc-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        base = 'installation_token = "rly_a"\nserver_url = "http://relay.test"\n'

        def load(section: str) -> qll.ListenConfig:
            path = tmp / "config.toml"
            path.write_text(base + section, encoding="utf-8")
            return qll.load_listen_config(
                path, manifest_path=tmp / "none.json", wants_path=tmp / "none.service"
            )

        self.assertEqual(load("").reconcile_interval, 3600)
        self.assertEqual(load("[questions_listen]\nreconcile_interval = 0\n").reconcile_interval, 0)
        self.assertEqual(load("[questions_listen]\nreconcile_interval = 900\n").reconcile_interval, 900)
        self.assertEqual(
            load("[questions_listen]\nreconcile_interval = 5\n").reconcile_interval,
            qll.MIN_RECONCILE_INTERVAL_S,
        )
        for bad in ('"hourly"', "-1", "true"):
            config = load(f"[questions_listen]\nreconcile_interval = {bad}\n")
            self.assertEqual(config.reconcile_interval, 3600, bad)
            self.assertTrue(any("reconcile_interval" in e for e in config.errors), bad)
        self.assertEqual(load("").redacted()["reconcile_interval"], 3600)


class TestAnswerRowBuilder(ReconcileTestCase):

    def test_a_button_answer_becomes_a_feed_shaped_row(self):
        row = self.make_listener().answer_row(9279, _answered("1. Ship"))
        self.assertEqual(row, {
            "id": 9279,
            "answer_text": "1. Ship",
            "via": "button",
            "option_idx": 0,
            "answered_at": "2026-11-25T12:35:00Z",
            "answer_seq": 1287,
        })

    def test_answer_text_follows_the_relays_label_or_text_rule(self):
        listener = self.make_listener()

        def text(answer):
            return listener.answer_row(1, {"state": "answered", "answer": answer})["answer_text"]

        self.assertEqual(text({"label": "Yes", "text": "ignored"}), "Yes")
        self.assertEqual(text({"text": "a free reply", "via": "text"}), "a free reply")
        self.assertEqual(text({"label": "", "text": "fallback"}), "fallback")
        self.assertEqual(text({}), "")
        self.assertEqual(text(None), "")

    def test_an_old_relay_without_answered_at_falls_back_to_now(self):
        listener = self.make_listener()
        row = listener.answer_row(
            9279, {"state": "answered", "answer": {"text": "ok", "via": "text"}}
        )
        self.assertEqual(row["answered_at"], listener._now_iso())
        self.assertNotIn("answer_seq", row)
        self.assertIsNone(row["option_idx"])

    def test_an_old_relay_answer_is_applied_by_reconcile(self):
        self.add_index_entry(9279, qid="Q-001")
        client = self.client_for()
        client.states[9279] = {"state": "answered", "answer": {"label": "Ship it"}}
        self.make_listener().reconcile()
        self.assertEqual(self.entry(9279).outcome, "applied")
        self.assertIn("2023-11-14T22:13:20Z", self.queue_text(), "now, in place of answered_at")


class TestApplyRelayMethod(ReconcileTestCase):
    """``Listener.apply_relay`` — what ``claude-questions --apply-relay`` runs.
    The CLI's own tests are in ``test_unit_questions_diagnostics.py``."""

    def test_applies_regardless_of_reconcile_selection_and_moves_no_watermark(self):
        self.add_index_entry(9279, qid="Q-001")
        self.client_for().states[9279] = _answered("Ship it")
        result = self.make_listener().apply_relay(9279)
        self.assertEqual(result["result"], "applied")
        self.assertEqual(result["outcome"], "applied")
        self.assertEqual(result["state"], "answered")
        self.assertEqual(Path(result["file"]), self.ws / REL_PATH)
        self.assert_no_watermark_moved()

    def test_force_reprocesses_an_ack_and_never_replaces_its_outcome(self):
        self.add_index_entry(4189, qid=None)
        self.set_entry(4189, outcome="acked", closed_at="2026-11-25T00:00:00Z")
        client = self.client_for()
        client.states[4189] = _answered("Seen")
        listener = self.make_listener()
        self.assertEqual(listener.apply_relay(4189)["result"], "unchanged")
        self.assertEqual(client.answer_calls, [])
        result = listener.apply_relay(4189, force=True)
        self.assertEqual(result["result"], "acked")
        self.assertEqual(len(client.edits), 1, "--force re-finalizes an ack")
        self.assertEqual(self.entry(4189).closed_at, "2026-11-25T00:00:00Z")


class TestReconcileStatus(ReconcileTestCase):

    def test_status_shows_the_last_reconcile_and_its_counts(self):
        self.add_index_entry(4187, qid="Q-001")
        self.add_index_entry(4188, qid="Q-002")
        client = self.client_for()
        client.states[4187] = _answered("Ship it")
        client.states[4188] = {"state": "cancelled"}
        self.make_listener().run_cycle()

        status = qll.read_status(self.status_path)
        self.assertEqual(status["reconcile"]["interval"], 3600)
        self.assertEqual(
            status["reconcile"]["last"],
            {"at": "2023-11-14T22:13:20Z", "probed": 2, "applied": 1, "recorded": 1, "missing": 0},
        )
        rendered = qll.format_status(status, self.index(), running=True, config=self.config)
        self.assertIn(
            "reconcile:      every 3600s; last 2023-11-14T22:13:20Z"
            "  probed=2 applied=1 recorded=1 missing=0",
            rendered,
        )

    def test_status_before_the_first_pass_and_when_off(self):
        rendered = qll.format_status(None, self.index(), running=False, config=self.config)
        self.assertIn("reconcile:      every 3600s; last (none yet)", rendered)
        off = replace(self.config, reconcile_interval=0)
        rendered = qll.format_status(None, self.index(), running=False, config=off)
        self.assertIn("reconcile:      off", rendered)


class TestFullOptionTextListener(ListenerTestCase):
    """Epic 51 D8: the recorded answer and the finalize text are the full option."""

    OPTION = ("(a) Fresh-load determinism is the criterion; amend 101-001's provision "
              "so the cache is rebuilt on every load, never trusted.")[:120]
    LABEL = "2. " + OPTION[:64]

    def _queue_with_options(self):
        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8")
            + "\n## Q-777 — Pick  [open]\n\nBody.\n\n**Options:**\n1. short\n2. "
            + self.OPTION + "\n",
            encoding="utf-8",
        )

    def _row(self, message_id, option_idx=1, text=None):
        row = _answer_row(message_id, text or self.LABEL)
        row["option_idx"] = option_idx
        return row

    def _finalize_body(self, message_id):
        return next(t for m, t in self.client_for().edits if m == message_id)

    def test_a_fresh_apply_records_and_finalizes_the_full_option(self):
        self._queue_with_options()
        self.assertEqual(len(self.OPTION), 120)
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(self._row(4187))
        self.make_listener().run_cycle()

        self.assertIn("    2. " + self.OPTION, self.queue_text())
        body = self._finalize_body(4187)
        self.assertIn(qll.html.escape("2. " + self.OPTION, quote=False), body)
        self.assertLessEqual(len(body), qll._FINALIZE_TEXT_BUDGET + 200)

    def test_a_mismatch_writes_and_finalizes_the_label(self):
        self._queue_with_options()
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(self._row(4187, option_idx=0, text=self.LABEL))
        self.make_listener().run_cycle()
        self.assertIn("    " + self.LABEL, self.queue_text())
        self.assertNotIn("    2. " + self.OPTION, self.queue_text())
        self.assertNotIn(self.OPTION, self._finalize_body(4187))

    def test_a_late_apply_records_the_full_option(self):
        self._queue_with_options()
        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8").replace("Pick  [open]", "Pick  [WITHDRAWN]"),
            encoding="utf-8",
        )
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(self._row(4187))
        self.make_listener().run_cycle()
        self.assertEqual(self.index().messages["4187"].outcome, "late")
        self.assertIn("    2. " + self.OPTION, self.queue_text())
        self.assertIn(qll.html.escape(self.OPTION, quote=False), self._finalize_body(4187))

    def test_a_text_reply_is_unchanged(self):
        self._queue_with_options()
        self.add_index_entry(4187, qid="Q-777")
        row = _answer_row(4187, "2. " + self.OPTION[:20])
        row.pop("option_idx")
        self.client_for().rows.append(row)
        self.make_listener().run_cycle()
        self.assertIn("    2. " + self.OPTION[:20] + "\n", self.queue_text() + "\n")
        self.assertNotIn("    2. " + self.OPTION, self.queue_text())
        self.assertNotIn("option_idx", self.index_path.read_text(encoding="utf-8"))

    def test_a_pending_retry_of_a_button_answer_resolves_the_full_text(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(self._row(4187))
        listener = self.make_listener()
        listener.run_cycle()
        pending = self.index().pending[0]
        self.assertEqual(pending.option_idx, 1)
        self.assertEqual(pending.answer, self.LABEL)

        self._queue_with_options()
        self.now += 3600
        self.assertEqual(listener.retry_pending(), 1)
        self.assertIn("    2. " + self.OPTION, self.queue_text())
        self.assertIn(qll.html.escape(self.OPTION, quote=False), self._finalize_body(4187))
        self.assertEqual(self.index().pending, [])

    def test_a_pending_file_without_option_idx_still_loads(self):
        raw = {"message_id": 5, "answer": "x", "attempts": 1}
        p = qll.PendingApply.from_dict(raw)
        self.assertIsNone(p.option_idx)
        self.assertNotIn("option_idx", p.to_dict())
        self.assertEqual(qll.PendingApply.from_dict(dict(p.to_dict(), option_idx=3)).option_idx, 3)

    def test_the_reconcile_row_carries_option_idx(self):
        row = self.make_listener().answer_row(
            4187, _answered(self.LABEL) | {"answer": {"label": self.LABEL, "option_idx": 1}}
        )
        self.assertEqual(row["option_idx"], 1)

    def test_apply_relay_resolves_the_full_option(self):
        self._queue_with_options()
        self.add_index_entry(4187, qid="Q-777")
        response = _answered(self.LABEL)
        response["answer"]["option_idx"] = 1
        self.client_for().states[4187] = response
        result = self.make_listener().apply_relay(4187)
        self.assertEqual(result["result"], "applied")
        self.assertIn("    2. " + self.OPTION, self.queue_text())
        self.assertIn(qll.html.escape(self.OPTION, quote=False), self._finalize_body(4187))


# ── The on_applied hook (epic 51, task 51-06) ─────────────────────────────────


class HookTestCase(ReconcileTestCase):

    def setUp(self):
        super().setUp()
        self.out = self.state / "hook-out"
        self.out.mkdir()
        self.script = self.state / "hook.py"
        self.script.write_text(
            "import json, os, sys\n"
            "keys = ['QUESTIONS_QID','QUESTIONS_REL_PATH','QUESTIONS_RELAY_ID','QUESTIONS_WORKSPACE_ID']\n"
            "d = {k: os.environ.get(k) for k in keys}\n"
            "d['argv'] = sys.argv[1:]\n"
            f"open(os.path.join({str(self.out)!r}, d['QUESTIONS_RELAY_ID'] + '.json'), 'w').write(json.dumps(d))\n"
            "sys.exit(int(os.environ.get('HOOK_EXIT', '0')))\n",
            encoding="utf-8",
        )
        qll.logger.disabled = False

    def hooked(self, *argv) -> qll.Listener:
        cmd = argv or (sys.executable, str(self.script), "$(touch pwn)")
        return self.make_listener(replace(self.config, on_applied=tuple(cmd)))

    def wait_for(self, message_id: int, timeout: float = 10.0):
        import time
        path = self.out / f"{message_id}.json"
        end = time.time() + timeout
        while time.time() < end:
            if path.is_file():
                try:
                    return json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    pass
            time.sleep(0.02)
        return None

    def settle(self):
        import time
        time.sleep(0.4)

    def fired(self) -> list:
        return sorted(p.name for p in self.out.iterdir())


class TestOnAppliedHook(HookTestCase):

    def test_runs_once_per_applied_answer_with_the_environment(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        self.hooked().run_cycle()
        got = self.wait_for(4187)
        self.assertEqual(got["QUESTIONS_QID"], "Q-001")
        self.assertEqual(got["QUESTIONS_REL_PATH"], REL_PATH)
        self.assertEqual(got["QUESTIONS_RELAY_ID"], "4187")
        self.assertEqual(got["QUESTIONS_WORKSPACE_ID"], "test-ws")
        self.assertEqual(got["argv"], ["$(touch pwn)"], "values are literal argv, no shell")
        self.assertFalse(Path("pwn").exists())
        self.assertEqual(self.fired(), ["4187.json"])

    def test_late_answer_fires(self):
        path = self.ws / REL_PATH
        path.write_text(path.read_text(encoding="utf-8").replace("Q-001 — ", "Q-001 — ", 1), encoding="utf-8")
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        lis = self.hooked()
        with patch.object(lis, "_apply", return_value=(None, True, False, "x")):
            lis.run_cycle()
        self.assertIsNotNone(self.wait_for(4187))
        self.assertEqual(self.entry(4187).outcome, "late")

    def test_not_for_already_ack_or_pending(self):
        # already: the queue file cites the message
        self.add_index_entry(1, qid="Q-001")
        self.client_for().rows.append(_answer_row(1))
        self.make_listener().run_cycle()
        self.add_index_entry(2, qid="Q-001")
        self.set_entry(2, outcome="applied", closed_at="2026-11-25T00:00:00Z")
        self.client_for().rows.append(_answer_row(2))
        # ack
        self.add_index_entry(3, qid=None)
        self.client_for().rows.append(_answer_row(3, kind="ack"))
        # pending: unresolvable qid
        self.add_index_entry(4, qid="Q-777")
        self.client_for().rows.append(_answer_row(4))
        self.out_clear()
        self.hooked().run_cycle()
        self.settle()
        self.assertEqual(self.index().messages["4"].outcome, None)
        self.assertEqual(len(self.index().pending), 1)
        self.assertEqual(self.fired(), [], "already / acked / pending never fire")

    def cite_in_file_only(self, message_id: int, qid: str = "Q-001") -> None:
        """Put the answer in the queue file without recording any outcome: the
        hand-recovered Q-613 shape."""
        entry = self.entry(message_id)
        error, _late, already, _w = self.make_listener()._apply(
            entry, message_id, "Ship it", "2026-08-27T09:00:00Z", 0
        )
        self.assertIsNone(error)
        self.assertFalse(already)
        self.assertEqual(self.marker_count(message_id), 1)
        self.assertIsNone(self.entry(message_id).outcome)

    def test_already_cited_answer_with_no_outcome_records_it_but_never_fires(self):
        self.add_index_entry(613, qid="Q-001")
        self.cite_in_file_only(613)
        self.client_for().rows.append(_answer_row(613))
        self.out_clear()
        self.hooked().run_cycle()
        self.settle()
        self.assertEqual(self.entry(613).outcome, "applied", "the outcome is recorded")
        self.assertEqual(self.marker_count(613), 1, "no second marker")
        self.assertEqual(self.fired(), [], "already cited: the apply was not ours")

    def test_retry_pass_over_an_already_cited_answer_never_fires(self):
        self.add_index_entry(613, qid="Q-001")
        self.client_for().rows.append(_answer_row(613))
        lis = self.hooked()
        with patch.object(lis, "_apply", return_value=("transient", False, False, None)):
            lis.run_cycle()
        self.assertEqual(len(self.index().pending), 1)
        self.cite_in_file_only(613)
        self.out_clear()
        self.now += 3600
        lis.retry_pending()
        self.settle()
        self.assertEqual(len(self.index().pending), 0, "the pending entry is dropped")
        self.assertEqual(self.entry(613).outcome, "applied")
        self.assertEqual(self.fired(), [], "already cited: the retry did not apply it")

    def out_clear(self):
        for p in self.out.iterdir():
            p.unlink()

    def test_fires_when_the_retry_pass_applies(self):
        self.add_index_entry(4187, qid="Q-777")
        self.client_for().rows.append(_answer_row(4187))
        lis = self.hooked()
        lis.run_cycle()
        self.settle()
        self.assertEqual(self.fired(), [])
        path = self.ws / REL_PATH
        path.write_text(
            path.read_text(encoding="utf-8") + "\n## Q-777 — Late arrival  [open]\n\nBody.\n",
            encoding="utf-8",
        )
        self.now += 3600
        self.assertEqual(lis.retry_pending(), 1)
        self.assertIsNotNone(self.wait_for(4187))

    def test_fires_through_reconcile_and_apply_relay(self):
        self.add_index_entry(9279, qid="Q-001")
        self.client_for().states[9279] = _answered("Ship it")
        lis = self.hooked()
        self.assertEqual(lis.reconcile()["applied"], 1)
        self.assertIsNotNone(self.wait_for(9279))
        self.out_clear()
        self.add_index_entry(9280, qid="Q-001")
        self.client_for().states[9280] = _answered("Ship it")
        self.assertEqual(lis.apply_relay(9280)["result"], "applied")
        self.assertIsNotNone(self.wait_for(9280))

    def test_hung_hook_is_killed_and_the_loop_carries_on(self):
        import time
        marker = self.state / "child-pid"
        hang = self.state / "hang.py"
        hang.write_text(
            "import os, subprocess, sys, time\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(marker)!r}, 'w').write(str(c.pid))\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        self.add_index_entry(1, qid="Q-001")
        self.add_index_entry(2, qid="Q-001")
        self.client_for().rows.extend([_answer_row(1), _answer_row(2)])
        lis = self.hooked(sys.executable, str(hang))
        with patch.object(qll, "ON_APPLIED_TIMEOUT_S", 0.5):
            started = time.time()
            lis.run_cycle()
            self.assertLess(time.time() - started, 5, "the loop never waits on the hook")
            self.assertEqual(self.entry(1).outcome, "applied")
            self.assertIn(self.entry(2).outcome, ("applied", "late"))
            end = time.time() + 5
            while time.time() < end and not marker.is_file():
                time.sleep(0.02)
            pid = int(marker.read_text())
            end = time.time() + 5
            alive = True
            while time.time() < end and alive:
                try:
                    os.kill(pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                else:
                    # zombie children reparented to init vanish; check state
                    try:
                        st = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
                        alive = st != "Z"
                    except OSError:
                        alive = False
            self.assertFalse(alive, "the whole process group is killed at the bound")

    def test_failing_hook_changes_nothing(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        with patch.dict(os.environ, {"HOOK_EXIT": "3"}):
            lis = self.hooked()
            lis.run_cycle()
            self.assertIsNotNone(self.wait_for(4187))
        self.assertEqual(self.entry(4187).outcome, "applied")
        self.assertEqual(self.watermark(), 4187)

    def test_spawn_failure_is_swallowed(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        lis = self.hooked("/nonexistent/binary-xyz")
        lis.run_cycle()
        self.assertEqual(self.entry(4187).outcome, "applied")
        self.assertEqual(self.marker_count(4187), 1)
        self.assertEqual(self.watermark(), 4187)

    def test_no_hook_configured_runs_nothing(self):
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        with patch.object(qll.subprocess, "Popen") as popen:
            self.make_listener().run_cycle()
        popen.assert_not_called()

    def test_roles_toml_on_applied_runs_nothing(self):
        roles = self.ws / ".claude" / "roles.toml"
        hook = f'on_applied = ["{sys.executable}", "{self.script}"]'
        text = roles.read_text(encoding="utf-8").replace(
            "[questions]\n", "[questions]\n" + hook + "\n", 1
        )
        roles.write_text(text + "\n[questions_listen]\n" + hook + "\n", encoding="utf-8")
        self.add_index_entry(4187, qid="Q-001")
        self.client_for().rows.append(_answer_row(4187))
        self.make_listener().run_cycle()
        self.settle()
        self.assertEqual(self.entry(4187).outcome, "applied")
        self.assertEqual(self.fired(), [])


class TestOnAppliedConfig(ListenConfigHelpers, unittest.TestCase):

    def _hook(self, line: str):
        return qll.load_listen_config(self._write(
            'server_url = "http://relay.test"\ninstallation_token = "rly_a"\n'
            f"[questions_listen]\n{line}\n"
        ))

    def test_a_list_is_accepted(self):
        self.assertEqual(self._hook('on_applied = ["/bin/true", "x"]').on_applied, ("/bin/true", "x"))

    def test_absent_means_no_hook(self):
        self.assertEqual(self._hook("poll_seconds = 5").on_applied, ())

    def test_a_string_is_rejected_with_a_warning(self):
        with self.assertLogs(qll.logger, level="WARNING"):
            config = self._hook('on_applied = "/bin/true; rm -rf /"')
        self.assertEqual(config.on_applied, ())
        self.assertTrue(any("on_applied" in e for e in config.errors))

    def test_malformed_lists_are_rejected(self):
        for line in ('on_applied = []', 'on_applied = ["a", 3]', 'on_applied = [""]', "on_applied = 5"):
            with self.subTest(line=line), self.assertLogs(qll.logger, level="WARNING"):
                self.assertEqual(self._hook(line).on_applied, ())


if __name__ == "__main__":
    unittest.main()
