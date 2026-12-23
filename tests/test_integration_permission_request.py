#!/usr/bin/env python3
"""
Integration Tests: PermissionRequest Hook

Tests the PermissionRequest hook output mapping and verifies that the
Telegram helpers route through RelayClient (Phase 4 of task 08).
"""

import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent / ".claude" / "hooks"))

from permission_request_hook import (  # noqa: E402
    build_output_decision,
    get_wait_before_telegram,
    get_workspace_name,
    WAIT_BEFORE_TELEGRAM,
    _auto_deny_output,
    _record_auto_deny,
)
import permission_request_hook  # noqa: E402
from permission_state_store import (  # noqa: E402
    PermissionRequest,
    RequestState,
    RESOLUTION_SOURCE_BYPASS,
    RESOLUTION_SOURCE_TELEGRAM,
    create_request,
    get_request,
)


def _make_request(**overrides):
    base = dict(
        request_id="test-id",
        session_id="test-session",
        cwd="/test",
        tool_name="Bash",
        tool_input={"command": "ls"},
        permission_suggestions=["Bash(ls:*)"],
        state="pending",
        created_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-01T00:00:00Z",
        expires_at="2024-01-01T00:05:00Z",
    )
    base.update(overrides)
    return PermissionRequest(**base)


class TestBuildOutputDecision(unittest.TestCase):
    """Decision -> hook output mapping (transport-agnostic)."""

    def test_allow(self):
        out = build_output_decision({"action": "allow"}, _make_request())
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "allow")

    def test_deny(self):
        out = build_output_decision({"action": "deny"}, _make_request())
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertNotIn("interrupt", out["hookSpecificOutput"]["decision"])

    def test_stop(self):
        out = build_output_decision({"action": "stop"}, _make_request())
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertTrue(out["hookSpecificOutput"]["decision"]["interrupt"])

    def test_yolo(self):
        req = _make_request()
        with patch("permission_request_hook.session_yolo_store.enable") as mock_enable:
            out = build_output_decision({"action": "yolo"}, req)
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "allow")
        mock_enable.assert_called_once_with(req.session_id)

    def test_yolo_carries_setmode_bypass_permissions(self):
        """40-03 (b): the tap promotes the session to the native mode.

        The allow decision must carry exactly the ``setMode`` update the
        harness documents — a session-scoped move to ``bypassPermissions``.
        Without it the terminal's indicator keeps saying "manual mode" while
        the store flag auto-allows.
        """
        req = _make_request()
        with patch("permission_request_hook.session_yolo_store.enable"):
            out = build_output_decision({"action": "yolo"}, req)
        self.assertEqual(
            out["hookSpecificOutput"]["decision"]["updatedPermissions"],
            [{"type": "setMode",
              "mode": "bypassPermissions",
              "destination": "session"}],
        )

    def test_yolo_payload_survives_json_roundtrip(self):
        """The exact JSON the hook prints to stdout, round-tripped."""
        req = _make_request()
        with patch("permission_request_hook.session_yolo_store.enable"):
            out = build_output_decision({"action": "yolo"}, req)
        emitted = json.loads(json.dumps(out))
        self.assertEqual(emitted, {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {
                    "behavior": "allow",
                    "updatedPermissions": [
                        {"type": "setMode",
                         "mode": "bypassPermissions",
                         "destination": "session"}
                    ],
                },
            }
        })

    def test_yolo_without_request_still_emits_the_mode_update(self):
        """``request is None`` skips the store but must not lose the setMode.

        The AskUserQuestion branch calls ``build_output_decision(.., request=None)``;
        the store call is guarded on the request, the payload is not.
        """
        out = build_output_decision({"action": "yolo"}, None)
        self.assertEqual(
            out["hookSpecificOutput"]["decision"]["updatedPermissions"],
            [{"type": "setMode",
              "mode": "bypassPermissions",
              "destination": "session"}],
        )

    def test_other_actions_carry_no_mode_update(self):
        """Guard: only ``yolo`` moves the session's mode."""
        for action in ("allow", "deny", "stop"):
            out = build_output_decision({"action": action}, _make_request())
            self.assertNotIn(
                "updatedPermissions", out["hookSpecificOutput"]["decision"],
                f"{action} must not carry updatedPermissions",
            )

    def test_reply(self):
        out = build_output_decision(
            {"action": "reply", "reply_text": "Use a different approach"},
            _make_request(),
        )
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        # message must be inside decision (decision.message reaches the model)
        self.assertIn("Use a different approach", out["hookSpecificOutput"]["decision"]["message"])
        self.assertNotIn("reason", out)

    def test_reply_emitted_json_shape(self):
        """Emitted JSON: message inside decision, round-trips cleanly.

        This test catches the wrong-location bug: root-level `reason` is not
        forwarded to the model for PermissionRequest — only `decision.message`
        reaches Claude (per deny_reason_mechanism.md).
        """
        out = build_output_decision(
            {"action": "reply", "reply_text": "Please clarify your intent"},
            _make_request(),
        )
        # Structure: message inside decision, no root-level reason.
        self.assertNotIn("reason", out)
        self.assertIn("message", out["hookSpecificOutput"]["decision"])
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        # Exact text
        self.assertEqual(out["hookSpecificOutput"]["decision"]["message"], "User reply: Please clarify your intent")
        # Round-trip through JSON (this is what stdout → harness actually does)
        roundtripped = json.loads(json.dumps(out))
        self.assertEqual(roundtripped["hookSpecificOutput"]["decision"]["message"], "User reply: Please clarify your intent")
        self.assertNotIn("reason", roundtripped)

    def test_no_decision_returns_none(self):
        self.assertIsNone(build_output_decision(None, _make_request()))


class TestPermissionMessageAnnotation(unittest.TestCase):
    """The Telegram permission message must surface which sub-commands tripped
    the prompt. PreToolUse's reason is not forwarded to the PermissionRequest
    hook, so the router re-derives it via ``_unallowlisted_bash_parts``."""

    def setUp(self):
        from telegram_permission_router import MessageHandle  # noqa: WPS433
        self.MessageHandle = MessageHandle

    def _capture_text(self, tpr):
        fake_client = MagicMock()
        fake_client.send_message.return_value = self.MessageHandle(
            message_id=42, telegram_message_id=99
        )
        with patch.object(tpr, "TELEGRAM_ENABLED", True), \
             patch.object(tpr, "_default_token", "__td__"), \
             patch.object(tpr, "_clients", {"__td__": fake_client}), \
             patch("telegram_permission_router.set_telegram_message_id"):
            tpr.send_permission_message(_make_request(), "workspace", "session")
        return fake_client.send_message.call_args.kwargs["text"]

    def test_message_includes_denied_and_unknown_parts(self):
        import telegram_permission_router as tpr
        with patch.object(
            tpr, "_safe_bash_annotations",
            return_value=tpr.BashAnnotations(
                denied=["dd if=/dev/zero"], unknown=["mysteryfoo --bar"], asked=[],
            ),
        ):
            text = self._capture_text(tpr)
        self.assertIn("Matches a denied pattern", text)
        self.assertIn("dd if=/dev/zero", text)
        self.assertIn("Not in allowlist", text)
        self.assertIn("mysteryfoo --bar", text)
        self.assertIn("Approve this command?", text)

    def test_message_has_no_annotation_when_all_allowed(self):
        import telegram_permission_router as tpr
        with patch.object(
            tpr, "_safe_bash_annotations",
            return_value=tpr.BashAnnotations(denied=[], unknown=[], asked=[]),
        ):
            text = self._capture_text(tpr)
        self.assertNotIn("Not in allowlist", text)
        self.assertNotIn("denied pattern", text)
        self.assertIn("Approve this command?", text)

    def test_command_fragments_are_html_escaped(self):
        import telegram_permission_router as tpr
        # A fragment with shell metacharacters must not break Telegram HTML.
        with patch.object(
            tpr, "_safe_bash_annotations",
            return_value=tpr.BashAnnotations(
                denied=[], unknown=['weird <tag> & "q"'], asked=[],
            ),
        ):
            text = self._capture_text(tpr)
        self.assertIn("&lt;tag&gt; &amp;", text)
        self.assertNotIn("<tag>", text)

    def test_unallowlisted_parts_categorizes_against_real_allowlist(self):
        """End-to-end: the helper runs the real validator against the repo's
        own allowlist (deny includes Bash(dd:*); mysteryfoo matches nothing)."""
        import telegram_permission_router as tpr
        repo_root = str(Path(__file__).parent.parent)
        req = _make_request(
            cwd=repo_root,
            tool_input={"command": "echo hi; mysteryfoo --bar; dd if=/dev/zero"},
        )
        denied, unknown, asked = tpr._unallowlisted_bash_parts(req)
        # `if=/dev/zero` is parsed as an env-assignment token and dropped by
        # command normalization, so the denied entry reduces to bare `dd`.
        self.assertIn("dd", denied)
        self.assertIn("mysteryfoo --bar", unknown)
        # `echo hi` is allowlisted, so it appears in neither bucket.
        self.assertNotIn("echo hi", denied + unknown + asked)

    def test_command_summary_and_names_are_html_escaped(self):
        """The <pre> command summary and the workspace/session names must be
        HTML-escaped — commands routinely contain <, >, & (e.g. `2>&1`), which
        would otherwise corrupt Telegram's HTML parse."""
        import telegram_permission_router as tpr
        fake_client = MagicMock()
        fake_client.send_message.return_value = self.MessageHandle(
            message_id=42, telegram_message_id=99
        )
        req = _make_request(tool_input={"command": "echo hi 2>&1 | grep '<x>'"})
        with patch.object(tpr, "TELEGRAM_ENABLED", True), \
             patch.object(tpr, "_default_token", "__td__"), \
             patch.object(tpr, "_clients", {"__td__": fake_client}), \
             patch.object(
                 tpr, "_safe_bash_annotations",
                 return_value=tpr.BashAnnotations(denied=[], unknown=[], asked=[]),
             ), \
             patch("telegram_permission_router.set_telegram_message_id"):
            tpr.send_permission_message(req, "ws<&>name", "sess&ion")
        text = fake_client.send_message.call_args.kwargs["text"]
        self.assertIn("2&gt;&amp;1", text)
        self.assertIn("&lt;x&gt;", text)
        self.assertIn("ws&lt;&amp;&gt;name", text)
        self.assertIn("sess&amp;ion", text)
        # No raw metacharacters survive in the command body / names.
        self.assertNotIn("2>&1", text)
        self.assertNotIn("<x>", text)

    def test_unallowlisted_parts_empty_for_non_bash(self):
        import telegram_permission_router as tpr
        req = _make_request(tool_name="Read", tool_input={"file_path": "/x"})
        self.assertEqual(tpr._unallowlisted_bash_parts(req), ([], [], []))


def _baseline_body() -> str:
    """Today's card for the canonical Bash request under test (cases 3/4).

    Frozen literal with one unknown sub-command: it exists to prove the
    default/None-mode card does not move a byte (epic 40, task 40-02), so this
    must be a hand-written expectation, not a call back into the code under
    test. Callers that want a different annotation set compose it from this
    string rather than re-deriving it.
    """
    return (
        "<b>ws</b> <i>sess</i>\n"
        "\n"
        "<b>Permission Request</b> <code>test-id</code>\n"
        "\n"
        "<pre>\n"
        "echo hi; mysteryfoo --bar\n"
        "</pre>\n"
        "\n"
        "⚠️ <b>Not in allowlist:</b>\n"
        "<code>mysteryfoo --bar</code>\n"
        "\n"
        "Approve this command?"
    )


def _harness_heading() -> str:
    """The honest heading for a deferring mode, as a substring of the body.

    Kept in one place so the wording moves with the code: three tests assert
    its presence and two assert its absence, and they must not disagree about
    what "the honest heading" is.
    """
    return (
        "🤖 <b>The harness flagged this call — the session's mode "
        "resolved it; not on the allowlist either:</b>"
    )


class TestPermissionModeAnnotation(unittest.TestCase):
    """The card names who raised the prompt (epic 40 brd H4/H5).

    A card that arrives in ``auto`` mode was raised by the *harness* — the
    validator deferred — so "Not in allowlist" must not claim credit it has not
    earned. Every annotation derives from the stored row, because the
    agent-decision finalization re-renders the body from that row.
    """

    COMMAND = "echo hi; mysteryfoo --bar"
    UNKNOWN_ONLY = None  # filled in setUp: ([], ["mysteryfoo --bar"], [])

    def setUp(self):
        import telegram_permission_router as tpr
        self.tpr = tpr
        self.UNKNOWN_ONLY = ([], ["mysteryfoo --bar"], [])

    def _render(self, mode, annotations=None, **req_overrides):
        """Render a body with the validator re-derivation stubbed out."""
        ann = annotations if annotations is not None else self.UNKNOWN_ONLY
        req_overrides.setdefault("tool_input", {"command": self.COMMAND})
        with patch.object(
            self.tpr, "_safe_bash_annotations",
            return_value=self.tpr.BashAnnotations(
                denied=ann[0], unknown=ann[1], asked=ann[2]
            ),
        ):
            return self.tpr.render_permission_body(
                _make_request(permission_mode=mode, **req_overrides), "ws", "sess"
            )

    def _render_ann(self, mode, ann, **req_overrides):
        """Render with a fully-specified annotation object (ask_kind, targets)."""
        req_overrides.setdefault("tool_input", {"command": self.COMMAND})
        with patch.object(self.tpr, "_safe_bash_annotations", return_value=ann):
            return self.tpr.render_permission_body(
                _make_request(permission_mode=mode, **req_overrides), "ws", "sess"
            )

    # ── case 3 / case 4: the regression guard ───────────────────────────────

    def test_case3_none_mode_card_is_byte_identical_to_today(self):
        """No stored mode (a pre-epic row) — the card must not move a byte."""
        self.assertEqual(self._render(None), _baseline_body())

    def test_case4_default_mode_card_is_byte_identical_to_today(self):
        """94 of the last 416 requests were `default`; their cards are frozen."""
        self.assertEqual(self._render("default"), _baseline_body())

    def test_case4b_default_mode_names_refused_write_targets(self):
        """§3c is an improvement in every mode, not an auto-mode special case:
        `default` + a refused redirect target = today's card PLUS the new
        write-target block (the unknown list has no refused target to be
        confused with — the validator's redirect gate reports the *target*, not
        a sub-command)."""
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=[], asked=[], ask_kind="risk",
            redirect_targets=["/etc/passwd"],
        )
        body = self._render_ann("default", ann)
        self.assertEqual(
            body,
            _baseline_body().replace(
                "\n\n⚠️ <b>Not in allowlist:</b>\n<code>mysteryfoo --bar</code>",
                "",
            ).replace(
                "\n\nApprove this command?",
                "\n\n📝 <b>Writes outside the workspace:</b>\n"
                "<code>/etc/passwd</code>\n\nApprove this command?",
            ),
        )

    def test_case4c_default_mode_with_the_real_validator_is_byte_identical(self):
        """Cases 3/4 stub the derivation, so they pin the *rendering* contract
        only. This one runs the real validator (repo as workspace, user-level
        settings really loaded) for `default` and re-asserts the same frozen
        literal, so a future change to the bucket logic cannot make the card
        move a byte in quiet mode without a test going red.

        The repo's own `.claude/settings.json` allowlists `Bash(echo:*)` and
        asks nothing, so `mysteryfoo --bar` stays unknown-only — the same
        breakdown the frozen literal describes.
        """
        repo_root = str(Path(__file__).parent.parent)
        req = _make_request(
            cwd=repo_root,
            permission_mode="default",
            tool_input={"command": self.COMMAND},
        )
        ann = self.tpr._bash_annotations(req)
        self.assertFalse(ann.failed)
        self.assertEqual([], ann.denied)
        self.assertEqual([], ann.asked)
        self.assertEqual([], ann.redirect_targets)
        self.assertEqual(["mysteryfoo --bar"], ann.unknown)
        self.assertEqual(
            self.tpr.render_permission_body(req, "ws", "sess"), _baseline_body()
        )

    # ── case 5: auto mode, unknown parts only ───────────────────────────────

    def test_case5_auto_mode_unknown_only_names_the_harness(self):
        body = self._render("auto")
        # The harness is named as the source …
        self.assertIn(_harness_heading(), body)
        # … the mode is on the card (brd §3a) …
        self.assertIn("Mode: <b>auto</b>", body)
        # … the command is still shown …
        self.assertIn("mysteryfoo --bar", body)
        # … and no bare "Not in allowlist" heading survives.
        self.assertNotIn("⚠️ <b>Not in allowlist:</b>", body)

    def test_case5_bypass_and_dontask_modes_also_name_the_harness(self):
        """The three modes that resolve an ask-candidate themselves all defer.

        The heading is mode-neutral, so the only thing that changes between
        them is the `🤖 Mode:` line — asserting the shared heading here proves
        the branch is not an `auto`-only special case.
        """
        for mode in ("bypassPermissions", "dontAsk"):
            with self.subTest(mode=mode):
                body = self._render(mode)
                self.assertIn(_harness_heading(), body)
                self.assertIn(f"Mode: <b>{mode}</b>", body)
                # The card must never name a mode it is not in.
                self.assertNotIn("auto mode", body)
                self.assertNotIn("⚠️ <b>Not in allowlist:</b>", body)

    def test_case5_unknown_mode_still_blames_the_allowlist(self):
        """An unrecognised mode asks, so the allowlist is the reason."""
        body = self._render("nonsense-value")
        self.assertNotIn(_harness_heading(), body)
        self.assertIn("⚠️ <b>Not in allowlist:</b>", body)

    # ── case 6: auto mode, an ask pattern we raised ourselves ───────────────

    def test_case6_auto_mode_with_an_ask_pattern_keeps_todays_block(self):
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=[], asked=["curl http://example.com"],
            ask_kind="risk",
        )
        body = self._render_ann("auto", ann)
        # We raised this one, so the allowlist heading is not involved at all…
        self.assertNotIn(_harness_heading(), body)
        self.assertIn("❓ <b>Matches an ask pattern (human review required):</b>", body)
        self.assertIn("curl http://example.com", body)

    def test_case6_auto_mode_ask_pattern_plus_unknown_keeps_the_allowlist_heading(self):
        """A risk-gate part is present: the prompt is ours, so the unknown list
        keeps today's heading even though the mode is `auto`."""
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=["mysteryfoo --bar"],
            asked=["curl http://example.com"], ask_kind="risk",
        )
        body = self._render_ann("auto", ann)
        self.assertIn("⚠️ <b>Not in allowlist:</b>", body)
        self.assertNotIn(_harness_heading(), body)

    # ── case 7: auto mode, a refused write target ───────────────────────────

    def test_case7_auto_mode_names_the_refused_write_target(self):
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=[], asked=[], ask_kind="risk",
            redirect_targets=["/etc/passwd", "/var/log/x.log"],
        )
        body = self._render_ann("auto", ann)
        self.assertIn("📝 <b>Writes outside the workspace:</b>", body)
        self.assertIn("<code>/etc/passwd</code>", body)
        self.assertIn("<code>/var/log/x.log</code>", body)

    def test_case7b_refused_write_target_plus_unknown_keeps_the_allowlist_heading(self):
        """Our own redirect gate raised this ask, so the unknown list is not
        being credited to the harness."""
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=["mysteryfoo --bar"], asked=[], ask_kind="risk",
            redirect_targets=["/etc/passwd"],
        )
        body = self._render_ann("auto", ann)
        self.assertIn("⚠️ <b>Not in allowlist:</b>", body)
        self.assertIn("📝 <b>Writes outside the workspace:</b>", body)

    def test_write_targets_are_html_escaped(self):
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=[], asked=[], ask_kind="risk",
            redirect_targets=["/tmp/a<b>&amp"],
        )
        body = self._render_ann("auto", ann)
        self.assertIn("&lt;b&gt;&amp;amp", body)
        self.assertNotIn("<b>&amp</b>", body)

    # ── case 8: reconstructability (brd H5) ─────────────────────────────────

    def test_case8_same_row_renders_identical_strings_twice(self):
        """The agent-decision finalization re-renders the body from the stored
        row; a first and second render must agree byte-for-byte."""
        req = _make_request(
            permission_mode="auto", tool_input={"command": self.COMMAND}
        )
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=["mysteryfoo --bar"], asked=[],
            ask_kind="unknown", redirect_targets=["/etc/passwd"],
        )
        with patch.object(self.tpr, "_safe_bash_annotations", return_value=ann):
            first = self.tpr.render_permission_body(req, "ws", "sess")
            second = self.tpr.render_permission_body(req, "ws", "sess")
        self.assertEqual(first, second)

    def test_case8_row_round_tripped_through_the_store_renders_the_same(self):
        """Stricter H5: the finalization loads the row from the store, so a
        round-trip must not change a byte of the body."""
        req = create_request(
            session_id="render-roundtrip",
            cwd="/test",
            tool_name="Bash",
            tool_input={"command": "echo hi; mysteryfoo --bar"},
            permission_suggestions=[],
            ttl_seconds=300,
            permission_mode="auto",
        )
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=["mysteryfoo --bar"], asked=[], ask_kind="unknown",
        )
        with patch.object(self.tpr, "_safe_bash_annotations", return_value=ann):
            before = self.tpr.render_permission_body(req, "ws", "sess")
            reloaded = get_request(req.request_id)
            after = self.tpr.render_permission_body(reloaded, "ws", "sess")
        self.assertEqual(before, after)

    # ── case 9: the derivation blowing up never blocks the card ─────────────

    def test_case9_derivation_raising_still_renders_and_sends(self):
        """_unallowlisted_bash_parts' best-effort contract: any failure returns
        empty and the card still goes out."""
        import telegram_permission_router as tpr
        req = _make_request(
            permission_mode="auto", tool_input={"command": self.COMMAND}
        )
        with patch.object(
            tpr, "_bash_annotations", side_effect=RuntimeError("boom")
        ):
            body = tpr.render_permission_body(req, "ws", "sess")
        self.assertIn("Approve this command?", body)
        self.assertIn("echo hi; mysteryfoo --bar", body)
        self.assertNotIn("Not in allowlist", body)
        self.assertNotIn("Writes outside the workspace", body)

    def test_case9_inner_derivation_and_unallowlisted_helper_still_return_empty(self):
        """Both seams' fail-open contract, driven directly."""
        import telegram_permission_router as tpr
        req = _make_request(tool_input={"command": self.COMMAND})
        with patch.object(tpr, "_bash_annotations", side_effect=RuntimeError("boom")):
            ann = tpr._safe_bash_annotations(req)
            self.assertTrue(ann.failed)
            self.assertTrue(ann.empty)
            self.assertEqual(tpr._unallowlisted_bash_parts(req), ([], [], []))

    def test_case9_raise_inside_the_helper_returns_empty_and_the_card_goes_out(self):
        """The helper's own fail-open path, driven through the render seam."""
        import telegram_permission_router as tpr
        req = _make_request(permission_mode="auto")
        with patch(
            "pretool_hook.BashPermissionValidator",
            side_effect=RuntimeError("validator unavailable"),
        ):
            ann = tpr._bash_annotations(req)
            self.assertTrue(ann.failed)
            self.assertTrue(ann.empty)
            body = tpr.render_permission_body(req, "ws", "sess")
        self.assertIn("Approve this command?", body)
        self.assertNotIn("Not in allowlist", body)

    def test_annotations_are_empty_for_non_bash_and_empty_commands(self):
        import telegram_permission_router as tpr
        for req in (
            _make_request(tool_name="Read", tool_input={"file_path": "/x"}),
            _make_request(tool_input={"command": "   "}),
            _make_request(tool_input={}),
        ):
            with self.subTest(req=req.tool_name):
                ann = tpr._bash_annotations(req)
                self.assertTrue(ann.empty)
                self.assertFalse(ann.failed)

    def test_annotations_carry_ask_kind_and_redirect_targets_from_the_validator(self):
        """End-to-end against the repo's own allowlist: the two new keys 40-01
        added must survive into the annotation object the card renders from."""
        import telegram_permission_router as tpr
        repo_root = str(Path(__file__).parent.parent)
        ann = tpr._bash_annotations(
            _make_request(cwd=repo_root, tool_input={"command": "mysteryfoo --bar"})
        )
        self.assertEqual(ann.ask_kind, "unknown")
        self.assertEqual(ann.redirect_targets, [])
        self.assertIn("mysteryfoo --bar", ann.unknown)

        redirect = tpr._bash_annotations(
            _make_request(cwd=repo_root, tool_input={"command": "echo hi > /etc/passwd"})
        )
        self.assertEqual(redirect.ask_kind, "risk")
        self.assertIn("/etc/passwd", redirect.redirect_targets)

    def test_honest_heading_set_is_pretool_deferring_modes(self):
        """The two sides of the defer decision must name the same modes.

        pretool_hook stays silent for `DEFERRING_MODES`; the card renders the
        honest heading for exactly the set `_mode_resolves_ask_candidates`
        accepts. If a future CLI adds a mode to one and not the other, pretool
        would defer while the card kept saying "Not in allowlist" — brd H4
        again, silently.

        The probes are driven off the *set itself*, not off today's three
        literals, so this test keeps working when the set grows — and fails the
        moment the card's policy stops following it (e.g. a hard-coded tuple
        that a fourth mode outruns).
        """
        import telegram_permission_router as tpr
        from pretool_hook import DEFERRING_MODES, build_pretool_output

        unknown_ask = {"decision": "ask", "ask_kind": "unknown", "reason": "r"}
        other_modes = ["default", "acceptEdits", "plan", "nonsense-value"]

        for mode in sorted(DEFERRING_MODES) + other_modes:
            with self.subTest(mode=mode):
                defers = build_pretool_output(unknown_ask, mode) is None
                # pretool's own answer for this mode…
                self.assertEqual(defers, mode in DEFERRING_MODES)
                # … and the card's, which must agree.
                self.assertEqual(
                    tpr._mode_resolves_ask_candidates(
                        _make_request(permission_mode=mode)
                    ),
                    defers,
                )
                body = self._render(mode)
                self.assertEqual(_harness_heading() in body, defers)

        with self.subTest(mode="absent"):
            self.assertFalse(
                tpr._mode_resolves_ask_candidates(_make_request(permission_mode=None))
            )
            self.assertFalse(_harness_heading() in self._render(None))

    # ── epic 41, task 41-03: write targets the hook could not resolve ───────

    UNRESOLVED_HEADING = "📝 <b>Write targets the hook could not resolve:</b>"
    RESOLVED_BY_MODE = (
        "🤖 <b>The harness flagged this call — the session's mode resolved it</b>"
    )

    def _unresolved_only(self):
        return self.tpr.BashAnnotations(
            denied=[], unknown=[], asked=[], ask_kind="unknown",
            unresolved_redirect_targets=["$f.out"],
        )

    def test_41_03_deferring_mode_allowlisted_command_with_unresolved_target(self):
        """pretool printed nothing (an unknown), so the harness raised this
        card: it must not say the hook asked, nor that the command is off the
        allowlist, nor that the write escapes."""
        from pretool_hook import DEFERRING_MODES
        ann = self._unresolved_only()
        self.assertFalse(ann.empty)
        for mode in sorted(DEFERRING_MODES):
            with self.subTest(mode=mode):
                body = self._render_ann(
                    mode, ann, tool_input={"command": 'echo x > "$f.out"'})
                self.assertEqual(
                    body,
                    "<b>ws</b> <i>sess</i>\n"
                    "\n"
                    "<b>Permission Request</b> <code>test-id</code>\n"
                    f"🤖 Mode: <b>{mode}</b>\n"
                    "\n"
                    "<pre>\n"
                    "echo x &gt; \"$f.out\"\n"
                    "</pre>\n"
                    "\n"
                    f"{self.RESOLVED_BY_MODE}\n"
                    "\n"
                    f"{self.UNRESOLVED_HEADING}\n"
                    "<code>$f.out</code>\n"
                    "\n"
                    "Approve this command?",
                )
                self.assertNotIn(_harness_heading(), body)
                self.assertNotIn("Not in allowlist", body)
                self.assertNotIn("Writes outside the workspace", body)

    def test_41_03_deferring_mode_unknown_command_keeps_its_heading(self):
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=["mysteryfoo --bar"], asked=[], ask_kind="unknown",
            unresolved_redirect_targets=["$x"],
        )
        body = self._render_ann("auto", ann)
        self.assertIn(_harness_heading(), body)
        self.assertNotIn(self.RESOLVED_BY_MODE, body)
        self.assertIn(self.UNRESOLVED_HEADING + "\n<code>$x</code>", body)
        self.assertNotIn("Writes outside the workspace", body)

    def test_41_03_outside_and_unresolved_targets_both_listed_hook_asked(self):
        """An outside target is a risk ask the hook raised itself, in every
        mode: no harness line; each target under its own heading."""
        ann = self.tpr.BashAnnotations(
            denied=[], unknown=[], asked=[], ask_kind="risk",
            redirect_targets=["/etc/x"], unresolved_redirect_targets=["$f"],
        )
        for mode in ("auto", "default"):
            with self.subTest(mode=mode):
                body = self._render_ann(mode, ann)
                self.assertNotIn(self.RESOLVED_BY_MODE, body)
                self.assertNotIn(_harness_heading(), body)
                self.assertIn("📝 <b>Writes outside the workspace:</b>\n"
                              "<code>/etc/x</code>\n\n"
                              + self.UNRESOLVED_HEADING + "\n<code>$f</code>", body)

    def test_41_03_default_mode_lists_unresolved_under_the_neutral_heading(self):
        body = self._render_ann("default", self._unresolved_only())
        self.assertEqual(
            body,
            _baseline_body().replace(
                "⚠️ <b>Not in allowlist:</b>\n<code>mysteryfoo --bar</code>",
                self.UNRESOLVED_HEADING + "\n<code>$f.out</code>",
            ),
        )

    def test_41_03_default_mode_outside_only_card_is_byte_identical(self):
        """Frozen literal of the card HEAD (2df3c12) renders for an outside-only
        command, through the real validator (epic 40 brd §4.3)."""
        repo_root = str(Path(__file__).parent.parent)
        req = _make_request(
            cwd=repo_root, permission_mode="default",
            tool_input={"command": "echo hi > /etc/passwd"},
        )
        self.assertEqual(
            self.tpr.render_permission_body(req, "ws", "sess"),
            "<b>ws</b> <i>sess</i>\n"
            "\n"
            "<b>Permission Request</b> <code>test-id</code>\n"
            "\n"
            "<pre>\n"
            "echo hi &gt; /etc/passwd\n"
            "</pre>\n"
            "\n"
            "📝 <b>Writes outside the workspace:</b>\n"
            "<code>/etc/passwd</code>\n"
            "\n"
            "Approve this command?",
        )

    def test_41_03_annotations_carry_unresolved_targets_from_the_validator(self):
        """The real validator against the repo's allowlist (`echo` allowed):
        an anchorless target lands in the new key, not in redirect_targets."""
        repo_root = str(Path(__file__).parent.parent)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNSET_VAR_41_03", None)
            ann = self.tpr._bash_annotations(_make_request(
                cwd=repo_root, permission_mode="auto",
                tool_input={"command": 'echo hi > "$UNSET_VAR_41_03.out"'}))
        self.assertFalse(ann.failed)
        self.assertEqual(ann.ask_kind, "unknown")
        self.assertEqual(ann.unknown, [])
        self.assertEqual(ann.redirect_targets, [])
        self.assertEqual(ann.unresolved_redirect_targets, ["$UNSET_VAR_41_03.out"])
        self.assertFalse(ann.empty)

    def test_41_03_annotations_default_the_new_key_to_a_list(self):
        ann = self.tpr.BashAnnotations(denied=[], unknown=[], asked=[])
        self.assertEqual(ann.unresolved_redirect_targets, [])
        self.assertTrue(ann.empty)


class TestRouting(unittest.TestCase):
    """Smoke tests confirming hook helpers route through RelayClient.

    The relay client is monkeypatched on ``telegram_permission_router`` to
    avoid any HTTP, and we assert the right methods are called with the
    right arguments. Deeper coverage of the wire protocol lives in
    ``relay-server/tests/test_relay_client.py``.
    """

    def setUp(self):
        from telegram_permission_router import MessageHandle  # noqa: WPS433
        self.MessageHandle = MessageHandle

    def test_send_permission_message_calls_relay(self):
        import telegram_permission_router as tpr

        fake_client = MagicMock()
        fake_client.send_message.return_value = self.MessageHandle(
            message_id=42, telegram_message_id=99
        )
        with patch.object(tpr, "TELEGRAM_ENABLED", True), \
             patch.object(tpr, "_default_token", "__td__"), \
             patch.object(tpr, "_clients", {"__td__": fake_client}), \
             patch("telegram_permission_router.set_telegram_message_id"):
            mid = tpr.send_permission_message(_make_request(), "workspace", "session")

        self.assertEqual(mid, 42)
        fake_client.send_message.assert_called_once()
        kwargs = fake_client.send_message.call_args.kwargs
        self.assertEqual(kwargs["kind"], "permission")
        # Keyboard contains allow/deny/stop/yolo by ``value``.
        values = [btn["value"] for row in kwargs["keyboard"] for btn in row]
        self.assertEqual(set(values), {"allow", "deny", "stop", "yolo"})

    def test_remove_inline_buttons_cancels_relay_message(self):
        import telegram_permission_router as tpr

        fake_client = MagicMock()
        with patch.object(tpr, "TELEGRAM_ENABLED", True), \
             patch.object(tpr, "_default_token", "__td__"), \
             patch.object(tpr, "_clients", {"__td__": fake_client}):
            ok = tpr.remove_inline_buttons(123)
        self.assertTrue(ok)
        fake_client.cancel_message.assert_called_once_with(123)

    def test_relay_answer_to_decision_button_allow(self):
        import telegram_permission_router as tpr

        decision = tpr.relay_answer_to_decision(
            _make_request(),
            {"via": "button", "value": "allow", "label": "Allow", "option_idx": 0},
        )
        self.assertEqual(decision, {"action": "allow"})

    def test_relay_answer_to_decision_button_yolo(self):
        import telegram_permission_router as tpr

        decision = tpr.relay_answer_to_decision(
            _make_request(),
            {"via": "button", "value": "yolo", "label": "YOLO", "option_idx": 3},
        )
        self.assertEqual(decision, {"action": "yolo"})

    def test_relay_answer_to_decision_freetext(self):
        import telegram_permission_router as tpr

        decision = tpr.relay_answer_to_decision(
            _make_request(), {"via": "reply", "text": "please clarify"}
        )
        self.assertEqual(decision, {"action": "reply", "reply_text": "please clarify"})

    def test_relay_answer_to_decision_question_button(self):
        import telegram_permission_router as tpr

        req = _make_request(
            tool_name="AskUserQuestion",
            tool_input={
                "question": "pick one",
                "options": [{"label": "A"}, {"label": "B"}],
            },
        )
        decision = tpr.relay_answer_to_decision(
            req, {"via": "button", "value": "qa1", "label": "B", "option_idx": 1}
        )
        self.assertEqual(decision, {"action": "reply", "reply_text": "B"})

    def test_relay_answer_to_decision_multi_select(self):
        """A multi-select answer maps the chosen option indices back to their
        clean labels, joined with ', ' (the format AskUserQuestion expects)."""
        import telegram_permission_router as tpr

        req = _make_request(
            tool_name="AskUserQuestion",
            tool_input={
                "question": "pick any",
                "options": [{"label": "A"}, {"label": "B"}, {"label": "C"}],
                "multiSelect": True,
            },
        )
        decision = tpr.relay_answer_to_decision(
            req,
            {
                "via": "button_multi",
                "option_idxs": [0, 2],
                "labels": ["1. A", "3. C"],
            },
        )
        self.assertEqual(decision, {"action": "reply", "reply_text": "A, C"})

    def test_send_question_message_multi_select_adds_submit_button(self):
        """A multiSelect question renders a Submit button and flags the relay
        message as multi_select so taps toggle rather than finalize."""
        import telegram_permission_router as tpr

        req = _make_request(
            tool_name="AskUserQuestion",
            tool_input={
                "question": "pick any",
                "options": [{"label": "A"}, {"label": "B"}],
                "multiSelect": True,
            },
        )
        captured = {}

        def _fake_send_relay(**kwargs):
            captured.update(kwargs)
            return 777

        with patch.object(tpr, "_send_relay", side_effect=_fake_send_relay), patch.object(
            tpr, "set_telegram_message_id"
        ):
            msg_id = tpr.send_question_message(req, "ws", 0, 1, group_id="g")

        self.assertEqual(msg_id, 777)
        self.assertTrue(captured["multi_select"])
        keyboard = captured["keyboard"]
        # Last keyboard row is the Submit button with the sentinel value.
        self.assertEqual(keyboard[-1][0]["value"], tpr.QUESTION_SUBMIT_VALUE)
        # Option buttons start with an empty checkbox (untapped state).
        self.assertTrue(keyboard[0][0]["label"].startswith(tpr.QUESTION_UNCHECKED_PREFIX))
        self.assertTrue(keyboard[1][0]["label"].startswith(tpr.QUESTION_UNCHECKED_PREFIX))
        # The "first answer wins" caveat is gone.
        self.assertNotIn("first answer wins", captured["text"])


class TestHookMainPath(unittest.TestCase):
    """Smoke test that ``permission_request_hook.main`` no longer talks to a daemon."""

    @patch("permission_request_hook.cleanup_expired_requests")
    @patch("permission_request_hook.send_permission_message", return_value=12345)
    @patch("permission_request_hook.wait_for_response", return_value={"action": "allow"})
    @patch("permission_request_hook.create_request")
    @patch("permission_request_hook.time.sleep")
    def test_main_routes_through_relay(
        self,
        _sleep,
        mock_create_request,
        _wait,
        _send,
        _cleanup,
    ):
        mock_create_request.return_value = _make_request(
            request_id="runtime",
            tool_input={"command": "unknown_cmd"},
            permission_suggestions=[],
        )

        payload = {
            "session_id": "test-session",
            "cwd": "/tmp/workspace",
            "tool_name": "Bash",
            "tool_input": {"command": "unknown_cmd"},
            "permission_suggestions": [],
        }

        def _enable():
            permission_request_hook.telegram_router.TELEGRAM_ENABLED = True

        with patch("permission_request_hook.load_telegram_config", side_effect=_enable):
            with patch("sys.stdin", io.StringIO(json.dumps(payload))):
                with patch("builtins.print"):
                    with self.assertRaises(SystemExit) as ctx:
                        permission_request_hook.main()

        self.assertEqual(ctx.exception.code, 0)
        mock_create_request.assert_called_once()


class TestBypassPermissionsAutoAllow(unittest.TestCase):
    """`bypassPermissions` sessions are auto-allowed without a Telegram prompt.

    A PreToolUse hook that returns ``ask`` (pretool_hook's write-redirect gate,
    for one) outranks ``--dangerously-skip-permissions``, so Claude raises a
    permission request even in a session launched with `amux-spawn --yolo`. The
    hook answers those itself instead of prompting the operator.
    """

    def _run_main(self, payload, tool_name="Bash"):
        """Drive main() over *payload*; return (exit_code, printed, mocks)."""
        request = _make_request(
            request_id="bypass-req",
            session_id=payload["session_id"],
            tool_input=payload["tool_input"],
        )
        printed = []

        def _enable():
            permission_request_hook.telegram_router.TELEGRAM_ENABLED = True

        with patch("permission_request_hook.cleanup_expired_requests"), \
                patch("permission_request_hook.sweep_orphaned_requests", return_value=[]), \
                patch("permission_request_hook.session_yolo_store.prune"), \
                patch("permission_request_hook.session_yolo_store.is_enabled",
                      return_value=False), \
                patch("permission_request_hook.create_request",
                      return_value=request) as mock_create, \
                patch("permission_request_hook.update_request_state") as mock_update, \
                patch("permission_request_hook.send_permission_message",
                      return_value=12345) as mock_send, \
                patch("permission_request_hook.wait_for_response",
                      return_value={"action": "allow"}), \
                patch("permission_request_hook.handle_ask_user_question",
                      return_value={"action": "allow"}) as mock_question, \
                patch("permission_request_hook.time.sleep"), \
                patch("permission_request_hook.load_telegram_config", side_effect=_enable), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch("builtins.print", side_effect=lambda *a, **kw: printed.append(a[0] if a else "")):
            with self.assertRaises(SystemExit) as ctx:
                permission_request_hook.main()

        return ctx.exception.code, printed, {
            "update": mock_update,
            "send": mock_send,
            "question": mock_question,
            "create": mock_create,
        }

    @staticmethod
    def _payload(**overrides):
        base = {
            "session_id": "bypass-session",
            "cwd": "/tmp/workspace",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi > /etc/passwd"},
            "permission_suggestions": [],
            "permission_mode": "bypassPermissions",
        }
        base.update(overrides)
        return base

    def test_messages_name_the_amux_session_not_the_cwd(self):
        """A session that cd'ed into a subdirectory keeps its ``tmux ls`` name."""
        cwd = "/work/emailplatform-v2/tasks/seamless-releases"
        with patch("amux_spawn_lib.resolve_amux_session", return_value="emailplatform-v2-b22"):
            _c, _p, card = self._run_main(self._payload(cwd=cwd, permission_mode="default"))
            _c, _p, ask = self._run_main(
                self._payload(cwd=cwd, tool_name="AskUserQuestion", tool_input={"questions": []})
            )
        self.assertEqual(card["send"].call_args.kwargs["workspace_name"], "emailplatform-v2-b22")
        self.assertIsNone(card["send"].call_args.kwargs["session_name"])
        self.assertEqual(ask["question"].call_args.args[3], "emailplatform-v2-b22")

    def test_bypass_mode_allows_without_sending_telegram(self):
        code, printed, mocks = self._run_main(self._payload())

        self.assertEqual(code, 0)
        mocks["send"].assert_not_called()
        output = json.loads(printed[-1])
        self.assertEqual(
            output["hookSpecificOutput"]["decision"]["behavior"], "allow"
        )

    def test_bypass_mode_records_allow_row_with_bypass_source(self):
        _code, _printed, mocks = self._run_main(self._payload())

        mocks["update"].assert_called_once()
        args, kwargs = mocks["update"].call_args
        self.assertEqual(args[0], "bypass-req")
        self.assertEqual(args[1], RequestState.ALLOW)
        self.assertEqual(kwargs["decision"], {"action": "bypass"})
        self.assertEqual(kwargs["resolution_source"], RESOLUTION_SOURCE_BYPASS)

    def test_default_mode_still_prompts(self):
        """Guard: only bypassPermissions short-circuits, not every session."""
        _code, _printed, mocks = self._run_main(
            self._payload(permission_mode="default")
        )

        mocks["send"].assert_called_once()

    def test_missing_permission_mode_still_prompts(self):
        """Older payloads carry no permission_mode; they must not auto-allow."""
        payload = self._payload()
        del payload["permission_mode"]

        _code, _printed, mocks = self._run_main(payload)

        mocks["send"].assert_called_once()

    def test_bypass_mode_still_forwards_ask_user_question(self):
        """Questions ask for an answer, not a permission — they stay forwarded."""
        _code, _printed, mocks = self._run_main(
            self._payload(
                tool_name="AskUserQuestion",
                tool_input={"questions": [{"question": "which?", "options": []}]},
            )
        )

        mocks["question"].assert_called_once()
        mocks["update"].assert_not_called()

    def test_case10_permission_mode_lands_on_the_stored_row(self):
        """Epic 40 case 10: the hook payload's ``permission_mode`` is passed
        through to ``create_request``."""
        _code, _printed, _mocks = self._run_main(self._payload())

        kwargs = _mocks["create"].call_args.kwargs
        self.assertEqual(kwargs["permission_mode"], "bypassPermissions")

    def test_case10_auto_mode_lands_on_the_stored_row(self):
        _code, _printed, _mocks = self._run_main(
            self._payload(permission_mode="auto")
        )

        kwargs = _mocks["create"].call_args.kwargs
        self.assertEqual(kwargs["permission_mode"], "auto")

    def test_case10_absent_permission_mode_stores_none(self):
        """An older payload carries no mode; the row records ``None`` rather
        than an empty string, so the card's "is a mode recorded?" test is a
        plain truthiness check."""
        payload = self._payload()
        del payload["permission_mode"]

        _code, _printed, _mocks = self._run_main(payload)

        kwargs = _mocks["create"].call_args.kwargs
        self.assertIsNone(kwargs["permission_mode"])

    def test_case10_empty_permission_mode_stores_none(self):
        _code, _printed, _mocks = self._run_main(self._payload(permission_mode=""))

        kwargs = _mocks["create"].call_args.kwargs
        self.assertIsNone(kwargs["permission_mode"])


class TestWorkspaceNameExtraction(unittest.TestCase):
    def test_get_workspace_name(self):
        self.assertEqual(get_workspace_name("/home/user/project"), "project")
        self.assertEqual(get_workspace_name("/tmp"), "tmp")
        self.assertEqual(get_workspace_name("/"), "")

    def test_wait_before_telegram_is_zero(self):
        self.assertEqual(WAIT_BEFORE_TELEGRAM, 0)
        self.assertEqual(get_wait_before_telegram("Bash"), 0)


class TestTerminalResolutionRace(unittest.TestCase):
    """Tests for the local-terminal-wins race in wait_for_response and
    handle_ask_user_question."""

    def setUp(self):
        # Import here so the sys.path insert above is already in effect.
        import permission_request_hook as hook
        import telegram_permission_router as tpr
        self.hook = hook
        self.tpr = tpr

    @patch("permission_request_hook.wait_for_relay_answer")
    @patch("permission_request_hook.get_request")
    @patch("permission_request_hook.remove_inline_buttons")
    def test_wait_for_response_terminal_win_cancels_relay_message(
        self,
        mock_remove_buttons,
        mock_get_request,
        mock_wait_relay,
    ):
        """wait_for_response: when local state flips to RESOLVED_TERMINAL after
        a 204 relay poll, cancel_message is called for the relay row and the
        function returns None (terminal wins)."""
        from permission_request_hook import wait_for_response
        from permission_state_store import RequestState

        # First poll returns 204 (no answer yet); second poll we've already
        # exited via the terminal check, so this counter should only be 1.
        mock_wait_relay.return_value = None  # 204 → keep polling

        call_count = {"n": 0}

        def _get_request_side_effect(request_id):
            call_count["n"] += 1
            req = _make_request(request_id=request_id)
            # On the second state-store check, report RESOLVED_TERMINAL.
            if call_count["n"] >= 2:
                return _make_request(
                    request_id=request_id,
                    state=RequestState.RESOLVED_TERMINAL.value,
                )
            return req

        mock_get_request.side_effect = _get_request_side_effect

        result = wait_for_response("test-id", message_id=777, ttl_seconds=10)

        self.assertIsNone(result)
        mock_remove_buttons.assert_called_once_with(777)

    @patch("permission_request_hook.update_request_state")
    @patch("permission_request_hook.wait_for_relay_answer")
    @patch("permission_request_hook.get_request")
    @patch("permission_request_hook.remove_inline_buttons")
    def test_wait_for_response_relay_answer_strips_keyboard(
        self,
        mock_remove_buttons,
        mock_get_request,
        mock_wait_relay,
        mock_update_state,
    ):
        """wait_for_response: a Telegram button answer must strip the keyboard
        immediately (not wait for PostToolUse) and mark the request terminal so
        the PostToolUse sweep won't re-cancel it."""
        from permission_request_hook import wait_for_response
        from permission_state_store import RequestState

        # State store stays pending (the relay, not the terminal, resolves this).
        mock_get_request.return_value = _make_request(state="pending")
        # The relay long-poll returns a real button answer.
        mock_wait_relay.return_value = {"via": "button", "value": "allow"}

        result = wait_for_response("test-id", message_id=888, ttl_seconds=10)

        self.assertEqual(result, {"action": "allow"})
        mock_remove_buttons.assert_called_once_with(888)
        # Marked terminal as a Telegram resolution so PostToolUse leaves it alone.
        args, kwargs = mock_update_state.call_args
        self.assertEqual(args[0], "test-id")
        self.assertEqual(args[1], RequestState.ALLOW)

    @patch("roles_config.load_bindings")
    @patch("roles_config.load_catalog", return_value=None)
    @patch("permission_request_hook.wait_for_relay_answer")
    @patch("permission_request_hook.create_request")
    @patch("permission_request_hook.get_request")
    @patch("permission_request_hook.remove_inline_buttons")
    def test_handle_ask_user_question_terminal_cancels_current_child_message(
        self,
        mock_remove_buttons,
        mock_get_request,
        mock_create_request,
        mock_wait_relay,
        _mock_catalog,       # load_catalog → None (legacy mode)
        _mock_bindings,      # load_bindings → MagicMock (unused in legacy mode)
    ):
        """handle_ask_user_question: when the current child resolves via
        terminal, *that child's* message is closed — keyboard stripped — before
        returning None. 57-05: the chat text is the relay's, so the terminal
        path cancels only; nothing is PATCHed into the message."""
        from permission_request_hook import handle_ask_user_question
        from permission_state_store import RequestState

        # Fake child requests created for each question.
        child_req = _make_request(request_id="child-1")
        mock_create_request.return_value = child_req

        # send_question_message returns a relay message_id of 555.
        with patch("permission_request_hook.send_question_message", return_value=555):
            # The relay long-polls return None (204 — still waiting).
            mock_wait_relay.return_value = None

            call_count = {"n": 0}

            def _get_request_side_effect(request_id):
                call_count["n"] += 1
                if call_count["n"] >= 2:
                    # Second check: terminal resolved this child.
                    return _make_request(
                        request_id=request_id,
                        state=RequestState.RESOLVED_TERMINAL.value,
                    )
                return _make_request(request_id=request_id)

            mock_get_request.side_effect = _get_request_side_effect

            result = handle_ask_user_question(
                session_id="sess",
                cwd="/tmp",
                tool_input={"questions": [{"question": "Are you sure?", "options": []}]},
                workspace_name="workspace",
            )

        self.assertIsNone(result)
        # The current child's relay message (555) must have been closed:
        # keyboard stripped, and — legacy mode — the default destination
        # (token=None). No text edit of any kind.
        mock_remove_buttons.assert_called_once()
        args, kwargs = mock_remove_buttons.call_args
        self.assertEqual(args[0], 555)
        self.assertIsNone(kwargs["token"])

    @patch("roles_config.load_bindings")
    @patch("roles_config.load_catalog", return_value=None)
    @patch("permission_request_hook.wait_for_relay_answer")
    @patch("permission_request_hook.create_request")
    @patch("permission_request_hook.get_request")
    @patch("permission_request_hook.remove_inline_buttons")
    def test_handle_ask_user_question_terminal_revokes_all_group_messages(
        self,
        mock_remove_buttons,
        mock_get_request,
        mock_create_request,
        mock_wait_relay,
        _mock_catalog,       # load_catalog → None (legacy mode)
        _mock_bindings,      # load_bindings → MagicMock (unused in legacy mode)
    ):
        """Two questions, answered in the terminal. The PostToolUse hook flips
        whichever child matches the answered call's tool_input (task 27 §4 —
        three-valued classifier). In this test the last child is resolved; the
        first child's thread is still parked in a long-poll. Every sibling's
        keyboard must still be stripped — not just the resolved one."""
        from permission_request_hook import handle_ask_user_question
        from permission_state_store import RequestState

        # Distinct child per question, distinct relay message id per child.
        mock_create_request.side_effect = [
            _make_request(request_id="child-1"),
            _make_request(request_id="child-2"),
        ]
        msg_ids = {"child-1": 501, "child-2": 502}

        # The last child is flipped to resolved_terminal here to simulate
        # find_pending_request_by_tool_session matching the most-recently-created
        # child when tool_input comparison cannot distinguish siblings (e.g.
        # identical questions — task 27 H4).
        def _get_request_side_effect(request_id):
            if request_id == "child-2":
                return _make_request(
                    request_id=request_id,
                    state=RequestState.RESOLVED_TERMINAL.value,
                )
            return _make_request(request_id=request_id)  # child-1 still pending

        mock_get_request.side_effect = _get_request_side_effect
        mock_wait_relay.return_value = None  # relay never answers

        def _send(child, *_a, **_k):
            return msg_ids[child.request_id]

        with patch("permission_request_hook.send_question_message", side_effect=_send):
            result = handle_ask_user_question(
                session_id="sess",
                cwd="/tmp",
                tool_input={
                    "questions": [
                        {"question": "Q1?", "options": []},
                        {"question": "Q2?", "options": []},
                    ]
                },
                workspace_name="workspace",
            )

        self.assertIsNone(result)
        # Both the first child's message (501) and the last (502) get their
        # keyboard stripped. Legacy mode → token=None. No text edit anywhere.
        cancelled = {
            call.args[0]: call for call in mock_remove_buttons.call_args_list
        }
        self.assertEqual(set(cancelled), {501, 502})
        for call in cancelled.values():
            self.assertIsNone(call.kwargs["token"])


class TestAutoDenyAtTtl(unittest.TestCase):
    """Auto-deny-with-note when a permission request goes unanswered for the TTL.

    Permission requests fail safe at the TTL (deny, never allow), carrying a note
    the agent can act on. The note distinguishes a delivery failure from a
    delivered-but-ignored request. AskUserQuestion never auto-denies (tested by
    its absence — handle_ask_user_question returns None to keep the native UI)."""

    def test_delivery_failed_note_says_retry(self):
        out = _auto_deny_output(_make_request(), delivery_failed=True)
        dec = out["hookSpecificOutput"]["decision"]
        self.assertEqual(dec["behavior"], "deny")
        self.assertNotIn("interrupt", dec)  # agent continues so it can retry
        # message must be inside decision (decision.message reaches the model);
        # root-level reason must be absent — it does not reach Claude for PermissionRequest.
        self.assertNotIn("reason", out)
        self.assertIn("message", dec)
        message = dec["message"].lower()
        self.assertIn("could not be delivered", message)
        self.assertIn("retried", message)

    def test_delivered_but_unanswered_note(self):
        out = _auto_deny_output(_make_request(), delivery_failed=False)
        dec = out["hookSpecificOutput"]["decision"]
        self.assertEqual(dec["behavior"], "deny")
        # message inside decision, no root-level reason
        self.assertNotIn("reason", out)
        self.assertIn("message", dec)
        message = dec["message"].lower()
        self.assertIn("no response", message)
        self.assertNotIn("could not be delivered", message)

    def test_note_includes_non_whitelisted_parts(self):
        with patch.object(
            permission_request_hook,
            "_format_non_whitelisted",
            return_value="not in allowlist: cowsay",
        ):
            out = _auto_deny_output(_make_request(), delivery_failed=True)
        # message inside decision, no root-level reason
        self.assertNotIn("reason", out)
        self.assertIn("cowsay", out["hookSpecificOutput"]["decision"]["message"])

    def test_record_auto_deny_transitions_pending_to_deny(self):
        req = create_request(
            session_id="auto-deny-test",
            cwd="/test",
            tool_name="Bash",
            tool_input={"command": "rm -rf /tmp/x"},
            permission_suggestions=[],
            ttl_seconds=300,
        )
        self.assertEqual(req.state, RequestState.PENDING.value)
        _record_auto_deny(req.request_id)
        self.assertEqual(get_request(req.request_id).state, RequestState.DENY.value)


class TestCrossAgentIsolation(unittest.TestCase):
    """Verify that PostToolUse from one agent doesn't cancel another agent's
    pending permission request (the cross-agent race condition)."""

    def test_different_agent_id_not_matched(self):
        """A pending request from subagent A is NOT found when searching with
        subagent B's agent_id."""
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        req = create_request(
            session_id="shared-session",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "rm -rf dist"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id="subagent-A",
        )

        # PostToolUse from a DIFFERENT agent should NOT find this request
        found = find_pending_request_by_tool_session(
            session_id="shared-session",
            tool_name="Bash",
            cwd="/project",
            agent_id="subagent-B",
        )
        self.assertIsNone(found)

        # PostToolUse from the parent session (agent_id=None) should NOT find it
        found = find_pending_request_by_tool_session(
            session_id="shared-session",
            tool_name="Bash",
            cwd="/project",
            agent_id=None,
        )
        self.assertIsNone(found)

        # PostToolUse from the SAME agent SHOULD find it
        found = find_pending_request_by_tool_session(
            session_id="shared-session",
            tool_name="Bash",
            cwd="/project",
            agent_id="subagent-A",
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.request_id, req.request_id)

    def test_parent_session_request_matched_by_parent_only(self):
        """A pending request from the parent (agent_id=None) is only found
        when searching with agent_id=None."""
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        req = create_request(
            session_id="parent-session",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "rm -rf dist"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        # Subagent's PostToolUse should NOT find parent's request
        found = find_pending_request_by_tool_session(
            session_id="parent-session",
            tool_name="Bash",
            cwd="/project",
            agent_id="some-subagent",
        )
        self.assertIsNone(found)

        # Parent's PostToolUse SHOULD find it
        found = find_pending_request_by_tool_session(
            session_id="parent-session",
            tool_name="Bash",
            cwd="/project",
            agent_id=None,
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.request_id, req.request_id)

    def test_agent_id_stored_in_request(self):
        """create_request persists agent_id so it can be filtered on."""
        from permission_state_store import create_request, get_request

        req = create_request(
            session_id="sess",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "ls"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id="agent-xyz",
        )

        loaded = get_request(req.request_id)
        self.assertEqual(loaded.agent_id, "agent-xyz")

    # ------------------------------------------------------------------
    # Task 27 — cross-call crosstalk: tool_input discriminator
    # ------------------------------------------------------------------

    def test_askuserquestion_different_question_excluded(self):
        """§7.1 regression — AskUserQuestion.

        Two pending rows, same session/tool/cwd, different questions. The first
        is resolved (reply) as Telegram does it, leaving only the second pending.
        PostToolUse fires with the *first* call's tool_input. It must find NO
        row and write nothing — the second row stays pending.
        """
        from permission_state_store import (
            RequestState,
            create_request,
            find_pending_request_by_tool_session,
            update_request_state,
        )

        # Row 1: heartbeat question (already answered via Telegram → reply)
        row1 = create_request(
            session_id="sess-aq",
            cwd="/project",
            tool_name="AskUserQuestion",
            tool_input={"question": "Heartbeat: cut it?"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )
        update_request_state(
            row1.request_id,
            RequestState.REPLY,
            resolution_source="telegram",
        )

        # Row 2: Q-531 — still pending, different question
        create_request(
            session_id="sess-aq",
            cwd="/project",
            tool_name="AskUserQuestion",
            tool_input={"question": "Q-531: biome tests/**?"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        # PostToolUse fires with the FIRST call's tool_input — must find nothing.
        found = find_pending_request_by_tool_session(
            session_id="sess-aq",
            tool_name="AskUserQuestion",
            cwd="/project",
            agent_id=None,
            tool_input={"question": "Heartbeat: cut it?"},
        )
        self.assertIsNone(found, "Second row must NOT be returned for a different question")

    def test_askuserquestion_same_question_found(self):
        """§7.3 control — a single pending AskUserQuestion answered in the TUI
        is still found when tool_input carries the matching question."""
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        req = create_request(
            session_id="sess-aq-ctrl",
            cwd="/project",
            tool_name="AskUserQuestion",
            tool_input={"question": "Deploy to prod?"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        found = find_pending_request_by_tool_session(
            session_id="sess-aq-ctrl",
            tool_name="AskUserQuestion",
            cwd="/project",
            agent_id=None,
            tool_input={"question": "Deploy to prod?"},
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.request_id, req.request_id)

    def test_bash_different_command_excluded(self):
        """§7.2 regression — Bash.

        Two pending rows, different commands. PostToolUse fires with the first
        command's tool_input. The second row must NOT be returned.
        """
        from permission_state_store import (
            RequestState,
            create_request,
            find_pending_request_by_tool_session,
            update_request_state,
        )

        # Row 1: already answered (Telegram)
        row1 = create_request(
            session_id="sess-bash",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "make build"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )
        update_request_state(
            row1.request_id,
            RequestState.REPLY,
            resolution_source="telegram",
        )

        # Row 2: still pending, different command
        create_request(
            session_id="sess-bash",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "rm -rf dist"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        # PostToolUse fires with the FIRST command — must find nothing.
        found = find_pending_request_by_tool_session(
            session_id="sess-bash",
            tool_name="Bash",
            cwd="/project",
            agent_id=None,
            tool_input={"command": "make build"},
        )
        self.assertIsNone(found, "Second row must NOT be returned for a different command")

    def test_bash_same_command_found(self):
        """§7.3 control — a single pending Bash row is still found when
        tool_input carries the matching command."""
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        req = create_request(
            session_id="sess-bash-ctrl",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "npm test"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        found = find_pending_request_by_tool_session(
            session_id="sess-bash-ctrl",
            tool_name="Bash",
            cwd="/project",
            agent_id=None,
            tool_input={"command": "npm test"},
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.request_id, req.request_id)

    def test_tool_input_none_legacy_behaviour(self):
        """§7.5 control — omitting tool_input (None) treats every row as
        "cannot_tell", preserving the pre-task-27 behaviour exactly."""
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        req = create_request(
            session_id="sess-legacy",
            cwd="/project",
            tool_name="Bash",
            tool_input={"command": "echo hello"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        # Caller omits tool_input — legacy path must still find the row.
        found = find_pending_request_by_tool_session(
            session_id="sess-legacy",
            tool_name="Bash",
            cwd="/project",
            agent_id=None,
            # tool_input intentionally omitted (defaults to None)
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.request_id, req.request_id)

    def test_empty_tool_input_row_is_cannot_tell(self):
        """§7.5 control — a row whose stored tool_input is empty (argument-less
        MCP call) is treated as "cannot_tell" and is still matched."""
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        req = create_request(
            session_id="sess-empty-ti",
            cwd="/project",
            tool_name="Bash",
            tool_input={},   # empty — no command key
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        found = find_pending_request_by_tool_session(
            session_id="sess-empty-ti",
            tool_name="Bash",
            cwd="/project",
            agent_id=None,
            tool_input={"command": "make install"},
        )
        self.assertIsNotNone(found, "Empty-input row must fall through to cannot_tell and be matched")
        self.assertEqual(found.request_id, req.request_id)

    def test_askuserquestion_alias_stripped_header_matches(self):
        """§4.2 — role-routed rows store the alias-stripped question text.

        The row holds 'Q-531' (stored by permission_request_hook after stripping
        the '@htl' alias prefix).  PostToolUse receives the realistic multi-question
        shape {'questions': [{'header': '@htl Q-531', 'question': 'Q-531'}]}.
        The comparator must extract the question string from the questions list and
        compare it against the row's stored string — so the alias prefix in 'header'
        does not trigger a "different" verdict.
        """
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        # Row stored by permission_request_hook after alias-stripping the header.
        req = create_request(
            session_id="sess-alias",
            cwd="/project",
            tool_name="AskUserQuestion",
            tool_input={"question": "Q-531"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        # PostToolUse receives the realistic multi-question payload.  The 'header'
        # field carries the original '@htl Q-531' alias prefix; 'question' holds
        # the bare text.  The comparator must use 'question', not 'header'.
        found = find_pending_request_by_tool_session(
            session_id="sess-alias",
            tool_name="AskUserQuestion",
            cwd="/project",
            agent_id=None,
            tool_input={"questions": [{"header": "@htl Q-531", "question": "Q-531"}]},
        )
        self.assertIsNotNone(found, "alias-prefixed header must not prevent a match")
        self.assertEqual(found.request_id, req.request_id)

    def test_askuserquestion_updatedinput_answers_merge_matches(self):
        """§4.2 — Telegram-answered calls arrive at PostToolUse with updatedInput applied.

        When the relay answers a question, permission_request_hook returns
        {**tool_input, 'answers': {...}} as updatedInput (hook lines 1342-1352).
        The 'answers' key is merged into the dict that PostToolUse passes back to the
        store.  The comparator must compare question strings, not the whole dict, so
        the extra 'answers' key does not trigger a "different" verdict.

        This is the second of two live transformations §4.2 says the comparator must
        be immune to; the alias-stripped-header test covers the first.
        """
        from permission_state_store import (
            create_request,
            find_pending_request_by_tool_session,
        )

        # Row stored with the bare question text.
        req = create_request(
            session_id="sess-updatedinput",
            cwd="/project",
            tool_name="AskUserQuestion",
            tool_input={"question": "Deploy now?"},
            permission_suggestions=[],
            ttl_seconds=300,
            agent_id=None,
        )

        # PostToolUse receives the Telegram-enriched payload: original tool_input
        # plus an 'answers' key added by updatedInput ({**tool_input, 'answers': ...}).
        found = find_pending_request_by_tool_session(
            session_id="sess-updatedinput",
            tool_name="AskUserQuestion",
            cwd="/project",
            agent_id=None,
            tool_input={"question": "Deploy now?", "answers": {"Deploy now?": "yes"}},
        )
        self.assertIsNotNone(found, "updatedInput answers merge must not prevent a match")
        self.assertEqual(found.request_id, req.request_id)


class _FakeRelayClient:
    """Stand-in for ``RelayClient``: records the (server_url, token) it was
    built with and swallows every relay call."""

    def __init__(self, server_url, installation_token):
        self.server_url = server_url
        self.token = installation_token

    def __getattr__(self, name):  # any relay method is a no-op MagicMock
        mock = MagicMock(name=name)
        setattr(self, name, mock)
        return mock


def _router_state(tpr, **overrides):
    """Context managers pinning the router's client-registry globals.

    Every test that touches the registry must patch all of them so nothing
    leaks into the next test (or the developer's real relay config).

    ``_clients`` is now the single source of truth; ``_default_token`` points at
    the default entry inside it (Issue 3 unification). Pass both together:
        _router_state(tpr,
                      _default_token="__td__",
                      _clients={"__td__": default_mock, "rly_ux": role_mock},
                      _server_url="https://relay.example")
    """
    state = {
        "TELEGRAM_ENABLED": True,
        "_default_token": None,
        "_clients": {},
        "_server_url": None,
    }
    state.update(overrides)
    return [patch.object(tpr, key, value) for key, value in state.items()]


class TestClientRegistry(unittest.TestCase):
    """``_client`` is a token-keyed registry over one shared server_url."""

    def setUp(self):
        import telegram_permission_router as tpr
        self.tpr = tpr

    def test_client_none_returns_default_client(self):
        default = object()
        with patch.object(self.tpr, "TELEGRAM_ENABLED", True), \
             patch.object(self.tpr, "_default_token", "__td__"), \
             patch.object(self.tpr, "_clients", {"__td__": default}), \
             patch.object(self.tpr, "_server_url", "https://relay.example"):
            self.assertIs(self.tpr._client(), default)
            self.assertIs(self.tpr._client(None), default)

    def test_client_token_is_distinct_and_memoized(self):
        default = object()
        with patch.object(self.tpr, "TELEGRAM_ENABLED", True), \
             patch.object(self.tpr, "RelayClient", _FakeRelayClient), \
             patch.object(self.tpr, "_default_token", "__td__"), \
             patch.object(self.tpr, "_clients", {"__td__": default}), \
             patch.object(self.tpr, "_server_url", "https://relay.example"):
            first = self.tpr._client("rly_x")
            second = self.tpr._client("rly_x")
            other = self.tpr._client("rly_y")

            self.assertIsNot(first, default)
            self.assertIs(first, second)  # same token -> same object
            self.assertIsNot(first, other)
            # Built on the shared server_url with its own token.
            self.assertEqual(first.server_url, "https://relay.example")
            self.assertEqual(first.token, "rly_x")
            self.assertEqual(other.token, "rly_y")

    def test_client_raises_when_relay_disabled(self):
        with patch.object(self.tpr, "TELEGRAM_ENABLED", False), \
             patch.object(self.tpr, "_default_token", "__td__"), \
             patch.object(self.tpr, "_clients", {"__td__": object()}), \
             patch.object(self.tpr, "_server_url", "https://relay.example"):
            with self.assertRaises(self.tpr.RelayError):
                self.tpr._client()
            with self.assertRaises(self.tpr.RelayError):
                self.tpr._client("rly_x")

    def test_client_raises_when_server_url_unknown(self):
        """The ``RelayClient.from_config`` fallback leaves ``_server_url``
        unknown; role destinations are then unreachable but the default one
        still works."""
        default = object()
        with patch.object(self.tpr, "TELEGRAM_ENABLED", True), \
             patch.object(self.tpr, "RelayClient", _FakeRelayClient), \
             patch.object(self.tpr, "_default_token", "__td__"), \
             patch.object(self.tpr, "_clients", {"__td__": default}), \
             patch.object(self.tpr, "_server_url", None):
            self.assertIs(self.tpr._client(), default)
            with self.assertRaises(self.tpr.RelayError):
                self.tpr._client("rly_x")


class TestLoadTelegramConfig(unittest.TestCase):
    """``load_telegram_config`` reads credentials through ``roles_config`` and
    degrades to ``RelayClient.from_config`` when that module is missing."""

    def setUp(self):
        import telegram_permission_router as tpr
        self.tpr = tpr
        self.tmp = tempfile.mkdtemp(prefix="claude-hooks-relaycfg-")
        self.cfg = Path(self.tmp) / "config.toml"
        self.cfg.write_text(
            'server_url = "https://relay.example"\n'
            'installation_token = "rly_default"\n'
            "\n[roles]\nux = \"rly_ux\"\n"
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builds_default_client_from_bindings(self):
        tpr = self.tpr
        with patch.object(tpr, "RelayClient", _FakeRelayClient), \
             patch.object(tpr, "RELAY_CONFIG_FILE", self.cfg), \
             patch.object(tpr, "TELEGRAM_ENABLED", False), \
             patch.object(tpr, "RELAY_CONFIG_SOURCE", "unknown"), \
             patch.object(tpr, "_default_token", None), \
             patch.object(tpr, "_clients", {}), \
             patch.object(tpr, "_server_url", None):
            tpr.load_telegram_config()

            self.assertTrue(tpr.TELEGRAM_ENABLED)
            self.assertEqual(tpr._server_url, "https://relay.example")
            self.assertEqual(tpr._default_token, "rly_default")
            self.assertEqual(tpr._clients["rly_default"].token, "rly_default")
            # _client(None) and _client("rly_default") return the same object —
            # the registry is the single source of truth.
            self.assertIs(tpr._client(None), tpr._clients["rly_default"])
            self.assertIs(tpr._client("rly_default"), tpr._clients["rly_default"])

    def test_falls_back_to_from_config_when_roles_config_missing(self):
        """A stale ~/.claude/hooks/ without roles_config must still produce a
        working default client — today's behaviour, not a lost Telegram."""
        tpr = self.tpr
        fake_cls = MagicMock()
        sentinel = object()
        fake_cls.from_config.return_value = sentinel
        with patch.object(tpr, "roles_config", None), \
             patch.object(tpr, "RelayClient", fake_cls), \
             patch.object(tpr, "RELAY_CONFIG_FILE", self.cfg), \
             patch.object(tpr, "TELEGRAM_ENABLED", False), \
             patch.object(tpr, "RELAY_CONFIG_SOURCE", "unknown"), \
             patch.object(tpr, "_default_token", None), \
             patch.object(tpr, "_clients", {}), \
             patch.object(tpr, "_server_url", "stale"):
            tpr.load_telegram_config()

            self.assertTrue(tpr.TELEGRAM_ENABLED)
            fake_cls.from_config.assert_called_once_with(self.cfg)
            # Unknown server_url -> role destinations unreachable, default fine.
            self.assertIsNone(tpr._server_url)
            # Default client is stored in the registry under a sentinel key;
            # _client(None) reaches it via _default_token.
            self.assertIn(tpr._default_token, tpr._clients)
            self.assertIs(tpr._clients[tpr._default_token], sentinel)
            self.assertIs(tpr._client(), sentinel)

    def test_import_guard_survives_non_importerror_in_roles_config(self):
        """The module-level guard is ``except Exception``, not ``except ImportError``.

        A stale/partially-broken roles_config.py that raises SyntaxError at
        import time must still degrade to the RelayClient.from_config() path
        rather than losing Telegram — the guard must survive any import failure,
        not only a missing file. Simulate by poisoning sys.modules so the import
        raises AttributeError (a non-ImportError) when the router tries to access
        the module.
        """
        import builtins as _builtins
        tpr = self.tpr
        fake_cls = MagicMock()
        sentinel = object()
        fake_cls.from_config.return_value = sentinel

        original_import = _builtins.__import__

        def _raise_syntax_error(name, *args, **kwargs):
            if name == "roles_config":
                raise SyntaxError("simulated broken roles_config.py")
            return original_import(name, *args, **kwargs)

        # Snapshot all module globals that the reload will re-initialise.
        # The reload is necessary to trigger the module-level import guard, but
        # it leaves every global at its "freshly imported" initial value — which
        # may differ from whatever the suite had set up before this test ran.
        # Restoring via addCleanup (not a bare finally statement) guarantees the
        # snapshot is applied even when the test raises an exception mid-way.
        _pre_test_globals = {
            "roles_config": tpr.roles_config,
            "TELEGRAM_ENABLED": tpr.TELEGRAM_ENABLED,
            "RELAY_CONFIG_SOURCE": tpr.RELAY_CONFIG_SOURCE,
            "_clients": tpr._clients,
            "_clients_lock": tpr._clients_lock,
            "_default_token": tpr._default_token,
            "_server_url": tpr._server_url,
            "RelayClient": tpr.RelayClient,
            "Answer": tpr.Answer,
            "MessageHandle": tpr.MessageHandle,
            "NotBoundError": tpr.NotBoundError,
            "RelayError": tpr.RelayError,
        }
        _saved_sys_mod = sys.modules.get("roles_config")

        def _restore_module():
            # Restore sys.modules entry (idempotent with the finally block below).
            if _saved_sys_mod is not None:
                sys.modules["roles_config"] = _saved_sys_mod
            else:
                sys.modules.pop("roles_config", None)
            # Restore every snapshotted global directly — no second reload, so
            # this cleanup cannot introduce a new ordering dependency of its own.
            for _attr, _val in _pre_test_globals.items():
                setattr(tpr, _attr, _val)

        self.addCleanup(_restore_module)

        # Remove any cached copy so the guard's import actually fires.
        saved = sys.modules.pop("roles_config", None)
        try:
            with patch.object(_builtins, "__import__", side_effect=_raise_syntax_error), \
                 patch.object(tpr, "RelayClient", fake_cls), \
                 patch.object(tpr, "RELAY_CONFIG_FILE", self.cfg), \
                 patch.object(tpr, "TELEGRAM_ENABLED", False), \
                 patch.object(tpr, "RELAY_CONFIG_SOURCE", "unknown"), \
                 patch.object(tpr, "_default_token", None), \
                 patch.object(tpr, "_clients", {}), \
                 patch.object(tpr, "_server_url", "stale"):
                # Reload the module so its top-level guard fires under the patched
                # import; capture the resulting roles_config binding.
                import importlib
                import telegram_permission_router as _tpr_mod
                importlib.reload(_tpr_mod)
                # The guard must have caught the SyntaxError and set roles_config=None.
                self.assertIsNone(_tpr_mod.roles_config)
        finally:
            if saved is not None:
                sys.modules["roles_config"] = saved
            else:
                sys.modules.pop("roles_config", None)
            # Module globals are restored by _restore_module() via addCleanup,
            # which runs after tearDown and is robust to mid-test failure.
            # A second importlib.reload() here would re-initialise all globals
            # and defeat the snapshot/restore above.


class TestQuestionBodyRendering(unittest.TestCase):
    """``render_question_body`` is the pure body builder; with no role context
    its output is byte-identical to the pre-roles message."""

    SINGLE_INPUT = {
        "question": "Sidebar or top nav?",
        "header": "Layout",
        "options": [
            {"label": "Sidebar", "description": "Left rail"},
            {"label": "Top nav"},
        ],
    }
    # Captured from the implementation as it stood before task 15-02.
    SINGLE_BODY = "\n".join([
        "<b>Question</b> — leangeeks",
        "",
        "<b><i>Layout</i></b>",
        "",
        "Sidebar or top nav?",
        "",
        "<i>Tap a number below, or reply with text:</i>",
        "",
        "<b>1. Sidebar</b>",
        "    <i>Left rail</i>",
        "",
        "<b>2. Top nav</b>",
    ])

    MULTI_INPUT = {
        "question": "Which shades?",
        "header": "Palette",
        "multiSelect": True,
        "options": [
            {"label": "Blue"},
            {"label": "Green", "description": "Forest"},
        ],
    }
    MULTI_BODY = "\n".join([
        "<b>Question</b> — leangeeks",
        "",
        "<b><i>Palette</i></b>",
        "",
        "Which shades?",
        "",
        "<i>Tap numbers to toggle (select as many as you like), "
        "then tap ✓ Submit. Or reply with text:</i>",
        "",
        "<b>1. Blue</b>",
        "",
        "<b>2. Green</b>",
        "    <i>Forest</i>",
    ])

    def setUp(self):
        import telegram_permission_router as tpr
        self.tpr = tpr

    def _sent_text(self, request, **kwargs):
        captured = {}

        def _fake_send_relay(**kw):
            captured.update(kw)
            return 1

        with patch.object(self.tpr, "_send_relay", side_effect=_fake_send_relay), \
             patch.object(self.tpr, "set_telegram_message_id"):
            self.tpr.send_question_message(request, "leangeeks", 0, 1, **kwargs)
        return captured

    def test_single_select_body_unchanged(self):
        req = _make_request(tool_name="AskUserQuestion", tool_input=self.SINGLE_INPUT)
        self.assertEqual(
            self.tpr.render_question_body(req, "leangeeks", 0, 1), self.SINGLE_BODY
        )
        self.assertEqual(self._sent_text(req)["text"], self.SINGLE_BODY)

    def test_multi_select_body_unchanged(self):
        req = _make_request(tool_name="AskUserQuestion", tool_input=self.MULTI_INPUT)
        self.assertEqual(
            self.tpr.render_question_body(req, "leangeeks", 0, 1), self.MULTI_BODY
        )
        self.assertEqual(self._sent_text(req)["text"], self.MULTI_BODY)

    def test_role_title_notes_and_banner_render_under_the_title(self):
        req = _make_request(tool_name="AskUserQuestion", tool_input=self.SINGLE_INPUT)
        body = self.tpr.render_question_body(
            req,
            "leangeeks",
            0,
            1,
            role_title="UX/UI designer",
            notes=("Unknown role @uxx — routed to Operator.",),
            banner="@ux hasn't answered in 15m — you can decide instead.",
        )
        lines = body.split("\n")
        self.assertEqual(lines[0], "<b>Question</b> — leangeeks")
        # Banner sits above the ``for:`` line; notes below it.
        self.assertEqual(
            lines[1], "⏳ @ux hasn't answered in 15m — you can decide instead."
        )
        self.assertEqual(lines[2], "<i>for: UX/UI designer</i>")
        self.assertEqual(lines[3], "⚠️ Unknown role @uxx — routed to Operator.")
        self.assertEqual(lines[4], "")
        # Everything after the inserted block is unchanged.
        self.assertEqual("\n".join(lines[4:]), "\n".join(self.SINGLE_BODY.split("\n")[1:]))

    def test_role_context_is_html_escaped(self):
        req = _make_request(tool_name="AskUserQuestion", tool_input=self.SINGLE_INPUT)
        body = self.tpr.render_question_body(
            req, "leangeeks", 0, 1, role_title="A<&>B", notes=("n<&>",), banner="b<&>"
        )
        self.assertIn("<i>for: A&lt;&amp;&gt;B</i>", body)
        self.assertIn("⚠️ n&lt;&amp;&gt;", body)
        self.assertIn("⏳ b&lt;&amp;&gt;", body)

    def test_send_question_message_forwards_all_role_arguments(self):
        """The four keyword-only parameters must reach the renderer verbatim —
        a send that routes correctly but renders no role context is the easy
        mistake here."""
        req = _make_request(tool_name="AskUserQuestion", tool_input=self.SINGLE_INPUT)
        seen = {}

        def _fake_render(*args, **kwargs):
            seen.update(kwargs)
            return "BODY"

        captured = {}
        with patch.object(self.tpr, "render_question_body", side_effect=_fake_render), \
             patch.object(self.tpr, "_send_relay",
                          side_effect=lambda **kw: (captured.update(kw), 5)[1]), \
             patch.object(self.tpr, "set_telegram_message_id"):
            msg_id = self.tpr.send_question_message(
                req,
                "leangeeks",
                0,
                1,
                group_id="g",
                token="rly_ux",
                role_title="UX/UI designer",
                notes=("note",),
                banner="banner",
            )

        self.assertEqual(msg_id, 5)
        self.assertIsInstance(msg_id, int)  # return type must stay an int
        self.assertEqual(seen["role_title"], "UX/UI designer")
        self.assertEqual(seen["notes"], ("note",))
        self.assertEqual(seen["banner"], "banner")
        self.assertEqual(captured["token"], "rly_ux")
        self.assertEqual(captured["text"], "BODY")


class TestTokenRouting(unittest.TestCase):
    """Every send/wait/cancel/edit helper honours an explicit ``token`` and
    keeps using the default client when none is given."""

    def setUp(self):
        import telegram_permission_router as tpr
        self.tpr = tpr
        self.default = MagicMock(name="default")
        self.role = MagicMock(name="role")
        self._patches = _router_state(
            tpr,
            _default_token="__td__",
            _clients={"__td__": self.default, "rly_ux": self.role},
            _server_url="https://relay.example",
        )
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])

    def test_send_relay_routes_by_token(self):
        self.role.send_message.return_value = MagicMock(message_id=11)
        mid = self.tpr._send_relay(
            text="t", keyboard=None, kind="question", reply_required=True,
            request_id="r", token="rly_ux",
        )
        self.assertEqual(mid, 11)
        self.role.send_message.assert_called_once()
        self.default.send_message.assert_not_called()

    def test_send_relay_defaults_to_default_client(self):
        self.default.send_message.return_value = MagicMock(message_id=12)
        mid = self.tpr._send_relay(
            text="t", keyboard=None, kind="question", reply_required=True,
            request_id="r",
        )
        self.assertEqual(mid, 12)
        self.default.send_message.assert_called_once()
        self.role.send_message.assert_not_called()

    def test_remove_inline_buttons_routes_by_token(self):
        self.assertTrue(self.tpr.remove_inline_buttons(7, token="rly_ux"))
        self.role.cancel_message.assert_called_once_with(7)
        self.default.cancel_message.assert_not_called()

        self.assertTrue(self.tpr.remove_inline_buttons(8))
        self.default.cancel_message.assert_called_once_with(8)

    def test_no_edit_message_text_helper_remains(self):
        """57-05: the client text-edit helper is retired — the relay owns every
        Telegram-visible edit after creation, so the router grew no
        ``edit_message_text`` and nothing on the module composes answer text."""
        self.assertFalse(hasattr(self.tpr, "edit_message_text"))
        self.assertFalse(hasattr(self.tpr, "finalize_message"))

    def test_delete_message_routes_by_token(self):
        self.assertTrue(self.tpr.delete_message(7, token="rly_ux"))
        self.role.delete_message.assert_called_once_with(7)
        self.default.delete_message.assert_not_called()

        self.assertTrue(self.tpr.delete_message(8))
        self.default.delete_message.assert_called_once_with(8)

    def test_wait_for_relay_answer_routes_by_token(self):
        self.role.wait_for_answer.return_value = MagicMock(
            state="answered", answer={"via": "button", "value": "qa0"}
        )
        answer = self.tpr.wait_for_relay_answer(7, timeout=1, token="rly_ux")
        self.assertEqual(answer, {"via": "button", "value": "qa0"})
        self.role.wait_for_answer.assert_called_once_with(
            7, timeout=1, long_poll_chunk=5
        )
        self.default.wait_for_answer.assert_not_called()

    def test_send_question_message_routes_by_token(self):
        self.role.send_message.return_value = MagicMock(message_id=13)
        req = _make_request(
            tool_name="AskUserQuestion",
            tool_input={"question": "q", "options": [{"label": "A"}]},
        )
        with patch.object(self.tpr, "set_telegram_message_id"):
            mid = self.tpr.send_question_message(req, "ws", 0, 1, token="rly_ux")
        self.assertEqual(mid, 13)
        self.role.send_message.assert_called_once()
        self.default.send_message.assert_not_called()

    def test_default_destination_helpers_have_no_token_parameter(self):
        """Permissions and idle notifications are default-destination only
        (brd §6) — they must not grow a ``token`` knob."""
        for fn in (self.tpr.send_permission_message, self.tpr.send_idle_notification):
            self.assertNotIn(
                "token", inspect.signature(fn).parameters, f"{fn.__name__} gained token"
            )


class TestFinalizeMessage(unittest.TestCase):
    """The relay-finalize path is retired (57-05).

    The webhook composes and edits the answered render eagerly (57-04), so the
    router keeps no compose-and-PATCH helper: a second author would race the
    eager edit and a PATCH-of-record would persist the ``✅`` marker into
    ``payload_json`` for the next render to append again. What survives here is
    the keyboard strip, ``remove_inline_buttons``, tested in TestTokenRouting.
    """

    def setUp(self):
        import telegram_permission_router as tpr
        self.tpr = tpr
        self.default = MagicMock(name="default")
        self.role = MagicMock(name="role")
        self._patches = _router_state(
            tpr,
            _default_token="__td__",
            _clients={"__td__": self.default, "rly_ux": self.role},
            _server_url="https://relay.example",
        )
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])

    def test_no_finalize_helper_remains(self):
        """The dead path is deleted, not stubbed: neither the composer nor its
        transport helper exists on the module."""
        self.assertFalse(hasattr(self.tpr, "finalize_message"))
        self.assertFalse(hasattr(self.tpr, "edit_message_text"))

    def test_the_keyboard_strip_lands_on_the_tokens_client_alone(self):
        """The one finalize affordance left to a client — stripping the keyboard
        of a message the webhook did not answer — routes by token and never
        touches the message text."""
        self.assertTrue(self.tpr.remove_inline_buttons(7, token="rly_ux"))
        self.assertEqual(
            [name for name, _a, _k in self.role.mock_calls],
            ["cancel_message"],
        )
        self.assertEqual(self.default.mock_calls, [])


class TestPostToolRoleRevoke(unittest.TestCase):
    """PostToolUse re-resolves ``role`` -> token so it revokes against the chat
    the message actually went to."""

    ROLES_TOML = (
        'default = "operator"\n'
        "\n[role.operator]\ntitle = \"Operator\"\n"
        "\n[role.ux]\naliases = [\"design\"]\ntitle = \"UX/UI designer\"\n"
    )
    BINDINGS_TOML = (
        'server_url = "https://relay.example"\n'
        'installation_token = "rly_op"\n'
        "\n[roles]\nux = \"rly_ux\"\n"
    )

    def setUp(self):
        import posttool_hook
        import roles_config
        self.posttool_hook = posttool_hook
        self.roles_config = roles_config

        self.tmp = tempfile.mkdtemp(prefix="claude-hooks-roles-")
        ws = Path(self.tmp) / "workspace"
        (ws / ".claude").mkdir(parents=True)
        (ws / ".claude" / "roles.toml").write_text(self.ROLES_TOML)
        self.workspace = str(ws)

        bindings_path = Path(self.tmp) / "config.toml"
        bindings_path.write_text(self.BINDINGS_TOML)
        self.bindings = roles_config.load_bindings(bindings_path)

        # find_roles_file walks *up* the filesystem and honours
        # CLAUDE_PROJECT_DIR, which is set inside a Claude Code session — pin it
        # at the fixture so the walk cannot reach real config.
        env = patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": self.workspace})
        env.start()
        self.addCleanup(env.stop)
        # load_bindings() with no argument would read the developer's real
        # ~/.config/claude-tg-relay/config.toml.
        binds = patch.object(
            roles_config, "load_bindings", lambda *a, **k: self.bindings
        )
        binds.start()
        self.addCleanup(binds.stop)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _revoke(self, request):
        # revoke_telegram_message was moved to telegram_permission_router (epic
        # 26-02); posttool_hook now delegates to it.
        tpr = self.posttool_hook.telegram_permission_router
        with patch.object(tpr, "remove_inline_buttons") as remove, \
             patch.object(tpr, "set_message_reaction", return_value=True) as react:
            ok = tpr.revoke_telegram_message(request)
        return ok, remove, react

    def test_role_tagged_request_revoked_through_the_roles_client(self):
        req = _make_request(
            cwd=self.workspace, role="ux", telegram_message_id=99,
        )
        ok, remove, react = self._revoke(req)
        self.assertTrue(ok)
        remove.assert_called_once_with(99, token="rly_ux")
        react.assert_called_once_with(99, "✅")

    def test_request_without_role_uses_the_default_client(self):
        req = _make_request(cwd=self.workspace, telegram_message_id=99)
        ok, remove, _ = self._revoke(req)
        self.assertTrue(ok)
        remove.assert_called_once_with(99, token=None)

    def test_resolution_failure_falls_back_to_the_default_client(self):
        req = _make_request(cwd=self.workspace, role="ux", telegram_message_id=99)
        with patch.object(
            self.roles_config, "load_catalog", side_effect=RuntimeError("broken")
        ):
            ok, remove, _ = self._revoke(req)
        self.assertTrue(ok)
        remove.assert_called_once_with(99, token=None)

    def test_no_roles_catalog_falls_back_to_the_default_client(self):
        """A row tagged with a role whose workspace has since lost its
        roles.toml still revokes — against the default client."""
        empty = tempfile.mkdtemp(prefix="claude-hooks-noroles-")
        self.addCleanup(lambda: __import__("shutil").rmtree(empty, ignore_errors=True))
        req = _make_request(cwd=empty, role="ux", telegram_message_id=99)
        with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": empty}):
            ok, remove, _ = self._revoke(req)
        self.assertTrue(ok)
        remove.assert_called_once_with(99, token=None)

    def test_unknown_role_id_falls_back_to_the_default_role_token(self):
        """An unknown role id resolves through 15-01's fallback chain to the
        default role — whose token is the machine's default installation."""
        req = _make_request(cwd=self.workspace, role="ghost", telegram_message_id=99)
        ok, remove, _ = self._revoke(req)
        self.assertTrue(ok)
        remove.assert_called_once_with(99, token="rly_op")


# ── Helpers shared by TestAliasRouting ────────────────────────────────────────

def _make_catalog(default="operator", roles=None, workspace_id="leangeeks"):
    """Build a minimal RoleCatalog fixture for alias-routing tests."""
    import roles_config as rc
    if roles is None:
        roles = {
            "operator": rc.Role(
                role_id="operator", title="Operator",
                aliases=("operator", "op"), escalate_after=None,
            ),
            "ux": rc.Role(
                role_id="ux", title="UX/UI designer",
                aliases=("ux", "design"), escalate_after=None,
            ),
        }
    alias_index = {}
    for rid, role in roles.items():
        for a in role.aliases:
            alias_index[a] = rid
    return rc.RoleCatalog(
        workspace_id=workspace_id,
        default_role=default,
        roles=roles,
        alias_index=alias_index,
        errors=(),
        path=None,
    )


def _make_bindings(default_token="rly_op", roles=None, server_url="https://relay.example"):
    """Build a minimal Bindings fixture for alias-routing tests."""
    import roles_config as rc
    return rc.Bindings(
        server_url=server_url,
        default_token=default_token,
        roles=roles or {"ux": "rly_ux"},
        workspace_roles={},
        escalate_after={},
        workspace_escalate_after={},
        errors=(),
    )


class TestAliasRouting(unittest.TestCase):
    """handle_ask_user_question: alias resolution, mixed-role rejection,
    send-failure retry, and the compatibility floor (no roles.toml)."""

    def setUp(self):
        import permission_request_hook as hook
        import telegram_permission_router as tpr
        import roles_config as rc
        self.hook = hook
        self.tpr = tpr
        self.rc = rc

        self.catalog = _make_catalog()
        self.bindings = _make_bindings()

        # A minimal _send_relay capture helper used by several tests.
        self._sends = []

    # ── Compatibility floor ────────────────────────────────────────────────────

    def test_no_roles_toml_identical_relay_payload(self):
        """No roles.toml (catalog=None) → identical relay call to pre-15-03.

        The compatibility-floor criterion is asserted on the recorded relay
        call, not merely the return value (first standing risk in state.md).
        """
        import permission_request_hook as hook
        captured = []

        def _capture_send(**kw):
            captured.append(kw)
            return 100

        with patch("roles_config.load_catalog", return_value=None), \
             patch("roles_config.load_bindings", return_value=_make_bindings()), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_capture_send), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = hook.handle_ask_user_question(
                session_id="sess",
                cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Sidebar or top nav?",
                     "header": "Layout",
                     "options": [{"label": "Sidebar"}, {"label": "Top"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNotNone(result)
        self.assertEqual(len(captured), 1)
        call = captured[0]
        # Token must be None (default client — no role routing).
        self.assertIsNone(call["token"])
        # Body must NOT contain a "for:" role line or any ⚠️ note.
        self.assertNotIn("for:", call["text"])
        self.assertNotIn("⚠️", call["text"])
        # Body must contain the header and question verbatim.
        self.assertIn("Layout", call["text"])
        self.assertIn("Sidebar or top nav?", call["text"])
        # updatedInput preserves original tool_input (raw header untouched).
        answers = result["updatedInput"]["answers"]
        self.assertIn("Sidebar or top nav?", answers)

    def test_no_roles_toml_no_role_in_state_store(self):
        """Legacy mode: create_request must NOT receive a role argument."""
        import permission_request_hook as hook

        with patch("roles_config.load_catalog", return_value=None), \
             patch("roles_config.load_bindings", return_value=_make_bindings()), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", return_value=42), \
             patch("telegram_permission_router.set_telegram_message_id"), \
             patch("permission_request_hook.create_request",
                   return_value=_make_request()) as mock_cr:
            hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [{"question": "Q?", "options": []}]},
                workspace_name="ws",
            )

        mock_cr.assert_called_once()
        self.assertIsNone(mock_cr.call_args.kwargs.get("role"))

    # ── Role-tagged routing ────────────────────────────────────────────────────

    def test_ux_tag_routes_to_ux_token(self):
        """@ux Layout → sent to rly_ux, for: UX/UI designer, header stripped."""
        captured = []

        def _se(**kw):
            captured.append(kw)
            return 200

        with patch("roles_config.load_catalog", return_value=self.catalog), \
             patch("roles_config.load_bindings", return_value=self.bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Sidebar or top nav?",
                     "header": "@ux Layout",
                     "options": [{"label": "Sidebar"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNotNone(result)
        self.assertEqual(len(captured), 1)
        call = captured[0]
        # Routed to the ux token.
        self.assertEqual(call["token"], "rly_ux")
        # for: line present.
        self.assertIn("for: UX/UI designer", call["text"])
        # Alias stripped from rendered header (only "Layout" remains, not "@ux").
        self.assertIn("Layout", call["text"])
        self.assertNotIn("@ux", call["text"])
        # updatedInput retains the raw header (terminal chip untouched).
        orig_qs = result["updatedInput"]["questions"]
        self.assertEqual(orig_qs[0]["header"], "@ux Layout")

    def test_untagged_question_in_roles_workspace_goes_to_default(self):
        """No alias → default token, for: Operator shown."""
        captured = []

        def _se(**kw):
            captured.append(kw)
            return 300

        with patch("roles_config.load_catalog", return_value=self.catalog), \
             patch("roles_config.load_bindings", return_value=self.bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Any Q?", "header": "NoAlias", "options": [{"label": "A"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNotNone(result)
        call = captured[0]
        self.assertEqual(call["token"], "rly_op")
        self.assertIn("for: Operator", call["text"])

    def test_unknown_alias_routes_to_default_with_warning(self):
        """@uxx (unknown) → default token, ⚠️ note in body."""
        captured = []

        def _se(**kw):
            captured.append(kw)
            return 400

        with patch("roles_config.load_catalog", return_value=self.catalog), \
             patch("roles_config.load_bindings", return_value=self.bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q?", "header": "@uxx Something", "options": [{"label": "A"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNotNone(result)
        call = captured[0]
        self.assertEqual(call["token"], "rly_op")
        # Full exact phrase sourced from roles_config (15-01 owns it).
        # A loose substring check would pass even if the wording regressed.
        self.assertIn("Unknown role @uxx — routed to Operator.", call["text"])

    def test_role_no_binding_routes_to_default_with_note(self):
        """Role exists in catalog but has no binding → default + ⚠️ Intended for."""
        rc = self.rc
        import roles_config as _rc

        # Build a catalog with an "arch" role but no binding for it.
        arch_role = _rc.Role(
            role_id="arch", title="Tech lead",
            aliases=("arch",), escalate_after=None,
        )
        catalog = _make_catalog(roles={
            "operator": _rc.Role(
                role_id="operator", title="Operator",
                aliases=("operator",), escalate_after=None,
            ),
            "arch": arch_role,
        })
        # Bindings: only default token, no "arch" entry.
        bindings = _make_bindings(default_token="rly_op", roles={})

        captured = []

        def _se(**kw):
            captured.append(kw)
            return 500

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "DB?", "header": "@arch Storage", "options": [{"label": "PG"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNotNone(result)
        call = captured[0]
        self.assertEqual(call["token"], "rly_op")
        # Full exact phrase from roles_config.resolve_destination (line 544).
        self.assertIn(
            "Intended for Tech lead — not reachable from this machine.",
            call["text"],
        )

    # ── Mixed-role rejection ───────────────────────────────────────────────────

    def test_two_distinct_roles_returns_deny_mixed(self):
        """Two questions targeting different roles → deny, zero relay sends,
        zero state-store rows."""
        import os
        import roles_config as _rc
        catalog = _make_catalog()
        bindings = _make_bindings()

        send_calls = []
        create_calls = []

        # Count rows in the isolated state store BEFORE the call.
        # The runner redirects CLAUDE_PERMISSION_STATE_FILE to a temp dir
        # (run_all_tests.py / conftest.py), so this never touches the
        # developer's real ~/.claude/permission_requests.jsonl.
        _state_file = os.environ.get("CLAUDE_PERMISSION_STATE_FILE", "")

        def _row_count():
            if not _state_file or not os.path.exists(_state_file):
                return 0
            with open(_state_file) as _f:
                return sum(1 for _l in _f if _l.strip())

        rows_before = _row_count()

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("telegram_permission_router._send_relay",
                   side_effect=lambda **kw: (send_calls.append(kw), 1)[1]), \
             patch("permission_request_hook.create_request",
                   side_effect=lambda **kw: (create_calls.append(kw), _make_request())[1]):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q1?", "header": "@ux Layout", "options": []},
                    {"question": "Q2?", "header": "@op Something", "options": []},
                ]},
                workspace_name="leangeeks",
            )

        # Must return a deny_mixed_roles decision with the full task-specified
        # reason string — both the dynamic count+alias pairs and the static
        # explanatory tail that the hook owns.
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "deny_mixed_roles")
        self.assertEqual(
            result["reason"],
            "This AskUserQuestion call addressed 2 different human roles "
            "(@ux -> UX/UI designer, @op -> Operator). "
            "Each call must target exactly one role, because a question group cannot "
            "span two Telegram chats. Split this into one AskUserQuestion call per role.",
        )
        # Zero relay sends and zero mock create_request calls.
        self.assertEqual(len(send_calls), 0)
        self.assertEqual(len(create_calls), 0)
        # Zero rows written to the isolated state store (direct file count —
        # absence-of-error is not sufficient per task spec).
        self.assertEqual(
            _row_count(), rows_before,
            "Mixed-role deny must not write any state-store rows",
        )

    def test_deny_mixed_roles_becomes_behavior_deny(self):
        """build_output_decision maps deny_mixed_roles → behavior: deny with decision.message."""
        from permission_request_hook import build_output_decision
        out = build_output_decision(
            {"action": "deny_mixed_roles",
             "reason": "This AskUserQuestion call addressed 2 different human roles..."},
            _make_request(),
        )
        self.assertIsNotNone(out)
        dec = out["hookSpecificOutput"]["decision"]
        self.assertEqual(dec["behavior"], "deny")
        # message must be inside decision (decision.message reaches the model);
        # root-level reason must be absent — it is not part of PermissionRequest contract.
        self.assertIn("message", dec)
        self.assertNotIn("reason", out)
        self.assertIn("2 different human roles", dec["message"])

    def test_deny_mixed_roles_emitted_json_shape(self):
        """Emitted JSON: message inside decision, round-trips cleanly.

        The correct wire shape for PermissionRequest deny-with-explanation is
        decision.message (per deny_reason_mechanism.md). Root-level reason does
        not reach Claude for PermissionRequest — only decision.message does.
        This test directly asserts the wire shape the harness parses.
        """
        from permission_request_hook import build_output_decision
        _full_reason = (
            "This AskUserQuestion call addressed 2 different human roles "
            "(@ux -> UX/UI designer, @op -> Operator). "
            "Each call must target exactly one role, because a question group cannot "
            "span two Telegram chats. Split this into one AskUserQuestion call per role."
        )
        out = build_output_decision(
            {"action": "deny_mixed_roles", "reason": _full_reason},
            _make_request(),
        )
        self.assertIsNotNone(out)
        # message inside decision, no root-level reason
        self.assertNotIn("reason", out)
        self.assertIn("message", out["hookSpecificOutput"]["decision"])
        # behavior is correct
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        # exact full reason string (dynamic part + static tail), including the
        # task-specified static tail "Split this into one AskUserQuestion call per role."
        self.assertEqual(out["hookSpecificOutput"]["decision"]["message"], _full_reason)
        # round-trip through JSON (exactly what stdout → harness does)
        roundtripped = json.loads(json.dumps(out))
        self.assertEqual(roundtripped["hookSpecificOutput"]["decision"]["message"], _full_reason)
        self.assertNotIn("reason", roundtripped)

    def test_two_unknown_aliases_same_role_sends_normally(self):
        """Two unknown aliases → both fall back to default → one role → send OK."""
        catalog = _make_catalog()
        bindings = _make_bindings()
        captured = []
        msg_counter = {"n": 0}

        def _se(**kw):
            captured.append(kw)
            msg_counter["n"] += 1
            return msg_counter["n"] * 100

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q1?", "header": "@ghost1 X", "options": [{"label": "A"}]},
                    {"question": "Q2?", "header": "@ghost2 Y", "options": [{"label": "B"}]},
                ]},
                workspace_name="leangeeks",
            )

        # Two questions sent, result is an answer decision.
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "answer")
        self.assertEqual(len(captured), 2)
        # Both go to the default token.
        self.assertTrue(all(c["token"] == "rly_op" for c in captured))

    # ── destination.token is None ─────────────────────────────────────────────

    def test_unreachable_token_returns_none(self):
        """destination.token is None → return None, nothing sent."""
        import roles_config as _rc

        # Build a catalog with a "ux" role that has no binding resolution.
        catalog = _make_catalog()
        # Empty bindings: default role has no token either (server_url + no token).
        # We want only "ux" unreachable but default reachable for the default dest.
        # For this test, force destination.token=None by patching resolve_destination.
        _unreachable = _rc.Destination(
            role_id="ux", title="UX/UI designer",
            token=None, is_default=False,
            requested_role_id=None, requested_title=None,
            escalate_after=None, notes=(),
        )
        send_calls = []

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=self.bindings), \
             patch("roles_config.resolve_destination", return_value=_unreachable), \
             patch("telegram_permission_router._send_relay",
                   side_effect=lambda **kw: (send_calls.append(kw), 1)[1]):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q?", "header": "@ux H", "options": []}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNone(result)
        self.assertEqual(len(send_calls), 0)

    # ── Send failure fallback ─────────────────────────────────────────────────

    def test_send_failure_to_role_retries_against_default(self):
        """A failed send to a role token → cancel siblings → retry against default
        with fresh ids and delivery-failure note, escalation suppressed (None)."""
        catalog = _make_catalog()
        bindings = _make_bindings()

        send_calls = []
        msg_counter = {"n": 0}

        def _se(**kw):
            send_calls.append(kw)
            # First send (to ux token) fails; subsequent (default) succeed.
            if kw.get("token") == "rly_ux":
                return None
            msg_counter["n"] += 1
            return msg_counter["n"] * 100

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q?", "header": "@ux Layout", "options": [{"label": "A"}]}
                ]},
                workspace_name="leangeeks",
            )

        # Result is a successful answer (retry worked).
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "answer")

        # First call is to rly_ux (failed); retry calls are to rly_op.
        self.assertTrue(send_calls[0]["token"] == "rly_ux")
        retry_calls = [c for c in send_calls if c.get("token") == "rly_op"]
        self.assertGreater(len(retry_calls), 0)

        # Retry body contains the delivery-failure note — full exact phrase
        # (15-03 owns this wording; a partial match would pass if it regressed).
        retry_text = retry_calls[0]["text"]
        self.assertIn(
            "Intended for UX/UI designer — "
            "the relay could not deliver to them (not bound or send failed).",
            retry_text,
        )

        # Fresh ids: retry must use a new request_id AND a new group_id.
        # _send_relay keys idempotency on req:{request_id}:send, so reusing
        # either id on a body that differs by one note earns a 422 from the
        # relay.  Removing the `group_id = uuid.uuid4().hex` line at line 679
        # of the hook would fail the second assertion below.
        first_rid = send_calls[0]["request_id"]
        retry_rid = retry_calls[0]["request_id"]
        self.assertNotEqual(first_rid, retry_rid)
        first_gid = send_calls[0]["group_id"]
        retry_gid = retry_calls[0]["group_id"]
        self.assertNotEqual(first_gid, retry_gid)

    def test_send_failure_to_default_returns_none(self):
        """A failed send to the default token → return None, no retry."""
        catalog = _make_catalog()
        bindings = _make_bindings()

        send_calls = []

        def _se(**kw):
            send_calls.append(kw)
            return None  # every send fails

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("telegram_permission_router._send_relay", side_effect=_se), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    # No alias → default destination → failure → no retry.
                    {"question": "Q?", "header": "Plain", "options": []}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNone(result)
        # Only one send attempt (no retry).
        self.assertEqual(len(send_calls), 1)

    # ── State-store row carries role; updatedInput raw headers untouched ───────

    def test_role_stored_in_state_row(self):
        """create_request receives role=<role_id> for a tagged question."""
        catalog = _make_catalog()
        bindings = _make_bindings()

        create_calls = []

        def _cr(**kw):
            create_calls.append(kw)
            return _make_request()

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("permission_request_hook.create_request", side_effect=_cr), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", return_value=42), \
             patch("telegram_permission_router.set_telegram_message_id"):
            self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q?", "header": "@ux Layout", "options": [{"label": "A"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertEqual(len(create_calls), 1)
        self.assertEqual(create_calls[0]["role"], "ux")

    def test_updated_input_raw_headers_untouched(self):
        """updatedInput keeps original headers with the @alias prefix."""
        catalog = _make_catalog()
        bindings = _make_bindings()

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value={"via": "button", "value": "qa0"}), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(state="pending")), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("telegram_permission_router._send_relay", return_value=42), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Sidebar or nav?",
                     "header": "@ux Layout",
                     "options": [{"label": "Sidebar"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNotNone(result)
        # updatedInput carries original tool_input structure.
        updated = result["updatedInput"]
        # The questions list is from the original tool_input.
        self.assertEqual(updated["questions"][0]["header"], "@ux Layout")
        # answers key is the question text.
        self.assertIn("Sidebar or nav?", updated["answers"])

    # ── Terminal resolution cancels via role token ─────────────────────────────

    def test_terminal_resolution_cancels_via_role_token(self):
        """When answered in the terminal, every sibling's keyboard is stripped
        through the role's token, not the default token — and no text is
        PATCHed anywhere (57-05: the relay owns the chat)."""
        catalog = _make_catalog()
        bindings = _make_bindings()

        from permission_state_store import RequestState

        cancel_calls = []

        with patch("roles_config.load_catalog", return_value=catalog), \
             patch("roles_config.load_bindings", return_value=bindings), \
             patch("permission_request_hook.wait_for_relay_answer",
                   return_value=None), \
             patch("permission_request_hook.get_request",
                   return_value=_make_request(
                       state=RequestState.RESOLVED_TERMINAL.value)), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons",
                   side_effect=lambda mid, *, token=None:
                       cancel_calls.append({"mid": mid, "token": token})), \
             patch("telegram_permission_router._send_relay", return_value=77), \
             patch("telegram_permission_router.set_telegram_message_id"):
            result = self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Q?", "header": "@ux Layout", "options": [{"label": "A"}]}
                ]},
                workspace_name="leangeeks",
            )

        self.assertIsNone(result)
        # All keyboard strips must use the ux token.
        self.assertGreater(len(cancel_calls), 0)
        self.assertTrue(all(c["token"] == "rly_ux" for c in cancel_calls))


# ── Helpers shared by the wait-phase tests (15-04) ───────────────────────────

class _ScriptedRelay:
    """Deterministic stand-in for ``wait_for_relay_answer``, scripted per
    message id, so the child threads resolve in a fixed order.

    ``script[message_id]`` is a list of results returned one per poll; the last
    entry repeats forever. A result is an answer dict, a ``{"_state": ...}``
    sentinel, ``None`` (chunk timeout), or an ``Exception`` instance — which is
    raised, to exercise the thread's own error containment.
    """

    def __init__(self, script):
        self._script = {mid: list(seq) for mid, seq in script.items()}
        self._lock = threading.Lock()
        self.calls = []            # (message_id, token) in call order
        self.threads = set()       # threads that actually polled

    def __call__(self, message_id, timeout=None, long_poll_chunk=None, token=None):
        with self._lock:
            self.calls.append((message_id, token))
            self.threads.add(threading.current_thread())
            seq = self._script.get(message_id) or [None]
            result = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(result, BaseException):
            raise result
        return result


def _call_with_timeout(fn, seconds=15):
    """Run ``fn`` on a worker thread and fail if it does not finish in time.

    Every wait-loop test goes through this. A bug in the loop must fail the
    suite, not park it on the 12h TTL.

    Returns a dict with ``result`` (fn's return value) and ``thread`` (the
    thread fn ran on, so a test can assert what happened *off* it).
    """
    box = {}

    def _target():
        box["thread"] = threading.current_thread()
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — re-raised on the main thread
            box["error"] = exc

    worker = threading.Thread(target=_target, name="wait-loop-under-test", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise AssertionError(f"wait phase did not return within {seconds}s")
    if "error" in box:
        raise box["error"]
    return box


def _call_on_main_with_timeout(fn, seconds=15):
    """Run ``fn`` on the calling thread (which must be the process main thread)
    and raise ``AssertionError`` if it does not return within ``seconds``.

    A background watchdog thread sends ``KeyboardInterrupt`` to the main thread
    after the deadline.  The caller must run on ``threading.main_thread()``; if
    it does not, the interrupt would land on the wrong thread.  New invariant
    tests use this instead of ``_call_with_timeout`` so they can assert that
    state-store writes happen on ``threading.main_thread()`` rather than on a
    ``_call_with_timeout`` worker.
    """
    import _thread as _thr

    done = threading.Event()

    def _watchdog():
        if not done.wait(seconds):
            _thr.interrupt_main()

    watchdog = threading.Thread(target=_watchdog, name="test-watchdog", daemon=True)
    watchdog.start()
    try:
        result = fn()
    except KeyboardInterrupt:
        raise AssertionError(f"wait phase did not return within {seconds}s")
    finally:
        done.set()
        watchdog.join(timeout=0.5)
    return result


class TestConcurrentWaitPhase(unittest.TestCase):
    """15-04 Part 1: one daemon thread per open child message, drained by a
    queue on the main thread.

    With one group this must be behaviour-identical to the sequential loop it
    replaced; what is newly observable is that the children are polled at the
    same time instead of one after another.
    """

    def setUp(self):
        import permission_request_hook as hook
        self.hook = hook

    def _questions(self, count):
        return [
            {"question": f"Q{i}?", "header": f"H{i}",
             "options": [{"label": f"A{i}"}, {"label": f"B{i}"}]}
            for i in range(count)
        ]

    def _run(self, count, script, *, extra_patches=(), timeout=15, floor=None):
        """Send ``count`` questions in legacy mode and run the wait phase under
        ``script``. Message ids are 801, 802, ... in question order."""
        relay = _ScriptedRelay(script)
        msg_ids = [801 + i for i in range(count)]
        children = [
            _make_request(
                request_id=f"child-{i}",
                tool_name="AskUserQuestion",
                tool_input={"question": f"Q{i}?", "header": f"H{i}",
                            "options": [{"label": f"A{i}"}, {"label": f"B{i}"}]},
            )
            for i in range(count)
        ]
        sent = iter(msg_ids)
        writes = []

        def _record_write(*args, **kwargs):
            writes.append((threading.current_thread(), args, kwargs))
            return None

        cancel_patch = patch("permission_request_hook.remove_inline_buttons")
        stack = [
            patch("roles_config.load_catalog", return_value=None),
            patch("roles_config.load_bindings", return_value=_make_bindings()),
            patch("permission_request_hook.create_request", side_effect=children),
            patch("permission_request_hook.send_question_message",
                  side_effect=lambda *a, **k: next(sent)),
            patch("permission_request_hook.wait_for_relay_answer", relay),
            patch("permission_request_hook.get_request",
                  side_effect=lambda rid: _make_request(request_id=rid, state="pending")),
            patch("permission_request_hook.update_request_state",
                  side_effect=_record_write),
        ]
        if floor is not None:
            stack.append(
                patch.object(self.hook, "CHILD_POLL_FLOOR_SECONDS", floor)
            )
        stack.extend(extra_patches)

        for p in stack:
            p.start()
        cancel_mock = cancel_patch.start()   # start() returns the created mock
        self.addCleanup(lambda: [p.stop() for p in stack] + [cancel_patch.stop()])

        box = _call_with_timeout(
            lambda: self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": self._questions(count)},
                workspace_name="ws",
            ),
            seconds=timeout,
        )
        box["relay"] = relay
        box["writes"] = writes
        box["message_ids"] = msg_ids
        box["cancel_mock"] = cancel_mock
        return box

    def test_simultaneous_answers_are_all_collected(self):
        """A group finalizing server-side wakes every child at once, so several
        results land on the queue together. All of them must be collected."""
        answer = {"via": "button", "value": "qa0"}
        box = self._run(3, {801: [answer], 802: [answer], 803: [answer]})

        result = box["result"]
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "answer")
        self.assertEqual(
            result["updatedInput"]["answers"],
            {"Q0?": "A0", "Q1?": "A1", "Q2?": "A2"},
        )

    def test_answers_arriving_at_different_times_are_all_collected(self):
        """The last child answers on its first poll while the first two are
        still parked. Nothing may be dropped or overwritten."""
        answer = {"via": "button", "value": "qa1"}
        box = self._run(
            3,
            {801: [None, None, answer], 802: [None, answer], 803: [answer]},
            floor=0.01,
        )
        self.assertEqual(
            box["result"]["updatedInput"]["answers"],
            {"Q0?": "B0", "Q1?": "B1", "Q2?": "B2"},
        )

    def test_children_are_polled_concurrently_not_in_sequence(self):
        """The sequential loop this replaced polled child 1 until it answered
        before touching child 2. Every child must now be in flight at once."""
        answer = {"via": "button", "value": "qa0"}
        box = self._run(
            3,
            {801: [None, answer], 802: [None, answer], 803: [None, answer]},
            floor=0.25,
        )
        first_three = [mid for mid, _token in box["relay"].calls[:3]]
        self.assertEqual(set(first_three), set(box["message_ids"]))
        self.assertIsNotNone(box["result"])

    def test_a_raising_child_thread_does_not_hang_the_main_loop(self):
        """A thread body that raises must push a sentinel, not die silently —
        otherwise the main loop waits for a result that never arrives."""
        answer = {"via": "button", "value": "qa0"}
        box = self._run(
            2,
            {801: [RuntimeError("relay client exploded")], 802: [answer]},
            timeout=10,
        )
        # The group can never finalize with a dead child -> native UI stands.
        self.assertIsNone(box["result"])

    def test_every_child_expired_returns_none_and_patches_nothing(self):
        """Expired/cancelled relay messages: return None, native UI intact, and
        no client edit of any kind (57-05: nothing to strip on a dead row)."""
        expired = {"_state": "expired"}
        box = self._run(2, {801: [expired], 802: [expired]})
        self.assertIsNone(box["result"])
        box["cancel_mock"].assert_not_called()

    def test_one_cancelled_child_kills_the_only_group(self):
        """A group whose member is cancelled can never finalize server-side
        (``_finalize_group_if_complete`` needs every member), so the hook falls
        back to the terminal — exactly as the sequential loop did."""
        box = self._run(
            2,
            {801: [{"_state": "cancelled"}], 802: [None]},
            timeout=10,
            floor=0.01,
        )
        self.assertIsNone(box["result"])

    # ── Terminal win arriving disguised as group death (15-07 G3) ────────────
    #
    # PostToolUse resolves the row and *then* cancels the relay message, so a
    # terminal win reaches this loop as a `cancelled` child — indistinguishable,
    # at the queue, from a group that genuinely died. The loop used to take the
    # group-death exit and return before its next terminal check, leaving every
    # role chat holding a live keyboard. Live-verified failure on 2026-08-06.

    def _terminal_run(self, count, cancelled_ids, stored, **kwargs):
        """Run the wait phase with PostToolUse's exact interleaving.

        The ordering is the entire point, so it is forced rather than hoped for:
        the relay parks until the loop has performed one terminal check (which
        therefore sees ``pending``), and only then reports ``cancelled``. The
        row reads ``resolved_terminal`` from that moment on — reproducing
        PostToolUse writing the row and *then* cancelling the message, which
        lands the whole terminal win inside a single loop iteration, after that
        iteration's check at the top has already run.

        Without this, the top-of-tick check wins the race and the group-death
        exit under test is never reached — a green test that proves nothing.
        """
        from permission_state_store import RequestState

        checked = threading.Event()   # the loop has looked at the rows once
        flipped = threading.Event()   # PostToolUse has written resolved_terminal
        never = threading.Event()     # parks the siblings; never set

        def _get_request(rid):
            state = (
                RequestState.RESOLVED_TERMINAL.value
                if flipped.is_set()
                else "pending"
            )
            checked.set()
            return _make_request(
                request_id=rid, state=state, terminal_answers=stored
            )

        def _relay(message_id, timeout=None, long_poll_chunk=None, token=None):
            if message_id not in cancelled_ids:
                # A sibling PostToolUse never touched, parked in its long poll.
                # It must not report chunk timeouts: each one wakes the drain,
                # and a drain that spins is a drain that can reach the *next*
                # tick's terminal check — which would let the top-of-loop path
                # satisfy these assertions and quietly stop testing the exit.
                never.wait(30)
                return None
            checked.wait(5)
            flipped.set()
            return {"_state": "cancelled"}

        return self._run(
            count,
            {},
            extra_patches=[
                patch("permission_request_hook.wait_for_relay_answer", _relay),
                patch("permission_request_hook.get_request", _get_request),
                patch("permission_request_hook.resolve_via_terminal"),
            ],
            **kwargs,
        )

    def test_cancelled_child_with_a_terminal_row_still_closes_the_message(self):
        """The G3a shape: one question, answered at the keyboard.

        The cancel must not be read as group death — the message is closed
        (keyboard stripped) either way. 57-05: no text is PATCHed; what was
        decided is visible in the terminal where it was decided."""
        box = self._terminal_run(
            1,
            {801},
            json.dumps({"answers": {"Q0?": "Amber and charcoal"}, "notes": {}}),
            timeout=10,
        )

        self.assertIsNone(box["result"], "the native UI must still stand")
        calls = box["cancel_mock"].call_args_list
        self.assertEqual(len(calls), 1, "the one open message must be closed")
        self.assertEqual(calls[0].args[0], 801)

    def test_every_sibling_is_closed_not_just_the_cancelled_one(self):
        """The G3b shape: two questions, one cancel observed.

        PostToolUse only ever flips and cancels a single row, so the sibling it
        never touched is the one that used to keep a live keyboard forever —
        an orphaned prompt inviting an answer to a finished question."""
        box = self._terminal_run(
            2,
            {801},
            json.dumps(
                {"answers": {"Q0?": "Serif", "Q1?": "Comfortable"}, "notes": {}}
            ),
            timeout=10,
        )

        self.assertIsNone(box["result"])
        cancelled = {c.args[0] for c in box["cancel_mock"].call_args_list}
        self.assertEqual(cancelled, {801, 802})

    def test_a_webhook_rendered_message_keeps_exactly_one_marker(self):
        """57-05 double-✅ regression, grouped-flow variant.  A sibling the
        webhook already answered carries the relay's eager render — body plus
        one ``✅`` line, keyboard gone.  The terminal win that closes the rest
        of the group must cancel only: one client edit of any kind would append
        a second marker (and PATCH-of-record would persist it into
        ``payload_json`` for the sweep to append a third time).

        Driven through the *real* ``remove_inline_buttons`` against a fake relay
        client, so the assertion sees every call the router could make."""
        import telegram_permission_router as tpr
        from permission_state_store import RequestState

        fake = MagicMock(name="default-client")
        msg_ids = iter([955, 956])

        def _row(request_id):
            # child-1 is the webhook-answered sibling (terminal row from the
            # keyboard answer); child-2 was never touched by PostToolUse.
            state = (
                RequestState.RESOLVED_TERMINAL.value
                if request_id.endswith("1") else "pending"
            )
            return _make_request(request_id=request_id, state=state)

        created = iter([
            _make_request(request_id="child-1", tool_name="AskUserQuestion"),
            _make_request(request_id="child-2", tool_name="AskUserQuestion"),
        ])

        patches = _router_state(
            tpr,
            _default_token="__td__",
            _clients={"__td__": fake},
            _server_url="https://relay.example",
        ) + [
            patch("roles_config.load_catalog", return_value=None),
            patch("roles_config.load_bindings", return_value=_make_bindings()),
            patch("permission_request_hook.create_request", side_effect=created),
            patch("permission_request_hook.send_question_message",
                  side_effect=lambda *a, **k: next(msg_ids)),
            patch("permission_request_hook.wait_for_relay_answer", return_value=None),
            patch("permission_request_hook.get_request", side_effect=_row),
            patch("permission_request_hook.update_request_state"),
            patch("permission_request_hook.resolve_via_terminal"),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])

        box = _call_with_timeout(
            lambda: self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": self._questions(2)},
                workspace_name="ws",
            ),
            seconds=10,
        )

        self.assertIsNone(box["result"])
        # Both keyboards came down via cancel_message — and nothing else was
        # called: no edit_message, so the webhook's render keeps its one marker.
        self.assertEqual(
            [name for name, _a, _k in fake.mock_calls],
            ["cancel_message", "cancel_message"],
        )
        self.assertEqual(fake.edit_message.call_args_list, [])

    def test_a_genuinely_dead_group_still_falls_back_to_the_terminal(self):
        """The guard above must not swallow real group death: rows that never
        went terminal still take the fallback, and edit nothing."""
        box = self._run(
            2,
            {801: [{"_state": "expired"}], 802: [None]},
            timeout=10,
            floor=0.01,
        )
        self.assertIsNone(box["result"])
        box["cancel_mock"].assert_not_called()

    def test_no_state_store_writes_happen_off_the_main_thread(self):
        """Terminal detection, state writes and the decision all stay on the
        thread that owns the hook; the child threads only long-poll."""
        answer = {"via": "button", "value": "qa0"}
        box = self._run(3, {801: [answer], 802: [answer], 803: [answer]})

        main_thread = box["thread"]
        self.assertEqual(len(box["writes"]), 3)
        for thread, _args, _kwargs in box["writes"]:
            self.assertIs(thread, main_thread)
        # ... and the polling really did happen elsewhere (otherwise the
        # assertion above would be vacuous).
        self.assertTrue(box["relay"].threads)
        self.assertNotIn(main_thread, box["relay"].threads)

    def test_resolve_via_terminal_does_not_happen_off_the_main_thread(self):
        """``_finalize_on_terminal_win`` sweeps still-pending siblings with
        ``resolve_via_terminal``; that write must not migrate to a child
        polling thread.

        Uses ``_call_on_main_with_timeout`` so the assertion target is
        ``threading.main_thread()`` rather than whichever worker thread
        ``_call_with_timeout`` would pick — the pin stays correct even if the
        suite is later driven from a non-main thread.
        """
        self.assertIs(
            threading.current_thread(), threading.main_thread(),
            "This invariant test must be driven from the main thread",
        )
        from permission_state_store import RequestState

        resolve_threads = []

        def _tracking_resolve(request_id, terminal_answers=None):
            resolve_threads.append(threading.current_thread())

        def _row(request_id):
            # child-0: PostToolUse already resolved it → triggers terminal-win
            # detection in _any_child_resolved_in_terminal.
            # child-1: still pending → triggers the resolve_via_terminal sweep
            # inside _finalize_on_terminal_win.
            state = (
                RequestState.RESOLVED_TERMINAL.value
                if request_id == "child-0"
                else "pending"
            )
            return _make_request(request_id=request_id, state=state)

        children_iter = iter([
            _make_request(
                request_id="child-0",
                tool_name="AskUserQuestion",
                tool_input={"question": "Q0?", "header": "H0", "options": []},
            ),
            _make_request(
                request_id="child-1",
                tool_name="AskUserQuestion",
                tool_input={"question": "Q1?", "header": "H1", "options": []},
            ),
        ])
        msg_ids = iter([801, 802])

        stack = [
            patch("roles_config.load_catalog", return_value=None),
            patch("roles_config.load_bindings", return_value=_make_bindings()),
            patch("permission_request_hook.create_request",
                  side_effect=children_iter),
            patch("permission_request_hook.send_question_message",
                  side_effect=lambda *a, **k: next(msg_ids)),
            patch("permission_request_hook.wait_for_relay_answer", return_value=None),
            patch("permission_request_hook.get_request", side_effect=_row),
            patch("permission_request_hook.update_request_state"),
            patch("permission_request_hook.resolve_via_terminal",
                  side_effect=_tracking_resolve),
            patch("permission_request_hook.remove_inline_buttons"),
            patch("telegram_permission_router.set_telegram_message_id"),
            patch.object(self.hook, "CHILD_POLL_FLOOR_SECONDS", 0.01),
            patch.object(self.hook, "WAIT_TICK_SECONDS", 0.05),
        ]
        for p in stack:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in stack])

        _call_on_main_with_timeout(
            lambda: self.hook.handle_ask_user_question(
                session_id="sess",
                cwd="/tmp/ws",
                tool_input={
                    "questions": [
                        {"question": "Q0?", "header": "H0", "options": []},
                        {"question": "Q1?", "header": "H1", "options": []},
                    ]
                },
                workspace_name="ws",
            ),
            seconds=10,
        )

        self.assertGreater(
            len(resolve_threads), 0,
            "no resolve_via_terminal calls recorded — test is vacuous",
        )
        for t in resolve_threads:
            self.assertIs(
                t,
                threading.main_thread(),
                f"resolve_via_terminal called on {t.name!r}; expected main thread",
            )


class TestTerminalAnswerPropagation(unittest.TestCase):
    """15-04 Part 2, after 57-05: a terminal win closes every open message —
    keyboard stripped, nudges stopped — but authors no chat text.  What the
    terminal decided is visible in the terminal where it was decided, and the
    losing rows carry it for the agent via the state store (brd §5.5's chat
    bake retired with the client finalize)."""

    ANSWERS = {
        "Sidebar or top nav?": "Sidebar",
        "Which database?": "(notes only)",
    }
    NOTES = {"Which database?": "Postgres, but only once we shard."}

    def setUp(self):
        import permission_request_hook as hook
        self.hook = hook
        self.stored = json.dumps({"answers": self.ANSWERS, "notes": self.NOTES})

    def _questions(self):
        return [
            {"question": "Sidebar or top nav?", "header": "@ux Layout",
             "options": [{"label": "Sidebar"}]},
            {"question": "Which database?", "header": "@ux Storage",
             "options": [{"label": "Postgres"}]},
        ]

    def _run_terminal_win(self, stored, *, roles=True):
        """Terminal-resolved rows for both children; returns the cancel calls."""
        from permission_state_store import RequestState

        questions = self._questions()
        created = iter([
            _make_request(
                request_id=f"child-{i + 1}",
                tool_name="AskUserQuestion",
                tool_input={
                    "question": q["question"],
                    "header": q.get("header", ""),
                    "options": q.get("options", []),
                },
            )
            for i, q in enumerate(questions)
        ])
        msg_ids = iter([901, 902])
        cancel_calls = []

        def _row(request_id):
            return _make_request(
                request_id=request_id,
                state=RequestState.RESOLVED_TERMINAL.value,
                terminal_answers=stored,
            )

        catalog = _make_catalog() if roles else None
        stack = [
            patch("roles_config.load_catalog", return_value=catalog),
            patch("roles_config.load_bindings", return_value=_make_bindings()),
            patch("permission_request_hook.create_request", side_effect=created),
            patch("permission_request_hook.send_question_message",
                  side_effect=lambda *a, **k: next(msg_ids)),
            patch("permission_request_hook.wait_for_relay_answer", return_value=None),
            patch("permission_request_hook.get_request", side_effect=_row),
            patch("permission_request_hook.update_request_state"),
            patch("permission_request_hook.remove_inline_buttons",
                  side_effect=lambda mid, *, token=None:
                      cancel_calls.append({"mid": mid, "token": token})),
            patch("telegram_permission_router.set_telegram_message_id"),
        ]
        for p in stack:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in stack])

        box = _call_with_timeout(
            lambda: self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": self._questions()},
                workspace_name="leangeeks",
            )
        )
        self.assertIsNone(box["result"])  # terminal wins -> native UI acted
        return cancel_calls

    def test_each_message_is_cancelled_on_a_terminal_win(self):
        calls = {c["mid"] for c in self._run_terminal_win(self.stored)}
        self.assertEqual(calls, {901, 902})

    def test_the_keyboard_strip_uses_the_roles_token(self):
        for call in self._run_terminal_win(self.stored):
            self.assertEqual(call["token"], "rly_ux")

    def test_unparseable_terminal_answers_still_close_the_messages(self):
        for stored in ("{not json", "", None, "Tool ran without output"):
            with self.subTest(stored=stored):
                calls = self._run_terminal_win(stored)
                self.assertEqual({c["mid"] for c in calls}, {901, 902})

    def test_a_partial_answer_map_still_closes_both(self):
        stored = json.dumps({"answers": {"Sidebar or top nav?": "Sidebar"}, "notes": {}})
        calls = {c["mid"] for c in self._run_terminal_win(stored)}
        self.assertEqual(calls, {901, 902})

    def test_terminal_answers_on_any_row_trigger_the_win(self):
        """PostToolUse only ever flips one row, and not necessarily the child
        that detected the terminal state — the win fires off whichever row
        carries ``resolved_terminal``, and both messages close."""
        from permission_state_store import RequestState

        msg_ids = iter([901, 902])
        cancel_calls = []

        def _row(request_id):
            # Only the *second* child carries the recorded answers.
            return _make_request(
                request_id=request_id,
                state=RequestState.RESOLVED_TERMINAL.value,
                terminal_answers=self.stored if request_id.endswith("2") else None,
            )

        created = iter([
            _make_request(request_id="child-1", tool_name="AskUserQuestion",
                          tool_input={"question": "Sidebar or top nav?"}),
            _make_request(request_id="child-2", tool_name="AskUserQuestion",
                          tool_input={"question": "Which database?"}),
        ])

        with patch("roles_config.load_catalog", return_value=None), \
             patch("roles_config.load_bindings", return_value=_make_bindings()), \
             patch("permission_request_hook.create_request", side_effect=created), \
             patch("permission_request_hook.send_question_message",
                   side_effect=lambda *a, **k: next(msg_ids)), \
             patch("permission_request_hook.wait_for_relay_answer", return_value=None), \
             patch("permission_request_hook.get_request", side_effect=_row), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons",
                   side_effect=lambda mid, *, token=None:
                       cancel_calls.append({"mid": mid, "token": token})):
            box = _call_with_timeout(
                lambda: self.hook.handle_ask_user_question(
                    session_id="sess", cwd="/tmp/ws",
                    tool_input={"questions": self._questions()},
                    workspace_name="leangeeks",
                )
            )

        self.assertIsNone(box["result"])
        self.assertEqual({c["mid"] for c in cancel_calls}, {901, 902})

    def test_still_pending_siblings_are_swept_without_blanking_the_answers(self):
        """The sweep passes no ``terminal_answers`` so it cannot overwrite what
        PostToolUse recorded a moment earlier."""
        from permission_state_store import RequestState

        msg_ids = iter([901, 902])
        swept = []

        def _row(request_id):
            # child-1 is still pending; only child-2 was flipped by PostToolUse.
            if request_id.endswith("1"):
                return _make_request(request_id=request_id, state="pending")
            return _make_request(
                request_id=request_id,
                state=RequestState.RESOLVED_TERMINAL.value,
                terminal_answers=self.stored,
            )

        created = iter([
            _make_request(request_id="child-1", tool_name="AskUserQuestion"),
            _make_request(request_id="child-2", tool_name="AskUserQuestion"),
        ])

        with patch("roles_config.load_catalog", return_value=None), \
             patch("roles_config.load_bindings", return_value=_make_bindings()), \
             patch("permission_request_hook.create_request", side_effect=created), \
             patch("permission_request_hook.send_question_message",
                   side_effect=lambda *a, **k: next(msg_ids)), \
             patch("permission_request_hook.wait_for_relay_answer", return_value=None), \
             patch("permission_request_hook.get_request", side_effect=_row), \
             patch("permission_request_hook.update_request_state"), \
             patch("permission_request_hook.remove_inline_buttons"), \
             patch("permission_request_hook.resolve_via_terminal",
                   side_effect=lambda rid, *a, **k: swept.append((rid, a, k))):
            _call_with_timeout(
                lambda: self.hook.handle_ask_user_question(
                    session_id="sess", cwd="/tmp/ws",
                    tool_input={"questions": self._questions()},
                    workspace_name="leangeeks",
                )
            )

        self.assertEqual([rid for rid, _a, _k in swept], ["child-1"])
        for _rid, args, kwargs in swept:
            self.assertEqual(args, ())
            self.assertEqual(kwargs, {})

    def test_no_roles_configured_still_strips_the_keyboard(self):
        """The compatibility floor: with no roles.toml a terminal win still
        closes the message. Exercised through the *real*
        ``remove_inline_buttons`` against a fake relay client, so the cancel
        really happens — and nothing edits the message text (57-05)."""
        import telegram_permission_router as tpr
        from permission_state_store import RequestState

        fake = MagicMock(name="default-client")
        child = _make_request(
            request_id="child-1",
            tool_name="AskUserQuestion",
            tool_input={"question": "Sidebar or top nav?", "header": "Layout",
                        "options": [{"label": "Sidebar"}]},
        )
        row = _make_request(
            request_id="child-1",
            state=RequestState.RESOLVED_TERMINAL.value,
            terminal_answers=self.stored,
        )

        patches = _router_state(
            tpr,
            _default_token="__td__",
            _clients={"__td__": fake},
            _server_url="https://relay.example",
        ) + [
            patch("roles_config.load_catalog", return_value=None),
            patch("roles_config.load_bindings", return_value=_make_bindings()),
            patch("permission_request_hook.create_request", return_value=child),
            patch("permission_request_hook.send_question_message", return_value=903),
            patch("permission_request_hook.wait_for_relay_answer", return_value=None),
            patch("permission_request_hook.get_request", return_value=row),
            patch("permission_request_hook.update_request_state"),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])

        box = _call_with_timeout(
            lambda: self.hook.handle_ask_user_question(
                session_id="sess", cwd="/tmp/ws",
                tool_input={"questions": [
                    {"question": "Sidebar or top nav?", "header": "Layout",
                     "options": [{"label": "Sidebar"}]}
                ]},
                workspace_name="leangeeks",
            )
        )

        self.assertIsNone(box["result"])
        # The keyboard comes down and nothing else happens: no PATCH, no text.
        self.assertEqual(
            [name for name, _a, _k in fake.mock_calls],
            ["cancel_message"],
        )
        fake.cancel_message.assert_called_once_with(903)


# ── Helpers shared by the escalation tests (15-05) ───────────────────────────

def _esc_catalog(escalate_after):
    """Catalog whose ``ux`` role carries an escalation policy."""
    import roles_config as rc
    return _make_catalog(roles={
        "operator": rc.Role(
            role_id="operator", title="Operator",
            aliases=("operator", "op"), escalate_after=None,
        ),
        "ux": rc.Role(
            role_id="ux", title="UX/UI designer",
            aliases=("ux", "design"), escalate_after=escalate_after,
        ),
    })


class _SendCapture:
    """Records every ``_send_relay`` call and hands out message ids per group.

    The first group sent gets ids 801, 802, …; the second (the escalation
    duplicate) 901, 902, …  ``gate`` is set the moment a second group id
    appears, which is what lets a test hold the role group's answers back until
    the escalation group is really live.

    ``fail_token`` makes every send to that destination fail, for the
    failed-escalation case.
    """

    def __init__(self, fail_token=None):
        self.calls = []
        self.gate = threading.Event()
        self.fail_token = fail_token
        self._bases = {}
        self._next_base = 801

    def __call__(self, **kw):
        gid = kw.get("group_id")
        if gid not in self._bases:
            self._bases[gid] = self._next_base
            self._next_base += 100
            if len(self._bases) > 1:
                self.gate.set()
        kw = dict(kw)
        kw["message_id"] = None
        self.calls.append(kw)
        if self.fail_token is not None and kw.get("token") == self.fail_token:
            return None
        sent = sum(
            1 for c in self.calls
            if c.get("group_id") == gid and c["message_id"] is not None
        )
        kw["message_id"] = self._bases[gid] + sent
        return kw["message_id"]

    def for_group(self, index):
        """Calls belonging to the ``index``-th distinct group, in send order."""
        gids = list(self._bases)
        gid = gids[index]
        return [c for c in self.calls if c.get("group_id") == gid]


class _GatedRelay:
    """``wait_for_relay_answer`` double built for the two-group race.

    ``answers[mid]`` is what that message eventually returns (an answer dict or
    a ``{"_state": …}`` sentinel); a message id with no entry never answers.
    Ids listed in ``gated`` withhold their result — returning a chunk timeout,
    so the child thread keeps polling — until ``gate`` is set.
    """

    def __init__(self, answers, gate=None, gated=()):
        self.answers = dict(answers)
        self.gate = gate
        self.gated = set(gated)
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, message_id, timeout=None, long_poll_chunk=None, token=None):
        with self._lock:
            self.calls.append((message_id, token))
        if message_id in self.gated and (self.gate is None or not self.gate.is_set()):
            return None
        return self.answers.get(message_id)


class TestHumanizedDuration(unittest.TestCase):
    """The banner is read by a human: ``parse_duration`` hands back seconds, so
    the ``15m`` an operator wrote must come back out as ``15m``."""

    def setUp(self):
        import permission_request_hook as hook
        self.hook = hook

    def test_minutes_hours_and_mixtures(self):
        cases = {
            900.0: "15m",      # the case brd §5.4 and the task both name
            1800: "30m",
            3600.0: "1h",
            5400: "1h30m",
            45: "45s",
            90: "1m30s",
        }
        for seconds, expected in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(self.hook._humanize_duration(seconds), expected)

    def test_sub_second_values_keep_a_fraction(self):
        self.assertEqual(self.hook._humanize_duration(0.25), "0.25s")

    def test_garbage_never_raises(self):
        self.assertEqual(self.hook._humanize_duration("nonsense"), "nonsense")


class TestEscalation(unittest.TestCase):
    """15-05: the escalation deadline, the duplicate group, and the race
    between two live groups."""

    QUESTIONS = [
        {"question": "Sidebar or top nav?", "header": "@ux Layout",
         "options": [{"label": "Sidebar"}, {"label": "Top nav"}]},
        {"question": "Which accent colour?", "header": "@ux Colour",
         "options": [{"label": "Blue"}, {"label": "Green"}]},
    ]
    ANSWER = {"via": "button", "value": "qa0"}
    VERBATIM = {"Sidebar or top nav?": "Sidebar", "Which accent colour?": "Blue"}

    def setUp(self):
        import permission_request_hook as hook
        self.hook = hook

    def _run(
        self,
        relay,
        *,
        sends=None,
        escalate_after=0.2,
        catalog=None,
        bindings=None,
        questions=None,
        rows=None,
        extra_patches=(),
        timeout=15,
        use_main_thread=False,
    ):
        """Run ``handle_ask_user_question`` for a @ux-tagged call under ``relay``.

        Nothing here touches the network, a real ``RelayClient`` or a real
        ``roles.toml``: the catalog, the bindings, the relay send and the
        long-poll are all doubles.

        ``use_main_thread=True`` drives ``handle_ask_user_question`` directly on
        the calling thread (which must be ``threading.main_thread()``) using
        ``_call_on_main_with_timeout`` instead of spawning a worker.  Invariant
        tests that assert against ``threading.main_thread()`` pass this flag.
        """
        questions = self.QUESTIONS if questions is None else questions
        catalog = _esc_catalog(escalate_after) if catalog is None else catalog
        bindings = _make_bindings() if bindings is None else bindings
        sends = _SendCapture() if sends is None else sends

        created = []
        writes = []
        finalized = []   # keyboard-strip calls (cancel), recorded like the old finalize list

        def _create(**kw):
            row = _make_request(
                request_id=f"child-{len(created)}",
                tool_name="AskUserQuestion",
                tool_input=kw["tool_input"],
                role=kw.get("role"),
            )
            created.append(row)
            return row

        def _row(request_id):
            if rows is not None:
                return rows(request_id)
            return _make_request(request_id=request_id, state="pending")

        stack = [
            patch("roles_config.load_catalog", return_value=catalog),
            patch("roles_config.load_bindings", return_value=bindings),
            patch("permission_request_hook.create_request", side_effect=_create),
            patch("permission_request_hook.wait_for_relay_answer", relay),
            patch("permission_request_hook.get_request", side_effect=_row),
            patch("permission_request_hook.update_request_state",
                  side_effect=lambda rid, state, **kw: writes.append((rid, state, kw))),
            patch("permission_request_hook.resolve_via_terminal"),
            patch("permission_request_hook.remove_inline_buttons",
                  side_effect=lambda mid, *, token=None:
                      finalized.append({"mid": mid, "token": token})),
            patch("telegram_permission_router._send_relay", side_effect=sends),
            patch("telegram_permission_router.set_telegram_message_id"),
            patch.object(self.hook, "CHILD_POLL_FLOOR_SECONDS", 0.05),
        ]
        stack.extend(extra_patches)
        for p in stack:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(stack)])

        fn = lambda: self.hook.handle_ask_user_question(
            session_id="sess", cwd="/tmp/ws",
            tool_input={"questions": questions},
            workspace_name="leangeeks",
        )
        if use_main_thread:
            result = _call_on_main_with_timeout(fn, seconds=timeout)
            box = {"result": result, "thread": threading.main_thread()}
        else:
            box = _call_with_timeout(fn, seconds=timeout)
        box.update(sends=sends, relay=relay, writes=writes,
                   finalized=finalized, created=created)
        return box

    def _run_with_captured_seam(self, **kwargs):
        """Run with the wait loop replaced by a probe.

        Gives a test the exact ``escalate_at`` the hook armed and, on demand,
        runs the escalation send synchronously — so the send path can be
        asserted against a realistic ``15m`` policy without waiting 15 minutes.
        """
        seam = {}
        fire = kwargs.pop("fire", False)

        def _probe(groups, group_tokens, deadline, *,
                   escalate_at=None, send_escalation=None):
            seam["escalate_at"] = escalate_at
            seam["deadline"] = deadline
            seam["groups"] = dict(groups)
            if escalate_at is not None and fire:
                seam["added"] = send_escalation()
            return None

        started = time.time()
        box = self._run(
            _GatedRelay({}),
            extra_patches=[
                patch.object(self.hook, "_wait_for_group_answers", side_effect=_probe)
            ],
            **kwargs,
        )
        seam["started"] = started
        box["seam"] = seam
        return box

    # ── 1. The escalation deadline ────────────────────────────────────────────

    def test_no_escalate_after_sends_one_group_and_never_escalates(self):
        """Decision 5: waiting is unbounded by default. With no policy the call
        behaves exactly as it did under 15-04, however long it waits."""
        relay = _ScriptedRelay({
            801: [None] * 6 + [self.ANSWER],
            802: [None] * 6 + [self.ANSWER],
        })
        box = self._run(relay, escalate_after=None)

        self.assertEqual(box["result"]["updatedInput"]["answers"], self.VERBATIM)
        self.assertEqual(len(box["sends"].calls), 2)
        self.assertEqual(len({c["group_id"] for c in box["sends"].calls}), 1)
        self.assertTrue(all(c["token"] == "rly_ux" for c in box["sends"].calls))
        self.assertTrue(all("⏳" not in c["text"] for c in box["sends"].calls))
        self.assertEqual(box["finalized"], [])

    def test_escalate_after_arms_a_deadline_at_start_plus_duration(self):
        box = self._run_with_captured_seam(escalate_after=900.0)
        seam = box["seam"]
        self.assertIsNotNone(seam["escalate_at"])
        self.assertAlmostEqual(seam["escalate_at"] - seam["started"], 900.0, delta=5)
        # …and it sits inside the TTL window the loop waits in.
        self.assertLess(seam["escalate_at"], seam["deadline"])

    def test_escalate_after_beyond_the_ttl_window_is_suppressed(self):
        box = self._run_with_captured_seam(
            escalate_after=self.hook.REQUEST_TTL + 60
        )
        self.assertIsNone(box["seam"]["escalate_at"])

    def test_the_wait_loop_is_driven_by_the_queue_not_by_sleep(self):
        """A ``time.sleep``-driven tick would let the deadline drift by a whole
        long-poll chunk; the loop must wake on the queue instead."""
        src = inspect.getsource(self.hook._wait_for_group_answers)
        self.assertIn("results.get(timeout=", src)
        self.assertNotIn("time.sleep", src)

    # ── 2. Sending the escalation group ───────────────────────────────────────

    def test_escalation_group_is_a_full_duplicate_to_the_default_role(self):
        """Exactly ``len(questions)`` messages, a new group id, the right
        group_total, the default role's token and title, and the ⏳ banner on
        **every** message — whichever one the operator opens must explain
        itself."""
        box = self._run_with_captured_seam(escalate_after=900.0, fire=True)
        sends = box["sends"]

        role_calls = sends.for_group(0)
        esc_calls = sends.for_group(1)
        self.assertEqual(len(role_calls), 2)
        self.assertEqual(len(esc_calls), len(self.QUESTIONS))
        self.assertNotEqual(role_calls[0]["group_id"], esc_calls[0]["group_id"])

        banner = ("⏳ @ux (UX/UI designer) hasn't answered in 15m — "
                  "you can decide instead.")
        for call in esc_calls:
            self.assertEqual(call["token"], "rly_op")
            self.assertEqual(call["group_total"], len(self.QUESTIONS))
            self.assertIn(banner, call["text"])
            # role_title is the DEFAULT role's — this copy is addressed to the
            # operator, not to the designer.
            self.assertIn("for: Operator", call["text"])
        # …and the role group never carried a banner.
        self.assertTrue(all("⏳" not in c["text"] for c in role_calls))

        # Same cleaned headers, options and questions as the original.
        self.assertEqual(
            [c["text"].count("Sidebar") for c in role_calls],
            [c["text"].count("Sidebar") for c in esc_calls],
        )
        # Fresh request ids → distinct req:{request_id}:send idempotency keys.
        self.assertFalse(
            {c["request_id"] for c in role_calls} & {c["request_id"] for c in esc_calls}
        )
        # New rows carry the default role id.
        self.assertEqual([r.role for r in box["created"][2:]], ["operator", "operator"])

    def test_escalation_banner_uses_the_alias_the_agent_actually_wrote(self):
        """``@design`` is an alias of the same role; the banner must quote what
        the agent typed, paired with the role's title."""
        questions = [dict(q, header=q["header"].replace("@ux", "@design"))
                     for q in self.QUESTIONS]
        box = self._run_with_captured_seam(
            escalate_after=900.0, fire=True, questions=questions
        )
        for call in box["sends"].for_group(1):
            self.assertIn(
                "⏳ @design (UX/UI designer) hasn't answered in 15m", call["text"]
            )

    def test_unreachable_default_role_cannot_be_escalated_to(self):
        """No binding for the default role → the send is skipped, the role group
        stays live, nothing is retried."""
        box = self._run_with_captured_seam(
            escalate_after=900.0, fire=True,
            bindings=_make_bindings(default_token=None, roles={"ux": "rly_ux"}),
        )
        self.assertIsNone(box["seam"]["added"])
        self.assertEqual(len(box["sends"].calls), 2)  # the role group only

    # ── 3. Deciding between two groups ────────────────────────────────────────

    def test_role_group_wins_answers_verbatim_escalation_finalized(self):
        sends = _SendCapture()
        relay = _GatedRelay(
            {801: self.ANSWER, 802: self.ANSWER},
            gate=sends.gate, gated=(801, 802),
        )
        box = self._run(relay, sends=sends)

        # Both groups really were live before the race was decided.
        self.assertEqual(len(box["sends"].calls), 4)
        # brd §5.6: the tagged role answered, so nothing is attributed.
        self.assertEqual(box["result"]["updatedInput"]["answers"], self.VERBATIM)

        # Only the loser needs client-side cleanup; the winner finalized
        # itself server-side. 57-05: cleanup is a keyboard strip, no text.
        patched = {c["mid"]: c for c in box["finalized"]}
        self.assertEqual(set(patched), {901, 902})
        for call in patched.values():
            self.assertEqual(call["token"], "rly_op")

        # Every row of BOTH groups is terminal, so posttool_hook's pending
        # sweep skips them all.
        replied = {rid for rid, state, _kw in box["writes"]
                   if state is RequestState.REPLY}
        self.assertEqual(replied, {"child-0", "child-1", "child-2", "child-3"})

    def test_escalation_group_wins_answers_attributed_role_finalized(self):
        sends = _SendCapture()
        relay = _GatedRelay({901: self.ANSWER, 902: self.ANSWER})
        box = self._run(relay, sends=sends)

        # brd §5.6: the operator decided, and the agent is told so.
        self.assertEqual(
            box["result"]["updatedInput"]["answers"],
            {"Sidebar or top nav?": "Sidebar (answered by Operator)",
             "Which accent colour?": "Blue (answered by Operator)"},
        )

        patched = {c["mid"]: c for c in box["finalized"]}
        self.assertEqual(set(patched), {801, 802})
        for call in patched.values():
            self.assertEqual(call["token"], "rly_ux")

        replied = {rid for rid, state, _kw in box["writes"]
                   if state is RequestState.REPLY}
        self.assertEqual(replied, {"child-0", "child-1", "child-2", "child-3"})

    def test_a_partially_answered_losing_group_is_still_fully_finalized(self):
        """One of the designer's two questions was answered before the operator
        took over: both of their messages must still be closed."""
        sends = _SendCapture()
        relay = _GatedRelay({801: self.ANSWER, 901: self.ANSWER, 902: self.ANSWER})
        box = self._run(relay, sends=sends)

        self.assertEqual(
            box["result"]["updatedInput"]["answers"],
            {"Sidebar or top nav?": "Sidebar (answered by Operator)",
             "Which accent colour?": "Blue (answered by Operator)"},
        )
        patched = {c["mid"] for c in box["finalized"]}
        self.assertEqual(patched, {801, 802})
        replied = {rid for rid, state, _kw in box["writes"]
                   if state is RequestState.REPLY}
        self.assertEqual(replied, {"child-0", "child-1", "child-2", "child-3"})

    def test_terminal_resolution_cancels_both_groups(self):
        """The terminal beats every group (brd §5.5) — including one sent
        seconds earlier by the escalation."""
        sends = _SendCapture()

        def _rows(request_id):
            # Answered at the keyboard only once the escalation group is live.
            state = (RequestState.RESOLVED_TERMINAL.value
                     if sends.gate.is_set() else "pending")
            return _make_request(request_id=request_id, state=state)

        box = self._run(_GatedRelay({}), sends=sends, rows=_rows)

        self.assertIsNone(box["result"])          # native UI acted
        self.assertEqual(len(box["sends"].calls), 4)
        by_mid = {c["mid"]: c for c in box["finalized"]}
        self.assertEqual(set(by_mid), {801, 802, 901, 902})
        self.assertEqual(by_mid[801]["token"], "rly_ux")
        self.assertEqual(by_mid[901]["token"], "rly_op")

    def test_one_group_expiring_does_not_end_the_call(self):
        """15-04 read "a dead child kills the call"; with two groups a dead
        group is only that group losing."""
        sends = _SendCapture()
        expired = {"_state": "expired"}
        relay = _GatedRelay(
            {801: expired, 802: expired, 901: self.ANSWER, 902: self.ANSWER},
            gate=sends.gate, gated=(801, 802),
        )
        box = self._run(relay, sends=sends)

        self.assertEqual(
            box["result"]["updatedInput"]["answers"],
            {"Sidebar or top nav?": "Sidebar (answered by Operator)",
             "Which accent colour?": "Blue (answered by Operator)"},
        )

    def test_both_groups_expiring_returns_none_and_leaves_the_native_ui(self):
        sends = _SendCapture()
        expired = {"_state": "expired"}
        relay = _GatedRelay(
            {801: expired, 802: expired, 901: expired, 902: expired},
            gate=sends.gate, gated=(801, 802),
        )
        box = self._run(relay, sends=sends)

        self.assertIsNone(box["result"])
        self.assertEqual(len(box["sends"].calls), 4)   # escalation did fire
        self.assertEqual(box["finalized"], [])         # nothing to close

    def test_a_failed_escalation_send_leaves_the_role_group_live(self):
        """brd §5.1: log it, keep waiting on the role group, never retry."""
        sends = _SendCapture(fail_token="rly_op")
        relay = _GatedRelay(
            {801: self.ANSWER, 802: self.ANSWER},
            gate=sends.gate, gated=(801, 802),
        )
        box = self._run(relay, sends=sends)

        # The call still resolves through the role group, unattributed.
        self.assertEqual(box["result"]["updatedInput"]["answers"], self.VERBATIM)
        # Exactly one escalation attempt, no retry.
        self.assertEqual(
            len([c for c in box["sends"].calls if c["token"] == "rly_op"]), 1
        )
        # No loser to clean up.
        self.assertEqual(box["finalized"], [])

    # ── Invariants ────────────────────────────────────────────────────────────

    def test_no_state_store_writes_happen_off_the_hook_thread_two_group(self):
        """Off-main-thread write invariant with TWO groups live (MEDIUM pin).

        Child threads only push results onto the queue; the hook's own loop
        thread is the only place that drains it and calls update_request_state.
        This test would fail immediately if a write were moved into
        _child_wait_loop or any other off-loop thread.
        """
        thread_writes = []

        def _record_write(rid, state, **kw):
            thread_writes.append(threading.current_thread())

        sends = _SendCapture()
        # Escalation group wins so both groups are fully live during the race.
        relay = _GatedRelay({901: self.ANSWER, 902: self.ANSWER})
        box = self._run(
            relay,
            sends=sends,
            extra_patches=[
                patch(
                    "permission_request_hook.update_request_state",
                    side_effect=_record_write,
                ),
            ],
        )

        hook_thread = box["thread"]  # the thread that owns the hook's main loop
        self.assertGreater(
            len(thread_writes), 0, "no writes recorded — test is vacuous"
        )
        for t in thread_writes:
            self.assertIs(
                t, hook_thread,
                f"state-store write on {t.name!r}; expected {hook_thread.name!r}",
            )

    def test_create_request_does_not_happen_off_the_main_thread(self):
        """``_send_escalation_group`` calls ``create_request`` for each question
        in the duplicate group; those writes must not migrate to a child
        polling thread.

        Asserts against ``threading.main_thread()`` so the pin holds even if
        the suite is later driven from a non-main thread.
        """
        self.assertIs(
            threading.current_thread(), threading.main_thread(),
            "This invariant test must be driven from the main thread",
        )

        create_threads = []
        created_rows = []

        def _tracking_create(**kw):
            create_threads.append(threading.current_thread())
            row = _make_request(
                request_id=f"child-{len(created_rows)}",
                tool_name="AskUserQuestion",
                tool_input=kw["tool_input"],
                role=kw.get("role"),
            )
            created_rows.append(row)
            return row

        sends = _SendCapture()
        # Escalation group (901, 902) answers immediately; role group never does.
        relay = _GatedRelay({901: self.ANSWER, 902: self.ANSWER})
        box = self._run(
            relay,
            sends=sends,
            escalate_after=0.05,
            use_main_thread=True,
            extra_patches=[
                patch(
                    "permission_request_hook.create_request",
                    side_effect=_tracking_create,
                ),
            ],
        )

        # Escalation fires → _try_send_group → create_request for each question.
        # Role-group creates (before the wait phase) are also on the main thread.
        self.assertGreater(
            len(create_threads), 0,
            "no create_request calls recorded — test is vacuous",
        )
        for t in create_threads:
            self.assertIs(
                t,
                threading.main_thread(),
                f"create_request called on {t.name!r}; expected main thread",
            )

    def test_set_telegram_message_id_does_not_happen_off_the_main_thread(self):
        """When the escalation group is sent, ``send_question_message`` calls
        ``set_telegram_message_id`` on each new row; that write must not migrate
        to a child polling thread.

        Asserts against ``threading.main_thread()`` so the pin holds even if
        the suite is later driven from a non-main thread.
        """
        self.assertIs(
            threading.current_thread(), threading.main_thread(),
            "This invariant test must be driven from the main thread",
        )

        msg_id_threads = []

        def _tracking_set_msg_id(request_id, message_id):
            msg_id_threads.append(threading.current_thread())

        sends = _SendCapture()
        # Escalation group (901, 902) answers immediately; role group never does.
        relay = _GatedRelay({901: self.ANSWER, 902: self.ANSWER})
        box = self._run(
            relay,
            sends=sends,
            escalate_after=0.05,
            use_main_thread=True,
            extra_patches=[
                patch(
                    "telegram_permission_router.set_telegram_message_id",
                    side_effect=_tracking_set_msg_id,
                ),
            ],
        )

        # All sends (initial role group + escalation group) call set_telegram_message_id.
        self.assertGreater(
            len(msg_id_threads), 0,
            "no set_telegram_message_id calls recorded — test is vacuous",
        )
        for t in msg_id_threads:
            self.assertIs(
                t,
                threading.main_thread(),
                f"set_telegram_message_id called on {t.name!r}; expected main thread",
            )

    def test_tick_shrinks_toward_the_escalation_deadline(self):
        """The queue-drain timeout shrinks toward a pending escalation deadline
        so the send is not delayed by up to WAIT_TICK_SECONDS (task §1).

        With WAIT_TICK_SECONDS=2.0 and escalate_after=0.15, a non-shrinking
        loop would block for 2 s before firing — this asserts at least one
        tick is smaller than the full WAIT_TICK_SECONDS cap.
        """
        import queue as _queue

        ticks = []
        orig_get = _queue.Queue.get

        def _recording_get(self_q, block=True, timeout=None):
            if timeout is not None:
                ticks.append(timeout)
            return orig_get(self_q, block=block, timeout=timeout)

        sends = _SendCapture()
        relay = _GatedRelay({901: self.ANSWER, 902: self.ANSWER})
        box = self._run(
            relay,
            sends=sends,
            escalate_after=0.15,
            extra_patches=[patch.object(_queue.Queue, "get", _recording_get)],
        )

        self.assertIsNotNone(box["result"])
        # At least one drain tick must have been shrunk below WAIT_TICK_SECONDS.
        self.assertTrue(
            any(t < self.hook.WAIT_TICK_SECONDS for t in ticks),
            f"no shrunk tick observed; all ticks={ticks}",
        )
        # The cap must never be exceeded.
        for t in ticks:
            self.assertLessEqual(t, self.hook.WAIT_TICK_SECONDS)

    # ── Escalation does not fire ──────────────────────────────────────────────

    def test_no_escalation_when_the_role_is_the_default(self):
        box = self._run_with_captured_seam(
            escalate_after=900.0,
            questions=[dict(q, header="Layout") for q in self.QUESTIONS[:1]],
        )
        self.assertIsNone(box["seam"]["escalate_at"])

    def test_no_escalation_when_the_binding_resolves_to_the_default_token(self):
        """``ux = "operator"`` in the machine config: same human, nobody to
        escalate to."""
        box = self._run_with_captured_seam(
            escalate_after=900.0,
            bindings=_make_bindings(roles={"ux": "operator"}),
        )
        self.assertIsNone(box["seam"]["escalate_at"])

    def test_no_escalation_when_the_role_fell_back_to_the_default(self):
        """Unreachable ≠ unanswered (decision 6): the question already went to
        the operator, so there is nowhere to escalate."""
        # No ``ux`` entry anywhere → resolve_destination reroutes to the
        # operator and reports no escalation policy.
        box = self._run_with_captured_seam(
            escalate_after=900.0,
            bindings=_make_bindings(roles={"arch": "rly_arch"}),
        )
        self.assertIsNone(box["seam"]["escalate_at"])
        self.assertTrue(
            all(c["token"] == "rly_op" for c in box["sends"].calls)
        )

    def test_no_escalation_after_a_send_failure_rerouted_to_the_default(self):
        """The retry already targets the default destination."""
        seam = {}

        def _probe(groups, group_tokens, deadline, *,
                   escalate_at=None, send_escalation=None):
            seam["escalate_at"] = escalate_at
            return None

        sends = _SendCapture(fail_token="rly_ux")
        self._run(
            _GatedRelay({}),
            sends=sends,
            escalate_after=900.0,
            extra_patches=[
                patch.object(self.hook, "_wait_for_group_answers", side_effect=_probe)
            ],
        )
        # The role send failed and the retry went to the default token…
        self.assertEqual(sends.calls[0]["token"], "rly_ux")
        self.assertTrue(any(c["token"] == "rly_op" for c in sends.calls))
        # …so escalation is suppressed.
        self.assertIsNone(seam["escalate_at"])


class TestAgentWrittenDecisions(unittest.TestCase):
    """Epic 22 / task 22-02: a decision written into the state store by an
    external agent must resolve a request parked on the **relay** path, and the
    Telegram message must be closed out — keyboard stripped, nudges stopped.
    57-05: nothing is PATCHed into the message; the agent's attribution lives
    in the state-store row the agent reads.

    These drive the real state store (isolated by the runner's env vars) — the
    point of most of them is what ``update_request_state`` actually persists.
    """

    def setUp(self):
        import permission_request_hook as hook
        import telegram_permission_router as tpr
        self.hook = hook
        self.tpr = tpr

    def _pending(self, command="rm -rf dist", **kwargs):
        from permission_state_store import create_request

        return create_request(
            session_id=kwargs.pop("session_id", "agent-decision-session"),
            cwd=kwargs.pop("cwd", "/test/workspace"),
            tool_name="Bash",
            tool_input={"command": command},
            permission_suggestions=[],
            ttl_seconds=300,
            **kwargs,
        )

    @staticmethod
    def _decide(request_id, state, action, actor="sess-abc123 @ workspace"):
        """Exactly the write task 22-03's ``decide`` tool performs: the fixed
        ``{"action": ...}`` decision shape, the agent source, the actor."""
        from permission_state_store import (
            RESOLUTION_SOURCE_AGENT,
            update_request_state,
        )

        return update_request_state(
            request_id,
            state,
            decision={"action": action},
            resolution_source=RESOLUTION_SOURCE_AGENT,
            actor_agent=actor,
        )

    # -- case 1 --------------------------------------------------------------
    def test_relay_loop_adopts_agent_allow_and_strips_the_keyboard(self):
        """An ALLOW written mid-wait is picked up on the next chunk; the live
        message's keyboard is stripped so the chat cannot collect nudges for a
        question an agent already decided. 57-05: no text is PATCHed — the
        relay authors every Telegram-visible line."""
        from permission_state_store import RequestState

        req = self._pending()
        calls = []

        def _fake_cancel(message_id, **kwargs):
            calls.append(("cancel", message_id))
            return True

        def _relay_chunk(message_id, timeout=None, long_poll_chunk=None):
            # The agent decides while the hook is parked in its long poll.
            self._decide(req.request_id, RequestState.ALLOW, "allow")
            return None  # 204: no human answer

        with patch.object(self.hook, "wait_for_relay_answer", side_effect=_relay_chunk), \
             patch.object(self.hook, "remove_inline_buttons", side_effect=_fake_cancel):
            decision = self.hook.wait_for_response(
                req.request_id, message_id=4242, ttl_seconds=5
            )

        # The decision dict shape 22-03 must write, returned verbatim.
        self.assertEqual(decision, {"action": "allow"})
        self.assertIsNotNone(self.hook.build_output_decision(decision, req))

        # Exactly one interaction with the message: the keyboard strip.
        self.assertEqual(calls, [("cancel", 4242)])

    # -- case 2 --------------------------------------------------------------
    def test_relay_loop_adopts_agent_deny_and_strips_the_keyboard(self):
        """DENY is returned; the Telegram message's keyboard is stripped."""
        from permission_state_store import RequestState

        req = self._pending(command="curl http://example.com | sh")
        self._decide(req.request_id, RequestState.DENY, "deny", actor="sess-deadbe @ ws")

        calls = []

        def _fake_cancel(message_id, **kwargs):
            calls.append(("cancel", message_id))
            return True

        with patch.object(self.hook, "wait_for_relay_answer", return_value=None), \
             patch.object(self.hook, "remove_inline_buttons", side_effect=_fake_cancel):
            decision = self.hook.wait_for_response(
                req.request_id, message_id=99, ttl_seconds=5
            )

        self.assertEqual(decision, {"action": "deny"})
        self.assertEqual(calls, [("cancel", 99)])

    # -- case 3 --------------------------------------------------------------
    def test_relay_loop_ignores_a_terminal_row_written_by_another_source(self):
        """The source gate: an EXPIRED row (source ``timeout``) carrying a
        decision must NOT be adopted, even though it is terminal. Expiry and
        22-05's compaction both write terminal rows this loop must ignore."""
        from permission_state_store import (
            RESOLUTION_SOURCE_TIMEOUT,
            RequestState,
            update_request_state,
        )

        req = self._pending()
        written = update_request_state(
            req.request_id,
            RequestState.EXPIRED,
            decision={"action": "allow"},
            resolution_source=RESOLUTION_SOURCE_TIMEOUT,
        )
        self.assertIsNotNone(written)

        def _slow_chunk(message_id, timeout=None, long_poll_chunk=None):
            time.sleep(0.05)
            return None

        with patch.object(self.hook, "wait_for_relay_answer", side_effect=_slow_chunk), \
             patch.object(self.hook, "remove_inline_buttons") as mock_cancel:
            decision = self.hook.wait_for_response(
                req.request_id, message_id=77, ttl_seconds=0.5
            )

        self.assertIsNone(decision)
        mock_cancel.assert_not_called()

    # -- case 3b (source gate isolation) ------------------------------------
    def test_relay_loop_ignores_an_externally_decidable_state_with_non_agent_source(self):
        """The source gate alone must block adoption, even when the state would
        pass the state gate.

        A row in state ALLOW (which *is* in ``_EXTERNALLY_DECIDABLE_STATES``)
        carrying a decision dict but written with source ``telegram`` must NOT
        be adopted. Without the source check, the loop would return that
        decision and attribute it to an agent that never acted.

        This is the scenario 22-05's compaction creates: old ALLOW/DENY rows
        rewritten with a non-agent source that still carry a decision dict.
        """
        from permission_state_store import (
            RESOLUTION_SOURCE_TELEGRAM,
            RequestState,
            update_request_state,
        )

        req = self._pending()
        written = update_request_state(
            req.request_id,
            RequestState.ALLOW,
            decision={"action": "allow"},
            resolution_source=RESOLUTION_SOURCE_TELEGRAM,
        )
        self.assertIsNotNone(written)

        def _slow_chunk(message_id, timeout=None, long_poll_chunk=None):
            time.sleep(0.05)
            return None

        with patch.object(self.hook, "wait_for_relay_answer", side_effect=_slow_chunk), \
             patch.object(self.hook, "remove_inline_buttons") as mock_cancel:
            decision = self.hook.wait_for_response(
                req.request_id, message_id=78, ttl_seconds=0.5
            )

        # Source gate blocks it: the loop must time out returning None, not
        # adopt the telegram-sourced row.
        self.assertIsNone(decision)
        mock_cancel.assert_not_called()

    # -- case 4 --------------------------------------------------------------
    def test_human_and_agent_race_resolve_the_request_exactly_once(self):
        """Terminal-state idempotency is what makes the race safe: whoever
        writes second gets ``None`` from ``update_request_state`` and the
        winner's decision is returned once. Both orderings, real store."""
        from permission_state_store import (
            RESOLUTION_SOURCE_AGENT,
            RESOLUTION_SOURCE_TELEGRAM,
            RequestState,
            get_request,
        )

        # (a) human first, agent second.
        req = self._pending()
        with patch.object(self.hook, "wait_for_relay_answer",
                          return_value={"via": "button", "value": "allow"}), \
             patch.object(self.hook, "remove_inline_buttons") as mock_cancel:
            decision = self.hook.wait_for_response(
                req.request_id, message_id=11, ttl_seconds=5
            )
        self.assertEqual(decision, {"action": "allow"})
        # The relay branch resolved it (one keyboard strip), not the agent
        # branch — which would have been the second strip.
        self.assertEqual(mock_cancel.call_count, 1)

        loser = self._decide(req.request_id, RequestState.DENY, "deny")
        self.assertIsNone(loser)
        row = get_request(req.request_id)
        self.assertEqual(row.state, RequestState.ALLOW.value)
        self.assertEqual(row.resolution_source, RESOLUTION_SOURCE_TELEGRAM)
        self.assertIsNone(row.actor_agent)

        # (b) agent first, human's relay write second.
        req2 = self._pending()
        winner = self._decide(req2.request_id, RequestState.ALLOW, "allow")
        self.assertIsNotNone(winner)

        with patch.object(self.hook, "wait_for_relay_answer", return_value=None), \
             patch.object(self.hook, "remove_inline_buttons"):
            decision2 = self.hook.wait_for_response(
                req2.request_id, message_id=12, ttl_seconds=5
            )
        self.assertEqual(decision2, {"action": "allow"})

        # The human's tap lands a moment later: the store refuses it.
        self.hook._mark_relay_resolved(req2.request_id, {"action": "deny"})
        row2 = get_request(req2.request_id)
        self.assertEqual(row2.state, RequestState.ALLOW.value)
        self.assertEqual(row2.resolution_source, RESOLUTION_SOURCE_AGENT)
        self.assertEqual(row2.decision, {"action": "allow"})

    # -- case 5 --------------------------------------------------------------
    def test_state_store_only_path_returns_an_agent_written_allow(self):
        """The relay-less path already honors any terminal decision — an
        agent-sourced one must pass through unchanged."""
        from permission_state_store import RequestState

        req = self._pending()
        self._decide(req.request_id, RequestState.ALLOW, "allow")

        decision = self.hook._wait_state_store_only(req.request_id, ttl_seconds=5)
        self.assertEqual(decision, {"action": "allow"})

    def test_reply_and_whitelist_are_not_externally_decidable(self):
        """v1 scope: only allow/deny/stop may be written from outside."""
        self.assertEqual(
            self.hook._EXTERNALLY_DECIDABLE_STATES,
            {"allow", "deny", "stop"},
        )


class TestSignalHandler(unittest.TestCase):
    """Epic 26 layer 1: _on_interrupt registry and signal handler (task 26-01 §3).

    Cases 3-7 from the task spec. The handler is called directly (with os._exit
    patched) rather than via a real signal — sending a real signal to the test
    runner would be catastrophic.
    """

    def setUp(self):
        import permission_request_hook as hook
        import telegram_permission_router as tpr
        import permission_state_store as pss
        self.hook = hook
        self.tpr = tpr
        self.pss = pss

        # Isolated state store — same pattern as TestSweepOrphanedRequests.
        self.temp_dir = Path(tempfile.mkdtemp(prefix="signal-handler-test-"))
        self.state_file = self.temp_dir / "permission_requests.jsonl"
        self._patches = [
            patch.object(pss, "STATE_FILE", self.state_file),
            patch.object(pss, "AUDIT_LOG_FILE",
                         self.temp_dir / "permission_actions.jsonl"),
        ]
        for p in self._patches:
            p.start()

        # Reset the module-level registry and arming flag for each test.
        self._orig_live_rows = dict(hook._LIVE_ROWS)
        hook._LIVE_ROWS.clear()
        self._orig_handler_armed = hook._handler_armed
        hook._handler_armed = False

    def tearDown(self):
        for p in self._patches:
            p.stop()
        # Restore registry state so other tests are unaffected.
        self.hook._LIVE_ROWS.clear()
        self.hook._LIVE_ROWS.update(self._orig_live_rows)
        self.hook._handler_armed = self._orig_handler_armed
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_pending(self, request_id: str, msg_id: int = None) -> "PermissionRequest":
        from permission_state_store import create_request
        req = create_request(
            session_id="s-" + request_id,
            cwd="/test",
            tool_name="Bash",
            tool_input={"command": "ls"},
            permission_suggestions=[],
            ttl_seconds=60,
        )
        # Override the request_id to make tests predictable.
        import json
        rows = self.state_file.read_text().splitlines()
        rewritten = []
        for line in rows:
            d = json.loads(line)
            if d["request_id"] == req.request_id:
                d["request_id"] = request_id
                if msg_id is not None:
                    d["telegram_message_id"] = msg_id
            rewritten.append(json.dumps(d))
        self.state_file.write_text("\n".join(rewritten) + "\n")
        req.request_id = request_id
        if msg_id is not None:
            req.telegram_message_id = msg_id
        return req

    # ── Case 3 ───────────────────────────────────────────────────────────────

    def test_interrupt_marks_both_rows_terminal_and_revokes(self):
        """Two registered rows → both resolved_terminal/interrupted; revoke
        called once per row that has a message_id."""
        req_a = self._make_pending("int-row-a", msg_id=101)
        req_b = self._make_pending("int-row-b", msg_id=102)
        self.hook._register_live_row(req_a)
        self.hook._register_live_row(req_b)

        revoked = []
        def fake_revoke(row):
            revoked.append(row.telegram_message_id)
            return True

        with patch.object(self.tpr, "remove_inline_buttons"), \
             patch.object(self.tpr, "set_message_reaction"), \
             patch.object(self.hook.telegram_router, "revoke_telegram_message",
                          side_effect=fake_revoke), \
             patch.object(self.hook.os, "_exit"):
            self.hook._on_interrupt(15, None)

        # Both rows must be marked terminal.
        from permission_state_store import get_request, RESOLUTION_SOURCE_INTERRUPTED
        row_a = get_request("int-row-a")
        row_b = get_request("int-row-b")
        self.assertEqual(row_a.state, "resolved_terminal")
        self.assertEqual(row_a.resolution_source, RESOLUTION_SOURCE_INTERRUPTED)
        self.assertEqual(row_b.state, "resolved_terminal")
        self.assertEqual(row_b.resolution_source, RESOLUTION_SOURCE_INTERRUPTED)

        # Revoke called once per row with a message_id.
        self.assertIn(101, revoked)
        self.assertIn(102, revoked)
        self.assertEqual(len(revoked), 2)

    # ── Case 4 ───────────────────────────────────────────────────────────────

    def test_interrupt_no_message_id_marks_terminal_no_revoke(self):
        """A registered row with no telegram_message_id is marked terminal but
        no revoke is attempted."""
        req = self._make_pending("int-no-msg")
        req.telegram_message_id = None
        self.hook._register_live_row(req)

        revoked = []
        with patch.object(self.hook.telegram_router, "revoke_telegram_message",
                          side_effect=lambda r: revoked.append(r)), \
             patch.object(self.hook.os, "_exit"):
            self.hook._on_interrupt(15, None)

        from permission_state_store import get_request
        row = get_request("int-no-msg")
        self.assertEqual(row.state, "resolved_terminal")
        self.assertEqual(len(revoked), 0)

    # ── Case 5 ───────────────────────────────────────────────────────────────

    def test_already_resolved_row_keeps_its_resolution(self):
        """A row already resolved (e.g. via Telegram) must not be re-labelled
        interrupted when the handler fires. update_request_state is idempotent
        for terminal rows."""
        from permission_state_store import (
            update_request_state, get_request,
            RequestState, RESOLUTION_SOURCE_TELEGRAM,
        )
        req = self._make_pending("int-already-done", msg_id=999)
        # Resolve it via Telegram first.
        update_request_state(
            "int-already-done",
            RequestState.ALLOW,
            resolution_source=RESOLUTION_SOURCE_TELEGRAM,
        )

        # Register (simulates the hook having registered before resolution).
        self.hook._register_live_row(req)

        with patch.object(self.hook.telegram_router, "revoke_telegram_message"), \
             patch.object(self.hook.os, "_exit"):
            self.hook._on_interrupt(15, None)

        row = get_request("int-already-done")
        # Must keep the original resolution, not be overwritten by interrupted.
        self.assertEqual(row.state, "allow")
        self.assertEqual(row.resolution_source, RESOLUTION_SOURCE_TELEGRAM)

    # ── Case 6 ───────────────────────────────────────────────────────────────

    def test_revoke_failure_does_not_stop_other_rows(self):
        """If revoke raises for one row, the other rows are still processed
        and no exception escapes the handler."""
        req_a = self._make_pending("int-revoke-fail-a", msg_id=201)
        req_b = self._make_pending("int-revoke-fail-b", msg_id=202)
        self.hook._register_live_row(req_a)
        self.hook._register_live_row(req_b)

        revoked = []
        def fake_revoke(row):
            if row.telegram_message_id == 201:
                raise RuntimeError("network error")
            revoked.append(row.telegram_message_id)
            return True

        with patch.object(self.hook.telegram_router, "revoke_telegram_message",
                          side_effect=fake_revoke), \
             patch.object(self.hook.os, "_exit"):
            # Must not raise.
            self.hook._on_interrupt(15, None)

        # Row b must still be revoked despite row a failing.
        self.assertIn(202, revoked)

        # Only the row whose card is known closed is marked; the other stays
        # within the orphan sweep's reach (task 61).
        from permission_state_store import get_request
        self.assertEqual(get_request("int-revoke-fail-a").state, "pending")
        self.assertEqual(get_request("int-revoke-fail-b").state, "resolved_terminal")

    # ── Task 61: a row is marked only once its card is closed ────────────────

    def _interrupt(self, revoke):
        with patch.object(self.hook.telegram_router, "revoke_telegram_message",
                          side_effect=revoke), \
             patch.object(self.hook.os, "_exit") as exit_:
            self.hook._on_interrupt(15, None)
        exit_.assert_called_once_with(0)

    def test_unconfirmed_cancel_leaves_the_row_for_the_sweep(self):
        """The incident: the handler could not close a card. The row must still
        be pending, so that the sweep returns it once the owner is gone."""
        req = self._make_pending("t61-unconfirmed", msg_id=301)
        self.hook._register_live_row(req)
        self._interrupt(lambda row: False)
        self.assertEqual(self.pss.get_request("t61-unconfirmed").state, "pending")

        rows = [json.loads(l) for l in self.state_file.read_text().splitlines()]
        dead = subprocess.Popen(["true"])
        dead.wait()
        for r in rows:
            r["owner_pid"] = dead.pid
        self.state_file.write_text("".join(json.dumps(r) + "\n" for r in rows))
        swept = self.pss.sweep_orphaned_requests()
        self.assertEqual([r.telegram_message_id for r in swept], [301])

    def test_no_row_is_marked_before_its_cancel_is_sent(self):
        """A kill during the cancels must find every row still pending."""
        for n in (1, 2, 3):
            self.hook._register_live_row(
                self._make_pending(f"t61-order-{n}", msg_id=310 + n))
        seen = []

        def revoke(row):
            seen.append(self.pss.get_request(row.request_id).state)
            return True

        self._interrupt(revoke)
        self.assertEqual(seen, ["pending"] * 3)
        for n in (1, 2, 3):
            self.assertEqual(
                self.pss.get_request(f"t61-order-{n}").state, "resolved_terminal")

    def test_cancels_run_in_parallel_within_one_budget(self):
        """One hung cancel neither blocks the others nor outlasts the budget."""
        release = threading.Event()
        self.addCleanup(release.set)
        # All three must be in flight together, or the barrier breaks.
        barrier = threading.Barrier(3, timeout=5)
        for n in (1, 2, 3):
            self.hook._register_live_row(
                self._make_pending(f"t61-par-{n}", msg_id=320 + n))

        def revoke(row):
            barrier.wait()
            if row.telegram_message_id == 321:
                release.wait(30)
            return True

        started = time.monotonic()
        self._interrupt(revoke)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.pss.get_request("t61-par-1").state, "pending")
        self.assertEqual(self.pss.get_request("t61-par-2").state, "resolved_terminal")
        self.assertEqual(self.pss.get_request("t61-par-3").state, "resolved_terminal")

    # ── Case 7 ───────────────────────────────────────────────────────────────

    def test_handler_arming_is_idempotent(self):
        """Registering N rows must install the handler exactly once, not N times."""
        import signal as signal_mod

        req_a = self._make_pending("int-arm-a")
        req_b = self._make_pending("int-arm-b")
        req_c = self._make_pending("int-arm-c")

        arm_count = [0]
        original_signal = signal_mod.signal

        def counting_signal(sig, handler):
            arm_count[0] += 1
            return original_signal(sig, handler)

        with patch.object(self.hook.signal, "signal", side_effect=counting_signal):
            self.hook._register_live_row(req_a)
            self.hook._register_live_row(req_b)
            self.hook._register_live_row(req_c)

        # Three signals × one arming = 3 calls total (SIGTERM, SIGHUP, SIGINT).
        self.assertEqual(arm_count[0], 3,
                         "handler must be armed exactly once (3 signals × 1)")


# ── 29-01: local-mode (no Telegram) tests ─────────────────────────────────────

class TestImportWithoutTelegramRouter(unittest.TestCase):
    """The hook must import cleanly when telegram_permission_router and
    roles_config are both absent (permission-hooks-only machine)."""

    def test_import_succeeds_without_router(self):
        """Hide telegram_permission_router and roles_config; reimport the hook."""
        import importlib
        import shutil
        import tempfile

        tmpdir = tempfile.mkdtemp()
        try:
            hooks_dir = os.path.realpath(
                str(Path(__file__).parent.parent / ".claude" / "hooks")
            )
            for f in os.listdir(hooks_dir):
                if f in (
                    "telegram_permission_router.py",
                    "roles_config.py",
                    "posttool_hook.py",
                    "reply_injector.py",
                ):
                    continue
                src = os.path.join(hooks_dir, f)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(tmpdir, f))

            # Replace sys.path: drop every entry where telegram_permission_router
            # is importable, so the import cannot find the real module.  This
            # covers both the repo copy and the installed ~/.claude/hooks/ copy.
            saved_path = sys.path[:]
            sys.path[:] = [
                p for p in saved_path
                if not os.path.isfile(os.path.join(p, "telegram_permission_router.py"))
            ]
            sys.path.insert(0, tmpdir)

            # Purge cached modules so the reimport picks up the tmp dir.
            purged = {}
            for name in list(sys.modules):
                if any(k in name for k in (
                    "telegram_permission_router",
                    "roles_config",
                    "permission_request_hook",
                    "permission_state_store",
                    "session_yolo_store",
                    "settings_writer",
                )):
                    purged[name] = sys.modules.pop(name)

            try:
                mod = importlib.import_module("permission_request_hook")
                self.assertFalse(mod._TELEGRAM_ROUTER_AVAILABLE)
                self.assertIsNone(mod.telegram_router)
            finally:
                # Restore everything.
                sys.path[:] = saved_path
                sys.modules.update(purged)
        finally:
            shutil.rmtree(tmpdir)


class TestLocalModeAutoAllow(unittest.TestCase):
    """29-01 §2 ordering fix: auto-allow paths fire even when the relay is off.

    Three scenarios: router absent, router present but TELEGRAM_ENABLED=False,
    and the no-yolo/no-bypass fallback (exit 0, no decision).
    """

    def _run_main(self, payload, *, yolo=False, bypass=False,
                  telegram_enabled=False, router_available=True):
        """Drive main() and return (exit_code, printed_lines, mocks)."""
        request = _make_request(
            request_id="local-req",
            session_id=payload["session_id"],
            tool_input=payload["tool_input"],
        )
        printed = []

        def _set_telegram():
            if router_available:
                permission_request_hook.telegram_router.TELEGRAM_ENABLED = telegram_enabled
            # If router not available, telegram_router is already mocked to None below.

        patches = [
            patch("permission_request_hook.cleanup_expired_requests"),
            patch("permission_request_hook.sweep_orphaned_requests", return_value=[]),
            patch("permission_request_hook.session_yolo_store.prune"),
            patch("permission_request_hook.session_yolo_store.is_enabled",
                  return_value=yolo),
            patch("permission_request_hook.create_request", return_value=request),
            patch("permission_request_hook.update_request_state"),
            patch("permission_request_hook.send_permission_message",
                  return_value=12345),
            patch("permission_request_hook.wait_for_response",
                  return_value={"action": "allow"}),
            patch("permission_request_hook.handle_ask_user_question",
                  return_value=None),
            patch("permission_request_hook.time.sleep"),
            patch("permission_request_hook.load_telegram_config",
                  side_effect=_set_telegram),
            patch("sys.stdin", io.StringIO(json.dumps(payload))),
            patch("builtins.print",
                  side_effect=lambda *a, **kw: printed.append(a[0] if a else "")),
        ]
        if not router_available:
            patches.append(
                patch.object(permission_request_hook, "telegram_router", None)
            )
            patches.append(
                patch.object(permission_request_hook, "_TELEGRAM_ROUTER_AVAILABLE", False)
            )

        mock_refs = {}

        # Enter all patches.
        entered = []
        for p in patches:
            m = p.__enter__()
            entered.append(p)
            # Capture interesting mocks by their attribute name.
            if hasattr(p, "attribute"):
                if p.attribute == "update_request_state":
                    mock_refs["update"] = m
                elif p.attribute == "send_permission_message":
                    mock_refs["send"] = m

        try:
            with self.assertRaises(SystemExit) as ctx:
                permission_request_hook.main()
        finally:
            for p in reversed(entered):
                p.__exit__(None, None, None)

        return ctx.exception.code, printed, mock_refs

    @staticmethod
    def _payload(**overrides):
        base = {
            "session_id": "local-session",
            "cwd": "/tmp/workspace",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
            "permission_suggestions": [],
            "permission_mode": "",
        }
        base.update(overrides)
        return base

    # ── Router absent ──────────────────────────────────────────────────────

    def test_router_absent_yolo_auto_allows(self):
        code, printed, mocks = self._run_main(
            self._payload(), yolo=True, router_available=False,
        )
        self.assertEqual(code, 0)
        self.assertTrue(printed, "should have printed an allow decision")
        output = json.loads(printed[-1])
        self.assertEqual(
            output["hookSpecificOutput"]["decision"]["behavior"], "allow",
        )
        mocks["update"].assert_called_once()
        _args, _kwargs = mocks["update"].call_args
        self.assertEqual(_args[1], RequestState.ALLOW)

    def test_router_absent_bypass_auto_allows(self):
        code, printed, mocks = self._run_main(
            self._payload(permission_mode="bypassPermissions"),
            router_available=False,
        )
        self.assertEqual(code, 0)
        output = json.loads(printed[-1])
        self.assertEqual(
            output["hookSpecificOutput"]["decision"]["behavior"], "allow",
        )
        mocks["update"].assert_called_once()
        _args, _kwargs = mocks["update"].call_args
        self.assertEqual(_args[1], RequestState.ALLOW)

    def test_router_absent_no_yolo_no_bypass_exits_without_decision(self):
        code, printed, mocks = self._run_main(
            self._payload(), router_available=False,
        )
        self.assertEqual(code, 0)
        # No JSON output — exit 0 with nothing printed means "use terminal".
        json_lines = [l for l in printed if l and l.strip().startswith("{")]
        self.assertEqual(json_lines, [], "should emit no decision JSON")
        # Invariant 1: no path fabricates a decision — update_request_state must
        # NOT be called when the hook exits without resolving the request.
        self.assertEqual(mocks.get("update").call_count, 0)

    # ── Router present, TELEGRAM_ENABLED=False (regression for §2) ─────────

    def test_router_present_disabled_yolo_auto_allows(self):
        """Regression: this fails on main before the §2 ordering fix."""
        code, printed, mocks = self._run_main(
            self._payload(), yolo=True,
            telegram_enabled=False, router_available=True,
        )
        self.assertEqual(code, 0)
        output = json.loads(printed[-1])
        self.assertEqual(
            output["hookSpecificOutput"]["decision"]["behavior"], "allow",
        )
        mocks["update"].assert_called_once()
        _args, _kwargs = mocks["update"].call_args
        self.assertEqual(_args[1], RequestState.ALLOW)

    def test_router_present_disabled_bypass_auto_allows(self):
        """Regression: this fails on main before the §2 ordering fix."""
        code, printed, mocks = self._run_main(
            self._payload(permission_mode="bypassPermissions"),
            telegram_enabled=False, router_available=True,
        )
        self.assertEqual(code, 0)
        output = json.loads(printed[-1])
        self.assertEqual(
            output["hookSpecificOutput"]["decision"]["behavior"], "allow",
        )
        mocks["update"].assert_called_once()
        _args, _kwargs = mocks["update"].call_args
        self.assertEqual(_args[1], RequestState.ALLOW)

    # ── AskUserQuestion with Telegram disabled ─────────────────────────────

    def test_ask_user_question_telegram_disabled_falls_back_to_terminal(self):
        """AskUserQuestion with Telegram off exits 0 with no decision."""
        code, printed, _mocks = self._run_main(
            self._payload(
                tool_name="AskUserQuestion",
                tool_input={"questions": [{"question": "which?", "options": []}]},
            ),
            telegram_enabled=False, router_available=True,
        )
        self.assertEqual(code, 0)
        json_lines = [l for l in printed if l and l.strip().startswith("{")]
        self.assertEqual(json_lines, [], "should emit no decision JSON")

    # ── Distinct log lines ─────────────────────────────────────────────────

    def test_log_line_router_not_installed(self):
        """'Not installed' log differs from 'configured but unusable'."""
        logged = []
        with patch.object(permission_request_hook, "error_log",
                          side_effect=lambda m: logged.append(m)):
            self._run_main(self._payload(), router_available=False)
        self.assertTrue(
            any("not installed" in m.lower() or "not found" in m.lower() for m in logged),
            f"expected 'not installed' log line, got: {logged}",
        )
        self.assertFalse(
            any("relay-client config init" in m for m in logged),
            "should not advise relay-client config init when module is absent",
        )

    def test_log_line_relay_configured_but_unusable(self):
        logged = []
        with patch.object(permission_request_hook, "error_log",
                          side_effect=lambda m: logged.append(m)):
            self._run_main(
                self._payload(),
                telegram_enabled=False, router_available=True,
            )
        self.assertTrue(
            any("relay-client config init" in m for m in logged),
            f"expected relay config advice, got: {logged}",
        )


class TestYoloStoreFallbackStillAutoAllows(unittest.TestCase):
    """40-03 (b): the store branch stays as the fallback for a stripped update.

    The harness strips permission updates for tools that declare
    ``suppressesAllPermissionUpdates`` / ``suppressesAlwaysAllowRule``, so the
    ``setMode`` riding on a YOLO tap can silently do nothing. When that
    happens the store flag is the only thing left: the top of ``main()`` must
    still auto-allow without sending a Telegram message.
    """

    def _run_main(self, payload, *, store_enabled):
        """Drive main() with the store consulted; return (code, printed, mocks)."""
        request = _make_request(
            request_id="yolo-req",
            session_id=payload["session_id"],
            tool_input=payload["tool_input"],
        )
        printed = []

        def _enable():
            permission_request_hook.telegram_router.TELEGRAM_ENABLED = True

        _prior_enabled = permission_request_hook.telegram_router.TELEGRAM_ENABLED
        try:
            with patch("permission_request_hook.cleanup_expired_requests"), \
                    patch("permission_request_hook.sweep_orphaned_requests", return_value=[]), \
                    patch("permission_request_hook.session_yolo_store.prune"), \
                    patch("permission_request_hook.session_yolo_store.is_enabled",
                          return_value=store_enabled) as mock_is_enabled, \
                    patch("permission_request_hook.create_request",
                          return_value=request), \
                    patch("permission_request_hook.update_request_state") as mock_update, \
                    patch("permission_request_hook.send_permission_message",
                          return_value=12345) as mock_send, \
                    patch("permission_request_hook.wait_for_response",
                          return_value={"action": "deny"}), \
                    patch("permission_request_hook.time.sleep"), \
                    patch("permission_request_hook.load_telegram_config", side_effect=_enable), \
                    patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                    patch("builtins.print",
                          side_effect=lambda *a, **kw: printed.append(a[0] if a else "")):
                with self.assertRaises(SystemExit) as ctx:
                    permission_request_hook.main()
        finally:
            # ``_enable`` mutates a module global; leave it as it was found.
            permission_request_hook.telegram_router.TELEGRAM_ENABLED = _prior_enabled

        return ctx.exception.code, printed, {
            "update": mock_update,
            "send": mock_send,
            "is_enabled": mock_is_enabled,
        }

    @staticmethod
    def _payload(**overrides):
        base = {
            "session_id": "yolo-session",
            "cwd": "/tmp/workspace",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
            "permission_suggestions": [],
            # A YOLO tap did NOT reach the harness' mode — the update was
            # stripped — so the payload still reports the original mode.
            "permission_mode": "default",
        }
        base.update(overrides)
        return base

    def test_store_flag_auto_allows_without_prompting(self):
        code, printed, mocks = self._run_main(self._payload(), store_enabled=True)

        self.assertEqual(code, 0)
        mocks["is_enabled"].assert_called_once_with("yolo-session")
        mocks["send"].assert_not_called()
        output = json.loads(printed[-1])
        self.assertEqual(
            output["hookSpecificOutput"]["decision"]["behavior"], "allow",
        )
        # The store branch's allow must NOT carry a setMode: it fires on a
        # later request, by which time the accepted update (if any) has already
        # been applied, and re-sending it would be redundant.
        self.assertNotIn(
            "updatedPermissions", output["hookSpecificOutput"]["decision"],
        )
        mocks["update"].assert_called_once()
        args, kwargs = mocks["update"].call_args
        self.assertEqual(args[0], "yolo-req")
        self.assertEqual(args[1], RequestState.ALLOW)
        self.assertEqual(kwargs["decision"], {"action": "yolo"})
        self.assertEqual(kwargs["resolution_source"], RESOLUTION_SOURCE_TELEGRAM)

    def test_store_flag_off_still_prompts(self):
        """Guard: the fallback is the store, not "allow everything"."""
        _code, _printed, mocks = self._run_main(self._payload(), store_enabled=False)

        mocks["send"].assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
