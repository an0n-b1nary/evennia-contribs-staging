"""Place table talk at the live session and scene seams."""

from datetime import timedelta
from unittest.mock import patch

import evennia
from django.apps import apps
from django.test import override_settings
from django.utils import timezone
from evennia.server.serversession import ServerSession
from evennia.utils.test_resources import EvenniaTest
from typeclasses.characters import Character
from typeclasses.rooms import Room

from evennia_posing.places import (
    PlaceError,
    create_place,
    join_place,
    leave_place,
    list_places,
    table_talk,
    update_place,
)


def _messages_for(session):
    return [
        str(call.kwargs["text"])
        for call in evennia.SESSION_HANDLER.data_out.call_args_list
        if call.args and call.args[0] is session and "text" in call.kwargs
    ]


class PlaceSessionSeams(EvenniaTest):
    """Use actual character typeclasses and sessions for audience checks."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        if apps.is_installed("evennia_rptracker"):
            from evennia_rptracker import tracker

            tracker._active_sessions.clear()
            self.addCleanup(tracker._active_sessions.clear)
        self.account.permissions.add("Builder")
        self.account.puppet_object(self.session, self.char1)
        self.assertIs(self.session.puppet, self.char1)

        second = ServerSession()
        second.init_session("telnet", ("localhost", "places-peer"), evennia.SESSION_HANDLER)
        second.sessid = 2
        evennia.SESSION_HANDLER.portal_connect(second.get_sync_data())
        self.peer_session = evennia.SESSION_HANDLER.session_from_sessid(2)
        evennia.SESSION_HANDLER.login(self.peer_session, self.account2, testmode=True)
        self.char2.locks.add(f"puppet:pid({self.account2.pk})")
        self.account2.puppet_object(self.peer_session, self.char2)
        self.assertIs(self.peer_session.puppet, self.char2)

        self.place = create_place(self.char1, self.room1, "Corner Table")
        join_place(self.char1, self.room1, self.place.name)
        join_place(self.char2, self.room1, self.place.name)

    def tearDown(self):
        evennia.SESSION_HANDLER.pop(2, None)
        super().tearDown()

    def test_table_talk_sends_full_text_only_to_seated_sessions(self):
        self.char1.last_pose_text = "The last public pose."
        from evennia_posing.places import _accept_table_talk

        accepted = _accept_table_talk(
            self.char1,
            responsible=self.char1,
            room=self.room1,
            session=self.session,
            pose=False,
        )
        endpoints = [
            (endpoint.character.key, endpoint.session.sessid, endpoint.session.puppet.key)
            for endpoint in accepted["endpoints"]
        ]
        self.assertEqual(len(endpoints), 2, endpoints)

        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "A quiet aside.", session=self.session)
        speaker_output = _messages_for(self.session)
        peer_output = _messages_for(self.peer_session)

        self.assertTrue(any("A quiet aside." in line for line in speaker_output), speaker_output)
        self.assertTrue(any("A quiet aside." in line for line in peer_output), peer_output)
        self.assertEqual(self.char1.last_pose_text, "The last public pose.")

        # A connected character in the same room but outside the Place gets
        # no private body while murmur is disabled.
        leave_place(self.char2, self.room1)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "Still private.", session=self.session)
        speaker_output = _messages_for(self.session)
        peer_output = _messages_for(self.peer_session)
        self.assertTrue(any("Still private." in line for line in speaker_output))
        self.assertEqual(peer_output, [])

        update_place(self.char1, self.room1, self.place.name, show_murmur=True)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "Another aside.", session=self.session)
        speaker_output = _messages_for(self.session)
        peer_lines = " ".join(_messages_for(self.peer_session))
        self.assertTrue(any("Another aside." in line for line in speaker_output))
        self.assertIn("murmurs at the Corner Table", peer_lines)
        self.assertNotIn("Another aside.", peer_lines)

    def heard_by_peer(self, body, **kwargs):
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, body, session=self.session, **kwargs)
        return " ".join(_messages_for(self.peer_session))

    def test_ignored_speaker_is_not_heard_at_the_table(self):
        if not apps.is_installed("evennia_social"):
            self.skipTest("Social absent")
        from evennia_social import ignore

        # Staff senders bypass ignores; the speaker here is an ordinary player.
        self.account.permissions.clear()
        self.char1.permissions.clear()
        self.assertIn("Heard once.", self.heard_by_peer("Heard once."))
        ignore.set_entry(self.account2, self.char1)
        # Social shows the same placeholder it uses for an ignored pose.
        heard = self.heard_by_peer("Now ignored.")
        self.assertIn("An ignored player said something.", heard)
        self.assertNotIn("Now ignored.", heard)
        self.assertNotIn("Corner Table", heard)
        type(self.place).objects.filter(pk=self.place.pk).update(show_murmur=True)
        leave_place(self.char2, self.room1)
        heard = self.heard_by_peer("Still ignored.")
        self.assertNotIn("murmurs", heard)
        self.assertNotIn(self.char1.key, heard)

    def test_unseen_speaker_is_not_named(self):
        self.char1.locks.add(f"view:id({self.char1.pk})")
        heard = self.heard_by_peer("Who said that?")
        self.assertIn("Someone says", heard)
        self.assertNotIn(self.char1.key, heard)

    def test_listener_who_leaves_during_delivery_hears_nothing(self):
        from evennia_posing import places

        deliver = places._deliver_table_talk

        def leave_first(accepted, body):
            leave_place(self.char2, self.room1)
            deliver(accepted, body)

        with patch.object(places, "_deliver_table_talk", side_effect=leave_first):
            self.assertEqual(self.heard_by_peer("Too late."), "")

    def test_murmur_reads_well_when_the_place_name_has_an_article(self):
        create_place(self.char1, self.room1, "The Corner Booth")
        join_place(self.char1, self.room1, "The Corner Booth")
        update_place(self.char1, self.room1, "The Corner Booth", show_murmur=True)
        self.assertIn("murmurs at The Corner Booth.", self.heard_by_peer("Hush."))

    def test_npc_commands_keep_the_player_help(self):
        if not apps.is_installed("evennia_npcs"):
            self.skipTest("NPCs absent")
        from evennia_npcs.commands import CmdNPCPlace, CmdNPCPlaces, CmdNPCTableTalk

        for command in (CmdNPCPlace, CmdNPCPlaces, CmdNPCTableTalk):
            with self.subTest(command=command.key):
                self.assertIn("Usage:", command().get_help(self.char1, None))

    def test_table_talk_capture_is_labeled_and_counts_for_tracker(self):
        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(
                title="A quiet evening",
                room=self.room1,
                room_name=self.room1.key,
                creator=self.char1,
                creator_name=self.char1.key,
            )
            self.room1.active_scene_id = scene.pk

        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "The tea is ready.", session=self.session)

        if apps.is_installed("evennia_scenes"):
            entry = scene.log_entries.get(log_type="table_talk")
            self.assertEqual(entry.place_name, "Corner Table")
            self.assertEqual(entry.get_log_type_display(), "Table talk at Corner Table")
            self.assertIn("The tea is ready.", entry.content)

        if apps.is_installed("evennia_rptracker"):
            from evennia_rptracker import tracker

            state = tracker._active_sessions[self.char1.pk]
            self.assertEqual(state["pose_count"], 1)
            self.addCleanup(tracker._active_sessions.pop, self.char1.pk, None)

    @override_settings(NPCS_REVEALED=True, NPCS_FROZEN=False, NPCS_ALLOW_FULL_PUPPET=True)
    def test_virtual_and_full_npc_place_commands_keep_the_npc_as_speaker(self):
        if not apps.is_installed("evennia_npcs"):
            self.skipTest("NPCs absent")

        from evennia_npcs import services as npc_services
        from evennia_npcs.commands import CmdNPCPlace, CmdNPCTableTalk
        from evennia_posing.models import PlaceSeat

        def run(command_type, caller, session, args, switches=()):
            command = command_type()
            command.caller = caller
            command.session = session
            command.account = session.get_account()
            command.args = args
            command.switches = list(switches)
            command.func()

        blueprint = npc_services.create_blueprint(
            self.char1, "Table visitor", "template", stat_block={"presence": "B"}
        )
        spawn = npc_services.spawn(self.char1, blueprint)
        npc = spawn.spawned_object
        npc_services.control(self.char1, spawn)
        run(CmdNPCPlace, self.char1, self.session, self.place.name, ("join",))
        virtual_seat = PlaceSeat.objects.get(character=npc)
        self.assertEqual(virtual_seat.virtual_controller_id, self.char1.pk)

        with self.settings(NPCS_FROZEN=True):
            (roster,) = list_places(self.room1, self.char1)
            self.assertIn(npc, roster.occupants)
        with self.assertRaisesRegex(PlaceError, "portrayal changed"):
            table_talk(npc, "No player answers for this.", session=self.session)

        evennia.SESSION_HANDLER.data_out.reset_mock()
        # Table talk must keep an NPC from being cleaned up as idle.
        long_ago = timezone.now() - timedelta(days=2)
        type(spawn).objects.filter(pk=spawn.pk).update(last_active_at=long_ago)
        run(CmdNPCTableTalk, self.char1, self.session, "A virtual NPC aside.")
        spawn.refresh_from_db()
        self.assertGreater(spawn.last_active_at, long_ago)
        peer_lines = " ".join(_messages_for(self.peer_session))
        self.assertIn("A virtual NPC aside.", peer_lines)
        pose_time = npc.attributes.get("last_pose_time")
        self.assertIsNotNone(pose_time)
        self.assertIn(npc, self.room1.get_pose_order(self.char2))

        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(
                title="Table visitors",
                room=self.room1,
                room_name=self.room1.key,
                creator=self.char1,
                creator_name=self.char1.key,
            )
            self.room1.active_scene_id = scene.pk
            evennia.SESSION_HANDLER.data_out.reset_mock()
            run(CmdNPCTableTalk, self.char1, self.session, "An NPC in a scene.")
            entry = scene.log_entries.get(content__contains="An NPC in a scene.")
            self.assertEqual(entry.author_id, npc.pk)

        full_npc = npc_services.full_puppet(self.char1, spawn, self.session)
        self.assertEqual(self.session.puppet, full_npc)
        self.assertFalse(PlaceSeat.objects.filter(character=full_npc).exists())
        run(CmdNPCPlace, full_npc, self.session, self.place.name, ("join",))
        full_seat = PlaceSeat.objects.get(character=full_npc)
        self.assertIsNone(full_seat.virtual_controller_id)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        run(CmdNPCTableTalk, full_npc, self.session, "A full NPC aside.")
        peer_lines = " ".join(_messages_for(self.peer_session))
        self.assertIn("A full NPC aside.", peer_lines)
        with self.captureOnCommitCallbacks(execute=True):
            npc_services.return_from_full(full_npc, self.session)
        self.assertIs(self.session.puppet, self.char1)
