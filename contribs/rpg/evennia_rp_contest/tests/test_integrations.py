# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Actual optional partner seams, also runnable in fresh absent-partner hosts."""

from pathlib import Path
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
        if getattr(settings, "RP_CONTEST_KERNEL_ONLY", False):
            from importlib.util import find_spec

            contrib_root = Path(__file__).resolve().parents[3]
            known_contribs = {
                path.parent.name.replace("-", "_")
                for path in contrib_root.glob("*/*/pyproject.toml")
            }
            registered_contribs = {
                config.label for config in apps.get_app_configs() if config.label in known_contribs
            }
            self.assertEqual(registered_contribs, set(ordered_labels))
            importable_contribs = {
                label for label in known_contribs if find_spec(label) is not None
            }
            self.assertEqual(importable_contribs, set(ordered_labels))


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

    def test_refusal_and_cancellation_do_not_require_counterpart_delivery(self):
        from unittest.mock import patch

        from evennia.accounts.models import AccountDB

        from evennia_links.characters import account_ids
        from evennia_rp_contest import opposed
        from evennia_social import ignore

        sender = AccountDB.objects.get(pk=account_ids(self.char2)[0])
        recipient = AccountDB.objects.get(pk=account_ids(self.char1)[0])
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            cancelled = opposed.issue(self.char2, self.char1, "brawn")
        ignore.set_entry(recipient, self.char2)
        with (
            patch("evennia_rp_contest.opposed._send_participant") as send_participant,
            self.captureOnCommitCallbacks(execute=True),
        ):
            opposed.cancel(self.char2, cancelled.pk)
        cancelled.refresh_from_db()
        self.assertEqual(cancelled.status, OpposedInvitation.Status.CANCELLED)
        self.assertEqual(send_participant.call_count, 1)
        self.assertEqual(send_participant.call_args.args[0].subject_id, self.char2.pk)
        ignore.remove_entry(recipient, self.char2)

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            refused = opposed.issue(self.char2, self.char1, "brains")
        ignore.set_entry(sender, self.char1)
        with (
            patch("evennia_rp_contest.opposed._send_participant") as send_participant,
            self.captureOnCommitCallbacks(execute=True),
        ):
            opposed.refuse(self.char1, refused.pk)
        refused.refresh_from_db()
        self.assertEqual(refused.status, OpposedInvitation.Status.REFUSED)
        self.assertEqual(send_participant.call_count, 1)
        self.assertEqual(send_participant.call_args.args[0].subject_id, self.char1.pk)
        ignore.remove_entry(sender, self.char1)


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

    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
    def test_sender_list_and_cancel_follow_the_effective_npc_subject(self):
        from unittest.mock import patch

        from evennia_npcs import services as npc_services
        from evennia_rp_contest.parsing import ContestError
        from evennia_rp_rules.ruleset import get_ruleset

        stat = next(iter(get_ruleset().stats.values()))
        blueprint = npc_services.create_blueprint(self.char1, "Contest List Pair", "template")
        challenger = npc_services.spawn(self.char1, blueprint)
        challenged = npc_services.spawn(self.char1, blueprint)
        npc_services.control(self.char1, challenger)

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char1, challenged.spawned_object, stat.key)
            npc_services.control(self.char1, challenged)
            lines = opposed.list_pending(self.char1)
            self.assertEqual(len(lines), 1)
            self.assertIn("received:", lines[0])
            self.assertNotIn("sent:", lines[0])
            with self.assertRaisesRegex(ContestError, "unavailable"):
                opposed.cancel(self.char1, invitation.pk)

            npc_services.control(self.char1, challenger)
            cancelled = opposed.cancel(self.char1, invitation.pk)

        self.assertEqual(cancelled.status, OpposedInvitation.Status.CANCELLED)

    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
    @skipUnless(HAS_SOCIAL, "social is absent")
    def test_refusal_notice_keeps_refuser_identity_across_delayed_control_switch(self):
        from unittest.mock import patch

        from evennia.accounts.models import AccountDB

        from evennia_links.characters import account_ids
        from evennia_npcs import services as npc_services
        from evennia_rp_rules.ruleset import get_ruleset
        from evennia_social import ignore

        stat = next(iter(get_ruleset().stats.values()))
        blueprint = npc_services.create_blueprint(self.char1, "Contest Refuser", "template")
        spawn = npc_services.spawn(self.char1, blueprint)
        npc_services.permit(self.char1, blueprint, self.char2)
        npc_services.control(self.char2, spawn)
        refuser_account = AccountDB.objects.get(pk=account_ids(self.char2)[0])

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char1, spawn.spawned_object, stat.key)
        ignore.set_entry(refuser_account, self.char1)
        try:
            with (
                patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
                self.captureOnCommitCallbacks(execute=False) as callbacks,
            ):
                opposed.refuse(self.char2, invitation.pk)
            self.assertEqual(len(callbacks), 2)

            # The NPC is now under an account that does not Ignore the sender.
            # The delayed notice must keep the original refuser's blocked identity.
            npc_services.release(self.char2)
            npc_services.control(self.char1, spawn)
            with patch("evennia_rp_contest.opposed._send_participant") as send_participant:
                callbacks[-1]()
                send_participant.assert_not_called()
        finally:
            ignore.remove_entry(refuser_account, self.char1)

    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
    def test_refusal_notice_attributes_the_current_npc_controller(self):
        from unittest.mock import patch

        from evennia_npcs import services as npc_services
        from evennia_rp_rules.ruleset import get_ruleset

        stat = next(iter(get_ruleset().stats.values()))
        blueprint = npc_services.create_blueprint(self.char1, "Contest Refuser", "template")
        spawn = npc_services.spawn(self.char1, blueprint)
        npc_services.permit(self.char1, blueprint, self.char2)
        npc_services.control(self.char2, spawn)
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char1, spawn.spawned_object, stat.key)
            self.assertIn(f"played by {self.char2.key}", invitation.challenged_name)
            npc_services.release(self.char2)
            npc_services.control(self.char1, spawn)
            with (
                patch("evennia_rp_contest.opposed._send_participant") as send_participant,
                self.captureOnCommitCallbacks(execute=True),
            ):
                opposed.refuse(self.char1, invitation.pk)
        messages = [
            (call.args[0].subject_id, call.args[1]) for call in send_participant.call_args_list
        ]
        self.assertIn(
            (
                self.char1.pk,
                f"Contest Refuser (NPC, played by {self.char1.key}) refused contest #{invitation.pk}.",
            ),
            messages,
        )

    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
    @skipUnless(HAS_SCENES, "scenes is absent")
    def test_opposed_resolution_snapshots_original_and_current_npc_attribution(self):
        from unittest.mock import patch

        from evennia_npcs import services as npc_services
        from evennia_npcs.models import NPCPermission
        from evennia_rp_contest import narration
        from evennia_rp_rules.ruleset import get_ruleset
        from evennia_scenes.models import LogEntry, Scene

        stat = next(iter(get_ruleset().stats.values()))
        rating = stat.scale.rungs[len(stat.scale.rungs) // 2].key
        actor_blueprint = npc_services.create_blueprint(
            self.char1, "Challenger Witness", "template", stat_block={stat.key: rating}
        )
        target_blueprint = npc_services.create_blueprint(
            self.char1, "Answering Witness", "template", stat_block={stat.key: rating}
        )
        actor_spawn = npc_services.spawn(self.char1, actor_blueprint)
        target_spawn = npc_services.spawn(self.char1, target_blueprint)
        npc_services.permit(self.char1, target_blueprint, self.char2)
        npc_services.control(self.char1, actor_spawn)
        npc_services.control(self.char2, target_spawn)
        scene = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char1)
        self.room1.active_scene_id = scene.pk
        for spawn in (actor_spawn, target_spawn):
            spawn.refresh_from_db()
        before = {spawn.pk: spawn.last_active_at for spawn in (actor_spawn, target_spawn)}
        previous_played = {
            (actor_blueprint.pk, self.char1.pk): NPCPermission.objects.get(
                blueprint=actor_blueprint, holder=self.char1
            ).last_played,
            (target_blueprint.pk, self.char2.pk): NPCPermission.objects.get(
                blueprint=target_blueprint, holder=self.char2
            ).last_played,
        }

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            invitation = opposed.issue(self.char1, target_spawn.spawned_object, stat.key)
        for spawn in (actor_spawn, target_spawn):
            spawn.refresh_from_db()
            self.assertEqual(spawn.last_active_at, before[spawn.pk])
        for (blueprint_id, holder_id), previous in previous_played.items():
            current = NPCPermission.objects.get(
                blueprint_id=blueprint_id, holder_id=holder_id
            ).last_played
            self.assertEqual(current, previous)
        npc_services.release(self.char2)
        npc_services.control(self.char1, target_spawn)
        for spawn in (actor_spawn, target_spawn):
            spawn.refresh_from_db()
        before_resolution = {
            spawn.pk: spawn.last_active_at for spawn in (actor_spawn, target_spawn)
        }
        previous_resolution_played = {
            blueprint_id: NPCPermission.objects.get(
                blueprint_id=blueprint_id, holder=self.char1
            ).last_played
            for blueprint_id in (actor_blueprint.pk, target_blueprint.pk)
        }
        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch.object(self.room1, "msg_contents") as public_message,
            self.captureOnCommitCallbacks(execute=True),
        ):
            record = opposed.answer(self.char1, invitation.pk, stat.key, roller=self.scripted(0))

        actor_name = f"Challenger Witness (NPC, played by {self.char1.key})"
        opponent_name = f"Answering Witness (NPC, played by {self.char1.key})"
        actor_subject_id = actor_spawn.spawned_object_id
        opponent_subject_id = target_spawn.spawned_object_id
        self.assertEqual(record.actor_name, actor_name)
        self.assertEqual(record.opponent_name, opponent_name)
        self.assertEqual(record.opponent_controller_id, self.char1.pk)
        self.assertEqual(record.opposed_invitation_id, invitation.pk)
        detail = record.detail["opposed_contest"]
        self.assertEqual(detail["actor"]["name"], actor_name)
        self.assertEqual(detail["actor"]["subject_id"], actor_subject_id)
        self.assertEqual(detail["actor"]["controller_id"], self.char1.pk)
        self.assertEqual(detail["opponent"]["name"], opponent_name)
        self.assertEqual(detail["opponent"]["subject_id"], opponent_subject_id)
        self.assertEqual(detail["opponent"]["controller_id"], self.char1.pk)
        self.assertEqual(record.scene_id, scene.pk)
        public_line = public_message.call_args.args[0][0].format_map(
            public_message.call_args.kwargs["mapping"]
        )
        self.assertIn(actor_name, public_line)
        self.assertIn(opponent_name, public_line)
        system_entry = LogEntry.objects.get(scene=scene, log_type="system")
        self.assertIn(actor_name, system_entry.content)
        self.assertIn(opponent_name, system_entry.content)
        self.assertEqual(narration.public_text(record), system_entry.content)

        for spawn in (actor_spawn, target_spawn):
            spawn.refresh_from_db()
            self.assertGreater(spawn.last_active_at, before_resolution[spawn.pk])
        for blueprint_id, previous in previous_resolution_played.items():
            current = NPCPermission.objects.get(
                blueprint_id=blueprint_id, holder=self.char1
            ).last_played
            self.assertIsNotNone(current)
            if previous is not None:
                self.assertGreater(current, previous)

        invitation.delete()
        actor_spawn.spawned_object.delete()
        target_spawn.spawned_object.delete()
        record.refresh_from_db()
        self.assertIsNone(record.opposed_invitation_id)
        self.assertIsNone(record.character_id)
        self.assertIsNone(record.opponent_id)
        self.assertEqual(record.actor_name, actor_name)
        self.assertEqual(record.opponent_name, opponent_name)
        self.assertEqual(record.detail["opposed_contest"]["actor"]["name"], actor_name)
        self.assertEqual(record.detail["opposed_contest"]["actor"]["subject_id"], actor_subject_id)
        self.assertEqual(
            record.detail["opposed_contest"]["opponent"]["subject_id"],
            opponent_subject_id,
        )
        rendered = narration.public_text(record)
        self.assertIn(actor_name, rendered)
        self.assertIn(opponent_name, rendered)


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

    def test_opposed_answer_associates_a_scene_started_after_the_invitation(self):
        from unittest.mock import patch

        from evennia_rp_contest import opposed
        from evennia_scenes.models import LogEntry, Scene

        self.room1.active_scene_id = None
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        self.assertIsNone(invitation.scene_id)

        scene = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char2)
        self.room1.active_scene_id = scene.pk
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            record = opposed.answer(self.char1, invitation.pk, "brains", roller=self.scripted(0))

        invitation.refresh_from_db()
        self.assertEqual(invitation.scene_id, scene.pk)
        self.assertEqual(record.scene_id, scene.pk)
        entry = LogEntry.objects.get(scene=scene, log_type="system")
        self.assertIn(record.actor_name, entry.content)
        self.assertIn(record.opponent_name, entry.content)

    def test_opposed_issue_retries_if_scene_association_changes_after_locks(self):
        from unittest.mock import patch

        from evennia_rp_contest import opposed
        from evennia_rp_contest.parsing import ContestError
        from evennia_scenes.models import Scene

        first = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char2)
        second = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char2)
        self.room1.active_scene_id = None
        original_lock = opposed._lock_scene_rows

        def activate_after_lock(scene_ids):
            original_lock(scene_ids)
            self.room1.active_scene_id = first.pk

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch("evennia_rp_contest.opposed._lock_scene_rows", side_effect=activate_after_lock),
            self.assertRaisesRegex(ContestError, "scene changed"),
        ):
            opposed.issue(self.char2, self.char1, "brawn")
        self.assertFalse(OpposedInvitation.objects.exists())

        self.room1.active_scene_id = first.pk

        def switch_after_lock(scene_ids):
            original_lock(scene_ids)
            if scene_ids:
                self.room1.active_scene_id = second.pk

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch("evennia_rp_contest.opposed._lock_scene_rows", side_effect=switch_after_lock),
            self.assertRaisesRegex(ContestError, "scene changed"),
        ):
            opposed.issue(self.char2, self.char1, "brawn")
        self.assertFalse(OpposedInvitation.objects.exists())

    def test_opposed_answer_retries_if_resolution_scene_changes_after_locks(self):
        from unittest.mock import Mock, patch

        from evennia_rp_contest import opposed
        from evennia_rp_contest.parsing import ContestError
        from evennia_scenes.models import Scene

        self.room1.active_scene_id = None
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        self.assertIsNone(invitation.scene_id)

        first = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char2)
        second = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char2)
        self.room1.active_scene_id = first.pk
        original_lock = opposed._lock_scene_rows
        roller = Mock()

        def switch_after_lock(scene_ids):
            original_lock(scene_ids)
            if scene_ids:
                self.room1.active_scene_id = second.pk

        with (
            patch("evennia_rp_contest.opposed._has_live_session", return_value=True),
            patch("evennia_rp_contest.opposed._lock_scene_rows", side_effect=switch_after_lock),
            self.assertRaisesRegex(ContestError, "changed"),
        ):
            opposed.answer(self.char1, invitation.pk, "brains", roller=roller)

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)
        self.assertFalse(CheckRecord.objects.exists())
        roller.assert_not_called()

    def test_persisted_scene_close_expires_current_invites_without_timestamp_cutoff(self):
        from datetime import timedelta
        from unittest.mock import patch

        from django.utils import timezone

        from evennia_rp_contest.models import OpposedInvitation

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        future_created = timezone.now() + timedelta(minutes=1)
        OpposedInvitation.objects.filter(pk=invitation.pk).update(created_at=future_created)
        self.scene.close(self.char2)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.EXPIRED)

    def test_scene_delete_expires_current_invites_before_detaching_them(self):
        from datetime import timedelta
        from unittest.mock import patch

        from django.utils import timezone

        from evennia_rp_contest.models import OpposedInvitation

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        scene_id = invitation.scene_id
        OpposedInvitation.objects.filter(pk=invitation.pk).update(
            created_at=timezone.now() + timedelta(minutes=1)
        )
        self.scene.delete()
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.EXPIRED)
        self.assertIsNone(invitation.scene_id)
        self.assertIsNotNone(scene_id)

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

            opposed.cancel(self.char2, after_end.pk)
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

    def test_opposed_expiry_ignores_sessions_that_only_list_a_subject_as_partner(self):
        from unittest.mock import patch

        from django.utils import timezone

        from evennia_rptracker.models import RPSession, RPSessionPartner

        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            invitation = opposed.issue(self.char2, self.char1, "brawn")
        third_party = RPSession.objects.create(
            character=self.obj1,
            room=self.room1,
            source_type=RPSession.Source.ROOM,
            status=RPSession.Status.COMPLETED,
            ended_at=timezone.now(),
        )
        for participant in (self.char1, self.char2):
            RPSessionPartner.objects.create(session=third_party, partner=participant)

        self.assertFalse(opposed._session_ended(invitation))
        record = opposed.answer(self.char1, invitation.pk, "brains", roller=self.scripted(0))
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
        self.assertEqual(record.opposed_invitation_id, invitation.pk)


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
