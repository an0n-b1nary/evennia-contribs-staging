# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Batch visibility, and activity inside portal cells.

``rooms_web_visible`` and ``visible_plane_ids`` must give exactly the
single forms' answers (a drift would be a privacy leak), and the tile feed's
portals must cost the same however many portal cells a plane has.

The policies below hide a room tagged ``restricted`` unless the viewer is
tagged onto it as a guest. They read the tags with a real query each call,
so a per-room policy call shows up in a query count.
"""

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from evennia.objects.models import ObjectDB
from evennia.utils import create

from evennia_maps import placement
from evennia_maps.api.views import portals_by_room
from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.permissions import (
    is_plane_visible,
    is_room_web_visible,
    rooms_web_visible,
    visible_plane_ids,
)
from evennia_maps.tests import MapsApiTestCase, MapsTestCase, _make_plane, _make_room

PRIVACY = "maps_test_privacy"
CALLS = {"single": 0, "many": 0}


def restrict(room, *guests):
    """Hide *room* from the test policies, except for *guests*."""
    room.tags.add("restricted", category=PRIVACY)
    for guest in guests:
        room.tags.add(f"guest:{guest.pk}", category=PRIVACY)


def _privacy_tags(room_ids):
    tags = {}
    rows = ObjectDB.objects.filter(pk__in=room_ids, db_tags__db_category=PRIVACY).values_list(
        "pk", "db_tags__db_key"
    )
    for pk, key in rows:
        tags.setdefault(pk, set()).add(key)
    return tags


def _allowed(tags, viewer):
    return "restricted" not in tags or (viewer is not None and f"guest:{viewer.pk}" in tags)


def hide_restricted(room, viewer=None):
    """Single form: one query per room."""
    CALLS["single"] += 1
    return _allowed(_privacy_tags([room.pk]).get(room.pk, set()), viewer)


def hide_restricted_many(rooms, viewer=None):
    """Batch form: one query for any number of rooms."""
    CALLS["many"] += 1
    tags = _privacy_tags([room.pk for room in rooms])
    return {room.pk: _allowed(tags.get(room.pk, set()), viewer) for room in rooms}


hide_restricted.many = hide_restricted_many


def restricted_single(room, viewer=None):
    """The same rule with no batch form."""
    return hide_restricted(room, viewer)


def raising_many(room, viewer=None):
    return True


def _raise(rooms, viewer=None):
    raise RuntimeError("batch blew up")


raising_many.many = _raise


def omitting_many(room, viewer=None):
    return True


omitting_many.many = lambda rooms, viewer=None: {room.pk: True for room in rooms[1:]}


def truthy_many(room, viewer=None):
    return True


truthy_many.many = lambda rooms, viewer=None: {room.pk: "yes" for room in rooms}


def integer_many(room, viewer=None):
    return True


integer_many.many = lambda rooms, viewer=None: {room.pk: 1 for room in rooms}


NONE_FOR = set()


def none_for_some(room, viewer=None):
    return room.pk not in NONE_FOR


none_for_some.many = lambda rooms, viewer=None: {
    room.pk: None if room.pk in NONE_FOR else True for room in rooms
}


def _door(location, destination, key="door"):
    return create.create_object(
        "evennia.objects.objects.DefaultExit", key=key, location=location, destination=destination
    )


POLICIES = (
    None,
    "evennia_maps.test_inside.hide_restricted",
    "evennia_maps.test_inside.restricted_single",
)


class TestBatchVisibility(MapsTestCase):
    """The batch forms answer exactly as the single forms, room by room and plane by plane."""

    def setUp(self):
        super().setUp()
        CALLS.update(single=0, many=0)
        self.street = _make_plane("Street", zstack="world")
        placement.place_tile(self.room1, self.street, 0, 0)
        hidden = _make_room("Back alley")
        placement.place_tile(hidden, self.street, 1, 0)
        self.hide(hidden)

        # Anchored, visible: anchor and rooms visible.
        self.home = placement.create_private_stack(_make_room("Home hall"), "Home")
        placement.place_tile(_make_room("Home kitchen"), self.home, 1, 0)
        # Anchored, every room of this floor hidden: the anchor alone isn't enough.
        self.attic = placement.resolve_stacked_plane(self.home, 1)
        attic_room = _make_room("Attic")
        placement.place_tile(attic_room, self.attic, 0, 0)
        self.hide(attic_room)
        # Anchored to a hidden anchor.
        vault_hall = _make_room("Vault hall")
        self.vault = placement.create_private_stack(vault_hall, "Vault")
        placement.place_tile(_make_room("Vault room"), self.vault, 1, 0)
        self.hide(vault_hall)
        # Anchored to a room only char1 is a guest of (under the test policies).
        guest_hall = _make_room("Guest hall")
        self.guest_home = placement.create_private_stack(guest_hall, "Guest home")
        restrict(guest_hall, self.char1)
        # Archived.
        self.ruin = _make_plane("Ruin")
        placement.place_tile(_make_room("Ruin room"), self.ruin, 0, 0)
        self.ruin.archive()

    def hide(self, room):
        """Hidden under the default rule and the test policies alike."""
        room.db.allow_teleport = "secret"
        restrict(room)

    def rooms(self):
        rooms = {tile.room for tile in RoomTile.objects.select_related("room")}
        rooms.update(plane.visibility_room for plane in self.planes() if plane.visibility_room)
        return list(rooms)

    def planes(self):
        return list(MapPlane.all_objects.select_related("visibility_room"))

    def test_rooms_match_the_single_form_for_every_room_viewer_and_policy(self):
        rooms = self.rooms()
        self.assertGreaterEqual(len(rooms), 4)
        for path in POLICIES:
            for viewer in (None, self.char1, self.char2):
                with (
                    self.subTest(policy=path, viewer=viewer),
                    self.settings(MAPS_ROOM_VISIBILITY=path),
                ):
                    expected = {room.pk: is_room_web_visible(room, viewer) for room in rooms}
                    self.assertEqual(rooms_web_visible(rooms, viewer), expected)
                    self.assertEqual(set(expected.values()), {True, False})

    def test_planes_match_the_single_form_for_every_plane_viewer_and_policy(self):
        planes = self.planes()
        self.assertGreaterEqual(len(planes), 5)
        for path in POLICIES:
            for viewer in (None, self.char1, self.char2):
                for staff in (False, True):
                    with (
                        self.subTest(policy=path, viewer=viewer, staff=staff),
                        self.settings(MAPS_ROOM_VISIBILITY=path),
                    ):
                        expected = {
                            plane.pk
                            for plane in planes
                            if is_plane_visible(plane, viewer=viewer, staff=staff)
                        }
                        # Fresh rows: no visibility_room cached, so the
                        # anchor query path runs too.
                        fresh = list(MapPlane.all_objects.all())
                        self.assertEqual(
                            visible_plane_ids(fresh, viewer=viewer, staff=staff), expected
                        )
                        self.assertEqual(
                            visible_plane_ids(planes, viewer=viewer, staff=staff), expected
                        )
                        self.assertTrue(expected)
                        self.assertLess(len(expected), len(planes))

    def test_the_guest_anchor_depends_on_the_viewer(self):
        with self.settings(MAPS_ROOM_VISIBILITY=POLICIES[1]):
            self.assertIn(self.guest_home.pk, visible_plane_ids(self.planes(), viewer=self.char1))
            self.assertNotIn(
                self.guest_home.pk, visible_plane_ids(self.planes(), viewer=self.char2)
            )

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_a_batch_form_is_asked_once_and_the_single_form_never(self):
        rooms = self.rooms()
        rooms_web_visible(rooms, self.char2)
        self.assertEqual(CALLS, {"single": 0, "many": 1})
        CALLS.update(single=0, many=0)
        visible_plane_ids(self.planes(), viewer=self.char2)
        self.assertEqual(CALLS, {"single": 0, "many": 1})

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_known_answers_are_reused_and_filled(self):
        known = {}
        visible_plane_ids(self.planes(), viewer=self.char2, known=known)
        self.assertEqual(CALLS["many"], 1)
        # Every anchor and tile room of the anchored planes, with its answer.
        anchored = [plane for plane in self.planes() if plane.visibility_room_id]
        rooms = {plane.visibility_room for plane in anchored}
        rooms.update(tile.room for tile in RoomTile.objects.filter(plane__in=anchored))
        self.assertEqual(known, rooms_web_visible(rooms, self.char2))
        CALLS.update(single=0, many=0)
        visible_plane_ids(self.planes(), viewer=self.char2, known=known)
        self.assertEqual(CALLS, {"single": 0, "many": 0})

    def test_a_broken_batch_form_hides_every_room_in_the_batch(self):
        rooms = self.rooms()
        for name in ("raising_many", "omitting_many", "truthy_many", "integer_many"):
            with (
                self.subTest(policy=name),
                self.settings(MAPS_ROOM_VISIBILITY=f"evennia_maps.test_inside.{name}"),
                self.assertLogs("evennia", level="ERROR") as logs,
            ):
                self.assertEqual(
                    rooms_web_visible(rooms, self.char2),
                    dict.fromkeys((room.pk for room in rooms), False),
                )
                self.assertEqual(
                    visible_plane_ids(self.planes(), viewer=self.char2),
                    {
                        plane.pk
                        for plane in self.planes()
                        if not plane.is_archived and plane.visibility_room_id is None
                    },
                )
            self.assertIn("batch form failed", logs.output[0])

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.none_for_some")
    def test_none_hides_only_that_room(self):
        rooms = self.rooms()
        NONE_FOR.clear()
        NONE_FOR.add(self.room1.pk)
        try:
            answers = rooms_web_visible(rooms, self.char2)
        finally:
            NONE_FOR.clear()
        self.assertIs(answers.pop(self.room1.pk), False)
        self.assertEqual(set(answers.values()), {True})

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.missing_policy")
    def test_an_unresolvable_override_hides_everything(self):
        with self.assertLogs("evennia", level="ERROR"):
            self.assertEqual(set(rooms_web_visible(self.rooms(), self.char2).values()), {False})
            self.assertEqual(
                visible_plane_ids(self.planes(), viewer=self.char2),
                {self.street.pk},
            )

    def test_staff_see_every_live_plane(self):
        self.assertEqual(
            visible_plane_ids(self.planes(), staff=True),
            {plane.pk for plane in self.planes() if not plane.is_archived},
        )


RECORDED = []


def recording_policy(room, viewer=None):
    RECORDED.append(room.pk)
    return True


@override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.recording_policy")
class TestSingleFormPolicyCalls(MapsTestCase):
    def test_portals_never_ask_a_single_form_more_than_plane_by_plane(self):
        """
        A street with two anchored homes of three rooms each, one door into
        each home's hall.

        The base-commit logic (one ``is_plane_visible`` per destination plane,
        then ``is_room_web_visible`` per destination room) asked this policy
        6 times: per home, the anchor, the first visible tile room (the
        hall) and the destination (the hall again). Measured by running this
        fixture against that logic before the batch helpers replaced it.
        """
        street = _make_plane("Street", zstack="world")
        doors = []
        for n in range(2):
            door = _make_room(f"Door {n}")
            placement.place_tile(door, street, n, 0)
            hall = _make_room(f"Home {n} hall")
            home = placement.create_private_stack(hall, f"Home {n}")
            placement.place_tile(_make_room(f"Home {n} kitchen"), home, 1, 0)
            placement.place_tile(_make_room(f"Home {n} bedroom"), home, 2, 0)
            _door(door, hall)
            doors.append(door)
        RECORDED.clear()
        portals = portals_by_room(
            [door.pk for door in doors], source_plane=street, staff=False, viewer=self.char2
        )
        self.assertEqual(sum(len(found) for found in portals.values()), 2)
        self.assertLessEqual(len(RECORDED), 6)
        # Each room is asked at most once.
        self.assertEqual(len(RECORDED), len(set(RECORDED)))


@override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
class TestPortalQueryCost(MapsApiTestCase):
    """
    Players' portals cost the same for one portal cell as for three.

    For players, ``PlaneViewSet.get_queryset()`` -> ``visible_planes()``
    costs per anchored plane in the database (an ``is_plane_visible`` call
    with a fresh tiles query on each). That cost is pre-existing and
    unrelated to portal cells, so every anchored stack exists in both
    configurations; only the door exits differ.
    """

    def setUp(self):
        super().setUp()
        self.account2.characters.add(self.char2)
        self.street = _make_plane("Street", zstack="world")
        self.doors, self.halls = [], []
        for n in range(3):
            door = _make_room(f"Door {n}")
            placement.place_tile(door, self.street, n, 0)
            hall = _make_room(f"Home {n} hall")
            home = placement.create_private_stack(hall, f"Home {n}")
            placement.place_tile(_make_room(f"Home {n} kitchen"), home, 1, 0)
            placement.place_tile(_make_room(f"Home {n} bedroom"), home, 2, 0)
            self.doors.append(door)
            self.halls.append(hall)
        self.url = f"{self.base}/planes/{self.street.pk}/tiles/"

    def _capture(self):
        self.client2.get(self.url, format="json")  # warm session and caches
        with CaptureQueriesContext(connection) as queries:
            response = self.client2.get(self.url, format="json")
        return len(queries), response.data["results"]

    def test_portal_query_count_is_flat_in_portal_cells(self):
        _door(self.doors[0], self.halls[0])
        small, tiles = self._capture()
        self.assertEqual(sum(len(tile["portals"]) for tile in tiles), 1)
        for door, hall in zip(self.doors[1:], self.halls[1:], strict=True):
            _door(door, hall)
        large, tiles = self._capture()
        self.assertEqual(sum(len(tile["portals"]) for tile in tiles), 3)
        self.assertEqual(small, large)
