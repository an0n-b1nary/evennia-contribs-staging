# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_maps: models, direction, placement, layout, listeners,
+map, and the whole web surface (views, templates, overlay seam, REST API).

EvenniaTest's stock DefaultRoom carries no terrain_tags state, so every
test case here sets room_typeclass to a local MapsTestRoom (MapsRoomMixin
+ DefaultRoom) — the same pattern evennia_social's test suite uses for
SocialRoomMixin. Plain create.create_object() calls for extra rooms
(room3, RoomA, etc.) use the same typeclass explicitly so terrain/mixin
behaviour is available uniformly, not just on the two EvenniaTest fixture
rooms.

This module doubles as a **test URLconf**. Cases that need the contrib's
own routes — anything reversing a URL, rendering a template, or driving
the DRF API — opt in with ``@override_settings(ROOT_URLCONF=__name__)``.
The stub partner routes below stand in for evennia_regions/scenes/calendar
so the outbound-link seam can be exercised without installing any of them,
which is the whole point of that seam.

Web tests require the [web] extra (djangorestframework, django-filter).

Run:
    evennia test evennia_maps --settings settings.py
"""

import contextlib
import json
import re
import time
from html import unescape
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError, connection, transaction
from django.http import Http404, HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from evennia.objects.objects import DefaultRoom
from evennia.utils import create
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns
from rest_framework.test import APIClient

from evennia_links.characters import web_character
from evennia_maps import direction, layout, placement
from evennia_maps.blending import edge_shapes
from evennia_maps.commands import CmdMap
from evennia_maps.detail import MAX_ITEMS, clean_item, clean_section
from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.overlays import (
    DEFAULT_OVERLAY_URL_NAMES,
    collect_overlays,
    overlay_url_names,
    overlay_url_templates,
)
from evennia_maps.permissions import is_room_web_visible, is_staff
from evennia_maps.signals import (
    collect_tile_detail,
    collect_tile_overlays,
    tile_placed,
    tile_removed,
)
from evennia_maps.typeclasses import MapsRoomMixin
from evennia_maps.views import (
    PlaneListView,
    PlaneLiveMapView,
    PlaneMapView,
    build_svg_context,
    tile_detail_url_template,
    tile_hangout_type,
    tiles_url_template,
    visible_tiles_for_plane,
)

ROOM_TYPECLASS = "evennia_maps.tests.MapsTestRoom"


# ---------------------------------------------------------------------------
# Test URLconf (see the module docstring)
# ---------------------------------------------------------------------------


def _stub_page(request, pk):
    """Stand-in for a partner contrib's detail page."""
    return HttpResponse(f"stub {pk}")


_STUB_URL_NAMES = {
    "room": "stub-room-detail",
    "region": "stub-region-detail",
    "scene": "stub-scene-detail",
    "event": "stub-event-detail",
}
"""MAPS_OVERLAY_URL_NAMES pointing at the stub routes below."""

_UNMOUNTED_URL_NAMES = {role: f"missing_partner:{role}" for role in DEFAULT_OVERLAY_URL_NAMES}
"""Explicitly unresolved routes, independent of the host game's link table."""


# Evennia's own routes come along because website/base.html — which every
# template here extends — reverses "index" and the account routes. Rendering
# against a URLconf without them fails with a NoReverseMatch that has nothing
# to do with this contrib.
urlpatterns = [
    path("map/", include(("evennia_maps.urls", "evennia_maps"))),
    path("api/v1/", include("evennia_maps.api.urls")),
    path("rooms/<int:pk>/", _stub_page, name="stub-room-detail"),
    path("regions/<int:pk>/", _stub_page, name="stub-region-detail"),
    path("scenes/<int:pk>/", _stub_page, name="stub-scene-detail"),
    path("events/<int:pk>/", _stub_page, name="stub-event-detail"),
    *evennia_default_urlpatterns,
]


class MapsTestRoom(MapsRoomMixin, DefaultRoom):
    """Test-local Room mixing in MapsRoomMixin."""


def _make_plane(name="Overworld", zstack="", elevation=0):
    return MapPlane.objects.create(name=name, zstack=zstack, elevation=elevation)


def _make_room(key):
    return create.create_object(ROOM_TYPECLASS, key=key)


def _blending(*order):
    """Settings for three terrains that blend, lowest first, and one that doesn't."""
    return override_settings(
        MAPS_TERRAIN_BLEND=list(order or ("water", "scrub", "forest")),
        MAPS_TERRAIN_PRECEDENCE=["forest", "water", "scrub", "hall"],
        MAPS_TERRAINS={
            "water": {"sprite": "/static/water.png"},
            "scrub": {"color": "#c5a76a"},
            "forest": {"sprite": "/static/forest.png"},
            "hall": {"sprite": "/static/hall.png"},
        },
        MAPS_TERRAIN_TILESET={},
    )


class MapsTestCase(EvenniaTest):
    room_typeclass = MapsTestRoom


class MapsCommandTestCase(EvenniaCommandTest):
    room_typeclass = MapsTestRoom


# ---------------------------------------------------------------------------
# MapPlane / RoomTile
# ---------------------------------------------------------------------------


class TestMapPlane(MapsTestCase):
    def test_create_plane(self):
        p = _make_plane("Overworld")
        self.assertEqual(p.name, "Overworld")
        self.assertEqual(p.zstack, "")
        self.assertEqual(p.elevation, 0)

    def test_str_returns_name(self):
        p = _make_plane("Skylands")
        self.assertEqual(str(p), "Skylands")

    def test_stacked_planes_share_zstack_at_different_elevations(self):
        _make_plane("Surface", zstack="overworld", elevation=0)
        underground = _make_plane("Underground", zstack="overworld", elevation=-1)
        self.assertEqual(underground.elevation, -1)

    def test_duplicate_elevation_in_same_zstack_rejected(self):
        _make_plane("Surface", zstack="overworld", elevation=0)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            _make_plane("Surface Duplicate", zstack="overworld", elevation=0)

    def test_multiple_standalone_planes_allowed_at_same_elevation(self):
        # zstack="" is exempt from the one-plane-per-elevation constraint,
        # so many interior planes can all sit at elevation=0.
        _make_plane("City Interior A", zstack="", elevation=0)
        _make_plane("City Interior B", zstack="", elevation=0)
        self.assertEqual(MapPlane.objects.filter(zstack="", elevation=0).count(), 2)


class TestRoomTile(MapsTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def test_create_tile(self):
        tile = RoomTile.objects.create(
            plane=self.plane, room=self.room1, x=0, y=0, room_name=self.room1.key
        )
        self.assertEqual(tile.room, self.room1)
        self.assertEqual((tile.x, tile.y), (0, 0))

    def test_str_contains_room_and_plane(self):
        tile = RoomTile.objects.create(
            plane=self.plane, room=self.room1, x=1, y=2, room_name="The Grand Hall"
        )
        self.assertIn("The Grand Hall", str(tile))
        self.assertIn(self.plane.name, str(tile))

    def test_unique_coordinate_per_plane(self):
        RoomTile.objects.create(plane=self.plane, room=self.room1, x=0, y=0)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            RoomTile.objects.create(plane=self.plane, room=self.room2, x=0, y=0)

    def test_same_coordinate_allowed_on_different_planes(self):
        other_plane = _make_plane("Underground", zstack="overworld", elevation=-1)
        RoomTile.objects.create(plane=self.plane, room=self.room1, x=0, y=0)
        tile = RoomTile.objects.create(plane=other_plane, room=self.room2, x=0, y=0)
        self.assertEqual((tile.x, tile.y), (0, 0))

    def test_one_tile_per_room(self):
        RoomTile.objects.create(plane=self.plane, room=self.room1, x=0, y=0)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            RoomTile.objects.create(plane=self.plane, room=self.room1, x=5, y=5)

    def test_room_delete_cascades_tile(self):
        RoomTile.objects.create(plane=self.plane, room=self.room1, x=0, y=0)
        self.room1.delete()
        self.assertFalse(RoomTile.objects.filter(plane=self.plane, x=0, y=0).exists())

    def test_plane_delete_cascades_tiles(self):
        RoomTile.objects.create(plane=self.plane, room=self.room1, x=0, y=0)
        self.plane.delete()
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())


# ---------------------------------------------------------------------------
# direction.resolve / get_offsets
# ---------------------------------------------------------------------------


class TestDirectionResolve(MapsTestCase):
    def _make_exit(self, key, aliases=None, location=None, destination=None):
        return create.create_object(
            self.exit_typeclass,
            key=key,
            aliases=aliases or [],
            location=location or self.room1,
            destination=destination or self.room2,
        )

    def test_resolve_matches_canonical_key(self):
        exit_obj = self._make_exit("n")
        self.assertEqual(direction.resolve(exit_obj), (0, 1, 0, "planar"))

    def test_resolve_matches_canonical_alias_case_insensitive(self):
        exit_obj = self._make_exit("Northward Path", aliases=["N"])
        self.assertEqual(direction.resolve(exit_obj), (0, 1, 0, "planar"))

    def test_resolve_matches_vertical_direction(self):
        exit_obj = self._make_exit("u")
        self.assertEqual(direction.resolve(exit_obj), (0, 0, 1, "vertical"))

    def test_resolve_matches_dig_style_full_name_without_alias(self):
        # `dig north=New Room` creates key="north" with no alias at all.
        # Registering only abbreviations would make the most common build
        # path invisible to the map.
        for key, expected in (
            ("north", (0, 1, 0, "planar")),
            ("southwest", (-1, -1, 0, "planar")),
            ("up", (0, 0, 1, "vertical")),
            ("down", (0, 0, -1, "vertical")),
        ):
            with self.subTest(key=key):
                self.assertEqual(direction.resolve(self._make_exit(key)), expected)

    def test_resolve_matches_tunnel_style_full_name_plus_alias(self):
        # `@tunnel ne` creates key="northeast" with alias "ne".
        exit_obj = self._make_exit("northeast", aliases=["ne"])
        self.assertEqual(direction.resolve(exit_obj), (1, 1, 0, "planar"))

    def test_resolve_rejects_free_form_exit(self):
        exit_obj = self._make_exit("rickety wooden ladder")
        self.assertIsNone(direction.resolve(exit_obj))

    def test_resolve_rejects_portal_directions(self):
        # in/out are real Evennia @tunnel directions and are in the table as
        # no-offset kinds (they tag and trigger exits), but resolve() returns
        # layout directions only: portal-ness is inferred from geometry,
        # never from a direction offset. EvenniaTest's fixture exit is keyed
        # "out".
        self.assertIsNone(direction.resolve(self.exit))
        self.assertIsNone(direction.resolve(self._make_exit("in")))

    def test_get_offsets_merges_settings_override(self):
        with self.settings(MAPS_DIRECTION_OFFSETS={"n": (0, 2, 0, "planar")}):
            offsets = direction.get_offsets()
            self.assertEqual(offsets["n"], (0, 2, 0, "planar"))
            # Unrelated entries are untouched by the override.
            self.assertEqual(offsets["s"], (0, -1, 0, "planar"))

    def test_abbreviation_and_full_name_agree(self):
        """Guard against editing one spelling of a direction but not the other."""
        for abbrev, full in (
            ("n", "north"),
            ("s", "south"),
            ("e", "east"),
            ("w", "west"),
            ("ne", "northeast"),
            ("nw", "northwest"),
            ("se", "southeast"),
            ("sw", "southwest"),
            ("u", "up"),
            ("d", "down"),
        ):
            with self.subTest(direction=full):
                offsets = direction.DEFAULT_DIRECTION_OFFSETS
                self.assertEqual(offsets[abbrev], offsets[full])

    def test_opposite_directions_cancel(self):
        """n/s, e/w, u/d must be exact inverses or layout drifts."""
        offsets = direction.DEFAULT_DIRECTION_OFFSETS
        for a, b in (("n", "s"), ("e", "w"), ("ne", "sw"), ("nw", "se"), ("u", "d")):
            with self.subTest(pair=f"{a}/{b}"):
                ax, ay, az, _ = offsets[a]
                bx, by, bz, _ = offsets[b]
                self.assertEqual((ax + bx, ay + by, az + bz), (0, 0, 0))


# ---------------------------------------------------------------------------
# placement
# ---------------------------------------------------------------------------


class TestPlaceTile(MapsTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def test_place_creates_tile(self):
        tile = placement.place_tile(self.room1, self.plane, 0, 0)
        self.assertEqual((tile.plane, tile.x, tile.y), (self.plane, 0, 0))
        self.assertEqual(tile.room_name, self.room1.key)

    def test_place_is_idempotent_at_same_cell(self):
        first = placement.place_tile(self.room1, self.plane, 2, 3)
        second = placement.place_tile(self.room1, self.plane, 2, 3)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(RoomTile.objects.filter(room=self.room1).count(), 1)

    def test_place_moves_existing_tile(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        moved = placement.place_tile(self.room1, self.plane, 5, 5)
        self.assertEqual((moved.x, moved.y), (5, 5))
        self.assertEqual(RoomTile.objects.filter(room=self.room1).count(), 1)

    def test_place_returns_conflict_when_cell_held(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        result = placement.place_tile(self.room2, self.plane, 0, 0)
        self.assertIsInstance(result, placement.Conflict)
        self.assertEqual(result.holder.room_id, self.room1.id)
        # No tile was written for room2.
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_place_sets_pinned_flag(self):
        tile = placement.place_tile(self.room1, self.plane, 0, 0, pinned=True)
        self.assertTrue(tile.pinned)


class TestPlaceRelative(MapsTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()
        placement.place_tile(self.room1, self.plane, 0, 0)

    def _make_exit(self, key, location, destination, aliases=None):
        return create.create_object(
            self.exit_typeclass,
            key=key,
            aliases=aliases or [],
            location=location,
            destination=destination,
        )

    def test_free_form_exit_is_ignored(self):
        exit_obj = self._make_exit("rickety ladder", self.room1, self.room2)
        self.assertIsNone(placement.place_relative(self.room1, exit_obj))
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_exit_with_no_destination_is_ignored(self):
        # DefaultExit.basetype_setup() self-loops destination to location
        # when none is given at creation, so a destination-less exit is
        # only reachable by clearing db_destination after the fact.
        exit_obj = self._make_exit("n", self.room1, self.room2)
        exit_obj.db_destination = None
        exit_obj.save()
        self.assertIsNone(placement.place_relative(self.room1, exit_obj))

    def test_unmapped_source_is_ignored(self):
        room3 = _make_room("Room3")
        exit_obj = self._make_exit("n", room3, self.room2)
        self.assertIsNone(placement.place_relative(room3, exit_obj))

    def test_planar_exit_places_destination_offset(self):
        exit_obj = self._make_exit("n", self.room1, self.room2)
        tile = placement.place_relative(self.room1, exit_obj)
        self.assertEqual((tile.plane, tile.x, tile.y), (self.plane, 0, 1))

    def test_planar_exit_is_idempotent(self):
        exit_obj = self._make_exit("n", self.room1, self.room2)
        first = placement.place_relative(self.room1, exit_obj)
        second = placement.place_relative(self.room1, exit_obj)
        self.assertEqual(first.pk, second.pk)

    def test_destination_already_elsewhere_is_conflict(self):
        other_plane = _make_plane("Other")
        placement.place_tile(self.room2, other_plane, 9, 9)
        exit_obj = self._make_exit("n", self.room1, self.room2)
        result = placement.place_relative(self.room1, exit_obj)
        self.assertIsInstance(result, placement.Conflict)

    def test_destination_cell_held_by_other_room_is_conflict(self):
        room3 = _make_room("Room3")
        placement.place_tile(room3, self.plane, 0, 1)
        exit_obj = self._make_exit("n", self.room1, self.room2)
        result = placement.place_relative(self.room1, exit_obj)
        self.assertIsInstance(result, placement.Conflict)
        self.assertEqual(result.holder.room_id, room3.id)

    def test_vertical_exit_creates_stacked_plane(self):
        stacked_plane = _make_plane("Surface Stack", zstack="overworld", elevation=0)
        placement.place_tile(self.room1, stacked_plane, 3, 4)
        exit_obj = self._make_exit("up", self.room1, self.room2)
        tile = placement.place_relative(self.room1, exit_obj)
        self.assertEqual((tile.x, tile.y), (3, 4))
        self.assertEqual(tile.plane.zstack, "overworld")
        self.assertEqual(tile.plane.elevation, 1)

    def test_vertical_exit_from_standalone_plane_is_ignored(self):
        # self.plane has zstack="" — no stack to move within.
        exit_obj = self._make_exit("up", self.room1, self.room2)
        self.assertIsNone(placement.place_relative(self.room1, exit_obj))

    def test_vertical_conflict_does_not_leave_an_orphan_plane(self):
        # `dig up` to a room that's already mapped elsewhere declines to
        # write a tile — so it must not have created the destination
        # plane on the way to that decision, or every such attempt
        # leaves an empty plane behind.
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        elsewhere = _make_plane("Elsewhere")
        placement.place_tile(self.room1, surface, 0, 0)
        placement.place_tile(self.room2, elsewhere, 9, 9)
        exit_obj = self._make_exit("up", self.room1, self.room2)
        result = placement.place_relative(self.room1, exit_obj)
        self.assertIsInstance(result, placement.Conflict)
        self.assertFalse(MapPlane.all_objects.filter(zstack="overworld", elevation=1).exists())

    def test_vertical_exit_to_correctly_placed_destination_is_a_noop(self):
        # The other early return: the destination is already exactly
        # where this exit computes, on a stacked plane that does exist.
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        sky = _make_plane("Sky", zstack="overworld", elevation=1)
        placement.place_tile(self.room1, surface, 2, 3)
        existing = placement.place_tile(self.room2, sky, 2, 3)
        exit_obj = self._make_exit("up", self.room1, self.room2)
        result = placement.place_relative(self.room1, exit_obj)
        self.assertEqual(result.pk, existing.pk)

    def test_vertical_exit_reuses_archived_stacked_plane(self):
        # MapPlane.objects is an ArchivedManager, but the
        # evennia_maps_one_plane_per_elevation constraint is enforced by
        # the DB regardless of archive state — looking the neighbour up
        # through the default manager would miss the archived row, try
        # to create a duplicate, and raise IntegrityError.
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        sky = _make_plane("Sky", zstack="overworld", elevation=1)
        sky.archive()
        placement.place_tile(self.room1, surface, 0, 0)
        exit_obj = self._make_exit("up", self.room1, self.room2)
        tile = placement.place_relative(self.room1, exit_obj)
        self.assertEqual(tile.plane_id, sky.id)
        self.assertEqual(MapPlane.all_objects.filter(zstack="overworld", elevation=1).count(), 1)


class TestResolveStackedPlane(MapsTestCase):
    def test_standalone_plane_has_no_neighbour(self):
        standalone = _make_plane("Interior", zstack="", elevation=0)
        self.assertIsNone(placement.resolve_stacked_plane(standalone, 1))

    def test_scaffolds_missing_neighbour(self):
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        plane = placement.resolve_stacked_plane(surface, -1)
        self.assertEqual((plane.zstack, plane.elevation), ("overworld", -1))

    def test_is_idempotent(self):
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        first = placement.resolve_stacked_plane(surface, 1)
        second = placement.resolve_stacked_plane(surface, 1)
        self.assertEqual(first.id, second.id)

    def test_finds_archived_neighbour_without_duplicating(self):
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        sky = _make_plane("Sky", zstack="overworld", elevation=1)
        sky.archive()
        self.assertEqual(placement.resolve_stacked_plane(surface, 1).id, sky.id)


class TestPlaneKey(MapsTestCase):
    def test_key_from_object_matches_key_from_id(self):
        # layout._validate builds cell keys from values_list rows (pk
        # only) and looks them up against keys built from plane objects.
        # If these two spellings drift, every lookup silently misses and
        # blocked moves stop being reported at all — a failure with no
        # obvious symptom, so it gets a direct test.
        plane = _make_plane()
        self.assertEqual(placement.plane_key(plane), placement.plane_key_for_id(plane.pk))

    def test_pending_plane_does_not_collide_with_a_real_plane(self):
        plane = _make_plane("Real", zstack="overworld", elevation=0)
        pending = placement.PendingPlane("overworld", 1)
        self.assertNotEqual(placement.plane_key(plane), placement.plane_key(pending))

    def test_distinct_pending_planes_have_distinct_keys(self):
        # The reason cells can't key on plane_id alone: two different
        # not-yet-created planes would both key on None.
        up = placement.PendingPlane("overworld", 1)
        down = placement.PendingPlane("overworld", -1)
        self.assertNotEqual(placement.plane_key(up), placement.plane_key(down))


class TestMoveUnplacePin(MapsTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def test_move_unplaced_room_returns_none(self):
        self.assertIsNone(placement.move_tile(self.room1, 1, 1))

    def test_move_repositions_tile(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        moved = placement.move_tile(self.room1, 4, 4)
        self.assertEqual((moved.x, moved.y), (4, 4))

    def test_move_returns_conflict(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 1)
        result = placement.move_tile(self.room1, 1, 1)
        self.assertIsInstance(result, placement.Conflict)

    def test_move_refreshes_denormalized_snapshot(self):
        # Both write paths must leave the snapshot in the same state, or
        # +map/check reports drift that depends only on which one ran.
        placement.place_tile(self.room1, self.plane, 0, 0)
        with self.settings(MAPS_TERRAIN_PRECEDENCE=["forest"]):
            self.room1.terrain_tags = {"forest"}
            self.room1.key = "Renamed Room"
            moved = placement.move_tile(self.room1, 4, 4)
        self.assertEqual(moved.terrain, "forest")
        self.assertEqual(moved.room_name, "Renamed Room")

    def test_unplace_removes_tile(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        self.assertTrue(placement.unplace_tile(self.room1))
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())

    def test_unplace_returns_false_when_unmapped(self):
        self.assertFalse(placement.unplace_tile(self.room1))

    def test_set_pin_toggles_flag(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        tile = placement.set_pin(self.room1, True)
        self.assertTrue(tile.pinned)
        tile = placement.set_pin(self.room1, False)
        self.assertFalse(tile.pinned)

    def test_set_pin_on_unmapped_room_returns_none(self):
        self.assertIsNone(placement.set_pin(self.room1, True))


class TestApplyPlan(MapsTestCase):
    """
    Unit tests for placement.apply_plan().

    Move objects are built by hand (rather than via layout.plan()) so
    these tests exercise apply_plan() in isolation from the BFS/fixed
    point that normally produces them.
    """

    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def _move(self, room, plane, x, y, *, created):
        return layout.Move(room=room, plane=plane, x=x, y=y, created=created, pinned=False)

    def test_writes_a_new_room(self):
        result = layout.ReflowPlan(
            report=layout.LayoutReport(),
            moves=[self._move(self.room1, self.plane, 3, 4, created=True)],
        )
        written = placement.apply_plan(result)
        self.assertEqual(written, 1)
        tile = RoomTile.objects.get(room=self.room1)
        self.assertEqual((tile.plane, tile.x, tile.y), (self.plane, 3, 4))

    def test_moves_an_existing_room(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        result = layout.ReflowPlan(
            report=layout.LayoutReport(),
            moves=[self._move(self.room1, self.plane, 5, 5, created=False)],
        )
        placement.apply_plan(result)
        tile = RoomTile.objects.get(room=self.room1)
        self.assertEqual((tile.x, tile.y), (5, 5))
        self.assertEqual(RoomTile.objects.filter(room=self.room1).count(), 1)

    def test_only_moves_are_written_not_pinned_skips_or_blocked(self):
        # pinned_skips and blocked are reports for the caller to render,
        # not instructions — apply_plan must not act on them.
        blocked = layout.Blocked(
            room=self.room2, plane=self.plane, x=1, y=1, holder_room_id=self.room1.id
        )
        result = layout.ReflowPlan(
            report=layout.LayoutReport(),
            moves=[],
            pinned_skips=[(self.room1, self.plane, 0, 0)],
            blocked=[blocked],
        )
        written = placement.apply_plan(result)
        self.assertEqual(written, 0)
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_rotates_a_two_cycle(self):
        # RoomA and RoomB swap cells — the case ordered in-place writes
        # cannot handle (neither cell is ever free to write to first),
        # which is why apply_plan deletes every mover before recreating
        # any of them.
        room_a = _make_room("RoomA")
        room_b = _make_room("RoomB")
        placement.place_tile(room_a, self.plane, 0, 0)
        placement.place_tile(room_b, self.plane, 1, 0)
        result = layout.ReflowPlan(
            report=layout.LayoutReport(),
            moves=[
                self._move(room_a, self.plane, 1, 0, created=False),
                self._move(room_b, self.plane, 0, 0, created=False),
            ],
        )
        written = placement.apply_plan(result)
        self.assertEqual(written, 2)
        self.assertEqual(
            (RoomTile.objects.get(room=room_a).x, RoomTile.objects.get(room=room_a).y), (1, 0)
        )
        self.assertEqual(
            (RoomTile.objects.get(room=room_b).x, RoomTile.objects.get(room=room_b).y), (0, 0)
        )

    def test_materialises_a_pending_plane(self):
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        pending = placement.PendingPlane("overworld", 1)
        result = layout.ReflowPlan(
            report=layout.LayoutReport(),
            moves=[self._move(self.room1, pending, 0, 0, created=True)],
        )
        placement.apply_plan(result)
        real_plane = MapPlane.all_objects.get(zstack="overworld", elevation=1)
        self.assertEqual(real_plane.name, pending.name)
        tile = RoomTile.objects.get(room=self.room1)
        self.assertEqual(tile.plane_id, real_plane.id)
        # Surface (elevation 0) is untouched — confirms the right plane
        # was created, not a duplicate of an unrelated one.
        self.assertNotEqual(real_plane.id, surface.id)

    def test_preserves_created_flag_on_the_signal(self):
        # apply_plan defers tile_placed to transaction.on_commit, which
        # never fires under a transactional TestCase — captureOnCommitCallbacks
        # runs the callbacks so the payload can be asserted at all.
        received = []

        def _on_tile_placed(sender, tile, actor, created, **kwargs):
            received.append((tile.room_id, created))

        tile_placed.connect(_on_tile_placed)
        try:
            new_room = _make_room("NewRoom")
            placement.place_tile(self.room1, self.plane, 0, 0)
            result = layout.ReflowPlan(
                report=layout.LayoutReport(),
                moves=[
                    self._move(new_room, self.plane, 1, 0, created=True),
                    self._move(self.room1, self.plane, 2, 0, created=False),
                ],
            )
            with self.captureOnCommitCallbacks(execute=True):
                placement.apply_plan(result)
        finally:
            tile_placed.disconnect(_on_tile_placed)

        by_room = dict(received)
        self.assertTrue(by_room[new_room.id])
        self.assertFalse(by_room[self.room1.id])

    def test_does_not_signal_when_an_enclosing_transaction_rolls_back(self):
        # The reason for on_commit rather than "fire after the atomic
        # block": apply_plan is normally nested inside the caller's
        # transaction, so leaving its own block is a savepoint release,
        # not a commit. A receiver must not be told about writes that
        # the outer transaction then discards.
        received = []

        def _on_tile_placed(sender, **kwargs):
            received.append(kwargs["tile"].room_id)

        tile_placed.connect(_on_tile_placed)
        try:
            result = layout.ReflowPlan(
                report=layout.LayoutReport(),
                moves=[self._move(self.room1, self.plane, 1, 0, created=True)],
            )
            # Ordering matters: capture outermost, then suppress, then
            # atomic — atomic must see the exception to roll back, and
            # suppress catches it only after that has happened.
            with (
                self.captureOnCommitCallbacks(execute=True),
                contextlib.suppress(RuntimeError),
                transaction.atomic(),
            ):
                placement.apply_plan(result)
                raise RuntimeError("caller fails after apply_plan succeeded")
        finally:
            tile_placed.disconnect(_on_tile_placed)

        self.assertEqual(received, [])
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())

    def test_returns_zero_for_an_empty_plan(self):
        result = layout.ReflowPlan(report=layout.LayoutReport())
        self.assertEqual(placement.apply_plan(result), 0)

    def test_raises_integrity_error_when_target_taken_between_plan_and_apply(self):
        # Simulates the exit-creation listener writing a tile after
        # layout.plan() computed its snapshot but before this call runs —
        # the race apply_plan()'s docstring calls out. Nothing is
        # written; the whole transaction rolls back.
        result = layout.ReflowPlan(
            report=layout.LayoutReport(),
            moves=[self._move(self.room1, self.plane, 5, 5, created=True)],
        )
        intruder = _make_room("Intruder")
        placement.place_tile(intruder, self.plane, 5, 5)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            placement.apply_plan(result)
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------


class TestWalk(MapsTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def _link(self, key, source, destination, aliases=None):
        return create.create_object(
            self.exit_typeclass,
            key=key,
            aliases=aliases or [],
            location=source,
            destination=destination,
        )

    def test_walk_requires_origin_tile(self):
        with self.assertRaises(ValueError):
            layout.walk(self.room1)

    def test_walk_includes_origin_as_unchanged(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        self.assertEqual(len(report.assignments), 1)
        room, plane, x, y, unchanged = report.assignments[0]
        self.assertEqual((room, plane, x, y, unchanged), (self.room1, self.plane, 0, 0, True))

    def test_walk_proposes_unplaced_neighbor(self):
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        proposed = {(r.id, x, y) for r, _, x, y, _ in report.assignments}
        self.assertIn((self.room2.id, 0, 1), proposed)
        # Confirms this was proposed by walk(), not already written.
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_walk_marks_already_correct_neighbor_unchanged(self):
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room2, self.plane, 0, 1)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        match = [a for a in report.assignments if a[0] == self.room2]
        self.assertEqual(len(match), 1)
        self.assertTrue(match[0][4])

    def test_walk_flags_coordinate_conflict(self):
        # room3 is not reachable from room1, so it takes no part in this
        # reflow — its tile really will still be at (0,1) afterwards.
        room3 = _make_room("Room3")
        self._link("n", self.room1, self.room2)
        placement.place_tile(room3, self.plane, 0, 1)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        conflict_rooms = {c.room.id for c in report.conflicts}
        self.assertIn(self.room2.id, conflict_rooms)
        held = next(c for c in report.conflicts if c.room.id == self.room2.id)
        self.assertEqual(held.reason, layout.CELL_HELD)
        self.assertEqual(held.holder_room_id, room3.id)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())
        # A conflicted position is never offered as an assignment.
        self.assertNotIn(self.room2.id, {r.id for r, *_ in report.assignments})

    def test_walk_does_not_flag_rooms_that_are_themselves_moving(self):
        # Inserting a room into a corridor shifts everything downstream
        # one cell east, so each room wants the cell its predecessor
        # currently holds. Those predecessors are moving too, so none of
        # it is a real conflict — but validating against pre-reflow
        # state reported one false conflict per room in the corridor.
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 0)
        placement.place_tile(room3, self.plane, 2, 0)

        report = layout.walk(self.room1)

        self.assertEqual(report.conflicts, [])
        proposed = {r.id: (x, y) for r, _, x, y, _ in report.assignments}
        self.assertEqual(proposed[room_new.id], (1, 0))
        self.assertEqual(proposed[self.room2.id], (2, 0))
        self.assertEqual(proposed[room3.id], (3, 0))

    def test_walk_flags_two_rooms_resolving_to_one_cell(self):
        # Both spellings resolve to the same offset, so room2 and room3
        # are each proposed for (0,1). First claim wins, second is
        # reported as contested rather than silently overwriting.
        room3 = _make_room("Room3")
        self._link("n", self.room1, self.room2)
        self._link("north", self.room1, room3)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        contested = [c for c in report.conflicts if c.reason == layout.CELL_CONTESTED]
        self.assertEqual(len(contested), 1)
        self.assertEqual((contested[0].x, contested[0].y), (0, 1))

    def test_walk_flags_room_reachable_at_two_coordinates(self):
        # room1 -n-> room2 puts room2 at (0,1); room1 -e-> room3 -n->
        # room2 puts it at (1,1). The plan calls for detecting exactly
        # this, but the second path used to be dropped in silence.
        room3 = _make_room("Room3")
        self._link("n", self.room1, self.room2)
        self._link("e", self.room1, room3)
        self._link("n", room3, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        ambiguous = [c for c in report.conflicts if c.reason == layout.ROOM_AMBIGUOUS]
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0].room.id, self.room2.id)
        self.assertIsNone(ambiguous[0].holder_room_id)

    def test_walk_ignores_free_form_exits(self):
        # EvenniaTest's fixture already creates a free-form "out" exit
        # room1 -> room2, so this adds a second one.
        self._link("a rickety ladder", self.room1, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        self.assertEqual(len(report.unmapped_exits), 2)
        proposed_rooms = {r.id for r, *_ in report.assignments}
        self.assertNotIn(self.room2.id, proposed_rooms)

    def test_walk_multi_hop_chain(self):
        room3 = _make_room("Room3")
        self._link("n", self.room1, self.room2)
        self._link("n", self.room2, room3)
        placement.place_tile(self.room1, self.plane, 0, 0)
        report = layout.walk(self.room1)
        proposed = {(r.id, x, y) for r, _, x, y, _ in report.assignments}
        self.assertIn((self.room2.id, 0, 1), proposed)
        self.assertIn((room3.id, 0, 2), proposed)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())
        self.assertFalse(RoomTile.objects.filter(room=room3).exists())

    def test_walk_vertical_resolves_pending_plane_without_creating_it(self):
        # walk() must never write a MapPlane row for a stacked plane that
        # doesn't exist yet — a dry run (or a plan that's never applied)
        # would otherwise leave an empty scaffold behind every time.
        stacked = _make_plane("Stack", zstack="overworld", elevation=0)
        self._link("up", self.room1, self.room2)
        placement.place_tile(self.room1, stacked, 0, 0)
        report = layout.walk(self.room1)
        match = next(a for a in report.assignments if a[0] == self.room2)
        self.assertEqual((match[1].zstack, match[1].elevation), ("overworld", 1))
        self.assertIsInstance(match[1], placement.PendingPlane)
        self.assertFalse(MapPlane.all_objects.filter(zstack="overworld", elevation=1).exists())

    def test_walk_does_not_write_room_tiles(self):
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        layout.walk(self.room1)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_walk_reuses_archived_stacked_plane(self):
        # Regression: walk() went through MapPlane.objects (an
        # ArchivedManager), so an archived neighbour plane was invisible
        # and the scaffolding get_or_create hit the DB-level
        # evennia_maps_one_plane_per_elevation constraint. Unlike the
        # listener, +map/reflow has no try/except — this surfaced as a
        # traceback.
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        sky = _make_plane("Sky", zstack="overworld", elevation=1)
        sky.archive()
        self._link("up", self.room1, self.room2)
        placement.place_tile(self.room1, surface, 0, 0)
        report = layout.walk(self.room1)
        match = next(a for a in report.assignments if a[0] == self.room2)
        self.assertEqual(match[1].id, sky.id)


class TestPlan(MapsTestCase):
    """Unit tests for layout.plan() — the fixed-point pass on top of walk()."""

    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def _link(self, key, source, destination):
        return create.create_object(
            self.exit_typeclass, key=key, location=source, destination=destination
        )

    def test_requires_origin_tile(self):
        with self.assertRaises(ValueError):
            layout.plan(self.room1)

    def test_matches_walk_when_nothing_is_blocked(self):
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        result = layout.plan(self.room1)
        self.assertEqual(result.blocked, [])
        self.assertEqual(result.pinned_skips, [])
        moved = {(m.room.id, m.x, m.y) for m in result.moves}
        self.assertIn((self.room2.id, 0, 1), moved)

    def test_move_created_flag_true_for_new_room(self):
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        result = layout.plan(self.room1)
        move = next(m for m in result.moves if m.room.id == self.room2.id)
        self.assertTrue(move.created)

    def test_move_created_flag_false_for_repositioned_room(self):
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 9, 9)
        result = layout.plan(self.room1)
        move = next(m for m in result.moves if m.room.id == self.room2.id)
        self.assertFalse(move.created)
        self.assertEqual((move.x, move.y), (0, 1))

    def test_pinned_target_blocks_the_mover(self):
        # RoomA wants (1,0), which Pinned already occupies. Pinned itself
        # proposes a move to (2,0) (which is free), but never actually
        # goes there — so RoomA can never have (1,0).
        room_a = _make_room("RoomA")
        pinned = _make_room("Pinned")
        self._link("e", self.room1, room_a)
        self._link("e", room_a, pinned)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(pinned, self.plane, 1, 0, pinned=True)

        result = layout.plan(self.room1)

        self.assertEqual(result.moves, [])
        self.assertEqual(len(result.pinned_skips), 1)
        self.assertEqual(result.pinned_skips[0][0], pinned)
        self.assertEqual(len(result.blocked), 1)
        self.assertEqual(result.blocked[0].room, room_a)
        self.assertEqual(result.blocked[0].reason, layout.BLOCKED_BY_PINNED)
        self.assertEqual(result.blocked[0].holder_room_id, pinned.id)

    def test_immovable_participant_blocks_the_mover(self):
        # RoomB is reachable (a participant) and wants (2,0), which an
        # outsider holds — so RoomB is cell_held-conflicted and never
        # moves. RoomA wants RoomB's *current* cell, so RoomA is blocked
        # even though RoomB isn't pinned.
        room_a = _make_room("RoomA")
        room_b = _make_room("RoomB")
        outsider = _make_room("Outsider")
        self._link("e", self.room1, room_a)
        self._link("e", room_a, room_b)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(room_b, self.plane, 1, 0)
        placement.place_tile(outsider, self.plane, 2, 0)

        result = layout.plan(self.room1)

        moved_room_ids = {m.room.id for m in result.moves}
        self.assertNotIn(room_a.id, moved_room_ids)
        self.assertNotIn(room_b.id, moved_room_ids)
        blocked_by_room = {b.room.id: b for b in result.blocked}
        self.assertEqual(blocked_by_room[room_a.id].reason, layout.BLOCKED_BY_IMMOVABLE)
        self.assertEqual(blocked_by_room[room_a.id].holder_room_id, room_b.id)
        # RoomB itself never appears in .blocked — its own rejection is
        # already reported as a cell_held conflict.
        self.assertNotIn(room_b.id, blocked_by_room)
        conflicted_ids = {c.room.id for c in result.report.conflicts}
        self.assertIn(room_b.id, conflicted_ids)

    def test_cascade_blocks_transitively(self):
        # Room1 -> RoomNew -> Room2 -> Room3(pinned). Inserting RoomNew
        # wants Room2's current cell, but Room2 is itself blocked (it
        # wants Room3's current cell, and Room3 is pinned) — so RoomNew
        # is blocked too, one level removed from the pin.
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 0)
        placement.place_tile(room3, self.plane, 2, 0, pinned=True)

        result = layout.plan(self.room1)

        self.assertEqual(result.moves, [])
        self.assertEqual(len(result.pinned_skips), 1)
        blocked_by_room = {b.room.id: b for b in result.blocked}
        self.assertEqual(blocked_by_room[self.room2.id].reason, layout.BLOCKED_BY_PINNED)
        self.assertEqual(blocked_by_room[room_new.id].reason, layout.BLOCKED_BY_BLOCKED)
        self.assertEqual(blocked_by_room[room_new.id].holder_room_id, self.room2.id)

    def test_cascade_from_an_outsider_blocked_tail(self):
        # The design doc's motivating example for the fixed point, and
        # the shape a single-pass check gets wrong by exactly one room:
        # Room1(0,0)-Room2(1,0)-Room3(2,0) with an outsider parked at
        # (3,0), inserting RoomNew. Room3 is cell_held-conflicted by the
        # outsider so it never moves; Room2 is blocked by Room3; and
        # RoomNew is blocked by Room2 — which a single pass would miss,
        # since Room2 is a mover and so "looks" like it will vacate.
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        outsider = _make_room("Outsider")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 0)
        placement.place_tile(room3, self.plane, 2, 0)
        placement.place_tile(outsider, self.plane, 3, 0)

        result = layout.plan(self.room1)

        self.assertEqual(result.moves, [])
        blocked_by_room = {b.room.id: b for b in result.blocked}
        self.assertEqual(set(blocked_by_room), {self.room2.id, room_new.id})
        self.assertEqual(blocked_by_room[self.room2.id].reason, layout.BLOCKED_BY_IMMOVABLE)
        self.assertEqual(blocked_by_room[self.room2.id].holder_room_id, room3.id)
        self.assertEqual(blocked_by_room[room_new.id].reason, layout.BLOCKED_BY_BLOCKED)
        self.assertEqual(blocked_by_room[room_new.id].holder_room_id, self.room2.id)
        # Room3's own rejection stays a conflict, not a block.
        self.assertEqual([c.room.id for c in result.report.conflicts], [room3.id])

    def test_corridor_insert_has_no_blockers(self):
        # The regression this whole change exists for: inserting a room
        # into an unobstructed corridor must produce a full move set, not
        # a chain of blocks.
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 0)
        placement.place_tile(room3, self.plane, 2, 0)

        result = layout.plan(self.room1)

        self.assertEqual(result.blocked, [])
        moved = {m.room.id: (m.x, m.y) for m in result.moves}
        self.assertEqual(moved[room_new.id], (1, 0))
        self.assertEqual(moved[self.room2.id], (2, 0))
        self.assertEqual(moved[room3.id], (3, 0))

    def test_branch_unaffected_by_a_blocked_sibling_branch(self):
        # Two branches off the origin; one is obstructed by a pinned
        # tile, the other is clear. The clear branch must still move.
        blocked_branch = _make_room("Blocked")
        pinned = _make_room("Pinned")
        clear_branch = _make_room("Clear")
        self._link("e", self.room1, blocked_branch)
        self._link("e", blocked_branch, pinned)
        self._link("n", self.room1, clear_branch)
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(pinned, self.plane, 1, 0, pinned=True)

        result = layout.plan(self.room1)

        blocked_ids = {b.room.id for b in result.blocked}
        self.assertIn(blocked_branch.id, blocked_ids)
        moved = {m.room.id: (m.x, m.y) for m in result.moves}
        self.assertEqual(moved[clear_branch.id], (0, 1))


# ---------------------------------------------------------------------------
# listeners
# ---------------------------------------------------------------------------


class TestExitCreationListener(MapsTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def test_dig_style_exit_auto_places_destination(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        create.create_object(
            self.exit_typeclass, key="north", location=self.room1, destination=self.room2
        )
        tile = RoomTile.objects.filter(room=self.room2).first()
        self.assertIsNotNone(tile)
        self.assertEqual((tile.x, tile.y), (0, 1))

    def test_exit_from_unmapped_source_does_nothing(self):
        create.create_object(
            self.exit_typeclass, key="north", location=self.room1, destination=self.room2
        )
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_non_exit_object_creation_does_not_place_anything(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        create.create_object(
            self.object_typeclass, key="A Rock", location=self.room1, home=self.room1
        )
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_free_form_exit_does_not_auto_place(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        create.create_object(
            self.exit_typeclass,
            key="a rickety ladder",
            location=self.room1,
            destination=self.room2,
        )
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_conflicting_placement_does_not_raise(self):
        room3 = _make_room("Room3")
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(room3, self.plane, 0, 1)
        # Should not raise even though (0,1) is already held by room3 —
        # the listener swallows placement.Conflict via place_relative's
        # normal return path, and any unexpected exception is logged,
        # not propagated (a mapping failure must never break dig).
        create.create_object(
            self.exit_typeclass, key="north", location=self.room1, destination=self.room2
        )
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())


class TestTileRemoved(MapsTestCase):
    """tile_removed reaches listeners for every way a RoomTile is deleted."""

    def setUp(self):
        super().setUp()
        self.plane = _make_plane()
        self.received = []
        tile_removed.connect(self._on_removed)
        self.addCleanup(tile_removed.disconnect, self._on_removed)

    def _on_removed(self, sender, **kwargs):
        self.received.append((kwargs["room_id"], kwargs["plane_id"], kwargs["x"], kwargs["y"]))

    def _admin(self):
        from django.contrib import admin

        from evennia_maps.admin import RoomTileAdmin

        return RoomTileAdmin(RoomTile, admin.site)

    # Each path deletes `room`'s tile on `plane` its own way.

    def _unplace(self, room, plane):
        placement.unplace_tile(room)

    def _reflow_mover(self, room, plane):
        move = layout.Move(room=room, plane=plane, x=4, y=4, created=False, pinned=False)
        placement.apply_plan(layout.ReflowPlan(report=layout.LayoutReport(), moves=[move]))

    def _plane_queryset_delete(self, room, plane):
        MapPlane.objects.filter(pk=plane.pk).delete()

    def _room_delete(self, room, plane):
        room.delete()

    def _visibility_room_delete(self, room, plane):
        anchor = _make_room(f"Anchor {plane.pk}")
        plane.visibility_room = anchor
        plane.save()
        anchor.delete()

    def _admin_delete_queryset(self, room, plane):
        self._admin().delete_queryset(None, RoomTile.objects.filter(room=room))

    def test_every_delete_path_sends_tile_removed(self):
        paths = [
            self._unplace,
            self._reflow_mover,
            self._plane_queryset_delete,
            self._room_delete,
            self._visibility_room_delete,
            self._admin_delete_queryset,
        ]
        # Population test: an empty list would pass for nothing.
        self.assertTrue(paths)
        for path_fn in paths:
            with self.subTest(path=path_fn.__name__):
                self.received.clear()
                room = _make_room(f"Room {path_fn.__name__}")
                plane = _make_plane(name=f"Plane {path_fn.__name__}")
                placement.place_tile(room, plane, 1, 2)
                expected = (room.id, plane.id, 1, 2)
                with self.captureOnCommitCallbacks(execute=True):
                    path_fn(room, plane)
                self.assertIn(expected, self.received)

    def test_one_signal_per_deleted_tile(self):
        room3 = _make_room("Room3")
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(room3, self.plane, 1, 0)
        plane_id = self.plane.id
        with self.captureOnCommitCallbacks(execute=True):
            self.plane.delete()
        self.assertCountEqual(
            self.received,
            [(self.room1.id, plane_id, 0, 0), (room3.id, plane_id, 1, 0)],
        )

    def test_rolled_back_delete_sends_nothing(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        with (
            self.captureOnCommitCallbacks(execute=True),
            contextlib.suppress(RuntimeError),
            transaction.atomic(),
        ):
            placement.unplace_tile(self.room1)
            raise RuntimeError("roll the deletion back")
        self.assertEqual(self.received, [])
        self.assertTrue(RoomTile.objects.filter(room=self.room1).exists())

    def test_nothing_sent_before_commit(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            placement.unplace_tile(self.room1)
            self.assertEqual(self.received, [])
        self.assertEqual(len(callbacks), 1)

    def test_admin_save_sends_tile_placed_on_commit(self):
        placed = []

        def _on_placed(sender, **kwargs):
            placed.append((kwargs["tile"].room_id, kwargs["created"]))

        tile_placed.connect(_on_placed)
        self.addCleanup(tile_placed.disconnect, _on_placed)
        admin = self._admin()
        tile = RoomTile(plane=self.plane, room=self.room1, x=0, y=0, room_name="Room")
        with self.captureOnCommitCallbacks(execute=True):
            admin.save_model(None, tile, None, change=False)
        tile.x = 3
        with self.captureOnCommitCallbacks(execute=True):
            admin.save_model(None, tile, None, change=True)
        self.assertEqual(placed, [(self.room1.id, True), (self.room1.id, False)])


class TestUnmappableRoomTypes(MapsTestCase):
    """MAPS_UNMAPPABLE_ROOM_TYPES keeps the auto-placer out of off-map rooms.

    The setting exists because a tile on an OOC lounge is not a privacy
    problem to hide, it is a tile that should never have been written: it
    holds a cell under the (plane, x, y) unique constraint whether or not
    anything renders it. So the guard belongs on the write path, and
    specifically on the *implicit* write path — digging an exit is the one
    way a builder gets a tile they never asked for.
    """

    def setUp(self):
        super().setUp()
        self.plane = _make_plane()
        placement.place_tile(self.room1, self.plane, 0, 0)

    def _dig_north(self):
        create.create_object(
            self.exit_typeclass, key="north", location=self.room1, destination=self.room2
        )

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=())
    def test_unset_setting_maps_every_room_type(self):
        # The default is empty, so an install that never heard of this
        # setting behaves exactly as it did before it existed.
        self.room2.db.room_type = "ooc"
        self._dig_north()
        self.assertTrue(RoomTile.objects.filter(room=self.room2).exists())

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_declared_room_type_is_not_auto_placed(self):
        self.room2.db.room_type = "ooc"
        self._dig_north()
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_undeclared_room_type_is_still_auto_placed(self):
        self.room2.db.room_type = "ic"
        self._dig_north()
        self.assertTrue(RoomTile.objects.filter(room=self.room2).exists())

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_room_type_from_a_class_attribute_is_seen(self):
        # room_attr_values reads the descriptor/class value as well as the
        # Attribute, so a game declaring room_type as an AttributeProperty
        # (which example_game does) is covered by the same guard.
        self.room2.db.room_type = None
        with mock.patch.object(type(self.room2), "room_type", "ooc", create=True):
            self._dig_north()
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_explicit_place_still_works(self):
        # The command path is deliberately NOT guarded: a builder who
        # types +map/place on an OOC room meant it, and this contrib does
        # not get to overrule the game's own staff. /check reports it.
        self.room2.db.room_type = "ooc"
        tile = placement.place_tile(self.room2, self.plane, 3, 3)
        self.assertIsInstance(tile, RoomTile)

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_unreadable_room_type_is_treated_as_unmappable(self):
        # Fail closed, matching the direction the rest of the contrib
        # takes: a room whose flags cannot be read does not get a tile.
        self.room2.db.room_type = "ic"
        with (
            mock.patch(
                "evennia_maps.permissions.room_attr_values", side_effect=RuntimeError("boom")
            ),
            self.assertLogs("evennia", level="ERROR"),
        ):
            self._dig_north()
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())


class TestTerrainChangedListener(MapsTestCase):
    def test_set_terrain_refreshes_tile_snapshot(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        with self.settings(MAPS_TERRAIN_PRECEDENCE=["forest", "hills"]):
            self.room1.set_terrain({"hills", "forest"})
        tile = RoomTile.objects.get(room=self.room1)
        self.assertEqual(tile.terrain, "forest")

    def test_set_terrain_on_unmapped_room_is_a_no_op(self):
        # Should not raise even though room1 has no tile.
        self.room1.set_terrain({"forest"})
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())


class TestMapsRoomMixin(MapsTestCase):
    def test_has_terrain_false_with_no_tags(self):
        self.assertFalse(self.room1.has_terrain("forest"))

    def test_has_terrain_checks_all_given_tags(self):
        self.room1.terrain_tags = {"forest", "hills"}
        self.assertTrue(self.room1.has_terrain("forest"))
        self.assertTrue(self.room1.has_terrain("forest", "hills"))
        self.assertFalse(self.room1.has_terrain("water"))


# ---------------------------------------------------------------------------
# permissions
# ---------------------------------------------------------------------------


class TestIsStaff(MapsTestCase):
    # perm() checks the puppeting Account's permissions over the
    # Character's own, per evennia.locks.lockfuncs.perm's docstring — so
    # these grant on char2.account, not char2 itself.

    def test_builder_is_staff_by_default(self):
        self.char2.account.permissions.add("Builder")
        self.assertTrue(is_staff(self.char2))

    def test_player_is_not_staff_by_default(self):
        self.assertFalse(is_staff(self.char2))

    def test_custom_lock_is_honoured(self):
        # char1 carries EvenniaTest's default "Developer" permission — the
        # top of Evennia's hierarchy, which would satisfy perm(Admin)
        # regardless of MAPS_STAFF_LOCK and defeat the point of this test.
        # char2 starts with no permissions at all.
        with self.settings(MAPS_STAFF_LOCK="cmd:perm(Admin)"):
            self.char2.account.permissions.add("Builder")
            self.assertFalse(is_staff(self.char2))
            self.char2.account.permissions.add("Admin")
            self.assertTrue(is_staff(self.char2))


# ---------------------------------------------------------------------------
# +map command
# ---------------------------------------------------------------------------


class TestCmdMapRender(MapsCommandTestCase):
    def test_bare_shows_unmapped_message(self):
        result = self.call(CmdMap(), "", caller=self.char1)
        self.assertIn("isn't on the map", result)

    def test_render_shows_current_room_marker(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), "", caller=self.char1)
        self.assertIn(plane.name, result)
        self.assertIn("@", result)


class TestCmdMapPlace(MapsCommandTestCase):
    def test_place_creates_plane_and_places_room(self):
        result = self.call(CmdMap(), f"/place #{self.room1.id}=Skylands", caller=self.char1)
        self.assertIn("Skylands", result)
        tile = RoomTile.objects.get(room=self.room1)
        self.assertEqual((tile.x, tile.y), (0, 0))
        self.assertEqual(tile.plane.name, "Skylands")

    def test_place_player_denied(self):
        result = self.call(CmdMap(), f"/place #{self.room1.id}=Skylands", caller=self.char2)
        self.assertIn("staff permissions", result)
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())

    def test_place_reports_conflict(self):
        plane = _make_plane("Skylands")
        placement.place_tile(self.room2, plane, 0, 0)
        result = self.call(CmdMap(), f"/place #{self.room1.id}=Skylands", caller=self.char1)
        self.assertIn("already held", result)


class TestCmdMapMove(MapsCommandTestCase):
    def test_move_repositions_room(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), f"/move #{self.room1.id}=3,4", caller=self.char1)
        self.assertIn("3, 4", result)
        tile = RoomTile.objects.get(room=self.room1)
        self.assertEqual((tile.x, tile.y), (3, 4))

    def test_move_unmapped_room_shows_error(self):
        result = self.call(CmdMap(), f"/move #{self.room1.id}=3,4", caller=self.char1)
        self.assertIn("isn't on the map", result)

    def test_move_bad_coordinates_shows_usage(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), f"/move #{self.room1.id}=abc", caller=self.char1)
        self.assertIn("integers", result)


class TestCmdMapUnplacePin(MapsCommandTestCase):
    def test_unplace_removes_tile(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), f"/unplace #{self.room1.id}", caller=self.char1)
        self.assertIn("Removed", result)
        self.assertFalse(RoomTile.objects.filter(room=self.room1).exists())

    def test_pin_and_unpin(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        self.call(CmdMap(), f"/pin #{self.room1.id}", caller=self.char1)
        self.assertTrue(RoomTile.objects.get(room=self.room1).pinned)
        self.call(CmdMap(), f"/unpin #{self.room1.id}", caller=self.char1)
        self.assertFalse(RoomTile.objects.get(room=self.room1).pinned)


class TestCmdMapReflow(MapsCommandTestCase):
    def _preview_token(self, caller=None):
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=caller or self.char1)
        match = re.search(r"Confirm: \+map/reflow #\d+=(\S+)", result)
        self.assertIsNotNone(match, result)
        return match.group(1)

    def _confirm(self):
        token = self._preview_token()
        return self.call(CmdMap(), f"/reflow #{self.room1.id}={token}", caller=self.char1)

    def test_old_form_and_extra_switches_do_not_write(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        for switches in ("reflow/apply", "reflow/unknown", "reflow/reflow"):
            with self.subTest(switches=switches):
                result = self.call(CmdMap(), f"/{switches} #{self.room1.id}")
                self.assertIn("Use one switch at a time", result)
                self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_forged_token_does_not_write(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        token = self._preview_token()
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}tampered")
        self.assertIn("new reflow preview", result)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_changed_tile_requires_new_preview_even_when_proposal_is_the_same(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 9, 9)
        token = self._preview_token()
        placement.place_tile(self.room2, plane, 8, 8)
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("changed", result)
        tile = RoomTile.objects.get(room=self.room2)
        self.assertEqual((tile.x, tile.y), (8, 8))

    def test_changed_pin_and_exit_require_new_preview(self):
        plane = _make_plane()
        link = self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 9, 9)
        token = self._preview_token()
        placement.set_pin(self.room2, True)
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("changed", result)
        token = self._preview_token()
        link.key = "east"
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("changed", result)
        tile = RoomTile.objects.get(room=self.room2)
        self.assertEqual((tile.x, tile.y, tile.pinned), (9, 9, True))

    def test_token_is_bound_to_origin_and_staff_character(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 5, 5)
        token = self._preview_token()
        self.char2.permissions.add("Builder")
        self.char2.account.permissions.add("Builder")
        self.assertTrue(is_staff(self.char2))
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}", caller=self.char2)
        self.assertIn("new reflow preview", result)
        result = self.call(CmdMap(), f"/reflow #{self.room2.id}={token}")
        self.assertIn("new reflow preview", result)

    def test_reflow_rechecks_staff_permission(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        token = self._preview_token()
        with mock.patch("evennia_maps.commands.is_staff", return_value=False):
            result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("staff permissions", result)

    def test_expired_token_requires_new_preview(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        token = self._preview_token()
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 901):
            result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("expired", result)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_confirmation_rolls_back_partial_writes_on_conflict(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        token = self._preview_token()

        def partial_write(*args, **kwargs):
            placement.place_tile(self.room2, plane, 0, 1)
            raise IntegrityError("Concurrent map write")

        with mock.patch("evennia_maps.placement.apply_plan", side_effect=partial_write):
            result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("nothing was written", result)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_old_token_cannot_be_replayed_after_moves(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        token = self._preview_token()
        self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        with mock.patch("evennia_maps.placement.apply_plan") as apply:
            result = self.call(CmdMap(), f"/reflow #{self.room1.id}={token}")
        self.assertIn("new reflow preview", result)
        apply.assert_not_called()

    def _link(self, key, source, destination):
        return create.create_object(
            self.exit_typeclass, key=key, location=source, destination=destination
        )

    def test_reflow_dry_run_does_not_write(self):
        # Link created before the origin is placed, so the exit-creation
        # auto-placement listener stays inert — this test is verifying
        # what /reflow itself does, not what the listener already did.
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        self.assertIn("dry run", result)
        self.assertFalse(RoomTile.objects.filter(room=self.room2).exists())

    def test_reflow_apply_writes_tiles(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        result = self._confirm()
        self.assertIn("applying", result)
        tile = RoomTile.objects.get(room=self.room2)
        self.assertEqual((tile.x, tile.y), (0, 1))

    def test_reflow_apply_never_moves_pinned_tile(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 9, 9, pinned=True)
        self._link("n", self.room1, self.room2)
        result = self._confirm()
        tile = RoomTile.objects.get(room=self.room2)
        self.assertEqual((tile.x, tile.y), (9, 9))
        self.assertIn("pinned", result)

    def test_reflow_dry_run_predicts_pinned_skip(self):
        # A preview that doesn't report what apply will skip is worse
        # than no preview — the builder would expect the tile to move.
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 9, 9, pinned=True)
        self._link("n", self.room1, self.room2)
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        self.assertIn("skipped, pinned", result)
        self.assertIn("1 pinned tile(s) skipped", result)

    def test_reflow_apply_reports_blocked_writes_rather_than_counting_them(self):
        # Room1-Room2-Room3(pinned), RoomNew inserted between Room1 and
        # Room2. RoomNew wants Room2's current cell, but Room2 wants
        # Room3's current cell and Room3 is pinned — so Room2 is blocked,
        # and RoomNew is blocked one level removed from the pin. Neither
        # write must be counted or attempted; the map must be untouched.
        plane = _make_plane()
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 1, 0)
        placement.place_tile(room3, plane, 2, 0, pinned=True)
        result = self._confirm()
        self.assertIn("0 written", result)
        self.assertIn("2 blocked", result)
        self.assertIn("1 pinned tile(s) skipped", result)
        self.assertFalse(RoomTile.objects.filter(room=room_new).exists())
        tile2 = RoomTile.objects.get(room=self.room2)
        self.assertEqual((tile2.x, tile2.y), (1, 0))

    def test_reflow_apply_shifts_a_corridor(self):
        # The headline regression: what the vacuous version of the test
        # above used to let through. Nothing here is blocked, so the
        # full corridor must move in one apply, not zero.
        plane = _make_plane()
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 1, 0)
        placement.place_tile(room3, plane, 2, 0)
        result = self._confirm()
        self.assertIn("3 written", result)
        self.assertIn("0 blocked", result)
        for room, expected in ((room_new, (1, 0)), (self.room2, (2, 0)), (room3, (3, 0))):
            tile = RoomTile.objects.get(room=room)
            self.assertEqual((tile.x, tile.y), expected)

    def test_reflow_dry_run_and_apply_agree(self):
        # The property the plan()/apply_plan() split exists to guarantee:
        # a dry run must promise exactly what apply then writes.
        plane = _make_plane()
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 1, 0)
        placement.place_tile(room3, plane, 2, 0)
        dry = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        applied = self._confirm()
        dry_lines = {line for line in dry.splitlines() if "->" in line}
        applied_lines = {line for line in applied.splitlines() if "->" in line}
        self.assertTrue(dry_lines)
        self.assertEqual(dry_lines, applied_lines)

    def test_reflow_apply_is_idempotent(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        first = self._confirm()
        self.assertIn("1 written", first)
        second = self._confirm()
        self.assertIn("0 written", second)
        self.assertIn("2 room(s) reachable", second)

    def test_reflow_apply_rotates_a_cycle(self):
        # RoomA/RoomB/RoomC each want a cell another of the three
        # currently holds — a genuine 3-cycle with no free cell to start
        # writing from, unlike the corridor case above (which is really
        # a path and could, in principle, be ordered). This is what
        # justifies delete-then-recreate over any ordering scheme.
        plane = _make_plane()
        room_a = _make_room("RoomA")
        room_b = _make_room("RoomB")
        room_c = _make_room("RoomC")
        self._link("e", self.room1, room_a)
        self._link("n", room_a, room_b)
        self._link("w", room_b, room_c)
        self._link("s", room_c, self.room1)
        placement.place_tile(self.room1, plane, 0, 0)
        # Natural resting cells (from the exits above) are RoomA=(1,0),
        # RoomB=(1,1), RoomC=(0,1). Placed one step rotated off that.
        placement.place_tile(room_a, plane, 1, 1)
        placement.place_tile(room_b, plane, 0, 1)
        placement.place_tile(room_c, plane, 1, 0)
        result = self._confirm()
        self.assertIn("3 written", result)
        self.assertIn("0 blocked", result)
        for room, expected in ((room_a, (1, 0)), (room_b, (1, 1)), (room_c, (0, 1))):
            tile = RoomTile.objects.get(room=room)
            self.assertEqual((tile.x, tile.y), expected)

    def test_reflow_writes_the_unobstructed_branch(self):
        # Two branches off the origin; a pinned tile obstructs one, the
        # other must move anyway rather than the whole reflow refusing.
        plane = _make_plane()
        blocked_branch = _make_room("Blocked")
        pinned_room = _make_room("Pinned")
        clear_branch = _make_room("Clear")
        self._link("e", self.room1, blocked_branch)
        self._link("e", blocked_branch, pinned_room)
        self._link("n", self.room1, clear_branch)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(pinned_room, plane, 1, 0, pinned=True)
        result = self._confirm()
        self.assertIn("1 blocked", result)
        self.assertIn("1 pinned tile(s) skipped", result)
        self.assertFalse(RoomTile.objects.filter(room=blocked_branch).exists())
        clear_tile = RoomTile.objects.get(room=clear_branch)
        self.assertEqual((clear_tile.x, clear_tile.y), (0, 1))

    def test_reflow_blocked_holder_is_found_across_planes(self):
        # Guards against the holder lookup being scoped to the origin
        # room's plane only — the blocker here sits on the *destination*
        # plane reached via a vertical exit, not room1's own plane.
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        sky = _make_plane("Sky", zstack="overworld", elevation=1)
        room_up = _make_room("RoomUp")
        room_far = _make_room("RoomFar")
        self._link("up", self.room1, room_up)
        self._link("e", room_up, room_far)
        placement.place_tile(self.room1, surface, 0, 0)
        placement.place_tile(room_up, sky, 1, 0, pinned=True)
        result = self._confirm()
        self.assertIn("1 blocked", result)
        self.assertIn("is pinned", result)
        self.assertFalse(RoomTile.objects.filter(room=room_far).exists())

    def test_reflow_dry_run_does_not_create_a_stacked_plane(self):
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        self._link("up", self.room1, self.room2)
        placement.place_tile(self.room1, surface, 0, 0)
        self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        self.assertFalse(MapPlane.all_objects.filter(zstack="overworld", elevation=1).exists())

    def test_reflow_apply_creates_the_stacked_plane(self):
        surface = _make_plane("Surface", zstack="overworld", elevation=0)
        self._link("up", self.room1, self.room2)
        placement.place_tile(self.room1, surface, 0, 0)
        self._confirm()
        sky = MapPlane.all_objects.get(zstack="overworld", elevation=1)
        tile = RoomTile.objects.get(room=self.room2)
        self.assertEqual(tile.plane_id, sky.id)

    def test_reflow_unmapped_origin_shows_error(self):
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        self.assertIn("isn't on the map", result)

    def test_reflow_reports_no_conflicts_for_a_corridor_shift(self):
        # The end-to-end version of the layout regression: inserting a
        # room into a corridor is an ordinary building move and must not
        # report a conflict per downstream room.
        plane = _make_plane()
        room_new = _make_room("RoomNew")
        room3 = _make_room("Room3")
        self._link("e", self.room1, room_new)
        self._link("e", room_new, self.room2)
        self._link("e", self.room2, room3)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 1, 0)
        placement.place_tile(room3, plane, 2, 0)
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        self.assertIn("0 conflict(s)", result)
        self.assertNotIn("Conflicts:", result)

    def test_reflow_explains_a_held_cell(self):
        plane = _make_plane()
        outsider = _make_room("Outsider")
        self._link("n", self.room1, self.room2)
        placement.place_tile(outsider, plane, 0, 1)
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), f"/reflow #{self.room1.id}", caller=self.char1)
        self.assertIn("Conflicts:", result)
        self.assertIn("cell held by Outsider, which this reflow does not move", result)


class TestCmdMapCheck(MapsCommandTestCase):
    def _link(self, key, source, destination):
        return create.create_object(
            self.exit_typeclass, key=key, location=source, destination=destination
        )

    def test_check_reports_unmapped_neighbor(self):
        # Link created before the origin is placed, so the exit-creation
        # auto-placement listener stays inert and room2 stays unmapped.
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        # Assert the count and the named room, not a bare "1" — that
        # matched dbrefs and coordinates anywhere in the output.
        self.assertIn("Unmapped neighbors (canonical exit, no destination tile): 1", result)
        self.assertIn(f"--n--> {self.room2.key} (unmapped)", result)

    def test_check_reports_nothing_when_map_is_consistent(self):
        plane = _make_plane()
        self._link("n", self.room1, self.room2)
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 0, 1)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertIn("Unmapped neighbors (canonical exit, no destination tile): 0", result)

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=())
    def test_check_is_silent_about_off_map_types_when_unset(self):
        # No setting, no section: a game that never declared any off-map
        # room types should not see a line about them at all.
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertNotIn("declared off-map", result)

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_check_reports_a_tile_on_an_off_map_room_type(self):
        # The listener would have refused this one, so the only way it can
        # exist is a deliberate +map/place, a tile predating the setting,
        # or a room re-typed after it was mapped. All three are exactly
        # what this lint is for.
        plane = _make_plane()
        self.room2.db.room_type = "ooc"
        placement.place_tile(self.room1, plane, 0, 0)
        placement.place_tile(self.room2, plane, 1, 0)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertIn("Tiles on room types declared off-map (ooc): 1", result)
        self.assertIn(f"#{self.room2.id} {self.room2.key}", result)

    @override_settings(MAPS_UNMAPPABLE_ROOM_TYPES=("ooc",))
    def test_check_reports_zero_when_no_tile_is_off_map(self):
        plane = _make_plane()
        placement.place_tile(self.room1, plane, 0, 0)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertIn("Tiles on room types declared off-map (ooc): 0", result)

    def test_check_player_denied(self):
        result = self.call(CmdMap(), "/check", caller=self.char2)
        self.assertIn("staff permissions", result)


# ---------------------------------------------------------------------------
# Web layer: overlay seam
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _provider(*fns):
    """
    Run the block with *exactly* ``fns`` connected to collect_tile_overlays.

    Not merely "connect this one as well". Any partner contrib installed in
    the same game connected its real provider at startup, and a real
    provider answers every collect — with empty dicts when it has no data
    for those rooms. These cases are about the seam itself, so they detach
    whatever the host game wired up and restore it afterwards. Written the
    other way, a maps suite asserting on the shape of the whole merge would
    go red the moment a partner ships, which is the opposite of what the
    seam is for.

    Called with no arguments it isolates the block from every provider.
    """
    saved = collect_tile_overlays.receivers
    collect_tile_overlays.receivers = []
    collect_tile_overlays.sender_receivers_cache.clear()
    try:
        for fn in fns:
            collect_tile_overlays.connect(fn, dispatch_uid=f"evennia_maps.tests.{fn.__name__}")
        yield
    finally:
        collect_tile_overlays.receivers = saved
        collect_tile_overlays.sender_receivers_cache.clear()


def _full_provider(sender, room_ids, staff, **kwargs):
    """A stand-in for the partner contribs, contributing every collected key."""
    return {
        "primary_region": {rid: {"id": 7, "name": "Testlands"} for rid in room_ids},
        "has_active_scene": {rid: True for rid in room_ids},
        "active_scenes": {rid: [{"id": 12, "title": "Live rehearsal"}] for rid in room_ids},
        "recent_scene_count": {rid: 3 for rid in room_ids},
        "recent_scenes": {rid: [{"id": 11, "title": "A log"}] for rid in room_ids},
        "has_lore": {rid: True for rid in room_ids},
        "upcoming_events": {rid: [{"id": 22, "title": "A moot"}] for rid in room_ids},
        "present": {rid: ["Ashwren", "Brannoc"] for rid in room_ids},
        "rp_now": {rid: True for rid in room_ids},
        "recent_rp_seconds": {rid: 7200 for rid in room_ids},
    }


def _rp_weight_answered_provider(sender, room_ids, staff, **kwargs):
    """Answers the RP weight for the feed but has no time in any room."""
    return {"rp_now": {}, "recent_rp_seconds": {}}


def _staff_only_provider(sender, room_ids, staff, **kwargs):
    """Contributes only for staff callers — the shape every real provider has."""
    if not staff:
        return {}
    return {"has_lore": {rid: True for rid in room_ids}}


def _exploding_provider(sender, room_ids, staff, **kwargs):
    raise RuntimeError("provider blew up")


def _nondict_provider(sender, room_ids, staff, **kwargs):
    return ["not", "a", "dict"]


class TestCollectOverlays(MapsTestCase):
    """collect_overlays() merges provider answers and degrades, never raises."""

    def test_no_providers_returns_empty(self):
        with _provider():
            self.assertEqual(collect_overlays([self.room1.id], staff=False), {})

    def test_provider_contribution_is_merged(self):
        with _provider(_full_provider):
            overlays = collect_overlays([self.room1.id], staff=False)
        self.assertTrue(overlays["has_active_scene"][self.room1.id])
        self.assertEqual(overlays["primary_region"][self.room1.id]["name"], "Testlands")

    def test_staff_flag_reaches_the_provider(self):
        with _provider(_staff_only_provider):
            self.assertEqual(collect_overlays([self.room1.id], staff=False), {})
            staff_overlays = collect_overlays([self.room1.id], staff=True)
        self.assertTrue(staff_overlays["has_lore"][self.room1.id])

    def test_raising_provider_degrades_to_absent(self):
        with _provider(_exploding_provider):
            self.assertEqual(collect_overlays([self.room1.id], staff=True), {})

    def test_non_dict_response_is_skipped(self):
        with _provider(_nondict_provider):
            self.assertEqual(collect_overlays([self.room1.id], staff=True), {})

    def test_empty_room_ids_short_circuits(self):
        # No send at all — a provider must never be asked about nothing.
        with _provider(_exploding_provider):
            self.assertEqual(collect_overlays([], staff=True), {})


@override_settings(ROOT_URLCONF=__name__)
class TestOverlayUrlTemplates(MapsTestCase):
    """Outbound links resolve only when the owning contrib's routes exist."""

    @override_settings(MAPS_OVERLAY_URL_NAMES=_UNMOUNTED_URL_NAMES)
    def test_unmounted_partners_are_absent(self):
        # A host may configure its own link names; explicitly test routes
        # that are not mounted rather than relying on its defaults.
        self.assertEqual(overlay_url_templates(), {})

    @override_settings(ROOT_URLCONF=__name__, MAPS_OVERLAY_URL_NAMES=_STUB_URL_NAMES)
    def test_mounted_partners_resolve_with_a_placeholder_pk(self):
        templates = overlay_url_templates()
        self.assertEqual(templates["room"], "/rooms/0/")
        self.assertEqual(templates["region"], "/regions/0/")
        self.assertEqual(templates["scene"], "/scenes/0/")
        self.assertEqual(templates["event"], "/events/0/")

    @override_settings(ROOT_URLCONF=__name__, MAPS_OVERLAY_URL_NAMES={"scene": ""})
    def test_blank_name_suppresses_one_link(self):
        self.assertNotIn("scene", overlay_url_templates())

    @override_settings(ROOT_URLCONF=__name__)
    def test_setting_is_merged_over_the_defaults_not_replacing_them(self):
        with override_settings(MAPS_OVERLAY_URL_NAMES={"scene": "stub-scene-detail"}):
            names = overlay_url_names()
        self.assertEqual(names["scene"], "stub-scene-detail")
        self.assertEqual(names["region"], DEFAULT_OVERLAY_URL_NAMES["region"])


@override_settings(ROOT_URLCONF=__name__)
class TestTilesUrlTemplate(MapsTestCase):
    @override_settings(ROOT_URLCONF="evennia_maps.urls")
    def test_absent_when_the_api_is_not_mounted(self):
        self.assertEqual(tiles_url_template(), "")

    @override_settings(ROOT_URLCONF=__name__)
    def test_resolves_when_mounted(self):
        self.assertEqual(tiles_url_template(), "/api/v1/planes/0/tiles/")

    @override_settings(ROOT_URLCONF=__name__, MAPS_TILES_URL_NAME="")
    def test_blank_setting_turns_the_live_map_off(self):
        self.assertEqual(tiles_url_template(), "")


# ---------------------------------------------------------------------------
# Web layer: room visibility
# ---------------------------------------------------------------------------


def _always_hidden(room):
    """MAPS_ROOM_VISIBILITY test stub: every room is hidden."""
    return False


def _always_visible(room):
    """MAPS_ROOM_VISIBILITY test stub: every room is visible."""
    return True


def _exploding_rule(room):
    """MAPS_ROOM_VISIBILITY test stub: raises when called."""
    raise RuntimeError("visibility rule blew up")


_NOT_CALLABLE = None
"""MAPS_ROOM_VISIBILITY test stub: a dotted path that resolves to None."""


class TestIsRoomWebVisible(MapsTestCase):
    """The privacy predicate, including every fail-closed path."""

    def test_ordinary_room_is_visible(self):
        self.assertTrue(is_room_web_visible(self.room1))

    def test_staff_room_type_is_hidden(self):
        self.room1.db.room_type = "staff"
        self.assertFalse(is_room_web_visible(self.room1))

    def test_secret_teleport_setting_is_hidden(self):
        self.room1.db.allow_teleport = "secret"
        self.assertFalse(is_room_web_visible(self.room1))

    def test_override_can_hide_everything(self):
        with override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.tests._always_hidden"):
            self.assertFalse(is_room_web_visible(self.room1))

    def test_override_can_publish_a_room_the_default_rule_hides(self):
        self.room1.db.allow_teleport = "secret"
        with override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.tests._always_visible"):
            self.assertTrue(is_room_web_visible(self.room1))

    def test_malformed_path_hides_rather_than_falling_back(self):
        with override_settings(MAPS_ROOM_VISIBILITY="not_a_dotted_path"):
            self.assertFalse(is_room_web_visible(self.room1))

    def test_missing_attribute_hides(self):
        with override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.permissions.no_such_fn"):
            self.assertFalse(is_room_web_visible(self.room1))

    def test_missing_module_hides(self):
        with override_settings(MAPS_ROOM_VISIBILITY="no_such_module_at_all.rule"):
            self.assertFalse(is_room_web_visible(self.room1))

    def test_non_callable_target_hides(self):
        with override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.tests._NOT_CALLABLE"):
            self.assertFalse(is_room_web_visible(self.room1))

    def test_raising_override_hides(self):
        with override_settings(MAPS_ROOM_VISIBILITY="evennia_maps.tests._exploding_rule"):
            self.assertFalse(is_room_web_visible(self.room1))


class TestReadRoomAttr(MapsTestCase):
    """hangout_type and friends must be readable however the game stores them."""

    def test_reads_an_evennia_attribute_getattr_cannot_see(self):
        self.room1.db.hangout_type = "bar"
        self.assertEqual(tile_hangout_type(self.room1), "bar")

    def test_absent_attribute_is_none(self):
        self.assertIsNone(tile_hangout_type(self.room1))


# ---------------------------------------------------------------------------
# Website views
# ---------------------------------------------------------------------------


def _attach(request, user):
    request.user = user
    request.session = {}
    return request


class TestTerrainStyle(MapsTestCase):
    """Display data for a terrain key: MAPS_TERRAINS first, the tileset as fallback."""

    def test_defaults_without_any_setting(self):
        from evennia_maps.terrain import terrain_style

        self.assertEqual(
            terrain_style("salt_pan"),
            {"key": "salt_pan", "label": "Salt pan", "color": "", "sprite": ""},
        )
        self.assertEqual(terrain_style("")["label"], "")

    @override_settings(
        MAPS_TERRAINS={"forest": {"label": "Old wood", "color": "#2e5d34"}},
        MAPS_TERRAIN_TILESET={"forest": "/static/forest.png"},
    )
    def test_terrains_table_with_tileset_fallback_for_sprites(self):
        from evennia_maps.terrain import terrain_style

        self.assertEqual(
            terrain_style("forest"),
            {
                "key": "forest",
                "label": "Old wood",
                "color": "#2e5d34",
                "sprite": "/static/forest.png",
            },
        )

    @override_settings(
        MAPS_TERRAINS={"forest": {"sprite": "/static/new.svg"}},
        MAPS_TERRAIN_TILESET={"forest": "/static/old.png"},
    )
    def test_terrains_sprite_beats_the_tileset(self):
        from evennia_maps.terrain import terrain_style

        self.assertEqual(terrain_style("forest")["sprite"], "/static/new.svg")

    def test_only_hex_colours_pass(self):
        from evennia_maps.terrain import terrain_style

        for good in ("#abc", "#abcd", "#a1b2c3", "#a1b2c3d4"):
            with self.subTest(colour=good), override_settings(MAPS_TERRAINS={"t": {"color": good}}):
                self.assertEqual(terrain_style("t")["color"], good)
        for bad in ("red", "#12", "#abcdeg", "url(x)", '#fff" onload="x', "#fff;fill:red"):
            with self.subTest(colour=bad), override_settings(MAPS_TERRAINS={"t": {"color": bad}}):
                self.assertEqual(terrain_style("t")["color"], "")

    @override_settings(
        MAPS_TERRAINS={"water": {}, "forest": {}},
        MAPS_TERRAIN_PRECEDENCE=["hills", "forest"],
    )
    def test_legend_order_and_no_empty_terrain(self):
        from evennia_maps.terrain import terrain_legend

        keys = [row["key"] for row in terrain_legend(["zebra", "", "hills", "forest", "water"])]
        self.assertEqual(keys, ["water", "forest", "hills", "zebra"])


class MapsWebTestCase(MapsTestCase):
    """
    RequestFactory + direct view invocation.

    Both because Django's TestClient triggers an Evennia template-context
    RecursionError on authenticated HTML pages, and because a contrib's
    urls.py is not in any ROOT_URLCONF during a contrib-only test run
    unless a case opts in with override_settings(ROOT_URLCONF=__name__).
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()


class TestPlaneListView(MapsWebTestCase):
    def _context(self, user):
        view = PlaneListView()
        view.request = _attach(self.factory.get("/map/"), user)
        view.kwargs = {}
        view.object_list = view.get_queryset()
        return view.get_context_data()

    def test_lists_planes(self):
        plane = _make_plane("Web Plane")
        context = self._context(AnonymousUser())
        self.assertIn(plane, context["object_list"])

    def test_archived_plane_is_not_listed(self):
        plane = _make_plane("Gone")
        plane.archive()
        self.assertNotIn(plane, self._context(self.account)["object_list"])

    def test_tile_counts_withheld_from_non_staff(self):
        # A raw count includes tiles the privacy filter hides, so it tells a
        # player exactly how many rooms they are not being shown.
        self.assertFalse(self._context(AnonymousUser())["show_tile_counts"])

    def test_tile_counts_shown_to_staff(self):
        self.assertTrue(self._context(self.account)["show_tile_counts"])

    def test_list_does_not_query_per_plane(self):
        for i in range(3):
            _make_plane(f"Plane {i}")
        with CaptureQueriesContext(connection) as small:
            list(self._context(self.account)["object_list"])
        for i in range(5):
            _make_plane(f"Extra {i}")
        with CaptureQueriesContext(connection) as large:
            list(self._context(self.account)["object_list"])
        self.assertEqual(len(small), len(large))


class TestPlaneMapView(MapsWebTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def _context(self, user):
        view = PlaneMapView()
        view.request = _attach(self.factory.get(f"/map/{self.plane.pk}/"), user)
        view.kwargs = {"pk": self.plane.pk}
        view.object = self.plane
        return view.get_context_data()

    def test_renders_public_tile(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        context = self._context(AnonymousUser())
        self.assertEqual(context["tile_count"], 1)
        self.assertEqual(context["svg"]["tiles"][0]["room_id"], self.room1.id)

    def test_empty_plane_has_no_svg(self):
        context = self._context(AnonymousUser())
        self.assertEqual(context["tile_count"], 0)
        self.assertIsNone(context["svg"])

    def test_hides_secret_room_from_non_staff(self):
        self.room1.db.allow_teleport = "secret"
        placement.place_tile(self.room1, self.plane, 0, 0)
        context = self._context(AnonymousUser())
        self.assertEqual(context["tile_count"], 0)
        self.assertIsNone(context["svg"])

    def test_hides_staff_room_type_from_non_staff(self):
        self.room1.db.room_type = "staff"
        placement.place_tile(self.room1, self.plane, 0, 0)
        self.assertEqual(self._context(AnonymousUser())["tile_count"], 0)

    def test_shows_secret_room_to_staff(self):
        # self.account carries the Developer permission granted by
        # EvenniaTest.create_accounts(), which satisfies perm(Builder).
        self.room1.db.allow_teleport = "secret"
        placement.place_tile(self.room1, self.plane, 0, 0)
        self.assertEqual(self._context(self.account)["tile_count"], 1)

    def test_archived_plane_is_not_served(self):
        self.plane.archive()
        view = PlaneMapView()
        view.request = _attach(self.factory.get("/map/1/"), AnonymousUser())
        view.kwargs = {"pk": self.plane.pk}
        with self.assertRaises(Http404):
            view.get_object()

    def test_tile_has_no_partner_data_without_providers(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        with _provider():
            tile = self._context(AnonymousUser())["svg"]["tiles"][0]
        self.assertIsNone(tile["region"])
        self.assertIsNone(tile["latest_scene"])
        self.assertEqual(tile["region_url"], "")

    @override_settings(ROOT_URLCONF=__name__, MAPS_OVERLAY_URL_NAMES=_STUB_URL_NAMES)
    def test_tile_links_out_when_a_provider_and_its_routes_are_present(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        with _provider(_full_provider):
            tile = self._context(AnonymousUser())["svg"]["tiles"][0]
        self.assertEqual(tile["region"]["name"], "Testlands")
        self.assertEqual(tile["room_url"], f"/rooms/{self.room1.id}/")
        self.assertEqual(tile["region_url"], "/regions/7/")
        self.assertEqual(tile["latest_scene_url"], "/scenes/11/")

    @override_settings(MAPS_OVERLAY_URL_NAMES=_UNMOUNTED_URL_NAMES)
    def test_provider_data_renders_no_link_when_routes_are_unmounted(self):
        # evennia_regions installed but its URLs not wired: name the region,
        # don't link to a page that does not exist.
        placement.place_tile(self.room1, self.plane, 0, 0)
        with _provider(_full_provider):
            tile = self._context(AnonymousUser())["svg"]["tiles"][0]
        self.assertEqual(tile["region"]["name"], "Testlands")
        self.assertEqual(tile["region_url"], "")

    def test_renders_without_a_terrain_tileset_setting(self):
        # A host game need not define MAPS_TERRAIN_TILESET at all — the tile
        # falls back to the plain swatch rather than raising.
        placement.place_tile(self.room1, self.plane, 0, 0)
        self.assertEqual(self._context(AnonymousUser())["svg"]["tiles"][0]["sprite"], "")

    @override_settings(
        MAPS_TERRAIN_TILESET={"forest": "/static/forest.png"},
        MAPS_TERRAIN_PRECEDENCE=["forest"],
    )
    def test_sprite_comes_from_the_tileset(self):
        self.room1.set_terrain({"forest"})
        placement.place_tile(self.room1, self.plane, 0, 0)
        tile = self._context(AnonymousUser())["svg"]["tiles"][0]
        self.assertEqual(tile["terrain"], "forest")
        self.assertEqual(tile["sprite"], "/static/forest.png")


@override_settings(ROOT_URLCONF=__name__)
@override_settings(MAPS_TERRAIN_BLEND=[])
class TestPlaneMapTerrains(MapsWebTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane("Terrains")

    def _render(self):
        request = _attach(self.factory.get("/map/"), AnonymousUser())
        response = PlaneMapView.as_view()(request, pk=self.plane.pk)
        response.render()
        return response.content.decode()

    def test_the_public_svg_never_names_who_is_here(self):
        # Logged-out visitors can load this page; who's here is live-map only.
        placement.place_tile(self.room1, self.plane, 0, 0)
        with _provider(_full_provider):
            html = self._render()
        self.assertIn(self.room1.key, html)
        self.assertNotIn("Ashwren", html)

    def test_the_public_svg_never_shows_roleplay_now_or_its_hours(self):
        # rp_now is presence-derived, so like who's here it is live-map only.
        placement.place_tile(self.room1, self.plane, 0, 0)
        with _provider(_full_provider):
            html = self._render()
        self.assertIn(self.room1.key, html)
        for text in ("RP happening now", "Active now", "roleplay", "7200", "rp_now"):
            self.assertNotIn(text, html)

    @override_settings(
        MAPS_TERRAINS={
            "scrub": {"label": "Dry scrub", "color": "#8a7a4a"},
            "forest": {"label": "Old wood", "sprite": "/static/forest.svg"},
        },
        MAPS_TERRAIN_PRECEDENCE=["forest", "scrub"],
    )
    def test_swatch_colour_sprite_and_terrain_key(self):
        self.room1.set_terrain({"scrub"})
        self.room2.set_terrain({"forest"})
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 0)
        html = self._render()
        self.assertIn('class="evennia-maps-fallback" fill="#8a7a4a"', html)
        self.assertIn('<image href="/static/forest.svg"', html)
        self.assertIn('aria-label="Terrain key"', html)
        key = html[html.index('aria-label="Terrain key"') :]
        self.assertLess(key.index("Dry scrub"), key.index("Old wood"))  # MAPS_TERRAINS order
        self.assertIn(f"{self.room1.key} &mdash; Dry scrub", html)

    def test_no_terrain_key_without_terrains(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        html = self._render()
        self.assertNotIn("Terrain key", html)
        self.assertNotIn('class="evennia-maps-fallback" fill=', html)

    @override_settings(
        MAPS_TERRAINS={"forest": {"sprite": "/static/forest.svg"}},
        MAPS_TERRAIN_PRECEDENCE=["forest"],
    )
    def test_without_blending_each_cell_draws_its_own_terrain(self):
        self.room1.set_terrain({"forest"})
        placement.place_tile(self.room1, self.plane, 0, 0)
        placement.place_tile(self.room2, self.plane, 1, 0)
        for off in (None, []):
            with self.subTest(setting=off), override_settings(MAPS_TERRAIN_BLEND=off):
                html = self._render()
                self.assertNotIn("evennia-maps-art", html)
                self.assertNotIn("evennia-maps-outline", html)
                self.assertRegex(
                    html,
                    r'<image href="/static/forest.svg"\s+x="32" y="32"\s+width="32" height="32" />',
                )
                self.assertRegex(
                    html,
                    r'<rect x="64" y="32"\s+width="32" height="32"\s+'
                    r'class="evennia-maps-fallback" />',
                )


@_blending()
@override_settings(ROOT_URLCONF=__name__)
class TestBlendedPlaneMap(MapsWebTestCase):
    """The static map with MAPS_TERRAIN_BLEND set."""

    def setUp(self):
        super().setUp()
        self.plane = _make_plane("Blended")

    def _place(self, x, terrain, *, y=0):
        room = _make_room(f"{terrain or 'plain'} {x} {y}")
        if terrain:
            room.set_terrain({terrain})
        placement.place_tile(room, self.plane, x, y)
        return room

    def _svg(self, staff=False):
        return build_svg_context(visible_tiles_for_plane(self.plane, staff=staff), staff=staff)

    def _render(self):
        request = _attach(self.factory.get("/map/"), AnonymousUser())
        response = PlaneMapView.as_view()(request, pk=self.plane.pk)
        response.render()
        return response.content.decode()

    @staticmethod
    def _grid(html):
        """The map itself, without the terrain key, which repeats every colour."""
        return html[html.index('class="evennia-maps-svg"') : html.index("</svg>")]

    @staticmethod
    def _art(svg):
        """The layers without their random ids."""
        return {
            kind: [{key: value for key, value in layer.items() if key != "id"} for layer in layers]
            for kind, layers in svg["art"].items()
        }

    def test_terrain_is_layers_beneath_the_outlines(self):
        self._place(0, "forest")
        self._place(1, "scrub")
        self._place(2, "water")
        self._place(3, "hall")
        grid = self._grid(self._render())
        fills = re.findall(r'<path class="evennia-maps-art-fill" d="[^"]+" fill="([^"]+)"', grid)
        # Lowest first, then the crisp hall.
        self.assertEqual(len(fills), 4)
        self.assertEqual(fills[1], "#c5a76a")
        sprites = dict(re.findall(r'<pattern id="([^"]+)"[^>]*>\s*<image href="([^"]+)"', grid))
        self.assertEqual(
            [sprites[fill[5:-1]] for fill in fills if fill != "#c5a76a"],
            ["/static/water.png", "/static/forest.png", "/static/hall.png"],
        )
        self.assertEqual(grid.count('class="evennia-maps-outline"'), 4)
        self.assertGreater(
            grid.index('class="evennia-maps-tile"'), grid.rindex("evennia-maps-art-fill")
        )
        self.assertNotIn("evennia-maps-fallback", grid)

    def test_a_terrain_with_no_sprite_or_colour_uses_the_default_swatch(self):
        with override_settings(
            MAPS_TERRAIN_BLEND=["marsh"], MAPS_TERRAIN_PRECEDENCE=["marsh"], MAPS_TERRAINS={}
        ):
            self._place(0, "marsh")
            self._place(1, "")
            svg, grid = self._svg(), self._grid(self._render())
        self.assertEqual(len(svg["art"]["blended"]), 1)
        self.assertEqual(len(svg["art"]["crisp"]), 1)
        self.assertEqual(
            len(re.findall(r'<path class="evennia-maps-art-fill" d="[^"]+" />', grid)), 2
        )

    def test_two_maps_on_a_page_share_no_ids(self):
        self._place(0, "forest")
        self._place(1, "hall")
        ids = [re.findall(r' id="([^"]+)"', self._grid(self._render())) for _ in range(2)]
        self.assertEqual([len(found) for found in ids], [2, 2])
        self.assertEqual(len({*ids[0], *ids[1]}), 4)

    def test_sprites_and_terrain_keys_are_escaped(self):
        key = 'old "wood" & <stone>'
        with override_settings(
            MAPS_TERRAIN_BLEND=[key],
            MAPS_TERRAIN_PRECEDENCE=[key],
            MAPS_TERRAINS={key: {"sprite": '/s.png?a="1"&b=<2>'}},
        ):
            self._place(0, key)
            grid = self._grid(self._render())
        self.assertIn('href="/s.png?a=&quot;1&quot;&amp;b=&lt;2&gt;"', grid)
        self.assertNotIn(key, grid)
        for found in re.findall(r' id="([^"]+)"', grid):
            self.assertRegex(found, r"^evennia-maps-art-[0-9a-f]{8}-c?\d+$")

    def test_a_hidden_neighbour_draws_the_same_as_an_empty_cell(self):
        self._place(0, "water")
        hidden = self._place(1, "forest")
        hidden.db.allow_teleport = "secret"
        html = self._render()
        self.assertNotIn("forest", html)
        with_hidden, staff = self._art(self._svg()), self._art(self._svg(staff=True))
        self.plane.tiles.filter(room=hidden).delete()
        self.assertEqual(with_hidden, self._art(self._svg()))
        self.assertNotEqual(with_hidden, staff)


class TestSvgContextQueryCost(MapsWebTestCase):
    """The overlay pass must be one send for the grid, not one per tile."""

    def setUp(self):
        super().setUp()
        self.plane = _make_plane()

    def _render(self):
        tiles = visible_tiles_for_plane(self.plane, staff=True)
        with CaptureQueriesContext(connection) as ctx:
            build_svg_context(tiles, staff=True)
        return len(ctx)

    def test_query_count_is_flat_in_tile_count(self):
        placement.place_tile(self.room1, self.plane, 0, 0)
        with _provider(_full_provider):
            small = self._render()
            for i in range(5):
                placement.place_tile(_make_room(f"Grid {i}"), self.plane, i + 1, 0)
            large = self._render()
        self.assertEqual(small, large)

    def test_query_count_is_flat_with_the_real_providers_installed(self):
        # The case above proves the *map* asks once. This one proves the
        # answer stays flat with whatever partner contribs this game
        # actually installed and wired up — the fake provider cannot show
        # that, and an N+1 introduced inside a real provider is exactly the
        # regression the seam is most exposed to.
        placement.place_tile(self.room1, self.plane, 0, 0)
        # Warm-up: a provider may fill a per-object cache on its first answer
        # (social's who's-here reads each connected character's presence
        # Attribute once). That cost follows players online, not tiles, so it
        # is kept out of the comparison.
        self._render()
        small = self._render()
        for i in range(5):
            placement.place_tile(_make_room(f"Real grid {i}"), self.plane, i + 1, 0)
        self.assertEqual(small, self._render())

    def test_blending_adds_no_queries(self):
        for x in range(3):
            placement.place_tile(_make_room(f"Blend {x}"), self.plane, x, 0)
        self.plane.tiles.filter(x=0).update(terrain="water")
        self.plane.tiles.exclude(x=0).update(terrain="forest")
        with _provider(_full_provider):
            with override_settings(MAPS_TERRAIN_BLEND=[]):
                self._render()
                off = self._render()
            with _blending():
                self.assertEqual(off, self._render())


@override_settings(ROOT_URLCONF=__name__)
class TestPlaneLiveMapView(MapsWebTestCase):
    def test_anonymous_visitors_redirect_to_the_static_map(self):
        plane = _make_plane("Public map")
        request = _attach(self.factory.get(f"/map/{plane.pk}/live/"), AnonymousUser())
        response = PlaneLiveMapView.as_view()(request, pk=plane.pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"/map/{plane.pk}/")

    def test_authenticated_accounts_need_no_selected_character(self):
        plane = _make_plane("Public map")
        request = _attach(self.factory.get(f"/map/{plane.pk}/live/"), self.account2)
        with mock.patch.object(self.account2, "get_all_puppets", return_value=[]):
            response = PlaneLiveMapView.as_view()(request, pk=plane.pk)
            response.render()
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="evennia-maps-live"', response.content.decode())

    def test_missing_and_archived_planes_are_not_redirected(self):
        plane = _make_plane("Archived map")
        plane.archive()
        request = _attach(self.factory.get("/map/"), AnonymousUser())
        for pk in (plane.pk, plane.pk + 1):
            with self.subTest(pk=pk), self.assertRaises(Http404):
                PlaneLiveMapView.as_view()(request, pk=pk)

    def _context(self, plane, user=None):
        view = PlaneLiveMapView()
        view.request = _attach(self.factory.get("/map/"), user or AnonymousUser())
        view.kwargs = {"pk": plane.pk}
        view.object = plane
        return view.get_context_data()

    def test_standalone_plane_has_a_single_layer(self):
        plane = _make_plane("Tavern")
        layers = self._context(plane)["layers"]
        self.assertEqual([layer["id"] for layer in layers], [plane.pk])
        self.assertTrue(layers[0]["is_current"])

    def test_stacked_plane_lists_siblings_by_descending_elevation(self):
        sky = _make_plane("Sky", zstack="main", elevation=1)
        surface = _make_plane("Surface", zstack="main", elevation=0)
        under = _make_plane("Under", zstack="main", elevation=-1)
        layers = self._context(surface)["layers"]
        self.assertEqual([layer["id"] for layer in layers], [sky.pk, surface.pk, under.pk])

    def test_archived_sibling_excluded(self):
        surface = _make_plane("Surface", zstack="main", elevation=0)
        under = _make_plane("Under", zstack="main", elevation=-1)
        under.archive()
        self.assertEqual([layer["id"] for layer in self._context(surface)["layers"]], [surface.pk])

    @override_settings(MAPS_TILES_URL_NAME="", MAPS_OVERLAY_URL_NAMES=_UNMOUNTED_URL_NAMES)
    def test_link_templates_absent_when_partners_are_unmounted(self):
        context = self._context(_make_plane())
        self.assertEqual(context["tiles_url_template"], "")
        self.assertEqual(context["room_url_template"], "")
        self.assertEqual(context["region_url_template"], "")

    @override_settings(ROOT_URLCONF=__name__, MAPS_OVERLAY_URL_NAMES=_STUB_URL_NAMES)
    def test_link_templates_present_when_mounted(self):
        context = self._context(_make_plane())
        self.assertEqual(context["tiles_url_template"], "/api/v1/planes/0/tiles/")
        self.assertEqual(context["room_url_template"], "/rooms/0/")
        self.assertEqual(context["event_url_template"], "/events/0/")


@override_settings(ROOT_URLCONF=__name__)
class TestWebPagesRender(MapsWebTestCase):
    """
    Render the templates for real.

    A CBV returns a lazy TemplateResponse, so a test that only inspects
    context_data will not notice a NoReverseMatch, a missing include, or a
    typo'd template name — the failure only surfaces on render.
    """

    def setUp(self):
        super().setUp()
        self.plane = _make_plane("Rendered")
        placement.place_tile(self.room1, self.plane, 0, 0)

    def _render(self, view, *, user=None, path_="/map/", **kwargs):
        request = _attach(self.factory.get(path_), user or AnonymousUser())
        response = view.as_view()(request, **kwargs)
        response.render()
        html = response.content.decode()
        self.assertIn("evennia_maps/css/evennia_maps.css", html)
        return html

    def test_plane_list_renders(self):
        self.assertIn("Rendered", self._render(PlaneListView))

    def test_plane_list_pages_at_the_shared_size_and_keeps_the_query(self):
        for number in range(20):
            _make_plane(f"Deep {number:02}")

        def page(query):
            return self._render(PlaneListView, user=self.account, path_=f"/map/{query}")

        html = page("?ref=a+%26+b")
        self.assertIn("Deep 19", html)
        self.assertNotIn("Rendered", html)
        self.assertIn('href="?ref=a+%26+b&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 planes", html)
        for query in ("?page=2", "?page=99"):
            with self.subTest(query=query):
                html = page(query)
                self.assertIn("Rendered", html)
                self.assertNotIn("Deep 19", html)
                self.assertIn("Page 2 of 2 · 21 planes", html)

    def test_plane_list_count_leaves_out_hidden_planes(self):
        for number in range(21):
            _make_plane(f"Deep {number:02}")
        hidden = _make_plane("Cellar")
        hidden.visibility_room = _make_room("Locked cellar")
        hidden.visibility_room.db.allow_teleport = "secret"
        hidden.save()
        self.assertIn("22 planes", self._render(PlaneListView))
        self.assertIn("23 planes", self._render(PlaneListView, user=self.account))

    def test_plane_map_renders_the_grid_and_legend(self):
        html = self._render(PlaneMapView, pk=self.plane.pk)
        self.assertIn("evennia-maps-svg", html)
        self.assertIn(self.room1.key, html)

    def test_plane_map_offers_no_live_link_without_the_api(self):
        with override_settings(MAPS_TILES_URL_NAME="no-such-route"):
            html = self._render(PlaneMapView, pk=self.plane.pk)
        self.assertNotIn(f"/map/{self.plane.pk}/live/", html)

    def test_live_map_renders_its_container_and_script(self):
        html = self._render(PlaneLiveMapView, user=self.account2, pk=self.plane.pk)
        self.assertIn('id="evennia-maps-live"', html)
        self.assertIn("/api/v1/planes/0/tiles/", html)
        self.assertIn("evennia_maps/js/evennia_maps.js", html)
        self.assertIn('id="evennia-maps-list-toggle"', html)
        self.assertIn('aria-controls="evennia-maps-list"', html)
        self.assertLess(html.index("leaflet.css"), html.index("evennia_maps/css/evennia_maps.css"))

    def test_live_map_renders_the_room_panel(self):
        html = self._render(PlaneLiveMapView, user=self.account2, pk=self.plane.pk)
        self.assertIn('id="evennia-maps-panel"', html)
        self.assertIn('aria-labelledby="evennia-maps-panel-title"', html)
        self.assertIn('data-tile-detail-url-template="/api/v1/planes/0/tiles/0/detail/"', html)

    def test_live_map_carries_the_edge_shapes_only_when_blending(self):
        with override_settings(MAPS_TERRAIN_BLEND=[]):
            html = self._render(PlaneLiveMapView, user=self.account2, pk=self.plane.pk)
        self.assertNotIn("data-blend-shapes", html)
        with _blending():
            html = self._render(PlaneLiveMapView, user=self.account2, pk=self.plane.pk)
        found = re.search(r'data-blend-shapes="([^"]+)"', html)
        self.assertEqual(json.loads(unescape(found[1])), list(edge_shapes(32)))

    @override_settings(MAPS_TILES_URL_NAME="")
    def test_live_map_explains_itself_when_the_api_is_off(self):
        html = self._render(PlaneLiveMapView, user=self.account2, pk=self.plane.pk)
        self.assertNotIn('id="evennia-maps-live"', html)
        self.assertIn("map API is not mounted", html)

    def test_empty_plane_renders_its_empty_state(self):
        empty = _make_plane("Nothing Here")
        html = self._render(PlaneMapView, pk=empty.pk)
        self.assertIn("No rooms are visible on this plane yet.", html)


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=__name__)
class MapsApiTestCase(MapsTestCase):
    """Shared setup: a staff, a player, and an anonymous APIClient."""

    base = "/api/v1"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.account)
        self.client2 = APIClient()
        self.client2.force_authenticate(user=self.account2)
        self.anon = APIClient()


class TestPlaneApi(MapsApiTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane("Overworld", zstack="main", elevation=0)
        placement.place_tile(self.room1, self.plane, 0, 0)

    def test_unauthenticated_is_refused(self):
        r = self.anon.get(f"{self.base}/planes/", format="json")
        self.assertIn(r.status_code, [401, 403])

    def test_plane_list(self):
        r = self.client.get(f"{self.base}/planes/", format="json")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Overworld", [p["name"] for p in r.data["results"]])

    def test_archived_plane_is_hidden(self):
        _make_plane("Gone").archive()
        r = self.client.get(f"{self.base}/planes/", format="json")
        self.assertNotIn("Gone", [p["name"] for p in r.data["results"]])

    def test_bounds_reflect_visible_tiles(self):
        placement.place_tile(self.room2, self.plane, 3, -2)
        r = self.client.get(f"{self.base}/planes/{self.plane.pk}/", format="json")
        self.assertEqual(r.data["bounds"], {"min_x": 0, "max_x": 3, "min_y": -2, "max_y": 0})

    def test_bounds_null_when_nothing_visible(self):
        empty = _make_plane("Empty")
        r = self.client.get(f"{self.base}/planes/{empty.pk}/", format="json")
        self.assertIsNone(r.data["bounds"])

    def test_bounds_exclude_secret_room_from_non_staff(self):
        placement.place_tile(self.room2, self.plane, 3, -2)
        self.room2.db.allow_teleport = "secret"
        r = self.client2.get(f"{self.base}/planes/{self.plane.pk}/", format="json")
        # A bounding box that hugged the hidden room would leak its extent.
        self.assertEqual(r.data["bounds"], {"min_x": 0, "max_x": 0, "min_y": 0, "max_y": 0})

    def test_list_bounds_cost_is_flat_in_plane_count(self):
        """bounds walks each plane's tiles, so the list route must prefetch."""
        url = f"{self.base}/planes/"
        self.client.get(url, format="json")  # warm session/account lookups
        with CaptureQueriesContext(connection) as small:
            self.client.get(url, format="json")
        for i in range(5):
            plane = _make_plane(f"Extra {i}")
            placement.place_tile(_make_room(f"Extra room {i}"), plane, 0, 0)
            # Warm the idmapper/AttributeHandler cache as on a live server, so
            # this measures the ORM lookups the route itself owns.
            self.client.get(url, format="json")
        with CaptureQueriesContext(connection) as large:
            self.client.get(url, format="json")
        self.assertEqual(len(small), len(large))


class TestPlaneTilesApi(MapsApiTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane("Overworld")
        placement.place_tile(self.room1, self.plane, 0, 0)

    def _tiles(self, client):
        r = client.get(f"{self.base}/planes/{self.plane.pk}/tiles/", format="json")
        self.assertEqual(r.status_code, 200)
        return r.data["results"]

    def test_tile_shape(self):
        tile = self._tiles(self.client)[0]
        for key in (
            "x",
            "y",
            "room_id",
            "room_name",
            "terrain",
            "terrain_label",
            "terrain_color",
            "sprite_url",
            "blend",
            "portals",
            "hangout_type",
            "primary_region_id",
            "primary_region_name",
            "has_active_scene",
            "recent_scene_count",
            "has_lore",
            "recent_scenes",
            "upcoming_events",
            "present",
            "rp_now",
            "recent_rp_seconds",
            "inside",
        ):
            self.assertIn(key, tile)
        self.assertEqual(tile["room_id"], self.room1.id)
        # Replaced by `portals`, with no compatibility field.
        self.assertNotIn("portal_plane_id", tile)
        self.assertEqual(tile["portals"], [])

    def test_overlay_fields_have_empty_values_with_no_providers(self):
        # Every field is present whatever the game installed, so a frontend
        # never has to know which partner contribs are around.
        with _provider():
            tile = self._tiles(self.client)[0]
        self.assertIsNone(tile["primary_region_id"])
        self.assertEqual(tile["primary_region_name"], "")
        self.assertFalse(tile["has_active_scene"])
        self.assertEqual(tile["active_scenes"], [])
        self.assertFalse(tile["has_lore"])
        self.assertEqual(tile["recent_scene_count"], 0)
        self.assertEqual(tile["recent_scenes"], [])
        self.assertEqual(tile["upcoming_events"], [])
        self.assertEqual(tile["present"], [])
        self.assertIs(tile["rp_now"], False)
        # Null, not 0: nobody answered the RP weight, so the map uses scenes.
        self.assertIsNone(tile["recent_rp_seconds"])
        # No `in` portal here: activity inside is at its empty value.
        self.assertEqual(
            tile["inside"],
            {
                "present_count": 0,
                "active_present_count": 0,
                "has_active_scene": False,
                "rp_now": False,
                "active_scenes": [],
                "upcoming_events": [],
                "interiors": [],
            },
        )

    def test_an_answered_rp_weight_gives_every_room_a_number(self):
        with _provider(_rp_weight_answered_provider):
            tile = self._tiles(self.client)[0]
        self.assertIs(tile["rp_now"], False)
        self.assertEqual(tile["recent_rp_seconds"], 0)

    def test_provider_values_reach_the_payload(self):
        with _provider(_full_provider):
            tile = self._tiles(self.client)[0]
        self.assertEqual(tile["primary_region_id"], 7)
        self.assertEqual(tile["primary_region_name"], "Testlands")
        self.assertTrue(tile["has_active_scene"])
        self.assertEqual(tile["active_scenes"], [{"id": 12, "title": "Live rehearsal"}])
        self.assertEqual(tile["recent_scene_count"], 3)
        self.assertEqual(tile["recent_scenes"], [{"id": 11, "title": "A log"}])
        self.assertEqual(tile["upcoming_events"], [{"id": 22, "title": "A moot"}])
        self.assertEqual(tile["present"], ["Ashwren", "Brannoc"])
        self.assertIs(tile["rp_now"], True)
        self.assertEqual(tile["recent_rp_seconds"], 7200)

    def test_a_broken_provider_does_not_break_the_map(self):
        with _provider(_exploding_provider):
            tile = self._tiles(self.client)[0]
        self.assertFalse(tile["has_lore"])

    def test_secret_room_hidden_from_non_staff(self):
        self.room1.db.allow_teleport = "secret"
        self.assertEqual(self._tiles(self.client2), [])

    def test_secret_room_visible_to_staff(self):
        self.room1.db.allow_teleport = "secret"
        self.assertEqual(len(self._tiles(self.client)), 1)

    @override_settings(
        MAPS_TERRAINS={"forest": {"label": "Old wood", "color": "#2e5d34"}},
        MAPS_TERRAIN_PRECEDENCE=["forest"],
        MAPS_TERRAIN_TILESET={},
    )
    def test_terrain_display_reaches_the_payload(self):
        self.room1.set_terrain({"forest"})
        tile = self._tiles(self.client)[0]
        self.assertEqual(tile["terrain_label"], "Old wood")
        self.assertEqual(tile["terrain_color"], "#2e5d34")
        self.assertEqual(tile["sprite_url"], "")

    def test_terrain_display_is_empty_without_a_terrain(self):
        tile = self._tiles(self.client)[0]
        self.assertEqual((tile["terrain_label"], tile["terrain_color"]), ("", ""))

    def _blend_row(self, *terrains):
        """Rooms in a row from (0, 0) east, setUp's room1 first."""
        rooms = [self.room1, *(_make_room(f"Row {x}") for x in range(1, len(terrains)))]
        for x, (room, terrain) in enumerate(zip(rooms, terrains, strict=True)):
            room.set_terrain({terrain})
            if x:
                placement.place_tile(room, self.plane, x, 0)
        return rooms

    def _blend_by_room(self, client):
        return {tile["room_id"]: tile["blend"] for tile in self._tiles(client)}

    def test_blend_is_null_when_unset(self):
        for off in (None, []):
            with self.subTest(setting=off), _blending(), override_settings(MAPS_TERRAIN_BLEND=off):
                self.room1.set_terrain({"water"})
                self.assertIsNone(self._tiles(self.client)[0]["blend"])

    @_blending()
    def test_blend_of_a_listed_and_an_unlisted_terrain(self):
        water, hall = self._blend_row("water", "hall")
        blends = self._blend_by_room(self.client)
        self.assertEqual(
            blends[water.id],
            {"rank": 0, "corners": [[[0, 24]], [[0, 28]], [[0, 16]], [[0, 20]]]},
        )
        self.assertEqual(blends[hall.id], {"rank": None, "corners": []})

    @_blending()
    def test_hidden_neighbour_equals_an_empty_cell(self):
        water, forest = self._blend_row("water", "forest")
        forest.db.allow_teleport = "secret"
        player, staff = self._blend_by_room(self.client2), self._blend_by_room(self.client)
        self.assertNotIn(forest.id, player)
        self.assertNotEqual(player[water.id], staff[water.id])
        self.plane.tiles.filter(room=forest).delete()
        self.assertEqual(player, self._blend_by_room(self.client2))

    @_blending()
    def test_blend_is_the_same_across_pages(self):
        # Three terrains in a row, two to a page: the second and third are
        # neighbours on different pages.
        self._blend_row("water", "scrub", "forest")
        whole = self._blend_by_room(self.client)
        url = f"{self.base}/planes/{self.plane.pk}/tiles/?page_size=2"
        paged, pages = {}, 0
        while url:
            page = self.client.get(url, format="json")
            paged.update((tile["room_id"], tile["blend"]) for tile in page.data["results"])
            url, pages = page.data["next"], pages + 1
        self.assertEqual(pages, 2)
        self.assertEqual(paged, whole)

    @_blending()
    def test_both_maps_get_the_same_blend(self):
        self._blend_row("water", "scrub", "hall", "forest")
        svg = build_svg_context(visible_tiles_for_plane(self.plane, staff=True), staff=True)
        static = {tile["room_id"]: tile["blend"] for tile in svg["tiles"]}
        self.assertEqual(len(static), 4)
        self.assertEqual(static, self._blend_by_room(self.client))

    def test_blending_adds_no_queries(self):
        url = f"{self.base}/planes/{self.plane.pk}/tiles/"
        with _blending():
            self._blend_row("water", "forest", "water")
        with _provider(_full_provider):
            counts = []
            for order in ([], ["water", "forest"]):
                with _blending(), override_settings(MAPS_TERRAIN_BLEND=order):
                    self.client.get(url, format="json")  # warm session/account lookups
                    with CaptureQueriesContext(connection) as ctx:
                        self.client.get(url, format="json")
                counts.append(len(ctx))
        self.assertEqual(counts[0], counts[1])

    @_blending()
    def test_set_terrain_changes_the_neighbours_next_feed(self):
        near, changed = self._blend_row("water", "scrub")
        before = {tile["room_id"]: tile for tile in self._tiles(self.client)}
        self.assertEqual(before, {t["room_id"]: t for t in self._tiles(self.client)})
        changed.set_terrain({"forest"})
        after = {tile["room_id"]: tile for tile in self._tiles(self.client)}
        self.assertNotEqual(before[near.id].pop("blend"), after[near.id].pop("blend"))
        self.assertEqual(before[near.id], after[near.id])

    def test_hangout_type_read_from_the_room(self):
        self.room1.db.hangout_type = "bar"
        self.assertEqual(self._tiles(self.client)[0]["hangout_type"], "bar")

    def test_hangout_type_null_by_default(self):
        self.assertIsNone(self._tiles(self.client)[0]["hangout_type"])

    def test_tiles_are_paginated_and_next_walks_the_whole_set(self):
        for i in range(4):
            placement.place_tile(_make_room(f"Pager {i}"), self.plane, i + 1, 0)
        url = f"{self.base}/planes/{self.plane.pk}/tiles/?page_size=2"
        r = self.client.get(url, format="json")
        self.assertEqual(r.data["count"], 5)
        self.assertEqual(len(r.data["results"]), 2)

        # The JS recurses on payload.next, so following it must cover the
        # whole plane without repeats.
        seen = []
        while url:
            page = self.client.get(url, format="json")
            seen.extend(tile["room_id"] for tile in page.data["results"])
            url = page.data["next"]
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 5)

    def test_overlay_query_count_is_flat_in_tile_count(self):
        """
        Every overlay is one bulk pass for the whole plane — the property
        this whole design rests on, and the one a later "just look it up per
        tile" edit would quietly break.
        """
        url = f"{self.base}/planes/{self.plane.pk}/tiles/"
        with _provider(_full_provider):
            self.client.get(url, format="json")  # warm session/account lookups
            with CaptureQueriesContext(connection) as small:
                self.client.get(url, format="json")
            for i in range(5):
                placement.place_tile(_make_room(f"Overlay room {i}"), self.plane, i + 1, 0)
                # Warm the idmapper/AttributeHandler cache as on a live server.
                self.client.get(url, format="json")
            with CaptureQueriesContext(connection) as large:
                self.client.get(url, format="json")
        self.assertEqual(len(small), len(large))


class TestPlaneTilesPortals(MapsApiTestCase):
    """Portal-ness is inferred purely from exit geometry.

    Keeps EvenniaTest's fixture exit (``out``, room1 -> room2): placing room2
    on another plane makes it a portal.
    """

    def setUp(self):
        super().setUp()
        self.overworld = _make_plane("Overworld", zstack="main", elevation=0)
        self.interior = _make_plane("Tavern")  # zstack="" == standalone
        placement.place_tile(self.room1, self.overworld, 0, 0)

    def _make_exit(self, key, location, destination):
        return create.create_object(
            self.exit_typeclass, key=key, location=location, destination=destination
        )

    def _tile_for(self, room, client=None, plane=None):
        plane = plane or self.overworld
        r = (client or self.client).get(f"{self.base}/planes/{plane.pk}/tiles/", format="json")
        return next(t for t in r.data["results"] if t["room_id"] == room.id)

    def _portals(self, room=None, **kwargs):
        return self._tile_for(room or self.room1, **kwargs)["portals"]

    def test_portal_for_exit_into_a_standalone_plane(self):
        placement.place_tile(self.room2, self.interior, 0, 0)
        self.assertEqual(
            self._portals(),
            [
                {
                    "plane_id": self.interior.pk,
                    "destination_name": self.room2.key,
                    "direction": "neutral",
                    "exit_names": ["out"],
                }
            ],
        )

    def test_two_exits_to_one_room_are_one_portal(self):
        placement.place_tile(self.room2, self.interior, 0, 0)
        self._make_exit("in", self.room1, self.room2)
        self.assertEqual(
            self._portals(),
            [
                {
                    "plane_id": self.interior.pk,
                    "destination_name": self.room2.key,
                    "direction": "neutral",
                    "exit_names": ["in", "out"],
                }
            ],
        )

    def test_destination_name_comes_through_raw(self):
        # A20 #6: escaping belongs to the HTML that is built (the tooltip),
        # never to the data or the panel's textContent links.
        tile = placement.place_tile(self.room2, self.interior, 0, 0)
        RoomTile.objects.filter(pk=tile.pk).update(room_name="Bert & Ernie's <Den>")
        self.assertEqual(self._portals()[0]["destination_name"], "Bert & Ernie's <Den>")

    def test_names_the_destination_room_from_its_tile(self):
        tile = placement.place_tile(self.room2, self.interior, 0, 0)
        RoomTile.objects.filter(pk=tile.pk).update(room_name="The Taproom")
        self.assertEqual(self._portals()[0]["destination_name"], "The Taproom")

    def test_several_portals_in_a_stable_order(self):
        bakery = _make_plane("Bakery Interior")
        cellar = _make_plane("Cellar")
        tavern_hall = _make_room("tavern hall")
        bakery_room = _make_room("The Bakery")
        apple = _make_room("Apple Store")
        placement.place_tile(tavern_hall, self.interior, 0, 0)
        placement.place_tile(bakery_room, bakery, 0, 0)
        placement.place_tile(apple, cellar, 0, 0)
        for key, dest in (("tavern", tavern_hall), ("bakery", bakery_room), ("apples", apple)):
            self._make_exit(key, self.room1, dest)
        expected = [
            {
                "plane_id": cellar.pk,
                "destination_name": "Apple Store",
                "direction": "neutral",
                "exit_names": ["apples"],
            },
            {
                "plane_id": self.interior.pk,
                "destination_name": "tavern hall",
                "direction": "neutral",
                "exit_names": ["tavern"],
            },
            {
                "plane_id": bakery.pk,
                "destination_name": "The Bakery",
                "direction": "neutral",
                "exit_names": ["bakery"],
            },
        ]
        self.assertEqual(self._portals(), expected)
        self.assertEqual(self._portals(), expected)

    def test_same_named_destinations_on_one_plane_are_two_portals(self):
        first = _make_room("Booth")
        second = _make_room("Booth")
        placement.place_tile(second, self.interior, 1, 0)
        placement.place_tile(first, self.interior, 0, 0)
        self._make_exit("right booth", self.room1, second)
        self._make_exit("left booth", self.room1, first)
        self.assertEqual(
            self._portals(),
            [
                {
                    "plane_id": self.interior.pk,
                    "destination_name": "Booth",
                    "direction": "neutral",
                    "exit_names": ["left booth"],
                },
                {
                    "plane_id": self.interior.pk,
                    "destination_name": "Booth",
                    "direction": "neutral",
                    "exit_names": ["right booth"],
                },
            ],
        )
        # Two rooms, two portals, even with one name: dedupe is per room.
        self.assertEqual(len(self._portals()), 2)

    def test_no_portal_for_an_ordinary_in_plane_exit(self):
        room3 = _make_room("Room3")
        placement.place_tile(room3, self.overworld, 1, 0)
        self._make_exit("e", self.room1, room3)
        self.assertEqual(self._portals(), [])

    def test_no_portal_when_the_destination_has_no_tile(self):
        # The fixture exit's room2 is left unplaced here.
        self.assertEqual(self._portals(), [])

    def test_no_portal_into_an_archived_plane(self):
        # The API hides archived planes, so a link to one would 404.
        placement.place_tile(self.room2, self.interior, 0, 0)
        self.interior.archive()
        self.assertEqual(self._portals(), [])

    def test_hidden_destination_drops_only_its_own_portal(self):
        # The overworld tile itself stays visible; only one interior room is
        # secret, so that portal must not name it by the back door.
        placement.place_tile(self.room2, self.interior, 0, 0)
        self.room2.db.allow_teleport = "secret"
        cellar = _make_plane("Cellar")
        open_room = _make_room("Open Cellar")
        placement.place_tile(open_room, cellar, 0, 0)
        self._make_exit("cellar", self.room1, open_room)
        open_portal = {
            "plane_id": cellar.pk,
            "destination_name": "Open Cellar",
            "direction": "neutral",
            "exit_names": ["cellar"],
        }
        self.assertEqual(self._portals(client=self.client2), [open_portal])
        self.assertEqual(
            self._portals(),
            [
                open_portal,
                {
                    "plane_id": self.interior.pk,
                    "destination_name": self.room2.key,
                    "direction": "neutral",
                    "exit_names": ["out"],
                },
            ],
        )

    def test_secret_exit_is_no_portal_for_players(self):
        # D31: a named "Go to" link would reveal a secret passage. Staff see it.
        placement.place_tile(self.room2, self.interior, 0, 0)
        self.exit.locks.add("view:perm(Builder)")
        self.assertEqual(self._portals(client=self.client2), [])
        self.assertEqual(
            self._portals(),
            [
                {
                    "plane_id": self.interior.pk,
                    "destination_name": self.room2.key,
                    "direction": "neutral",
                    "exit_names": ["out"],
                }
            ],
        )

    def test_public_sibling_keeps_the_portal_a_secret_exit_shares(self):
        placement.place_tile(self.room2, self.interior, 0, 0)
        self.exit.locks.add("view:perm(Builder)")
        from evennia_maps.nesting import set_nesting

        set_nesting(self.interior, self.room1)
        self._make_exit("door", self.room1, self.room2)
        self._make_exit("public arch", self.room1, self.room2)
        self.assertEqual(
            self._portals(client=self.client2),
            [
                {
                    "plane_id": self.interior.pk,
                    "destination_name": self.room2.key,
                    "direction": "in",
                    "exit_names": ["door", "public arch"],
                }
            ],
        )
        self.assertEqual(self._portals()[0]["exit_names"], ["door", "out", "public arch"])

    def test_hidden_plane_drops_its_portal(self):
        anchor = _make_room("Private Anchor")
        anchor.db.allow_teleport = "secret"
        self.interior.visibility_room = anchor
        self.interior.save()
        placement.place_tile(self.room2, self.interior, 0, 0)
        self.assertEqual(self._portals(client=self.client2), [])
        self.assertEqual(len(self._portals()), 1)

    def test_unanchored_standalone_plane_links_to_a_world_stack(self):
        # P5: a staff-built city (standalone, no anchor) portals onto the
        # overworld stack. Before 0.12.0 this cell showed no portal.
        city = _make_plane("City")
        gate = _make_room("City Gate")
        placement.place_tile(gate, city, 0, 0)
        self._make_exit("overworld", gate, self.room1)
        self.assertEqual(
            self._portals(gate, plane=city),
            [
                {
                    "plane_id": self.overworld.pk,
                    "destination_name": self.room1.key,
                    "direction": "neutral",
                    "exit_names": ["overworld"],
                }
            ],
        )

    def test_world_stack_links_to_another_world_stack(self):
        # P5: the overworld portals onto another world stack.
        sky = _make_plane("Sky", zstack="sky", elevation=0)
        placement.place_tile(self.room2, sky, 0, 0)
        self.assertEqual(
            self._portals(),
            [
                {
                    "plane_id": sky.pk,
                    "destination_name": self.room2.key,
                    "direction": "neutral",
                    "exit_names": ["out"],
                }
            ],
        )

    def test_floors_of_the_same_stack_are_never_portals(self):
        upstairs = _make_plane("Overworld upper", zstack="main", elevation=1)
        placement.place_tile(self.room2, upstairs, 0, 0)
        self.assertEqual(self._portals(), [])

    def test_query_count_is_flat_for_many_portal_tiles(self):
        url = f"{self.base}/planes/{self.overworld.pk}/tiles/"

        def add_portal_rooms(count, offset):
            for i in range(count):
                source = _make_room(f"Source {offset + i}")
                inside = _make_room(f"Inside {offset + i}")
                placement.place_tile(source, self.overworld, offset + i, 5)
                placement.place_tile(inside, self.interior, offset + i, 5)
                self._make_exit("in", source, inside)

        add_portal_rooms(2, 10)
        self.client.get(url, format="json")
        with CaptureQueriesContext(connection) as small:
            self.client.get(url, format="json")
        add_portal_rooms(6, 20)
        self.client.get(url, format="json")
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(url, format="json")
        self.assertEqual(len(small), len(large))
        # The portals were computed, not skipped.
        self.assertEqual(sum(bool(t["portals"]) for t in response.data["results"]), 8)


# ---------------------------------------------------------------------------
# Room panel: the collect_tile_detail seam and the room-detail route
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _detail_provider(*fns):
    """``_provider()`` for collect_tile_detail: exactly ``fns`` connected."""
    saved = collect_tile_detail.receivers
    collect_tile_detail.receivers = []
    collect_tile_detail.sender_receivers_cache.clear()
    try:
        for fn in fns:
            collect_tile_detail.connect(fn, dispatch_uid=f"evennia_maps.tests.detail.{fn.__name__}")
        yield
    finally:
        collect_tile_detail.receivers = saved
        collect_tile_detail.sender_receivers_cache.clear()


def _sections_provider(sender, room_id, room, staff, viewer=None, **kwargs):
    """Two sections, returned out of display order."""
    return {
        "later": {"title": "Later", "order": 90, "items": [{"label": "Second"}]},
        "sooner": {
            "title": "Sooner",
            "order": 10,
            "summary": "Two things.",
            "items": [
                {"label": "Linked", "url": "/somewhere/3/", "note": "a note"},
                {"label": "Locked", "locked": True},
            ],
        },
    }


def _exploding_detail_provider(sender, **kwargs):
    raise RuntimeError("detail provider blew up")


_SEEN = []
"""Keyword arguments the capturing providers below were sent."""


def _capturing_overlay_provider(sender, **kwargs):
    _SEEN.append(("overlay", kwargs))
    return {}


def _capturing_detail_provider(sender, **kwargs):
    _SEEN.append(("detail", kwargs))
    return {}


class TestCleanSection(MapsTestCase):
    """Maps validates partner sections rather than trusting them."""

    def test_a_section_needs_a_title(self):
        self.assertIsNone(clean_section("x", {"items": [{"label": "A"}]}))
        self.assertIsNone(clean_section("x", "not a dict"))

    def test_an_item_needs_a_label(self):
        self.assertIsNone(clean_item({"url": "/a/"}))
        self.assertIsNone(clean_item("not a dict"))

    def test_only_site_relative_urls_survive(self):
        for url in (
            "javascript:alert(1)",
            "//elsewhere.example/x",
            "https://elsewhere.example/",
            "/\\elsewhere.example/x",
            "/\t/elsewhere.example/x",
            "/\n/elsewhere.example/x",
            "/\r/elsewhere.example/x",
            5,
        ):
            with self.subTest(url=url):
                self.assertEqual(clean_item({"label": "A", "url": url})["url"], "")
        self.assertEqual(clean_item({"label": "A", "url": "/lore/3/"})["url"], "/lore/3/")

    def test_a_section_with_nothing_to_show_is_dropped(self):
        self.assertIsNone(clean_section("x", {"title": "Empty", "items": [{"note": "no label"}]}))
        kept = clean_section("x", {"title": "Summary only", "summary": "Something."})
        self.assertEqual(kept["items"], [])

    def test_order_defaults_and_items_are_capped(self):
        section = clean_section(
            "x",
            {
                "title": "Many",
                "order": "first",
                "items": [{"label": f"Item {i}"} for i in range(MAX_ITEMS + 5)],
            },
        )
        self.assertEqual(section["order"], 100)
        self.assertEqual(len(section["items"]), MAX_ITEMS)


class TestTileDetailUrlTemplate(MapsTestCase):
    @override_settings(ROOT_URLCONF="evennia_maps.urls")
    def test_absent_when_the_api_is_not_mounted(self):
        self.assertEqual(tile_detail_url_template(), "")

    @override_settings(ROOT_URLCONF=__name__)
    def test_resolves_with_two_placeholders(self):
        self.assertEqual(tile_detail_url_template(), "/api/v1/planes/0/tiles/0/detail/")

    @override_settings(ROOT_URLCONF=__name__, MAPS_TILE_DETAIL_URL_NAME="")
    def test_blank_setting_turns_the_panel_route_off(self):
        self.assertEqual(tile_detail_url_template(), "")


class TestTileDetailApi(MapsApiTestCase):
    def setUp(self):
        super().setUp()
        self.plane = _make_plane("Overworld")
        placement.place_tile(self.room1, self.plane, 0, 0)
        # The website acts as a character on the account's roster; EvenniaTest
        # leaves account2's empty, which would make the viewer None and the
        # viewer tests below pass without proving anything.
        self.account2.characters.add(self.char2)
        _SEEN.clear()

    def _url(self, room=None, plane=None):
        plane = plane or self.plane
        room = room or self.room1
        return f"{self.base}/planes/{plane.pk}/tiles/{room.id}/detail/"

    def _detail(self, client=None):
        r = (client or self.client).get(self._url(), format="json")
        self.assertEqual(r.status_code, 200)
        return r.data

    def test_unauthenticated_is_refused(self):
        self.assertIn(self.anon.get(self._url(), format="json").status_code, [401, 403])

    def test_shape_with_no_partners(self):
        with _provider(), _detail_provider():
            detail = self._detail()
        self.assertEqual(detail["room_id"], self.room1.id)
        self.assertEqual(detail["room_name"], self.room1.key)
        self.assertIsNone(detail["region"])
        for key in ("present", "active_scenes", "recent_scenes", "upcoming_events", "sections"):
            self.assertEqual(detail[key], [], key)

    def test_a_room_not_on_this_plane_is_404(self):
        r = self.client.get(self._url(room=self.room2), format="json")
        self.assertEqual(r.status_code, 404)

    def test_a_secret_room_is_404_for_players_only(self):
        self.room1.db.allow_teleport = "secret"
        self.assertEqual(self.client2.get(self._url(), format="json").status_code, 404)
        self.assertEqual(self.client.get(self._url(), format="json").status_code, 200)

    def test_an_archived_plane_is_404(self):
        self.plane.archive()
        self.assertEqual(self.client.get(self._url(), format="json").status_code, 404)

    @override_settings(MAPS_OVERLAY_URL_NAMES=_STUB_URL_NAMES)
    def test_overlays_arrive_with_their_links(self):
        with _provider(_full_provider), _detail_provider():
            detail = self._detail()
        self.assertEqual(detail["room_url"], f"/rooms/{self.room1.id}/")
        self.assertEqual(detail["region"], {"id": 7, "name": "Testlands", "url": "/regions/7/"})
        self.assertEqual(detail["present"], ["Ashwren", "Brannoc"])
        self.assertEqual(
            detail["active_scenes"], [{"id": 12, "title": "Live rehearsal", "url": "/scenes/12/"}]
        )
        self.assertEqual(detail["recent_scenes"][0]["url"], "/scenes/11/")
        self.assertEqual(detail["upcoming_events"][0]["url"], "/events/22/")

    @override_settings(MAPS_OVERLAY_URL_NAMES=_UNMOUNTED_URL_NAMES)
    def test_unmounted_partner_pages_leave_links_empty(self):
        with _provider(_full_provider), _detail_provider():
            detail = self._detail()
        self.assertEqual(detail["room_url"], "")
        self.assertEqual(detail["region"]["url"], "")
        self.assertEqual(detail["active_scenes"][0]["url"], "")

    def test_sections_are_validated_and_ordered(self):
        with _provider(), _detail_provider(_sections_provider):
            sections = self._detail()["sections"]
        self.assertEqual([section["key"] for section in sections], ["sooner", "later"])
        self.assertEqual(
            sections[0]["items"],
            [
                {"label": "Linked", "url": "/somewhere/3/", "note": "a note", "locked": False},
                {"label": "Locked", "url": "", "note": "", "locked": True},
            ],
        )

    def test_a_broken_section_provider_does_not_break_the_panel(self):
        with _provider(), _detail_provider(_exploding_detail_provider, _sections_provider):
            sections = self._detail()["sections"]
        self.assertEqual(len(sections), 2)

    def test_the_viewer_reaches_both_seams(self):
        with _provider(_capturing_overlay_provider), _detail_provider(_capturing_detail_provider):
            self._detail(self.client2)
        seen = dict(_SEEN)
        self.assertEqual(web_character(self.account2), self.char2)
        self.assertEqual(seen["overlay"]["room_ids"], [self.room1.id])
        self.assertEqual(seen["overlay"]["viewer"], self.char2)
        self.assertFalse(seen["overlay"]["staff"])
        self.assertEqual(seen["detail"]["room_id"], self.room1.id)
        self.assertEqual(seen["detail"]["room"], self.room1)
        self.assertEqual(seen["detail"]["viewer"], self.char2)

    def test_a_visitor_with_no_character_is_no_viewer(self):
        self.account2.characters.remove(self.char2)
        with _provider(_capturing_overlay_provider), _detail_provider(_capturing_detail_provider):
            self._detail(self.client2)
        self.assertIsNone(dict(_SEEN)["detail"]["viewer"])

    def test_the_tile_feed_passes_the_viewer_too(self):
        with _provider(_capturing_overlay_provider):
            self.client2.get(f"{self.base}/planes/{self.plane.pk}/tiles/", format="json")
        self.assertEqual(dict(_SEEN)["overlay"]["viewer"], self.char2)

    def test_the_description_is_a_plain_text_excerpt(self):
        self.room1.db.desc = "|rRed|n stone.\n\n" + "word " * 100
        with _provider(), _detail_provider():
            description = self._detail()["description"]
        self.assertTrue(description.startswith("Red stone. word"))
        self.assertNotIn("|r", description)
        self.assertLessEqual(len(description), 280)

    def test_cost_does_not_grow_with_the_plane(self):
        url = self._url()
        with _provider(_full_provider), _detail_provider(_sections_provider):
            self.client.get(url, format="json")  # warm session/account lookups
            with CaptureQueriesContext(connection) as small:
                self.client.get(url, format="json")
            for i in range(5):
                placement.place_tile(_make_room(f"Panel room {i}"), self.plane, i + 1, 0)
            with CaptureQueriesContext(connection) as large:
                self.client.get(url, format="json")
        self.assertEqual(len(small), len(large))
