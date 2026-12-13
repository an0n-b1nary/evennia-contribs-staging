# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Batch visibility, and activity inside portal cells.

``rooms_web_visible`` and ``visible_plane_ids`` must give exactly the
single forms' answers (a drift would be a privacy leak), and the tile feed's
portals must cost the same however many portal cells a plane has.

A portal cell's ``inside`` field rolls up the visible rooms of the nested
plane behind its ``in`` portals (evennia_maps/inside.py): counts, never
names; nothing from a hidden room or floor; one overlay send; a query count
flat in portal cells and in rooms inside.

The policies below hide a room tagged ``restricted`` unless the viewer is
tagged onto it as a guest. They read the tags with a real query each call,
so a per-room policy call shows up in a query count.
"""

import contextlib
import json
from collections import defaultdict
from unittest import mock

from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from evennia.objects.models import ObjectDB
from evennia.utils import create

from evennia_maps import placement
from evennia_maps.api.views import portals_by_room
from evennia_maps.inside import empty_inside, roll_up
from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.nesting import set_nesting
from evennia_maps.permissions import (
    is_plane_visible,
    is_room_web_visible,
    rooms_web_visible,
    visible_plane_ids,
)
from evennia_maps.tests import (
    MapsApiTestCase,
    MapsTestCase,
    MapsWebTestCase,
    _attach,
    _make_plane,
    _make_room,
    _provider,
)
from evennia_maps.views import PlaneMapView, build_svg_context, visible_tiles_for_plane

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


def defaulting_many(room, viewer=None):
    return True


# Leaves the first room out, and a defaultdict would answer True for it.
defaulting_many.many = lambda rooms, viewer=None: defaultdict(
    lambda: True, {room.pk: True for room in rooms[1:]}
)


def list_many(room, viewer=None):
    return True


# A list "indexed by pk" in a small database would hand rooms each other's answers.
list_many.many = lambda rooms, viewer=None: [True] * (max(room.pk for room in rooms) + 1)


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
        for name in (
            "raising_many",
            "omitting_many",
            "defaulting_many",
            "truthy_many",
            "integer_many",
            "list_many",
        ):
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
        # Now: each home's hall once (anchor, first tile and destination reuse
        # the answer). The base-commit logic asked 6 (the AM6 ceiling).
        self.assertEqual(len(RECORDED), 2)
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


# ---------------------------------------------------------------------------
# Activity inside portal cells
# ---------------------------------------------------------------------------

ROOM_DATA = {}
"""``{overlay_key: {room_id: value}}`` answered to every caller."""
STAFF_DATA = {}
"""The same, answered to staff only (over ROOM_DATA)."""
SENT = []
"""Each overlay send: ``(set(room_ids), staff, viewer)``."""


def _room_data_provider(sender, room_ids, staff, viewer=None, **kwargs):
    """Answers only for the rooms asked about, so an unasked room can't contribute."""
    SENT.append((set(room_ids), staff, viewer))
    data = {key: dict(by_room) for key, by_room in ROOM_DATA.items()}
    if staff:
        for key, by_room in STAFF_DATA.items():
            data.setdefault(key, {}).update(by_room)
    return {
        key: {room_id: value for room_id, value in by_room.items() if room_id in room_ids}
        for key, by_room in data.items()
    }


def _set(key, room, value, *, staff_only=False):
    (STAFF_DATA if staff_only else ROOM_DATA).setdefault(key, {})[room.pk] = value


def _busy(room, people=(), *, scene=None, rp_now=False, events=()):
    """Give *room* people, a live scene, RP now and events in the test provider."""
    if people:
        _set("present", room, list(people))
    if scene is not None:
        _set("has_active_scene", room, True)
        _set("active_scenes", room, [{"id": scene, "title": f"Scene {scene}"}])
    if rp_now:
        _set("rp_now", room, True)
    if events:
        _set(
            "upcoming_events", room, [{"id": event, "title": f"Event {event}"} for event in events]
        )


def _interior(plane, via, **values):
    return {
        "plane_id": plane.pk,
        "via": via,
        "present_count": 0,
        "active_present_count": 0,
        "has_active_scene": False,
        "rp_now": False,
        "active_scenes": [],
        "upcoming_events": [],
        **values,
    }


class TestRollUp(MapsTestCase):
    """roll_up() folds interior rooms' answers by Maps' per-key rules."""

    def test_spaces_sum_and_one_space_counts_once(self):
        overlays = {"present": {100: ["A", "B", "C"], 200: ["D", "E"]}}
        rooms = {"stack:a": [100], "plane:2": [200]}
        two = roll_up({1: [("stack:a", 10, "Hall"), ("plane:2", 2, "Shed")]}, rooms, overlays)
        self.assertEqual(two[1]["present_count"], 5)
        self.assertEqual([i["via"] for i in two[1]["interiors"]], ["Hall", "Shed"])
        same = roll_up({1: [("stack:a", 10, "Hall"), ("stack:a", 11, "Attic")]}, rooms, overlays)
        self.assertEqual(same[1]["present_count"], 3)
        self.assertEqual(len(same[1]["interiors"]), 1)
        self.assertEqual(same[1]["interiors"][0]["via"], "Hall")

    def test_only_people_in_active_rooms_are_active(self):
        overlays = {
            "present": {100: ["A"], 101: ["B", "C"]},
            "rp_now": {100: True},
        }
        cell = roll_up({1: [("stack:a", 10, "Hall")]}, {"stack:a": [100, 101]}, overlays)[1]
        self.assertEqual((cell["present_count"], cell["active_present_count"]), (3, 1))
        self.assertIs(cell["rp_now"], True)
        self.assertIs(cell["has_active_scene"], False)

    def test_lists_dedupe_by_id_and_keep_provider_order(self):
        overlays = {
            "upcoming_events": {
                100: [{"id": 2, "title": "Zeta"}, {"id": 1, "title": "Alpha"}],
                101: [{"id": 2, "title": "Zeta"}, {"id": 3, "title": "Beta"}],
            },
            "active_scenes": {101: [{"id": 9, "title": "Live"}]},
            "has_active_scene": {101: True},
        }
        rooms = {"stack:a": [100, 101], "plane:2": [101]}
        cell = roll_up({1: [("stack:a", 10, "Hall"), ("plane:2", 2, "Shed")]}, rooms, overlays)[1]
        self.assertEqual([event["id"] for event in cell["upcoming_events"]], [2, 1, 3])
        self.assertEqual([scene["id"] for scene in cell["active_scenes"]], [9])
        self.assertEqual([event["id"] for event in cell["interiors"][1]["upcoming_events"]], [2, 3])

    def test_bad_values_count_nothing_and_other_keys_never_roll_up(self):
        overlays = {
            "present": {100: "Ashwren", 101: None},
            "active_scenes": {100: "not a list"},
            "recent_rp_seconds": {100: 7200},
            "recent_scene_count": {100: 3},
            "has_lore": {100: True},
            "primary_region": {100: {"id": 1, "name": "Testlands"}},
            "mystery": {100: 1},
        }
        cell = roll_up({1: [("stack:a", 10, "Hall")]}, {"stack:a": [100, 101]}, overlays)[1]
        self.assertEqual(cell, {**empty_inside(), "interiors": [cell["interiors"][0]]})
        self.assertEqual(
            set(cell["interiors"][0]),
            {
                "plane_id",
                "via",
                "present_count",
                "active_present_count",
                "has_active_scene",
                "rp_now",
                "active_scenes",
                "upcoming_events",
            },
        )

    def test_a_cell_without_interiors_is_absent(self):
        self.assertEqual(roll_up({}, {}, {"present": {100: ["A"]}}), {})


class InsideTestCase(MapsApiTestCase):
    """
    A street (stack "world") with a door into a nested tavern: the Tavern floor
    (Taproom, Cellar) and the Tavern loft floor (Loft) above it. ``client2``
    is a player whose web character is char2; ``client`` is staff.
    """

    def setUp(self):
        super().setUp()
        ROOM_DATA.clear()
        STAFF_DATA.clear()
        SENT.clear()
        self.enterContext(_provider(_room_data_provider))
        self.account2.characters.add(self.char2)
        self.street = _make_plane("Street", zstack="world")
        self.door_room = _make_room("Tavern door")
        placement.place_tile(self.door_room, self.street, 0, 0)
        self.tavern = _make_plane("Tavern", zstack="tavern", elevation=0)
        self.loft_floor = _make_plane("Tavern loft", zstack="tavern", elevation=1)
        self.taproom = _make_room("Taproom")
        self.cellar = _make_room("Cellar")
        self.loft = _make_room("Loft")
        placement.place_tile(self.taproom, self.tavern, 0, 0)
        placement.place_tile(self.cellar, self.tavern, 1, 0)
        placement.place_tile(self.loft, self.loft_floor, 0, 0)
        set_nesting(self.tavern, self.door_room)
        self.door = _door(self.door_room, self.taproom)

    def feed(self, client=None, plane=None):
        plane = plane or self.street
        response = (client or self.client2).get(
            f"{self.base}/planes/{plane.pk}/tiles/", format="json"
        )
        self.assertEqual(response.status_code, 200)
        return {tile["room_id"]: tile for tile in response.data["results"]}

    def tile(self, room=None, client=None, plane=None):
        return self.feed(client, plane)[(room or self.door_room).pk]

    def inside(self, room=None, client=None, plane=None):
        return self.tile(room, client, plane)["inside"]

    def tavern_activity(self):
        """3 people (1 in an active room), a live scene and an event, in the tavern."""
        _busy(self.taproom, ["Ashwren", "Brannoc"], events=[9])
        _busy(self.cellar, ["Corwin"], scene=5)


class TestInsideFeed(InsideTestCase):
    def test_activity_inside_rolls_up_onto_the_door_cell(self):
        self.tavern_activity()
        tile = self.tile()
        scenes = [{"id": 5, "title": "Scene 5"}]
        events = [{"id": 9, "title": "Event 9"}]
        self.assertEqual(
            tile["inside"],
            {
                "present_count": 3,
                "active_present_count": 1,
                "has_active_scene": True,
                "rp_now": False,
                "active_scenes": scenes,
                "upcoming_events": events,
                "interiors": [
                    _interior(
                        self.tavern,
                        "Taproom",
                        present_count=3,
                        active_present_count=1,
                        has_active_scene=True,
                        active_scenes=scenes,
                        upcoming_events=events,
                    )
                ],
            },
        )
        # The cell's own fields stay its own room's.
        self.assertIs(tile["has_active_scene"], False)
        self.assertEqual(tile["present"], [])
        self.assertEqual(tile["active_scenes"], [])
        self.assertEqual(tile["upcoming_events"], [])

    def test_names_never_roll_up(self):
        self.tavern_activity()
        for client in (self.client, self.client2):
            text = json.dumps(self.inside(client=client))
            for name in ("Ashwren", "Brannoc", "Corwin"):
                self.assertNotIn(name, text)

    def test_recent_activity_lore_and_region_stay_with_their_room(self):
        _set("recent_rp_seconds", self.taproom, 7200)
        _set("recent_scene_count", self.taproom, 3)
        _set("recent_scenes", self.taproom, [{"id": 4, "title": "Old log"}])
        _set("has_lore", self.taproom, True)
        _set("primary_region", self.taproom, {"id": 7, "name": "Tavernlands"})
        tile = self.tile()
        self.assertEqual(tile["recent_rp_seconds"], 0)
        self.assertEqual(tile["recent_scene_count"], 0)
        self.assertEqual(tile["recent_scenes"], [])
        self.assertIs(tile["has_lore"], False)
        self.assertIsNone(tile["primary_region_id"])
        self.assertEqual(
            set(tile["inside"]),
            {
                "present_count",
                "active_present_count",
                "has_active_scene",
                "rp_now",
                "active_scenes",
                "upcoming_events",
                "interiors",
            },
        )

    def test_other_floors_of_the_interior_roll_up(self):
        _busy(self.loft, ["Dain"], rp_now=True)
        inside = self.inside()
        self.assertEqual((inside["present_count"], inside["active_present_count"]), (1, 1))
        self.assertIs(inside["rp_now"], True)

    def test_two_doors_into_one_interior_count_it_once(self):
        self.tavern_activity()
        _door(self.door_room, self.cellar, key="cellar door")
        tile = self.tile()
        self.assertEqual(len(tile["portals"]), 2)
        self.assertEqual(tile["inside"]["present_count"], 3)
        # Named via the first door in portal order: Cellar sorts before Taproom.
        self.assertEqual(
            [(i["plane_id"], i["via"]) for i in tile["inside"]["interiors"]],
            [(self.tavern.pk, "Cellar")],
        )

    def test_doors_into_two_interiors_add_up(self):
        self.tavern_activity()
        bakery = _make_plane("Bakery")
        shop = _make_room("Bakery shop")
        placement.place_tile(shop, bakery, 0, 0)
        set_nesting(bakery, self.door_room)
        _door(self.door_room, shop, key="bakery")
        _busy(shop, ["Eira", "Fenn"], scene=6, events=[9, 10])
        inside = self.inside()
        self.assertEqual(inside["present_count"], 5)
        self.assertEqual(inside["active_present_count"], 3)
        self.assertEqual([i["via"] for i in inside["interiors"]], ["Bakery shop", "Taproom"])
        self.assertEqual([s["id"] for s in inside["active_scenes"]], [6, 5])
        self.assertEqual([e["id"] for e in inside["upcoming_events"]], [9, 10])

    def test_out_and_neutral_portals_add_nothing(self):
        _busy(self.door_room, ["Gale"], rp_now=True)
        _door(self.taproom, self.door_room, key="street")
        shed = _make_plane("Shed")
        shed_room = _make_room("Shed room")
        placement.place_tile(shed_room, shed, 0, 0)
        _busy(shed_room, ["Hale"], rp_now=True)
        _door(self.taproom, shed_room, key="shed")
        tile = self.tile(self.taproom, plane=self.tavern)
        self.assertEqual(
            sorted(portal["direction"] for portal in tile["portals"]), ["neutral", "out"]
        )
        self.assertEqual(tile["inside"], empty_inside())

    def test_one_level_deep_only(self):
        self.tavern_activity()
        closet = _make_plane("Closet")
        closet_room = _make_room("Closet room")
        placement.place_tile(closet_room, closet, 0, 0)
        set_nesting(closet, self.cellar)
        _door(self.cellar, closet_room, key="closet")
        _busy(closet_room, ["I", "J", "K", "L"])
        self.assertEqual(self.inside()["present_count"], 3)
        # On the tavern's own map, the Cellar's door shows the closet.
        cellar = self.tile(self.cellar, plane=self.tavern)
        self.assertEqual(cellar["inside"]["present_count"], 4)

    def test_a_cell_with_in_and_out_portals_rolls_up_only_the_in(self):
        _busy(self.door_room, ["Gale"], rp_now=True)
        closet = _make_plane("Closet")
        closet_room = _make_room("Closet room")
        placement.place_tile(closet_room, closet, 0, 0)
        set_nesting(closet, self.cellar)
        _door(self.cellar, closet_room, key="closet")
        _door(self.cellar, self.door_room, key="street")
        _busy(closet_room, ["I", "J"])
        tile = self.tile(self.cellar, plane=self.tavern)
        self.assertEqual(sorted(portal["direction"] for portal in tile["portals"]), ["in", "out"])
        self.assertEqual(tile["inside"]["present_count"], 2)
        self.assertIs(tile["inside"]["rp_now"], False)
        self.assertEqual([i["plane_id"] for i in tile["inside"]["interiors"]], [closet.pk])

    def test_floors_of_the_same_stack_add_nothing(self):
        upper = _make_plane("Street upper", zstack="world", elevation=1)
        balcony = _make_room("Balcony")
        placement.place_tile(balcony, upper, 0, 0)
        stairs = _make_room("Stairs")
        placement.place_tile(stairs, self.street, 1, 0)
        _door(stairs, balcony, key="up")
        _busy(balcony, ["Gale"], rp_now=True)
        tile = self.tile(stairs)
        self.assertEqual(tile["portals"], [])
        self.assertEqual(tile["inside"], empty_inside())

    def test_activity_inside_never_takes_the_cells_own_scene_flag(self):
        self.tavern_activity()
        tile = self.tile()
        self.assertIs(tile["has_active_scene"], False)
        self.assertIs(tile["inside"]["has_active_scene"], True)

    def test_empty_values(self):
        plain = _make_room("Plain street")
        placement.place_tile(plain, self.street, 1, 0)
        feed = self.feed()
        self.assertEqual(feed[plain.pk]["inside"], empty_inside())
        # An interior with nothing going on is still listed, at zero.
        self.assertEqual(
            feed[self.door_room.pk]["inside"],
            {**empty_inside(), "interiors": [_interior(self.tavern, "Taproom")]},
        )

    def test_one_overlay_send_covers_own_and_interior_rooms(self):
        self.tavern_activity()
        plain = _make_room("Plain street")
        placement.place_tile(plain, self.street, 1, 0)
        SENT.clear()
        self.feed()
        self.assertEqual(len(SENT), 1)
        room_ids, staff, viewer = SENT[0]
        self.assertEqual(
            room_ids,
            {self.door_room.pk, plain.pk, self.taproom.pk, self.cellar.pk, self.loft.pk},
        )
        self.assertIs(staff, False)
        self.assertEqual(viewer, self.char2)

    def test_the_viewer_counts_inside_as_here(self):
        _busy(self.taproom, ["Ashwren", self.char2.key])
        self.assertEqual(self.inside()["present_count"], 2)

    def test_staff_only_answers_stay_staff_only(self):
        _busy(self.taproom, ["Ashwren"])
        _set("rp_now", self.taproom, True, staff_only=True)
        player = self.inside()
        self.assertIs(player["rp_now"], False)
        self.assertEqual(player["active_present_count"], 0)
        staff = self.inside(client=self.client)
        self.assertIs(staff["rp_now"], True)
        self.assertEqual(staff["active_present_count"], 1)

    def test_the_interior_plane_name_is_never_sent(self):
        self.tavern_activity()
        for plane, name in (
            (self.tavern, "Bakery (project 3, interior 7)"),
            (self.loft_floor, "Bakery (project 3, interior 7) upstairs"),
        ):
            plane.name = name
            plane.save()
        for client in (self.client, self.client2):
            self.assertNotIn("project 3", json.dumps(self.tile(client=client)))

    def test_an_archived_floor_adds_nothing(self):
        _busy(self.loft, ["Dain", "Eira"], scene=7, rp_now=True)
        self.loft_floor.archive()
        for client in (self.client, self.client2):
            inside = self.inside(client=client)
            self.assertEqual(inside["present_count"], 0)
            self.assertIs(inside["has_active_scene"], False)
            self.assertIs(inside["rp_now"], False)
            self.assertEqual(inside["active_scenes"], [])


class TestInsidePrivacy(InsideTestCase):
    """Nothing about a hidden room or floor reaches a player, not even a count."""

    def sent_rooms(self):
        return SENT[-1][0]

    def test_a_hidden_room_inside_adds_nothing_and_is_never_asked_about(self):
        self.tavern_activity()
        self.cellar.db.allow_teleport = "secret"
        player = self.inside()
        self.assertEqual(player["present_count"], 2)
        self.assertIs(player["has_active_scene"], False)
        self.assertEqual(player["active_scenes"], [])
        self.assertNotIn(self.cellar.pk, self.sent_rooms())
        staff = self.inside(client=self.client)
        self.assertEqual(staff["present_count"], 3)
        self.assertEqual([s["id"] for s in staff["active_scenes"]], [5])
        self.assertIn(self.cellar.pk, self.sent_rooms())

    def test_a_hidden_interior_plane_has_no_portal_and_nothing_inside(self):
        self.tavern_activity()
        anchor = _make_room("Private anchor")
        anchor.db.allow_teleport = "secret"
        self.tavern.visibility_room = anchor
        self.tavern.save()
        tile = self.tile()
        self.assertEqual(tile["portals"], [])
        self.assertEqual(tile["inside"], empty_inside())
        staff = self.tile(client=self.client)
        self.assertEqual(len(staff["portals"]), 1)
        self.assertEqual(staff["inside"]["present_count"], 3)

    def test_a_hidden_floor_of_the_interior_adds_nothing(self):
        # The Tavern floor stays public; only the loft floor is anchored to a
        # room char2 can't see. Its rooms keep default flags, so only the
        # plane check can keep them out.
        anchor = _make_room("Loft anchor")
        anchor.db.allow_teleport = "secret"
        self.loft_floor.visibility_room = anchor
        self.loft_floor.save()
        _busy(self.loft, ["Dain", "Eira"], scene=7, rp_now=True)
        player = self.inside()
        self.assertEqual(
            {key: player[key] for key in ("present_count", "active_present_count")},
            {"present_count": 0, "active_present_count": 0},
        )
        self.assertIs(player["has_active_scene"], False)
        self.assertIs(player["rp_now"], False)
        self.assertEqual(player["active_scenes"], [])
        self.assertNotIn(self.loft.pk, self.sent_rooms())
        staff = self.inside(client=self.client)
        self.assertEqual((staff["present_count"], staff["active_present_count"]), (2, 2))
        self.assertIs(staff["rp_now"], True)
        self.assertEqual([s["id"] for s in staff["active_scenes"]], [7])

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_a_restricted_floor_adds_nothing(self):
        restrict(self.loft)
        _busy(self.loft, ["Dain"], rp_now=True)
        self.assertEqual(self.inside()["present_count"], 0)
        self.assertEqual(self.inside(client=self.client)["present_count"], 1)

    def test_a_secret_door_shows_nothing_inside(self):
        self.tavern_activity()
        self.door.locks.add("view:perm(Builder)")
        tile = self.tile()
        self.assertEqual(tile["portals"], [])
        self.assertEqual(tile["inside"], empty_inside())
        self.assertEqual(self.inside(client=self.client)["present_count"], 3)

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_the_game_policy_decides_per_viewer(self):
        self.tavern_activity()
        restrict(self.cellar, self.char1)
        self.assertEqual(self.inside()["present_count"], 2)
        self.assertNotIn(self.cellar.pk, self.sent_rooms())
        self.assertEqual(self.inside(client=self.client)["present_count"], 3)
        # The same room, now with char2 as a guest: char2's own request counts it.
        restrict(self.cellar, self.char2)
        self.assertEqual(self.inside()["present_count"], 3)
        self.assertIn(self.cellar.pk, self.sent_rooms())

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_the_game_policy_decides_floors_per_viewer(self):
        _busy(self.loft, ["Dain"], rp_now=True)
        anchor = _make_room("Loft anchor")
        restrict(anchor, self.char1)
        self.loft_floor.visibility_room = anchor
        self.loft_floor.save()
        self.assertEqual(self.inside()["present_count"], 0)
        self.assertNotIn(self.loft.pk, self.sent_rooms())
        # char2 becomes a guest of the anchor: the loft counts for char2.
        restrict(anchor, self.char2)
        inside = self.inside()
        self.assertEqual((inside["present_count"], inside["rp_now"]), (1, True))
        self.assertIn(self.loft.pk, self.sent_rooms())

    def test_a_broken_batch_form_hides_portals_and_inside(self):
        self.tavern_activity()
        for name in (
            "raising_many",
            "omitting_many",
            "defaulting_many",
            "truthy_many",
            "list_many",
        ):
            with (
                self.subTest(policy=name),
                self.settings(MAPS_ROOM_VISIBILITY=f"evennia_maps.test_inside.{name}"),
            ):
                with self.assertLogs("evennia", level="ERROR") as logs:
                    tile = self.tile()
                self.assertIn("batch form failed", "\n".join(logs.output))
                # The own tile is still drawn (the single form answers it).
                self.assertEqual(tile["portals"], [])
                self.assertEqual(tile["inside"], empty_inside())
                self.assertEqual(self.inside(client=self.client)["present_count"], 3)

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.none_for_some")
    def test_none_from_a_batch_form_hides_only_that_room(self):
        self.tavern_activity()
        NONE_FOR.add(self.cellar.pk)
        self.addCleanup(NONE_FOR.clear)
        inside = self.inside()
        self.assertEqual(inside["present_count"], 2)
        self.assertEqual(inside["active_scenes"], [])

    def test_staff_see_hidden_rooms_and_floors(self):
        self.tavern_activity()
        self.cellar.db.allow_teleport = "secret"
        anchor = _make_room("Loft anchor")
        anchor.db.allow_teleport = "secret"
        self.loft_floor.visibility_room = anchor
        self.loft_floor.save()
        _busy(self.loft, ["Dain"])
        self.assertEqual(self.inside()["present_count"], 2)
        self.assertEqual(self.inside(client=self.client)["present_count"], 4)


def _activate(room, n):
    """Set up the same per-room data in every configuration of a cost test."""
    _busy(room, [f"Person {n}"], rp_now=True, scene=100 + n)


class TestInsideQueryCost(MapsApiTestCase):
    """
    A player's tile feed costs the same however many portal cells have
    interiors, and however many rooms are inside.

    The street always has three door rooms placed, so own-tile filtering
    (per room, unchanged) is not what is measured. For players,
    ``PlaneViewSet.get_queryset()`` -> ``visible_planes()`` costs per
    anchored plane in the database (an ``is_plane_visible`` call with a fresh
    tiles query on each). That cost is pre-existing and unrelated to portal
    cells, so every anchored stack exists in both configurations. Each
    capture follows a warm-up request, as on a live server: without
    ``MAPS_ROOM_VISIBILITY`` the room flags are read through Evennia's
    attribute cache, free when warm. After warm-up the idmapper answers
    ``ObjectDB.objects.get(pk=...)`` from its cache, so an ObjectDB-by-pk N+1
    would not show here; per-room lookups must go through ``RoomTile`` or
    ``pk__in`` queries, which these tests do see.
    """

    def setUp(self):
        super().setUp()
        ROOM_DATA.clear()
        STAFF_DATA.clear()
        self.account2.characters.add(self.char2)
        self.street = _make_plane("Street", zstack="world")
        self.doors = []
        for n in range(3):
            door = _make_room(f"Door {n}")
            placement.place_tile(door, self.street, n, 0)
            self.doors.append(door)
        self.url = f"{self.base}/planes/{self.street.pk}/tiles/"

    def capture(self):
        self.client2.get(self.url, format="json")
        with CaptureQueriesContext(connection) as queries:
            response = self.client2.get(self.url, format="json")
        tiles = {tile["room_id"]: tile for tile in response.data["results"]}
        return len(queries), tiles

    def private_interiors(self, rooms_each=3):
        halls = []
        for n in range(3):
            hall = _make_room(f"Home {n} hall")
            home = placement.create_private_stack(hall, f"Home {n}")
            for m in range(1, rooms_each):
                placement.place_tile(_make_room(f"Home {n} room {m}"), home, m, 0)
            _activate(hall, n)
            halls.append((home, hall))
        return halls

    def open_door(self, n, plane, room):
        set_nesting(plane, self.doors[n])
        _door(self.doors[n], room)

    def assert_busy(self, inside):
        """The roll-up really ran: something inside reached the cell."""
        self.assertTrue(
            inside["present_count"] or inside["has_active_scene"] or inside["rp_now"], inside
        )

    def assert_flat_in_doors(self, interiors):
        self.open_door(0, *interiors[0])
        small, tiles = self.capture()
        self.assert_busy(tiles[self.doors[0].pk]["inside"])
        for n in (1, 2):
            self.open_door(n, *interiors[n])
        large, tiles = self.capture()
        for door in self.doors:
            self.assert_busy(tiles[door.pk]["inside"])
        self.assertEqual(small, large)
        return tiles

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_flat_in_portal_cells_with_a_batch_policy(self):
        with _provider(_room_data_provider):
            self.assert_flat_in_doors(self.private_interiors())

    @override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.test_inside.hide_restricted")
    def test_flat_in_rooms_inside_with_a_batch_policy(self):
        with _provider(_room_data_provider):
            ((home, hall), *_) = self.private_interiors(rooms_each=2)
            self.open_door(0, home, hall)
            small, tiles = self.capture()
            self.assertEqual(tiles[self.doors[0].pk]["inside"]["present_count"], 1)
            for m in range(2, 6):
                room = _make_room(f"Extra {m}")
                placement.place_tile(room, home, m, 0)
                _activate(room, 10 + m)
            large, tiles = self.capture()
            self.assertEqual(tiles[self.doors[0].pk]["inside"]["present_count"], 5)
            self.assertEqual(small, large)

    def test_flat_in_portal_cells_under_the_default_rule(self):
        """The warm case: room flags come from Evennia's attribute cache."""
        interiors = []
        for n in range(3):
            plane = _make_plane(f"Shop {n}", zstack=f"shop-{n}")
            shop = _make_room(f"Shop {n} floor")
            placement.place_tile(shop, plane, 0, 0)
            placement.place_tile(_make_room(f"Shop {n} back"), plane, 1, 0)
            _activate(shop, n)
            interiors.append((plane, shop))
        with _provider(_room_data_provider):
            self.assert_flat_in_doors(interiors)

    def test_flat_in_portal_cells_with_the_real_providers_installed(self):
        """Whatever partners this game installed, with real data inside."""
        interiors = []
        for n in range(3):
            plane = _make_plane(f"Hall {n}", zstack=f"hall-{n}")
            hall = _make_room(f"Hall {n} floor")
            placement.place_tile(hall, plane, 0, 0)
            interiors.append((plane, hall))
        posers = [self.real_activity(hall, n) for n, (_, hall) in enumerate(interiors)]
        posers = [character for group in posers for character in group]
        if not self.has_real_inside_data:
            self.skipTest("no partner that answers inside overlays is installed")
        with self.connected(posers):
            tiles = self.assert_flat_in_doors(interiors)
        installed = apps.is_installed
        for door in self.doors:
            inside = tiles[door.pk]["inside"]
            self.assertIs(inside["has_active_scene"], installed("evennia_scenes"))
            self.assertEqual(
                len(inside["upcoming_events"]),
                int(installed("evennia_scenes") and installed("evennia_calendar")),
            )
            self.assertEqual(inside["present_count"], 2 if installed("evennia_social") else 0)
            self.assertIs(
                inside["rp_now"], installed("evennia_social") and installed("evennia_rptracker")
            )

    has_real_inside_data = False

    def real_activity(self, room, n):
        """A live public scene, an event and two posers in *room*, where installed."""
        posers = []
        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(title=f"Live {n}", room=room, creator=self.char1)
            self.has_real_inside_data = True
            if apps.is_installed("evennia_calendar"):
                from datetime import timedelta

                from evennia_calendar.models import CalendarEvent, SceneCalendarLink

                event = CalendarEvent.objects.create(
                    title=f"Event {n}", scheduled_time=timezone.now() + timedelta(days=1)
                )
                SceneCalendarLink.objects.create(event=event, scene_id=scene.pk)
        if apps.is_installed("evennia_social"):
            self.has_real_inside_data = True
            for m in range(2):
                posers.append(
                    create.create_object(
                        self.character_typeclass, key=f"Poser {n}-{m}", location=room, home=room
                    )
                )
            if apps.is_installed("evennia_rptracker"):
                self.pose(posers, room)
        return posers

    def pose(self, posers, room):
        import time

        from evennia_rptracker import tracker
        from evennia_rptracker.models import RPSession

        self.addCleanup(tracker._active_sessions.clear)
        now = time.time()
        for character in posers:
            session = RPSession.objects.create(
                character=character,
                character_name=character.key,
                room=room,
                room_name=room.key,
                status=RPSession.Status.ACTIVE,
                findable=True,
                activated_at=timezone.now(),
            )
            tracker._active_sessions[character.pk] = {
                "status": "active",
                "session_id": session.pk,
                "room_id": room.pk,
                "started_at": now - 360,
                "last_pose_at": now - 60,
                "pose_count": 4,
                "pending_pose_count": 0,
                "partner_pose_counts": {},
                "findable": True,
                "partner_findable": {},
            }

    def connected(self, characters):
        if not apps.is_installed("evennia_social"):
            return contextlib.nullcontext()
        return mock.patch(
            "evennia_social.social.get_connected_characters", return_value=list(characters)
        )


@override_settings(ROOT_URLCONF="evennia_maps.tests")
class TestStaticMapUnchanged(MapsWebTestCase):
    """The SVG map shows no activity inside: no portals, no presence, no ``inside``."""

    def setUp(self):
        super().setUp()
        ROOM_DATA.clear()
        STAFF_DATA.clear()
        SENT.clear()
        self.enterContext(_provider(_room_data_provider))
        self.street = _make_plane("Street", zstack="world")
        self.door_room = _make_room("Tavern door")
        placement.place_tile(self.door_room, self.street, 0, 0)
        tavern = _make_plane("Tavern", zstack="tavern")
        self.taproom = _make_room("Taproom")
        placement.place_tile(self.taproom, tavern, 0, 0)
        set_nesting(tavern, self.door_room)
        _door(self.door_room, self.taproom)
        _set("has_active_scene", self.taproom, True)
        _set("active_scenes", self.taproom, [{"id": 5, "title": "Taproom brawl"}])

    def test_the_svg_page_and_context_carry_nothing_from_inside(self):
        request = _attach(self.factory.get(f"/map/{self.street.pk}/"), self.account)
        response = PlaneMapView.as_view()(request, pk=self.street.pk)
        response.render()
        self.assertIn("Tavern door", response.content.decode())
        self.assertNotIn("Taproom brawl", response.content.decode())
        context = build_svg_context(visible_tiles_for_plane(self.street, staff=True), staff=True)
        self.assertTrue(context["tiles"])
        for tile in context["tiles"]:
            self.assertNotIn("inside", tile)
        for room_ids, _, _ in SENT:
            self.assertEqual(room_ids, {self.door_room.pk})

    def test_anonymous_svg_page_renders(self):
        request = _attach(self.factory.get(f"/map/{self.street.pk}/"), AnonymousUser())
        response = PlaneMapView.as_view()(request, pk=self.street.pk)
        response.render()
        self.assertNotIn("Taproom brawl", response.content.decode())
