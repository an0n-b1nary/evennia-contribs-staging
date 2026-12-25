# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Presence vs participation: observers, seats and private-scene soft enforcement.

Entering a scene's room records an observer. A seat (role participant) comes
from an IC action where ``SceneParticipantManager.seat_for_action`` allows
it, ``+scene/join``, ``+scene/invite``, opening the scene, or a privacy switch. In private scenes
an uninvited actor is logged but stays an observer, is warned each time, and
the creator is told once. OOC never seats or counts.

``+scene/uninvite`` (``SceneParticipantManager.revoke``) demotes an invited
row, or a participant row without an invite, back to observer. A participant
row without an invite in a private scene (a leftover) is invited on its next
IC action.

Fixtures: ``char1`` has the Developer permission, so it is scene staff and
always seated. ``char2`` (account2, no session) is the uninvited non-staff
actor. ``runner`` is the scene's creator, a character of ``account`` that is
offline (no session) until a test puppets it.

This module doubles as a test URLconf for the rendered-page cases.
"""

import re
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.http import Http404
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from evennia.objects.objects import DefaultCharacter
from evennia.utils import create
from evennia.utils.test_resources import EvenniaCommandTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_scenes.capture import capture_room_event, capture_to_scene, register_room_entry
from evennia_scenes.commands import CmdLog, CmdScene
from evennia_scenes.models import (
    LogEntry,
    LogEntryVersion,
    Scene,
    SceneParticipant,
    SceneParticipantManager,
)
from evennia_scenes.permissions import can_view_scene, is_scene_staff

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

    def go_offline(self, character):
        """Unpuppet *character* and put it back in room1 (an unpuppet stows it away)."""
        self.account.unpuppet_object(self.session)
        character.location = self.room1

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
        SceneParticipant.objects.invite(scene, guest)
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
        SceneParticipant.objects.invite(scene, guest)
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
                # Only table talk keeps the place name; it can't be logged without one.
                entry = LogEntry.create_entry(
                    scene, None, "The bell tolls.", log_type=log_type, place_name="Corner Table"
                )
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
        SceneParticipant.objects.invite(scene, guest)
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

        def uninvite_present():
            scene = private_scene()
            self.scene_cmd("/invite Char2", self.runner)
            register_room_entry(self.room1, self.char2)
            capture_to_scene(self.char2, "poses.")
            self.scene_cmd("/uninvite Char2", self.runner)
            return scene, self.char2

        def uninvite_absent():
            scene = private_scene()
            self.scene_cmd("/invite Char2", self.runner)
            self.scene_cmd("/uninvite Char2", self.runner)
            return scene, self.char2

        def leftover():
            scene = public_scene()
            capture_to_scene(self.char2, "poses.")
            Scene.objects.filter(pk=scene.pk).update(privacy=Scene.Privacy.POSE_PRIVATE)
            return scene

        def leftover_repair():
            scene = leftover()
            capture_to_scene(self.char2, "poses again.")
            return scene, self.char2

        def uninvite_leftover():
            scene = leftover()
            self.scene_cmd("/uninvite Char2", self.runner)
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
            ("uninvite present", uninvite_present, (OBSERVER, True, 1)),
            ("uninvite absent", uninvite_absent, (OBSERVER, False, 0)),
            ("leftover repair", leftover_repair, (PARTICIPANT, True, 2)),
            ("uninvite leftover", uninvite_leftover, (OBSERVER, True, 1)),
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
            re.compile(r"\.is_invited\s*=(?!=)"),
            re.compile(r"\bself\.get_or_create\("),
        ]
        # The invite is guarded by Topics through Model.save only, so no
        # queryset or bulk write of it is allowed anywhere, the manager included.
        nowhere = [
            re.compile(r"\.update\([^)]*\bis_invited\b"),
            re.compile(r"bulk_update\([^)]*is_invited"),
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
            for pattern in nowhere:
                for match in pattern.finditer(text):
                    outside.append(f"{rel}:{text.count(chr(10), 0, match.start()) + 1}")
        self.assertGreater(in_manager, 0)
        self.assertEqual(outside, [])


def _race_first_call(name, action):
    """Patch ``SceneParticipantManager.<name>`` so its first call runs *action* first."""
    original = getattr(SceneParticipantManager, name)
    calls = []

    def racing(manager, scene, character, **kwargs):
        if not calls:
            calls.append(character)
            action(scene, character)
        return original(manager, scene, character, **kwargs)

    return patch.object(SceneParticipantManager, name, racing)


def _race_first_seat(action):
    """Run *action* just before the first seat decision writes (``_seat``, inside any row lock)."""
    return _race_first_call("_seat", action)


def _revoke(scene, character):
    SceneParticipant.objects.revoke(scene, character)


class TestUninvite(SeatTestBase):
    def private(self, privacy=Scene.Privacy.POSE_PRIVATE):
        scene = self.open_scene(privacy)
        self.scene_cmd("/invite Char2", self.runner)
        return scene

    def snapshot(self, scene, character):
        row = self.row(scene, character)
        return None if row is None else (row.role, row.is_invited, row.runner_notified_at)

    def test_only_the_creator_or_staff_can_uninvite(self):
        scene = self.private()
        guest = self.new_character("Guest")
        SceneParticipant.objects.invite(scene, guest, activate=True)
        self.assertFalse(is_scene_staff(guest))
        before = self.snapshot(scene, self.char2)
        text = self.scene_cmd("/uninvite Char2", guest)
        self.assertIn("Only the scene creator or staff can uninvite characters.", text)
        self.assertEqual(self.snapshot(scene, self.char2), before)
        scene.close()
        for caller in (self.runner, self.char1):
            with self.subTest(caller=caller.key):
                scene = self.private()
                text = self.scene_cmd("/uninvite Char2", caller)
                self.assertIn('Char2 is no longer invited to "Harbor"', text)
                row = self.row(scene, self.char2)
                self.assertEqual((row.role, row.is_invited), (OBSERVER, False))
                scene.close()

    def test_creator_and_staff_targets_are_refused(self):
        scene = self.private()
        staff = self.char1.key
        self.scene_cmd(f"/invite {staff}", self.runner)
        self.assertTrue(self.row(scene, self.char1).is_invited)
        text = self.scene_cmd("/uninvite Runner", self.runner)
        self.assertIn("Runner opened this scene and doesn't need an invite to post.", text)
        text = self.scene_cmd(f"/uninvite {staff}", self.runner)
        self.assertIn(f"{staff} is staff and doesn't need an invite to post.", text)
        row = self.row(scene, self.char1)
        self.assertEqual((row.role, row.is_invited), (PARTICIPANT, True))

    def test_refused_in_a_public_scene(self):
        scene = self.private()
        self.scene_cmd("/privacy public", self.runner)
        text = self.scene_cmd("/uninvite Char2", self.runner)
        self.assertIn("This scene is public, so there are no invites to withdraw.", text)
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (PARTICIPANT, True))

    def test_unknown_tier_allows_uninvite(self):
        scene = self.private()
        Scene.objects.filter(pk=scene.pk).update(privacy="future_private")
        text = self.scene_cmd("/uninvite Char2", self.runner)
        self.assertIn("is no longer invited", text)
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (OBSERVER, False))

    def test_absent_invitee_can_be_uninvited(self):
        for elsewhere in (self.room2, None):
            with self.subTest(location=elsewhere):
                self.char2.location = elsewhere
                scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
                SceneParticipant.objects.invite(scene, self.char2)
                self.assertIn("Invited (not yet joined):", self.scene_cmd("/info", self.runner))
                text = self.scene_cmd("/uninvite Char2", self.runner)
                self.assertIn("Char2 is no longer invited", text)
                self.assertNotIn("Could not find", text)
                row = self.row(scene, self.char2)
                self.assertEqual(
                    (row.role, row.is_active, row.is_invited), (OBSERVER, False, False)
                )
                info = self.scene_cmd("/info", self.runner)
                self.assertNotIn("Invited (not yet joined)", info)
                self.assertNotIn("Char2", info)
                scene.close()
        self.char2.location = self.room1

    def test_uninvite_keeps_history_and_demotes(self):
        scene = self.private()
        register_room_entry(self.room1, self.char2)
        capture_to_scene(self.char2, "Char2 lights a lantern.")
        capture_to_scene(self.char2, "Char2 hangs it on a hook.")
        before = self.row(scene, self.char2)
        entries = scene.log_entries.count()
        self.scene_cmd("/uninvite Char2", self.runner)
        row = self.row(scene, self.char2)
        self.assertEqual((row.pk, row.joined_at), (before.pk, before.joined_at))
        self.assertEqual((row.pose_count, row.is_active), (2, True))
        self.assertEqual((row.role, row.is_invited), (OBSERVER, False))
        self.assertIsNotNone(row.runner_notified_at)
        self.assertEqual(scene.log_entries.count(), entries)  # F4: nothing logged
        self.assertEqual(scene.log_entries.filter(author=self.char2).count(), 2)
        self.assertNotIn("Char2", self.scene_cmd("/info", self.runner))
        self.assertTrue(can_view_scene(scene, self.char2.pk))  # pose-private

    def test_unknown_name_and_repeat_are_harmless(self):
        scene = self.private()
        self.assertIn(
            "Nobody isn't invited to this scene.", self.scene_cmd("/uninvite Nobody", self.runner)
        )
        self.scene_cmd("/uninvite Char2", self.runner)
        first = self.row(scene, self.char2)
        orig = SceneParticipant.save
        with patch.object(SceneParticipant, "save", autospec=True, side_effect=orig) as spy:
            text = self.scene_cmd("/uninvite Char2", self.runner)
        self.assertIn("Char2 isn't invited to this scene.", text)
        self.assertEqual(spy.call_count, 0)
        again = self.row(scene, self.char2)
        self.assertEqual(
            (again.role, again.is_invited, again.runner_notified_at),
            (first.role, first.is_invited, first.runner_notified_at),
        )

    def test_online_target_is_told_and_caller_confirmed(self):
        self.assertFalse(is_scene_staff(self.char2))
        self.char2.sessions.count = lambda: 1  # has_account for this test only
        self.addCleanup(lambda: self.char2.sessions.__dict__.pop("count", None))
        for privacy, reads in (
            (Scene.Privacy.POSE_PRIVATE, False),
            (Scene.Privacy.VIEW_PRIVATE, True),
        ):
            with self.subTest(privacy=privacy):
                scene = self.private(privacy)
                inbox = self.inbox(self.char2)
                text = self.scene_cmd("/uninvite Char2", self.runner)
                self.assertIn(
                    'Char2 is no longer invited to "Harbor" and is observing now. '
                    "Their earlier poses stay in the log.",
                    text,
                )
                told = [t for t in _texts(inbox) if "withdrawn your invite" in t]
                self.assertEqual(len(told), 1)
                self.assertIn(
                    f'Runner has withdrawn your invite to scene "Harbor" (#{scene.scene_number})',
                    told[0],
                )
                self.assertEqual("can no longer read it" in told[0], reads)
                scene.close()

    def test_offline_target_is_not_told(self):
        scene = self.private()
        inbox = self.inbox(self.char2)
        self.scene_cmd("/uninvite Char2", self.runner)
        self.assertEqual(_texts(inbox), [])
        self.assertEqual(self.row(scene, self.char2).role, OBSERVER)

    def test_ambiguous_name_is_refused(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        for key in ("Kara", "Karl"):
            self.new_character(key)
            self.scene_cmd(f"/invite {key}", self.runner)
        text = self.scene_cmd("/uninvite Kar", self.runner)
        self.assertIn("More than one invited character matches 'Kar': ", text)
        self.assertEqual(scene.participants.filter(is_invited=True).count(), 2)

    def test_dbref_outside_the_scene_is_not_a_target(self):
        scene = self.private()
        stranger = self.new_character("Stranger")
        text = self.scene_cmd(f"/uninvite #{stranger.pk}", self.runner)
        self.assertIn(f"#{stranger.pk} isn't invited to this scene.", text)
        self.assertIsNone(self.row(scene, stranger))

        # A Builder can search by #dbref anywhere; a staff stranger outside the
        # scene still isn't a candidate.
        staff_stranger = self.new_character("Warden")
        staff_stranger.permissions.add("Builder")
        self.assertTrue(is_scene_staff(staff_stranger))
        text = self.scene_cmd(f"/uninvite #{staff_stranger.pk}", self.char1)
        self.assertIn(f"#{staff_stranger.pk} isn't invited to this scene.", text)
        self.assertNotIn("is staff", text)

    def test_uninvite_without_a_name_shows_usage(self):
        scene = self.private()
        self.assertIn(
            "Usage: +scene/uninvite <character>", self.scene_cmd("/uninvite", self.runner)
        )
        self.assertTrue(self.row(scene, self.char2).is_invited)

    def test_uninvite_ignores_search_locks(self):
        scene = self.private()
        self.char2.locks.add("search:false()")
        self.scene_cmd("/uninvite Char2", self.runner)
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (OBSERVER, False))

    def test_switches_one_at_a_time_and_publish_is_gone(self):
        scene = self.private()
        before = self.snapshot(scene, self.char2)
        for args in ("/uninvite/invite Char2", "/invite/uninvite Char2", "/publish/uninvite Char2"):
            with self.subTest(args=args):
                self.assertIn("Use one switch at a time", self.scene_cmd(args, self.runner))
                self.assertEqual(self.snapshot(scene, self.char2), before)
        for args in ("/publish", "/PUBLISH", "/pub"):
            with self.subTest(args=args):
                self.assertIn("Unknown or ambiguous switch", self.scene_cmd(args, self.runner))
                self.assertEqual(self.snapshot(scene, self.char2), before)
        self.assertFalse(hasattr(CmdScene, "_publish"))
        self.assertIn("is no longer invited", self.scene_cmd("/un Char2", self.runner))

    def test_log_list_drops_the_scene_after_uninvite(self):
        for privacy in PRIVATE_TIERS:
            with self.subTest(privacy=privacy):
                scene = self.private(privacy)
                register_room_entry(self.room1, self.char2)
                capture_to_scene(self.char2, "poses.")
                self.assertIn(scene.title, self.call(CmdLog(), "", caller=self.char2))
                self.scene_cmd("/uninvite Char2", self.runner)
                self.assertIn(
                    "You haven't participated", self.call(CmdLog(), "", caller=self.char2)
                )
                scene.close()

    # --- D4: a participant row without an invite ---------------------------

    def leftover(self, privacy):
        """A public scene where char2 posed, then turned *privacy* without the switch's invites."""
        scene = self.open_scene()
        capture_to_scene(self.char2, "poses in public.")
        Scene.objects.filter(pk=scene.pk).update(privacy=privacy)
        scene.refresh_from_db()
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (PARTICIPANT, False))
        return scene

    def test_leftover_participant_can_be_uninvited(self):
        for privacy in PRIVATE_TIERS:
            with self.subTest(privacy=privacy):
                scene = self.leftover(privacy)
                self.bring_online(self.runner)
                runner_inbox = self.inbox(self.runner)
                actor_inbox = self.inbox(self.char2)
                text = self.scene_cmd("/uninvite Char2", self.runner)
                self.assertIn(
                    'Char2 is no longer a participant in "Harbor" and is observing now.', text
                )
                row = self.row(scene, self.char2)
                self.assertEqual((row.role, row.is_invited, row.pose_count), (OBSERVER, False, 1))
                self.assertIsNotNone(row.runner_notified_at)
                for content in ("tries again.", "and again."):
                    entry = capture_to_scene(self.char2, content)
                    self.assertTrue(entry.seat_refused)
                    row = self.row(scene, self.char2)
                    self.assertEqual(
                        (row.role, row.is_invited, row.pose_count), (OBSERVER, False, 1)
                    )
                self.assertEqual(len([t for t in _texts(actor_inbox) if WARNING in t]), 2)
                self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])
                if privacy == Scene.Privacy.VIEW_PRIVATE:
                    self.assertFalse(can_view_scene(scene, self.char2.pk))
                self.go_offline(self.runner)
                scene.close()

    def test_leftover_target_is_told_it_was_removed(self):
        scene = self.leftover(Scene.Privacy.VIEW_PRIVATE)
        self.char2.sessions.count = lambda: 1
        self.addCleanup(lambda: self.char2.sessions.__dict__.pop("count", None))
        inbox = self.inbox(self.char2)
        self.scene_cmd("/uninvite Char2", self.runner)
        told = _texts(inbox)
        self.assertEqual(len(told), 1)
        self.assertIn(
            f'Runner has removed you from the participants of scene "Harbor" (#{scene.scene_number})',
            told[0],
        )
        self.assertNotIn("can no longer read it", told[0])

    def test_leftover_creator_and_staff_rows_are_still_refused(self):
        scene = self.leftover(Scene.Privacy.POSE_PRIVATE)
        capture_to_scene(self.char1, "staff poses.")
        staff = self.char1.key
        for target, message in (
            ("Runner", "Runner opened this scene"),
            (staff, f"{staff} is staff"),
        ):
            with self.subTest(target=target):
                self.assertIn(message, self.scene_cmd(f"/uninvite {target}", self.runner))
        for character in (self.runner, self.char1):
            row = self.row(scene, character)
            self.assertEqual((row.role, row.is_invited), (PARTICIPANT, False))
        # The manager's own defence, whatever the caller checked.
        self.assertIsNone(SceneParticipant.objects.revoke(scene, self.runner))
        self.assertIsNone(SceneParticipant.objects.revoke(scene, self.char1))
        self.scene_cmd(f"/invite {staff}", self.runner)
        self.assertIsNone(SceneParticipant.objects.revoke(scene, self.char1))
        row = self.row(scene, self.char1)
        self.assertEqual((row.role, row.is_invited), (PARTICIPANT, True))
        self.assertEqual(self.row(scene, self.runner).role, PARTICIPANT)

    def test_uninvite_racing_a_leftover_repair(self):
        scene = self.leftover(Scene.Privacy.POSE_PRIVATE)
        original = Scene.has_standing_seat

        def racing(scene_obj, character, **kwargs):
            if character == self.char2:
                SceneParticipant.objects.revoke(scene_obj, character)
                return False
            return original(scene_obj, character, **kwargs)

        with patch.object(Scene, "has_standing_seat", racing):
            entry = capture_to_scene(self.char2, "poses.")
        self.assertTrue(entry.seat_refused)
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited, row.pose_count), (OBSERVER, False, 1))
        scene.close()

        # The other order: the repair lands first, then the uninvite demotes it.
        scene = self.leftover(Scene.Privacy.POSE_PRIVATE)
        self.assertFalse(capture_to_scene(self.char2, "poses.").seat_refused)
        self.assertTrue(self.row(scene, self.char2).is_invited)
        self.assertIn("is no longer invited", self.scene_cmd("/uninvite Char2", self.runner))
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (OBSERVER, False))

    def test_observer_without_invite_is_not_a_target(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        register_room_entry(self.room1, self.char2)
        text = self.scene_cmd("/uninvite Char2", self.runner)
        self.assertIn("Char2 isn't invited to this scene.", text)
        row = self.row(scene, self.char2)
        self.assertEqual(
            (row.role, row.is_invited, row.runner_notified_at), (OBSERVER, False, None)
        )


class TestAfterUninvite(SeatTestBase):
    def invited(self, privacy=Scene.Privacy.POSE_PRIVATE):
        scene = self.open_scene(privacy)
        self.scene_cmd("/invite Char2", self.runner)
        return scene

    def test_revoked_invitee_follows_the_uninvited_policy_after_reentry(self):
        for privacy in PRIVATE_TIERS:
            with self.subTest(privacy=privacy):
                scene = self.invited(privacy)
                self.bring_online(self.runner)
                runner_inbox = self.inbox(self.runner)
                capture_to_scene(self.char2, "poses while invited.")
                self.scene_cmd("/uninvite Char2", self.runner)
                self.char2.move_to(self.room2, quiet=True)
                self.row(scene, self.char2).leave()
                actor_inbox = self.inbox(self.char2)
                register_room_entry(self.room1, self.char2)
                self.assertTrue(any(ARRIVAL in t for t in _texts(actor_inbox)))
                self.char2.location = self.room1
                for content in ("tries again.", "and again."):
                    entry = capture_to_scene(self.char2, content)
                    self.assertTrue(entry.seat_refused)
                row = self.assertRow(scene, self.char2, OBSERVER, pose_count=1)
                self.assertFalse(row.is_invited)
                self.assertEqual(len([t for t in _texts(actor_inbox) if WARNING in t]), 2)
                self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])
                self.go_offline(self.runner)
                scene.close()

    def test_reinvite_restores_the_seat(self):
        scene = self.invited(Scene.Privacy.VIEW_PRIVATE)
        capture_to_scene(self.char2, "poses.")
        pk = self.row(scene, self.char2).pk
        self.scene_cmd("/uninvite Char2", self.runner)
        self.assertFalse(can_view_scene(scene, self.char2.pk))
        self.scene_cmd("/invite Char2", self.runner)
        row = self.row(scene, self.char2)
        self.assertEqual((row.pk, row.role, row.is_invited), (pk, PARTICIPANT, True))
        self.assertTrue(can_view_scene(scene, self.char2.pk))
        capture_to_scene(self.char2, "poses again.")
        self.assertRow(scene, self.char2, PARTICIPANT, pose_count=2)

    def _observer_with_invite(self, scene):
        """char2 as an observer that holds an invite (an invite that landed after a demotion)."""
        register_room_entry(self.room1, self.char2)
        SceneParticipant.objects.filter(scene=scene, character=self.char2).update(is_invited=True)

    def test_uninvite_racing_a_pose_or_arrival_never_reseats(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        self._observer_with_invite(scene)
        with _race_first_seat(_revoke):
            entry = capture_to_scene(self.char2, "poses.")
        self.assertTrue(entry.seat_refused)
        row = self.assertRow(scene, self.char2, OBSERVER)
        self.assertFalse(row.is_invited)
        self.assertTrue(capture_to_scene(self.char2, "poses again.").seat_refused)
        self.assertEqual(self.row(scene, self.char2).role, OBSERVER)
        scene.close()

        with self.subTest(path="arrival"):
            scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
            self._observer_with_invite(scene)
            self.row(scene, self.char2).leave()
            with _race_first_seat(_revoke):
                register_room_entry(self.room1, self.char2)
            row = self.row(scene, self.char2)
            self.assertEqual((row.role, row.is_invited, row.is_active), (OBSERVER, False, True))
            self.assertTrue(capture_to_scene(self.char2, "poses.").seat_refused)
            self.assertEqual(self.row(scene, self.char2).role, OBSERVER)

    def test_uninvite_racing_an_invite_ends_consistent(self):
        # The stored row is read directly: an arrival or a pose would reseat
        # an invited observer and hide the half state the race could leave.
        consistent = {(PARTICIPANT, True), (OBSERVER, False)}

        def end_state(scene):
            row = self.row(scene, self.char2)
            return (row.role, row.is_invited)

        with self.subTest(revoke="before the invite"):
            scene = self.open_scene(Scene.Privacy.VIEW_PRIVATE)
            register_room_entry(self.room1, self.char2)
            with _race_first_call("invite", _revoke):
                self.scene_cmd("/invite Char2", self.runner)
            self.assertIn(end_state(scene), consistent)
            scene.close()

        with self.subTest(revoke="just before the invite is written"):
            scene = self.open_scene(Scene.Privacy.VIEW_PRIVATE)
            register_room_entry(self.room1, self.char2)
            orig = SceneParticipant.save
            fired = []

            def save(row, *args, **kwargs):
                fields = kwargs.get("update_fields") or ()
                if not fired and "is_invited" in fields and row.is_invited:
                    fired.append(True)
                    SceneParticipant.objects.revoke(scene, self.char2)
                return orig(row, *args, **kwargs)

            with patch.object(SceneParticipant, "save", save):
                self.scene_cmd("/invite Char2", self.runner)
            self.assertTrue(fired)
            self.assertIn(end_state(scene), consistent)
            self.assertEqual(
                can_view_scene(scene, self.char2.pk), end_state(scene) == (PARTICIPANT, True)
            )

    def test_invite_writes_the_seat_and_the_invite_in_one_save(self):
        scene = self.open_scene(Scene.Privacy.VIEW_PRIVATE)
        register_room_entry(self.room1, self.char2)
        orig = SceneParticipant.save
        with (
            CaptureQueriesContext(connection) as ctx,
            patch.object(SceneParticipant, "save", autospec=True, side_effect=orig) as spy,
        ):
            row, change = SceneParticipant.objects.invite(scene, self.char2)
        self.assertEqual((row.role, row.is_invited, change), (PARTICIPANT, True, "seated"))
        self.assertEqual(
            [set(c.kwargs.get("update_fields") or ()) for c in spy.call_args_list],
            [{"role", "is_invited"}],
        )
        role_updates = [
            q["sql"]
            for q in ctx.captured_queries
            if q["sql"].lstrip().upper().startswith("UPDATE")
            and "evennia_scenes_sceneparticipant" in q["sql"]
            and '"role"' in q["sql"]
            and '"is_invited"' not in q["sql"]
        ]
        self.assertEqual(role_updates, [])

    def test_privacy_switch_skips_a_participant_uninvited_meanwhile(self):
        scene = self.open_scene()
        capture_to_scene(self.char2, "poses in public.")
        self.assertRow(scene, self.char2, PARTICIPANT, pose_count=1)
        # The uninvite lands after the switch picked its rows and before it
        # invites them.
        with _race_first_call("invite", _revoke):
            text = self.scene_cmd("/privacy view-private", self.runner)
        scene.refresh_from_db()
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (OBSERVER, False))
        self.assertFalse(can_view_scene(scene, self.char2.pk))
        self.assertNotIn("Invited the scene's participants", text)
        self.assertTrue(capture_to_scene(self.char2, "poses again.").seat_refused)

    def test_revoke_is_one_guarded_save(self):
        scene = self.invited()
        orig = SceneParticipant.save
        with patch.object(SceneParticipant, "save", autospec=True, side_effect=orig) as spy:
            row = SceneParticipant.objects.revoke(scene, self.char2)
        self.assertIsNotNone(row)
        self.assertTrue(row.had_invite)
        guarded = [
            c
            for c in spy.call_args_list
            if {"is_invited", "role"} <= set(c.kwargs.get("update_fields") or ())
        ]
        self.assertEqual(len(guarded), 1)
        self.assertEqual(spy.call_count, 1)

    def test_join_racing_an_uninvite_is_refused(self):
        scene = self.invited()
        register_room_entry(self.room1, self.char2)
        self.scene_cmd("/leave", self.char2)
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited, row.is_active), (PARTICIPANT, True, False))
        room_inbox = Mock()
        with _race_first_seat(_revoke), patch.object(type(self.room1), "msg_contents", room_inbox):
            text = self.scene_cmd("/join", self.char2)
        self.assertIn("This scene is invite-only", text)
        self.assertNotIn("joined the scene", str(room_inbox.call_args_list))
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited), (OBSERVER, False))

    def test_by_invite_seat_never_creates_a_participant(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        row, change = SceneParticipant.objects.seat(scene, self.char2, by_invite=True)
        self.assertEqual((row.role, change, row.is_invited), (OBSERVER, None, False))
        self.assertEqual(self.row(scene, self.char2).role, OBSERVER)
        scene.close()

        # An existing observer that left: presence is recorded, but no "rejoined".
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        register_room_entry(self.room1, self.char2)
        self.row(scene, self.char2).leave()
        row, change = SceneParticipant.objects.seat(scene, self.char2, by_invite=True)
        self.assertEqual((row.role, change, row.is_active), (OBSERVER, None, True))
        self.assertFalse(self.row(scene, self.char2).is_invited)

    def test_seat_decision_and_revoke_enter_the_producer_unit_before_reading_the_row(self):
        import evennia_links.topics as links_topics

        real = links_topics.producer_unit

        def leftover_pose():
            scene = self.open_scene()
            capture_to_scene(self.char2, "poses in public.")
            Scene.objects.filter(pk=scene.pk).update(privacy=Scene.Privacy.POSE_PRIVATE)
            return lambda: capture_to_scene(self.char2, "poses again.")

        def invitee_pose():
            self.invited()
            return lambda: capture_to_scene(self.char2, "poses.")

        def direct_revoke():
            scene = self.invited()
            return lambda: SceneParticipant.objects.revoke(scene, self.char2)

        def invite_command():
            self.open_scene(Scene.Privacy.VIEW_PRIVATE)
            register_room_entry(self.room1, self.char2)
            return lambda: self.scene_cmd("/invite Char2", self.runner)

        def privacy_switch():
            self.open_scene()
            capture_to_scene(self.char2, "poses in public.")
            return lambda: self.scene_cmd("/privacy view-private", self.runner)

        def join_command():
            self.invited()
            register_room_entry(self.room1, self.char2)
            self.scene_cmd("/leave", self.char2)
            return lambda: self.scene_cmd("/join", self.char2)

        def invited_arrival():
            scene = self.invited()
            register_room_entry(self.room1, self.char2)
            self.row(scene, self.char2).leave()
            return lambda: register_room_entry(self.room1, self.char2)

        # These paths may read rows before the unit (an early refusal or the
        # privacy switch's selection), but every write comes after it and the
        # decision is taken on the locked row.
        prior_reads = {"invite", "privacy", "join", "arrival"}
        for name, prepare in (
            ("leftover", leftover_pose),
            ("invitee", invitee_pose),
            ("revoke", direct_revoke),
            ("invite", invite_command),
            ("privacy", privacy_switch),
            ("join", join_command),
            ("arrival", invited_arrival),
        ):
            with self.subTest(path=name):
                run = prepare()
                with CaptureQueriesContext(connection) as ctx:
                    marks = []

                    @contextmanager
                    def spy(using, ctx=ctx, marks=marks):
                        marks.append(len(ctx.captured_queries))
                        with real(using):
                            yield

                    with patch.object(links_topics, "producer_unit", spy):
                        run()
                self.assertTrue(marks)
                before = [
                    q["sql"].lstrip().upper()
                    for q in ctx.captured_queries[: marks[0]]
                    if "evennia_scenes_sceneparticipant" in q["sql"]
                ]
                if name in prior_reads:
                    self.assertFalse([q for q in before if not q.startswith("SELECT")], before)
                else:
                    self.assertEqual(before, [])
                # Inside the unit the row's writer is taken before it is read.
                first = next(
                    q["sql"]
                    for q in ctx.captured_queries[marks[0] :]
                    if "evennia_scenes_sceneparticipant" in q["sql"]
                )
                self.assertTrue(first.lstrip().upper().startswith("UPDATE"), first)
                Scene.objects.filter(room=self.room1).update(status=Scene.Status.CLOSED)
                self.room1.active_scene_id = None


class TestLeftoverParticipantRepair(SeatTestBase):
    """D2: a participant row without an invite in a private scene is invited by its next IC action."""

    def leftover(self, privacy):
        scene = self.open_scene()
        capture_to_scene(self.char2, "poses in public.")
        Scene.objects.filter(pk=scene.pk).update(privacy=privacy)
        scene.refresh_from_db()
        return scene

    def test_leftover_row_is_invited_on_its_next_ic_action(self):
        for privacy in PRIVATE_TIERS:
            with self.subTest(privacy=privacy):
                scene = self.leftover(privacy)
                self.bring_online(self.runner)
                runner_inbox = self.inbox(self.runner)
                actor_inbox = self.inbox(self.char2)
                capture_to_scene(self.char2, "brb", log_type="ooc")
                self.assertFalse(self.row(scene, self.char2).is_invited)
                orig = SceneParticipant.save
                with patch.object(SceneParticipant, "save", autospec=True, side_effect=orig) as spy:
                    entry = capture_to_scene(self.char2, "poses in private.")
                self.assertFalse(entry.seat_refused)
                row = self.assertRow(scene, self.char2, PARTICIPANT, pose_count=2)
                self.assertTrue(row.is_invited)
                self.assertTrue(
                    any(
                        "is_invited" in (c.kwargs.get("update_fields") or ())
                        for c in spy.call_args_list
                    )
                )
                self.assertEqual([t for t in _texts(actor_inbox) if WARNING in t], [])
                self.assertEqual([t for t in _texts(runner_inbox) if NOTICE in t], [])
                self.go_offline(self.runner)
                scene.close()
        with self.subTest(privacy="future_private"):
            scene = self.leftover("future_private")
            entry = capture_to_scene(self.char2, "poses.")
            self.assertTrue(entry.seat_refused)
            row = self.assertRow(scene, self.char2, PARTICIPANT, pose_count=1)
            self.assertFalse(row.is_invited)

    def test_repair_skips_observers_and_revoked_rows(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        register_room_entry(self.room1, self.char2)
        guest = self.new_character("Guest")
        self.scene_cmd("/invite Guest", self.runner)
        capture_to_scene(guest, "poses.")
        self.scene_cmd("/uninvite Guest", self.runner)
        for actor, count in ((self.char2, 0), (guest, 1)):
            with self.subTest(actor=actor.key):
                inbox = self.inbox(actor)
                for content in ("poses.", "poses again."):
                    self.assertTrue(capture_to_scene(actor, content).seat_refused)
                row = self.assertRow(scene, actor, OBSERVER, pose_count=count)
                self.assertFalse(row.is_invited)
                self.assertEqual(len([t for t in _texts(inbox) if WARNING in t]), 2)

    def test_npc_vouched_action_is_unchanged(self):
        scene = self.open_scene(Scene.Privacy.POSE_PRIVATE)
        npc = self.new_character("Guard")
        self.scene_cmd("/invite Guard", self.runner)
        self.scene_cmd("/uninvite Guard", self.runner)
        inbox = self.inbox(npc)
        orig = SceneParticipant.save
        with patch.object(SceneParticipant, "save", autospec=True, side_effect=orig) as spy:
            entry = capture_to_scene(npc, "stands watch.", seated=True)
        self.assertFalse(entry.seat_refused)
        row = self.assertRow(scene, npc, PARTICIPANT, pose_count=1)
        self.assertFalse(row.is_invited)
        self.assertFalse(
            any("is_invited" in (c.kwargs.get("update_fields") or ()) for c in spy.call_args_list)
        )
        self.assertEqual(_texts(inbox), [])

    def test_room_events_and_authorless_entries_do_not_repair(self):
        scene = self.leftover(Scene.Privacy.POSE_PRIVATE)
        capture_room_event(self.room1, self.char2, "<EVENT> sparks fly.")
        LogEntry.create_entry(scene, None, "The bell tolls.", log_type="pose")
        row = self.row(scene, self.char2)
        self.assertEqual((row.role, row.is_invited, row.pose_count), (PARTICIPANT, False, 1))


# The access matrix's classification: every reader switch and route is named
# here, so a new one fails the guard until it is classified.
_LOG_GATED = frozenset({"", "ic", "ooc", "all", "history", "diff"})
_WEB_ROUTES = MappingProxyType(
    {
        "scene-detail": ("scene-detail", "scene-detail ?poll=1"),
        "log-history": ("log-history",),
        "log-diff": ("log-diff",),
        "log-edit": ("log-edit GET", "log-edit POST"),
    }
)
_WEB_LISTS = frozenset({"scene-list", "scene-live-list"})
_API_ROUTES = frozenset({"api-root", "api-scene-list", "api-scene-detail", "api-scene-log"})
_EDIT_SURFACES = frozenset({"+log/edit", "log-edit GET", "log-edit POST"})


@override_settings(ROOT_URLCONF=__name__)
class TestUninviteAccessMatrix(SeatTestBase):
    """Every game and web reader of a scene, before and after ``+scene/uninvite``.

    A surface is True only when a token that only a reader sees is present,
    and False only when the token is absent and that surface's own refusal is
    there, so a broken page can't pass as a refusal.

    Not gated, by design: the bare ``+scene`` brief while a scene runs in your
    room (presence-based, since #274) and ``+scene/desc`` (owner-only, and an
    owner can't be uninvited).
    """

    POSE = "Runner unrolls the map."
    OOC = "ooc chatter about snacks"
    TITLE = "Midnight Accord"
    OLD = "Old text"

    def build(self, privacy):
        from evennia.utils.create import create_account

        scene = self.open_scene(privacy, title=self.TITLE)
        self.scene = scene
        guest = self.new_character("Guest")
        for name in ("Char2", "Guest"):
            self.scene_cmd(f"/invite {name}", self.runner)
        register_room_entry(self.room1, self.char2)
        register_room_entry(self.room1, guest)
        entries = {
            "runner": capture_to_scene(self.runner, self.POSE),
            "char2": capture_to_scene(self.char2, "Char2 signs the accord."),
            "guest": capture_to_scene(guest, "Guest seals it."),
            "char1": capture_to_scene(self.char1, "Staff watches."),
        }
        self.assertFalse(any(e.seat_refused for e in entries.values()))
        capture_to_scene(self.runner, self.OOC, log_type="ooc")
        # In game a non-staff reader sees only their own edits, so every viewer
        # reads the history of their own entry.
        for entry in entries.values():
            LogEntryVersion.create_version(parent=entry, content=self.OLD, editor=entry.author)

        self.account2.characters.add(self.char2)
        accounts = {"char2": self.account2}
        for key in ("guest", "runner"):
            accounts[key] = create_account(f"{key}acct", f"{key}@example.com", "testpassword")
        accounts["guest"].characters.add(guest)
        accounts["runner"].characters.add(self.runner)
        chars = {"char2": self.char2, "guest": guest, "runner": self.runner, "char1": self.char1}
        for key in ("char2", "guest"):
            self.assertFalse(is_scene_staff(chars[key]))
        self.viewers = {
            key: SimpleNamespace(
                key=key, char=chars[key], account=accounts.get(key), entry=entries[key]
            )
            for key in chars
        }
        self.viewers["char1"].account = None  # in game only; web staff is tested elsewhere
        return scene

    # --- reading helpers --------------------------------------------------

    def decide(self, name, text, token, refusal):
        if token in text:
            return True
        if refusal is not None:
            self.assertIn(refusal, text, f"{name}: neither the reader token nor the refusal")
        return False

    def web(self, viewer, view, *, method="get", data=None, **kwargs):
        """Render *view* for *viewer*; return its text, or None when refused."""
        request = getattr(RequestFactory(), method)("/", data or {})
        user = viewer.account if viewer.account is not None else AnonymousUser()
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        try:
            if viewer.account is None:
                response = view.as_view()(request, **kwargs)
            else:
                with patch.object(user, "get_all_puppets", return_value=[viewer.char]):
                    response = view.as_view()(request, **kwargs)
            if hasattr(response, "render"):
                response.render()
        except (PermissionDenied, Http404):
            return None
        return response

    def web_text(self, name, viewer, token, view, **kwargs):
        response = self.web(viewer, view, **kwargs)
        if response is None:
            return False
        return self.decide(name, response.content.decode(), token, None) or self.fail(
            f"{name}: rendered without the reader token"
        )

    def game(self, name, viewer, cmd, args, token, refusal):
        text = self.call(cmd(), args, caller=viewer.char)
        return self.decide(name, text, token, refusal)

    def surfaces(self):
        from evennia_scenes.integrations.topics import render
        from evennia_scenes.views import (
            LogEntryDiffView,
            LogEntryEditView,
            LogEntryHistoryView,
            SceneDetailView,
        )

        scene = self.scene
        n = scene.scene_number
        private = "That scene is private."

        def missing(entry_id):
            return f"No log entry found with ID #{entry_id}."

        def log_edit_post(viewer):
            entry = viewer.entry
            before = LogEntryVersion.objects.filter(parent=entry).count()
            response = self.web(
                viewer,
                LogEntryEditView,
                method="post",
                data={"content": f"{entry.content} (edited)"},
                pk=scene.pk,
                entry_id=entry.pk,
            )
            after = LogEntryVersion.objects.filter(parent=entry).count()
            if response is None:
                self.assertEqual(after, before)
                return False
            self.assertEqual(after, before + 1, "edit POST was not refused but saved nothing")
            return True

        def game_edit(viewer):
            entry_id = viewer.entry.pk
            char = viewer.char
            text = self.call(CmdLog(), f"/edit {entry_id}", caller=char)
            opened = char.attributes.get("links_editing_context") is not None
            editor = getattr(char.ndb, "_eveditor", None)
            if editor:
                editor.quit()
            char.attributes.remove("links_editing_context")
            if not opened:
                self.assertIn(missing(entry_id), text)
            return opened

        def room_list(viewer):
            self.room1.active_scene_id = None
            try:
                text = self.call(CmdScene(), "", caller=viewer.char)
            finally:
                self.room1.active_scene_id = scene.pk
            return self.TITLE in text

        return {
            # web
            "scene-detail": lambda v: self.web_text(
                "scene-detail", v, self.POSE, SceneDetailView, pk=scene.pk
            ),
            "scene-detail ?poll=1": lambda v: self.web_text(
                "poll", v, self.POSE, SceneDetailView, data={"poll": "1"}, pk=scene.pk
            ),
            "log-history": lambda v: self.web_text(
                "log-history", v, self.OLD, LogEntryHistoryView, pk=scene.pk, entry_id=v.entry.pk
            ),
            "log-diff": lambda v: self.web_text(
                "log-diff",
                v,
                self.OLD,
                LogEntryDiffView,
                pk=scene.pk,
                entry_id=v.entry.pk,
                version_number=1,
            ),
            "log-edit GET": lambda v: self.web_text(
                "log-edit GET",
                v,
                v.entry.content,
                LogEntryEditView,
                pk=scene.pk,
                entry_id=v.entry.pk,
            ),
            "log-edit POST": log_edit_post,
            # game
            "+scene/info": lambda v: self.game(
                "+scene/info", v, CmdScene, f"/info {n}", self.TITLE, private
            ),
            "+scene (room list)": room_list,
            "+log <n>": lambda v: self.game("+log <n>", v, CmdLog, f"{n}", self.POSE, private),
            "+log/ic": lambda v: self.game("+log/ic", v, CmdLog, f"/ic {n}", self.POSE, private),
            "+log/ooc": lambda v: self.game("+log/ooc", v, CmdLog, f"/ooc {n}", self.OOC, private),
            "+log/all": lambda v: self.game("+log/all", v, CmdLog, f"/all {n}", self.POSE, private),
            "+log/history": lambda v: self.game(
                "+log/history", v, CmdLog, f"/history {v.entry.pk}", "v1", missing(v.entry.pk)
            ),
            "+log/diff": lambda v: self.game(
                "+log/diff", v, CmdLog, f"/diff {v.entry.pk}=1", self.OLD, missing(v.entry.pk)
            ),
            "+log/edit": game_edit,
            "+log (list)": lambda v: self.TITLE in self.call(CmdLog(), "", caller=v.char),
            # Topics
            "topics": lambda v: render(Scene, scene, SimpleNamespace(character=v.char)) is not None,
        }

    def evaluate(self, viewer, names):
        surfaces = self.surfaces()
        return {name: surfaces[name](viewer) for name in names}

    def game_names(self, surfaces):
        return {name for name in surfaces if name.startswith("+") or name == "topics"}

    def api(self, viewer, action, **query):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_scenes.api.views import SceneViewSet

        request = APIRequestFactory().get("/", query)
        if viewer.account is not None:
            force_authenticate(request, user=viewer.account)
        kwargs = {} if action == "list" else {"pk": self.scene.pk}
        return SceneViewSet.as_view({"get": action})(request, **kwargs)

    def listed_on_the_web(self, viewer):
        from evennia_scenes.views import SceneListView, SceneLiveListView

        found = []
        for view in (SceneListView, SceneLiveListView):
            response = self.web(viewer, view)
            found.append(self.scene.pk in {s.pk for s in response.context_data["scenes"]})
        return found

    # --- guards -----------------------------------------------------------

    def test_every_reader_is_classified(self):
        import evennia_scenes.api.urls as api_urls
        import evennia_scenes.urls as scene_urls

        self.build(Scene.Privacy.VIEW_PRIVATE)
        surfaces = self.surfaces()
        self.assertTrue(surfaces)
        owner_only = {"open", "close", "resume", "title", "desc", "privacy", "invite", "uninvite"}
        self.assertEqual(
            set(CmdScene.switch_options) | {""},
            {"info"} | {""} | owner_only | {"join", "leave"},
        )
        self.assertEqual(set(CmdLog.switch_options) | {""}, _LOG_GATED | {"edit"} | {"rollback"})
        required = (
            {"+scene/info"}
            | {"+log <n>", "+log (list)"}
            | {f"+log/{s}" for s in _LOG_GATED - {""}}
            | {"+log/edit"}
        )
        self.assertLessEqual(required, surfaces.keys())
        self.assertEqual({p.name for p in scene_urls.urlpatterns}, set(_WEB_ROUTES) | _WEB_LISTS)
        for route, names in _WEB_ROUTES.items():
            self.assertTrue(names and set(names) <= surfaces.keys(), route)
        self.assertEqual(
            {p.name for p in api_urls.urlpatterns if getattr(p, "name", None)}, _API_ROUTES
        )

    def test_view_private_access_before_and_after_uninvite(self):
        self.build(Scene.Privacy.VIEW_PRIVATE)
        names = list(self.surfaces())
        char2 = self.viewers["char2"]

        def api_hidden():
            listed = self.api(char2, "list", status="active")
            self.assertEqual(listed.status_code, 200)
            self.assertNotIn(self.scene.pk, {row["id"] for row in listed.data["results"]})
            self.assertEqual(self.api(char2, "retrieve").status_code, 404)
            self.assertEqual(self.api(char2, "log").status_code, 404)

        self.assertEqual(self.evaluate(char2, names), dict.fromkeys(names, True))
        self.assertEqual(self.listed_on_the_web(char2), [False, False])
        api_hidden()

        self.assertIn("is no longer invited", self.scene_cmd("/uninvite Char2", self.runner))

        self.assertEqual(self.evaluate(char2, names), dict.fromkeys(names, False))
        self.assertEqual(self.listed_on_the_web(char2), [False, False])
        api_hidden()
        for key in ("guest", "runner"):
            with self.subTest(viewer=key):
                self.assertEqual(
                    self.evaluate(self.viewers[key], names), dict.fromkeys(names, True)
                )
        game = self.game_names(names)
        self.assertEqual(self.evaluate(self.viewers["char1"], game), dict.fromkeys(game, True))

    def test_pose_private_log_stays_readable_after_uninvite(self):
        self.build(Scene.Privacy.POSE_PRIVATE)
        # +log (list) lists seated scenes; test_log_list_drops_the_scene_after_uninvite covers it.
        names = [name for name in self.surfaces() if name != "+log (list)"]
        char2 = self.viewers["char2"]
        anonymous = SimpleNamespace(
            key="anonymous", char=None, account=None, entry=self.viewers["runner"].entry
        )
        web_reads = ["scene-detail", "scene-detail ?poll=1", "log-history", "log-diff"]

        def api_readable():
            listed = self.api(char2, "list", status="active")
            self.assertIn(self.scene.pk, {row["id"] for row in listed.data["results"]})
            self.assertEqual(self.api(char2, "retrieve").status_code, 200)
            self.assertEqual(self.api(char2, "log").status_code, 200)
            self.assertEqual(self.api(anonymous, "list", status="active").status_code, 403)

        self.assertEqual(self.evaluate(char2, names), dict.fromkeys(names, True))
        api_readable()
        self.assertIn("is no longer invited", self.scene_cmd("/uninvite Char2", self.runner))
        self.assertEqual(self.row(self.scene, self.char2).role, OBSERVER)
        self.assertEqual(self.evaluate(char2, names), dict.fromkeys(names, True))
        self.assertLessEqual(_EDIT_SURFACES, set(names))  # D3: own edits still allowed
        self.assertEqual(self.evaluate(anonymous, web_reads), dict.fromkeys(web_reads, True))
        api_readable()
