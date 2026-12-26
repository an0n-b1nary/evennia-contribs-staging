# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Real commands and msg_contents exercise privacy and template safety."""

from unittest.mock import patch

from django.test import override_settings

from evennia_links import room_lines
from evennia_rp_contest import narration, opposed, services
from evennia_rp_contest.commands import CmdChallenge, CmdContest, CmdTest, ContestCmdSet
from evennia_rp_contest.models import Challenge, CheckRecord, OpposedInvitation
from evennia_rp_contest.parsing import ChallengeRequest, parse_challenge, parse_test
from evennia_rp_rules.dice import ScriptedRoller
from evennia_rp_rules.modifiers import ScoreBonus
from evennia_rp_rules.subjects import DictStatSource

from .base import ContestCommandTest


def hidden_adapter(obj):
    return DictStatSource(
        {"brawn": "Mid"},
        modifiers=[ScoreBonus(1, key="secret", label="Secret", visibility="hidden")],
    )


class CommandTests(ContestCommandTest):
    def test_contest_command_lists_answers_and_refuses_room_characters(self):
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            output = self.call(
                CmdContest(), f"#{self.char2.pk}=brawn/climbing # steady", caller=self.char1
            )
            self.assertTrue(OpposedInvitation.objects.exists(), output)
            invitation = OpposedInvitation.objects.get()
            self.assertEqual(invitation.comment, "steady")
            self.assertIn("sent", self.call(CmdContest(), "", caller=self.char1))
            with patch("evennia.SESSION_HANDLER.session_from_sessid", return_value=None):
                self.call(
                    CmdContest(),
                    f"/answer #{invitation.pk}=brains # careful",
                    caller=self.char2,
                )
            invitation.refresh_from_db()
            self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
            record = CheckRecord.objects.get()
            self.assertEqual(record.opponent_comment, "careful")

            self.call(CmdContest(), f"#{self.char2.pk}=brains", caller=self.char1)
            invite2 = OpposedInvitation.objects.exclude(pk=invitation.pk).get()
            with patch("evennia.SESSION_HANDLER.session_from_sessid", return_value=None):
                self.call(CmdContest(), f"/refuse #{invite2.pk}", caller=self.char2)
            invite2.refresh_from_db()
            self.assertEqual(invite2.status, OpposedInvitation.Status.REFUSED)

    def test_contest_lookup_is_room_scoped_and_cmdset_registers_it(self):
        self.assertIn("+contest", {cmd.key for cmd in ContestCmdSet().commands})
        self.char1.location = self.room2
        self.call(
            CmdContest(),
            f"#{self.char2.pk}=brawn",
            "No character by that name",
            caller=self.char1,
        )
        self.assertFalse(OpposedInvitation.objects.exists())

    def test_contest_lookup_skips_characters_the_caller_cannot_see(self):
        self.char2.locks.add("view:false()")
        for ref in (f"#{self.char2.pk}", self.char2.key):
            self.call(CmdContest(), f"{ref}=brawn", "No character by that name", caller=self.char1)
        self.assertFalse(OpposedInvitation.objects.exists())

    def test_opposed_public_history_hides_ratings_and_review_keeps_detail(self):
        from unittest.mock import patch

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch("evennia_rp_contest.opposed._send_participant") as private,
            patch.object(self.room1, "msg_contents") as room_output,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.char1.attributes.add("contest_test_stats", {"brawn": "High"})
            self.char2.attributes.add("contest_test_stats", {"brains": "Low"})
            invitation = opposed.issue(self.char1, self.char2, "brawn")
            record = opposed.answer(self.char2, invitation.pk, "brains", roller=self.scripted(0))

        public = narration.public_text(record)
        self.assertEqual(room_output.call_count, 1)
        template, message_type = room_output.call_args.args[0]
        self.assertEqual(message_type, {"type": "rp_test"})
        room_line = template.format_map(room_output.call_args.kwargs["mapping"])
        self.assertEqual(room_line, public)
        self.assertNotIn(record.rating_display, public)
        self.assertNotIn(record.opponent_rating_display, public)
        self.assertNotEqual(record.rating_display, record.opponent_rating_display)
        with override_settings(RP_CONTEST_SHOW_RATINGS_TO_ROOM=True):
            revealed = narration.public_text(record)
        self.assertIn(record.rating_display, revealed)
        self.assertIn(record.opponent_rating_display, revealed)
        history = self.call(CmdChallenge(), "/history", caller=self.char1)
        self.assertIn(public, history)
        self.assertNotIn(record.rating_display, history)
        self.call(
            CmdChallenge(),
            f"/review #{record.pk}",
            "Only staff",
            caller=self.char2,
        )
        review = self.call(CmdChallenge(), "/review", caller=self.char1)
        self.assertIn('"opposed_contest"', review)
        self.assertIn(record.rating_display, review)
        private_results = [
            call.args[1]
            for call in private.call_args_list
            if "Your opposed contest as " in call.args[1]
        ]
        self.assertEqual(len(private_results), 2)
        self.assertTrue(any(f": {record.rating_display};" in line for line in private_results))
        self.assertTrue(
            any(f": {record.opponent_rating_display};" in line for line in private_results)
        )

    def test_room_lines_name_who_they_concern_and_private_results_do_not(self):
        marks = {"room": [], "private": []}

        def room_line(*args, **kwargs):
            marks["room"].append(room_lines.current())

        def private(*args, **kwargs):
            marks["private"].append(room_lines.current())

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch("evennia_rp_contest.opposed._send_participant", side_effect=private),
            patch.object(self.char2, "msg", side_effect=private),
            patch.object(self.room1, "msg_contents", side_effect=room_line),
            self.captureOnCommitCallbacks(execute=True),
        ):
            services.perform_test(self.char2, parse_test("brawn"), roller=self.scripted(0))
            invitation = opposed.issue(self.char1, self.char2, "brawn")
            opposed.answer(self.char2, invitation.pk, "brains", roller=self.scripted(0))
            challenge = services.open_challenge(self.char1, parse_challenge("Mid=Climb"))
            attempt = services.perform_test(
                self.char2, parse_test(f"#{challenge.number}=brawn"), roller=self.scripted(0)
            )
            services.void_attempt(self.char1, challenge, attempt.pk)

        test, _, _, void, contest = marks["room"]  # The contest announces on commit.
        # The player whose attempt it was, whom the line doesn't name.
        self.assertEqual((void.by, void.about), ({self.char1.pk}, {self.char2.pk}))
        self.assertEqual((test.kind, test.by, test.about), ("contest", {self.char2.pk}, set()))
        # Both rolled, so following either makes it live.
        self.assertEqual((contest.kind, contest.by), ("contest", {self.char1.pk, self.char2.pk}))
        self.assertEqual(contest.about, {self.char1.pk, self.char2.pk})
        self.assertTrue(marks["private"])
        self.assertEqual(set(marks["private"]), {room_lines.LineMarks()})

    def test_player_sets_plain_and_suggested_challenges(self):
        self.call(
            CmdChallenge(),
            "/new Mid=Cross the chasm",
            "Char2 sets challenge #1 (Mid): Cross the chasm",
            caller=self.char2,
        )
        self.call(CmdChallenge(), "/new High=Climb", caller=self.char2)
        self.call(CmdChallenge(), "/suggest #2=brawn/climbing", caller=self.char2)
        self.call(CmdChallenge(), "/once #2", caller=self.char2)
        self.assertEqual(Challenge.objects.count(), 2)
        self.call(CmdChallenge(), "", "Open challenges:", caller=self.char2)

    def test_edit_void_close_once_and_history(self):
        challenge = services.open_challenge(
            self.char2, ChallengeRequest("Mid", "Climb", "brawn", "climbing")
        )
        record = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        self.call(
            CmdChallenge(),
            "/edit #1=Read flames",
            "Char2 edits challenge #1 (Mid): Read flames",
            caller=self.char2,
        )
        self.call(
            CmdChallenge(),
            "/once #1",
            "Char2 marks once challenge #1 (Mid) (once)",
            caller=self.char2,
        )
        self.call(
            CmdChallenge(),
            f"/void #1.{record.pk} # Agreed",
            f"Char2 voids attempt {record.pk} on #1. Agreed",
            caller=self.char2,
        )
        self.call(CmdChallenge(), "/history #1", f"Attempt {record.pk}:", caller=self.char2)
        output = self.call(CmdChallenge(), "/history #1", caller=self.char2)
        self.assertIn("[VOID: Agreed]", output)
        output = self.call(CmdChallenge(), "/review #1", caller=self.char1)
        self.assertIn("[VOID: Agreed]", output)
        self.assertIn('"resolver"', output)
        self.call(CmdChallenge(), "/close #1", "Char2 closes challenge #1", caller=self.char2)
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, "closed")

    def test_setter_and_staff_only_management(self):
        challenge = services.open_challenge(self.char1, parse_challenge("Mid=Prompt"))
        record = services.perform_test(self.char2, parse_test("#1=brawn"), roller=self.scripted(0))
        for text in ("/edit #1=Changed", f"/void #1.{record.pk}", "/close #1", "/once #1"):
            self.call(CmdChallenge(), text, "Only the setter or staff", caller=self.char2)
        self.call(CmdChallenge(), "/review", "Only staff", caller=self.char2)
        challenge.refresh_from_db()
        self.assertEqual(challenge.description, "Prompt")

    @override_settings(
        RP_RULES_SUBJECT_ADAPTER="evennia_rp_contest.tests.test_commands.hidden_adapter"
    )
    def test_hidden_breakdown_never_reaches_history_or_room(self):
        self.char2.key = "Ana"
        with patch.object(self.char1, "msg") as witness:
            record = services.perform_test(self.char2, parse_test("brawn"), roller=self.scripted(0))
        room_line = witness.call_args.kwargs["text"][0]
        self.assertEqual(room_line, "Ana tests Brawn: Good.")
        self.assertNotIn("Mid", room_line)
        self.assertNotRegex(room_line, r"\d")
        self.assertIn("secret", str(record.detail))
        history = self.call(CmdChallenge(), "/history", caller=self.char2)
        self.assertNotIn("secret", history)
        review = self.call(CmdChallenge(), "/review", caller=self.char1)
        self.assertIn("secret", review)
        self.assertIn('"roll"', review)

    def test_real_msg_contents_keeps_mapping_text_literal(self):
        comment = "{braces} $You() |r"
        with patch.object(self.char1, "msg") as witness, patch.object(self.char2, "msg") as tester:
            services.perform_test(
                self.char2, parse_test(f"brawn # {comment}"), roller=self.scripted(0)
            )
        message = witness.call_args.kwargs["text"]
        self.assertIn(comment, message[0])
        self.assertEqual(message[1], {"type": "rp_test"})
        private = tester.call_args.args[0]
        self.assertIn("Mid vs Mid", private[0])
        self.assertNotIn("roll", private[0])

    def test_prompt_name_and_void_reason_are_mapping_values(self):
        self.char2.key = "{actor} $You() |r"
        with patch.object(self.char1, "msg") as witness:
            services.open_challenge(self.char2, parse_challenge("Mid={prompt} $You() |r"))
        message = witness.call_args.kwargs["text"][0]
        self.assertIn(self.char2.key, message)
        self.assertIn("{prompt} $You() |r", message)

    def test_retry_and_alternative_are_announced(self):
        services.open_challenge(self.char2, ChallengeRequest("Mid", "Climb", "brawn", "climbing"))
        with patch.object(self.char1, "msg") as witness:
            services.perform_test(self.char2, parse_test("#1=brains/fire"), roller=self.scripted(0))
            services.perform_test(self.char2, parse_test("#1=brains/fire"), roller=self.scripted(0))
        self.assertIn("(alternative approach) (attempt 2)", witness.call_args.kwargs["text"][0])

    def test_base_command_uses_kernel_roller(self):
        with patch("evennia_rp_rules.pipeline.default_roller", return_value=ScriptedRoller([0])):
            self.call(CmdTest(), "brawn/fire", "Char2 tests Brawn (Fire): Good.", caller=self.char2)
        self.assertEqual(CheckRecord.objects.get().tag, "fire")

    def test_empty_usage_and_bad_switch_combination(self):
        self.call(CmdTest(), "", "Usage: +test", caller=self.char2)
        self.call(CmdChallenge(), "/edit", "Usage: +challenge/edit", caller=self.char2)
        self.call(CmdChallenge(), "/void #1", "Usage: +challenge/void", caller=self.char2)
        self.call(CmdChallenge(), "/new/close Mid=Prompt", "Use one switch", caller=self.char2)
        self.call(CmdChallenge(), "/history", "No tests", caller=self.char2)
        self.call(CmdChallenge(), "", "No open", caller=self.char2)

    def test_cmdset(self):
        self.assertTrue(any(cmd.key == "+test" for cmd in ContestCmdSet().commands))
