# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
The map overlays: ``rp_now`` and ``recent_rp_seconds`` (``integrations/maps.py``).

The provider imports neither evennia_maps nor evennia_social, so these tests
call it directly. Player-side ``rp_now`` needs Social's presence rules; tests
that rely on them skip without it, and the rptracker-partners CI job checks
real absence.

EvenniaTest defaults: char1 and char2 start in room1.
"""

import copy
import time
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from evennia.utils import create
from evennia.utils.test_resources import EvenniaTest

from evennia_rptracker import tracker
from evennia_rptracker.integrations import maps as overlays
from evennia_rptracker.models import RPSession, RPSessionPartner, RPSessionSceneLink

_SOCIAL = apps.is_installed("evennia_social")
_SCENES = apps.is_installed("evennia_scenes")
_NOW = 1_800_000_000.0
_NO_PARTNER = object()


def _queried_room_policy(room, viewer=None):
    """A LINKS_ROOM_VISIBILITY policy costing a query per room, as Building's does."""
    from evennia.objects.models import ObjectDB

    ObjectDB.objects.filter(pk=room.pk).exists()
    return None


def _queried_room_policy_many(rooms, viewer=None):
    """Its batch form: one query for any number of rooms."""
    from evennia.objects.models import ObjectDB

    list(ObjectDB.objects.filter(pk__in=[room.pk for room in rooms]).values_list("pk"))
    return {room.pk: None for room in rooms}


_queried_room_policy.many = _queried_room_policy_many


class OverlayTestBase(EvenniaTest):
    def setUp(self):
        super().setUp()
        tracker._active_sessions.clear()
        self.addCleanup(tracker._active_sessions.clear)
        self.char3 = create.create_object(
            self.character_typeclass, key="Third", location=self.room1, home=self.room1
        )

    # -- helpers ----------------------------------------------------------

    def _row(self, character, room, *, status=RPSession.Status.ACTIVE, findable=True):
        return RPSession.objects.create(
            character=character,
            character_name=character.key,
            room=room,
            room_name=room.key,
            status=status,
            findable=findable,
            activated_at=timezone.now(),
        )

    def _posing(self, character, room=None, *, ago=60, status=RPSession.Status.ACTIVE, **row):
        """An activated session for ``character`` in ``room`` with a pose ``ago`` s back."""
        room = room or self.room1
        session = self._row(character, room, status=status, **row)
        tracker._active_sessions[character.pk] = {
            "status": "active",
            "session_id": session.pk,
            "room_id": room.pk,
            "started_at": _NOW - ago - 300,
            "last_pose_at": _NOW - ago,
            "pose_count": 4,
            "pending_pose_count": 0,
            "partner_pose_counts": {},
            "findable": True,
            "partner_findable": {},
        }
        return session

    def _provide(self, *, staff=False, viewer=None, room_ids=None):
        if room_ids is None:
            room_ids = [self.room1.pk, self.room2.pk]
        with patch("evennia_rptracker.tracker.time") as clock:
            clock.time.return_value = _NOW
            return overlays.provide(sender=None, room_ids=room_ids, staff=staff, viewer=viewer)

    def _rp_now(self, **kwargs):
        return self._provide(**kwargs)["rp_now"]

    def _hide(self, character):
        from evennia_social import presence

        presence.set_visibility(character, presence.UNFINDABLE)

    def _past(
        self,
        room=None,
        *,
        start,
        end,
        last=None,
        character=None,
        status=RPSession.Status.COMPLETED,
        findable=True,
        partner_findable=True,
        source=RPSession.Source.ROOM,
    ):
        """A recorded session from ``start`` to ``end`` (timedeltas before now)."""
        room = room or self.room1
        character = character or self.char1
        session = RPSession.objects.create(
            character=character,
            character_name=character.key,
            room=room,
            room_name=room.key,
            status=status,
            findable=findable,
            source_type=source,
        )
        now = timezone.now()
        RPSession.objects.filter(pk=session.pk).update(
            activated_at=None if start is None else now - start,
            ended_at=None if end is None else now - end,
            last_activity_at=None if last is None else now - last,
        )
        if partner_findable is not _NO_PARTNER:
            RPSessionPartner.objects.create(
                session=session, partner=self.char2, partner_name="", findable=partner_findable
            )
        return session

    def _seconds(self, *, staff=False):
        return self._provide(staff=staff).get("recent_rp_seconds")


@skipUnless(_SOCIAL, "player-side rp_now uses evennia_social's presence rules")
class TestRPNow(OverlayTestBase):
    def test_two_findable_posers_light_the_room(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self.assertEqual(self._rp_now(), {self.room1.pk: True})

    def test_one_poser_is_not_enough(self):
        self._posing(self.char1)
        self.assertEqual(self._rp_now(), {})

    def test_an_unfindable_poser_hides_it_from_players_not_staff(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self._hide(self.char2)
        self.assertEqual(self._rp_now(), {})
        self.assertEqual(self._rp_now(staff=True), {self.room1.pk: True})

    def test_a_connected_viewer_in_the_room_sees_through(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self._hide(self.char2)
        with patch.object(self.char3.sessions, "count", return_value=1):
            self.assertEqual(self._rp_now(viewer=self.char3), {self.room1.pk: True})

    def test_an_offline_viewer_gets_the_public_rule(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self._hide(self.char2)
        self.assertEqual(self._rp_now(viewer=self.char3), {})

    def test_the_window_is_inclusive(self):
        self._posing(self.char1, ago=10)
        for ago, lit in ((899, True), (900, True), (901, False)):
            with self.subTest(ago=ago):
                tracker._active_sessions.pop(self.char2.pk, None)
                RPSession.objects.filter(character=self.char2).delete()
                self._posing(self.char2, ago=ago)
                self.assertEqual(self._rp_now(), {self.room1.pk: True} if lit else {})

    @override_settings(RPTRACKER_ACTIVE_NOW_WINDOW=60)
    def test_the_window_setting_is_read_per_call(self):
        self._posing(self.char1, ago=10)
        self._posing(self.char2, ago=61)
        self.assertEqual(self._rp_now(), {})

    def test_a_flagged_session_is_hidden_from_players(self):
        self._posing(self.char1)
        self._posing(self.char2, status=RPSession.Status.FLAGGED)
        self.assertEqual(self._rp_now(), {})

    @override_settings(LINKS_ROOM_VISIBILITY="evennia_rptracker.tests.hides_hidden_rooms")
    def test_a_room_the_policy_hides_stays_dark_for_players(self):
        self.room1.key = "Hidden study"
        self._posing(self.char1)
        self._posing(self.char2)
        self.assertEqual(self._rp_now(), {})
        self.assertEqual(self._rp_now(viewer=self.char3), {})
        self.assertEqual(self._rp_now(staff=True), {self.room1.pk: True})

    def test_only_the_requested_rooms_are_answered(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self.assertEqual(self._rp_now(room_ids=[self.room2.pk]), {})
        self.assertEqual(self._provide(room_ids=[]), {})

    def test_values_are_markers_never_names(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self._past(start=timedelta(hours=2), end=timedelta(hours=1))
        result = self._provide()
        for key, by_room in result.items():
            for room_id, value in by_room.items():
                with self.subTest(key=key, room=room_id):
                    self.assertIsInstance(room_id, int)
                    self.assertIn(type(value), (bool, int))

    @override_settings(LINKS_ROOM_VISIBILITY="evennia_rptracker.test_maps._queried_room_policy")
    def test_query_count_is_flat_in_active_room_count(self):
        # More rooms with RP happening now cost no more, given a room policy
        # with a batch form (Building's has one).
        fourth = create.create_object(
            self.character_typeclass, key="Fourth", location=self.room2, home=self.room2
        )
        self.char3.location = self.room2
        self._posing(self.char1)
        self._posing(self.char2)
        counts = []
        for active in ([self.room1.pk], [self.room1.pk, self.room2.pk]):
            if len(active) == 2:
                self._posing(self.char3, self.room2)
                self._posing(fourth, self.room2)
            self._provide()  # warm attribute caches
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self._rp_now(), dict.fromkeys(active, True))
            counts.append(len(captured))
        self.assertEqual(counts[0], counts[1], counts)

    def test_query_count_is_flat_in_room_count(self):
        self._posing(self.char1)
        self._posing(self.char2)
        many = [self.room1.pk, self.room2.pk, *range(10_000, 10_018)]
        counts = []
        for room_ids in ([self.room1.pk, self.room2.pk], many):
            self._provide(room_ids=room_ids)  # warm attribute caches
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self._provide(room_ids=room_ids)["rp_now"], {self.room1.pk: True})
            counts.append(len(captured))
        self.assertEqual(counts[0], counts[1])

    def test_repeat_calls_are_identical_and_read_only(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self._past(start=timedelta(hours=2), end=timedelta(hours=1))
        before = copy.deepcopy(tracker._active_sessions)
        with CaptureQueriesContext(connection) as captured:
            first = self._provide()
            second = self._provide()
        self.assertEqual(first, second)
        self.assertEqual(tracker._active_sessions, before)
        for query in captured.captured_queries:
            self.assertTrue(query["sql"].lstrip().upper().startswith("SELECT"), query["sql"])


class TestRPNowStaff(OverlayTestBase):
    """Staff's rp_now needs no presence rules, so these run without Social too."""

    def test_one_poser_is_not_enough(self):
        self._posing(self.char1)
        self.assertEqual(self._rp_now(staff=True), {})

    def test_an_open_session_with_an_old_pose_is_not_now(self):
        self._posing(self.char1)
        self._posing(self.char2, ago=20 * 60)
        self.assertEqual(self._rp_now(staff=True), {})

    def test_pending_states_are_ignored(self):
        self._posing(self.char1)
        tracker._active_sessions[self.char2.pk] = tracker._make_pending_state(self.room1.pk, set())
        tracker._active_sessions[self.char2.pk]["last_pose_at"] = _NOW
        self.assertEqual(self._rp_now(staff=True), {})

    def test_someone_who_walked_away_is_not_counted(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self.char2.location = self.room2
        self.assertEqual(self._rp_now(staff=True), {})

    def test_a_state_whose_row_is_gone_is_ignored(self):
        self._posing(self.char1)
        self._posing(self.char2).delete()
        self.assertEqual(self._rp_now(staff=True), {})

    def test_a_stale_state_naming_someone_elses_session_is_ignored(self):
        # Test transactions reuse primary keys, so a state left behind can
        # name a session id that now belongs to another character.
        self._posing(self.char1)
        foreign = self._row(self.char3, self.room1)
        tracker._active_sessions[self.char2.pk] = {
            **tracker._active_sessions[self.char1.pk],
            "session_id": foreign.pk,
        }
        self.assertEqual(self._rp_now(staff=True), {})

    def test_a_stale_state_naming_another_rooms_session_is_ignored(self):
        self._posing(self.char1)
        elsewhere = self._row(self.char2, self.room2)
        tracker._active_sessions[self.char2.pk] = {
            **tracker._active_sessions[self.char1.pk],
            "session_id": elsewhere.pk,
        }
        self.assertEqual(self._rp_now(staff=True), {})

    def test_a_flagged_session_counts_for_staff(self):
        self._posing(self.char1)
        self._posing(self.char2, status=RPSession.Status.FLAGGED)
        self.assertEqual(self._rp_now(staff=True), {self.room1.pk: True})

    def test_without_social_players_see_no_tracked_rp(self):
        self._posing(self.char1)
        self._posing(self.char2)
        self._past(start=timedelta(hours=2), end=timedelta(hours=1))
        with patch("evennia_rptracker.findability.presence", return_value=None):
            with CaptureQueriesContext(connection) as captured:
                players = self._provide()
            staff = self._provide(staff=True)
        self.assertEqual(players, {"rp_now": {}})
        self.assertEqual(len(captured), 0)
        self.assertEqual(staff["rp_now"], {self.room1.pk: True})
        self.assertIn(self.room1.pk, staff["recent_rp_seconds"])


class TestRecentRPSeconds(OverlayTestBase):
    """Hours of roleplay: one interval per session, overlaps counted once."""

    def setUp(self):
        super().setUp()
        social = patch("evennia_rptracker.findability.presence", return_value=object())
        if not _SOCIAL:
            # The weight itself never asks Social; only its presence matters.
            social.start()
            self.addCleanup(social.stop)

    def test_overlapping_sessions_count_once(self):
        self._past(start=timedelta(minutes=90), end=timedelta(minutes=30))
        self._past(start=timedelta(minutes=60), end=timedelta(minutes=0), character=self.char2)
        self.assertEqual(self._seconds(), {self.room1.pk: 5400})

    def test_disjoint_sessions_add_up(self):
        self._past(start=timedelta(hours=5), end=timedelta(hours=4))
        self._past(start=timedelta(hours=2), end=timedelta(hours=1, minutes=30))
        self.assertEqual(self._seconds(), {self.room1.pk: 5400})

    def test_touching_sessions_are_not_double_counted(self):
        self._past(start=timedelta(hours=3), end=timedelta(hours=2))
        self._past(start=timedelta(hours=2), end=timedelta(hours=1), character=self.char2)
        self._past(start=timedelta(hours=2), end=timedelta(hours=1), character=self.char3)
        self.assertEqual(self._seconds(), {self.room1.pk: 7200})

    def test_a_session_straddling_the_window_is_clipped(self):
        self._past(start=timedelta(days=91), end=timedelta(days=89))
        seconds = self._seconds()[self.room1.pk]
        self.assertAlmostEqual(seconds, 86400, delta=5)

    def test_an_active_session_runs_to_its_last_pose_or_now(self):
        self._past(start=timedelta(hours=2), end=None, last=timedelta(hours=1), status="active")
        self._past(start=timedelta(hours=2), end=None, status="active", room=self.room2)
        seconds = self._seconds()
        self.assertAlmostEqual(seconds[self.room1.pk], 3600, delta=5)
        self.assertAlmostEqual(seconds[self.room2.pk], 7200, delta=5)

    def test_the_idle_tail_is_not_counted(self):
        self._past(start=timedelta(hours=3), end=timedelta(hours=1), last=timedelta(hours=2))
        self.assertEqual(self._seconds(), {self.room1.pk: 3600})

    def test_a_session_whose_last_pose_is_before_the_window_adds_nothing(self):
        self._past(start=timedelta(days=95), end=timedelta(days=80), last=timedelta(days=93))
        self.assertEqual(self._seconds(), {})

    def test_players_count_only_recorded_findable_sessions(self):
        cases = {
            "flagged": {"status": RPSession.Status.FLAGGED},
            "not recorded": {"findable": None},
            "owner unfindable": {"findable": False},
            "partner unfindable": {"partner_findable": False},
            "partner not recorded": {"partner_findable": None},
            "no partner": {"partner_findable": _NO_PARTNER},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                RPSession.objects.all().delete()
                self._past(start=timedelta(hours=2), end=timedelta(hours=1), **kwargs)
                self.assertEqual(self._seconds(), {})
                self.assertEqual(self._seconds(staff=True), {self.room1.pk: 3600})

    def test_an_unfindable_owner_with_two_findable_partners_does_not_count(self):
        session = self._past(start=timedelta(hours=2), end=timedelta(hours=1), findable=False)
        RPSessionPartner.objects.create(
            session=session, partner=self.char3, partner_name="", findable=True
        )
        self.assertEqual(self._seconds(), {})

    def test_channel_sessions_never_count(self):
        self._past(
            start=timedelta(hours=2), end=timedelta(hours=1), source=RPSession.Source.CHANNEL
        )
        self.assertEqual(self._seconds(staff=True), {})

    def test_no_sessions_answers_an_empty_weight(self):
        self.assertEqual(self._seconds(), {})
        self.assertEqual(self._seconds(staff=True), {})

    def test_never_activated_sessions_are_left_out(self):
        self._past(start=None, end=None, status=RPSession.Status.PENDING)
        self._past(start=None, end=timedelta(hours=1))
        self.assertEqual(self._seconds(staff=True), {})

    def test_without_social_players_fall_back_to_scene_counts(self):
        self._past(start=timedelta(hours=2), end=timedelta(hours=1))
        with patch("evennia_rptracker.findability.presence", return_value=None):
            self.assertNotIn("recent_rp_seconds", self._provide())
            self.assertEqual(self._seconds(staff=True), {self.room1.pk: 3600})


class TestSceneLinksHideSessions(OverlayTestBase):
    """Sessions linked to a scene that isn't web-readable never count for players."""

    def _linked(self, scene_id):
        session = self._past(start=timedelta(hours=2), end=timedelta(hours=1))
        RPSessionSceneLink.objects.create(session=session, scene_id=scene_id)
        return session

    def test_an_unknown_scene_model_hides_every_link(self):
        self._linked(4242)
        with patch("evennia_rptracker.integrations.maps.apps.get_model", side_effect=LookupError):
            hidden = set(overlays.hidden_scene_links().values_list("scene_id", flat=True))
        self.assertEqual(hidden, {4242})

    @skipUnless(_SCENES, "needs evennia_scenes' privacy tiers")
    def test_privacy_follows_the_scene_now(self):
        from evennia_scenes.models import Scene

        scene = Scene.objects.create(
            title="Linked", room=self.room1, room_name=self.room1.key, creator=self.char1
        )
        self._linked(scene.pk)
        with patch("evennia_rptracker.findability.presence", return_value=object()):
            for privacy, counts in (
                (Scene.Privacy.PUBLIC, True),
                (Scene.Privacy.POSE_PRIVATE, True),
                (Scene.Privacy.VIEW_PRIVATE, False),
            ):
                with self.subTest(privacy=privacy):
                    Scene.objects.filter(pk=scene.pk).update(privacy=privacy)
                    expected = {self.room1.pk: 3600} if counts else {}
                    self.assertEqual(self._seconds(), expected)
                    self.assertEqual(self._seconds(staff=True), {self.room1.pk: 3600})


@skipUnless(_SOCIAL and _SCENES, "needs Social's presence rules and Scenes' privacy tiers")
class TestBothKeysShareOnePrivacyFilter(OverlayTestBase):
    """countable_sessions drops the same sessions from both keys."""

    def test_flagged_and_view_private_drop_from_both_keys(self):
        from evennia_scenes.models import Scene

        hidden = Scene.objects.create(
            title="Hidden",
            room=self.room1,
            room_name=self.room1.key,
            creator=self.char1,
            privacy=Scene.Privacy.VIEW_PRIVATE,
        )

        def flag(session):
            session.refresh_from_db()
            session.flag("test")  # also ends it, as a flag does

        def link(session):
            RPSessionSceneLink.objects.create(session=session, scene_id=hidden.pk)

        for name, spoil in (("flagged", flag), ("view-private", link)):
            with self.subTest(name):
                tracker._active_sessions.clear()
                RPSession.objects.all().delete()
                self._posing(self.char1)
                spoiled = self._posing(self.char2)
                RPSession.objects.filter(pk=spoiled.pk).update(
                    activated_at=timezone.now() - timedelta(hours=1),
                    last_activity_at=timezone.now(),
                )
                RPSessionPartner.objects.create(
                    session=spoiled, partner=self.char1, partner_name="", findable=True
                )
                self.assertEqual(self._provide()["rp_now"], {self.room1.pk: True})
                self.assertIn(self.room1.pk, self._provide()["recent_rp_seconds"])
                spoil(spoiled)
                self.assertEqual(self._provide(), {"rp_now": {}, "recent_rp_seconds": {}})
                staff = self._provide(staff=True)
                self.assertEqual(staff["rp_now"], {self.room1.pk: True})
                self.assertIn(self.room1.pk, staff["recent_rp_seconds"])


class TestRecentPosers(EvenniaTest):
    def setUp(self):
        super().setUp()
        tracker._active_sessions.clear()
        self.addCleanup(tracker._active_sessions.clear)

    def test_incomplete_states_are_skipped(self):
        tracker._active_sessions.update(
            {
                1: {"status": "active", "session_id": 5, "room_id": 9},  # no last_pose_at
                2: {"status": "active", "room_id": 9, "last_pose_at": _NOW},  # no session
                3: {"status": "pending", "session_id": None, "room_id": 9, "last_pose_at": _NOW},
                4: {"status": "active", "session_id": 6, "room_id": 9, "last_pose_at": _NOW},
            }
        )
        self.assertEqual(tracker.recent_posers([9], 900, now=_NOW), {9: {4: 6}})

    def test_reads_the_clock_when_no_time_is_given(self):
        tracker._active_sessions[1] = {
            "status": "active",
            "session_id": 5,
            "room_id": 9,
            "last_pose_at": time.time(),
        }
        self.assertEqual(tracker.recent_posers([9], 900), {9: {1: 5}})
        self.assertEqual(tracker.recent_posers([], 900), {})


@skipUnless(apps.is_installed("evennia_maps"), "evennia_maps is not installed")
class TestWiring(EvenniaTest):
    def test_the_provider_is_connected_to_the_map(self):
        from evennia_maps.signals import collect_tile_overlays

        uids = [entry[0][0] for entry in collect_tile_overlays.receivers]
        self.assertIn("evennia_rptracker.tile_overlays", uids)
