"""Real NPC seams under the reference game's installed partner registry."""

from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.core.management import call_command
from django.test import override_settings
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from typeclasses.characters import Character
from typeclasses.npcs import NPC
from typeclasses.rooms import Room

from evennia_npcs import services as svc
from evennia_npcs.models import NPCSceneAppearance, PlotNPCLink


@override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
class NPCSeams(EvenniaTest):
    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.blueprint = svc.create_blueprint(
            self.char1, "Visiting NPC", "template", stat_block={"presence": "B"}
        )
        self.spawn = svc.spawn(self.char1, self.blueprint)
        self.npc = self.spawn.spawned_object
        svc.control(self.char1, self.spawn)

    def test_host_mro_and_npc_has_real_rules_subject(self):
        from evennia_rp_rules.subjects import get_subject

        self.assertIsInstance(self.npc, NPC)
        self.assertEqual(get_subject(self.npc).get_rating("presence").display(), "B")

    def test_host_npc_login_skips_economy_and_xp_hooks(self):
        with patch.object(Character, "at_post_puppet") as pc_login:
            self.npc.at_post_puppet()
        pc_login.assert_not_called()

    @skipUnless(apps.is_installed("evennia_rp_contest"), "contest absent")
    def test_stale_virtual_npc_control_does_not_fall_back_to_pc(self):
        from evennia.objects.models import ObjectDB

        from evennia_rp_contest import opposed
        from evennia_rp_contest.parsing import ContestError

        ObjectDB.objects.filter(pk=self.npc.pk).update(db_location_id=self.room2.pk)
        self.assertEqual(self.npc.db_location_id, self.room1.pk)
        with self.assertRaisesRegex(ContestError, "portrayal ended"):
            opposed.issue(self.char1, self.char2, "presence")

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_issuer_receives_and_resolves_contest_until_control_changes(self):
        import evennia
        from evennia.server.serversession import ServerSession

        from evennia_rp_chargen import services as chargen
        from evennia_rp_contest.commands import CmdContest
        from evennia_rp_contest.models import CheckRecord, OpposedInvitation
        from evennia_rp_contest.opposed import list_pending
        from evennia_rp_rules.ruleset import get_ruleset

        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.char2.locks.add(f"puppet:pid({self.account2.pk});view:all()")
        second = ServerSession()
        second.init_session("telnet", ("localhost", "opposed-full-issuer"), evennia.SESSION_HANDLER)
        second.sessid = 2
        evennia.SESSION_HANDLER[second.sessid] = second

        try:
            evennia.SESSION_HANDLER.login(second, self.account2, testmode=True)
            self.account2.puppet_object(second, self.char2)
            self.account.puppet_object(self.session, self.char1)
            for stat in get_ruleset().stats:
                chargen.set_stat(self.char2, stat, "B")
            chargen.finalize(self.char2)
            npc = svc.full_puppet(self.char1, self.spawn, self.session)

            def run_contest(caller, session, args, switches=()):
                command = CmdContest()
                command.caller = caller
                command.session = session
                command.account = session.get_account()
                command.args = args
                command.switches = list(switches)
                command.execute()

            def messages(session_mock):
                return [
                    str(call.args[0][0] if isinstance(call.args[0], tuple) else call.args[0])
                    for call in session_mock.call_args_list
                ]

            with (
                patch.object(self.session, "msg") as issuer_messages,
                patch.object(second, "msg") as recipient_messages,
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    run_contest(npc, self.session, f"{self.char2.key}=presence")
                invitation = OpposedInvitation.objects.get(status="pending")
                self.assertIs(self.session.puppet, npc)
                self.assertTrue(any("invites you" in line for line in messages(recipient_messages)))

                with self.captureOnCommitCallbacks(execute=True):
                    run_contest(
                        self.char2,
                        second,
                        f"#{invitation.pk}=presence",
                        switches=("answer",),
                    )

            invitation.refresh_from_db()
            record = CheckRecord.objects.get(opposed_invitation=invitation)
            self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
            self.assertIs(self.session.puppet, npc)
            self.assertEqual(record.actor_controller_account_id, self.account.pk)
            self.assertEqual(record.opponent_controller_account_id, self.account2.pk)
            self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)
            self.assertTrue(
                any("Your opposed contest as" in line for line in messages(issuer_messages))
            )
            self.assertTrue(
                any("Your opposed contest as" in line for line in messages(recipient_messages))
            )

            # The first controller's consent does not transfer when another
            # eligible account takes virtual control of the same NPC.
            with self.captureOnCommitCallbacks(execute=True):
                run_contest(npc, self.session, f"{self.char2.key}=presence")
            pending = OpposedInvitation.objects.get(status="pending")
            with self.captureOnCommitCallbacks(execute=True):
                svc.return_from_full(npc, self.session)
            svc.control(self.char2, self.spawn)
            self.assertEqual(list_pending(self.char2, session=second), [])
            command = CmdContest()
            command.caller = self.char2
            command.session = second
            command.account = second.get_account()
            command.args = f"#{pending.pk}"
            command.switches = ["cancel"]
            with patch.object(self.char2, "msg") as denied:
                command.func()
            pending.refresh_from_db()
            self.assertEqual(pending.status, OpposedInvitation.Status.PENDING)
            self.assertTrue(denied.called)
        finally:
            try:
                puppet = self.session.puppet
                if puppet and puppet == locals().get("npc") and getattr(puppet, "account", None):
                    with self.captureOnCommitCallbacks(execute=True):
                        svc.return_from_full(puppet, self.session)
            finally:
                if second.puppet:
                    self.account2.unpuppet_object(second)
                evennia.SESSION_HANDLER.pop(second.sessid, None)

    @skipUnless(apps.is_installed("evennia_rp_contest"), "contest absent")
    def test_shared_roster_pc_uses_actual_live_account_and_mismatched_virtual_session_is_denied(
        self,
    ):
        import evennia
        from evennia.server.serversession import ServerSession

        from evennia_rp_contest import opposed
        from evennia_rp_contest.parsing import ContestError

        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.char2.locks.add(f"puppet:pid({self.account2.pk});view:all()")
        self.account.puppet_object(self.session, self.char1)
        second = ServerSession()
        second.init_session(
            "telnet", ("localhost", "opposed-shared-roster"), evennia.SESSION_HANDLER
        )
        second.sessid = 3
        evennia.SESSION_HANDLER[second.sessid] = second
        try:
            evennia.SESSION_HANDLER.login(second, self.account2, testmode=True)
            self.account2.puppet_object(second, self.char2)
            with (
                patch.object(self.session, "msg") as target_messages,
                self.captureOnCommitCallbacks(execute=True),
            ):
                invitation = opposed.issue(self.char2, self.char1, "presence", session=second)
            self.assertTrue(target_messages.called)
            self.assertEqual(invitation.challenger_controller_account_id, self.account2.pk)
            self.assertEqual(
                opposed._participant_for_subject(self.char1).account_id, self.account.pk
            )

            with (
                patch.object(self.session, "msg") as npc_messages,
                self.captureOnCommitCallbacks(execute=True),
            ):
                npc_invitation = opposed.issue(self.char2, self.npc, "presence", session=second)
            self.assertEqual(npc_invitation.challenged_id, self.npc.pk)
            self.assertEqual(opposed._participant_for_subject(self.npc).account_id, self.account.pk)
            self.assertTrue(
                any("invites you" in str(call.args) for call in npc_messages.call_args_list)
            )

            released = svc.spawn(self.char1, self.blueprint).spawned_object
            with (
                patch.object(self.session, "msg") as released_messages,
                self.captureOnCommitCallbacks(execute=True),
            ):
                released_invitation = opposed.issue(
                    self.char1, released, "presence", session=self.session
                )
            self.assertEqual(released_invitation.challenger_id, self.npc.pk)
            self.assertEqual(released_invitation.challenged_id, released.pk)
            self.assertTrue(
                any("invites you" in str(call.args) for call in released_messages.call_args_list)
            )

            # This account also lists the virtual NPC's controller PC, but its
            # supplied session is actually puppeting the other roster entry.
            with self.assertRaisesRegex(ContestError, "currently controlled"):
                opposed.issue(self.char1, self.char2, "presence", session=second)
        finally:
            if second.puppet:
                self.account2.unpuppet_object(second)
            evennia.SESSION_HANDLER.pop(second.sessid, None)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    @skipUnless(
        apps.is_installed("evennia_rp_contest")
        and apps.is_installed("evennia_rp_chargen")
        and apps.is_installed("evennia_scenes"),
        "contest, chargen or scenes absent",
    )
    def test_full_puppet_private_route_rechecks_permissions_and_suppresses_lock_fallback(self):
        from evennia_rp_chargen import locks
        from evennia_rp_contest import opposed

        self.account.characters.add(self.char1)
        self.account.puppet_object(self.session, self.char1)
        npc = svc.full_puppet(self.char1, self.spawn, self.session)
        self.assertTrue(opposed._has_live_session(self.char1, account_id=self.account.pk))

        with (
            patch.object(self.session, "msg") as session_message,
            patch.object(self.char1, "msg") as character_message,
        ):
            with patch.object(svc, "can_play", return_value=False):
                self.assertFalse(opposed._has_live_session(self.char1, account_id=self.account.pk))
                self.assertFalse(
                    opposed._send_to_account(
                        self.account.pk,
                        "private test",
                        expected_controller=self.char1,
                        expected_subject=self.char1,
                    )
                )
            with patch(
                "evennia_npcs.integrations.require_scene_access",
                side_effect=svc.NPCError("scene access revoked"),
            ):
                self.assertFalse(opposed._has_live_session(self.char1, account_id=self.account.pk))
                self.assertFalse(
                    opposed._send_to_account(
                        self.account.pk,
                        "private test",
                        expected_controller=self.char1,
                        expected_subject=self.char1,
                    )
                )
                locks._notify_locked(self.char1, account_id=self.account.pk)
            session_message.assert_not_called()
            character_message.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            svc.return_from_full(npc, self.session)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    @skipUnless(
        apps.is_installed("evennia_rp_contest") and apps.is_installed("evennia_rp_chargen"),
        "contest or chargen absent",
    )
    def test_opposed_chargen_feedback_reaches_dormant_pc_full_puppet_session(self):
        import evennia
        from evennia.server.serversession import ServerSession

        from evennia_rp_chargen import services as chargen
        from evennia_rp_contest import opposed
        from evennia_rp_rules.dice import ScriptedRoller
        from evennia_rp_rules.ruleset import get_ruleset

        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.account.puppet_object(self.session, self.char1)
        self.char2.locks.add(f"puppet:pid({self.account2.pk});view:all()")
        second = ServerSession()
        second.init_session(
            "telnet", ("localhost", "opposed-lock-feedback"), evennia.SESSION_HANDLER
        )
        second.sessid = 2
        evennia.SESSION_HANDLER[second.sessid] = second
        npc = None

        try:
            evennia.SESSION_HANDLER.login(second, self.account2, testmode=True)
            self.account2.puppet_object(second, self.char2)
            svc.release(self.char1)
            for character in (self.char1, self.char2):
                for stat in get_ruleset().stats:
                    chargen.set_stat(character, stat, "B")
                chargen.finalize(character)
            with self.captureOnCommitCallbacks(execute=True):
                invitation = opposed.issue(self.char1, self.char2, "presence", session=self.session)

            npc = svc.full_puppet(self.char1, self.spawn, self.session)
            with (
                patch.object(self.session, "msg") as account_messages,
                self.captureOnCommitCallbacks(execute=True),
            ):
                opposed.answer(
                    self.char2,
                    invitation.pk,
                    "presence",
                    session=second,
                    roller=ScriptedRoller([0]),
                )

            self.assertTrue(
                any(
                    "now locked for the scene" in str(call.args[0])
                    for call in account_messages.call_args_list
                )
            )
        finally:
            if npc and self.session.puppet == npc and getattr(npc, "account", None):
                with self.captureOnCommitCallbacks(execute=True):
                    svc.return_from_full(npc, self.session)
            if second.puppet:
                self.account2.unpuppet_object(second)
            evennia.SESSION_HANDLER.pop(second.sessid, None)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    @skipUnless(apps.is_installed("evennia_rp_contest"), "contest absent")
    def test_full_puppet_opposed_contest_uses_live_controller_and_keeps_private_feedback(self):
        from django.utils import timezone

        from evennia_rp_chargen import services as chargen
        from evennia_rp_contest import opposed
        from evennia_rp_contest.models import CheckRecord, OpposedInvitation
        from evennia_rp_rules.ruleset import get_ruleset
        from evennia_rp_rules.subjects import get_subject

        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.account.puppet_object(self.session, self.char1)
        npc = svc.full_puppet(self.char1, self.spawn, self.session)
        for stat in get_ruleset().stats:
            chargen.set_stat(self.char2, stat, "B")
        chargen.finalize(self.char2)

        with (
            patch.object(self.session, "msg") as private,
            patch.object(self.room1, "msg_contents") as room_message,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                invitation = opposed.issue(self.char2, npc, "presence")
                self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)
            # A controller's own room RP session does not stand in for the
            # NPC subject's session and must not expire the NPC invitation.
            from evennia_rptracker.models import RPSession

            RPSession.objects.create(
                character=self.char1,
                room=self.room1,
                source_type=RPSession.Source.ROOM,
                status=RPSession.Status.COMPLETED,
                ended_at=timezone.now(),
            )
            with self.captureOnCommitCallbacks(execute=True):
                record = opposed.answer(npc, invitation.pk, "presence", session=self.session)

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
        self.assertEqual(record.character_id, self.char2.pk)
        self.assertEqual(record.opponent_id, npc.pk)
        self.assertEqual(record.opponent_controller_id, self.char1.pk)
        self.assertEqual(record.opponent_controller_account_id, self.account.pk)
        self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)
        self.assertEqual(get_subject(self.char2).get_rating("presence").display(), "B")
        self.assertEqual(room_message.call_count, 1)
        public = room_message.call_args.args[0]
        public_line = public[0].format_map(room_message.call_args.kwargs["mapping"])
        self.assertIn(self.char2.key, public_line)
        self.assertIn(npc.key, public_line)
        self.assertNotIn(" vs ", public_line)
        private_lines = [
            call.args[0][0] if isinstance(call.args[0], tuple) else str(call.args[0])
            for call in private.call_args_list
        ]
        self.assertTrue(any("invites you" in line for line in private_lines), private_lines)
        self.assertTrue(any("Your opposed contest as" in line for line in private_lines))
        with self.captureOnCommitCallbacks(execute=True):
            svc.return_from_full(npc, self.session)
        self.assertEqual(self.session.puppet, self.char1)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    @skipUnless(
        apps.is_installed("evennia_rp_contest") and apps.is_installed("evennia_social"),
        "contest or social is absent",
    )
    def test_full_puppet_switch_keeps_original_account_ignore_boundary(self):
        import evennia
        from evennia.server.serversession import ServerSession

        from evennia_rp_chargen import services as chargen
        from evennia_rp_contest import opposed
        from evennia_rp_contest.models import CheckRecord, OpposedInvitation
        from evennia_rp_contest.parsing import ContestError
        from evennia_rp_rules.ruleset import get_ruleset
        from evennia_social import ignore

        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.char2.locks.add(f"puppet:pid({self.account2.pk});view:all()")
        second = ServerSession()
        second.init_session("telnet", ("localhost", "opposed-ignore"), evennia.SESSION_HANDLER)
        second.sessid = 2
        evennia.SESSION_HANDLER[second.sessid] = second

        try:
            evennia.SESSION_HANDLER.login(second, self.account2, testmode=True)
            self.account2.puppet_object(second, self.char2)
            self.assertEqual(second.get_account(), self.account2)
            self.assertIs(second.puppet, self.char2)
            self.assertIn(second, self.account2.sessions.all())
            self.assertEqual(opposed._account_id(self.char2), self.account2.pk)
            self.assertTrue(opposed._has_live_session(self.char2))

            self.account.puppet_object(self.session, self.char1)
            for stat in get_ruleset().stats:
                chargen.set_stat(self.char2, stat, "B")
            chargen.finalize(self.char2)
            npc = svc.full_puppet(self.char1, self.spawn, self.session)
            invitation = opposed.issue(npc, self.char2, "presence", session=self.session)

            # The issuing NPC is released, and the original controller uses a
            # different NPC. Its consent and Ignore checks still belong to the
            # account verified by the full-puppet session at invitation time.
            with self.captureOnCommitCallbacks(execute=True):
                svc.return_from_full(npc, self.session)
            other_blueprint = svc.create_blueprint(
                self.char1, "Second contest NPC", "template", stat_block={"presence": "B"}
            )
            other = svc.full_puppet(
                self.char1, svc.spawn(self.char1, other_blueprint), self.session
            )
            # The default sandbox fixture gives its first account staff rights;
            # remove that fixture privilege so social's staff bypass does not
            # mask the real account-level Ignore boundary under test.
            self.account.permissions.clear()
            self.char1.permissions.clear()

            ignore.set_entry(self.account, self.char2)
            with self.assertRaisesRegex(ContestError, "cannot answer"):
                opposed.answer(self.char2, invitation.pk, "presence", session=second)
            ignore.remove_entry(self.account, self.char2)

            ignore.set_entry(self.account2, self.char1)
            with self.assertRaisesRegex(ContestError, "cannot answer"):
                opposed.answer(self.char2, invitation.pk, "presence", session=second)
            ignore.remove_entry(self.account2, self.char1)

            record = opposed.answer(self.char2, invitation.pk, "presence", session=second)
            invitation.refresh_from_db()
            self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
            self.assertEqual(record.character_id, npc.pk)
            self.assertEqual(record.actor_controller_account_id, self.account.pk)
            self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)
            self.assertEqual(self.session.puppet, other)
        finally:
            try:
                puppet = self.session.puppet
                if (
                    puppet
                    and getattr(puppet, "tags", None)
                    and puppet.tags.has("npc", category="npc_system")
                    and getattr(puppet, "account", None)
                ):
                    with self.captureOnCommitCallbacks(execute=True):
                        svc.return_from_full(puppet, self.session)
            finally:
                if second.puppet:
                    self.account2.unpuppet_object(second)
                evennia.SESSION_HANDLER.pop(second.sessid, None)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    @skipUnless(
        apps.is_installed("evennia_rp_contest") and apps.is_installed("evennia_rptracker"),
        "contest or tracker absent",
    )
    def test_full_puppet_contest_expires_on_a_real_participant_session_end(self):
        from django.utils import timezone

        from evennia_rp_contest import opposed
        from evennia_rp_contest.models import OpposedInvitation
        from evennia_rptracker.models import RPSession
        from evennia_rptracker.signals import rp_session_ended

        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.account.puppet_object(self.session, self.char1)
        npc = svc.full_puppet(self.char1, self.spawn, self.session)
        invitation = opposed.issue(self.char2, npc, "presence")
        session = RPSession.objects.create(
            character=self.char2,
            room=self.room1,
            source_type=RPSession.Source.ROOM,
            status=RPSession.Status.COMPLETED,
            ended_at=timezone.now(),
        )
        rp_session_ended.send(sender=RPSession, session=session)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.EXPIRED)

    @skipUnless(apps.is_installed("evennia_rptracker"), "tracker absent")
    def test_real_tracker_excludes_npc_as_owner_and_partner(self):
        import time

        from evennia_rptracker import tracker

        tracker._active_sessions.clear()
        self.npc.last_pose_time = time.time()
        tracker.record_rp_activity(self.npc, self.room1)
        self.assertIsNone(tracker.get_session_state(self.npc.pk))
        self.assertNotIn(
            self.npc.pk, tracker._get_active_partner_ids(self.char1, self.room1, time.time())
        )

    @skipUnless(apps.is_installed("evennia_scenes"), "scenes absent")
    def test_scene_history_survives_despawn_and_honors_current_privacy(self):
        from evennia_scenes.models import LogEntry, Scene, SceneParticipant

        scene = Scene.objects.create(
            title="A private cameo", creator=self.char1, room=self.room1, privacy="public"
        )
        self.room1.active_scene_id = scene.pk
        svc.portray(self.char1, "bows")
        self.assertEqual(LogEntry.objects.filter(scene=scene).count(), 1)
        self.assertIn(f"played by {self.char1.key}", LogEntry.objects.get(scene=scene).content)
        self.assertTrue(
            NPCSceneAppearance.objects.filter(spawn=self.spawn, scene_id=scene.pk).exists()
        )
        svc.despawn(self.char1, self.spawn)
        self.assertIn(scene.title, "\n".join(svc.history(self.char2, self.blueprint)))
        scene.privacy = "view_private"
        scene.save(update_fields=["privacy"])
        with patch.object(svc, "is_staff", return_value=False):
            self.assertNotIn(scene.title, "\n".join(svc.history(self.char2, self.blueprint)))
            SceneParticipant.objects.create(
                scene=scene, character=self.char2, character_name=self.char2.key, is_invited=True
            )
            self.assertIn(scene.title, "\n".join(svc.history(self.char2, self.blueprint)))
        scene.delete()
        self.assertFalse(NPCSceneAppearance.objects.filter(spawn=self.spawn).exists())

    @skipUnless(apps.is_installed("evennia_scenes"), "scenes absent")
    def test_npc_cannot_bypass_scene_invitation(self):
        from evennia_scenes.models import Scene, SceneParticipant

        scene = Scene.objects.create(
            title="Invite-only", creator=self.char2, room=self.room1, privacy="pose_private"
        )
        self.room1.active_scene_id = scene.pk
        with patch.object(svc, "is_staff", return_value=False):
            with self.assertRaisesMessage(svc.NPCError, "invite your character"):
                svc.portray(self.char1, "interrupts")
            SceneParticipant.objects.create(scene=scene, character=self.char1, is_invited=True)
            svc.portray(self.char1, "bows")

    def test_invited_controllers_npc_pose_is_seated(self):
        from evennia_scenes.models import Scene, SceneParticipant

        scene = Scene.objects.create(
            title="Invite-only", creator=self.char2, room=self.room1, privacy="pose_private"
        )
        self.room1.active_scene_id = scene.pk
        SceneParticipant.objects.create(scene=scene, character=self.char1, is_invited=True)
        with (
            patch.object(svc, "is_staff", return_value=False),
            patch("evennia_scenes.capture._tell_unseated") as tell_unseated,
        ):
            svc.portray(self.char1, "bows")
        row = SceneParticipant.objects.get(scene=scene, character=self.npc)
        self.assertEqual((row.role, row.pose_count), ("participant", 1))
        scene.refresh_from_db()
        self.assertEqual(scene.status, "active")
        # No invite-only warning to the NPC's controller, no notice to the creator.
        tell_unseated.assert_not_called()

    @skipUnless(apps.is_installed("evennia_plots"), "plots absent")
    def test_plot_npc_is_creative_content_without_duplicate_bonus(self):
        from evennia_plots.models import PlotBoardLink, PlotThread

        thread = PlotThread.objects.create(
            plot_number=101,
            name="A visitor arrives",
            creator=self.char1,
            status="active",
            privacy="public",
        )
        svc.link_plot(self.char1, self.blueprint, thread.plot_number)
        self.assertEqual(thread._compute_bonus_xp(), 1)
        PlotBoardLink.objects.create(thread=thread, post_id=999, is_ic_post=True)
        self.assertEqual(thread._compute_bonus_xp(), 1)
        thread.delete()
        self.assertFalse(PlotNPCLink.objects.filter(blueprint=self.blueprint).exists())

    @skipUnless(apps.is_installed("evennia_plots"), "plots absent")
    def test_private_plot_and_npc_permissions_both_checked(self):
        from evennia_plots.models import PlotThread

        thread = PlotThread.objects.create(
            plot_number=101,
            name="Hidden thread",
            creator=self.char2,
            status="active",
            privacy="private",
        )
        with (
            patch("evennia_plots.models.is_plot_staff", return_value=False),
            self.assertRaises(svc.NPCError),
        ):
            svc.link_plot(self.char1, self.blueprint, thread.plot_number)

    @skipUnless(not apps.is_installed("evennia_plots"), "plots present")
    def test_absent_plots_refuses_linking_but_not_portrayal(self):
        with self.assertRaisesMessage(svc.NPCError, "not installed"):
            svc.link_plot(self.char1, self.blueprint, 1)
        self.assertIn("played by", svc.portray(self.char1, "waves"))

    @skipUnless(not apps.is_installed("evennia_scenes"), "scenes present")
    def test_absent_scenes_portrayal_and_history_still_work(self):
        self.assertIn("played by", svc.portray(self.char1, "waves"))
        svc.despawn(self.char1, self.spawn)
        self.assertIn("despawned", "\n".join(svc.history(self.char1, self.blueprint)))


@override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False)
class NPCCommandSeams(EvenniaCommandTest):
    character_typeclass = Character
    room_typeclass = Room

    @skipUnless(apps.is_installed("evennia_building"), "building absent")
    def test_seams_run_under_the_reference_game_settings(self):
        # The seed locks building entrances with building_entry(). Evennia
        # caches lock functions once per process, so under its default
        # settings the seed only worked when an earlier test had filled that
        # cache from the game's LOCK_FUNC_MODULES.
        from django.conf import settings

        self.assertIn("evennia_building.lockfuncs", settings.LOCK_FUNC_MODULES)

    @skipUnless(apps.is_installed("evennia_rp_contest"), "contest absent")
    def test_contest_uses_npc_stats_without_pc_sheet_or_rewards(self):
        from evennia_npcs.commands import challenge_command, contest_command
        from evennia_rp_contest.models import CheckRecord

        blueprint = svc.create_blueprint(
            self.char1, "Test visitor", "template", stat_block={"presence": "A"}
        )
        spawn = svc.spawn(self.char1, blueprint)
        svc.control(self.char1, spawn)
        from evennia_rp_contest.models import Challenge

        self.call(
            challenge_command()(),
            "/new B=Portrayed challenge",
            "Release NPC portrayal",
            caller=self.char1,
        )
        self.assertFalse(Challenge.objects.filter(room=self.room1).exists())
        with patch("world.sandbox.glue.on_pose_recorded") as pc_pose:
            self.call(
                contest_command()(),
                "presence",
                f"Test visitor (NPC, played by {self.char1.key}) tests Presence",
                caller=self.char1,
            )
        pc_pose.assert_not_called()
        check = CheckRecord.objects.latest("pk")
        self.assertEqual(check.character_id, spawn.spawned_object_id)
        self.assertEqual(check.rating_display, "A")

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_real_session_round_trip_and_revocation(self):
        self.account.puppet_object(self.session, self.char1)
        blueprint = svc.create_blueprint(self.char1, "Full visitor", "unique")
        spawn = svc.spawn(self.char1, blueprint)
        npc = svc.full_puppet(self.char1, spawn, self.session)
        self.assertEqual(self.session.puppet, npc)
        self.assertEqual(self.char1.location, self.room1)
        self.assertIsNone(npc.ndb.npc_puppet_token)
        self.assertFalse(npc.access(self.account, "puppet"))
        with (
            self.settings(NPCS_REVEALED=False, NPCS_FROZEN=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            svc.return_from_full(npc, self.session)
        self.assertEqual(self.session.puppet, self.char1)
        self.assertEqual(npc.location, self.room1)
        svc.release(self.char1)
        svc.permit(self.char1, blueprint, self.char2)
        svc.control(self.char2, spawn)

    def test_reference_seed_populates_npcs_idempotently(self):
        from evennia_npcs.models import NPCBlueprint, NPCSpawnRecord
        from world.sandbox import content

        for _ in range(2):
            call_command("seed_sandbox", verbosity=0)
        self.assertEqual(
            NPCBlueprint.objects.filter(name__in=[spec["name"] for spec in content.NPCS]).count(), 2
        )
        self.assertEqual(
            NPCSpawnRecord.objects.filter(
                blueprint__name__in=[spec["name"] for spec in content.NPCS], despawned_at=None
            ).count(),
            2,
        )

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_revoke_returns_full_puppet_to_original_character(self):
        self.account.puppet_object(self.session, self.char1)
        blueprint = svc.create_blueprint(self.char2, "Shared full visitor", "unique")
        svc.permit(self.char2, blueprint, self.char1)
        spawn = svc.spawn(self.char1, blueprint)
        svc.full_puppet(self.char1, spawn, self.session)
        with self.captureOnCommitCallbacks(execute=True):
            svc.permit(self.char2, blueprint, self.char1, revoke=True)
        self.assertEqual(self.session.puppet, self.char1)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_direct_npc_deletion_returns_full_puppet(self):
        self.account.puppet_object(self.session, self.char1)
        blueprint = svc.create_blueprint(self.char1, "Deleted full visitor", "unique")
        npc = svc.full_puppet(self.char1, svc.spawn(self.char1, blueprint), self.session)
        with self.captureOnCommitCallbacks(execute=True):
            npc.delete()
        self.assertEqual(self.session.puppet, self.char1)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_deleted_original_character_returns_to_ooc(self):
        self.account.puppet_object(self.session, self.char1)
        blueprint = svc.create_blueprint(self.char1, "Orphan full visitor", "unique")
        npc = svc.full_puppet(self.char1, svc.spawn(self.char1, blueprint), self.session)
        self.char1.delete()
        with self.captureOnCommitCallbacks(execute=True):
            svc.return_from_full(npc, self.session)
        self.assertIsNone(self.session.puppet)

    def test_npc_cmdset_excludes_pc_build_and_economy_commands(self):
        blueprint = svc.create_blueprint(self.char1, "Restricted visitor", "template")
        npc = svc.spawn(self.char1, blueprint).spawned_object
        npc.cmdset.update()
        for name in ("+balance", "+spend", "+craft", "+resources", "+sheet", "get", "give"):
            self.assertIsNone(npc.cmdset.current.get(name), name)
        self.assertIsNotNone(npc.cmdset.current.get("+npc"))

    def test_refused_direct_ic_keeps_real_login_character(self):
        from evennia_npcs.commands import CmdNPCIC

        self.account.characters.add(self.char1)
        self.char1.permissions.clear()
        self.account.permissions.clear()
        self.account.db._quell = True
        self.char1.locks.add(f"puppet:pid({self.account.pk})")
        self.account.puppet_object(self.session, self.char1)
        blueprint = svc.create_blueprint(self.char1, "Refused visitor", "template")
        npc = svc.spawn(self.char1, blueprint).spawned_object
        self.call(CmdNPCIC(), f"#{npc.pk}", "You don't have permission", caller=self.account)
        self.assertEqual(self.session.puppet, self.char1)
        self.assertEqual(self.account.db._last_puppet, self.char1)
        svc.despawn(self.char1, svc.record_for(npc))
        self.assertEqual(self.account.db._last_puppet, self.char1)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_ooc_keeps_real_login_character(self):
        from evennia.commands.default.account import CmdOOC

        self.account.characters.add(self.char1)
        self.account.puppet_object(self.session, self.char1)
        blueprint = svc.create_blueprint(self.char1, "OOC visitor", "template")
        npc = svc.full_puppet(self.char1, svc.spawn(self.char1, blueprint), self.session)
        self.call(CmdOOC(), "", "You go OOC.", caller=self.account)
        self.assertIsNone(self.session.puppet)
        self.assertEqual(self.account.db._last_puppet, self.char1)
        self.assertEqual(npc.location, self.room1)

    @skipUnless(apps.is_installed("evennia_guides"), "guides absent")
    def test_npc_guide_renders_and_runtime_hide_returns_404(self):
        from django.test import Client

        from evennia_links import runtime

        response = Client().get("/guide/npcs/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Playing NPCs")
        self.assertContains(response, "+npc/puppet")
        runtime.set("NPCS_REVEALED", False)
        self.assertEqual(Client().get("/guide/npcs/").status_code, 404)
