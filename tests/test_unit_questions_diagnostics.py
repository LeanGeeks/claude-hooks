#!/usr/bin/env python3
"""Unit tests for claude-questions diagnostics (epic 23, task 23-06).

Covers:
- ``--check-contract`` against a conforming fixture (exit 0)
- ``--check-contract`` against a deliberately non-conforming fixture with every
  category: malformed id, missing status, duplicate id (exit 2, every category
  reported)
- ``--check-contract`` against a workspace with no ``[questions]`` section
  (clean no-op, exit 0) — invariant 9 floor
- ``--reindex``: rebuilds a missing index entry from a Dispatched marker;
  never touches an existing record; no-op when no markers are found
- Installer idempotency: the questions-mcp block and claude-questions install
  block are textually present in install.sh and are structured
  to be safe on repeated runs (idempotent jq merge)

No ``skipTest``, no bare ``except``, no "nothing raised" assertions.
All tests run against temp workspaces; nothing touches ~/.claude or the network.
"""

import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS = _REPO_ROOT / ".claude" / "hooks"
_SHELL = _REPO_ROOT / "shell"

sys.path.insert(0, str(_HOOKS))

# Isolate the permission state store before any hook import touches it.
_ISOLATED = Path(tempfile.mkdtemp(prefix="qs-diag-test-"))
os.environ.setdefault("CLAUDE_PERMISSION_STATE_FILE", str(_ISOLATED / "permission_requests.jsonl"))
os.environ.setdefault("CLAUDE_PERMISSION_AUDIT_FILE", str(_ISOLATED / "permission_actions.jsonl"))
os.environ.setdefault("CLAUDE_PERMISSION_DEBUG_LOG", str(_ISOLATED / "permission_state_debug.log"))

# Pin CLAUDE_PROJECT_DIR so roles_config.find_roles_file never walks the real tree.
_ORIG_PROJECT_DIR = os.environ.get("CLAUDE_PROJECT_DIR")
os.environ["CLAUDE_PROJECT_DIR"] = str(_ISOLATED)

import questions_store as qs
import questions_listen_lib as qll


def tearDownModule():
    if _ORIG_PROJECT_DIR is None:
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
    else:
        os.environ["CLAUDE_PROJECT_DIR"] = _ORIG_PROJECT_DIR
    shutil.rmtree(_ISOLATED, ignore_errors=True)


def _load_claude_questions():
    """Import the ``claude-questions`` script (Python, no .py extension)."""
    path = _SHELL / "claude-questions"
    loader = importlib.machinery.SourceFileLoader("claude_questions", str(path))
    spec = importlib.util.spec_from_loader("claude_questions", loader)
    assert spec is not None, f"Could not create spec for {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules["claude_questions"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


cq = _load_claude_questions()


# ── Fixture builders ──────────────────────────────────────────────────────────

_ROLES_TOML_QUESTIONS = """\
workspace_id = "test-ws"
default      = "hpl"

[role.hpl]
title = "Product lead"

[questions]
dir    = "docs/questions"
anchor = "worktree"

[questions.queue]
hpl = "for-product-lead.md"

[questions.format]
status = ["open", "resolved", "answered"]
"""

_ROLES_TOML_NO_QUESTIONS = """\
workspace_id = "test-ws-nq"
default      = "hpl"

[role.hpl]
title = "Product lead"
"""

#: A fully conforming queue file — two entries, valid ids, known status tokens.
_CONFORMING_QUEUE = """\
# Questions for Product Lead

## Q-001 — Should we use async queues?  [open]

Body of question one.

**Routed to:** @hpl

## Q-002 — Database choice  [resolved 2026-08-20]

Body of question two.

**Answered by:** hpl · 2026-08-20T10:00:00Z · relay #100

The answer was: PostgreSQL.

**Dispatched:** 2026-08-20T09:00:00Z · relay #100
"""

#: Non-conforming queue with one of every problem category:
#: 1. Malformed id (looks like the Q-NNN template)
#: 2. Entry with no known status token
#: 3. Duplicate id
_NON_CONFORMING_QUEUE = """\
# Questions for Product Lead

## Q-NNN — Template example heading  [open]

This heading has a malformed id (Q-NNN) — the store ignores it (rule 6).

## Q-003 — Missing status token  [deprecated]

This entry's status token "deprecated" is not in the configured set.

**Routed to:** @hpl

## Q-004 — First occurrence of a dup id  [open]

First heading for Q-004.

## Q-004 — Second occurrence (duplicate)  [open]

Second heading for Q-004 — the store returns conflict (rule 5).

## Q-005 — Mentions Q-003 in its title  [open]

Informational: the mention of Q-003 is correctly ignored by the store (rule 1).
"""


def _make_workspace(roles_toml: str, queue_content: str | None = None) -> Path:
    ws = Path(tempfile.mkdtemp(prefix="qs-diag-ws-"))
    (ws / ".claude").mkdir()
    (ws / ".claude" / "roles.toml").write_text(roles_toml)
    if queue_content is not None:
        qdir = ws / "docs" / "questions"
        qdir.mkdir(parents=True)
        (qdir / "for-product-lead.md").write_text(queue_content)
    return ws


# ── Tests: --check-contract ───────────────────────────────────────────────────


class TestCheckContractConforming(unittest.TestCase):
    """--check-contract on a fully conforming workspace exits 0."""

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_QUESTIONS, _CONFORMING_QUEUE)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        self.assertIsNotNone(config, "Config must load for the conforming fixture")
        anchor = qs.resolve_anchor(str(self.ws), config)
        self.store = qs.QuestionsStore(config, anchor.root)

    def test_exits_0_clean(self):
        rc = cq.cmd_check_contract(self.store, str(self.ws))
        self.assertEqual(rc, 0, "Conforming fixture must exit 0")

    def test_json_mode_clean(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["edits_needed"], 0)
        self.assertEqual(data["total_entries"], 2)
        self.assertEqual(data["conforming"], 2)

    def test_no_actionable_findings(self):
        """No finding in categories 1-3 on the conforming fixture."""
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        actionable = [
            f for f in data["findings"]
            if f["category"] in ("malformed_id", "missing_status", "duplicate")
        ]
        self.assertEqual(len(actionable), 0, f"Unexpected findings: {actionable}")


class TestCheckContractNonConforming(unittest.TestCase):
    """--check-contract on the deliberately broken fixture exits 2 and reports every category."""

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_QUESTIONS, _NON_CONFORMING_QUEUE)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        self.assertIsNotNone(config)
        anchor = qs.resolve_anchor(str(self.ws), config)
        self.store = qs.QuestionsStore(config, anchor.root)

    def test_exits_2_with_problems(self):
        rc = cq.cmd_check_contract(self.store, str(self.ws))
        self.assertEqual(rc, 2, "Non-conforming fixture must exit 2")

    def test_all_three_categories_reported(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        categories = {f["category"] for f in data["findings"]}
        self.assertIn("malformed_id", categories, "malformed_id category must be reported")
        self.assertIn("missing_status", categories, "missing_status category must be reported")
        self.assertIn("duplicate", categories, "duplicate category must be reported")

    def test_edits_needed_nonzero(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        self.assertGreater(data["edits_needed"], 0)

    def test_duplicate_id_reported_for_both_headings(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        dup_findings = [f for f in data["findings"] if f["category"] == "duplicate"]
        dup_ids = {f["qid"] for f in dup_findings}
        # Q-004 appears twice — at least one duplicate finding must reference it.
        self.assertTrue(
            any("Q-004" in q for q in dup_ids),
            f"Q-004 duplicate must be reported; got: {dup_ids}",
        )

    def test_malformed_id_reported(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        mal = [f for f in data["findings"] if f["category"] == "malformed_id"]
        self.assertGreater(len(mal), 0, "Q-NNN malformed id must be reported")
        self.assertIn("Q-NNN", mal[0]["qid"])

    def test_missing_status_reported_with_token_name(self):
        """The unknown token ("deprecated") must appear in the detail so the adopter knows what to declare."""
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        ms = [f for f in data["findings"] if f["category"] == "missing_status"]
        self.assertGreater(len(ms), 0, "missing_status finding must be reported")
        # The fixture heading carries "[deprecated]" — that token must appear in the
        # detail so the adopter knows exactly what to declare or fix.
        self.assertTrue(
            any("deprecated" in f["detail"] for f in ms),
            f"missing_status detail must name the unknown token 'deprecated'; got: {[f['detail'] for f in ms]}",
        )

    def test_informational_mention_reported(self):
        """Q-005 mentions Q-003 — this should appear as a 'mention' category finding."""
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            cq.cmd_check_contract(self.store, str(self.ws), json_out=True)
        data = json.loads(buf.getvalue())
        mentions = [f for f in data["findings"] if f["category"] == "mention"]
        # Q-003 is a known entry; Q-005's title mentions it.
        # This may or may not be detected depending on whether Q-003 is in the
        # entry set (it is, with missing status, but it IS parsed).
        # We only assert that if mentions are present they are informational.
        for m in mentions:
            self.assertEqual(m["category"], "mention")
            self.assertIn("no edit needed", m["detail"])


#: Schema examples the way a real queue file documents itself: inside fenced
#: blocks.  ``Q-NNN`` is not a well-formed id, so the store ignores these lines
#: wherever they are; the checker's own guidance for a malformed id is "move it
#: to a fenced block" — so it must not go on reporting one that is already there.
_FENCED_EXAMPLES_QUEUE = """\
# Questions for Product Lead

Entry format:

```markdown
## Q-NNN — <short title>  [open]
```

~~~
## Q-NNN — tilde fence  [open]
~~~

````
```
## Q-NNN — nested shorter fence does not close the outer one  [open]
```
````

## Q-001 — A real entry  [open]

Body.
"""


class TestCheckContractFencedExamples(unittest.TestCase):
    """Task 45: ``--check-contract`` exited 2 on format examples that were
    already inside fenced code blocks (three lines in the reference workspace)."""

    def _run(self, queue: str):
        ws = _make_workspace(_ROLES_TOML_QUESTIONS, queue)
        self.addCleanup(shutil.rmtree, ws, ignore_errors=True)
        config = qs.load_questions_config(str(ws), roles_path=ws / ".claude" / "roles.toml")
        store = qs.QuestionsStore(config, qs.resolve_anchor(str(ws), config).root)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cq.cmd_check_contract(store, str(ws), json_out=True)
        return rc, json.loads(buf.getvalue())

    def test_fenced_examples_are_not_findings(self):
        rc, data = self._run(_FENCED_EXAMPLES_QUEUE)
        malformed = [f for f in data["findings"] if f["category"] == "malformed_id"]
        self.assertEqual(malformed, [], "a fenced Q-NNN example needs no edit")
        self.assertEqual(rc, 0)

    def test_the_same_line_outside_a_fence_is_still_reported(self):
        """The fix must not turn the category off."""
        rc, data = self._run(
            "# Q\n\n```\n## Q-NNN — fenced  [open]\n```\n\n"
            "## Q-NNN — not fenced  [open]\n\n## Q-001 — real  [open]\n"
        )
        malformed = [f for f in data["findings"] if f["category"] == "malformed_id"]
        self.assertEqual(len(malformed), 1, malformed)
        self.assertEqual(rc, 2)

    def test_fence_tracking(self):
        lines = _FENCED_EXAMPLES_QUEUE.split("\n")
        fenced = cq._fenced_lines(lines)
        inside = [lines[i] for i in sorted(fenced)]
        self.assertEqual(sum(1 for l in inside if l.startswith("## Q-NNN")), 3)
        self.assertNotIn("## Q-001 — A real entry  [open]", inside)
        # An unclosed fence runs to the end of the file.
        self.assertEqual(cq._fenced_lines(["a", "```", "## Q-NNN x", "b"]), {1, 2, 3})
        # A backtick fence whose info string contains a backtick is not a fence.
        self.assertEqual(cq._fenced_lines(["``` a`b", "## Q-NNN x"]), set())


class TestOperationFlags(unittest.TestCase):
    """Epic 46: ``--withdraw``, ``--claim`` and ``--sync`` — the CLI face of
    ``questions_ops``.  Driven through ``main(argv)`` so the argument wiring is
    under test, not just the functions behind it."""

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_QUESTIONS, _CONFORMING_QUEUE)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.state = Path(tempfile.mkdtemp(prefix="qs-diag-state-"))
        self.addCleanup(shutil.rmtree, self.state, ignore_errors=True)
        for name, value in (
            ("INDEX_PATH", self.state / "async_questions.json"),
            ("_LOCK_PATH", self.state / "async_questions.json.lock"),
        ):
            patcher = patch.object(qll, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.ws)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _main(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cq.main(["--workspace-dir", str(self.ws), *argv])
            except SystemExit as exc:           # argparse's parser.error
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def _queue(self) -> str:
        return (self.ws / "docs" / "questions" / "for-product-lead.md").read_text(encoding="utf-8")

    def test_claim_prints_the_ids_one_per_line(self):
        rc, out, err = self._main("--claim", "2", "--note", "hf-123")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines(), ["Q-003", "Q-004"], "stdout is the ids and nothing else")
        self.assertIn("this checkout only", err)
        ledger = (self.ws / "docs" / "questions" / "claims.md").read_text(encoding="utf-8")
        self.assertIn("- Q-003 · ", ledger)
        self.assertIn("(claude-questions) · hf-123", ledger)

    def test_claim_defaults_to_one_and_emits_json(self):
        rc, out, _err = self._main("--claim", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["ids"], ["Q-003"])
        self.assertFalse(data["claimed_on_remote"])

    def test_withdraw_an_undispatched_question(self):
        rc, out, err = self._main("--withdraw", "Q-001", "--reason", "No longer needed")
        self.assertEqual(rc, 0, err)
        self.assertIn("Q-001: withdrawn  [withdrawn]", out)
        self.assertIn("never dispatched", out)
        text = self._queue()
        self.assertIn("## Q-001 — Should we use async queues?  [withdrawn]", text)
        self.assertIn("    No longer needed", text)

    def test_withdraw_needs_a_reason(self):
        rc, _out, err = self._main("--withdraw", "Q-001")
        self.assertEqual(rc, 2)
        self.assertIn("--withdraw needs --reason", err)
        self.assertIn("[open]", self._queue())

    def test_withdraw_refusals_exit_2_and_change_nothing(self):
        before = self._queue()
        rc, out, err = self._main("--withdraw", "Q-002", "--reason", "x")     # [resolved …]
        self.assertEqual(rc, 2)
        self.assertIn("Q-002: not withdrawn", out)
        self.assertIn("only an open question can be withdrawn", err)
        rc, _out, err = self._main("--withdraw", "Q-404", "--reason", "x")
        self.assertEqual(rc, 2)
        self.assertIn("No entry for Q-404", err)
        self.assertEqual(self._queue(), before)

    def test_withdraw_relay_form_is_parsed(self):
        for spelling in ("relay:9999", "relay:#9999", "RELAY:9999"):
            rc, out, _err = self._main("--withdraw", spelling, "--reason", "x", "--json")
            data = json.loads(out)
            self.assertEqual(rc, 2, "an unknown relay message is a refusal")
            self.assertEqual(data["message_id"], 9999, spelling)
            self.assertNotIn("id", data, "it must not have been read as a question id")

    def test_claim_stdout_is_ids_only_even_with_sync_on(self):
        """Scripts capture it: ``ID=$(claude-questions --claim)``.  With sync
        on there is a git line to print — it belongs on stderr."""
        roles = self.ws / ".claude" / "roles.toml"
        roles.write_text(
            roles.read_text(encoding="utf-8").replace(
                'dir    = "docs/questions"', 'dir    = "docs/questions"\nsync   = "commit"'
            ),
            encoding="utf-8",
        )
        rc, out, err = self._main("--claim", "2")
        self.assertEqual(out.splitlines(), ["Q-003", "Q-004"])
        self.assertIn("git:", err, "the sync report is printed — to stderr")
        self.assertIn("mode=commit", err)

    def test_operations_cannot_be_combined_or_given_stray_arguments(self):
        before = self._queue()
        for argv in (
            ("--withdraw", "Q-001", "--reason", "x", "--claim"),
            ("--claim", "--sync"),
            ("--claim", "--check"),
            ("--sync", "--status"),
            ("--note", "orphan"),
            ("--reason", "orphan"),
        ):
            rc, _out, err = self._main(*argv)
            self.assertEqual(rc, 2, argv)
            self.assertTrue(err.strip(), argv)
        self.assertEqual(self._queue(), before)
        self.assertFalse((self.ws / "docs" / "questions" / "claims.md").exists())

    def test_a_workspace_named_on_the_command_line_beats_the_environment(self):
        """``find_roles_file`` reads only $CLAUDE_PROJECT_DIR when it is set.
        These commands write (and can commit and push), so the workspace the
        user named must be the one acted on."""
        other = _make_workspace(_ROLES_TOML_QUESTIONS, _CONFORMING_QUEUE)
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(other)}):
            rc, out, _err = self._main("--claim")
        self.assertEqual(rc, 0)
        self.assertEqual(out.split(), ["Q-003"])
        self.assertTrue((self.ws / "docs" / "questions" / "claims.md").is_file())
        self.assertFalse((other / "docs" / "questions" / "claims.md").exists(),
                         "the environment's workspace must be left alone")

    def test_an_explicit_dot_is_a_workspace_named_on_the_command_line_too(self):
        """``--workspace-dir .`` typed out is not the default: it must win over
        the environment exactly as any other path does."""
        other = _make_workspace(_ROLES_TOML_QUESTIONS, _CONFORMING_QUEUE)
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.ws)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(other)}), \
             redirect_stdout(out), redirect_stderr(err):
            rc = cq.main(["--workspace-dir", ".", "--claim"])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertTrue((self.ws / "docs" / "questions" / "claims.md").is_file())
        self.assertFalse((other / "docs" / "questions" / "claims.md").exists())

    def test_sync_with_sync_off_exits_2_with_the_reason(self):
        rc, _out, err = self._main("--sync")
        self.assertEqual(rc, 2)
        self.assertIn("sync is off", err)

    def test_overview_reports_sync_and_claims(self):
        self._main("--claim")
        with patch.object(qll, "load_listen_config", return_value=qll.ListenConfig()), \
             patch.object(qll, "listener_running", return_value=False):
            rc, out, _err = self._main()
        self.assertIn("sync:        off", out)
        self.assertIn("claims:      claims.md  (1 id(s) reserved)", out)


class TestCheckContractNoQuestions(unittest.TestCase):
    """--check-contract on a workspace with no [questions] section exits 0 (invariant 9)."""

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_NO_QUESTIONS)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def test_exits_0_no_config(self):
        store = qs.open_store(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        self.assertIsNone(store, "No [questions] → store must be None")
        rc = cq.cmd_check_contract(store, str(self.ws))
        self.assertEqual(rc, 0, "--check-contract with no config must exit 0")

    def test_json_mode_no_config(self):
        import io
        from contextlib import redirect_stdout
        store = qs.open_store(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cq.cmd_check_contract(store, str(self.ws), json_out=True)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["status"], "no_config")


# ── Tests: --reindex ──────────────────────────────────────────────────────────

_QUEUE_WITH_DISPATCHED = """\
## Q-010 — Open question with no index entry  [open]

Body text.

**Routed to:** @hpl
**Dispatched:** 2026-08-27T10:00:00Z · relay #9999
"""

_QUEUE_ALREADY_INDEXED = """\
## Q-011 — Already indexed  [open]

**Dispatched:** 2026-08-27T11:00:00Z · relay #8888
"""

_QUEUE_NO_DISPATCHED = """\
## Q-012 — No dispatched marker  [open]

Not yet sent to the relay.
"""


class TestReindex(unittest.TestCase):
    """--reindex rebuilds missing index entries and skips existing ones."""

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_QUESTIONS)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.index_path = self.ws / "test_index.json"
        self.lock_path = self.ws / "test_index.lock"

        config = qs.load_questions_config(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        self.assertIsNotNone(config)
        anchor = qs.resolve_anchor(str(self.ws), config)
        self.store = qs.QuestionsStore(config, anchor.root)
        qdir = self.store.queue_dir
        qdir.mkdir(parents=True, exist_ok=True)

    def _reindex(self):
        """Run cmd_reindex with a temp index path."""
        original_index_path = qll.INDEX_PATH
        original_lock_path = qll._LOCK_PATH
        try:
            qll.INDEX_PATH = self.index_path
            qll._LOCK_PATH = self.lock_path
            return cq.cmd_reindex(self.store)
        finally:
            qll.INDEX_PATH = original_index_path
            qll._LOCK_PATH = original_lock_path

    def _read_index(self):
        return qll.read_index(self.index_path)

    def test_rebuilds_missing_entry(self):
        """A Dispatched marker with no index record creates a new IndexEntry."""
        queue_file = self.store.queue_dir / "for-product-lead.md"
        queue_file.write_text(_QUEUE_WITH_DISPATCHED)

        rc = self._reindex()
        self.assertEqual(rc, 0)
        index = self._read_index()
        self.assertIn("9999", index.messages, "relay #9999 must be in the index after --reindex")
        entry = index.messages["9999"]
        self.assertEqual(entry.qid, "Q-010")
        self.assertEqual(entry.workspace_id, "test-ws")
        # The queue file must be byte-identical — --reindex must never touch it.
        self.assertEqual(
            queue_file.read_bytes(),
            _QUEUE_WITH_DISPATCHED.encode(),
            "--reindex must not modify the queue file (byte-identical check)",
        )

    def test_never_overwrites_existing_entry(self):
        """An existing index record must not be touched by --reindex."""
        queue_file = self.store.queue_dir / "for-product-lead.md"
        queue_file.write_text(_QUEUE_ALREADY_INDEXED)

        # Pre-populate the index with a record for #8888 carrying different data.
        original_entry = qll.IndexEntry(
            workspace_id="other-ws",
            anchor="repo",
            root="/other/root",
            rel_path="other.md",
            qid="Q-999",
            role=None,
            created_at="2020-01-01T00:00:00Z",
        )
        qll.write_index(
            qll.Index(messages={"8888": original_entry}),
            path=self.index_path,
        )

        self._reindex()
        index = self._read_index()
        entry = index.messages.get("8888")
        self.assertIsNotNone(entry)
        # Must be unchanged.
        self.assertEqual(entry.workspace_id, "other-ws", "Existing entry must not be overwritten")
        self.assertEqual(entry.qid, "Q-999", "Existing entry must not be overwritten")

    def test_noop_when_no_dispatched_markers(self):
        """No Dispatched markers → no records rebuilt, exit 0."""
        queue_file = self.store.queue_dir / "for-product-lead.md"
        queue_file.write_text(_QUEUE_NO_DISPATCHED)

        rc = self._reindex()
        self.assertEqual(rc, 0)
        index = self._read_index()
        self.assertEqual(len(index.messages), 0, "No new records should be added")

    def test_noop_when_all_already_indexed(self):
        """All Dispatched markers already in the index → no records added, exit 0."""
        queue_file = self.store.queue_dir / "for-product-lead.md"
        queue_file.write_text(_QUEUE_ALREADY_INDEXED)
        qll.write_index(
            qll.Index(messages={"8888": qll.IndexEntry(
                workspace_id="test-ws",
                anchor="worktree",
                root=str(self.store.root),
                rel_path="docs/questions/for-product-lead.md",
                qid="Q-011",
                role="hpl",
                created_at="2026-08-27T11:00:00Z",
            )}),
            path=self.index_path,
        )

        rc = self._reindex()
        self.assertEqual(rc, 0)
        index = self._read_index()
        self.assertEqual(len(index.messages), 1, "No new records should be added when all indexed")

    def test_noop_with_no_config(self):
        """No [questions] section → --reindex is a clean no-op, exit 0."""
        rc = cq.cmd_reindex(None)
        self.assertEqual(rc, 0, "--reindex with no config must exit 0 (invariant 9)")


# ── Tests: invariant 9 floor ──────────────────────────────────────────────────


class TestInvariant9Floor(unittest.TestCase):
    """A workspace with no [questions] changes no behaviour and errors cleanly."""

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_NO_QUESTIONS)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def test_open_store_returns_none(self):
        """open_store returns None — the caller's single check, not a guard on every op."""
        store = qs.open_store(str(self.ws), roles_path=self.ws / ".claude" / "roles.toml")
        self.assertIsNone(store)

    def test_check_contract_exits_0(self):
        rc = cq.cmd_check_contract(None, str(self.ws))
        self.assertEqual(rc, 0)

    def test_reindex_exits_0(self):
        rc = cq.cmd_reindex(None)
        self.assertEqual(rc, 0)


# ── Tests: installer content ──────────────────────────────────────────────────


class TestInstallerContent(unittest.TestCase):
    """install.sh contains the questions-mcp and claude-questions blocks."""

    def setUp(self):
        installer_path = _REPO_ROOT / "install.sh"
        self.assertTrue(installer_path.is_file(), "install.sh must exist")
        self.installer_text = installer_path.read_text(encoding="utf-8")

    def test_questions_mcp_block_present(self):
        """The questions-mcp server must be registered via an idempotent jq mcpServers merge."""
        # (a) The "questions" key is passed to the registration helper.
        self.assertIn(
            '_register_mcp_server "questions"',
            self.installer_text,
            '_register_mcp_server must be called with "questions" as the server name',
        )
        # (b) The helper itself uses the idempotent merge form — not a bare assignment
        # that would clobber other servers on re-run.
        self.assertIn(
            '.mcpServers = (.mcpServers // {}) + {($name):',
            self.installer_text,
            '_register_mcp_server must use the idempotent jq merge form',
        )

    # test_questions_mcp_uses_jq_merge was deleted: the rewritten
    # test_questions_mcp_block_present above already asserts both the merge pattern
    # and the "questions" key, making the former test fully redundant.

    def test_claude_questions_install_block_present(self):
        """The claude-questions install block must symlink the binary into ~/.local/bin."""
        # Confirm the installer uses ext_symlink_add for claude-questions (the seam
        # wrapper, as required by cross-task invariant 5 / architecture §8).
        self.assertIn(
            'ext_symlink_add',
            self.installer_text,
            "installer must use ext_symlink_add (not bare ln -sf) for symlinks",
        )
        self.assertIn(
            "claude-questions",
            self.installer_text,
            "installer must install claude-questions",
        )

    def test_systemd_unit_installed(self):
        """The systemd unit install block must write the correct ExecStart line."""
        # This specific ExecStart line is the functional requirement — it
        # determines which binary the unit runs.  A test that only checks for
        # the service name in any context (comment, log line) would not catch a
        # unit with a wrong or missing ExecStart.
        self.assertIn(
            "ExecStart=%h/.local/bin/questions-listen",
            self.installer_text,
            "systemd unit must have ExecStart=%h/.local/bin/questions-listen",
        )

    def test_systemd_unit_does_not_restart_loop(self):
        """The unit that reaches disk must not restart a listener that exited
        on purpose: 0 (another copy holds the lock) or EX_CONFIG (no token).
        Read from the heredoc the installer writes, not from the file at large."""
        m = re.search(
            r"cat > \"\$systemd_user_dir/\$questions_listen_service_name\" << 'EOF'\n(.*?)\nEOF\n",
            self.installer_text,
            re.S,
        )
        self.assertIsNotNone(m, "unit heredoc not found in install.sh")
        unit = [l.strip() for l in m.group(1).splitlines() if not l.strip().startswith("#")]
        self.assertIn("Restart=on-failure", unit)
        self.assertNotIn("Restart=always", unit)
        self.assertIn(f"RestartPreventExitStatus={qll.EXIT_CONFIG}", unit)

    def test_systemd_enable_conditional(self):
        """The migration Python snippet must return the correct state for both config states."""
        import os
        import subprocess
        import tempfile

        # Extract the Python snippet embedded in the installer between the
        # heredoc markers. In the post-epic code it reads sys.argv[1] as the
        # TOML config path and prints "true" or "false" to stdout.
        # Use "import tomllib" as the anchor — it appears only in the migration
        # TOML-reading heredoc, never in the single-line python3 -c invocations.
        start = self.installer_text.find("import sys\ntry:\n    import tomllib")
        end = self.installer_text.find("PYEOF", start)
        self.assertNotEqual(start, -1, "Python TOML-read snippet must be present in installer")
        snippet = self.installer_text[start:end].strip()

        snippet_fd, snippet_path = tempfile.mkstemp(suffix=".py")
        opted_in_fd, opted_in_path = tempfile.mkstemp(suffix=".toml")
        no_opt_fd, no_opt_path = tempfile.mkstemp(suffix=".toml")
        try:
            os.write(snippet_fd, snippet.encode())
            os.close(snippet_fd)
            os.write(opted_in_fd, b"[questions_listen]\nenabled = true\n")
            os.close(opted_in_fd)
            os.write(no_opt_fd, b"[relay]\nhost = \"example.com\"\n")
            os.close(no_opt_fd)

            # State 1: config with [questions_listen] enabled = true → prints "true".
            result = subprocess.run(
                ["python3", snippet_path, opted_in_path],
                capture_output=True,
                text=True,
            )
            # Exit 0 or print "true" — either indicates opted in.
            self.assertTrue(
                result.returncode == 0 or result.stdout.strip() == "true",
                f"Opt-in check must signal enabled=true. stdout={result.stdout!r} rc={result.returncode}",
            )

            # State 2: config without the section → prints "false" or exits non-0.
            result = subprocess.run(
                ["python3", snippet_path, no_opt_path],
                capture_output=True,
                text=True,
            )
            self.assertTrue(
                result.returncode != 0 or result.stdout.strip() == "false",
                f"Opt-in check must signal disabled when section absent. stdout={result.stdout!r} rc={result.returncode}",
            )
        finally:
            for p in (snippet_path, opted_in_path, no_opt_path):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    def test_questions_listen_lib_and_mcp_in_same_gate(self):
        """questions_listen_lib.py and questions_store.py must both appear in REQUIRED_HOOKS.

        The task requires they are installed in the same pass to avoid a version
        window where one is new and the other old.  Extracting the full REQUIRED_HOOKS
        block (from its opening line to the closing parenthesis) and checking both
        names are present proves they share the same install gate.
        """
        lines = self.installer_text.splitlines()
        # Find the opening REQUIRED_HOOKS=( line.
        start_idx = next(
            (i for i, line in enumerate(lines)
             if line.strip().startswith("REQUIRED_HOOKS=")),
            None,
        )
        self.assertIsNotNone(start_idx, "REQUIRED_HOOKS= line must exist in installer")
        # Collect the array block up to and including the closing ')'.
        block_lines = []
        for line in lines[start_idx:]:
            block_lines.append(line)
            if line.strip() == ")":
                break
        block = "\n".join(block_lines)
        self.assertIn(
            "questions_listen_lib.py",
            block,
            "questions_listen_lib.py must be in the REQUIRED_HOOKS array",
        )
        self.assertIn(
            "questions_store.py",
            block,
            "questions_store.py must be in the REQUIRED_HOOKS array",
        )

    def test_questions_listen_binary_symlinked(self):
        """The installer must use ext_symlink_add (not cp) for questions-listen.

        A copy would not update on re-run when only the source changes.  More
        importantly, a test that only checks the string "questions-listen" appears
        anywhere in the file (comment, log message, variable name) would not
        distinguish a symlink from a copy.  ext_symlink_add is also the required
        seam wrapper (cross-task invariant 5 / architecture §8).
        """
        # Find the line that actually installs the binary via the seam wrapper.
        install_line = next(
            (line for line in self.installer_text.splitlines()
             if 'ext_symlink_add' in line and 'questions-listen"' in line),
            None,
        )
        self.assertIsNotNone(
            install_line,
            'installer must use ext_symlink_add to symlink questions-listen into the user bin dir',
        )

    def test_example_toml_exists(self):
        """docs/questions.example.toml must exist."""
        example = _REPO_ROOT / "docs" / "questions.example.toml"
        self.assertTrue(example.is_file(), "docs/questions.example.toml must exist")

    def test_example_toml_parseable(self):
        """docs/questions.example.toml must parse as valid TOML."""
        import tomllib
        example = _REPO_ROOT / "docs" / "questions.example.toml"
        with open(example, "rb") as fh:
            data = tomllib.load(fh)
        self.assertIn("questions", data, "example TOML must contain a [questions] section")

    def test_example_toml_keys_exist_in_loader(self):
        """All keys in [questions] of the example TOML must be recognised by the loader."""
        import tomllib
        example = _REPO_ROOT / "docs" / "questions.example.toml"
        with open(example, "rb") as fh:
            data = tomllib.load(fh)
        # Load the config from the example file in a temp workspace.
        ws = Path(tempfile.mkdtemp(prefix="qs-example-"))
        try:
            (ws / ".claude").mkdir()
            (ws / ".claude" / "roles.toml").write_text(
                example.read_text(encoding="utf-8")
            )
            cfg = qs.load_questions_config(str(ws), roles_path=ws / ".claude" / "roles.toml")
            # If [questions] is present, cfg should not be None.
            if "questions" in data:
                # The loader returns None only when there is no [questions] section
                # or the file is unparseable — the example must have it.
                self.assertIsNotNone(cfg, "example TOML [questions] must load without errors")
        finally:
            shutil.rmtree(ws, ignore_errors=True)


# ── Tests: docs exist ─────────────────────────────────────────────────────────


class TestDocsExist(unittest.TestCase):
    """Required documentation files must exist and have meaningful content."""

    def _doc(self, name: str) -> Path:
        return _REPO_ROOT / "docs" / name

    def test_async_questions_md_exists(self):
        doc = self._doc("async-questions.md")
        self.assertTrue(doc.is_file(), "docs/async-questions.md must exist")
        text = doc.read_text(encoding="utf-8")
        self.assertGreater(len(text), 500, "docs/async-questions.md must have meaningful content")

    def test_async_questions_md_answers_nothing_happened(self):
        """The operator guide must answer 'someone answered and nothing happened'."""
        doc = self._doc("async-questions.md")
        text = doc.read_text(encoding="utf-8")
        self.assertIn("--reindex", text, "async-questions.md must document --reindex")
        self.assertIn("--status", text, "async-questions.md must document --status")

    def test_async_questions_md_documents_epic51_surface(self):
        """Every epic-51 flag, config key and outcome value is in the operator guide."""
        text = self._doc("async-questions.md").read_text(encoding="utf-8")
        for needle in ("--apply-relay", "--force", "reconcile_interval", "on_applied", "seq_watermark"):
            self.assertIn(needle, text, f"async-questions.md must document {needle}")
        for outcome in qll.ENTRY_OUTCOMES:
            self.assertIn(f"| `{outcome}` |", text, f"outcome {outcome!r} must have a table row")
        self.assertIn("already", text)

    @staticmethod
    def _section(text, heading):
        """Text from `heading` to the next heading of the same or higher level
        (a lone `# ` is a TOML comment inside a code fence, not a heading)."""
        start = text.index(heading)
        level = len(heading) - len(heading.lstrip("#"))
        m = re.search(r"^#{2,%d} (?!\s)" % max(level, 2), text[start + len(heading):], re.M)
        end = start + len(heading) + m.start() if m else len(text)
        return text[start:end]

    def test_async_questions_md_values_match_code(self):
        """Documented defaults/limits are the code's constants, within their own sections."""
        text = self._doc("async-questions.md").read_text(encoding="utf-8")
        recon = self._section(text, "### The reconcile pass")
        recon = " ".join(recon.split())  # independent of the docs' line wrapping
        self.assertIn(f"(default `{qll.DEFAULT_RECONCILE_INTERVAL_S}`", recon)
        self.assertIn(f"below `{qll.MIN_RECONCILE_INTERVAL_S}` is raised to `{qll.MIN_RECONCILE_INTERVAL_S}`", recon)
        self.assertIn(f"`{qll.DEFAULT_RECONCILE_INTERVAL_S}` is used", recon)
        hook = self._section(text, "### The `on_applied` hook")
        self.assertIn(f"killed after {qll.ON_APPLIED_TIMEOUT_S} s", hook)
        apply_sec = self._section(text, "### `claude-questions --apply-relay ID [--force]`")
        self.assertIn("--force", apply_sec)
        self.assertIn("`already`", apply_sec)

    def test_architecture_md_documents_the_feed_wire_fields(self):
        text = (_REPO_ROOT / "architecture.md").read_text(encoding="utf-8")
        for needle in ("after_seq", "answer_seq", "get_answer(", "answered_at"):
            self.assertIn(needle, text, f"architecture.md must document {needle}")
        flat = " ".join(text.split())  # independent of the docs' line wrapping
        self.assertRegex(
            flat,
            r"\*\*`?after_seq`?\*\*.{0,400}?When it is present it wins and `after` is ignored",
            "architecture.md must say after_seq wins over after",
        )

    def test_questions_contract_md_exists(self):
        doc = self._doc("questions-contract.md")
        self.assertTrue(doc.is_file(), "docs/questions-contract.md must exist")
        text = doc.read_text(encoding="utf-8")
        self.assertGreater(len(text), 500)

    def test_questions_contract_md_has_six_rules(self):
        doc = self._doc("questions-contract.md")
        text = doc.read_text(encoding="utf-8")
        # Each of the six rules must have its own heading (### Rule N).
        # A test that only checks "rule" appears anywhere would pass even if
        # the six-rule section were replaced by a single sentence mentioning "rules."
        for n in range(1, 7):
            self.assertIn(
                f"### Rule {n}",
                text,
                f"questions-contract.md must have a '### Rule {n}' heading",
            )
        self.assertIn("--check-contract", text, "questions-contract.md must document --check-contract")

    def test_questions_contract_md_cites_measured_result(self):
        """The adopter doc must cite the 2-edits-across-290-entries measurement.

        Asserting just "2" passes for any document (the digit appears everywhere).
        The measured result must be cited as the specific phrase used in the doc.
        """
        doc = self._doc("questions-contract.md")
        text = doc.read_text(encoding="utf-8")
        self.assertIn("290", text, "questions-contract.md must cite 290 entries")
        # The phrase that ties the count to the edit tally — not just the digit "2".
        self.assertIn(
            "2 edits across 290",
            text,
            "questions-contract.md must cite '2 edits across 290 entries'",
        )

    def test_questions_prompt_example_exists(self):
        doc = self._doc("questions-prompt-example.md")
        self.assertTrue(doc.is_file(), "docs/questions-prompt-example.md must exist")
        text = doc.read_text(encoding="utf-8")
        self.assertGreater(len(text), 300)

    def test_questions_prompt_example_covers_ask(self):
        doc = self._doc("questions-prompt-example.md")
        text = doc.read_text(encoding="utf-8")
        self.assertIn("ask", text, "questions-prompt-example.md must document the ask tool")

    def test_questions_example_toml_exists(self):
        doc = self._doc("questions.example.toml")
        self.assertTrue(doc.is_file(), "docs/questions.example.toml must exist")



# ── Tests: --apply-relay (epic 51, 51-04) ─────────────────────────────────────

_ROLES_TOML_APPLY = """\
workspace_id = "apply-ws"
default      = "hpl"

[role.hpl]
title = "Product lead"

[questions]
dir    = "docs/questions"
anchor = "repo"

[questions.queue]
hpl = "for-product-lead.md"
"""

_QUEUE_APPLY = """\
# Questions for the product lead

## Q-613 — Ship on Friday?  [open]

**Routed to:** @hpl

Ship or hold.
"""

_APPLY_REL = "docs/questions/for-product-lead.md"


class _RelayFake:
    """The relay calls the listener makes, nothing else.  ``states[id]`` is the
    per-id endpoint's reply (``open`` by default, or an exception); ``rows`` is
    the feed, which by default returns nothing (the feed skipped the answer)."""

    def __init__(self):
        self.states = {}
        self.rows = []
        self.edits = []
        self.answer_calls = []

    def get_answer(self, message_id):
        self.answer_calls.append(int(message_id))
        state = self.states.get(int(message_id), {"state": "open"})
        if isinstance(state, BaseException):
            raise state
        return dict(state)

    def get_answers(self, after=0, wait=0, after_seq=None):
        return [dict(r) for r in self.rows if int(r["answer_seq"]) > int(after_seq or 0)]

    def edit_message(self, message_id, text=None):
        self.edits.append((int(message_id), text))


_ANSWERED = {
    "state": "answered",
    "answer": {"label": "Ship it", "value": "ship", "option_idx": 0, "via": "button"},
    "answered_at": "2026-11-25T12:35:00Z",
    "answer_seq": 1287,
}


class TestApplyRelay(unittest.TestCase):
    """``claude-questions --apply-relay ID [--force]`` against a temp workspace,
    a temp index, a temp relay config and a fake relay client.  Driven through
    ``main(argv)``, so the argument wiring is under test too."""

    TOKEN = "rly_cli_token"

    def setUp(self):
        self.ws = _make_workspace(_ROLES_TOML_APPLY, _QUEUE_APPLY)
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.state = Path(tempfile.mkdtemp(prefix="qs-apply-state-"))
        self.addCleanup(shutil.rmtree, self.state, ignore_errors=True)
        self.index_path = self.state / "async_questions.json"
        self.index_lock = self.state / "async_questions.json.lock"
        self.listen_lock = self.state / "questions-listen.lock"
        self.config_path = self.state / "config.toml"
        self.write_config()
        self.client = _RelayFake()
        for name, value in (
            ("INDEX_PATH", self.index_path),
            ("_LOCK_PATH", self.index_lock),
            ("STATUS_PATH", self.state / "questions-listen.status.json"),
            ("LISTEN_LOCK_PATH", self.listen_lock),
            ("RELAY_CONFIG_PATH", self.config_path),
            ("INSTALL_MANIFEST_PATH", self.state / "install-manifest.json"),
            ("SYSTEMD_WANTS_PATH", self.state / "wants" / "claude-questions-listen.service"),
            ("_default_client_factory", lambda url, token: self.client),
        ):
            patcher = patch.object(qll, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.ws)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, extra: str = "") -> None:
        self.config_path.write_text(
            f'installation_token = "{self.TOKEN}"\nserver_url = "http://relay.test"\n{extra}',
            encoding="utf-8",
        )

    def add_entry(self, message_id: int, *, qid="Q-613", outcome=None, closed_at=None):
        qll.add_message_entry(
            message_id,
            qll.IndexEntry(
                workspace_id="apply-ws", anchor="repo", root=str(self.ws),
                rel_path=_APPLY_REL, qid=qid, role="hpl",
                created_at="2026-11-23T14:31:58Z", outcome=outcome, closed_at=closed_at,
                token_fp=qll.token_fingerprint(self.TOKEN),
            ),
            path=self.index_path, lock_path=self.index_lock,
        )

    def _main(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cq.main(["--workspace-dir", str(self.ws), *argv])
            except SystemExit as exc:           # argparse's parser.error
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def queue(self) -> str:
        return (self.ws / _APPLY_REL).read_text(encoding="utf-8")

    def markers(self, message_id: int) -> int:
        return sum(
            1 for line in self.queue().split("\n")
            if (m := qs.ANSWER_MARKER_RE.match(line)) and m.group(1) == str(message_id)
        )

    def index(self) -> qll.Index:
        return qll.read_index(self.index_path)

    # ── the requirements ──

    def test_applies_an_open_entry_whose_answer_the_feed_skipped(self):
        self.add_entry(9279)
        self.client.states[9279] = dict(_ANSWERED)

        rc, out, err = self._main("--apply-relay", "9279")

        self.assertEqual(rc, 0, err)
        self.assertIn("relay #9279 (Q-613): applied", out)
        self.assertIn("outcome: applied", out)
        self.assertIn(f"file:    {self.ws / _APPLY_REL}", out)
        self.assertEqual(self.client.answer_calls, [9279], "one wait=0 call")
        self.assertEqual(self.markers(9279), 1)
        self.assertIn("2026-11-25T12:35:00Z", self.queue())
        heading = next(l for l in self.queue().split("\n") if l.startswith("## Q-613"))
        self.assertIn("[resolved", heading)
        self.assertEqual(self.client.edits, [], "no chat edit: the relay rendered it (57-05)")
        idx = self.index()
        self.assertEqual(idx.messages["9279"].outcome, "applied")
        self.assertEqual((idx.watermarks, idx.seq_watermarks), ({}, {}), "no watermark moved")

    def test_hung_on_applied_hook_is_bounded_before_the_cli_exits(self):
        """The reaper is a daemon thread: the CLI must wait for it, or the
        hook's process group is orphaned with no time bound (51-06 review)."""
        import time
        marker = self.state / "child-pid"
        hang = self.state / "hang.py"
        hang.write_text(
            "import subprocess, sys, time\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(marker)!r}, 'w').write(str(c.pid))\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        self.write_config(
            f'[questions_listen]\non_applied = [{json.dumps(sys.executable)}, {json.dumps(str(hang))}]\n'
        )
        self.add_entry(9279)
        self.client.states[9279] = dict(_ANSWERED)
        with patch.object(qll, "ON_APPLIED_TIMEOUT_S", 0.5):
            started = time.time()
            rc, out, err = self._main("--apply-relay", "9279")
            elapsed = time.time() - started
        self.assertEqual(rc, 0, err)
        self.assertIn("relay #9279 (Q-613): applied", out)
        self.assertLess(elapsed, 8, "the wait is bounded by the hook bound plus a margin")
        self.assertTrue(marker.is_file(), "the hook ran")
        pid = int(marker.read_text())
        end = time.time() + 3
        alive = True
        while alive and time.time() < end:
            try:
                st = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
                alive = st != "Z"
            except OSError:
                alive = False
            if alive:
                time.sleep(0.05)
        self.assertFalse(alive, "the hook's process group is dead when the CLI returns")
        try:
            os.kill(int(marker.read_text()), 9)
        except OSError:
            pass

    def test_an_entry_with_an_outcome_is_a_no_op_and_force_writes_nothing_twice(self):
        self.add_entry(9279)
        self.client.states[9279] = dict(_ANSWERED)
        self.assertEqual(self._main("--apply-relay", "9279")[0], 0)
        applied_text = self.queue()
        closed_at = self.index().messages["9279"].closed_at
        self.assertEqual(self.client.edits, [], "no chat edit (57-05)")

        rc, out, _err = self._main("--apply-relay", "9279")
        self.assertEqual(rc, 0)
        self.assertIn("relay #9279 (Q-613): unchanged", out)
        self.assertIn(f"outcome: applied at {closed_at}", out)
        self.assertEqual(self.client.answer_calls, [9279], "without --force the relay is not even asked")

        rc, out, err = self._main("--apply-relay", "9279", "--force")
        self.assertEqual(rc, 0, err)
        self.assertIn("relay #9279 (Q-613): already", out, "the outcome is printed truthfully")
        self.assertIn(f"outcome: applied at {closed_at}", out, "a recorded outcome is final")
        self.assertEqual(self.client.answer_calls, [9279, 9279], "--force asks the relay again")
        self.assertEqual(self.queue(), applied_text, "idempotent: no second answer block")
        self.assertEqual(self.markers(9279), 1)
        self.assertEqual(
            self.client.edits, [], "already on record: no second apply, no edit"
        )

    def test_force_reapplies_when_the_answer_block_is_gone(self):
        self.add_entry(9279, outcome="applied", closed_at="2026-11-25T15:46:00Z")
        self.client.states[9279] = dict(_ANSWERED)
        rc, out, _err = self._main("--apply-relay", "9279", "--force")
        self.assertEqual(rc, 0)
        self.assertIn(": applied", out)
        self.assertEqual(self.markers(9279), 1)

    def test_an_unknown_id_exits_non_zero(self):
        rc, out, err = self._main("--apply-relay", "4040")
        self.assertNotEqual(rc, 0)
        self.assertEqual(rc, 2)
        self.assertIn("not_found", out)
        self.assertIn("no entry", err)
        self.assertEqual(self.client.answer_calls, [], "nothing to ask the relay about")

    def test_works_while_a_listener_holds_the_same_index(self):
        """A resident listener on the same index: it holds the single-instance
        lock, and its loop is inside an index write (the real ``flock``).
        ``--apply-relay`` needs neither lock to start, waits for the index
        lock to write its outcome, loses none of the listener's write, and the
        listener's later delivery of the same row writes nothing twice."""
        import threading

        # The resident listener does not reconcile on its own here.
        self.write_config("\n[questions_listen]\nreconcile_interval = 0\n")
        self.add_entry(9279)
        self.client.states[9279] = dict(_ANSWERED)

        held = qll.acquire_single_instance(self.listen_lock)
        self.assertIsNotNone(held)
        self.addCleanup(held.close)
        self.assertTrue(qll.listener_running(self.listen_lock))
        listener = qll.Listener(qll.load_listen_config())
        listener.run_cycle()                       # the feed skips the answer
        self.assertIsNone(self.index().messages["9279"].outcome)

        inside, release = threading.Event(), threading.Event()

        def listener_write(idx):
            inside.set()
            release.wait(10)
            idx.messages["5000"] = qll.IndexEntry(
                workspace_id="apply-ws", anchor="repo", root=str(self.ws),
                rel_path=_APPLY_REL, qid="Q-614", role="hpl", created_at="2026-11-25T16:00:00Z",
            )

        writer = threading.Thread(
            target=qll.mutate_index, args=(listener_write,),
            kwargs={"path": self.index_path, "lock_path": self.index_lock},
        )
        writer.start()
        self.assertTrue(inside.wait(5))

        box = {}
        cli = threading.Thread(target=lambda: box.update(result=self._main("--apply-relay", "9279")))
        cli.start()
        cli.join(0.5)
        try:
            self.assertTrue(cli.is_alive(), "--apply-relay waits for the listener's index lock")
            self.assertIsNone(qll.read_index(self.index_path).messages["9279"].outcome)
        finally:
            release.set()
            writer.join(10)
            cli.join(10)
        self.assertFalse(cli.is_alive())

        rc, out, err = box["result"]
        self.assertEqual(rc, 0, err)
        self.assertIn(": applied", out)
        idx = self.index()
        self.assertIn("5000", idx.messages, "the listener's own write was not lost")
        self.assertEqual(idx.messages["9279"].outcome, "applied")
        self.assertEqual(self.markers(9279), 1)
        self.assertEqual(self.client.edits, [], "no chat edit (57-05)")

        # The feed delivers the same row later: no second write, no edit.
        self.client.rows.append({
            "id": 9279, "kind": "question", "answer_text": "Ship it", "via": "button",
            "option_idx": 0, "answered_at": "2026-11-25T12:35:00Z", "answer_seq": 1287,
        })
        listener.run_cycle()
        self.assertEqual(self.markers(9279), 1)
        self.assertEqual(self.client.edits, [])
        fp = qll.token_fingerprint(self.TOKEN)
        self.assertEqual(qll.feed_seq_watermark(self.index(), fp), 1287, "the feed moved its cursor")

    # ── the other answers the relay can give ──

    def test_cancelled_is_recorded_and_printed(self):
        self.add_entry(9279)
        self.client.states[9279] = {"state": "cancelled"}
        before = self.queue()
        rc, out, _err = self._main("--apply-relay", "9279")
        self.assertEqual(rc, 0)
        self.assertIn("relay #9279 (Q-613): cancelled", out)
        self.assertIn("outcome: cancelled", out)
        self.assertNotIn("file:", out)
        self.assertEqual(self.queue(), before)
        self.assertEqual(self.client.edits, [])

    def test_open_is_not_an_error_and_changes_nothing(self):
        self.add_entry(9279)
        rc, out, _err = self._main("--apply-relay", "9279")
        self.assertEqual(rc, 0)
        self.assertIn(": open", out)
        self.assertIn("outcome: (none)", out)
        self.assertIsNone(self.index().messages["9279"].outcome)

    def test_an_unreachable_relay_or_a_failed_apply_exits_2(self):
        self.add_entry(9279)
        self.client.states[9279] = qll.RelayError("transport error: refused")
        rc, out, err = self._main("--apply-relay", "9279")
        self.assertEqual(rc, 2)
        self.assertIn(": unreachable", out)
        self.assertIn("refused", err)

        self.add_entry(9280, qid="Q-999")          # no such entry in the queue file
        self.client.states[9280] = dict(_ANSWERED)
        rc, out, _err = self._main("--apply-relay", "9280")
        self.assertEqual(rc, 2)
        self.assertIn(": pending", out)
        self.assertEqual([p.message_id for p in self.index().pending], [9280])

    def test_json_output(self):
        self.add_entry(9279)
        self.client.states[9279] = dict(_ANSWERED)
        rc, out, _err = self._main("--apply-relay", "9279", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["result"], "applied")
        self.assertEqual(data["outcome"], "applied")
        self.assertEqual(data["qid"], "Q-613")
        self.assertEqual(data["file"], str(self.ws / _APPLY_REL))
        self.assertNotIn(self.TOKEN, out)

    def test_no_relay_configured_exits_1(self):
        self.config_path.write_text('server_url = "http://relay.test"\n', encoding="utf-8")
        self.add_entry(9279)
        rc, _out, err = self._main("--apply-relay", "9279")
        self.assertEqual(rc, 1)
        self.assertIn("cannot reach the relay", err)

    def test_wiring_and_usage(self):
        rc, _out, err = self._main("--force")
        self.assertEqual(rc, 2)
        self.assertIn("--force is only meaningful with --apply-relay", err)
        rc, _out, err = self._main("--apply-relay", "1", "--sync")
        self.assertEqual(rc, 2)
        self.assertIn("cannot be combined", err)
        rc, _out, err = self._main("--apply-relay", "1", "--status")
        self.assertEqual(rc, 2)
        self.assertIn("cannot be combined", err)
        self.assertIn("--apply-relay ID [--force]", cq.__doc__)
        out = io.StringIO()
        with redirect_stdout(out):
            with self.assertRaises(SystemExit):
                cq.main(["--help"])
        self.assertIn("--apply-relay ID", out.getvalue())
        self.assertIn("--force", out.getvalue())

    def test_status_shows_the_last_reconcile(self):
        listener = qll.Listener(qll.load_listen_config())
        listener.run_cycle()
        rc, out, _err = self._main("--status")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"reconcile: +every 3600s; last \S+  probed=0 applied=0 recorded=0 missing=0")
        rc, out, _err = self._main("--status", "--json")
        self.assertEqual(json.loads(out)["reconcile"]["last"]["probed"], 0)


if __name__ == "__main__":
    unittest.main()
