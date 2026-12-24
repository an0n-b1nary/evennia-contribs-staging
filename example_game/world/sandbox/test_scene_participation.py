"""Scene observers and seats through the real room hook, posing glue and +ooc.

Arrival runs through ``Room.at_object_receive`` (which registers only movers
with a session), poses through ``record_pose`` and the sandbox glue, and OOC
through evennia_social's ``+ooc``. Nothing in the scene path is mocked.
"""

from unittest import mock

import evennia
from django.apps import apps
from evennia.server.serversession import ServerSession
from evennia.utils import create
from evennia.utils.test_resources import EvenniaTest
from typeclasses.characters import Character
from typeclasses.rooms import Room

WARNING = "This scene is invite-only, so you're observing."
ARRIVAL = "An invite-only scene is running here, so you're observing."
NOTICE = "is posing without an invite"


def _texts(inbox):
    out = []
    for call in inbox.call_args_list:
        text = call.args[0] if call.args else call.kwargs.get("text", "")
        out.append(str(text[0] if isinstance(text, tuple) else text))
    return out


class TestSceneParticipationSeams(EvenniaTest):
    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        from evennia_scenes.models import Scene, SceneParticipant

        self.Scene, self.SceneParticipant = Scene, SceneParticipant
        # char2 is the non-staff mover: account2 needs a session of its own.
        session = ServerSession()
        session.init_session("telnet", ("localhost", "testmode"), evennia.SESSION_HANDLER)
        session.sessid = 2
        evennia.SESSION_HANDLER.portal_connect(session.get_sync_data())
        self.session2 = evennia.SESSION_HANDLER.session_from_sessid(2)
        evennia.SESSION_HANDLER.login(self.session2, self.account2, testmode=True)
        # EvenniaTest attaches account2 after creating char2, so its default
        # puppet lock doesn't name account2 yet.
        self.char2.locks.add(f"puppet:pid({self.account2.id})")
        self.account2.puppet_object(self.session2, self.char2)
        self.assertEqual(self.char2.sessions.count(), 1)
        self.char2.move_to(self.room2, quiet=True)

    def tearDown(self):
        # Drop the second session first: deleting account2 with a live
        # session would try to reach the portal.
        evennia.SESSION_HANDLER.pop(2, None)
        super().tearDown()

    def arrive(self):
        self.char2.move_to(self.room1, quiet=True)
        self.assertEqual(self.char2.location, self.room1)

    def inbox(self, obj):
        mock_msg = mock.Mock()
        obj.msg = mock_msg
        self.addCleanup(lambda: obj.__dict__.pop("msg", None))
        return mock_msg

    def open_scene(self, creator, privacy="public"):
        scene = self.Scene.objects.create(
            title="Seams",
            room=self.room1,
            room_name=self.room1.key,
            creator=creator,
            creator_name=creator.key,
            privacy=privacy,
        )
        self.SceneParticipant.objects.seat(scene, creator)
        self.room1.active_scene_id = scene.pk
        return scene

    def row(self, scene):
        return self.SceneParticipant.objects.get(scene=scene, character=self.char2)

    def ooc(self, text):
        from evennia_social.commands.ooc import CmdOoc

        cmd = CmdOoc()
        cmd.caller = self.char2
        cmd.args = text
        cmd.func()

    def test_public_walk_in_observes_until_it_poses(self):
        scene = self.open_scene(self.char1)
        self.arrive()
        row = self.row(scene)
        self.assertEqual((row.role, row.pose_count), ("observer", 0))

        self.ooc("brb")
        row.refresh_from_db()
        scene.refresh_from_db()
        self.assertEqual((row.role, row.pose_count, scene.status), ("observer", 0, "open"))
        self.assertEqual(scene.log_entries.filter(author=self.char2, log_type="ooc").count(), 1)
        if apps.is_installed("evennia_social"):
            from evennia_social.mood import can_set_mood

            self.assertFalse(can_set_mood(self.char2, self.room1))

        self.char2.record_pose("steps up to the bar.")
        row.refresh_from_db()
        scene.refresh_from_db()
        self.assertEqual((row.role, row.pose_count, scene.status), ("participant", 1, "active"))
        if apps.is_installed("evennia_social"):
            self.assertTrue(can_set_mood(self.char2, self.room1))

    def test_ooc_in_an_active_scene_leaves_the_observer_alone(self):
        scene = self.open_scene(self.char1)
        self.char1.record_pose("opens the scene.")
        self.arrive()
        self.ooc("lurking")
        row = self.row(scene)
        scene.refresh_from_db()
        self.assertEqual((row.role, row.pose_count, scene.status), ("observer", 0, "active"))

    def test_uninvited_poses_in_a_private_scene(self):
        runner = create.create_object(Character, key="Runner", location=self.room1)
        runner.account = self.account
        self.account.puppet_object(self.session, runner)
        self.assertEqual(runner.sessions.count(), 1)
        scene = self.open_scene(runner, privacy="pose_private")
        # The notice reaches the creator wherever they are, not only in the room.
        runner.move_to(self.room2, quiet=True)
        actor_inbox = self.inbox(self.char2)
        runner_inbox = self.inbox(runner)

        self.arrive()
        self.assertEqual(len([t for t in _texts(actor_inbox) if ARRIVAL in t]), 1)

        with mock.patch("world.sandbox.glue._logger") as glue_logger:
            self.char2.record_pose("slips behind the bar.")
            self.char2.record_pose("pours a drink.")
        glue_logger.exception.assert_not_called()

        self.assertEqual(scene.log_entries.filter(author=self.char2).count(), 2)
        row = self.row(scene)
        scene.refresh_from_db()
        self.assertEqual((row.role, row.pose_count, scene.status), ("observer", 0, "open"))
        self.assertEqual(len([t for t in _texts(actor_inbox) if WARNING in t]), 2)
        self.assertEqual(len([t for t in _texts(runner_inbox) if NOTICE in t]), 1)

    def scene_cmd(self, caller, args):
        """Run ``+scene<args>`` as *caller* through the real command class."""
        from evennia_scenes.commands import CmdScene

        cmd = CmdScene()
        cmd.caller = caller
        cmd.cmdstring = cmd.cmdname = "+scene"
        cmd.args = args
        cmd.raw_string = f"+scene{args}"
        cmd.parse()
        cmd.func()

    def online_runner(self):
        runner = create.create_object(Character, key="Runner", location=self.room1)
        runner.account = self.account
        self.account.puppet_object(self.session, runner)
        self.assertEqual(runner.sessions.count(), 1)
        runner.location = self.room1
        return runner

    def test_uninvited_character_reenters_as_an_observer(self):
        runner = self.online_runner()
        scene = self.open_scene(runner, privacy="pose_private")
        self.arrive()
        self.scene_cmd(runner, "/invite Char2")
        self.char2.record_pose("pours a drink.")
        self.assertEqual(self.row(scene).role, "participant")
        self.scene_cmd(runner, "/uninvite Char2")
        row = self.row(scene)
        self.assertEqual((row.role, row.is_invited, row.pose_count), ("observer", False, 1))

        actor_inbox = self.inbox(self.char2)
        runner_inbox = self.inbox(runner)
        self.char2.move_to(self.room2, quiet=True)
        self.arrive()
        self.assertEqual(len([t for t in _texts(actor_inbox) if ARRIVAL in t]), 1)
        with mock.patch("world.sandbox.glue._logger") as glue_logger:
            self.char2.record_pose("tries the door again.")
        glue_logger.exception.assert_not_called()
        row = self.row(scene)
        self.assertEqual((row.role, row.is_invited, row.pose_count), ("observer", False, 1))
        self.assertEqual(len([t for t in _texts(actor_inbox) if WARNING in t]), 1)
        self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])

    def test_leftover_participant_is_invited_by_its_next_pose(self):
        runner = self.online_runner()
        scene = self.open_scene(runner)
        self.arrive()
        self.char2.record_pose("pours a drink.")
        # A privacy change that skipped the switch's invites leaves a
        # participant without an invite.
        self.Scene.objects.filter(pk=scene.pk).update(privacy="pose_private")
        actor_inbox = self.inbox(self.char2)
        runner_inbox = self.inbox(runner)
        with mock.patch("world.sandbox.glue._logger") as glue_logger:
            self.char2.record_pose("pours another.")
        glue_logger.exception.assert_not_called()
        row = self.row(scene)
        self.assertEqual((row.role, row.is_invited, row.pose_count), ("participant", True, 2))
        self.assertEqual([t for t in _texts(actor_inbox) if WARNING in t], [])
        self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])
