# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Presence vs participation: observers, seats and private-scene soft enforcement.

Entering a scene's room records an observer. A seat (role participant) comes
from an IC action where ``Scene.has_seat`` allows it, ``+scene/join``,
``+scene/invite``, opening the scene, or a privacy switch. In private scenes
an uninvited actor is logged but stays an observer, is warned each time, and
the creator is told once. OOC never seats or counts.

Fixtures: ``char1`` has the Developer permission, so it is scene staff and
always seated. ``char2`` (account2, no session) is the uninvited non-staff
actor. ``runner`` is the scene's creator, a character of ``account`` that is
offline (no session) until a test puppets it.

This module doubles as a test URLconf for the rendered-page cases.
"""

import re
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.objects.objects import DefaultCharacter
from evennia.utils import create
from evennia.utils.test_resources import EvenniaCommandTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_scenes.capture import capture_room_event, capture_to_scene, register_room_entry
from evennia_scenes.commands import CmdLog, CmdScene
from evennia_scenes.models import LogEntry, Scene, SceneParticipant

urlpatterns = [
    path("", include(("evennia_scenes.urls", "evennia_scenes"))),
    *evennia_default_urlpatterns,
]

PARTICIPANT = SceneParticipant.Role.PARTICIPANT
OBSERVER = SceneParticipant.Role.OBSERVER
WARNING = "This scene is invite-only, so you're observing."
ARRIVAL = "An invite-only scene is running here, so you're observing."
NOTICE = "is posing without an invite"
PRIVATE_TIERS = (Scene.Privacy.POSE_PRIVATE, Scene.Privacy.VIEW_PRIVATE)


def _texts(mock):
    """Every text sent through a mocked ``msg``."""
    out = []
    for call in mock.call_args_list:
        text = call.args[0] if call.args else call.kwargs.get("text", "")
        if isinstance(text, tuple):
            text = text[0]
        out.append(str(text))
    return out


class SeatTestBase(EvenniaCommandTest):
    """Shared fixtures: a non-staff creator, message capture and helpers."""

    def setUp(self):
        super().setUp()
        self.runner = create.create_object(
            DefaultCharacter, key="Runner", location=self.room1, home=self.room1
        )
        self.runner.account = self.account

    def inbox(self, obj):
        """Capture *obj*'s messages for the rest of the test."""
        mock = Mock()
        obj.msg = mock
        self.addCleanup(lambda: obj.__dict__.pop("msg", None))
        return mock

    def bring_online(self, character):
        """Puppet *character* with the test session (its account is ``account``)."""
        self.account.puppet_object(self.session, character)
        self.assertEqual(character.sessions.count(), 1)
        # The session may have puppeted char1, whose unpuppet stows it away.
        if self.char1.location is None:
            self.char1.location = self.room1

    def open_scene(self, privacy=Scene.Privacy.PUBLIC, creator=None, title="Harbor"):
        creator = creator or self.runner
        scene = Scene.objects.create(
            title=title,
            room=self.room1,
            room_name=self.room1.key,
            creator=creator,
            creator_name=creator.key,
            privacy=privacy,
        )
        SceneParticipant.objects.seat(scene, creator)
        self.room1.active_scene_id = scene.pk
        return scene

    def row(self, scene, character):
        return SceneParticipant.objects.filter(scene=scene, character=character).first()

    def assertRow(self, scene, character, role, *, pose_count=0, is_active=True):
        row = self.row(scene, character)
        self.assertIsNotNone(row, f"{character.key} has no row")
        self.assertEqual((row.role, row.pose_count, row.is_active), (role, pose_count, is_active))
        return row

    def scene_cmd(self, args, caller):
        """Run ``+scene<args>`` as *caller*; return the caller's text."""
        return self.call(CmdScene(), args, caller=caller)

    def new_character(self, key):
        return create.create_object(DefaultCharacter, key=key, location=self.room1, home=self.room1)


class TestArrival(SeatTestBase):
    def test_walk_in_is_an_observer_in_every_tier(self):
        for privacy in (Scene.Privacy.PUBLIC, *PRIVATE_TIERS):
            with self.subTest(privacy=privacy):
                scene = self.open_scene(privacy)
                register_room_entry(self.room1, self.char2)
                self.assertRow(scene, self.char2, OBSERVER)
                scene.close()

    def test_creator_and_invited_arrive_seated(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        guest = self.new_character("Guest")
        SceneParticipant.objects.seat(scene, guest, invite=True, activate=False)
        SceneParticipant.objects.filter(scene=scene, character=self.runner).update(is_active=False)
        register_room_entry(self.room1, self.runner)
        register_room_entry(self.room1, guest)
        self.assertRow(scene, self.runner, PARTICIPANT)
        self.assertRow(scene, guest, PARTICIPANT)

    def test_reentry_reactivates_and_never_demotes(self):
        scene = self.open_scene()
        capture_to_scene(self.char2, "waves.")
        self.row(scene, self.char2).leave()
        register_room_entry(self.room1, self.char2)
        self.assertRow(scene, self.char2, PARTICIPANT, pose_count=1)
        self.assertEqual(scene.participants.filter(character=self.char2).count(), 1)

    def test_arrival_line_for_uninvited_in_private_tiers_only(self):
        for privacy in PRIVATE_TIERS:
            with self.subTest(privacy=privacy):
                scene = self.open_scene(privacy)
                inbox = self.inbox(self.char2)
                register_room_entry(self.room1, self.char2)
                texts = _texts(inbox)
                self.assertEqual(len(texts), 1)
                self.assertIn(ARRIVAL, texts[0])
                self.assertIn("Ask Runner for an invite", texts[0])
                scene.close()

    def test_no_arrival_line_for_public_creator_invited_or_staff(self):
        public = self.open_scene()
        inbox = self.inbox(self.char2)
        register_room_entry(self.room1, self.char2)
        self.assertEqual(_texts(inbox), [])
        public.close()

        scene = self.open_scene(Scene.Privacy.VIEW_PRIVATE)
        guest = self.new_character("Guest")
        SceneParticipant.objects.seat(scene, guest, invite=True, activate=False)
        for character in (self.runner, guest, self.char1):
            with self.subTest(character=character.key):
                inbox = self.inbox(character)
                register_room_entry(self.room1, character)
                self.assertEqual([t for t in _texts(inbox) if ARRIVAL in t], [])


class TestPublicSeat(SeatTestBase):
    def test_first_ic_action_promotes_the_same_row_and_starts_the_scene(self):
        for log_type in ("pose", "say", "emit"):
            with self.subTest(log_type=log_type):
                scene = self.open_scene()
                register_room_entry(self.room1, self.char2)
                observer_pk = self.row(scene, self.char2).pk
                inbox = self.inbox(self.char2)
                capture_to_scene(self.char2, "waves.", log_type=log_type)
                row = self.assertRow(scene, self.char2, PARTICIPANT, pose_count=1)
                self.assertEqual(row.pk, observer_pk)
                scene.refresh_from_db()
                self.assertEqual(scene.status, Scene.Status.ACTIVE)
                self.assertEqual(_texts(inbox), [])
                scene.close()


class TestOocNeverSeats(SeatTestBase):
    def test_ooc_in_an_open_scene(self):
        scene = self.open_scene()
        entry = capture_to_scene(self.char2, "brb", log_type="ooc")
        self.assertEqual(entry.log_type, "ooc")
        self.assertIsNone(self.row(scene, self.char2))
        scene.refresh_from_db()
        self.assertEqual(scene.status, Scene.Status.OPEN)

    def test_ooc_in_an_active_scene_leaves_an_observer_alone(self):
        scene = self.open_scene()
        capture_to_scene(self.runner, "opens the door.")
        register_room_entry(self.room1, self.char2)
        capture_to_scene(self.char2, "brb", log_type="ooc")
        self.assertRow(scene, self.char2, OBSERVER)
        self.assertEqual(scene.log_entries.filter(author=self.char2).count(), 1)

    def test_ooc_does_not_count_for_a_participant(self):
        scene = self.open_scene()
        capture_to_scene(self.char2, "waves.")
        capture_to_scene(self.char2, "lol", log_type="ooc")
        self.assertRow(scene, self.char2, PARTICIPANT, pose_count=1)

    def test_authorless_ic_entries_do_not_start_the_scene(self):
        scene = self.open_scene()
        for log_type in LogEntry.IC_LOG_TYPES:
            with self.subTest(log_type=log_type):
                entry = LogEntry.create_entry(scene, None, "The bell tolls.", log_type=log_type)
                self.assertFalse(entry.seat_refused)
                scene.refresh_from_db()
                self.assertEqual(scene.status, Scene.Status.OPEN)
        self.assertEqual(scene.participants.count(), 1)

    def test_web_ooc_and_system_register_nobody(self):
        scene = self.open_scene()
        LogEntry.create_entry(scene, self.char2, "hi from the web", log_type="web_ooc")
        LogEntry.create_entry(scene, self.char2, "note", log_type="system")
        self.assertIsNone(self.row(scene, self.char2))
        scene.refresh_from_db()
        self.assertEqual(scene.status, Scene.Status.OPEN)


class TestPrivateSoftEnforcement(SeatTestBase):
    def test_uninvited_ic_action_is_logged_without_a_seat(self):
        for privacy in PRIVATE_TIERS:
            for log_type in ("pose", "say", "emit"):
                with self.subTest(privacy=privacy, log_type=log_type):
                    scene = self.open_scene(privacy)
                    self.bring_online(self.runner)
                    actor_inbox = self.inbox(self.char2)
                    runner_inbox = self.inbox(self.runner)
                    first = capture_to_scene(self.char2, "slips in.", log_type=log_type)
                    second = capture_to_scene(self.char2, "again.", log_type=log_type)
                    self.assertTrue(first.seat_refused and second.seat_refused)
                    self.assertEqual(scene.log_entries.filter(author=self.char2).count(), 2)
                    self.assertRow(scene, self.char2, OBSERVER)
                    scene.refresh_from_db()
                    self.assertEqual(scene.status, Scene.Status.OPEN)
                    warnings = [t for t in _texts(actor_inbox) if WARNING in t]
                    self.assertEqual(len(warnings), 2)
                    notices = [t for t in _texts(runner_inbox) if NOTICE in t]
                    self.assertEqual(len(notices), 1)
                    self.assertIn("+scene/invite Char2", notices[0])
                    self.account.unpuppet_object(self.session)
                    scene.close()

    def test_staff_creator_and_invited_act_normally(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        guest = self.new_character("Guest")
        SceneParticipant.objects.seat(scene, guest, invite=True, activate=False)
        register_room_entry(self.room1, guest)
        runner_inbox = self.inbox(self.runner)
        for actor in (self.char1, self.runner, guest):
            with self.subTest(actor=actor.key):
                inbox = self.inbox(actor)
                entry = capture_to_scene(actor, "acts.")
                self.assertFalse(entry.seat_refused)
                self.assertRow(scene, actor, PARTICIPANT, pose_count=1)
                self.assertEqual([t for t in _texts(inbox) if WARNING in t], [])
        self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])
        scene.refresh_from_db()
        self.assertEqual(scene.status, Scene.Status.ACTIVE)

    def test_unknown_tier_counts_as_invite_only(self):
        scene = self.open_scene()
        Scene.objects.filter(pk=scene.pk).update(privacy="future_private")
        capture_to_scene(self.char2, "slips in.")
        self.assertRow(scene, self.char2, OBSERVER)

    def test_npc_seated_keyword_skips_the_rule(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        self.bring_online(self.runner)
        npc = self.new_character("Guard")
        npc_inbox = self.inbox(npc)
        runner_inbox = self.inbox(self.runner)
        entry = capture_to_scene(npc, "stands watch.", seated=True)
        self.assertFalse(entry.seat_refused)
        self.assertRow(scene, npc, PARTICIPANT, pose_count=1)
        self.assertEqual(_texts(npc_inbox), [])
        self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])


class TestRunnerNotice(SeatTestBase):
    def test_offline_creator_is_told_once_when_online(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        staff_inbox = self.inbox(self.char1)
        runner_inbox = self.inbox(self.runner)
        self.assertEqual(self.runner.sessions.count(), 0)
        capture_to_scene(self.char2, "slips in.")
        self.assertIsNone(self.row(scene, self.char2).runner_notified_at)
        self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])

        self.bring_online(self.runner)
        # The notice reaches the creator wherever they are, not only in the room.
        self.runner.location = self.room2
        capture_to_scene(self.char2, "again.")
        capture_to_scene(self.char2, "and again.")
        self.assertIsNotNone(self.row(scene, self.char2).runner_notified_at)
        self.assertEqual(len([t for t in _texts(runner_inbox) if NOTICE in t]), 1)
        self.assertEqual([t for t in _texts(staff_inbox) if NOTICE in t], [])

    def test_stale_session_cache_does_not_claim_the_notice(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        runner_inbox = self.inbox(self.runner)
        # A cached session id the session handler no longer knows: the count
        # still says "online", but there is nobody to deliver to.
        self.runner.sessions._sessid_cache = [987654]
        self.assertEqual(self.runner.sessions.count(), 1)
        capture_to_scene(self.char2, "slips in.")
        self.assertIsNone(self.row(scene, self.char2).runner_notified_at)
        self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])

        self.bring_online(self.runner)
        capture_to_scene(self.char2, "again.")
        self.assertIsNotNone(self.row(scene, self.char2).runner_notified_at)
        self.assertEqual(len([t for t in _texts(runner_inbox) if NOTICE in t]), 1)

    def test_failed_send_releases_the_claim_for_a_retry(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        self.bring_online(self.runner)
        runner_inbox = self.inbox(self.runner)
        runner_inbox.side_effect = [RuntimeError("transport down"), None]
        with patch("evennia.utils.logger.log_trace") as log_trace:
            capture_to_scene(self.char2, "slips in.")
        log_trace.assert_called_once()
        self.assertIsNone(self.row(scene, self.char2).runner_notified_at)

        capture_to_scene(self.char2, "again.")
        self.assertIsNotNone(self.row(scene, self.char2).runner_notified_at)
        self.assertEqual(len([t for t in _texts(runner_inbox) if NOTICE in t]), 2)
        capture_to_scene(self.char2, "and again.")
        self.assertEqual(len([t for t in _texts(runner_inbox) if NOTICE in t]), 2)


class TestPrivacySwitchInvites(SeatTestBase):
    def setUp(self):
        super().setUp()
        self.scene = self.open_scene()
        self.active = self.new_character("Active")
        self.left = self.new_character("Lefty")
        self.watcher = self.new_character("Watcher")
        capture_to_scene(self.active, "poses.")
        capture_to_scene(self.left, "poses.")
        self.row(self.scene, self.left).leave()
        register_room_entry(self.room1, self.watcher)
        self.idle_watcher = self.new_character("Idle")
        register_room_entry(self.room1, self.idle_watcher)
        self.row(self.scene, self.idle_watcher).leave()

    def test_switch_invites_every_participant_row(self):
        text = self.scene_cmd("/privacy pose-private", self.runner)
        self.assertIn("Invited the scene's participants: Active, Lefty.", text)
        self.assertTrue(self.row(self.scene, self.active).is_invited)
        left = self.row(self.scene, self.left)
        self.assertTrue(left.is_invited)
        self.assertFalse(left.is_active)
        self.assertFalse(self.row(self.scene, self.runner).is_invited)
        for observer in (self.watcher, self.idle_watcher):
            row = self.row(self.scene, observer)
            self.assertEqual((row.role, row.is_invited), (OBSERVER, False))

        # A left participant comes back and their pose counts.
        register_room_entry(self.room1, self.left)
        entry = capture_to_scene(self.left, "returns.")
        self.assertFalse(entry.seat_refused)
        self.assertRow(self.scene, self.left, PARTICIPANT, pose_count=2)

    def test_second_switch_invites_nobody_new(self):
        self.scene_cmd("/privacy pose-private", self.runner)
        text = self.scene_cmd("/privacy view-private", self.runner)
        self.assertNotIn("Invited the scene's participants", text)

    def test_switch_to_public_changes_nothing_and_the_next_pose_seats(self):
        self.scene_cmd("/privacy pose-private", self.runner)
        text = self.scene_cmd("/privacy public", self.runner)
        self.assertNotIn("Invited", text)
        self.assertRow(self.scene, self.watcher, OBSERVER)
        capture_to_scene(self.watcher, "steps up.")
        self.assertRow(self.scene, self.watcher, PARTICIPANT, pose_count=1)

    def test_staff_switch_tells_the_online_creator(self):
        self.bring_online(self.runner)
        runner_inbox = self.inbox(self.runner)
        text = self.scene_cmd("/privacy pose-private", self.char1)
        self.assertIn("Invited the scene's participants: Active, Lefty.", text)
        self.assertTrue(any("Invited the scene's participants" in t for t in _texts(runner_inbox)))


class TestJoinAndInvite(SeatTestBase):
    def test_observer_joins_a_public_scene(self):
        scene = self.open_scene()
        register_room_entry(self.room1, self.char2)
        self.scene_cmd("/join", self.char2)
        self.assertRow(scene, self.char2, PARTICIPANT)
        self.assertIn("already in this scene", self.scene_cmd("/join", self.char2))

    def test_left_observer_join_reports_joined(self):
        scene = self.open_scene()
        register_room_entry(self.room1, self.char2)
        self.row(scene, self.char2).leave()
        room_inbox = Mock()
        with patch.object(type(self.room1), "msg_contents", room_inbox):
            self.scene_cmd("/join", self.char2)
        self.assertIn("has joined the scene", str(room_inbox.call_args))
        self.assertRow(scene, self.char2, PARTICIPANT)

    def test_join_refused_in_private_and_unknown_tiers(self):
        for privacy in (*PRIVATE_TIERS, "future_private"):
            with self.subTest(privacy=privacy):
                scene = self.open_scene()
                Scene.objects.filter(pk=scene.pk).update(privacy=privacy)
                register_room_entry(self.room1, self.char2)
                text = self.scene_cmd("/join", self.char2)
                self.assertIn("This scene is invite-only", text)
                self.assertRow(scene, self.char2, OBSERVER)
                scene.close()

    def test_invite_flips_an_observer_and_keeps_it_active(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        register_room_entry(self.room1, self.char2)
        observer_pk = self.row(scene, self.char2).pk
        self.scene_cmd("/invite Char2", self.runner)
        row = self.assertRow(scene, self.char2, PARTICIPANT)
        self.assertEqual(row.pk, observer_pk)
        self.assertTrue(row.is_invited)


class TestParticipantOnlyReaders(SeatTestBase):
    def setUp(self):
        super().setUp()
        self.scene = self.open_scene(title="Docks")
        capture_to_scene(self.runner, "Seated pose.")
        # The observer has no visible entry, so a name on the page can only
        # come from the participant list.
        register_room_entry(self.room1, self.char2)

    def _render(self, view, user=None, **kwargs):
        request = RequestFactory().get("/scenes/")
        request.user = AnonymousUser() if user is None else user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = view.as_view()(request, **kwargs)
        response.render()
        return response

    def test_scene_info_and_brief_list_participants_only(self):
        info = self.scene_cmd("/info", self.runner)
        self.assertIn("Runner", info)
        self.assertNotIn("Char2", info)
        brief = self.scene_cmd("", self.runner)
        self.assertIn("Participants: 1 ", brief)

    @override_settings(ROOT_URLCONF=__name__)
    def test_detail_page_lists_participants_only(self):
        from evennia_scenes.views import SceneDetailView

        response = self._render(SceneDetailView, pk=self.scene.pk)
        self.assertEqual(
            [p.character_id for p in response.context_data["participants"]], [self.runner.pk]
        )
        html = response.content.decode()
        self.assertIn("Participants (1)", html)
        self.assertNotIn("Char2", html)

    @override_settings(ROOT_URLCONF=__name__)
    def test_live_and_archive_lists_count_participants_only(self):
        from evennia_scenes.views import SceneListView, SceneLiveListView

        live = self._render(SceneLiveListView)
        self.assertEqual([s.participant_count for s in live.context_data["scenes"]], [1])
        cell = 'aria-hidden="true">Participants</span>{}</td>'
        live_html = live.content.decode()
        self.assertIn(cell.format(1), live_html)
        self.assertNotIn(cell.format(2), live_html)
        self.scene.close()
        archive = self._render(SceneListView)
        self.assertEqual([s.participant_count for s in archive.context_data["scenes"]], [1])
        archive_html = archive.content.decode()
        self.assertIn(cell.format(1), archive_html)
        self.assertNotIn(cell.format(2), archive_html)

    def test_api_participant_count(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_scenes.api.views import SceneViewSet

        self.scene.close()
        request = APIRequestFactory().get("/api/v1/scenes/")
        force_authenticate(request, user=self.account)
        response = SceneViewSet.as_view({"get": "list"})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["participant_count"] for row in response.data["results"]], [1])

    def test_log_list_shows_seated_scenes_only(self):
        self.assertIn("You haven't participated", self.call(CmdLog(), "", caller=self.char2))
        self.scene.close()
        seated = self.open_scene(title="Lighthouse")
        capture_to_scene(self.char2, "climbs the stairs.")
        text = self.call(CmdLog(), "", caller=self.char2)
        self.assertIn("Lighthouse", text)
        self.assertNotIn("Docks", text)
        self.assertEqual(seated.participants.seated().filter(character=self.char2).count(), 1)


class TestSeatPaths(SeatTestBase):
    """Every row-writing path, with the role, activity and count it leaves."""

    def test_every_path(self):
        def open_path():
            self.room1.active_scene_id = None
            self.call(CmdScene(), "/open Paths", caller=self.char2)
            scene = Scene.objects.get(title="Paths")
            return scene, self.char2

        def public_scene():
            return self.open_scene()

        def private_scene():
            return self.open_scene(Scene.Privacy.POSE_PRIVATE)

        def join_public():
            scene = public_scene()
            self.scene_cmd("/join", self.char2)
            return scene, self.char2

        def join_private():
            scene = private_scene()
            self.scene_cmd("/join", self.char2)
            return scene, self.char2

        def invite():
            scene = private_scene()
            self.scene_cmd("/invite Char2", self.runner)
            return scene, self.char2

        def resume():
            scene = public_scene()
            scene.close()
            self.room1.active_scene_id = None
            self.char2.sessions.count = lambda: 1  # has_account for this test only
            self.addCleanup(lambda: self.char2.sessions.__dict__.pop("count", None))
            self.call(CmdScene(), f"/resume {scene.scene_number}", caller=self.runner)
            return scene, self.char2

        def entry(privacy):
            def run():
                scene = self.open_scene(privacy)
                register_room_entry(self.room1, self.char2)
                return scene, self.char2

            return run

        def capture(privacy, log_type):
            def run():
                scene = self.open_scene(privacy)
                capture_to_scene(self.char2, "acts.", log_type=log_type)
                return scene, self.char2

            return run

        def room_event():
            scene = public_scene()
            capture_room_event(self.room1, self.char2, "<EVENT> sparks fly.")
            return scene, self.char2

        def logged(log_type):
            def run():
                scene = public_scene()
                LogEntry.create_entry(scene, self.char2, "x", log_type=log_type)
                return scene, self.char2

            return run

        def privacy_switch():
            scene = public_scene()
            capture_to_scene(self.char2, "poses.")
            self.scene_cmd("/privacy pose-private", self.runner)
            return scene, self.char2

        public, private = Scene.Privacy.PUBLIC, Scene.Privacy.POSE_PRIVATE
        paths = [
            ("open", open_path, (PARTICIPANT, True, 0)),
            ("join public", join_public, (PARTICIPANT, True, 0)),
            ("join private refused", join_private, None),
            ("invite (absent)", invite, (PARTICIPANT, False, 0)),
            ("resume", resume, (OBSERVER, True, 0)),
            ("entry public", entry(public), (OBSERVER, True, 0)),
            ("entry private", entry(private), (OBSERVER, True, 0)),
            ("pose public", capture(public, "pose"), (PARTICIPANT, True, 1)),
            ("say public", capture(public, "say"), (PARTICIPANT, True, 1)),
            ("emit public", capture(public, "emit"), (PARTICIPANT, True, 1)),
            ("pose private", capture(private, "pose"), (OBSERVER, True, 0)),
            ("say private", capture(private, "say"), (OBSERVER, True, 0)),
            ("emit private", capture(private, "emit"), (OBSERVER, True, 0)),
            ("ooc", capture(public, "ooc"), None),
            ("room event", room_event, None),
            ("web ooc", logged("web_ooc"), None),
            ("system", logged("system"), None),
            ("privacy switch", privacy_switch, (PARTICIPANT, True, 1)),
        ]
        self.assertTrue(paths)
        for name, run, expected in paths:
            with self.subTest(path=name):
                self.inbox(self.char2)
                scene, character = run()
                row = self.row(scene, character)
                actual = None if row is None else (row.role, row.is_active, row.pose_count)
                self.assertEqual(actual, expected)
                scene.close()
                self.room1.active_scene_id = None

    def test_seat_returns_an_instance_in_sync(self):
        scene = self.open_scene()
        register_room_entry(self.room1, self.char2)
        participant, change = SceneParticipant.objects.seat(scene, self.char2)
        self.assertEqual((participant.role, change), (PARTICIPANT, "seated"))
        self.assertEqual(self.row(scene, self.char2).role, PARTICIPANT)
        again, change = SceneParticipant.objects.seat(scene, self.char2)
        self.assertEqual((again.role, change), (PARTICIPANT, None))

    def test_rows_are_written_only_through_the_manager(self):
        package = Path(__file__).resolve().parent
        patterns = [
            re.compile(
                r"SceneParticipant\.objects\.(get_or_create|create|update_or_create|bulk_create)\("
            ),
            re.compile(r"\.participants\.(create|get_or_create|update_or_create|bulk_create)\("),
            re.compile(r"(?<!class )\bSceneParticipant\("),
            re.compile(r"\.update\([^)]*\brole\b"),
            re.compile(r"\.role\s*=(?!=)"),
            re.compile(r"\bself\.get_or_create\("),
        ]
        models_source = (package / "models.py").read_text()
        manager_start = models_source.index("class SceneParticipantManager")
        manager_end = models_source.index("class SceneParticipant(models.Model)")
        in_manager = 0
        outside = []
        for source in sorted(package.rglob("*.py")):
            rel = source.relative_to(package)
            if (
                rel.parts[0] == "migrations"
                or source.name == "tests.py"
                or source.name.startswith("test_")
            ):
                continue
            text = source.read_text()
            for pattern in patterns:
                for match in pattern.finditer(text):
                    if rel.name == "models.py" and manager_start <= match.start() < manager_end:
                        in_manager += 1
                    else:
                        outside.append(f"{rel}:{text.count(chr(10), 0, match.start()) + 1}")
        self.assertGreater(in_manager, 0)
        self.assertEqual(outside, [])
