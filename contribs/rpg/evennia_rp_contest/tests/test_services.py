# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Outcomes, challenge lifecycle, audit privacy and transactional failures."""

from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from evennia_rp_contest import expiry, opposed, services, signals
from evennia_rp_contest.models import Challenge, CheckRecord, OpposedInvitation
from evennia_rp_contest.parsing import ChallengeRequest, ContestError, parse_challenge, parse_test

from .base import ContestTest


class ServiceTests(ContestTest):
    def open(self, text=None, **kwargs):
        req = (
            parse_challenge(text, **kwargs)
            if text
            else ChallengeRequest(
                "Mid", "Climb", "brawn", "climbing", once=kwargs.get("once", False)
            )
        )
        return services.open_challenge(self.char2, req)

    def test_every_band_and_audit(self):
        cases = (("Low", "awful"), ("Mid", "good"), ("High", "great"))
        for rating, key in cases:
            self.char2.attributes.add("contest_test_stats", {"brawn": rating})
            record = services.perform_test(self.char2, parse_test("brawn"), roller=self.scripted(0))
            self.assertEqual(record.outcome_key, key)
            self.assertEqual(record.detail["ruleset"]["digest"], self.ruleset.digest)
            self.assertIn("roll", record.detail["resolution"])
            self.assertIn("resolver", record.detail["resolution"])
        self.char2.attributes.add("contest_test_stats", {"brawn": "Mid"})
        record = services.perform_test(self.char2, parse_test("brawn"), roller=self.scripted(-1))
        self.assertEqual(record.outcome_key, "bad")

    def test_numbering_survives_close_archive_and_is_per_room(self):
        first = self.open()
        services.close_challenge(first, caller=self.char2)
        first.archive(self.char2)
        self.assertEqual(self.open().number, 2)
        self.char2.location = self.room2
        self.assertEqual(self.open().number, 1)

    def test_explicit_binding_and_prompt_only(self):
        suggested = self.open()
        record = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        self.assertEqual(record.challenge, suggested)
        self.assertFalse(record.alternative)
        plain = self.open("High=Cross the chasm")
        record = services.perform_test(
            self.char2, parse_test("#2=brains/fire"), roller=self.scripted(0)
        )
        self.assertEqual(record.challenge, plain)
        self.assertFalse(record.alternative)
        record = services.perform_test(
            self.char2, parse_test("brawn/climbing"), roller=self.scripted(0)
        )
        self.assertIsNone(record.challenge)
        self.assertEqual(record.difficulty, "Mid")

    def test_alternative_stat_tag_and_missing_tag(self):
        challenge = self.open()
        for text in ("brains/climbing", "brawn/fire", "brawn"):
            record = services.perform_test(
                self.char2, parse_test(f"#{challenge.number}={text}"), roller=self.scripted(0)
            )
            self.assertTrue(record.alternative)
        self.assertEqual(record.attempt_no, 3)

    def test_once_void_and_retry_keep_history(self):
        challenge = self.open(once=True)
        first = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        with self.assertRaisesRegex(ContestError, "only one"):
            services.perform_test(
                self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
            )
        services.void_attempt(self.char2, challenge, first.pk, reason="Agreed OOC")
        first.refresh_from_db()
        self.assertTrue(first.voided)
        second = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        self.assertEqual(second.attempt_no, 2)
        self.assertEqual(CheckRecord.objects.count(), 2)

    def test_unauthorized_management_and_cross_room_lookup(self):
        challenge = services.open_challenge(self.char1, parse_challenge("Mid=Prompt"))
        for operation in (
            lambda: services.edit_challenge(self.char2, challenge, parse_challenge("High=Changed")),
            lambda: services.close_challenge(challenge, caller=self.char2),
            lambda: services.set_once(self.char2, challenge),
            lambda: services.void_attempt(self.char2, challenge, 1),
        ):
            with self.assertRaisesRegex(ContestError, "Only the setter"):
                operation()
        self.char2.location = self.room2
        with self.assertRaisesRegex(ContestError, "No challenge"):
            services.find_challenge(self.char2, challenge.number)

    @override_settings(RP_CONTEST_CAN_SET_CHALLENGE="cmd:perm(Builder)")
    def test_set_permission_is_a_service_guard(self):
        with self.assertRaisesRegex(ContestError, "may not set"):
            self.open()

    def test_edit_preserves_previous_record_and_once(self):
        challenge = self.open(once=True)
        record = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        services.edit_challenge(
            self.char1, challenge, ChallengeRequest("High", "Changed", "brains", "fire")
        )
        record.refresh_from_db()
        self.assertEqual(record.difficulty, "Mid")
        self.assertEqual(challenge.difficulty, "High")
        self.assertTrue(challenge.once)
        self.assertEqual(challenge.edited_by, self.char1)

    def test_missing_stats_do_not_record_or_refresh_idle(self):
        challenge = self.open()
        before = challenge.last_activity
        self.char2.attributes.add("contest_test_stats", {})
        with self.assertRaises(ContestError):
            services.perform_test(
                self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
            )
        challenge.refresh_from_db()
        self.assertEqual(challenge.last_activity, before)
        self.assertFalse(CheckRecord.objects.exists())

    def test_signal_failure_rolls_back_record(self):
        challenge = self.open()
        before = challenge.last_activity

        def fail(sender, **kwargs):
            raise RuntimeError("listener failed")

        signals.check_recorded.connect(fail)
        try:
            with self.assertRaisesRegex(RuntimeError, "listener failed"):
                services.perform_test(
                    self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
                )
        finally:
            signals.check_recorded.disconnect(fail)
        challenge.refresh_from_db()
        self.assertEqual(challenge.last_activity, before)
        self.assertFalse(CheckRecord.objects.exists())

    def test_closed_expired_and_missing_challenges(self):
        challenge = self.open()
        Challenge.objects.filter(pk=challenge.pk).update(
            last_activity=timezone.now() - timedelta(hours=4)
        )
        with self.assertRaisesRegex(ContestError, "closed"):
            services.perform_test(self.char2, parse_test("#1=brawn"), roller=self.scripted(0))
        challenge.refresh_from_db()
        self.assertEqual(challenge.closed_reason, "idle")
        with self.assertRaisesRegex(ContestError, "No challenge"):
            services.perform_test(self.char2, parse_test("#99=brawn"), roller=self.scripted(0))

    def test_test_refreshes_idle_and_sweep_is_idempotent(self):
        challenge = self.open()
        old = timezone.now() - timedelta(hours=2)
        Challenge.objects.filter(pk=challenge.pk).update(last_activity=old)
        services.perform_test(self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0))
        challenge.refresh_from_db()
        self.assertGreater(challenge.last_activity, old)
        future = timezone.now() + timedelta(hours=4)
        self.assertEqual(expiry.sweep_idle(now=future), 1)
        self.assertEqual(expiry.sweep_idle(now=future), 0)

    def test_idle_close_rechecks_activity_after_sweep_snapshot(self):
        challenge = self.open()
        old = timezone.now() - timedelta(hours=4)
        Challenge.objects.filter(pk=challenge.pk).update(last_activity=old)
        challenge.refresh_from_db()
        Challenge.objects.filter(pk=challenge.pk).update(last_activity=timezone.now())
        self.assertFalse(
            services.close_challenge(
                challenge, reason="idle", idle_before=timezone.now() - timedelta(hours=3)
            )
        )
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, "open")

    def test_void_id_disambiguates_different_actors_first_attempts(self):
        challenge = self.open()
        first = services.perform_test(
            self.char1, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        second = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        self.assertEqual((first.attempt_no, second.attempt_no), (1, 1))
        services.void_attempt(self.char2, challenge, second.pk)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.voided)
        self.assertTrue(second.voided)

    @override_settings(RP_CONTEST_CHALLENGE_IDLE_TTL=None)
    def test_idle_disabled(self):
        self.open()
        self.assertEqual(expiry.sweep_idle(now=timezone.now() + timedelta(days=10)), 0)

    def test_no_location(self):
        self.char2.location = None
        with self.assertRaisesRegex(ContestError, "room"):
            self.open()

    def test_deleted_character_and_room_keep_audit(self):
        challenge = self.open()
        record = services.perform_test(
            self.char2, parse_test("#1=brawn/climbing"), roller=self.scripted(0)
        )
        name = self.char2.key
        self.char2.delete()
        record.refresh_from_db()
        challenge.refresh_from_db()
        self.assertEqual(record.actor_name, name)
        self.assertIsNone(record.character)
        self.assertIsNone(challenge.set_by)

    @override_settings(
        RP_CONTEST_SCENE_ID_RESOLVER="evennia_rp_contest.tests.test_services.custom_scene_id"
    )
    def test_custom_scene_resolver(self):
        self.assertEqual(services.scene_id_for(self.char2), 4242)

    def test_opposed_consent_resolves_once_and_draw_uses_margin_sign(self):
        from unittest.mock import patch

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(
                self.char2,
                self.char1,
                "brawn",
                "climbing",
                "steady pull",
            )
            self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)
            self.assertEqual(opposed.list_pending(self.char2)[0].split()[1], "sent:")
            self.assertEqual(opposed.list_pending(self.char1)[0].split()[1], "received:")
            with patch(
                "evennia_rp_contest.opposed.resolve_check", wraps=opposed.resolve_check
            ) as roll:
                record = opposed.answer(
                    self.char1,
                    invitation.pk,
                    "brains",
                    comment="careful counter",
                    roller=self.scripted(0),
                )
                self.assertEqual(roll.call_count, 1)
                self.assertTrue(roll.call_args.args[0].opposed)
                self.assertEqual(roll.call_args.args[0].kind, "test")
                self.assertEqual(roll.call_args.args[0].context["opposed_contest"], invitation.pk)
            invitation.refresh_from_db()
            self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
            self.assertEqual(record.record_type, CheckRecord.RecordType.OPPOSED)
            self.assertEqual(record.outcome_key, "draw")
            self.assertEqual(record.outcome_degree, 0)
            self.assertFalse(record.is_success)
            self.assertEqual(record.detail["outcome"]["key"], "good")
            self.assertEqual(record.detail["opposed_contest"]["verdict"], "draw")
            self.assertEqual(record.comment, "steady pull")
            self.assertEqual(record.opponent_comment, "careful counter")
            self.assertEqual(CheckRecord.objects.count(), 1)
            with self.assertRaisesRegex(ContestError, "no longer pending"):
                opposed.answer(self.char1, invitation.pk, "brains", roller=self.scripted(0))
            self.assertEqual(CheckRecord.objects.count(), 1)

    def test_opposed_room_recheck_reads_persisted_location_after_cached_move(self):
        from unittest.mock import patch

        from evennia.objects.models import ObjectDB

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        self.assertEqual(self.char1.db_location_id, self.room1.pk)
        ObjectDB.objects.filter(pk=self.char1.pk).update(db_location_id=self.room2.pk)
        self.assertEqual(self.char1.db_location_id, self.room1.pk)
        try:
            with (
                self.assertRaisesRegex(ContestError, "same room"),
                patch.object(opposed, "resolve_check") as resolver,
            ):
                opposed.answer(self.char1, invitation.pk, "brains")
            resolver.assert_not_called()
            self.assertFalse(CheckRecord.objects.filter(opposed_invitation=invitation).exists())
        finally:
            ObjectDB.objects.filter(pk=self.char1.pk).update(db_location_id=self.room1.pk)
            self.char1.refresh_from_db()

    def test_opposed_service_rejects_noncharacter_targets(self):
        with self.assertRaisesRegex(ContestError, "Choose a character"):
            opposed.issue(self.char2, self.obj1, "brawn")

    def test_opposed_private_actions_hide_other_sides_and_missing_ids(self):
        from unittest.mock import patch

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")

        probes = (
            (opposed.answer, self.char2, ("brains",)),
            (opposed.refuse, self.char2, ()),
            (opposed.cancel, self.char1, ()),
        )
        for action, actor, extra in probes:
            with self.subTest(action=action.__name__):
                with self.assertRaises(ContestError) as actual:
                    action(actor, invitation.pk, *extra)
                with self.assertRaises(ContestError) as missing:
                    action(actor, invitation.pk + 10000, *extra)
                self.assertEqual(str(actual.exception), str(missing.exception))
                self.assertEqual(str(actual.exception), opposed.PRIVATE_UNAVAILABLE)

        self.assertTrue(any("received" in line for line in opposed.list_pending(self.char1)))
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)

    def test_opposed_win_uses_signed_margin_even_when_kernel_grade_is_discordant(self):
        from copy import deepcopy
        from unittest.mock import patch

        spec = deepcopy(self.ruleset_spec)
        spec["resolver"]["params"]["bands"] = [
            {"outcome": "great", "min": 100},
            {"outcome": "good", "min": 50},
            {"outcome": "bad", "min": 0},
            {"outcome": "awful"},
        ]
        self.char2.attributes.add("contest_test_stats", {"brawn": "High"})
        self.char1.attributes.add("contest_test_stats", {"brawn": "Low"})
        with (
            override_settings(RP_RULES_RULESET=spec),
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
        ):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
            record = opposed.answer(self.char1, invitation.pk, "brawn", roller=self.scripted(0))
        self.assertGreater(float(record.detail["resolution"]["margin"]), 0)
        self.assertFalse(record.detail["outcome"]["success"])
        self.assertEqual(record.outcome_key, "win")
        self.assertEqual(record.outcome_degree, 1)
        self.assertTrue(record.is_success)
        self.assertEqual(record.detail["outcome"]["key"], "bad")

    def test_opposed_service_rejects_a_tag_whose_kind_is_not_configured(self):
        from unittest.mock import patch

        from evennia_rp_rules.vocabulary import get_vocabulary

        available = get_vocabulary().tags()
        first_kind = available[0].kind
        disallowed = next(tag for tag in available if tag.kind != first_kind)
        stat = next(iter(self.ruleset.stats))
        with (
            override_settings(RP_CONTEST_TAG_KIND=first_kind),
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            self.assertRaisesRegex(ContestError, "valid tag"),
        ):
            opposed.issue(self.char2, self.char1, stat, disallowed.key)

    def test_opposed_refusal_and_cancellation_do_not_roll_or_record(self):
        from unittest.mock import patch

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch("evennia_rp_contest.opposed._send_participant") as send_participant,
        ):
            refused = opposed.issue(self.char2, self.char1, "brawn")
            with self.captureOnCommitCallbacks(execute=True):
                opposed.refuse(self.char1, refused.pk)
            refused.refresh_from_db()
            self.assertEqual(refused.status, OpposedInvitation.Status.REFUSED)
            self.assertEqual(
                {call.args[0].subject_id for call in send_participant.call_args_list},
                {self.char1.pk, self.char2.pk},
            )
            send_participant.reset_mock()

            cancelled = opposed.issue(self.char2, self.char1, "brains")
            with self.captureOnCommitCallbacks(execute=True):
                opposed.cancel(self.char2, cancelled.pk)
            cancelled.refresh_from_db()
            self.assertEqual(cancelled.status, OpposedInvitation.Status.CANCELLED)
            self.assertEqual(
                [
                    (call.args[0].subject_id, call.args[1])
                    for call in send_participant.call_args_list
                ],
                [
                    (self.char2.pk, f"You cancelled contest #{cancelled.pk}."),
                    (self.char1.pk, f"Contest #{cancelled.pk} was cancelled."),
                ],
            )
        self.assertFalse(CheckRecord.objects.exists())

    def test_one_pending_invitation_per_direction_until_it_ends(self):
        from unittest.mock import patch

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            first = opposed.issue(self.char2, self.char1, "brawn")
            with self.assertRaisesRegex(ContestError, f"Contest #{first.pk} .* still pending"):
                opposed.issue(self.char2, self.char1, "brains")
            reverse = opposed.issue(self.char1, self.char2, "brawn")

            OpposedInvitation.objects.filter(pk=first.pk).update(
                created_at=timezone.now() - timedelta(hours=4)
            )
            second = opposed.issue(self.char2, self.char1, "brains")

        first.refresh_from_db()
        reverse.refresh_from_db()
        self.assertEqual(first.status, OpposedInvitation.Status.EXPIRED)
        self.assertEqual(reverse.status, OpposedInvitation.Status.PENDING)
        self.assertEqual(second.status, OpposedInvitation.Status.PENDING)
        self.assertEqual(OpposedInvitation.objects.count(), 3)

    def test_guests_cannot_start_shared_contests(self):
        from unittest.mock import patch

        from evennia_rp_contest.parsing import ContestError

        self.char2.tags.add("character", category="guest")
        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            self.assertRaisesRegex(ContestError, "practice tests, not shared contests"),
        ):
            opposed.issue(self.char2, self.char1, "brawn")

    def test_opposed_ttl_expires_old_pending_invites(self):
        from unittest.mock import patch

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        now = timezone.now()
        OpposedInvitation.objects.filter(pk=invitation.pk).update(
            created_at=now - timedelta(hours=4)
        )
        self.assertEqual(expiry.sweep_idle(now=now), 1)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.EXPIRED)

    @override_settings(RP_CONTEST_OPPOSED_TTL=None)
    def test_disabling_opposed_ttl_does_not_expire_pending_invites(self):
        from unittest.mock import patch

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        old_time = timezone.now() - timedelta(days=1)
        OpposedInvitation.objects.filter(pk=invitation.pk).update(created_at=old_time)
        self.assertEqual(expiry.sweep_idle(now=timezone.now()), 0)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)


def custom_scene_id(caller):
    return 4242
