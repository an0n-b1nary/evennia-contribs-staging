# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Actual optional partner seams, also runnable in fresh absent-partner hosts."""

from unittest import skipUnless

from django.apps import apps
from django.conf import settings
from django.test import override_settings

from evennia_rp_contest import expiry, opposed, services
from evennia_rp_contest.models import CheckRecord, OpposedInvitation
from evennia_rp_contest.parsing import parse_challenge, parse_test

from .base import ContestTest

HAS_SCENES = apps.is_installed("evennia_scenes")
HAS_TRACKER = apps.is_installed("evennia_rptracker")
HAS_CHARGEN = apps.is_installed("evennia_rp_chargen")
HAS_NPCS = apps.is_installed("evennia_npcs")
HAS_SOCIAL = apps.is_installed("evennia_social")
PROFILE_PARTNERS = (
    "evennia_scenes",
    "evennia_rptracker",
    "evennia_rp_chargen",
    "evennia_npcs",
    "evennia_social",
)


class ProfileContractTests(ContestTest):
    def test_expected_optional_partners_match_registration_and_installation(self):
        from importlib.util import find_spec

        expected = getattr(settings, "RP_CONTEST_EXPECTED_PARTNERS", None)
        if expected is None:
            self.skipTest("runner profile expectations are not configured")
        self.assertEqual(set(expected), set(PROFILE_PARTNERS))
        for label in PROFILE_PARTNERS:
            is_expected = expected[label]
            with self.subTest(partner=label):
                self.assertEqual(apps.is_installed(label), is_expected)
                self.assertEqual(find_spec(label) is not None, is_expected)

        ordered_labels = ("evennia_links", "evennia_rp_rules", "evennia_rp_contest")
        positions = []
        for label in ordered_labels:
            config = apps.get_app_config(label)
            positions.append(
                next(
                    index
                    for index, app in enumerate(settings.INSTALLED_APPS)
                    if app == config.name or app.startswith(f"{config.name}.")
                )
            )
        self.assertEqual(positions, sorted(positions))


class PublicHookTests(ContestTest):
    def test_public_expiry_hooks_are_scoped(self):
        first = services.open_challenge(self.char2, parse_challenge("Mid=One"))
        other = services.open_challenge(self.char1, parse_challenge("Mid=Two"))
        self.assertEqual(expiry.close_for_setter(self.char2), 1)
        other.refresh_from_db()
        self.assertEqual(other.status, "open")
        other.scene_id = 99
        other.save(update_fields=["scene_id"])
        self.assertEqual(expiry.close_for_scene(99), 1)
        self.assertEqual(expiry.close_for_scene(99), 0)
        first.refresh_from_db()
        self.assertEqual(first.closed_reason, "session_end")

    def test_no_active_scene_means_no_scene_id(self):
        record = services.perform_test(
            self.char2, parse_test("brawn/fire"), roller=self.scripted(0)
        )
        self.assertIsNone(record.scene_id)


@skipUnless(HAS_SOCIAL, "social is absent")
class IgnoreTests(ContestTest):
    def test_ignore_crossings_block_issue_and_answer_without_rolling(self):
        from unittest.mock import Mock, patch

        from evennia.accounts.models import AccountDB

        from evennia_links.characters import account_ids
        from evennia_rp_contest.parsing import ContestError
        from evennia_social import ignore

        self.char1.permissions.clear()
        self.account.permissions.clear()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        issuer_account = AccountDB.objects.get(pk=account_ids(self.char2)[0])
        target_account = AccountDB.objects.get(pk=account_ids(self.char1)[0])
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            ignore.set_entry(issuer_account, self.char1)
            with self.assertRaisesRegex(ContestError, "cannot start"):
                opposed.issue(self.char2, self.char1, "brawn")
            ignore.remove_entry(issuer_account, self.char1)

            ignore.set_entry(target_account, self.char2)
            with self.assertRaisesRegex(ContestError, "cannot start"):
                opposed.issue(self.char2, self.char1, "brawn")
            ignore.remove_entry(target_account, self.char2)

            invitation = opposed.issue(self.char2, self.char1, "brawn")
            ignore.set_entry(target_account, self.char2)
            roller = Mock()
            with self.assertRaisesRegex(ContestError, "cannot answer"):
                opposed.answer(self.char1, invitation.pk, "brains", roller=roller)

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)
        self.assertFalse(roller.called)
        self.assertFalse(CheckRecord.objects.exists())


@skipUnless(HAS_NPCS, "npcs are absent")
class NPCContestTests(ContestTest):
    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
    def test_virtual_npc_participant_updates_activity_only_after_resolution(self):
        from unittest.mock import patch

        from evennia_npcs import services as npc_services
        from evennia_npcs.models import NPCPermission
        from evennia_rp_rules.ruleset import get_ruleset

        stat = next(iter(get_ruleset().stats.values()))
        rating = stat.scale.rungs[len(stat.scale.rungs) // 2].key
        blueprint = npc_services.create_blueprint(
            self.char1, "Contest Witness", "template", stat_block={stat.key: rating}
        )
        spawn = npc_services.spawn(self.char1, blueprint)
        npc_services.control(self.char1, spawn)
        spawn.refresh_from_db()
        previous_active = spawn.last_active_at
        previous_played = NPCPermission.objects.get(
            blueprint=blueprint, holder=self.char1
        ).last_played

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            refused = opposed.issue(self.char2, spawn.spawned_object, stat.key)
            opposed.refuse(self.char1, refused.pk)
            spawn.refresh_from_db()
            self.assertEqual(spawn.last_active_at, previous_active)
            self.assertEqual(
                NPCPermission.objects.get(blueprint=blueprint, holder=self.char1).last_played,
                previous_played,
            )

            invitation = opposed.issue(self.char2, spawn.spawned_object, stat.key)
            record = opposed.answer(self.char1, invitation.pk, stat.key, roller=self.scripted(0))

        spawn.refresh_from_db()
        permission = NPCPermission.objects.get(blueprint=blueprint, holder=self.char1)
        self.assertEqual(record.opponent_id, spawn.spawned_object_id)
        self.assertEqual(record.opponent_controller_id, self.char1.pk)
        self.assertGreater(spawn.last_active_at, previous_active)
        self.assertIsNotNone(permission.last_played)
        self.assertGreaterEqual(permission.last_played, previous_active)

    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
    def test_one_controller_can_switch_between_two_npc_subjects_to_answer(self):
        from unittest.mock import patch

        from evennia_npcs import services as npc_services
        from evennia_rp_rules.ruleset import get_ruleset

        stat = next(iter(get_ruleset().stats.values()))
        rating = stat.scale.rungs[len(stat.scale.rungs) // 2].key
        blueprint = npc_services.create_blueprint(
            self.char1, "Contest Pair", "template", stat_block={stat.key: rating}
        )
        challenger_spawn = npc_services.spawn(self.char1, blueprint)
        challenged_spawn = npc_services.spawn(self.char1, blueprint)
        npc_services.control(self.char1, challenger_spawn)

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char1, challenged_spawn.spawned_object, stat.key)
            npc_services.control(self.char1, challenged_spawn)
            record = opposed.answer(self.char1, invitation.pk, stat.key, roller=self.scripted(0))

        self.assertEqual(record.character_id, challenger_spawn.spawned_object_id)
        self.assertEqual(record.opponent_id, challenged_spawn.spawned_object_id)
        self.assertEqual(record.actor_controller_id, self.char1.pk)
        self.assertEqual(record.opponent_controller_id, self.char1.pk)
        self.assertNotEqual(record.character_id, record.opponent_id)


@skipUnless(HAS_SCENES, "scenes is absent")
class ScenesTests(ContestTest):
    def setUp(self):
        super().setUp()
        from evennia_scenes.models import Scene

        self.scene = Scene.objects.create(
            room=self.room1, room_name=self.room1.key, creator=self.char2
        )
        self.room1.active_scene_id = self.scene.pk

    def test_real_system_log_and_close_signal(self):
        from evennia_scenes.models import LogEntry
        from evennia_scenes.signals import scene_closed

        challenge = services.open_challenge(self.char2, parse_challenge("Mid=Prompt"))
        record = services.perform_test(
            self.char2, parse_test("#1=brains/fire"), roller=self.scripted(0)
        )
        self.assertEqual(record.scene_id, self.scene.pk)
        log = LogEntry.objects.get(scene=self.scene)
        self.assertEqual(log.log_type, "system")
        self.assertIn("Char2 tests Brains (Fire)", log.content)
        self.assertNotIn("Mid", log.content)
        self.assertNotIn("roll", log.content)
        services.void_attempt(self.char2, challenge, record.pk, reason="OOC agreement")
        self.assertEqual(LogEntry.objects.filter(scene=self.scene).count(), 2)
        scene_closed.send(sender=type(self.scene), scene=self.scene, closer=self.char2)
        challenge.refresh_from_db()
        self.assertEqual(challenge.closed_reason, "scene_closed")

    def test_hard_delete_detaches_without_losing_audit(self):
        challenge = services.open_challenge(self.char2, parse_challenge("Mid=Prompt"))
        record = services.perform_test(self.char2, parse_test("brawn"), roller=self.scripted(0))
        self.scene.delete()
        challenge.refresh_from_db()
        record.refresh_from_db()
        self.assertIsNone(challenge.scene_id)
        self.assertIsNone(record.scene_id)
        self.assertEqual(challenge.status, "closed")
        self.assertTrue(record.detail)

    def test_closed_or_stale_scene_id_is_ignored(self):
        self.scene.status = "closed"
        self.scene.save()
        self.assertIsNone(services.scene_id_for(self.char2))
        self.room1.active_scene_id = 9999999
        self.assertIsNone(services.scene_id_for(self.char2))

    def test_scene_close_resume_and_replayed_signal_only_expire_old_invites(self):
        from unittest.mock import patch

        from evennia_scenes.signals import scene_closed

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            old = opposed.issue(self.char2, self.char1, "brawn")
            self.scene.close(self.char1)
            self.scene.resume()
            old.refresh_from_db()
            self.assertEqual(old.status, OpposedInvitation.Status.EXPIRED)

            fresh = opposed.issue(self.char2, self.char1, "brains")
            scene_closed.send(sender=type(self.scene), scene=self.scene, closer=self.char2)
            fresh.refresh_from_db()
            self.assertEqual(fresh.status, OpposedInvitation.Status.PENDING)

    def test_scene_archive_and_delete_expire_and_detach_invite_attribution(self):
        from unittest.mock import patch

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            archived = opposed.issue(self.char2, self.char1, "brawn")
            self.scene.archive(self.char1)
            archived.refresh_from_db()
            self.assertEqual(archived.status, OpposedInvitation.Status.EXPIRED)
            self.scene.unarchive()

            deleted = opposed.issue(self.char2, self.char1, "brains")
            scene_id = deleted.scene_id
            self.scene.delete()
            deleted.refresh_from_db()
            self.assertEqual(deleted.status, OpposedInvitation.Status.EXPIRED)
            self.assertIsNone(deleted.scene_id)
            self.assertIsNotNone(scene_id)


@skipUnless(HAS_TRACKER, "rptracker is absent")
class TrackerTests(ContestTest):
    def test_actual_session_signal_closes_setters_challenges(self):
        from evennia_rptracker.models import RPSession
        from evennia_rptracker.signals import rp_session_ended

        challenge = services.open_challenge(self.char2, parse_challenge("Mid=Prompt"))
        other = services.open_challenge(self.char1, parse_challenge("Mid=Other"))
        session = RPSession.objects.create(character=self.char2, room=self.room1)
        rp_session_ended.send(sender=RPSession, session=session)
        challenge.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(challenge.closed_reason, "session_end")
        self.assertEqual(other.status, "open")

    def test_opposed_expiry_uses_room_session_end_time_and_ignores_channels(self):
        from unittest.mock import patch

        from django.utils import timezone

        from evennia_rptracker.models import RPSession
        from evennia_rptracker.signals import rp_session_ended

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            before_end = opposed.issue(self.char2, self.char1, "brawn")
            room_session = RPSession.objects.create(
                character=self.char2,
                room=self.room1,
                source_type=RPSession.Source.ROOM,
                status=RPSession.Status.COMPLETED,
                ended_at=timezone.now(),
            )
            after_end = opposed.issue(self.char2, self.char1, "brains")
            rp_session_ended.send(sender=RPSession, session=room_session)

            before_end.refresh_from_db()
            after_end.refresh_from_db()
            self.assertEqual(before_end.status, OpposedInvitation.Status.EXPIRED)
            self.assertEqual(after_end.status, OpposedInvitation.Status.PENDING)

            channel_invite = opposed.issue(self.char2, self.char1, "brawn")
            channel_session = RPSession.objects.create(
                character=self.char2,
                source_type=RPSession.Source.CHANNEL,
                status=RPSession.Status.COMPLETED,
                ended_at=timezone.now(),
            )
            rp_session_ended.send(sender=RPSession, session=channel_session)
            channel_invite.refresh_from_db()
            self.assertEqual(channel_invite.status, OpposedInvitation.Status.PENDING)


@skipUnless(HAS_CHARGEN, "chargen is absent")
class ChargenTests(ContestTest):
    def _finalize(self, character):
        from evennia_rp_chargen.models import CharacterBuild
        from evennia_rp_chargen.services import finalize
        from evennia_rp_chargen.stats import StatHandler

        CharacterBuild.objects.create(character=character)
        stats = StatHandler(character)
        for key in self.ruleset.stats:
            stats.set(key, self.ruleset.parse_rating("Mid"))
        with override_settings(
            RP_CHARGEN_ALLOCATION={
                "path": "evennia_rp_chargen.allocation.PointBuyAllocation",
                "params": {"costs": {"low": 0, "mid": 1, "high": 3}, "budget": 4},
            }
        ):
            finalize(character)

    @override_settings(RP_RULES_SUBJECT_ADAPTER="evennia_rp_chargen.subject.subject_adapter")
    def test_equipped_element_bonus_and_test_lock(self):
        from evennia_rp_chargen import abilities, locks
        from evennia_rp_chargen.models import AbilityDefinition, CharacterBuild, TagDefinition
        from evennia_rp_chargen.services import finalize
        from evennia_rp_chargen.stats import StatHandler

        CharacterBuild.objects.create(character=self.char2)
        stats = StatHandler(self.char2)
        for key in self.ruleset.stats:
            stats.set(key, self.ruleset.parse_rating("Mid"))
        with override_settings(
            RP_CHARGEN_ALLOCATION={
                "path": "evennia_rp_chargen.allocation.PointBuyAllocation",
                "params": {"costs": {"low": 0, "mid": 1, "high": 3}, "budget": 4},
            }
        ):
            finalize(self.char2)
        TagDefinition.objects.create(key="fire", name="Fire", kind="element")
        ability = AbilityDefinition.objects.create(
            key="focus",
            name="Focus",
            acquisition="staff",
            budget_cost=0,
            effects=[{"kind": "tag_bonus", "tags": ["fire"], "score": 5}],
        )
        owned = abilities.grant(self.char2, ability.key, by=self.char1)
        owned.equipped = True
        owned.save(update_fields=["equipped"])
        record = services.perform_test(
            self.char2, parse_test("brains/fire"), roller=self.scripted(0)
        )
        self.assertEqual(record.outcome_key, "great")
        self.assertTrue(locks.state(self.char2).locked)

    def test_opposed_resolution_locks_both_finalized_sheets(self):
        from unittest.mock import patch

        from evennia_rp_chargen import locks

        self._finalize(self.char1)
        self._finalize(self.char2)
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
            opposed.answer(self.char1, invitation.pk, "brains", roller=self.scripted(0))
        self.assertTrue(locks.is_locked(self.char1))
        self.assertTrue(locks.is_locked(self.char2))

    def test_failed_opposed_record_hook_rolls_back_both_lock_caches_and_callbacks(self):
        from unittest.mock import patch

        from evennia_rp_chargen import locks
        from evennia_rp_contest import opposed, signals
        from evennia_rp_contest.models import CheckRecord, OpposedInvitation

        self._finalize(self.char1)
        self._finalize(self.char2)
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")

        def fail(sender, **kwargs):
            raise RuntimeError("record listener failed")

        signals.check_recorded.connect(fail)
        try:
            with (
                self.captureOnCommitCallbacks(execute=True) as callbacks,
                self.assertRaisesRegex(RuntimeError, "record listener failed"),
            ):
                opposed.answer(self.char1, invitation.pk, "brains", roller=self.scripted(0))
            self.assertFalse(callbacks)
        finally:
            signals.check_recorded.disconnect(fail)
        self.assertFalse(locks.is_locked(self.char1))
        self.assertFalse(locks.is_locked(self.char2))
        self.assertFalse(CheckRecord.objects.exists())
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)
        opposed.answer(self.char1, invitation.pk, "brains", roller=self.scripted(0))
        self.assertTrue(locks.is_locked(self.char1))
        self.assertTrue(locks.is_locked(self.char2))
