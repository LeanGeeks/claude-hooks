#!/usr/bin/env python3
"""Unit tests for questions_store.py (epic 23, task 23-03).

Every fixture in this file is **written to the contract**
(``tasks/23_async_questions/architecture.md`` §3.2) — none is copied from any
live workspace file, and no test reads anything outside its own temp dir.

Isolation rules:
- ``CLAUDE_PROJECT_DIR`` is pinned to a temp dir for the whole module so
  ``roles_config.find_roles_file`` can never walk into the developer's tree.
- Every workspace is built under ``tempfile.mkdtemp``; nothing touches
  ``~/.claude``.
- No network, no git binary: anchor resolution reads ``.git`` metadata
  directly, so the git fixtures here are plain directories and files.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

# ── Path setup ────────────────────────────────────────────────────────────────

_HOOKS = Path(__file__).parent.parent / ".claude" / "hooks"
sys.path.insert(0, str(_HOOKS))

# Must be set before any call into roles_config: pointing it at an empty temp
# dir suppresses the upward filesystem walk entirely.
_ISOLATION_DIR = tempfile.mkdtemp(prefix="questions-store-test-")
_ORIGINAL_PROJECT_DIR = os.environ.get("CLAUDE_PROJECT_DIR")
os.environ["CLAUDE_PROJECT_DIR"] = _ISOLATION_DIR

import questions_store as qs  # noqa: E402


def tearDownModule():
    if _ORIGINAL_PROJECT_DIR is None:
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
    else:
        os.environ["CLAUDE_PROJECT_DIR"] = _ORIGINAL_PROJECT_DIR
    shutil.rmtree(_ISOLATION_DIR, ignore_errors=True)


# ── Fixture helpers ───────────────────────────────────────────────────────────

ROLES_TOML = """\
workspace_id = "demo-ws"
default      = "hpl"

[role.hpl]
title = "Product lead"

[role.htl]
title = "Tech lead"

[role.operator]
title = "Operator"

[questions]
dir    = "docs/questions"
anchor = "worktree"

[questions.queue]
hpl = "for-product-lead.md"
htl = "for-tech-lead.md"
"""


class StoreTestCase(unittest.TestCase):
    """Builds a throwaway workspace per test."""

    roles_toml = ROLES_TOML

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="qs-ws-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        (self.ws / ".claude").mkdir(parents=True, exist_ok=True)
        self.roles_path = self.ws / ".claude" / "roles.toml"
        self.roles_path.write_text(self.roles_toml, encoding="utf-8")

    # ── helpers ──

    def store(self, roles_toml: str | None = None) -> qs.QuestionsStore:
        if roles_toml is not None:
            self.roles_path.write_text(roles_toml, encoding="utf-8")
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertIsNotNone(config, "expected a [questions] section")
        return qs.store_for_root(config, self.ws)

    def write_queue(self, name: str, body: str) -> Path:
        path = self.ws / "docs" / "questions" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path


# ── Contract rule 1 — an entry BEGINS with a well-formed id ───────────────────


class TestRule1EntryBeginsWithId(StoreTestCase):
    MENTIONS = """\
        # Questions for the product lead

        ## Q-388 — Delete-account modal: revisit after Q-253  [open]

        Body of 388.

        ## Q-142 — Old thing  [open]  [SUPERSEDED by Q-269]

        Body of 142.

        ## Q-253 — The real entry for 253  [open]

        Body of 253.

        ## Q-269 — The real entry for 269  [open]

        Body of 269.
        """

    def test_mentioned_id_resolves_to_its_own_entry(self):
        path = self.write_queue("for-product-lead.md", self.MENTIONS)
        store = self.store()

        result = store.apply_answer("Q-253", "yes", "@hpl", 11, role="hpl")
        self.assertIs(result, qs.ApplyResult.APPLIED)

        text = path.read_text(encoding="utf-8")
        # The mentioning entry is untouched…
        self.assertIn("## Q-388 — Delete-account modal: revisit after Q-253  [open]", text)
        # …and the mentioned entry is the one that flipped.
        self.assertIn("## Q-253 — The real entry for 253  [resolved]", text)

    def test_bracket_mention_does_not_capture_the_id(self):
        path = self.write_queue("for-product-lead.md", self.MENTIONS)
        store = self.store()

        self.assertIs(store.apply_answer("Q-269", "ok", "@hpl", 12, role="hpl"), qs.ApplyResult.APPLIED)
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Q-142 — Old thing  [open]  [SUPERSEDED by Q-269]", text)
        self.assertIn("## Q-269 — The real entry for 269  [resolved]", text)

    def test_answer_lands_under_the_right_entry(self):
        path = self.write_queue("for-product-lead.md", self.MENTIONS)
        store = self.store()
        store.apply_answer("Q-253", "the answer text", "@hpl", 13, role="hpl")

        lines = path.read_text(encoding="utf-8").split("\n")
        heading = next(i for i, l in enumerate(lines) if l.startswith("## Q-253"))
        boundary = next(i for i, l in enumerate(lines) if l.startswith("## Q-269"))
        answered = next(i for i, l in enumerate(lines) if l.startswith("<!-- answer:13"))
        self.assertTrue(heading < answered < boundary)

    def test_heading_at_another_level_is_not_an_entry(self):
        self.write_queue(
            "for-product-lead.md",
            """\
            ### Q-450 item 4 — MOVED to the tech-lead queue  [open]

            Not an entry: wrong level.
            """,
        )
        store = self.store()
        self.assertEqual(store.entries_in(self.ws / "docs/questions/for-product-lead.md"), [])
        self.assertIs(
            store.apply_answer("Q-450", "x", "@hpl", 14, role="hpl"), qs.ApplyResult.NOT_FOUND
        )


# ── Contract rule 2 — ids, variants and max + 1 allocation ────────────────────


class TestRule2Ids(StoreTestCase):
    def test_variant_suffix_is_a_distinct_id(self):
        path = self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-200 — Base entry  [open]

            Base.

            ## Q-200-ds — Designer split  [open]

            Split.
            """,
        )
        store = self.store()
        entries = store.entries_in(path)
        self.assertEqual([e.qid for e in entries], ["Q-200", "Q-200-ds"])
        self.assertEqual([e.key for e in entries], [(200, ""), (200, "ds")])

        self.assertIs(store.apply_answer("Q-200-ds", "a", "@hpl", 20, role="hpl"), qs.ApplyResult.APPLIED)
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Q-200 — Base entry  [open]", text)
        self.assertIn("## Q-200-ds — Designer split  [resolved]", text)

    def test_allocation_is_max_plus_one_and_never_backfills_a_gap(self):
        self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-001 — one  [resolved]

            ## Q-005 — five  [resolved]

            ## Q-471 — high water  [open]
            """,
        )
        store = self.store()
        self.assertEqual(store.next_id(), "Q-472")
        created = store.create_entry(title="new", body="b", role="hpl", routed_to="hpl")
        self.assertEqual(created.qid, "Q-472")

    def test_allocation_spans_every_queue_file(self):
        self.write_queue("for-product-lead.md", "## Q-003 — a  [open]\n")
        self.write_queue("for-tech-lead.md", "## Q-050 — b  [open]\n")
        store = self.store()
        self.assertEqual(store.create_entry(title="n", role="hpl", routed_to="hpl").qid, "Q-051")

    def test_answered_directory_participates_in_allocation(self):
        self.write_queue("for-product-lead.md", "## Q-003 — a  [open]\n")
        answered = self.ws / "docs" / "questions" / "answered"
        answered.mkdir(parents=True)
        (answered / "Q-300.md").write_text("## Q-300 — archived  [resolved]\n", encoding="utf-8")
        store = self.store()
        self.assertEqual(store.next_id(), "Q-301")

    def test_answered_sidecar_filename_alone_participates(self):
        self.write_queue("for-product-lead.md", "## Q-003 — a  [open]\n")
        answered = self.ws / "docs" / "questions" / "answered"
        answered.mkdir(parents=True)
        # A sidecar written by 23-05's fallback: a note, no entry heading.
        (answered / "Q-412.md").write_text("Answer for a question that vanished.\n", encoding="utf-8")
        store = self.store()
        self.assertEqual(store.next_id(), "Q-413")

    def test_malformed_id_contributes_nothing_to_the_high_water_mark(self):
        self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-NNN — <short title>  [open]  [blocks: iter-NNN/task-NNN-MMM]

            ## Q-007 — real  [open]
            """,
        )
        store = self.store()
        self.assertEqual(store.next_id(), "Q-008")

    def test_answer_text_cannot_inflate_the_high_water_mark(self):
        # Ids are only ever collected from heading lines, and no escaped answer
        # line can start with '#'.
        self.write_queue("for-product-lead.md", "## Q-003 — a  [open]\n")
        store = self.store()
        store.apply_answer("Q-003", "## Q-9999 — injected  [open]", "@hpl", 30, role="hpl")
        self.assertEqual(store.next_id(), "Q-004")

    def test_first_allocation_in_an_empty_workspace(self):
        store = self.store()
        self.assertEqual(store.create_entry(title="first", role="hpl", routed_to="hpl").qid, "Q-001")


# ── Contract rule 3 — status token, first word, free-text suffix ──────────────


WIDE_STATUS_TOML = ROLES_TOML + """
[questions.format]
status = ["open", "resolved", "answered", "closed", "superseded"]
"""


class TestRule3Status(StoreTestCase):
    def test_free_text_suffix_parses_and_survives_rewrite(self):
        path = self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-013 — Dated  [open 2026-08-13]

            Body.
            """,
        )
        store = self.store()
        entry = store.entries_in(path)[0]
        self.assertEqual(entry.status, "open")

        store.apply_answer("Q-013", "x", "@hpl", 40, role="hpl")
        self.assertIn("## Q-013 — Dated  [resolved 2026-08-13]", path.read_text(encoding="utf-8"))

    def test_decorated_resolved_parses_as_resolved(self):
        path = self.write_queue(
            "for-product-lead.md",
            "## Q-014 — Decorated  [resolved · design-addressed @v14, pin-pending]\n",
        )
        store = self.store()
        self.assertEqual(store.entries_in(path)[0].status, "resolved")

    def test_status_is_not_necessarily_the_first_bracket(self):
        path = self.write_queue(
            "for-product-lead.md",
            "## Q-015 — Decision  [D1]  [open]  [blocks: iter-7]\n",
        )
        store = self.store()
        entry = store.entries_in(path)[0]
        self.assertEqual(entry.status, "open")

        store.apply_answer("Q-015", "x", "@hpl", 41, role="hpl")
        self.assertIn(
            "## Q-015 — Decision  [D1]  [resolved]  [blocks: iter-7]",
            path.read_text(encoding="utf-8"),
        )

    def test_declared_vocabulary_recognises_extra_tokens(self):
        path = self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-016 — Was answered by hand  [answered]

            ## Q-017 — Superseded  [SUPERSEDED by Q-269]

            ## Q-018 — Closed  [closed — superseded]
            """,
        )
        store = self.store(WIDE_STATUS_TOML)
        self.assertEqual([e.status for e in store.entries_in(path)], ["answered", "superseded", "closed"])

    def test_declared_vocabulary_flips_to_the_second_token(self):
        path = self.write_queue("for-product-lead.md", "## Q-016 — Handwritten  [open]\n")
        store = self.store(WIDE_STATUS_TOML)
        store.apply_answer("Q-016", "x", "@hpl", 42, role="hpl")
        self.assertIn("## Q-016 — Handwritten  [resolved]", path.read_text(encoding="utf-8"))

    def test_an_answer_never_rewrites_a_status_that_is_not_open(self):
        """Epic 46 D5.  Before it, this entry became ``[resolved]`` — and
        ``[SUPERSEDED by Q-269]`` became ``[resolved by Q-269]``."""
        path = self.write_queue(
            "for-product-lead.md",
            "## Q-016 — Handwritten  [answered]\n\n## Q-017 — Old  [SUPERSEDED by Q-269]\n",
        )
        store = self.store(WIDE_STATUS_TOML)
        self.assertIs(store.apply_answer("Q-016", "x", "@hpl", 42, role="hpl"), qs.ApplyResult.LATE)
        self.assertIs(store.apply_answer("Q-017", "y", "@hpl", 43, role="hpl"), qs.ApplyResult.LATE)
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Q-016 — Handwritten  [answered]", text)
        self.assertIn("## Q-017 — Old  [SUPERSEDED by Q-269]", text)
        # …and neither answer was dropped.
        self.assertIn("<!-- answer:42 -->", text)
        self.assertIn("<!-- answer:43 -->", text)
        self.assertIn("**Late answer** — recorded after this entry was marked [answered]", text)

    def test_default_set_does_not_recognise_an_undeclared_token(self):
        path = self.write_queue("for-product-lead.md", "## Q-016 — Handwritten  [answered]\n")
        store = self.store()  # default set: open, resolved
        entry = store.entries_in(path)[0]
        self.assertIsNone(entry.status)

    def test_open_count_uses_the_open_token_only(self):
        self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-001 — a  [open]

            ## Q-002 — b  [resolved]

            ## Q-NNN — <short title>  [open]

            ## Q-003 — c  [open]
            """,
        )
        store = self.store()
        # The Q-NNN template line is not an entry (rule 6) so it is not counted.
        self.assertEqual(store.count_open(), 2)


# ── Contract rule 4 — boundary ────────────────────────────────────────────────


class TestRule4Boundary(StoreTestCase):
    FIXTURE = """\
        ## Q-001 — first  [open]

        Body one.

        ### A sub-heading inside the entry

        Still entry one.

        ## Q-002 — second  [open]

        Body two.

        # A level-1 heading ends everything
        """

    def test_lower_level_heading_does_not_end_the_entry(self):
        path = self.write_queue("for-product-lead.md", self.FIXTURE)
        store = self.store()
        entries = {e.qid: e for e in store.entries_in(path)}
        lines = path.read_text(encoding="utf-8").split("\n")
        self.assertEqual(lines[entries["Q-001"].end], "## Q-002 — second  [open]")

    def test_answer_is_inserted_before_the_boundary(self):
        path = self.write_queue("for-product-lead.md", self.FIXTURE)
        store = self.store()
        store.apply_answer("Q-001", "answer", "@hpl", 50, role="hpl")
        lines = path.read_text(encoding="utf-8").split("\n")
        answered = next(i for i, l in enumerate(lines) if l.startswith("<!-- answer:50"))
        sub = next(i for i, l in enumerate(lines) if l.startswith("### A sub-heading"))
        boundary = next(i for i, l in enumerate(lines) if l.startswith("## Q-002"))
        self.assertTrue(sub < answered < boundary)

    def test_higher_level_heading_ends_the_last_entry(self):
        path = self.write_queue("for-product-lead.md", self.FIXTURE)
        store = self.store()
        store.apply_answer("Q-002", "answer", "@hpl", 51, role="hpl")
        lines = path.read_text(encoding="utf-8").split("\n")
        answered = next(i for i, l in enumerate(lines) if l.startswith("<!-- answer:51"))
        boundary = next(i for i, l in enumerate(lines) if l.startswith("# A level-1"))
        self.assertLess(answered, boundary)

    def test_last_entry_ends_at_eof(self):
        path = self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-001 — only  [open]

            Body.
            """,
        )
        store = self.store()
        store.apply_answer("Q-001", "answer", "@hpl", 52, role="hpl")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("```\n"), text[-40:])


# ── Contract rule 5 — ambiguity refuses ───────────────────────────────────────


class TestRule5AmbiguityRefuses(StoreTestCase):
    DUPLICATE = """\
        ## Q-291 — The original question  [open]

        Body.

        ## Q-291 — ANSWERED: a summary someone pasted in  [resolved]

        Summary.
        """

    def test_two_entry_headings_return_conflict(self):
        path = self.write_queue("for-product-lead.md", self.DUPLICATE)
        before = path.read_bytes()
        store = self.store()
        self.assertIs(
            store.apply_answer("Q-291", "x", "@hpl", 60, role="hpl"), qs.ApplyResult.CONFLICT
        )
        self.assertEqual(path.read_bytes(), before, "a conflict must modify nothing")

    def test_conflict_across_two_queue_files(self):
        a = self.write_queue("for-product-lead.md", "## Q-077 — here  [open]\n")
        b = self.write_queue("for-tech-lead.md", "## Q-077 — and here  [open]\n")
        before = (a.read_bytes(), b.read_bytes())
        store = self.store()
        self.assertIs(store.apply_answer("Q-077", "x", "@hpl", 61), qs.ApplyResult.CONFLICT)
        self.assertEqual((a.read_bytes(), b.read_bytes()), before)

    def test_zero_entries_return_not_found(self):
        path = self.write_queue("for-product-lead.md", "## Q-001 — only  [open]\n")
        before = path.read_bytes()
        store = self.store()
        self.assertIs(
            store.apply_answer("Q-404", "x", "@hpl", 62, role="hpl"), qs.ApplyResult.NOT_FOUND
        )
        self.assertEqual(path.read_bytes(), before)

    def test_mark_dispatched_refuses_the_same_way(self):
        path = self.write_queue("for-product-lead.md", self.DUPLICATE)
        before = path.read_bytes()
        store = self.store()
        self.assertIs(store.mark_dispatched("Q-291", 63, role="hpl"), qs.ApplyResult.CONFLICT)
        self.assertIs(store.mark_dispatched("Q-999", 63, role="hpl"), qs.ApplyResult.NOT_FOUND)
        self.assertEqual(path.read_bytes(), before)

    def test_conflict_is_a_return_value_not_an_exception(self):
        self.write_queue("for-product-lead.md", self.DUPLICATE)
        store = self.store()
        try:
            result = store.apply_answer("Q-291", "x", "@hpl", 64, role="hpl")
        except Exception as exc:  # pragma: no cover - the assertion is the point
            self.fail(f"ambiguity must not raise: {exc!r}")
        self.assertIs(result, qs.ApplyResult.CONFLICT)

    def test_idempotency_outranks_a_later_conflict(self):
        # Applied once, then a duplicate heading appears: the retry must still
        # report success rather than getting stuck on conflict forever.
        path = self.write_queue("for-product-lead.md", "## Q-291 — original  [open]\n")
        store = self.store()
        self.assertIs(store.apply_answer("Q-291", "x", "@hpl", 65, role="hpl"), qs.ApplyResult.APPLIED)
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n## Q-291 — ANSWERED: duplicate  [resolved]\n")
        before = path.read_bytes()
        # Epic 51 D5: the marker short-circuit is ``already``, still a success.
        self.assertIs(store.apply_answer("Q-291", "x", "@hpl", 65, role="hpl"), qs.ApplyResult.ALREADY)
        self.assertEqual(path.read_bytes(), before)


# ── Contract rule 6 — non-conforming headings are ignored, never repaired ─────


class TestRule6NonConforming(StoreTestCase):
    #: The deliberately non-conforming fixture required by the task file: a
    #: malformed id, a duplicate id and a missing status token, side by side
    #: with two entries that do conform.
    FIXTURE = """\
        # Queue for the product lead

        Schema, for humans:

        ## Q-NNN — <short title>  [open]  [blocks: iter-NNN/task-NNN-MMM]

        ## ✅ ANSWER (HTL, 2026-08-19) — Q-265 is CLOSED.

        Not an entry: does not begin with an id.

        ### Q-450 item 4 — MOVED  [open]

        Not an entry: wrong level.

        ## Q-500-toolong — malformed variant  [open]

        Not an entry: the alpha suffix is too long to be an id variant.

        ## Q-291 — duplicate one  [open]

        ## Q-291 — duplicate two  [open]

        ## Q-600 — conforming but status-less

        Body with no status bracket at all.

        ## Q-601 — conforming  [open]

        Body.
        """

    def setUp(self):
        super().setUp()
        self.path = self.write_queue("for-product-lead.md", self.FIXTURE)
        self.before = self.path.read_bytes()
        self.st = self.store()

    def test_only_conforming_headings_are_entries(self):
        self.assertEqual(
            [e.qid for e in self.st.entries_in(self.path)],
            ["Q-291", "Q-291", "Q-600", "Q-601"],
        )

    def test_malformed_ids_are_not_found_and_modify_nothing(self):
        for qid in ("Q-NNN", "Q-265", "Q-450", "Q-500"):
            with self.subTest(qid=qid):
                self.assertIs(
                    self.st.apply_answer(qid, "x", "@hpl", 70, role="hpl"),
                    qs.ApplyResult.NOT_FOUND,
                )
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_duplicate_id_conflicts_and_modifies_nothing(self):
        self.assertIs(
            self.st.apply_answer("Q-291", "x", "@hpl", 71, role="hpl"), qs.ApplyResult.CONFLICT
        )
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_missing_status_token_is_never_repaired(self):
        self.assertIs(
            self.st.apply_answer("Q-600", "x", "@hpl", 72, role="hpl"), qs.ApplyResult.APPLIED
        )
        text = self.path.read_text(encoding="utf-8")
        # The heading is byte-identical: no status bracket was invented.
        self.assertIn("## Q-600 — conforming but status-less\n", text)
        self.assertIn("<!-- answer:72 -->", text)

    def test_non_entry_headings_survive_an_unrelated_write(self):
        self.st.apply_answer("Q-601", "x", "@hpl", 73, role="hpl")
        text = self.path.read_text(encoding="utf-8")
        for line in (
            "## Q-NNN — <short title>  [open]  [blocks: iter-NNN/task-NNN-MMM]",
            "## ✅ ANSWER (HTL, 2026-08-19) — Q-265 is CLOSED.",
            "### Q-450 item 4 — MOVED  [open]",
            "## Q-500-toolong — malformed variant  [open]",
        ):
            self.assertIn(line, text)

    def test_allocation_ignores_malformed_ids_but_not_real_ones(self):
        self.assertEqual(self.st.next_id(), "Q-602")


# ── apply_answer semantics ────────────────────────────────────────────────────


class TestApplyAnswer(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-042 — A question  [open]

            Body.

            **Routed to:** @hpl

            ## Q-043 — Another  [open]

            Body.
            """,
        )
        self.st = self.store()

    def test_apply_flips_status_and_inserts_one_block(self):
        self.assertIs(
            self.st.apply_answer("Q-042", "Use JWT.", "@hpl", 80, role="hpl"),
            qs.ApplyResult.APPLIED,
        )
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("## Q-042 — A question  [resolved]", text)
        self.assertEqual(text.count("<!-- answer:80 -->"), 1)
        self.assertIn("**Answered by:** @hpl", text)
        self.assertIn("relay #80", text)
        self.assertIn("Use JWT.", text)

    def test_apply_is_idempotent_on_message_id(self):
        self.st.apply_answer("Q-042", "Use JWT.", "@hpl", 81, role="hpl")
        snapshot = self.path.read_bytes()
        for _ in range(3):
            self.assertIs(
                self.st.apply_answer("Q-042", "Use JWT.", "@hpl", 81, role="hpl"),
                qs.ApplyResult.ALREADY,   # epic 51 D5: on record, nothing written
            )
        self.assertEqual(self.path.read_bytes(), snapshot)

    def test_a_different_message_id_is_a_second_answer(self):
        self.st.apply_answer("Q-042", "first", "@hpl", 82, role="hpl")
        self.st.apply_answer("Q-042", "second", "@hpl", 83, role="hpl")
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("<!-- answer:82 -->", text)
        self.assertIn("<!-- answer:83 -->", text)

    def test_apply_moves_and_deletes_nothing(self):
        before = self.path.read_text(encoding="utf-8").split("\n")
        self.st.apply_answer("Q-042", "answer", "@hpl", 84, role="hpl")
        after = self.path.read_text(encoding="utf-8").split("\n")

        # Every original line still present, in order, except the one heading
        # whose status token was flipped.
        changed = [l for l in before if l not in after]
        self.assertEqual(changed, ["## Q-042 — A question  [open]"])
        added = [l for l in after if l not in before]
        self.assertIn("## Q-042 — A question  [resolved]", added)
        self.assertIn("<!-- answer:84 -->", added)

    def test_round_trip_allocate_append_answer_reread(self):
        store = self.st
        created = store.create_entry(
            title="Round trip",
            body="Which way?",
            role="hpl",
            options=["Left", "Right"],
            tags=["blocks: iter-7"],
            routed_to="hpl",
        )
        self.assertIs(store.mark_dispatched(created.qid, 85, role="hpl"), qs.ApplyResult.APPLIED)
        self.assertIs(
            store.apply_answer(created.qid, "Left.", "@hpl", 85, role="hpl"), qs.ApplyResult.APPLIED
        )

        entries = {e.qid: e for e in store.entries_in(created.path)}
        self.assertIn(created.qid, entries)
        self.assertEqual(entries[created.qid].status, "resolved")
        text = created.path.read_text(encoding="utf-8")
        self.assertIn("**Options:**\n1. Left\n2. Right", text)
        self.assertIn("**Routed to:** @hpl", text)
        self.assertIn("[blocks: iter-7]", text)

    def test_mark_dispatched_is_idempotent(self):
        self.st.mark_dispatched("Q-042", 86, role="hpl", dispatched_at="2026-08-26T00:00:00Z")
        snapshot = self.path.read_bytes()
        self.st.mark_dispatched("Q-042", 86, role="hpl", dispatched_at="2026-08-26T00:00:00Z")
        self.assertEqual(self.path.read_bytes(), snapshot)
        self.assertEqual(
            self.path.read_text(encoding="utf-8").count("**Dispatched:**"), 1
        )

    def test_mark_dispatched_replaces_a_stale_marker(self):
        self.st.mark_dispatched("Q-042", 87, role="hpl", dispatched_at="2026-08-26T00:00:00Z")
        self.st.mark_dispatched("Q-042", 88, role="hpl", dispatched_at="2026-08-27T00:00:00Z")
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(text.count("**Dispatched:**"), 1)
        self.assertIn("relay #88", text)

    def test_rel_path_targets_a_specific_file(self):
        self.write_queue("for-tech-lead.md", "## Q-042 — a clash in another file  [open]\n")
        st = self.store()
        result = st.apply_answer(
            "Q-042", "x", "@hpl", 89, rel_path="docs/questions/for-product-lead.md"
        )
        self.assertIs(result, qs.ApplyResult.APPLIED)
        self.assertIn("[resolved]", self.path.read_text(encoding="utf-8"))
        self.assertIn(
            "[open]", (self.ws / "docs/questions/for-tech-lead.md").read_text(encoding="utf-8")
        )

    def test_missing_file_is_not_found(self):
        st = self.store()
        self.assertIs(
            st.apply_answer("Q-042", "x", "@hpl", 90, rel_path="docs/questions/gone.md"),
            qs.ApplyResult.NOT_FOUND,
        )


# ── Escaping — state.md invariant 11 ──────────────────────────────────────────


HOSTILE_ANSWER = """\
Sure, do that.

## Q-999 — injected entry  [open]

[resolved] and now a status token at line start
**Answered by:** someone-else · relay #1
<!-- answer:999 -->
```
a fenced block of their own
```
~~~
and a tilde fence
~~~
### another heading
---
resolved: a bare status word
   ## indented heading
"""


class TestAnswerEscaping(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.write_queue(
            "for-product-lead.md",
            """\
            ## Q-001 — first  [open]

            Body one.

            ## Q-002 — second  [open]

            Body two.
            """,
        )
        self.st = self.store()

    def test_no_produced_line_forges_structure(self):
        self.st.apply_answer("Q-001", HOSTILE_ANSWER, "@hpl", 100, role="hpl")
        text = self.path.read_text(encoding="utf-8")

        frame = {
            "## Q-001 — first  [resolved]",
            "## Q-002 — second  [open]",
        }
        for line in text.split("\n"):
            if line in frame or line.startswith("<!-- answer:100 -->"):
                continue
            if line.startswith("**Answered by:** @hpl"):
                continue
            stripped = line.lstrip()
            self.assertFalse(line.startswith("#"), f"forged heading: {line!r}")
            self.assertFalse(stripped.startswith("#"), f"forged heading after lstrip: {line!r}")
            self.assertFalse(
                stripped.startswith("**Answered by:"), f"forged answered-by field: {line!r}"
            )
            self.assertFalse(
                stripped.startswith("<!-- answer:"), f"forged answer marker: {line!r}"
            )
            # Rule 3 reads *bracketed* tokens only — guard applies only to
            # the bracketed shape; bare words are already structurally inert
            # under the 4-space indent (see Issue 2 in the review report).
            for token in ("open", "resolved"):
                self.assertFalse(
                    stripped.lower().startswith(f"[{token}"),
                    f"forged bracketed status token: {line!r}",
                )

    def test_parse_resolves_identically_after_a_hostile_answer(self):
        before = [(e.qid, e.status, e.start) for e in self.st.entries_in(self.path)]
        self.st.apply_answer("Q-001", HOSTILE_ANSWER, "@hpl", 101, role="hpl")
        after = self.st.entries_in(self.path)
        self.assertEqual([e.qid for e in after], [q for q, _, _ in before])
        self.assertEqual([e.status for e in after], ["resolved", "open"])
        # No new entry was created by the injected heading.
        self.assertEqual(len(after), 2)

    def test_hostile_answer_cannot_forge_the_idempotency_marker(self):
        # The answer text contains "<!-- answer:999 -->"; a *later* answer with
        # message id 999 must still be applied, not skipped as already-done.
        self.st.apply_answer("Q-001", HOSTILE_ANSWER, "@hpl", 102, role="hpl")
        self.assertIs(
            self.st.apply_answer("Q-002", "the real 999", "@hpl", 999, role="hpl"),
            qs.ApplyResult.APPLIED,
        )
        self.assertIs(
            self.st.apply_answer("Q-001", "another", "@hpl", 999, role="hpl"),
            qs.ApplyResult.ALREADY,   # the real 999 marker, from Q-002's apply
        )
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("the real 999", text)

    def test_answer_text_survives_verbatim_inside_the_fence(self):
        self.st.apply_answer("Q-001", "Use option 2 — the JWT one.", "@hpl", 103, role="hpl")
        self.assertIn("    Use option 2 — the JWT one.", self.path.read_text(encoding="utf-8"))

    def test_fence_grows_past_the_longest_backtick_run(self):
        block = qs.escape_answer_text("a ```` b ``` c")
        self.assertEqual(block[0], "`````text")
        self.assertEqual(block[-1], "`````")

    def test_answered_by_cannot_inject_lines(self):
        self.st.apply_answer(
            "Q-001", "ok", "@hpl\n## Q-998 — injected  [open]", 104, role="hpl"
        )
        after = self.st.entries_in(self.path)
        self.assertEqual([e.qid for e in after], ["Q-001", "Q-002"])

    def test_control_characters_are_stripped(self):
        self.st.apply_answer("Q-001", "a\x00b\x07c", "@hpl", 105, role="hpl")
        self.assertNotIn("\x00", self.path.read_text(encoding="utf-8"))

    def test_empty_answer_is_a_well_formed_block(self):
        self.assertIs(
            self.st.apply_answer("Q-001", "", "@hpl", 106, role="hpl"), qs.ApplyResult.APPLIED
        )
        self.assertEqual(len(self.st.entries_in(self.path)), 2)

    def test_composed_title_cannot_forge_a_status_bracket(self):
        created = self.st.create_entry(title="Bad [resolved] title", role="hpl", routed_to="hpl")
        entries = {e.qid: e for e in self.st.entries_in(created.path)}
        self.assertEqual(entries[created.qid].status, "open")

    # ── Issue 2: narrowed guard (bracket-only for status vocabulary) ──

    def test_bare_status_word_is_not_backslash_guarded(self):
        """An unbracketed status word in answer text must NOT be backslash-prefixed.

        Rule 3 only reads *bracketed* tokens on heading lines, so a bare word
        (``Open the file…``, ``Resolved: proceed``) inside a 4-space-indented
        fence is already structurally inert — no backslash needed.
        """
        fmt = qs.QuestionsFormat()  # status_set = frozenset({"open", "resolved"})
        block = qs.escape_answer_text("Open the file by clicking the button.", fmt)
        self.assertIn("    Open the file by clicking the button.", block)

        block2 = qs.escape_answer_text("Resolved: proceed with the JWT approach.", fmt)
        self.assertIn("    Resolved: proceed with the JWT approach.", block2)

    def test_bracketed_status_token_is_still_guarded(self):
        """A bracketed status token at line start must still be backslash-prefixed."""
        fmt = qs.QuestionsFormat()
        block = qs.escape_answer_text("[open] see below", fmt)
        self.assertIn("    \\[open] see below", block)

        block2 = qs.escape_answer_text("[OPEN] caps variant", fmt)
        self.assertIn("    \\[OPEN] caps variant", block2)

        block3 = qs.escape_answer_text("[resolved 2026-08-13] free-text suffix", fmt)
        self.assertIn("    \\[resolved 2026-08-13] free-text suffix", block3)


# ── Write discipline ──────────────────────────────────────────────────────────


class TestWriteDiscipline(StoreTestCase):
    def test_a_killed_writer_leaves_the_file_untouched(self):
        path = self.write_queue("for-product-lead.md", "## Q-001 — a  [open]\n\nBody.\n")
        before = path.read_bytes()

        script = self.ws / "killer.py"
        script.write_text(
            textwrap.dedent(
                f"""\
                import os, pathlib, signal, sys
                sys.path.insert(0, {str(_HOOKS)!r})
                import questions_store as qs

                def boom(*a, **k):
                    os.kill(os.getpid(), signal.SIGKILL)

                # Killed at the install, whichever way it is done: the
                # exchange (Linux) or the rename it falls back to.
                os.replace = boom
                qs._exchange = boom
                config = qs.load_questions_config({str(self.ws)!r}, roles_path=pathlib.Path({str(self.roles_path)!r}))
                store = qs.store_for_root(config, {str(self.ws)!r})
                store.create_entry(title="doomed", body="b", role="hpl", routed_to="hpl")
                """
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(script)], capture_output=True, env={**os.environ}
        )
        self.assertEqual(proc.returncode, -9, proc.stderr.decode())
        self.assertEqual(path.read_bytes(), before, "the replace never happened")

        # The temp file it left behind is hidden and outside the queue set.
        store = self.store()
        self.assertNotIn(path.parent / "doomed", store.scan_files())
        self.assertEqual([e.qid for e in store.entries_in(path)], ["Q-001"])

    def test_a_failed_replace_cleans_up_and_changes_nothing(self):
        """The install fails — the exchange where there is one, else the
        rename that stands in for it: the file is as it was, no temp left."""
        def boom(*args, **kwargs):
            raise OSError("simulated install failure")

        for name, patches in (
            ("exchange fails", {"_exchange": boom}),
            ("no exchange, replace fails", {"_exchange": lambda a, b: False}),
        ):
            with self.subTest(name):
                path = self.write_queue("for-product-lead.md", "## Q-001 — a  [open]\n")
                before = path.read_bytes()
                directory = path.parent
                store = self.store()
                with patch.multiple(qs, **patches), patch.object(qs.os, "replace", boom):
                    with self.assertRaises(OSError):
                        store.create_entry(title="doomed", role="hpl", routed_to="hpl")
                self.assertEqual(path.read_bytes(), before)
                leftovers = [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]
                self.assertEqual(leftovers, [])

    def test_corrupt_file_degrades_to_a_clear_error(self):
        path = self.ws / "docs" / "questions" / "for-product-lead.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"## Q-001 \xff\xfe not utf-8  [open]\n")
        store = self.store()

        with self.assertRaises(qs.QuestionsStoreError) as ctx:
            store.entries_in(path)
        self.assertIn("not valid UTF-8", str(ctx.exception))

        with self.assertRaises(qs.QuestionsStoreError):
            store.apply_answer("Q-001", "x", "@hpl", 110, role="hpl")

    def test_write_preserves_bytes_outside_the_change(self):
        original = "## Q-001 — a  [open]\r\n\r\nCRLF body.\r\n\r\n## Q-002 — b  [open]\r\n"
        path = self.ws / "docs" / "questions" / "for-product-lead.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(original, encoding="utf-8", newline="")
        store = self.store()
        store.apply_answer("Q-002", "ok", "@hpl", 111, role="hpl")
        # ``Path.read_text(newline=…)`` only exists from Python 3.13; this test
        # errored on 3.11/3.12 and so never checked what it was written for.
        with open(path, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertIn("CRLF body.\r\n", text)
        self.assertIn("## Q-001 — a  [open]\r\n", text)

    def test_lock_file_lives_beside_the_queue(self):
        store = self.store()
        store.create_entry(title="x", role="hpl", routed_to="hpl")
        self.assertTrue((store.queue_dir / qs.LOCK_FILENAME).exists())
        # …and is not mistaken for a queue file.
        self.assertNotIn(store.queue_dir / qs.LOCK_FILENAME, store.scan_files())

    def test_concurrent_writers_allocate_unique_ids(self):
        self.write_queue("for-product-lead.md", "## Q-010 — seed  [open]\n")
        script = self.ws / "writer.py"
        script.write_text(
            textwrap.dedent(
                f"""\
                import pathlib, sys
                sys.path.insert(0, {str(_HOOKS)!r})
                import questions_store as qs
                config = qs.load_questions_config({str(self.ws)!r}, roles_path=pathlib.Path({str(self.roles_path)!r}))
                store = qs.store_for_root(config, {str(self.ws)!r})
                created = store.create_entry(title="writer " + sys.argv[1], body="b",
                                             role="hpl", routed_to="hpl")
                print(created.qid)
                """
            ),
            encoding="utf-8",
        )

        procs = [
            subprocess.Popen(
                [sys.executable, str(script), str(i)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for i in range(8)
        ]
        ids = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode())
            ids.append(out.decode().strip())

        self.assertEqual(len(set(ids)), 8, f"duplicate ids allocated: {ids}")
        store = self.store()
        entries = store.entries_in(self.ws / "docs/questions/for-product-lead.md")
        self.assertEqual(len(entries), 9, "a concurrent append was lost")
        self.assertEqual(sorted(e.qid for e in entries if e.qid != "Q-010"), sorted(ids))
        self.assertEqual(sorted(e.number for e in entries), list(range(10, 19)))


# ── Anchor resolution — architecture §3.1 ─────────────────────────────────────


class TestAnchorResolution(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qs-anchor-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _config(self, anchor: str, path: str = "") -> qs.QuestionsConfig:
        return qs.QuestionsConfig(anchor=anchor, path=path, workspace_id="demo-ws")

    def _primary_checkout(self, name: str = "repo", bare: bool = False) -> Path:
        root = self.tmp / name
        git_dir = root / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "config").write_text(
            f"[core]\n\trepositoryformatversion = 0\n\tbare = {'true' if bare else 'false'}\n",
            encoding="utf-8",
        )
        (root / "src").mkdir()
        return root

    def _linked_worktree(self, common_git_dir: Path, name: str) -> Path:
        worktree = self.tmp / name
        worktree.mkdir(parents=True)
        wt_git = common_git_dir / "worktrees" / name
        wt_git.mkdir(parents=True)
        rel = os.path.relpath(common_git_dir, wt_git)
        (wt_git / "commondir").write_text(rel + "\n", encoding="utf-8")
        (worktree / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
        return worktree

    def test_primary_checkout_repo_anchor(self):
        root = self._primary_checkout()
        result = qs.resolve_anchor(root / "src", self._config("repo"))
        self.assertEqual(result.root, root.resolve())
        self.assertEqual(result.mode, "repo")
        self.assertEqual(result.workspace_id, "demo-ws")

    def test_worktree_resolves_to_the_primary_checkout(self):
        root = self._primary_checkout()
        worktree = self._linked_worktree(root / ".git", "repo--hf-042")
        result = qs.resolve_anchor(worktree, self._config("repo"))
        self.assertEqual(result.root, root.resolve())

    def test_worktree_anchor_stays_in_the_worktree(self):
        root = self._primary_checkout()
        worktree = self._linked_worktree(root / ".git", "repo--hf-043")
        result = qs.resolve_anchor(worktree, self._config("worktree"))
        self.assertEqual(result.root, worktree.resolve())
        self.assertEqual(result.mode, "worktree")

    def test_bare_repository_falls_through_to_the_worktree(self):
        bare = self.tmp / "repo.git"
        bare.mkdir()
        (bare / "config").write_text("[core]\n\tbare = true\n", encoding="utf-8")
        worktree = self._linked_worktree(bare, "bare-wt")
        result = qs.resolve_anchor(worktree, self._config("repo"))
        self.assertEqual(result.root, worktree.resolve())
        self.assertEqual(result.mode, "repo→worktree")

    def test_dot_git_named_bare_repository_also_falls_through(self):
        root = self._primary_checkout(name="barerepo", bare=True)
        worktree = self._linked_worktree(root / ".git", "barerepo-wt")
        result = qs.resolve_anchor(worktree, self._config("repo"))
        self.assertEqual(result.root, worktree.resolve())

    def test_non_git_uses_the_nearest_claude_ancestor(self):
        project = self.tmp / "plain"
        (project / ".claude").mkdir(parents=True)
        (project / "deep" / "nested").mkdir(parents=True)
        result = qs.resolve_anchor(project / "deep" / "nested", self._config("repo"))
        self.assertEqual(result.root, project.resolve())
        self.assertEqual(result.mode, "non-git")

    def test_non_git_without_a_marker_uses_cwd(self):
        lonely = self.tmp / "lonely"
        lonely.mkdir()
        result = qs.resolve_anchor(lonely, self._config("repo"))
        self.assertEqual(result.root, lonely.resolve())

    def test_path_anchor(self):
        target = self.tmp / "elsewhere"
        result = qs.resolve_anchor(self.tmp, self._config("path", str(target)))
        self.assertEqual(result.root, target)
        self.assertEqual(result.mode, "path")

    def test_path_anchor_expands_tilde(self):
        result = qs.resolve_anchor(self.tmp, self._config("path", "~/queues"))
        self.assertEqual(result.root, Path.home() / "queues")

    def test_resolution_is_side_effect_free(self):
        root = self._primary_checkout(name="pure")
        worktree = self._linked_worktree(root / ".git", "pure-wt")
        before = sorted(str(p) for p in self.tmp.rglob("*"))
        for anchor in ("repo", "worktree", "path"):
            qs.resolve_anchor(worktree, self._config(anchor, str(self.tmp / "nowhere")))
        after = sorted(str(p) for p in self.tmp.rglob("*"))
        self.assertEqual(before, after, "anchor resolution created or removed something")

    def test_bare_in_non_core_section_is_not_treated_as_bare(self):
        """bare = true under a non-[core] section must not cause false bare detection.

        Issue 3: _is_bare used to match bare=true on every non-comment line
        regardless of [section].  A git config with ``bare = true`` under
        ``[branch "main"]`` would previously trigger the bare fall-through.
        """
        root = self._primary_checkout()
        git_config = root / ".git" / "config"
        existing = git_config.read_text(encoding="utf-8")
        # Append a non-core section that happens to contain bare = true.
        git_config.write_text(
            existing + '\n[branch "main"]\n\tbare = true\n',
            encoding="utf-8",
        )
        result = qs.resolve_anchor(root / "src", self._config("repo"))
        # The repo has [core] bare = false, so it must not fall through.
        self.assertEqual(result.root, root.resolve())
        self.assertEqual(result.mode, "repo")


# ── Config loading ────────────────────────────────────────────────────────────


class TestConfig(StoreTestCase):
    def test_absent_section_makes_the_store_inert(self):
        self.roles_path.write_text(
            'workspace_id = "demo-ws"\ndefault = "hpl"\n\n[role.hpl]\ntitle = "PL"\n',
            encoding="utf-8",
        )
        self.assertIsNone(qs.load_questions_config(str(self.ws), roles_path=self.roles_path))

        os.environ["CLAUDE_PROJECT_DIR"] = str(self.ws)
        try:
            self.assertIsNone(qs.open_store(self.ws))
        finally:
            os.environ["CLAUDE_PROJECT_DIR"] = _ISOLATION_DIR
        # Nothing was read, nothing was created.
        self.assertFalse((self.ws / "docs").exists())

    def test_missing_roles_file_is_inert(self):
        self.roles_path.unlink()
        os.environ["CLAUDE_PROJECT_DIR"] = str(self.ws)
        try:
            self.assertIsNone(qs.open_store(self.ws))
        finally:
            os.environ["CLAUDE_PROJECT_DIR"] = _ISOLATION_DIR

    def test_unparseable_roles_file_is_inert(self):
        self.roles_path.write_text("this is not = = toml\n", encoding="utf-8")
        self.assertIsNone(qs.load_questions_config(str(self.ws), roles_path=self.roles_path))

    def test_defaults(self):
        self.roles_path.write_text(
            'default = "hpl"\n\n[role.hpl]\ntitle = "PL"\n\n[questions]\ndir = "docs/questions"\n',
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertEqual(config.dir, "docs/questions")
        self.assertEqual(config.anchor, "repo")
        self.assertEqual(config.nudge, qs.DEFAULT_NUDGE)
        self.assertEqual(config.escalate_after, 24 * 3600.0)
        self.assertEqual(config.max_open, 20)
        self.assertEqual(config.min_interval_s, 30.0)
        self.assertEqual(config.fmt.id, qs.DEFAULT_ID)
        self.assertEqual(config.fmt.status, ("open", "resolved"))
        self.assertEqual(config.fmt.heading, qs.DEFAULT_HEADING)
        self.assertEqual(config.fmt.glob, qs.DEFAULT_GLOB)
        self.assertEqual(config.fmt.level, 2)
        self.assertEqual(config.workspace_id, self.ws.name)
        self.assertEqual(config.default_role, "hpl")
        self.assertEqual(config.errors, ())

    def test_every_format_override(self):
        self.roles_path.write_text(
            textwrap.dedent(
                """\
                default = "htl"

                [role.htl]
                title = "Tech lead"

                [questions]
                dir            = "queue"
                anchor         = "worktree"
                nudge          = "1h,2h"
                escalate_after = "2h"
                max_open       = 3
                min_interval_s = 5

                [questions.queue]
                htl = "q-tech.md"

                [questions.format]
                id              = "QQ{n}"
                status          = ["todo", "done", "parked"]
                heading         = "### {id} :: {title}  [{status}]{tags}"
                answer_template = "Reply from {answered_by} (#{message_id}):\\n\\n{answer}"
                glob            = "q-*.md"
                """
            ),
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertEqual(config.errors, ())
        self.assertEqual(config.dir, "queue")
        self.assertEqual(config.anchor, "worktree")
        self.assertEqual(config.nudge, "1h,2h")
        self.assertEqual(config.escalate_after, 7200.0)
        self.assertEqual(config.max_open, 3)
        self.assertEqual(config.min_interval_s, 5.0)
        self.assertEqual(config.fmt.status, ("todo", "done", "parked"))
        self.assertEqual(config.fmt.level, 3)

        store = qs.store_for_root(config, self.ws)
        created = store.create_entry(title="Custom", body="Body.", role="htl", routed_to="htl")
        self.assertEqual(created.qid, "QQ1")
        text = created.path.read_text(encoding="utf-8")
        self.assertIn("### QQ1 :: Custom  [todo]", text)
        self.assertEqual(created.rel_path, "queue/q-tech.md")

        self.assertIs(store.apply_answer("QQ1", "Done it.", "@htl", 120, role="htl"), qs.ApplyResult.APPLIED)
        text = created.path.read_text(encoding="utf-8")
        self.assertIn("### QQ1 :: Custom  [done]", text)
        self.assertIn("Reply from @htl (#120):", text)
        self.assertIn("    Done it.", text)  # bare word: no backslash guard since Issue 2 fix

        # The custom glob is what the id scan uses.
        (self.ws / "queue" / "not-a-queue.md").write_text("## QQ900 — noise\n", encoding="utf-8")
        self.assertEqual(store.next_id(), "QQ2")

    def test_unbracketed_status_placeholder_is_reported(self):
        self.roles_path.write_text(
            textwrap.dedent(
                """\
                default = "hpl"

                [role.hpl]
                title = "PL"

                [questions]

                [questions.format]
                heading = "## {id} — {title} <{status}>"
                """
            ),
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertTrue(
            any("must be bracketed" in e for e in config.errors), config.errors
        )

    def test_day_durations_are_accepted(self):
        self.roles_path.write_text(
            'default = "hpl"\n\n[role.hpl]\ntitle = "PL"\n\n[questions]\nescalate_after = "3d"\n',
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertEqual(config.escalate_after, 3 * 86400.0)
        self.assertEqual(config.errors, ())

    def test_invalid_values_are_recorded_and_defaulted(self):
        self.roles_path.write_text(
            textwrap.dedent(
                """\
                default = "hpl"

                [role.hpl]
                title = "PL"

                [questions]
                anchor         = "sideways"
                escalate_after = "banana"

                [questions.format]
                id     = "no-placeholder"
                status = []
                """
            ),
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertEqual(config.anchor, "repo")
        self.assertEqual(config.escalate_after, 24 * 3600.0)
        self.assertEqual(config.fmt.id, qs.DEFAULT_ID)
        self.assertEqual(config.fmt.status, qs.DEFAULT_STATUS)
        self.assertEqual(len(config.errors), 4, config.errors)

    def test_path_anchor_without_a_path_is_recorded(self):
        self.roles_path.write_text(
            'default = "hpl"\n\n[role.hpl]\ntitle = "PL"\n\n[questions]\nanchor = "path"\n',
            encoding="utf-8",
        )
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertEqual(config.anchor, "repo")
        self.assertTrue(any("path" in e for e in config.errors))

    def test_role_absent_from_the_queue_map_is_chat_only(self):
        store = self.store()
        self.assertIsNone(store.queue_file_for_role("operator"))
        with self.assertRaises(qs.QuestionsStoreError):
            store.create_entry(title="x", role="operator", routed_to="operator")
        self.assertFalse((self.ws / "docs" / "questions" / "operator.md").exists())

    def test_default_role_is_used_when_none_is_given(self):
        store = self.store()
        self.assertEqual(
            store.queue_file_for_role(None), self.ws / "docs/questions/for-product-lead.md"
        )

    def test_open_store_uses_the_project_dir_env(self):
        os.environ["CLAUDE_PROJECT_DIR"] = str(self.ws)
        try:
            store = qs.open_store(self.ws)
        finally:
            os.environ["CLAUDE_PROJECT_DIR"] = _ISOLATION_DIR
        self.assertIsNotNone(store)
        self.assertEqual(store.workspace_id, "demo-ws")
        self.assertEqual(store.queue_dir, self.ws / "docs" / "questions")


# ── The greenfield adoption test (brd §5) ─────────────────────────────────────


class TestFlatAdoption(StoreTestCase):
    #: "A greenfield project with a flat questions.md, no roles, no worktrees
    #:  and no PM loop must be able to adopt this with dir = … and nothing else."
    roles_toml = '[questions]\ndir = "docs/questions"\n'

    def test_one_file_one_destination(self):
        config = qs.load_questions_config(str(self.ws), roles_path=self.roles_path)
        self.assertIsNotNone(config)
        self.assertEqual(config.queue, {})
        self.assertIsNone(config.default_role)
        # workspace_id falls back to the workspace directory name.
        self.assertEqual(config.workspace_id, self.ws.name)

        store = qs.store_for_root(config, self.ws)
        target = store.queue_file_for_role(None)
        self.assertEqual(target, self.ws / "docs" / "questions" / "questions.md")

        first = store.create_entry(title="Adoption", body="Does this work?", routed_to="human")
        second = store.create_entry(title="Second", body="And again?")
        self.assertEqual([first.qid, second.qid], ["Q-001", "Q-002"])
        self.assertEqual(first.path, target)

        self.assertIs(store.mark_dispatched("Q-001", 200), qs.ApplyResult.APPLIED)
        self.assertIs(store.apply_answer("Q-001", "It does.", "@human", 200), qs.ApplyResult.APPLIED)

        entries = {e.qid: e for e in store.entries_in(target)}
        self.assertEqual(entries["Q-001"].status, "resolved")
        self.assertEqual(entries["Q-002"].status, "open")
        self.assertEqual(store.count_open(), 1)

    def test_any_role_name_lands_in_the_single_file(self):
        store = self.store()
        created = store.create_entry(title="x", role="whoever", routed_to="whoever")
        self.assertEqual(created.rel_path, "docs/questions/questions.md")


# ── Composition — invariant 6, frame only ─────────────────────────────────────


class TestComposition(StoreTestCase):
    def test_body_is_passed_through_verbatim(self):
        store = self.store()
        body = "**Class:** design-fixture\n**Proof:** screenshot.png\n\n- bullet\n- bullet"
        created = store.create_entry(title="T", body=body, role="hpl", routed_to="hpl")
        self.assertIn(body, created.path.read_text(encoding="utf-8"))

    def test_frame_contains_nothing_else(self):
        store = self.store()
        created = store.create_entry(
            title="T", body="B", role="hpl", options=["a", "b"], tags=["t1"], routed_to="hpl"
        )
        text = created.path.read_text(encoding="utf-8").rstrip("\n")
        self.assertEqual(
            text.split("\n"),
            [
                "## Q-001 — T  [open]  [t1]",
                "",
                "B",
                "",
                "**Options:**",
                "1. a",
                "2. b",
                "",
                "**Routed to:** @hpl",
            ],
        )

    def test_appending_keeps_one_blank_line_between_entries(self):
        store = self.store()
        store.create_entry(title="one", body="a", role="hpl", routed_to="hpl")
        store.create_entry(title="two", body="b", role="hpl", routed_to="hpl")
        text = (self.ws / "docs/questions/for-product-lead.md").read_text(encoding="utf-8")
        self.assertIn("**Routed to:** @hpl\n\n## Q-002 — two", text)

    def test_options_are_single_line(self):
        store = self.store()
        created = store.create_entry(
            title="T", role="hpl", options=["multi\nline option"], routed_to="hpl"
        )
        self.assertIn("1. multi line option", created.path.read_text(encoding="utf-8"))


class TestDocumentedEntryShape(StoreTestCase):
    """Pins ``docs/questions-contract.md``, "What the tools write into an
    entry".  Scripts in other repositories are built against that section; a
    change here is a change to the contract."""

    def lines(self, created) -> list[str]:
        return created.path.read_text(encoding="utf-8").rstrip("\n").split("\n")

    # ── tags ──

    def test_tags_are_two_spaces_and_a_bracket_each_in_the_order_given(self):
        created = self.store().create_entry(
            title="T", role="hpl", tags=["rung-0", "red gate: e2e"])
        self.assertEqual(self.lines(created)[0], "## Q-001 — T  [open]  [rung-0]  [red gate: e2e]")

    def test_a_tag_is_cleaned_like_the_title_and_an_empty_one_is_dropped(self):
        created = self.store().create_entry(
            title="Hotfix [now]?", role="hpl", tags=["  ", " a [b]\nc\x07 ", "", "ok"])
        self.assertEqual(self.lines(created)[0], "## Q-001 — Hotfix (now)?  [open]  [a (b) c]  [ok]")

    def test_a_tag_that_is_a_status_word_is_written_and_not_read_as_the_status(self):
        store = self.store()
        created = store.create_entry(title="T", role="hpl", tags=["resolved", "open-items"])
        self.assertEqual(self.lines(created)[0], "## Q-001 — T  [open]  [resolved]  [open-items]")
        self.assertEqual(store.entries_in(created.path)[0].status, "open")

        store.mark_dispatched(created.qid, 7, role="hpl")
        store.apply_answer(created.qid, "ok", "@hpl", 7, role="hpl")
        self.assertEqual(
            self.lines(created)[0], "## Q-001 — T  [resolved]  [resolved]  [open-items]",
            "the answer flips the leftmost status bracket and leaves the tags alone")

    def test_without_its_status_bracket_a_heading_takes_a_status_word_tag(self):
        """The documented hazard: only a tool-written heading is safe."""
        path = self.write_queue("for-product-lead.md", "## Q-001 — T  [open-items]\n")
        self.assertEqual(self.store().entries_in(path)[0].status, "open")

    # ── the answer block ──

    def answered(self, text: str, *, options=(), at="2026-11-15T15:14:39.120394+00:00"):
        store = self.store()
        created = store.create_entry(title="T", role="hpl", options=list(options), routed_to="hpl")
        store.mark_dispatched(created.qid, 8828, role="hpl")
        store.apply_answer(created.qid, text, "@hpl", 8828, role="hpl", answered_at=at)
        lines = self.lines(created)
        return lines[lines.index("<!-- answer:8828 -->") - 1:]

    def test_answer_block_line_by_line(self):
        self.assertEqual(
            self.answered("1. Hotfix now", options=["Hotfix now", "Wait"]),
            [
                "",
                "<!-- answer:8828 -->",
                "**Answered by:** @hpl · 2026-11-15T15:14:39.120394+00:00 · relay #8828",
                "",
                "```text",
                "    1. Hotfix now",
                "```",
            ],
        )

    def test_typed_reply_is_indented_guarded_and_fenced_past_its_own_backticks(self):
        typed = "Use this:\n```python\nx = 1\n```\n## Q-999 — fake  [open]\n[resolved] no\n<!-- answer:5 -->\n**b**\n---\n\ttab\n\n"
        self.assertEqual(
            self.answered(typed)[4:],
            [
                "````text",
                "    Use this:",
                "    \\```python",
                "    x = 1",
                "    \\```",
                "    \\## Q-999 — fake  [open]",
                "    \\[resolved] no",
                "    \\<!-- answer:5 -->",
                "    \\**b**",
                "    \\---",
                "        tab",
                "````",
            ],
        )

    def test_an_answer_cannot_add_an_entry_or_a_second_marker(self):
        store = self.store()
        created = store.create_entry(title="T", role="hpl", routed_to="hpl")
        store.mark_dispatched(created.qid, 9, role="hpl")
        store.apply_answer(
            created.qid, "## Q-777 — forged  [open]\n<!-- answer:1 -->\n<!-- withdrawn -->",
            "@hpl", 9, role="hpl")
        self.assertEqual([e.qid for e in store.entries_in(created.path)], ["Q-001"])
        markers = [l for l in self.lines(created) if qs.ANSWER_MARKER_RE.match(l)]
        self.assertEqual(markers, ["<!-- answer:9 -->"])
        self.assertFalse(any(qs.WITHDRAWN_MARKER_RE.match(l) for l in self.lines(created)))

    def test_the_example_printed_in_the_contract_is_what_the_store_writes(self):
        """Reads the two example blocks out of the document itself, so the
        example and the rule beside it cannot drift apart."""
        doc = (Path(__file__).resolve().parent.parent / "docs" / "questions-contract.md").read_text(
            encoding="utf-8")

        def block(name: str) -> str:
            m = re.search(
                r"<!-- example: " + re.escape(name) + r" -->\n~~~text\n(.*?)\n~~~\n", doc, re.S)
            self.assertIsNotNone(m, f"the contract no longer carries the '{name}' example")
            return m.group(1)

        typed, written = block("typed reply"), block("written answer")
        self.assertEqual(self.answered(typed)[4:], written.split("\n"))
        self.assertEqual(qs.escape_answer_text(typed), written.split("\n"))
        self.assertEqual(written.split("\n")[0], "````text", "three backticks typed, four in the fence")

    # ── the withdrawal block and a late answer ──

    def test_withdrawal_block_then_late_answer_line_by_line(self):
        store = self.store()
        created = store.create_entry(title="T", role="hpl", tags=["t"], routed_to="hpl")
        store.mark_dispatched(created.qid, 8826, role="hpl")
        store.withdraw(
            created.qid, "The change went ahead by itself.",
            withdrawn_by="agent · session bf2dc39d", withdrawn_at="2026-11-15T15:02:09Z")
        self.assertIs(
            store.apply_answer(created.qid, "Yellow marshmallow", "@hpl", 8826, role="hpl",
                               answered_at="2026-11-15T15:06:49.560465+00:00"),
            qs.ApplyResult.LATE)
        lines = self.lines(created)
        self.assertEqual(lines[0], "## Q-001 — T  [withdrawn]  [t]")
        self.assertEqual(
            lines[lines.index("<!-- withdrawn -->") - 1:],
            [
                "",
                "<!-- withdrawn -->",
                "**Withdrawn:** 2026-11-15T15:02:09Z · agent · session bf2dc39d",
                "",
                "```text",
                "    The change went ahead by itself.",
                "```",
                "",
                "<!-- answer:8826 -->",
                "**Late answer** — recorded after this entry was marked [withdrawn]; status unchanged.",
                "",
                "**Answered by:** @hpl · 2026-11-15T15:06:49.560465+00:00 · relay #8826",
                "",
                "```text",
                "    Yellow marshmallow",
                "```",
            ],
        )

    def test_the_body_is_not_escaped_and_can_start_an_entry(self):
        """Documented as the caller's responsibility, not as a guarantee."""
        store = self.store()
        created = store.create_entry(
            title="T", role="hpl", body="see below\n## Q-050 — inside the body  [open]")
        self.assertEqual([e.qid for e in store.entries_in(created.path)], ["Q-001", "Q-050"])


# ══ Epic 46 ══════════════════════════════════════════════════════════════════


TWO_OPEN = """\
    # Questions

    ## Q-001 — First question  [open]  [blocks: phase-1]

    Body one.

    **Routed to:** @hpl

    **Dispatched:** 2026-11-15T10:00:00Z · relay #4187

    ## Q-002 — Second question  [open]

    Body two.
    """


class TestWithdraw(StoreTestCase):

    def test_withdraw_flips_the_status_and_records_the_reason(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        result = store.withdraw(
            "Q-001", "The change went ahead by itself.",
            withdrawn_by="session abc", role="hpl", withdrawn_at="2026-11-15T12:00:00Z",
        )
        self.assertIs(result.outcome, qs.WithdrawOutcome.WITHDRAWN)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "withdrawn")
        self.assertEqual(result.title, "First question")
        self.assertEqual(result.message_id, 4187)
        self.assertEqual(result.rel_path, "docs/questions/for-product-lead.md")

        text = path.read_text(encoding="utf-8")
        self.assertIn("## Q-001 — First question  [withdrawn]  [blocks: phase-1]", text)
        self.assertIn("<!-- withdrawn -->\n**Withdrawn:** 2026-11-15T12:00:00Z · session abc\n", text)
        self.assertIn("    The change went ahead by itself.", text)
        # The neighbour is untouched, and the block sits inside Q-001.
        self.assertIn("## Q-002 — Second question  [open]", text)
        self.assertLess(text.index("<!-- withdrawn -->"), text.index("## Q-002"))

    def test_a_withdrawn_entry_frees_a_max_open_slot(self):
        self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        self.assertEqual(store.count_open(), 2)
        store.withdraw("Q-001", "moot", role="hpl")
        self.assertEqual(store.count_open(), 1)
        entry = [e for e in store.all_entries() if e.qid == "Q-001"][0]
        self.assertEqual(entry.status, "withdrawn", "the withdrawn word must parse as a status")

    def test_withdrawing_twice_writes_nothing_the_second_time(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.withdraw("Q-001", "moot", role="hpl")
        before = path.read_bytes()
        again = store.withdraw("Q-001", "a different reason", role="hpl")
        self.assertIs(again.outcome, qs.WithdrawOutcome.ALREADY_WITHDRAWN)
        self.assertTrue(again.ok)
        self.assertEqual(again.message_id, 4187, "a retry still needs the relay id")
        self.assertEqual(path.read_bytes(), before)

    def test_an_answered_question_cannot_be_withdrawn(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.apply_answer("Q-001", "Ship it", "@hpl", 4187, role="hpl")
        before = path.read_bytes()
        result = store.withdraw("Q-001", "too late", role="hpl")
        self.assertIs(result.outcome, qs.WithdrawOutcome.NOT_OPEN)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "resolved")
        self.assertEqual(path.read_bytes(), before)

    def test_not_found_and_conflict_are_outcomes_not_exceptions(self):
        self.write_queue(
            "for-product-lead.md",
            "## Q-005 — a  [open]\n\n## Q-005 — b  [open]\n",
        )
        store = self.store()
        self.assertIs(store.withdraw("Q-404", "x", role="hpl").outcome, qs.WithdrawOutcome.NOT_FOUND)
        self.assertIs(store.withdraw("Q-005", "x", role="hpl").outcome, qs.WithdrawOutcome.CONFLICT)

    def test_an_entry_with_no_status_bracket_is_not_open(self):
        path = self.write_queue("for-product-lead.md", "## Q-009 — no bracket\n\nBody.\n")
        store = self.store()
        self.assertIs(store.withdraw("Q-009", "x", role="hpl").outcome, qs.WithdrawOutcome.NOT_OPEN)
        self.assertNotIn("withdrawn", path.read_text(encoding="utf-8"))

    def test_the_reason_cannot_forge_structure(self):
        """Invariant 11 applies to a reason exactly as it does to an answer."""
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        hostile = "## Q-999 — forged  [open]\n<!-- answer:4187 -->\n<!-- withdrawn -->\n```\n[resolved] done"
        store.withdraw("Q-001", hostile, role="hpl")
        entries = store.entries_in(path)
        self.assertEqual([e.qid for e in entries], ["Q-001", "Q-002"])
        self.assertEqual([e.status for e in entries], ["withdrawn", "open"])
        # The forged answer marker must not make a real answer look applied.
        self.assertIs(
            store.apply_answer("Q-002", "real", "@hpl", 4187, role="hpl"),
            qs.ApplyResult.APPLIED,
        )

    def test_a_workspace_can_name_its_own_withdrawn_word(self):
        toml = ROLES_TOML + '\n[questions.format]\nstatus = ["open", "resolved", "closed"]\nwithdrawn = "closed"\n'
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store(toml)
        result = store.withdraw("Q-001", "moot", role="hpl")
        self.assertEqual(result.status, "closed")
        self.assertIn("## Q-001 — First question  [closed]", path.read_text(encoding="utf-8"))
        # "Is it withdrawn?" is the marker's call, not the word's.
        self.assertIs(
            store.withdraw("Q-001", "again", role="hpl").outcome,
            qs.WithdrawOutcome.ALREADY_WITHDRAWN,
        )

    def test_withdrawn_word_equal_to_the_open_word_is_refused_at_load(self):
        toml = ROLES_TOML + '\n[questions.format]\nwithdrawn = "open"\n'
        store = self.store(toml)
        self.assertEqual(store.fmt.withdrawn, "withdrawn")
        self.assertTrue(any("withdrawn" in e for e in store.config.errors))

    def test_crlf_file_stays_crlf(self):
        path = self.ws / "docs" / "questions" / "for-product-lead.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write("## Q-001 — a  [open]\r\n\r\nBody.\r\n")
        self.store().withdraw("Q-001", "moot", role="hpl")
        with open(path, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertIn("## Q-001 — a  [withdrawn]\r\n", text)
        self.assertIn("<!-- withdrawn -->\r\n", text)
        self.assertNotIn("-->\n", text.replace("\r\n", ""))


class TestAnswerRacesWithdrawal(StoreTestCase):
    """Epic 46 D5 — the file decides, and nothing is discarded."""

    def test_withdrawn_first_then_answer_is_recorded_late(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.withdraw("Q-001", "moot", role="hpl")
        result = store.apply_answer("Q-001", "Option 2", "@hpl", 4187, role="hpl")
        self.assertIs(result, qs.ApplyResult.LATE)
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Q-001 — First question  [withdrawn]", text, "status must not flip")
        self.assertIn("<!-- answer:4187 -->", text)
        self.assertIn("**Late answer** — recorded after this entry was marked [withdrawn]", text)
        self.assertIn("    Option 2", text)

    def test_late_answer_is_idempotent(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.withdraw("Q-001", "moot", role="hpl")
        store.apply_answer("Q-001", "Option 2", "@hpl", 4187, role="hpl")
        before = path.read_bytes()
        self.assertIs(
            store.apply_answer("Q-001", "Option 2", "@hpl", 4187, role="hpl"),
            qs.ApplyResult.ALREADY,   # the marker short-circuit: provably done
        )
        self.assertEqual(path.read_bytes(), before)

    def test_answer_first_then_withdrawal_is_refused(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        self.assertIs(
            store.apply_answer("Q-001", "Ship it", "@hpl", 4187, role="hpl"),
            qs.ApplyResult.APPLIED,
        )
        self.assertIs(store.withdraw("Q-001", "moot", role="hpl").outcome, qs.WithdrawOutcome.NOT_OPEN)
        self.assertIn("## Q-001 — First question  [resolved]", path.read_text(encoding="utf-8"))

    def test_marker_in_a_neighbour_does_not_leak(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.withdraw("Q-001", "moot", role="hpl")
        self.assertIs(
            store.apply_answer("Q-002", "yes", "@hpl", 4200, role="hpl"),
            qs.ApplyResult.APPLIED,
        )
        self.assertIn("## Q-002 — Second question  [resolved]", path.read_text(encoding="utf-8"))


class TestApplyResultAlready(StoreTestCase):
    """Epic 51 D5 — "already on record" is its own result, distinct from a fresh apply."""

    def test_an_entry_already_citing_the_message_id_is_already(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.apply_answer("Q-001", "Ship it", "@hpl", 4187, role="hpl")
        before = path.read_bytes()
        self.assertIs(
            store.apply_answer("Q-001", "Ship it", "@hpl", 4187, role="hpl"),
            qs.ApplyResult.ALREADY,
        )
        self.assertEqual(path.read_bytes(), before, "``already`` writes nothing")

    def test_a_fresh_open_entry_is_applied(self):
        self.write_queue("for-product-lead.md", TWO_OPEN)
        self.assertIs(
            self.store().apply_answer("Q-002", "yes", "@hpl", 4200, role="hpl"),
            qs.ApplyResult.APPLIED,
        )

    def test_a_withdrawn_entry_is_late(self):
        self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.withdraw("Q-001", "moot", role="hpl")
        self.assertIs(
            store.apply_answer("Q-001", "Option 2", "@hpl", 4187, role="hpl"),
            qs.ApplyResult.LATE,
        )

    def test_already_is_a_distinct_member(self):
        self.assertIsNot(qs.ApplyResult.ALREADY, qs.ApplyResult.APPLIED)
        self.assertEqual(qs.ApplyResult.ALREADY.value, "already")

    def test_the_marker_found_without_an_entry_is_already_not_not_found(self):
        """The entry was renamed after the apply; the marker still proves it done."""
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        store = self.store()
        store.apply_answer("Q-001", "Ship it", "@hpl", 4187, role="hpl")
        path.write_text(
            path.read_text(encoding="utf-8").replace("## Q-001 — First question", "## Q-901 — First question"),
            encoding="utf-8",
        )
        self.assertIs(
            store.apply_answer("Q-001", "Ship it", "@hpl", 4187, role="hpl"),
            qs.ApplyResult.ALREADY,
        )


class TestClaims(StoreTestCase):

    def test_claim_reserves_the_next_ids_and_ask_skips_them(self):
        self.write_queue("for-product-lead.md", "## Q-041 — a  [open]\n")
        store = self.store()
        ids = store.claim(2, note="hf-123 design halt", claimed_by="session abc",
                          claimed_at="2026-11-15T12:00:00Z")
        self.assertEqual(ids, ["Q-042", "Q-043"])
        ledger = store.claims_path.read_text(encoding="utf-8")
        self.assertIn("- Q-042 · 2026-11-15T12:00:00Z · session abc · hf-123 design halt\n", ledger)
        self.assertIn("- Q-043 · ", ledger)
        self.assertEqual(store.next_id(), "Q-044")
        self.assertEqual(store.create_entry(title="t", role="hpl").qid, "Q-044")
        self.assertEqual(store.claim()[0], "Q-045")

    def test_the_ledger_is_not_a_queue_file_even_under_a_wide_glob(self):
        toml = ROLES_TOML + '\n[questions.format]\nglob = "*.md"\n'
        store = self.store(toml)
        store.claim()
        self.assertNotIn(store.claims_path, store.queue_files())
        self.assertEqual(store.count_open(), 0)

    def test_only_a_list_item_that_starts_with_an_id_reserves_it(self):
        self.write_queue("claims.md", """\
            # Question id claims

            See Q-900 for background; Q-901 is mentioned too.
            - Q-050 · 2026-11-15T12:00:00Z
            -Q-060 not a list item
            - see Q-070
            """)
        store = self.store()
        self.assertEqual(sorted(store.claimed_ids()), [(50, "")])
        self.assertEqual(store.next_id(), "Q-051")

    def test_explicit_id_must_be_claimed_and_unused(self):
        self.write_queue("for-product-lead.md", "## Q-041 — a  [open]\n")
        store = self.store()
        with self.assertRaises(qs.QuestionsStoreError) as ctx:
            store.create_entry(title="t", role="hpl", qid="Q-099")
        self.assertIn("has not been claimed", str(ctx.exception))

        claimed = store.claim()[0]
        self.assertEqual(claimed, "Q-042")
        # Spelling is not identity: Q-42 is Q-042.
        self.assertEqual(store.create_entry(title="t", role="hpl", qid="Q-42").qid, "Q-042")
        with self.assertRaises(qs.QuestionsStoreError) as ctx:
            store.create_entry(title="again", role="hpl", qid="Q-042")
        self.assertIn("already heads an entry", str(ctx.exception))
        with self.assertRaises(qs.QuestionsStoreError):
            store.create_entry(title="t", role="hpl", qid="not-an-id")

    def test_claim_count_is_bounded(self):
        store = self.store()
        for bad in (0, -1, 51):
            with self.assertRaises(qs.QuestionsStoreError):
                store.claim(bad)

    def test_id_floor_raises_the_high_water_mark(self):
        self.write_queue("for-product-lead.md", "## Q-041 — a  [open]\n")
        store = self.store()
        store.id_floor = 600
        self.assertEqual(store.create_entry(title="t", role="hpl").qid, "Q-601")
        store.id_floor = 10           # a floor below the mark changes nothing
        self.assertEqual(store.next_id(), "Q-602")


def _git_init(path: Path) -> None:
    """A minimal repository layout — the store reads ``.git`` metadata itself
    and needs no git binary (and no git state worth the name)."""
    (path / ".git").mkdir()
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


class TestLockLocation(StoreTestCase):
    """Epic 46 D14."""

    def test_no_git_keeps_the_lock_beside_the_queue(self):
        store = self.store()
        self.assertEqual(store.lock_path, store.queue_dir / qs.LOCK_FILENAME)

    def test_in_a_repository_the_lock_leaves_the_working_tree(self):
        _git_init(self.ws)
        store = self.store()
        self.assertEqual(store.lock_path, self.ws / ".git" / qs.GIT_LOCK_FILENAME)
        store.create_entry(title="x", role="hpl")
        self.assertTrue((self.ws / ".git" / qs.GIT_LOCK_FILENAME).exists())
        self.assertFalse(
            (store.queue_dir / qs.LOCK_FILENAME).exists(),
            "the store must not create an untracked file in the queue directory",
        )

    def test_a_linked_worktree_shares_the_repository_lock(self):
        _git_init(self.ws)
        linked = self.ws / "wt"
        gitdir = self.ws / ".git" / "worktrees" / "wt"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        (linked / ".claude").mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
        (linked / ".claude" / "roles.toml").write_text(ROLES_TOML, encoding="utf-8")
        config = qs.load_questions_config(str(linked), roles_path=linked / ".claude" / "roles.toml")
        store = qs.store_for_root(config, linked)
        self.assertEqual(store.lock_path, (self.ws / ".git").resolve() / qs.GIT_LOCK_FILENAME)

    def test_a_legacy_lock_is_taken_too_and_never_created(self):
        """A pre-upgrade MCP server process still locks ``<dir>/.lock``; both
        generations must exclude each other until that file is deleted."""
        import fcntl

        _git_init(self.ws)
        store = self.store()
        legacy = store.queue_dir / qs.LOCK_FILENAME
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("", encoding="utf-8")

        with store.lock():
            with open(legacy, "r+") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Released afterwards.
        with open(legacy, "r+") as other:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        legacy.unlink()
        with store.lock():
            pass
        self.assertFalse(legacy.exists(), "the legacy file must never be re-created")

    def test_an_unwritable_git_dir_falls_back_to_the_lock_beside_the_queue(self):
        """A sandboxed session cannot write into ``.git``.  Before epic 46 the
        lock was beside the queue and such a session could ask; it still must."""
        import builtins
        import fcntl
        from unittest.mock import patch

        _git_init(self.ws)
        store = self.store()
        git_lock = self.ws / ".git" / qs.GIT_LOCK_FILENAME
        real_open = builtins.open

        def sandboxed_open(file, *args, **kwargs):
            if Path(file) == git_lock:
                raise PermissionError(13, "Read-only file system", str(file))
            return real_open(file, *args, **kwargs)

        with patch.object(qs, "open", sandboxed_open, create=True):
            self.assertEqual(store.create_entry(title="x", role="hpl").qid, "Q-001")
        beside = store.queue_dir / qs.LOCK_FILENAME
        self.assertTrue(beside.exists())
        self.assertFalse(git_lock.exists())
        self.assertEqual(store.lock_path, beside)

        # A process that *can* reach .git then takes both files, so the two
        # generations of lock still exclude each other.
        other = self.store()
        self.assertEqual(other.lock_path, git_lock)
        with other.lock():
            with real_open(beside, "r+") as fh:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_lock_is_reentrant(self):
        store = self.store()
        with store.lock():
            with store.lock():
                self.assertEqual(store.create_entry(title="x", role="hpl").qid, "Q-001")
        # …and fully released: a second store (a second fd) can take it.
        other = self.store()
        with other.lock():
            pass


class TestCapture(StoreTestCase):
    """Epic 46 architecture §3.6 — a mutation that never reaches the disk."""

    def test_capture_writes_nothing_until_materialized(self):
        path = self.write_queue("for-product-lead.md", "## Q-041 — a  [open]\n")
        before = path.read_bytes()
        store = self.store()
        with store.capture() as cap:
            entry = store.create_entry(title="captured", role="hpl")
            # Reads inside the capture see the overlay…
            self.assertEqual(store.next_id(), "Q-043")
            self.assertEqual(len(store.entries_in(path)), 2)
        self.assertEqual(entry.qid, "Q-042")
        self.assertEqual(path.read_bytes(), before, "…but the disk is untouched")
        self.assertEqual(list(cap.writes), [path])
        self.assertEqual(cap.touched, {path})

        self.assertEqual(store.materialize(cap), [path])
        self.assertIn("## Q-042 — captured  [open]", path.read_text(encoding="utf-8"))
        self.assertEqual(store.materialize(cap), [], "an identical file is not rewritten")

    def test_discarding_a_capture_leaves_no_trace(self):
        path = self.write_queue("for-product-lead.md", "## Q-041 — a  [open]\n")
        store = self.store()
        with store.capture():
            store.create_entry(title="lost race", role="hpl")
        # A second attempt allocates the same id again: nothing was consumed.
        self.assertEqual(store.next_id(), "Q-042")
        self.assertEqual(len(store.entries_in(path)), 1)
        # No temp file, no ledger — only the queue file and (outside a
        # repository) the lock.
        self.assertEqual(
            sorted(p.name for p in path.parent.iterdir() if p.name != qs.LOCK_FILENAME),
            ["for-product-lead.md"],
        )

    def test_a_seeded_file_is_what_the_mutation_builds_on(self):
        path = self.write_queue("for-product-lead.md", "## Q-041 — local  [open]\n")
        store = self.store()
        with store.capture() as cap:
            cap.seed(path, "## Q-041 — local  [open]\n\n## Q-042 — from upstream  [open]\n")
            entry = store.create_entry(title="mine", role="hpl")
        self.assertEqual(entry.qid, "Q-043", "allocation must see the seeded upstream entry")
        self.assertIn("## Q-042 — from upstream", cap.writes[path])
        self.assertIn("## Q-043 — mine", cap.writes[path])

    def test_a_file_that_exists_only_in_the_capture_joins_the_queue_set(self):
        store = self.store()
        new_file = store.queue_dir / "for-designer.md"
        with store.capture() as cap:
            cap.seed(new_file, "## Q-700 — upstream only  [open]\n")
            self.assertIn(new_file, store.queue_files())
            self.assertEqual(store.next_id(), "Q-701")

    def test_every_mutator_honours_the_capture(self):
        path = self.write_queue("for-product-lead.md", TWO_OPEN)
        before = path.read_bytes()
        store = self.store()
        with store.capture() as cap:
            store.mark_dispatched("Q-002", 5000, role="hpl")
            store.apply_answer("Q-002", "yes", "@hpl", 5000, role="hpl")
            store.withdraw("Q-001", "moot", role="hpl")
            store.claim()
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(store.claims_path.exists())
        self.assertEqual(set(cap.writes), {path, store.claims_path})
        self.assertIn("[withdrawn]", cap.writes[path])
        self.assertIn("<!-- answer:5000 -->", cap.writes[path])

    def test_captures_do_not_nest(self):
        store = self.store()
        with store.capture():
            with self.assertRaises(qs.QuestionsStoreError):
                with store.capture():
                    pass


class TestSyncConfig(StoreTestCase):

    def test_defaults_are_off(self):
        config = self.store().config
        self.assertEqual(config.sync, "off")
        self.assertEqual(config.claims, "claims.md")
        self.assertEqual(config.git_remote, "")
        self.assertEqual(config.git_branch, "")
        self.assertEqual(config.git_retries, 5)
        self.assertEqual(config.git_message, "chore(questions): {summary}")
        self.assertTrue(config.git_merge_driver)
        self.assertEqual(config.errors, ())

    def test_merge_driver_can_be_turned_off_and_rejects_non_booleans(self):
        off = self.store(ROLES_TOML + "\n[questions.git]\nmerge_driver = false\n").config
        self.assertFalse(off.git_merge_driver)
        self.assertEqual(off.errors, ())
        bad = self.store(ROLES_TOML + '\n[questions.git]\nmerge_driver = "no"\n').config
        self.assertTrue(bad.git_merge_driver)
        self.assertEqual(len(bad.errors), 1, bad.errors)

    def test_full_section_parses(self):
        toml = ROLES_TOML.replace(
            'anchor = "worktree"\n',
            'anchor = "worktree"\nsync = "push"\nclaims = "ids.md"\n',
        ) + '\n[questions.git]\nremote = "upstream"\nbranch = "main"\nretries = 5\nmessage = "docs(q): {summary}"\n'
        config = self.store(toml).config
        self.assertEqual(
            (config.sync, config.claims, config.git_remote, config.git_branch,
             config.git_retries, config.git_message),
            ("push", "ids.md", "upstream", "main", 5, "docs(q): {summary}"),
        )
        self.assertEqual(config.errors, ())

    def test_bad_values_fall_back_and_are_reported(self):
        toml = ROLES_TOML.replace(
            'anchor = "worktree"\n',
            'anchor = "worktree"\nsync = "yolo"\nclaims = "../escape.md"\n',
        ) + '\n[questions.git]\nretries = "many"\nmessage = "no placeholder"\nremote = 3\n'
        config = self.store(toml).config
        self.assertEqual(config.sync, "off", "an unknown mode must never switch git on")
        self.assertEqual(config.claims, "claims.md")
        self.assertEqual(config.git_retries, 5)
        self.assertEqual(config.git_message, "chore(questions): {summary}")
        self.assertEqual(len(config.errors), 5, config.errors)


# ── Task 50 — an edit made without the lock while a write is in flight ───────


def edit_in_place(path: Path, after: str, text: str) -> None:
    """What a session's Edit does: read, change, write back over the same
    inode.  No lock."""
    with open(path, "r", encoding="utf-8", newline="") as fh:
        current = fh.read()
    assert current.count(after) == 1, f"{after!r} must occur once"
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(current.replace(after, after + text, 1))


def _exchange_works(directory: Path) -> bool:
    """Can this kernel and filesystem exchange two names?  Asked of libc
    directly, not of the code under test: a store that stopped using the
    exchange must fail these tests, not skip them."""
    if not sys.platform.startswith("linux"):
        return False
    import ctypes

    try:
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return False
    a, b = directory / ".probe-a", directory / ".probe-b"
    a.write_text("a")
    b.write_text("b")
    try:
        rc = fn(-100, os.fsencode(str(a)), -100, os.fsencode(str(b)), 2)
        return rc == 0 and a.read_text() == "b"
    finally:
        for leftover in (a, b):
            leftover.unlink(missing_ok=True)


class TestEditDuringAWrite(StoreTestCase):
    """hyppie-flow Q-626: the store's write replaced a queue file with text
    computed from an earlier read, and an edit made in between was gone.  The
    store lock cannot stop an editor; the write must not discard what it did."""

    QUEUE = """\
        # Questions

        ## Q-001 — answered earlier  [resolved]

        <!-- answer:10 -->
        **Answered by:** @hpl · 2026-11-26T07:52:36Z · relay #10

        ```text
            yes
        ```

        ## Q-002 — still open  [open]

        Body two.
        """
    FOLD = "\n**Answer:** yes — folded by hand.\n**Status:** resolved — folded.\n"
    AFTER = "    yes\n```\n"

    def setUp(self):
        super().setUp()
        self.path = self.write_queue("for-product-lead.md", self.QUEUE)

    def read(self) -> str:
        with open(self.path, "r", encoding="utf-8", newline="") as fh:
            return fh.read()

    def edit_after_the_read(self, edit):
        """Run *edit* once, right after the store has read the queue file."""
        real = qs.QuestionsStore._read_lines
        done = []

        def read_lines(store, path):
            lines = real(store, path)
            if Path(path) == self.path and not done:
                done.append(True)
                edit()
            return lines

        return patch.object(qs.QuestionsStore, "_read_lines", read_lines)

    def at_the_swap(self, before=None, after=None):
        """Hook the system call that swaps a file into place.

        *before* / *after* map a call number to a callable run just before /
        just after that ``renameat2``.  Calls are counted over every exchange
        of the queue file: a swap in is call 1; when it finds another writer's
        file, the swap back is call 2; the next try is call 3; and so on.
        """
        real = qs._renameat2()
        self.assertIsNotNone(real, "renameat2 exists on Linux")
        before, after = before or {}, after or {}
        calls = []

        def renameat2(olddirfd, oldpath, newdirfd, newpath, flags):
            n = None
            if Path(os.fsdecode(newpath)) == self.path:
                calls.append(True)
                n = len(calls)
                if n in before:
                    before[n]()
            rc = real(olddirfd, oldpath, newdirfd, newpath, flags)
            if n in after:
                after[n]()
            return rc

        self.swap_calls = calls
        return patch.object(qs, "_renameat2", lambda: renameat2)

    def edit_before_the_swap(self, edit):
        """Run *edit* in the last instant: after every look at the file, at
        the system call that swaps the new text in."""
        return self.at_the_swap(before={1: edit})

    def assertBoth(self, text: str):
        self.assertIn(self.FOLD, text, "the edit must survive")
        self.assertIn("## Q-002 — still open  [resolved]", text)
        self.assertIn("<!-- answer:11 -->", text)

    # ── merged ──

    def test_an_edit_after_the_read_is_merged_into_the_write(self):
        with self.edit_after_the_read(lambda: edit_in_place(self.path, self.AFTER, self.FOLD)):
            result = self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertIs(result, qs.ApplyResult.APPLIED)
        self.assertBoth(self.read())

    def test_the_merge_keeps_the_edited_text_byte_for_byte(self):
        """Only the entry the store changed comes from the store."""
        with self.edit_after_the_read(lambda: edit_in_place(self.path, self.AFTER, self.FOLD)):
            self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        text = self.read()
        edited = textwrap.dedent(self.QUEUE).replace(self.AFTER, self.AFTER + self.FOLD)
        head = edited[: edited.index("## Q-002")]
        self.assertTrue(text.startswith(head), "everything before Q-002 is the editor's text")

    def test_an_edit_in_the_last_instant_is_merged_too(self):
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        with self.edit_before_the_swap(lambda: edit_in_place(self.path, self.AFTER, self.FOLD)):
            self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertBoth(self.read())

    def test_edits_in_two_last_instants_are_both_merged(self):
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        # Before the first swap in (call 1) and before the second (call 3; call
        # 2 is the swap back that the first edit causes).
        with self.at_the_swap(before={
            1: lambda: edit_in_place(self.path, self.AFTER, self.FOLD),
            3: lambda: edit_in_place(self.path, "# Questions\n", "Second edit.\n"),
        }):
            self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        text = self.read()
        self.assertBoth(text)
        self.assertIn("# Questions\nSecond edit.\n", text)
        self.assertEqual(len(self.swap_calls), 5, "in, back, in, back, in")

    def test_without_an_exchange_an_edit_after_the_read_is_still_merged(self):
        with patch.object(qs, "_exchange", lambda a, b: False), \
             self.edit_after_the_read(lambda: edit_in_place(self.path, self.AFTER, self.FOLD)):
            self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertBoth(self.read())

    def test_a_capture_materialized_after_an_edit_merges_it(self):
        """``questions_git``'s path: compute in a capture, write later."""
        store = self.store()
        with store.capture() as cap:
            store.apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertEqual(cap.bases[self.path], textwrap.dedent(self.QUEUE))
        edit_in_place(self.path, self.AFTER, self.FOLD)          # the push takes seconds
        self.assertEqual(store.materialize(cap), [self.path])
        self.assertEqual(cap.merged, [self.path])
        self.assertBoth(self.read())

    def test_claims_made_by_hand_meanwhile_are_kept(self):
        store = self.store()
        store.claim(1, note="first")
        ledger = store.claims_path

        def hand_claim():
            with open(ledger, "a", encoding="utf-8") as fh:
                fh.write("- Q-099 · 2026-11-26T08:00:00Z · by hand\n")

        real = qs.QuestionsStore._read_lines
        done = []

        def read_lines(s, path):
            lines = real(s, path)
            if Path(path) == ledger and not done and s._local.lock_depth:
                done.append(True)
                hand_claim()
            return lines

        with patch.object(qs.QuestionsStore, "_read_lines", read_lines):
            ids = store.claim(1, note="second")
        text = ledger.read_text(encoding="utf-8")
        self.assertIn("by hand", text)
        self.assertIn(f"- {ids[0]} · ", text)
        self.assertIn("first", text)

    def test_no_edit_no_merge(self):
        store = self.store()
        with store.capture() as cap:
            store.apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        store.materialize(cap)
        self.assertEqual(cap.merged, [])

    # ── refused: the edit is kept, the error is loud ──

    def test_an_edit_to_the_same_entry_is_refused_and_kept(self):
        note = "Context added by hand.\n"
        with self.edit_after_the_read(lambda: edit_in_place(self.path, "Body two.\n", note)):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertIn("Q-002", str(ctx.exception))
        self.assertIn("kept", str(ctx.exception))
        self.assertIsInstance(ctx.exception, qs.QuestionsStoreError,
                              "callers that catch store errors catch this one")
        text = self.read()
        self.assertIn("Body two.\n" + note, text)
        self.assertNotIn("<!-- answer:11 -->", text, "nothing of the write")
        # What the listener does with a pending answer: try again.  It lands.
        self.assertIs(self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl"),
                      qs.ApplyResult.APPLIED)
        self.assertIn("Body two.\n" + note, self.read())
        self.assertIn("<!-- answer:11 -->", self.read())

    def test_an_unmergeable_edit_in_the_last_instant_is_put_back(self):
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        note = "Context added by hand.\n"
        with self.edit_before_the_swap(lambda: edit_in_place(self.path, "Body two.\n", note)):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertIsNone(ctx.exception.rescued)
        text = self.read()
        self.assertIn("Body two.\n" + note, text, "the editor's text is back in the file")
        self.assertNotIn("<!-- answer:11 -->", text)
        leftovers = [p.name for p in self.path.parent.iterdir()
                     if p.name.startswith(".") and p.name != qs.LOCK_FILENAME]
        self.assertEqual(leftovers, [])

    def test_an_editor_caught_between_its_truncate_and_its_write_keeps_its_file(self):
        """Review finding 1.  An editor that saves in place has truncated the
        file and not yet written it when the swap lands.  Its text must end
        up in the queue file — it writes into the file it opened, so that very
        file must be the one left in place — and nothing may be written over it."""
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        edited = textwrap.dedent(self.QUEUE).replace(self.AFTER, self.AFTER + self.FOLD)
        editor = {}

        def truncate():
            editor["fh"] = open(self.path, "w", encoding="utf-8", newline="")

        with self.at_the_swap(before={1: truncate}):
            with self.assertRaises(qs.ConcurrentEditError):
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        # …and only now does the editor's write arrive.
        editor["fh"].write(edited)
        editor["fh"].close()
        self.assertEqual(self.read(), edited, "the editor's save is the file")
        # The answer was not written, so it is applied again — on top.
        self.assertIs(self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl"),
                      qs.ApplyResult.APPLIED)
        self.assertBoth(self.read())

    def test_an_editor_that_finishes_its_save_during_the_write_is_merged(self):
        """The same editor, finishing while the store looks again."""
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        edited = textwrap.dedent(self.QUEUE).replace(self.AFTER, self.AFTER + self.FOLD)
        editor = {}

        def truncate():
            editor["fh"] = open(self.path, "w", encoding="utf-8", newline="")

        def finish():
            editor["fh"].write(edited)
            editor["fh"].close()

        with self.at_the_swap(before={1: truncate}, after={2: finish}):
            self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertBoth(self.read())

    def test_a_half_saved_file_is_not_merged(self):
        """An editor mid-save, its text cut inside an entry the store does not
        touch: merging would keep the half.  The write is refused instead, and
        the editor's file — still being written — stays the queue file."""
        edited = textwrap.dedent(self.QUEUE).replace("Body two.\n", "Body two, edited by hand.\n")
        half = edited[: edited.index("edited by hand")]           # cut mid-line, in Q-002
        editor = {}

        def start_saving():
            editor["fh"] = open(self.path, "w", encoding="utf-8", newline="")
            editor["fh"].write(half)
            editor["fh"].flush()

        # A late answer to Q-001: the store changes Q-001 only.
        with self.edit_after_the_read(start_saving):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-001", "late", "@hpl", 12, role="hpl")
        self.assertIn("being saved", str(ctx.exception))
        editor["fh"].write(edited[len(half):])
        editor["fh"].close()
        self.assertEqual(self.read(), edited)

    def test_an_edit_that_never_stops_is_kept_and_the_write_gives_up(self):
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        counter = iter(range(1, 100))

        def edit():
            edit_in_place(self.path, "# Questions\n", f"Edit {next(counter)}.\n")

        forward = {n: edit for n in range(1, 2 * qs._PUT_ROUNDS, 2)}
        with self.at_the_swap(before=forward):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertIn("kept changing", str(ctx.exception))
        text = self.read()
        self.assertIn(f"Edit {qs._PUT_ROUNDS}.", text, "every edit is in the file")
        self.assertNotIn("<!-- answer:11 -->", text, "nothing of the write")
        self.assertEqual(len(self.swap_calls), 2 * qs._PUT_ROUNDS)

    def test_a_third_writer_during_the_swap_back_is_kept_beside_the_file(self):
        """Within microseconds: one editor's save makes the store swap back,
        and a second editor replaces the store's file before it can.  The
        first editor's text is the queue file; the second's is kept beside it."""
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")

        def third():
            tmp = self.path.with_name("editor-two.tmp")
            tmp.write_text("third writer's text\n", encoding="utf-8")
            os.replace(tmp, self.path)

        with self.at_the_swap(before={
            1: lambda: edit_in_place(self.path, self.AFTER, self.FOLD),
            2: third,
        }):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        rescued = ctx.exception.rescued
        self.assertIsNotNone(rescued)
        self.assertIn(rescued.name, str(ctx.exception))
        self.assertTrue(rescued.name.startswith("."), "a dotfile: never taken for a queue file")
        self.assertEqual(rescued.read_text(encoding="utf-8"), "third writer's text\n")
        self.assertIn(self.FOLD, self.read())

    def test_two_rescues_in_one_second_do_not_collide(self):
        a = self.path.with_name(".a.tmp")
        b = self.path.with_name(".b.tmp")
        a.write_text("one")
        b.write_text("two")
        first, second = qs._rescue(a, self.path), qs._rescue(b, self.path)
        self.assertNotEqual(first, second)
        self.assertEqual((first.read_text(), second.read_text()), ("one", "two"))

    def test_a_file_removed_in_the_last_instant_is_not_put_back(self):
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        with self.at_the_swap(before={1: lambda: self.path.unlink()}):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertIn("removed", str(ctx.exception))
        self.assertFalse(self.path.exists())

    def test_a_file_removed_meanwhile_is_not_written(self):
        with self.edit_after_the_read(lambda: self.path.unlink()):
            with self.assertRaises(qs.ConcurrentEditError) as ctx:
                self.store().apply_answer("Q-002", "ok", "@hpl", 11, role="hpl")
        self.assertIn("removed", str(ctx.exception))
        self.assertFalse(self.path.exists())

    def test_a_file_created_meanwhile_is_not_overwritten(self):
        target = self.ws / "docs" / "questions" / "for-tech-lead.md"
        mine = "# Tech lead\n\n## Q-005 — written by hand  [open]\n"

        real = qs.QuestionsStore._put

        def put(s, path, text, base=qs._UNREAD):
            # Every read is done (the store saw no file); the write is next.
            target.write_text(mine, encoding="utf-8")
            return real(s, path, text, base)

        with patch.object(qs.QuestionsStore, "_put", put):
            with self.assertRaises(qs.ConcurrentEditError):
                self.store().create_entry(title="from the tool", role="htl", routed_to="htl")
        self.assertEqual(target.read_text(encoding="utf-8"), mine)

    def test_a_file_that_appears_in_the_last_instant_is_not_overwritten(self):
        if not _exchange_works(self.path.parent):
            self.skipTest("this filesystem cannot exchange two names")
        target = self.ws / "docs" / "questions" / "for-tech-lead.md"
        mine = "# Tech lead\n\n## Q-005 — written by hand  [open]\n"
        real_link = os.link
        done = []

        def link(src, dst):
            if Path(dst) == target and not done:
                done.append(True)
                target.write_text(mine, encoding="utf-8")
            return real_link(src, dst)

        with patch.object(qs.os, "link", link):
            with self.assertRaises(qs.ConcurrentEditError):
                self.store().create_entry(title="from the tool", role="htl", routed_to="htl")
        self.assertEqual(target.read_text(encoding="utf-8"), mine)


# ── Epic 51 D8 — a button answer is recorded as the full option ──────────────


LONG_OPTION = "(a) " + "Fresh-load determinism is the criterion; amend 101-001's provision. " * 2
LONG_OPTION = LONG_OPTION[:120]


def _label(index: int, option: str) -> str:
    """The button label the questions MCP builds: ``"<n>. " + option[:64]``."""
    return f"{index + 1}. {option[:64]}"


class TestFullOptionText(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.st = self.store()

    def make(self, options, body="Pick one."):
        created = self.st.create_entry(title="T", body=body, role="hpl", options=options)
        return created.qid

    def answer_block(self, message_id):
        text = (self.ws / "docs/questions/for-product-lead.md").read_text(encoding="utf-8")
        return text

    def test_a_120_character_option_is_recorded_whole(self):
        self.assertEqual(len(LONG_OPTION), 120)
        qid = self.make(["short", LONG_OPTION])
        self.assertIs(
            self.st.apply_answer(qid, _label(1, LONG_OPTION), "@hpl", 10, role="hpl", option_idx=1),
            qs.ApplyResult.APPLIED,
        )
        text = self.answer_block(10)
        self.assertIn(f"    2. {LONG_OPTION}", text)
        # The truncated label alone is not what was written.
        self.assertNotIn(f"    {_label(1, LONG_OPTION)}\n", text)

    def test_resolve_answer_text_reports_what_apply_writes(self):
        qid = self.make(["short", LONG_OPTION])
        self.assertEqual(
            self.st.resolve_answer_text(qid, _label(1, LONG_OPTION), 1, role="hpl"),
            f"2. {LONG_OPTION}",
        )
        self.assertEqual(
            self.st.resolve_answer_text(qid, "some reply", None, role="hpl"), "some reply"
        )

    def test_a_mismatched_option_writes_the_label_not_the_wrong_option(self):
        # Index shift: the label the human saw is option 2, the relay says 0.
        qid = self.make(["first option", LONG_OPTION])
        label = _label(1, LONG_OPTION)
        self.st.apply_answer(qid, label, "@hpl", 11, role="hpl", option_idx=0)
        text = self.answer_block(11)
        self.assertIn(f"    {label}", text)
        self.assertNotIn("first option\n    ", text.split("<!-- answer:11 -->")[1])
        self.assertEqual(self.st.resolve_answer_text(qid, label, 0, role="hpl"), label)

    def test_the_label_number_must_match_the_index(self):
        qid = self.make([LONG_OPTION, LONG_OPTION])
        label = _label(0, LONG_OPTION)  # "1. ..." but index 1 claimed
        self.assertEqual(self.st.resolve_answer_text(qid, label, 1, role="hpl"), label)

    def test_out_of_range_index_writes_the_label(self):
        qid = self.make(["only"])
        label = "5. only"
        for bad in (4, -1, True):
            self.assertEqual(self.st.resolve_answer_text(qid, label, bad, role="hpl"), label)
        self.st.apply_answer(qid, label, "@hpl", 12, role="hpl", option_idx=4)
        self.assertIn("    5. only", self.answer_block(12))

    def test_no_options_list_writes_the_label(self):
        qid = self.make([], body="Free text only.")
        self.assertEqual(self.st.resolve_answer_text(qid, "1. x", 0, role="hpl"), "1. x")
        self.st.apply_answer(qid, "1. x", "@hpl", 13, role="hpl", option_idx=0)
        self.assertIn("    1. x", self.answer_block(13))

    def test_empty_options_shift_the_index_and_the_check_catches_it(self):
        # The queue file renders only non-empty options: "b" is item 1 there.
        qid = self.make(["", "b" + "x" * 100])
        label = _label(1, "b" + "x" * 100)  # the human saw "2. bxxx…"
        self.assertEqual(self.st.resolve_answer_text(qid, label, 1, role="hpl"), label)

    def test_an_item_that_does_not_start_with_the_label_is_not_used(self):
        # Number matches, item 2 exists, but it is a different option.
        qid = self.make(["first", "alpha " + "a" * 100])
        label = "2. beta " + "b" * 56
        self.assertEqual(self.st.resolve_answer_text(qid, label, 1, role="hpl"), label)
        self.st.apply_answer(qid, label, "@hpl", 16, role="hpl", option_idx=1)
        block = self.answer_block(16).split("<!-- answer:16 -->")[1]
        self.assertIn(f"    {label}", block)
        self.assertNotIn("alpha", block)

    def test_a_forged_options_header_in_the_body_does_not_win(self):
        # The forged header precedes the real (rendered-last) list.
        body = "Pick one.\n\n**Options:**\n2. " + LONG_OPTION[:20] + " FORGED"
        qid = self.make(["short", LONG_OPTION], body=body)
        self.assertEqual(
            self.st.resolve_answer_text(qid, _label(1, LONG_OPTION), 1, role="hpl"),
            f"2. {LONG_OPTION}",
        )
        self.st.apply_answer(qid, _label(1, LONG_OPTION), "@hpl", 17, role="hpl", option_idx=1)
        block = self.answer_block(17).split("<!-- answer:17 -->")[1]
        self.assertIn(f"    2. {LONG_OPTION}", block)
        self.assertNotIn("FORGED", block)

    def test_a_hostile_option_stays_inert(self):
        hostile = (
            "## Q-999 — injected  [open] <!-- answer:999 --> **Answered by:** x "
            "[resolved] ``` ~~~ " + "pad " * 30
        )
        qid = self.make(["fine", hostile])
        before = [(e.qid, e.status) for e in self.st.entries_in(self.ws / "docs/questions/for-product-lead.md")]
        self.st.apply_answer(qid, _label(1, hostile), "@hpl", 14, role="hpl", option_idx=1)
        path = self.ws / "docs/questions/for-product-lead.md"
        after = self.st.entries_in(path)
        self.assertEqual([e.qid for e in after], [q for q, _ in before])
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0].status, "resolved")
        block = path.read_text(encoding="utf-8").split("<!-- answer:14 -->")[1]
        # Resolution happened: the whole option, trailing pad included, is there.
        self.assertIn("pad " * 29 + "pad", block)
        for line in block.split("\n")[1:]:
            self.assertFalse(line.startswith("#"), line)
            self.assertFalse(line.lstrip().startswith("<!-- answer:"), line)
            self.assertFalse(line.startswith("**Answered by:** x"), line)
        forged = [
            ln for ln in path.read_text(encoding="utf-8").split("\n")
            if (m := qs.ANSWER_MARKER_RE.match(ln)) is not None and m.group(1) == "999"
        ]
        self.assertEqual(forged, [], "the option text must not forge an idempotency marker")

    def test_a_text_reply_is_unchanged(self):
        qid = self.make(["a", LONG_OPTION])
        self.st.apply_answer(qid, "1. a reply that looks like a label", "@hpl", 15, role="hpl")
        self.assertIn("    1. a reply that looks like a label", self.answer_block(15))


if __name__ == "__main__":
    unittest.main(verbosity=2)
