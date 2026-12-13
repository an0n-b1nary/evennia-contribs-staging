# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Copied into a disposable host by ci_run_rptracker_tests.py.

The RP tracker's map overlays with evennia-maps, evennia-social and
evennia-scenes each really present or really absent, and evennia-maps without
the tracker. Nothing here mocks a partner's presence: each profile installs
a different set of contribs into a fresh environment.
"""

import sys
import time
from datetime import timedelta
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from unittest import skipIf, skipUnless

from django.apps import apps
from django.test import override_settings
from django.urls import include, path
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTest

TRACKER = apps.is_installed("evennia_rptracker")
MAPS = apps.is_installed("evennia_maps")
SOCIAL = apps.is_installed("evennia_social")
SCENES = apps.is_installed("evennia_scenes")

PARTNERS = {
    "evennia_maps": "evennia-maps",
    "evennia_social": "evennia-social",
    "evennia_scenes": "evennia-scenes",
    "evennia_rptracker": "evennia-rptracker",
}

urlpatterns = [path("api/v1/", include("evennia_maps.api.urls"))] if MAPS else []


class TestAbsenceIsReal(EvenniaTest):
    def test_each_partner_is_installed_or_physically_absent(self):
        for label, distribution in PARTNERS.items():
            with self.subTest(partner=label):
                installed = apps.is_installed(label)
                self.assertEqual(find_spec(label) is not None, installed)
                if not installed:
                    with self.assertRaises(PackageNotFoundError):
                        version(distribution)
                    self.assertFalse(any(name.startswith(label) for name in sys.modules))


class TrackerHost(EvenniaTest):
    """Two characters posing in room1 until both sessions activate."""

    def setUp(self):
        super().setUp()
        from evennia_rptracker import tracker

        self.tracker = tracker
        tracker._active_sessions.clear()
        self.addCleanup(tracker._active_sessions.clear)

    def roleplay(self):
        now = time.time()
        self.char1.last_pose_time = now
        self.char2.last_pose_time = now
        for character in (self.char2, self.char1, self.char1, self.char2):
            self.tracker.record_rp_activity(character, self.room1)
        from evennia_rptracker.models import RPSession

        sessions = RPSession.objects.filter(room=self.room1, status="active")
        self.assertEqual(sessions.count(), 2)
        return list(sessions)

    def recorded_session(self, **row):
        """A completed, findable two-hour session in room1, an hour ago."""
        from evennia_rptracker.models import RPSession, RPSessionPartner

        session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            status=RPSession.Status.COMPLETED,
            findable=True,
            **row,
        )
        now = timezone.now()
        RPSession.objects.filter(pk=session.pk).update(
            activated_at=now - timedelta(hours=3),
            last_activity_at=now - timedelta(hours=1),
            ended_at=now - timedelta(minutes=30),
        )
        RPSessionPartner.objects.create(
            session=session, partner=self.char2, partner_name=self.char2.key, findable=True
        )
        return session

    def overlays(self, *, staff):
        from evennia_maps.overlays import collect_overlays

        return collect_overlays([self.room1.pk, self.room2.pk], staff=staff)


@skipUnless(TRACKER, "tracker absent")
class TestTrackerWithoutOrWithMaps(TrackerHost):
    def test_recording_works_and_the_map_seam_follows_maps(self):
        sessions = self.roleplay()
        expected = True if SOCIAL else None
        for session in sessions:
            self.assertIs(session.findable, expected)
            self.assertEqual({partner.findable for partner in session.partners.all()}, {expected})
        if MAPS:
            from evennia_maps.signals import collect_tile_overlays

            uids = [entry[0][0] for entry in collect_tile_overlays.receivers]
            self.assertIn("evennia_rptracker.tile_overlays", uids)
        else:
            # ready() connected nothing and imported nothing from the map.
            self.assertFalse(any(name.startswith("evennia_maps") for name in sys.modules))
            self.assertIsNone(find_spec("evennia_maps"))


@skipUnless(TRACKER and MAPS, "needs the tracker and the map")
class TestTrackerOverlays(TrackerHost):
    @skipUnless(SOCIAL, "social absent")
    def test_players_see_rp_now_and_recorded_hours(self):
        self.roleplay()
        self.recorded_session()
        overlays = self.overlays(staff=False)
        self.assertEqual(overlays["rp_now"], {self.room1.pk: True})
        self.assertGreaterEqual(overlays["recent_rp_seconds"][self.room1.pk], 7200)

    @skipIf(SOCIAL, "social present")
    def test_without_social_players_get_no_tracked_rp_and_staff_get_all(self):
        self.roleplay()
        self.recorded_session()
        players = self.overlays(staff=False)
        self.assertEqual(players["rp_now"], {})
        self.assertNotIn("recent_rp_seconds", players)
        staff = self.overlays(staff=True)
        self.assertEqual(staff["rp_now"], {self.room1.pk: True})
        self.assertGreaterEqual(staff["recent_rp_seconds"][self.room1.pk], 7200)

    @skipUnless(SOCIAL, "social absent")
    def test_a_scene_link_hides_the_session_unless_its_scene_is_web_readable(self):
        from evennia_rptracker.models import RPSessionSceneLink

        session = self.recorded_session()
        if SCENES:
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(
                title="Private",
                room=self.room1,
                room_name=self.room1.key,
                creator=self.char1,
                privacy=Scene.Privacy.VIEW_PRIVATE,
            )
            scene_id = scene.pk
        else:
            # A link left from when Scenes was installed: no privacy to read,
            # so it fails closed.
            scene_id = 4242
        RPSessionSceneLink.objects.create(session=session, scene_id=scene_id)
        self.assertEqual(self.overlays(staff=False)["recent_rp_seconds"], {})
        self.assertIn(self.room1.pk, self.overlays(staff=True)["recent_rp_seconds"])
        if SCENES:
            Scene.objects.filter(pk=scene_id).update(privacy=Scene.Privacy.PUBLIC)
            self.assertIn(self.room1.pk, self.overlays(staff=False)["recent_rp_seconds"])

    @skipIf(SCENES, "scenes present")
    def test_without_scenes_the_scene_bridge_is_not_connected(self):
        from evennia_rptracker.signals import rp_activity_recorded

        self.roleplay()
        self.assertFalse(any(name.startswith("evennia_scenes") for name in sys.modules))
        self.assertNotIn("evennia_rptracker.bridges_scenes", sys.modules)
        receivers = [entry[1]() for entry in rp_activity_recorded.receivers]
        self.assertFalse(
            any(
                getattr(r, "__module__", "") == "evennia_rptracker.bridges_scenes"
                for r in receivers
            )
        )


@skipUnless(MAPS, "maps absent")
@override_settings(ROOT_URLCONF=__name__)
class TestTileFeed(EvenniaTest):
    """The real tile API: the RP fields with the tracker, the fallback without."""

    def test_the_feed_carries_the_rp_fields_or_their_fallback(self):
        from django.urls import reverse

        from evennia_maps.models import MapPlane, RoomTile

        plane = MapPlane.objects.create(name="Partner plane")
        RoomTile.objects.create(plane=plane, room=self.room1, room_name=self.room1.key, x=0, y=0)
        self.client.force_login(self.account2)
        response = self.client.get(reverse("api-plane-tiles", args=[plane.pk]))
        self.assertEqual(response.status_code, 200)
        tile = response.json()["results"][0]
        self.assertIs(tile["rp_now"], False)
        if TRACKER and SOCIAL:
            self.assertEqual(tile["recent_rp_seconds"], 0)
        else:
            # No provider answered a player's RP weight (no tracker, or the
            # tracker without Social): the map falls back to scenes.
            self.assertIsNone(tile["recent_rp_seconds"])
            self.assertEqual(tile["recent_scene_count"], 0)  # no scenes here

    def test_rp_inside_a_door_rolls_up_for_whoever_may_see_it(self):
        """Tracked RP inside a nested plane lights the door cell's ``inside``.

        Players see it only with Social (the tracker fails closed without
        it); staff see it whenever the tracker is installed.
        """
        from django.urls import reverse
        from evennia.utils import create

        from evennia_maps.models import MapPlane, RoomTile
        from evennia_maps.nesting import set_nesting

        street = MapPlane.objects.create(name="Partner street")
        door_room = create.create_object("evennia.objects.objects.DefaultRoom", key="Partner door")
        RoomTile.objects.create(plane=street, room=door_room, room_name=door_room.key, x=0, y=0)
        interior = MapPlane.objects.create(name="Partner interior")
        RoomTile.objects.create(plane=interior, room=self.room1, room_name=self.room1.key, x=0, y=0)
        set_nesting(interior, door_room)
        create.create_object(
            "evennia.objects.objects.DefaultExit",
            key="door",
            location=door_room,
            destination=self.room1,
        )
        if TRACKER:
            from evennia_rptracker import tracker

            tracker._active_sessions.clear()
            self.addCleanup(tracker._active_sessions.clear)
            now = time.time()
            self.char1.last_pose_time = now
            self.char2.last_pose_time = now
            for character in (self.char2, self.char1, self.char1, self.char2):
                tracker.record_rp_activity(character, self.room1)

        def door_tile(account):
            self.client.force_login(account)
            response = self.client.get(reverse("api-plane-tiles", args=[street.pk]))
            self.assertEqual(response.status_code, 200)
            return response.json()["results"][0]

        player = door_tile(self.account2)
        self.assertEqual([portal["direction"] for portal in player["portals"]], ["in"])
        self.assertIs(player["rp_now"], False)
        self.assertIs(player["inside"]["rp_now"], TRACKER and SOCIAL)
        self.assertIs(door_tile(self.account)["inside"]["rp_now"], TRACKER)
