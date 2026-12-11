# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for exit tags: the direction-group vocabulary, tag order, MapsExitMixin
triggers and their refresh, the tagged exit list and the exit reports.

Run:
    evennia test evennia_maps.test_exit_tags --settings settings.py
"""

import contextlib
import threading
from unittest import mock

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from evennia.objects.objects import DefaultExit
from evennia.utils import create

from evennia_maps import direction, exit_commands, layout, placement
from evennia_maps.commands import CmdMap
from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.signals import tile_placed
from evennia_maps.tests import MapsCommandTestCase, MapsTestCase, _make_plane, _make_room
from evennia_maps.typeclasses import MapsExitMixin


class MapsTestExit(MapsExitMixin, DefaultExit):
    """Test-local exit mixing in MapsExitMixin."""


def built_triggers(exit_obj):
    """Return the names the exit's built traversal command answers to."""
    exit_obj.at_cmdset_get()
    for cmdset in exit_obj.cmdset.cmdset_stack:
        if cmdset.key == "ExitCmdSet":
            (command,) = cmdset.commands
            return {command.key, *command.aliases}
    return set()


CANONICAL_LABELS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW", "UP", "DOWN", "IN", "OUT"]

VISIBILITY_HOOK_CALLS = []


def hide_every_room(room, viewer=None):
    """A MAPS_ROOM_VISIBILITY hook that hides everything and records each call."""
    VISIBILITY_HOOK_CALLS.append(getattr(room, "pk", room))
    return False


class TestDirectionTable(MapsTestCase):
    """The direction table, its layout filter and its synonym groups."""

    def _make_exit(self, key, aliases=None):
        return create.create_object(
            self.exit_typeclass,
            key=key,
            aliases=aliases or [],
            location=self.room1,
            destination=self.room2,
        )

    def test_in_out_and_o_are_no_offset_directions(self):
        table = direction.get_directions()
        self.assertEqual(table["in"], (0, 0, 0, "in"))
        self.assertEqual(table["out"], (0, 0, 0, "out"))
        self.assertEqual(table["o"], (0, 0, 0, "out"))

    def test_get_offsets_returns_layout_kinds_only(self):
        # Population test: if get_offsets() came back empty, the kind
        # assertion below would pass for nothing.
        offsets = direction.get_offsets()
        self.assertTrue(offsets)
        for name, value in offsets.items():
            with self.subTest(name=name):
                self.assertIn(value[3], direction.LAYOUT_KINDS)
        for name in ("in", "out", "o"):
            self.assertNotIn(name, offsets)

    def test_get_offsets_keeps_every_layout_entry(self):
        table = direction.get_directions()
        layout = {n: v for n, v in table.items() if v[3] in direction.LAYOUT_KINDS}
        self.assertEqual(direction.get_offsets(), layout)
        self.assertEqual(len(layout), 20)

    def test_resolve_ignores_in_out_and_o(self):
        for key in ("in", "out", "o", "IN", " Out "):
            with self.subTest(key=key):
                self.assertIsNone(direction.resolve(self._make_exit(key)))

    def test_resolve_prefers_nothing_over_in_alias(self):
        exit_obj = self._make_exit("Bakery Door", aliases=["in"])
        self.assertIsNone(direction.resolve(exit_obj))

    def test_group_labels_in_compass_order(self):
        labels = [group.label for group in direction.directions()]
        self.assertEqual(labels, CANONICAL_LABELS)
        self.assertEqual(list(direction.COMPASS_ORDER), CANONICAL_LABELS)

    def test_synonym_groups(self):
        for name, names in (
            ("n", ("n", "north")),
            ("north", ("n", "north")),
            ("u", ("u", "up")),
            ("d", ("d", "down")),
            ("o", ("o", "out")),
            ("out", ("o", "out")),
            ("in", ("in",)),
            ("ne", ("ne", "northeast")),
        ):
            with self.subTest(name=name):
                self.assertEqual(direction.lookup(name).names, names)

    def test_lookup_is_case_insensitive_and_strips(self):
        self.assertEqual(direction.lookup(" North ").label, "N")
        self.assertIsNone(direction.lookup("salt flats"))
        self.assertIsNone(direction.lookup(""))
        self.assertIsNone(direction.lookup(None))

    def test_group_kinds(self):
        self.assertTrue(direction.lookup("n").is_layout)
        self.assertTrue(direction.lookup("up").is_layout)
        self.assertFalse(direction.lookup("in").is_layout)
        self.assertFalse(direction.lookup("o").is_layout)
        self.assertEqual(direction.lookup("o").kind, "out")
        self.assertEqual(direction.lookup("o").offset, (0, 0, 0))

    def test_settings_override_with_in_kind_stays_out_of_layout(self):
        override = {"inside": (0, 0, 0, "in"), "portal": (0, 0, 0, "in")}
        with self.settings(MAPS_DIRECTION_OFFSETS=override):
            self.assertNotIn("inside", direction.get_offsets())
            self.assertNotIn("portal", direction.get_offsets())
            self.assertEqual(direction.lookup("inside").names, ("in", "inside", "portal"))
            self.assertEqual(direction.lookup("portal").label, "IN")
            self.assertIsNone(direction.resolve(self._make_exit("inside")))

    def test_settings_override_with_new_value_gets_its_own_group(self):
        override = {"spin": (0, 0, 0, "spin"), "twirl": (0, 0, 0, "spin")}
        with self.settings(MAPS_DIRECTION_OFFSETS=override):
            groups = direction.directions()
            self.assertEqual([g.label for g in groups[:12]], CANONICAL_LABELS)
            self.assertEqual(groups[12].label, "TWIRL")
            self.assertEqual(groups[12].names, ("spin", "twirl"))
            self.assertNotIn("spin", direction.get_offsets())

    def test_declared_by_key_and_by_alias(self):
        self.assertEqual(direction.declared(self._make_exit("north")).label, "N")
        self.assertEqual(direction.declared(self._make_exit("Salt Flats", ["n"])).label, "N")
        self.assertEqual(direction.declared(self._make_exit("Bakery", ["in"])).label, "IN")
        self.assertEqual(direction.declared(self._make_exit("Street", ["o"])).label, "OUT")
        self.assertIsNone(direction.declared(self._make_exit("Salt Flats", ["flats"])))

    def test_declared_prefers_a_layout_direction(self):
        # A layout direction wins over in/out wherever it appears, so the
        # tag always agrees with what resolve() lays out.
        self.assertEqual(direction.declared_from_names(["in", "north"]).label, "N")
        self.assertEqual(direction.declared_from_names(["out", "in"]).label, "OUT")
        self.assertIsNone(direction.declared_from_names(["", None, "gate"]))


class ExitTagTestCase(MapsTestCase):
    """Rooms on a plane and a helper for exits.

    EvenniaTest's fixture exit (``out``, room1 -> room2) is deleted so it
    can't take part in a room's tags by accident.
    """

    def setUp(self):
        super().setUp()
        self.exit.delete()
        self.plane = _make_plane()
        self.origin = self.room1
        placement.place_tile(self.origin, self.plane, 0, 0)

    def make_exit(self, key, aliases=None, location=None, destination=None, **kwargs):
        return create.create_object(
            kwargs.pop("typeclass", self.exit_typeclass),
            key=key,
            aliases=aliases or [],
            location=location or self.origin,
            destination=destination,
            **kwargs,
        )

    def placed_room(self, key, x, y, plane=None):
        room = _make_room(key)
        placement.place_tile(room, plane or self.plane, x, y)
        return room

    def tag_of(self, exit_obj):
        return direction.room_exit_tags(exit_obj.location).get(exit_obj.id)


class TestExitTagOrder(ExitTagTestCase):
    """Each step of the tag order (D1), the counting rule (D10) and D24."""

    def test_declared_by_key(self):
        exit_obj = self.make_exit("north", destination=_make_room("Far"))
        tag = self.tag_of(exit_obj)
        self.assertEqual((tag.label, tag.source), ("N", "declared"))
        self.assertEqual(tag.triggers, ("n", "north"))

    def test_declared_by_alias(self):
        exit_obj = self.make_exit("Salt Flats", ["n", "flats"], destination=_make_room("Flats"))
        tag = self.tag_of(exit_obj)
        self.assertEqual((tag.label, tag.source), ("N", "declared"))

    def test_declared_in_and_out(self):
        bakery = self.make_exit("The Bakery", ["in"], destination=_make_room("Bakery"))
        street = self.make_exit("Street", ["o"], destination=_make_room("Street"))
        self.assertEqual(
            (self.tag_of(bakery).label, self.tag_of(bakery).source), ("IN", "declared")
        )
        self.assertEqual(self.tag_of(street).label, "OUT")
        self.assertEqual(self.tag_of(street).triggers, ("o", "out"))

    def test_declared_wins_over_the_map(self):
        # The exit says east but the room is to the north: declared wins.
        exit_obj = self.make_exit("east", destination=self.placed_room("North", 0, 1))
        self.assertEqual(self.tag_of(exit_obj).label, "E")

    def test_inferred_planar(self):
        exit_obj = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        tag = self.tag_of(exit_obj)
        self.assertEqual((tag.label, tag.source), ("N", "map"))
        self.assertEqual(tag.triggers, ("n", "north"))

    def test_inferred_diagonal(self):
        exit_obj = self.make_exit("Lane", destination=self.placed_room("Corner", -1, -1))
        self.assertEqual(self.tag_of(exit_obj).label, "SW")

    def test_inferred_vertical_in_a_stack(self):
        ground = _make_plane("Tower 0", zstack="tower", elevation=0)
        upper = _make_plane("Tower 1", zstack="tower", elevation=1)
        hall = self.placed_room("Hall", 2, 3, plane=ground)
        loft = self.placed_room("Loft", 2, 3, plane=upper)
        stairs = self.make_exit("Stairs", location=hall, destination=loft)
        back = self.make_exit("Stairs Down", location=loft, destination=hall)
        self.assertEqual((self.tag_of(stairs).label, self.tag_of(stairs).source), ("UP", "map"))
        self.assertEqual(self.tag_of(back).label, "DOWN")

    def test_no_inference_between_standalone_planes(self):
        other = _make_plane("Interior")
        exit_obj = self.make_exit("Door", destination=self.placed_room("Inside", 0, 0, other))
        self.assertIsNone(self.tag_of(exit_obj))

    def test_no_inference_between_different_stacks(self):
        a = _make_plane("A 0", zstack="a", elevation=0)
        b = _make_plane("B 1", zstack="b", elevation=1)
        hall = self.placed_room("Hall", 0, 0, plane=a)
        exit_obj = self.make_exit(
            "Stairs", location=hall, destination=self.placed_room("Loft", 0, 0, b)
        )
        self.assertIsNone(self.tag_of(exit_obj))

    def test_no_inference_two_floors_apart_or_offset(self):
        a = _make_plane("S 0", zstack="s", elevation=0)
        c = _make_plane("S 2", zstack="s", elevation=2)
        d = _make_plane("S 1", zstack="s", elevation=1)
        hall = self.placed_room("Hall", 0, 0, plane=a)
        high = self.make_exit("Lift", location=hall, destination=self.placed_room("Top", 0, 0, c))
        aside = self.make_exit("Ramp", location=hall, destination=self.placed_room("Mid", 1, 0, d))
        self.assertIsNone(self.tag_of(high))
        self.assertIsNone(self.tag_of(aside))

    def test_no_inference_when_not_adjacent(self):
        exit_obj = self.make_exit("Long Road", destination=self.placed_room("Far", 0, 2))
        self.assertIsNone(self.tag_of(exit_obj))

    def test_no_inference_when_an_end_is_unplaced(self):
        exit_obj = self.make_exit("Path", destination=_make_room("Nowhere"))
        self.assertIsNone(self.tag_of(exit_obj))

    def test_two_undeclared_exits_on_one_direction_get_no_tag(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=north)
        self.assertIsNone(self.tag_of(archway))
        self.assertIsNone(self.tag_of(gate))

    def test_declared_exit_blocks_an_inferred_duplicate(self):
        # D10: an inferred tag never duplicates a declared one.
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        road = self.make_exit("Road", ["n"], destination=_make_room("Elsewhere"))
        self.assertEqual(self.tag_of(road).label, "N")
        self.assertIsNone(self.tag_of(archway))

    def test_alias_tag(self):
        exit_obj = self.make_exit("Rickety Ladder", ["ladder"], destination=_make_room("Loft"))
        tag = self.tag_of(exit_obj)
        self.assertEqual((tag.label, tag.source), ("LADDER", "alias"))
        self.assertEqual(tag.triggers, ())

    def test_shortest_alias_wins_ties_alphabetical(self):
        exit_obj = self.make_exit(
            "Rope", ["climb", "rope2", "zz", "aa"], destination=_make_room("X")
        )
        self.assertEqual(self.tag_of(exit_obj).label, "AA")

    def test_alias_over_max_length_gives_no_tag(self):
        exit_obj = self.make_exit("Rickety Ladder", ["rickety"], destination=_make_room("Loft"))
        self.assertIsNone(self.tag_of(exit_obj))

    def test_max_length_setting(self):
        exit_obj = self.make_exit("Rickety Ladder", ["rickety"], destination=_make_room("Loft"))
        with self.settings(MAPS_EXIT_TAG_MAX_LENGTH=7):
            self.assertEqual(self.tag_of(exit_obj).label, "RICKETY")
        with self.settings(MAPS_EXIT_TAG_MAX_LENGTH=0):
            short = self.make_exit("Hole", ["h"], destination=_make_room("Pit"))
            self.assertIsNone(self.tag_of(short))

    def test_plural_key_alias_is_not_a_tag(self):
        exit_obj = self.make_exit("Steps", destination=_make_room("Yard"))
        exit_obj.aliases.add("stepz", category="plural_key")
        self.assertIsNone(self.tag_of(exit_obj))

    def test_alias_tag_when_inference_is_ambiguous(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", ["arch"], destination=north)
        self.make_exit("Gate", destination=north)
        self.assertEqual(self.tag_of(archway).label, "ARCH")

    def test_in_and_out_are_never_inferred(self):
        # Every placement the map can express: another plane, the same
        # cell on a floor of another stack. None yields IN or OUT.
        inside = self.placed_room("Inside", 0, 0, _make_plane("Interior"))
        door = self.make_exit("Door", destination=inside)
        back = self.make_exit("Door Out", location=inside, destination=self.origin)
        self.assertIsNone(self.tag_of(door))
        self.assertIsNone(self.tag_of(back))

    def test_unlinked_declared_exit(self):
        # A2: an exit with no destination keeps its declared tag and still
        # counts for D10.
        salt = self.make_exit("Salt Flats", ["n"])
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        self.assertEqual(self.tag_of(salt).label, "N")
        self.assertIsNone(self.tag_of(archway))
        self.assertEqual(direction.exit_tag(salt).label, "N")

    def test_secret_exit_gets_no_inferred_tag(self):
        bookcase = self.make_exit("Bookcase", destination=self.placed_room("Study", 0, 1))
        bookcase.locks.add("view:perm(Builder)")
        self.assertIsNone(self.tag_of(bookcase))

    def test_exit_without_view_lock_gets_no_inferred_tag(self):
        north = self.placed_room("Study", 0, 1)
        bookcase = self.make_exit("Bookcase", destination=north)
        bookcase.locks.remove("view")
        self.assertEqual(bookcase.locks.get("view"), "")
        self.assertIsNone(self.tag_of(bookcase))
        # It still claims N, so a public sibling can't take it (D10).
        archway = self.make_exit("Archway", destination=north)
        self.assertIsNone(self.tag_of(archway))

    def test_spaced_default_view_lock_is_public(self):
        exit_obj = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        exit_obj.locks.add("view: all()")
        self.assertEqual(self.tag_of(exit_obj).label, "N")

    def test_secret_exit_still_blocks_sibling_inference(self):
        north = self.placed_room("Study", 0, 1)
        bookcase = self.make_exit("Bookcase", destination=north)
        bookcase.locks.add("view:perm(Builder)")
        archway = self.make_exit("Archway", destination=north)
        self.assertIsNone(self.tag_of(archway))
        bookcase.delete()
        self.assertEqual(self.tag_of(archway).label, "N")

    def test_declared_secret_exit_keeps_its_tag(self):
        hatch = self.make_exit("Hatch", ["n"], destination=_make_room("Below"))
        hatch.locks.add("view:perm(Builder)")
        self.assertEqual(self.tag_of(hatch).label, "N")

    def test_exit_into_a_hidden_room_gets_no_map_tag(self):
        # D31/D34: a map tag would locate a staff or secret room.
        study = self.placed_room("Study", 0, 1)
        study.db.allow_teleport = "secret"
        archway = self.make_exit("Archway", destination=study)
        self.assertIsNone(self.tag_of(archway))
        study.db.allow_teleport = None
        self.assertEqual(self.tag_of(archway).label, "N")

    def test_exit_into_a_hidden_room_keeps_a_declared_tag(self):
        study = self.placed_room("Study", 0, 1)
        study.db.allow_teleport = "secret"
        self.assertEqual(self.tag_of(self.make_exit("north", destination=study)).label, "N")

    def test_a_room_hidden_only_by_the_game_hook_keeps_its_map_tag(self):
        # D34: MAPS_ROOM_VISIBILITY can hide rooms per viewer (private homes);
        # only the built-in staff and secret rules keep a room from map tags,
        # and the hook is never consulted for them.
        study = self.placed_room("Study", 0, 1)
        archway = self.make_exit("Archway", destination=study)
        VISIBILITY_HOOK_CALLS.clear()
        with self.settings(MAPS_ROOM_VISIBILITY=f"{__name__}.hide_every_room"):
            self.assertEqual(self.tag_of(archway).label, "N")
            self.assertFalse(direction.destination_hidden(archway))
        self.assertEqual(VISIBILITY_HOOK_CALLS, [])

    def test_a_staff_room_gets_no_map_tag(self):
        study = self.placed_room("Study", 0, 1)
        study.db.room_type = "staff"
        archway = self.make_exit("Archway", destination=study)
        self.assertIsNone(self.tag_of(archway))

    def test_exit_into_a_hidden_room_still_claims_its_direction(self):
        # D31 + D10. One room per cell means a sibling that fits the same
        # direction leads to the same room, so the rule is shown by marking
        # just one exit's destination hidden.
        north = self.placed_room("North", 0, 1)
        hidden = self.make_exit("Bookcase", destination=north)
        archway = self.make_exit("Archway", destination=north)
        with mock.patch.object(
            direction, "destination_hidden", side_effect=lambda e: e.id == hidden.id
        ):
            self.assertIsNone(self.tag_of(hidden))
            self.assertIsNone(self.tag_of(archway))
            hidden.delete()
            self.assertEqual(self.tag_of(archway).label, "N")

    def test_is_public_lock_storage_matches_is_public_exit(self):
        exit_obj = self.make_exit("Door", destination=_make_room("Room"))
        for lock in (None, "view:perm(Builder)", "view: all()", "search:perm(Admin)"):
            with self.subTest(lock=lock):
                if lock:
                    exit_obj.locks.add(lock)
                self.assertEqual(
                    direction.is_public_lock_storage(exit_obj.db_lock_storage),
                    direction.is_public_exit(exit_obj),
                )
        exit_obj.locks.remove("view")
        self.assertFalse(direction.is_public_lock_storage(exit_obj.db_lock_storage))
        self.assertFalse(direction.is_public_lock_storage(""))

    def test_is_public_exit(self):
        exit_obj = self.make_exit("Door", destination=_make_room("Room"))
        self.assertTrue(direction.is_public_exit(exit_obj))
        exit_obj.locks.add("view: true()")
        self.assertTrue(direction.is_public_exit(exit_obj))
        exit_obj.locks.add("search:perm(Admin)")
        self.assertFalse(direction.is_public_exit(exit_obj))

    def test_one_query_per_room(self):
        north = self.placed_room("North", 0, 1)
        for i in range(5):
            self.make_exit(f"Way {i}", [f"w{i}"], destination=north)
        direction.room_exit_tags(self.origin)  # warm Evennia's caches
        with CaptureQueriesContext(connection) as queries:
            direction.room_exit_tags(self.origin)
        self.assertEqual(len(queries), 1)

    def test_tag_memo_reuses_a_rooms_tags(self):
        self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        direction.room_exit_tags(self.origin)
        with direction.tag_memo(), CaptureQueriesContext(connection) as queries:
            first = direction.room_exit_tags(self.origin)
            second = direction.room_exit_tags(self.origin)
        self.assertIs(first, second)
        self.assertEqual(len(queries), 1)

    def test_tag_memo_seed(self):
        with direction.tag_memo({self.origin.id: {"seeded": True}}):
            self.assertEqual(direction.room_exit_tags(self.origin), {"seeded": True})
        self.assertNotIn("seeded", direction.room_exit_tags(self.origin))


class TestTagFormatting(ExitTagTestCase):
    """format_tagged_name, exit_triggers and tag_prefixes."""

    def test_tagged_name(self):
        exit_obj = self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        tag = self.tag_of(exit_obj)
        self.assertEqual(
            direction.format_tagged_name("Salt Flats", tag, key=exit_obj.key),
            "|y<N>|n Salt Flats",
        )

    def test_name_that_is_only_a_direction_shows_the_tag_alone(self):
        for key in ("north", "n", "North"):
            with self.subTest(key=key):
                exit_obj = self.make_exit(key, destination=_make_room("Far"))
                tag = self.tag_of(exit_obj)
                self.assertEqual(direction.format_tagged_name(key, tag, key=key), "|y<N>|n")
                exit_obj.delete()

    def test_untagged_name_is_unchanged(self):
        self.assertEqual(direction.format_tagged_name("Gate", None, key="Gate"), "Gate")

    def test_format_setting(self):
        exit_obj = self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        tag = self.tag_of(exit_obj)
        with self.settings(MAPS_EXIT_TAG_FORMAT="[{tag}] {name}"):
            self.assertEqual(
                direction.format_tagged_name("Salt Flats", tag, key="Salt Flats"),
                "[N] Salt Flats",
            )
            self.assertEqual(direction.format_tagged_name("n", tag, key="n"), "[N]")

    def test_triggers_add_synonyms_without_the_key(self):
        exit_obj = self.make_exit("Salt Flats", ["n", "flats"], destination=_make_room("Flats"))
        triggers = direction.exit_triggers(exit_obj, self.tag_of(exit_obj))
        self.assertCountEqual(triggers, ["flats", "n", "north"])
        self.assertEqual(len(triggers), len(set(triggers)))

    def test_triggers_of_a_direction_key(self):
        exit_obj = self.make_exit("north", destination=_make_room("Far"))
        self.assertEqual(direction.exit_triggers(exit_obj, self.tag_of(exit_obj)), ["n"])

    def test_triggers_of_an_inferred_tag(self):
        exit_obj = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        self.assertEqual(direction.exit_triggers(exit_obj, self.tag_of(exit_obj)), ["n", "north"])

    def test_triggers_without_a_tag_are_the_aliases(self):
        exit_obj = self.make_exit("Rickety Ladder", ["Ladder"], destination=_make_room("Loft"))
        self.assertEqual(direction.exit_triggers(exit_obj, None), ["ladder"])

    def test_tag_prefixes(self):
        exit_obj = self.make_exit("Rickety Ladder", ["ladder"], destination=_make_room("Loft"))
        prefixes = direction.tag_prefixes(exit_obj)
        self.assertIn("<N>", prefixes)
        self.assertIn("<OUT>", prefixes)
        self.assertIn("<LADDER>", prefixes)
        self.assertEqual(len(prefixes), 13)


class TestInferredNeverLayout(ExitTagTestCase):
    """An inferred direction never moves or places a room (D4)."""

    def test_resolve_and_place_relative_ignore_an_inferred_direction(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        self.assertEqual(self.tag_of(archway).label, "N")
        self.assertIsNone(direction.resolve(archway))
        self.assertIsNone(placement.place_relative(self.origin, archway))

    def test_creating_an_undeclared_exit_places_nothing(self):
        far = _make_room("Far")
        self.make_exit("Archway", destination=far)
        self.assertFalse(RoomTile.objects.filter(room=far).exists())

    def test_reflow_from_a_room_with_only_inferred_tags_moves_nothing(self):
        # Documents intent only: an inferred tag always agrees with the rooms'
        # current cells, so no implementation could move anything here. The
        # test that can fail is test_inferred_direction_never_steers_a_reflow.
        north = self.placed_room("North", 0, 1)
        self.make_exit("Archway", destination=north)
        self.make_exit("Archway Back", location=north, destination=self.origin)
        result = layout.plan(self.origin)
        self.assertEqual(result.moves, [])
        self.assertEqual(result.report.conflicts, [])

    def test_inferred_direction_never_steers_a_reflow(self):
        # A5: A pinned at (0,0); A -east-> C; C -north-> B; B at (0,1)
        # with an undeclared A -> B that fits N. Layout must follow the
        # declared path and put B at (1,1).
        placement.set_pin(self.origin, True)
        c_room = _make_room("C")
        b_room = self.placed_room("B", 0, 1)
        self.make_exit("east", destination=c_room)
        self.make_exit("north", location=c_room, destination=b_room)
        undeclared = self.make_exit("Archway", destination=b_room)
        self.assertEqual(self.tag_of(undeclared).label, "N")
        result = layout.plan(self.origin)
        moves = {m.room.id: (m.x, m.y) for m in result.moves}
        self.assertEqual(moves.get(b_room.id), (1, 1))
        # C was auto-placed at (1, 0) when `east` was dug.
        self.assertEqual(RoomTile.objects.get(room=c_room).x, 1)
        self.assertEqual(result.report.conflicts, [])

    def test_misplaced_inferred_neighbour_stays_put_after_a_reflow(self):
        # Documents intent only, as above; A5's reflow test is the guard.
        far = self.placed_room("Far", 1, 1)
        self.make_exit("Track", destination=far)
        placement.apply_plan(layout.plan(self.origin))
        tile = RoomTile.objects.get(room=far)
        self.assertEqual((tile.x, tile.y), (1, 1))


class MixinTestCase(ExitTagTestCase):
    """ExitTagTestCase with MapsExitMixin exits."""

    exit_typeclass = MapsTestExit

    def assert_moves_with(self, command, exit_obj):
        """execute_cmd(command) takes char1 through exit_obj, then puts it back."""
        start = self.char1.location
        self.char1.execute_cmd(command)
        self.assertEqual(self.char1.location, exit_obj.destination, command)
        self.char1.move_to(start, quiet=True, move_hooks=False)

    def assert_stays_with(self, command):
        start = self.char1.location
        self.char1.execute_cmd(command)
        self.assertEqual(self.char1.location, start, command)


class TestMapsExitMixin(MixinTestCase):
    """The traversal command answers the tag's synonyms; the name stays plain."""

    def test_salt_flats_acceptance(self):
        # #183: `Salt Flats;n` lists as <N> Salt Flats and answers to
        # salt flats, n, north and its other alias.
        salt = self.make_exit("Salt Flats", ["n", "flats"], destination=_make_room("Flats"))
        self.assertEqual(built_triggers(salt), {"salt flats", "n", "north", "flats"})
        self.assertEqual(salt.get_tagged_name(self.char1), "|y<N>|n Salt Flats")
        for command in ("north", "n", "salt flats", "flats", "NORTH"):
            with self.subTest(command=command):
                self.assert_moves_with(command, salt)

    def test_display_name_key_and_aliases_stay_plain(self):
        salt = self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        built_triggers(salt)
        salt.at_cmdset_get(force_init=True)
        self.assertEqual(salt.get_display_name(self.char1), "Salt Flats")
        self.assertEqual(salt.key, "Salt Flats")
        self.assertEqual(salt.aliases.all(), ["n"])

    def test_out_answers_o(self):
        street = self.make_exit("out", destination=_make_room("Street"))
        self.assertEqual(built_triggers(street), {"out", "o"})
        self.assert_moves_with("o", street)

    def test_inferred_direction_is_a_trigger(self):
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        self.assertEqual(built_triggers(archway), {"archway", "n", "north"})
        self.assert_moves_with("n", archway)

    def test_secret_exit_gets_no_inferred_trigger(self):
        bookcase = self.make_exit("Bookcase", destination=self.placed_room("Study", 0, 1))
        bookcase.locks.add("view:perm(Builder)")
        self.assertEqual(built_triggers(bookcase), {"bookcase"})

    def test_exit_into_a_hidden_room_gets_no_inferred_trigger(self):
        study = self.placed_room("Study", 0, 1)
        study.db.allow_teleport = "secret"
        archway = self.make_exit("Archway", destination=study)
        self.assertEqual(built_triggers(archway), {"archway"})

    def test_exit_without_view_lock_gets_no_inferred_trigger(self):
        bookcase = self.make_exit("Bookcase", destination=self.placed_room("Study", 0, 1))
        bookcase.locks.remove("view")
        self.assertEqual(built_triggers(bookcase), {"bookcase"})

    def test_declared_secret_exit_keeps_its_trigger(self):
        hatch = self.make_exit("Hatch", ["n"], destination=_make_room("Below"))
        hatch.locks.add("view:perm(Builder)")
        self.assertEqual(built_triggers(hatch), {"hatch", "n", "north"})

    def test_unlinked_declared_exit_still_builds(self):
        salt = self.make_exit("Salt Flats", ["n"])
        self.assertEqual(built_triggers(salt), {"salt flats", "n", "north"})

    def test_at_init_forgets_the_recorded_triggers(self):
        salt = self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        built_triggers(salt)
        self.assertIsNotNone(salt.ndb.maps_exit_triggers)
        salt.at_init()
        self.assertIsNone(salt.ndb.maps_exit_triggers)
        self.assertIsNone(salt.ndb.maps_exit_state)
        self.assertEqual(built_triggers(salt), {"salt flats", "n", "north"})


class TestExitCommandRefresh(MixinTestCase):
    """Built commands follow the map and the room's exit set (D5)."""

    def commit(self):
        return self.captureOnCommitCallbacks(execute=True)

    def test_move_updates_inferred_tag_and_triggers(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        self.assertEqual(built_triggers(archway), {"archway", "n", "north"})
        with self.commit():
            placement.move_tile(north, 1, 0)
        self.assertEqual(archway.get_exit_tag().label, "E")
        self.assertEqual(built_triggers(archway), {"archway", "e", "east"})
        self.assert_moves_with("e", archway)
        self.assert_stays_with("n")

    def test_rooms_with_an_exit_to_the_moved_room_refresh(self):
        # Neighbour scope: moving A changes the tag of B -> A, which lives
        # in B, not in A.
        b_room = self.placed_room("B", 5, 5)
        a_room = self.placed_room("A", 5, 6)
        exit_b_a = self.make_exit("Arch", location=b_room, destination=a_room)
        self.assertEqual(built_triggers(exit_b_a), {"arch", "n", "north"})
        with self.commit():
            placement.move_tile(a_room, 6, 5)
        self.assertEqual(built_triggers(exit_b_a), {"arch", "e", "east"})

    def test_rooms_the_moved_room_leads_to_refresh(self):
        # B -> C's tag counts B's exits; moving B changes it from C's side
        # too (C -> B).
        b_room = self.placed_room("B", 5, 5)
        c_room = self.placed_room("C", 5, 6)
        self.make_exit("Arch", location=b_room, destination=c_room)
        back = self.make_exit("Arch Back", location=c_room, destination=b_room)
        self.assertEqual(built_triggers(back), {"arch back", "s", "south"})
        with self.commit():
            placement.move_tile(b_room, 4, 6)
        self.assertEqual(built_triggers(back), {"arch back", "w", "west"})

    def test_unplace_drops_the_inferred_trigger(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        built_triggers(archway)
        with self.commit():
            placement.unplace_tile(north)
        self.assertEqual(built_triggers(archway), {"archway"})

    def test_plane_cascade_delete_refreshes(self):
        other = _make_plane("Annex")
        hall = self.placed_room("Hall", 0, 0, plane=other)
        wing = self.placed_room("Wing", 1, 0, plane=other)
        corridor = self.make_exit("Corridor", location=hall, destination=wing)
        self.assertEqual(built_triggers(corridor), {"corridor", "e", "east"})
        with self.commit():
            MapPlane.objects.filter(pk=other.pk).delete()
        self.assertEqual(built_triggers(corridor), {"corridor"})

    def test_reflow_refreshes_on_commit(self):
        placement.set_pin(self.origin, True)
        far = self.placed_room("Far", 3, 3)
        self.make_exit("east", destination=far)
        archway = self.make_exit("Archway", destination=far)
        self.assertEqual(built_triggers(archway), {"archway"})
        with self.commit():
            placement.apply_plan(layout.plan(self.origin))
        # Far is now at (1, 0); `east` declares E, so Archway can't take it.
        self.assertEqual(RoomTile.objects.get(room=far).x, 1)
        self.assertEqual(built_triggers(archway), {"archway"})
        lane = self.make_exit("Lane", location=far, destination=self.origin)
        self.assertEqual(built_triggers(lane), {"lane", "w", "west"})

    def test_reflow_that_rolls_back_refreshes_nothing(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        built_triggers(archway)
        move = layout.Move(room=north, plane=self.plane, x=1, y=0, created=False, pinned=False)
        with (
            self.commit(),
            contextlib.suppress(RuntimeError),
            transaction.atomic(),
        ):
            placement.apply_plan(layout.ReflowPlan(report=layout.LayoutReport(), moves=[move]))
            raise RuntimeError("roll back")
        archway.at_cmdset_get()
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway", "n", "north"})

    def test_repeated_moves_are_idempotent(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        built_triggers(archway)
        for _ in range(3):
            with self.commit():
                placement.move_tile(north, 0, 1)
        (cmdset,) = [c for c in archway.cmdset.cmdset_stack if c.key == "ExitCmdSet"]
        (command,) = cmdset.commands
        self.assertEqual(sorted(command.aliases), ["n", "north"])
        self.assertEqual(archway.aliases.all(), [])

    def test_new_sibling_takes_the_direction_away(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        built_triggers(archway)
        with self.commit():
            gate = self.make_exit("Gate", destination=north)
        self.assertEqual(built_triggers(archway), {"archway"})
        with self.commit():
            gate.delete()
        self.assertEqual(built_triggers(archway), {"archway", "n", "north"})

    def test_new_declared_sibling_takes_the_direction_away(self):
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        built_triggers(archway)
        with self.commit():
            self.make_exit("Road", ["n"], destination=_make_room("Elsewhere"))
        self.assertEqual(built_triggers(archway), {"archway"})

    def test_force_init_alias_edit_cascades_to_siblings(self):
        # Evennia's `alias` command and Building's doors rebuild one exit
        # with force_init; siblings whose tags depend on it follow.
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        road = self.make_exit("Road", destination=_make_room("Elsewhere"))
        built_triggers(archway)
        built_triggers(road)
        road.aliases.add("n")
        with self.commit():
            road.at_cmdset_get(force_init=True)
        self.assertEqual(built_triggers(road), {"road", "n", "north"})
        self.assertEqual(built_triggers(archway), {"archway"})

    def test_rename_refreshes_siblings(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=_make_room("Yard"))
        built_triggers(archway)
        with self.commit():
            gate.key = "north"
        self.assertEqual(built_triggers(archway), {"archway"})

    def test_move_to_refreshes_both_rooms(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=north)
        other = self.placed_room("Other", 9, 9)
        built_triggers(archway)
        self.assertEqual(built_triggers(archway), {"archway"})
        with self.commit():
            gate.move_to(other, quiet=True, move_hooks=True)
        self.assertEqual(built_triggers(archway), {"archway", "n", "north"})

    def test_relinked_exit_heals_before_matching(self):
        # Review 2 #4: no hook fires for @link; the zero-query state check
        # in at_cmdset_get rebuilds before the command handler matches.
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        east = self.placed_room("East", 1, 0)
        built_triggers(archway)
        archway.destination = east
        self.assert_moves_with("e", archway)
        self.assert_stays_with("n")

    def test_direct_location_write_heals_both_rooms_before_matching(self):
        # Building archives and restores exits with `exit.location = ...`,
        # which fires no hook. The moved exit notices on its next
        # at_cmdset_get in its new room and refreshes the old room too. (An
        # exit written to location None is never consulted again; the next
        # look in its old room heals that case.)
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=north)
        built_triggers(archway)
        built_triggers(gate)
        other = self.placed_room("Other", 9, 9)
        gate.location = other
        self.char1.move_to(other, quiet=True, move_hooks=False)
        self.char1.execute_cmd("gate")
        self.assertEqual(self.char1.location, north)
        self.char1.move_to(self.origin, quiet=True, move_hooks=False)
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway", "n", "north"})
        self.assert_moves_with("n", archway)

    def test_stock_exits_are_never_rebuilt(self):
        north = self.placed_room("North", 0, 1)
        stock = self.make_exit("Lane", destination=north, typeclass=DefaultExit)
        stock.at_cmdset_get()
        before = [c for c in stock.cmdset.cmdset_stack if c.key == "ExitCmdSet"]
        with self.commit():
            placement.move_tile(north, 1, 0)
        after = [c for c in stock.cmdset.cmdset_stack if c.key == "ExitCmdSet"]
        self.assertEqual([id(c) for c in before], [id(c) for c in after])
        self.assertEqual(set(before[0].commands[0].aliases), set())

    def test_refresh_leaves_unbuilt_exits_alone(self):
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        self.assertEqual(exit_commands.refresh_exit_commands({self.origin.id}), 0)
        built_triggers(archway)
        self.assertEqual(exit_commands.refresh_exit_commands({self.origin.id}), 1)

    def test_affected_room_ids(self):
        a_room = self.placed_room("A", 5, 5)
        b_room = _make_room("B")
        c_room = _make_room("C")
        self.make_exit("to b", location=a_room, destination=b_room)
        self.make_exit("from c", location=c_room, destination=a_room)
        self.make_exit("dangling", location=c_room)
        self.assertEqual(
            exit_commands.affected_room_ids({a_room.id}), {a_room.id, b_room.id, c_room.id}
        )

    def test_web_thread_refresh_goes_through_the_reactor(self):
        handed = []

        def run():
            try:
                exit_commands.schedule_refresh({self.origin.id}, expand=False)
            finally:
                connection.close()

        with mock.patch("twisted.internet.reactor.callFromThread", side_effect=handed.append):
            worker = threading.Thread(target=run)
            worker.start()
            worker.join()
        self.assertEqual(len(handed), 1)
        self.assertTrue(callable(handed[0]))

    def test_on_commit_callbacks_have_a_qualname(self):
        # on_commit(robust=True) logs __qualname__ when a callback raises.
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            exit_commands.schedule_refresh({self.origin.id})
        self.assertEqual(len(callbacks), 1)
        self.assertTrue(callbacks[0].__qualname__)


class TestExitSetChanges(MixinTestCase):
    """The exit-set record catches exits joining or leaving by direct writes (review #2)."""

    def test_exit_restored_by_a_direct_location_write_heals_before_matching(self):
        # Building archives (location = None) and restores (location = room)
        # entrances. Restoring Gate;n must take n back from Archway before the
        # next command matches, with no look in between.
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", ["n"], destination=_make_room("Yard"))
        built_triggers(archway)
        built_triggers(gate)
        gate.location = None
        self.origin.get_display_exits(self.char1)  # the look that heals the archive
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway", "n", "north"})
        gate.location = self.origin
        self.assert_moves_with("n", gate)
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway"})

    def test_at_init_forgets_the_exit_set(self):
        archway = self.make_exit("Archway", destination=_make_room("Yard"))
        built_triggers(archway)
        self.assertEqual(archway.ndb.maps_exit_siblings, frozenset({archway.id}))
        archway.at_init()
        self.assertIsNone(archway.ndb.maps_exit_siblings)


class TestNoMixinFastPath(ExitTagTestCase):
    """A game with no MapsExitMixin class pays no refresh queries (review #7)."""

    def _queries(self):
        north = self.placed_room(f"North {self.id()[-6:]}", 5, 5)
        with (
            CaptureQueriesContext(connection) as queries,
            self.captureOnCommitCallbacks(execute=True),
        ):
            placement.move_tile(north, 6, 5)
            placement.unplace_tile(north)
        return len(queries)

    def test_no_refresh_queries_without_the_mixin(self):
        from evennia_maps import listeners
        from evennia_maps.signals import tile_removed

        with (
            mock.patch.object(exit_commands, "MIXIN_IN_USE", False),
            mock.patch.object(
                exit_commands, "affected_room_ids", wraps=exit_commands.affected_room_ids
            ) as affected,
        ):
            flagged_off = self._queries()
            affected.assert_not_called()
        tile_placed.disconnect(listeners.on_tile_placed)
        tile_removed.disconnect(listeners.on_tile_removed)
        try:
            disconnected = self._queries()
        finally:
            tile_placed.connect(listeners.on_tile_placed)
            tile_removed.connect(listeners.on_tile_removed)
        self.assertEqual(flagged_off, disconnected)
        with mock.patch.object(
            exit_commands, "affected_room_ids", wraps=exit_commands.affected_room_ids
        ) as affected:
            flagged_on = self._queries()
        affected.assert_called()
        self.assertGreater(flagged_on, flagged_off)

    def test_defining_a_mixin_exit_class_sets_the_flag(self):
        with mock.patch.object(exit_commands, "MIXIN_IN_USE", False):
            type("LateExit", (MapsExitMixin, DefaultExit), {"__module__": __name__})
            self.assertTrue(exit_commands.MIXIN_IN_USE)


class TestAdminRoomChange(MixinTestCase):
    """An admin edit handing a tile to another room refreshes the room that lost it (#11)."""

    def test_room_that_lost_its_tile_is_refreshed(self):
        from types import SimpleNamespace

        from django.contrib import admin

        from evennia_maps.admin import RoomTileAdmin

        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        self.assertEqual(built_triggers(archway), {"archway", "n", "north"})
        other = _make_room("Other")
        tile = RoomTile.objects.get(room=north)
        tile.room = other
        form = SimpleNamespace(changed_data=["room"], initial={"room": north.pk})
        with self.captureOnCommitCallbacks(execute=True):
            RoomTileAdmin(RoomTile, admin.site).save_model(None, tile, form, change=True)
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway"})


class TestFailureIsolation(MixinTestCase):
    """A failing tag computation never breaks exits, placement or a reflow."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(
            direction, "room_exit_tags", side_effect=RuntimeError("tag failure")
        )
        self.salt = self.make_exit("Salt Flats", ["flats"], destination=_make_room("Flats"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_exit_still_traversable_by_key_and_alias(self):
        with self.assertLogs("evennia", level="ERROR"):
            self.assertEqual(built_triggers(self.salt), {"salt flats", "flats"})
        self.assert_moves_with("salt flats", self.salt)

    def test_refresh_failure_is_logged_and_placement_succeeds(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        with self.assertLogs("evennia", level="ERROR"):
            built_triggers(archway)
        received = []

        def _second_receiver(sender, **kwargs):
            received.append(kwargs["tile"].room_id)

        tile_placed.connect(_second_receiver)
        self.addCleanup(tile_placed.disconnect, _second_receiver)
        move = layout.Move(room=north, plane=self.plane, x=2, y=2, created=False, pinned=False)
        room3 = _make_room("Room3")
        new = layout.Move(room=room3, plane=self.plane, x=3, y=3, created=True, pinned=False)
        with self.assertLogs("evennia", "ERROR"), self.captureOnCommitCallbacks(execute=True):
            placement.apply_plan(layout.ReflowPlan(report=layout.LayoutReport(), moves=[move, new]))
        self.assertCountEqual(received, [north.id, room3.id])
        self.assertEqual(RoomTile.objects.get(room=north).x, 2)


class TestDisplayExits(MixinTestCase):
    """MapsRoomMixin's tagged, compass-ordered exit list (D6)."""

    def exits_line(self, room=None, **kwargs):
        return (room or self.origin).get_display_exits(self.char1, **kwargs)

    def test_compass_order_then_the_rest_alphabetically(self):
        far = _make_room("Far")
        names = ["out", "in", "d", "u", "nw", "w", "sw", "s", "se", "e", "ne", "n"]
        for name in names:
            self.make_exit(name, destination=far)
        self.make_exit("Zigzag Path", destination=far)
        self.make_exit("Rickety Ladder", ["ladder"], destination=far)
        self.make_exit("archway", destination=far)
        self.assertEqual(
            self.exits_line(),
            "|wExits:|n |y<N>|n, |y<NE>|n, |y<E>|n, |y<SE>|n, |y<S>|n, |y<SW>|n, |y<W>|n, "
            "|y<NW>|n, |y<UP>|n, |y<DOWN>|n, |y<IN>|n, |y<OUT>|n, archway, "
            "|y<LADDER>|n Rickety Ladder, and Zigzag Path",
        )

    def test_salt_flats_example(self):
        self.make_exit("Salt Flats", ["n", "flats"], destination=_make_room("Flats"))
        self.make_exit("Hot Springs", ["s"], destination=_make_room("Springs"))
        self.assertEqual(self.exits_line(), "|wExits:|n |y<N>|n Salt Flats and |y<S>|n Hot Springs")

    def test_inferred_tag_is_listed_like_a_declared_one(self):
        self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        self.make_exit("Gate", ["e"], destination=_make_room("East"))
        self.assertEqual(self.exits_line(), "|wExits:|n |y<N>|n Archway and |y<E>|n Gate")

    def test_hidden_exit_not_listed_but_still_counts(self):
        north = self.placed_room("North", 0, 1)
        bookcase = self.make_exit("Bookcase", destination=north)
        bookcase.locks.add("view:perm(Developer)")
        self.make_exit("Archway", destination=north)
        # char2 is a player; char1, a superuser, would see the bookcase.
        self.assertEqual(self.origin.get_display_exits(self.char2), "|wExits:|n Archway")

    def test_exit_order_falls_back_to_evennia(self):
        self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        self.make_exit("Gate", destination=_make_room("Yard"))
        line = self.exits_line(exit_order=("Gate",))
        self.assertEqual(line, "|wExits:|n Gate and Salt Flats")

    def test_unlinked_declared_exit_is_listed(self):
        self.make_exit("Salt Flats", ["n"])
        self.assertEqual(self.exits_line(), "|wExits:|n |y<N>|n Salt Flats")

    def test_room_with_only_stock_exits_matches_evennia(self):
        from evennia.objects.objects import DefaultRoom

        north = self.placed_room("North", 0, 1)
        self.make_exit("north", destination=_make_room("Far"), typeclass=DefaultExit)
        self.make_exit("Archway", destination=north, typeclass=DefaultExit)
        self.assertEqual(self.exits_line(), DefaultRoom.get_display_exits(self.origin, self.char1))
        self.assertEqual(self.exits_line(), "|wExits:|n north and Archway")

    def test_stock_exit_beside_a_mixin_exit_is_listed_untagged(self):
        self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        self.make_exit("south", destination=_make_room("Springs"), typeclass=DefaultExit)
        self.assertEqual(self.exits_line(), "|wExits:|n |y<N>|n Salt Flats and south")

    def test_look_shows_the_tags(self):
        self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        self.assertIn("|wExits:|n |y<N>|n Salt Flats", self.char1.at_look(self.origin))

    def test_query_count_does_not_grow_with_exits(self):
        def count(n):
            room = self.placed_room(f"Room {n}", 20 + n, 20)
            for i in range(n):
                self.make_exit(f"Way {i}", [f"w{i}"], location=room, destination=self.origin)
            self.exits_line(room)  # warm Evennia's caches
            with CaptureQueriesContext(connection) as queries:
                line = self.exits_line(room)
            # The tagged path ran: a fallback to Evennia's list would show no tag.
            self.assertIn("|y<W0>|n Way 0", line)
            return len(queries)

        self.assertEqual(count(2), count(6))
        self.assertLessEqual(count(3), 1)

    def test_tag_failure_falls_back_to_evennia(self):
        self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        with (
            mock.patch.object(direction, "room_exit_tags", side_effect=RuntimeError("boom")),
            self.assertLogs("evennia", level="ERROR"),
        ):
            self.assertEqual(self.exits_line(), "|wExits:|n Salt Flats")


class TestTriggerDrift(MixinTestCase):
    """A tag shown on look always works as a command (A1)."""

    def test_relinked_exit_heals_on_look(self):
        archway = self.make_exit("Archway", destination=self.placed_room("North", 0, 1))
        east = self.placed_room("East", 1, 0)
        built_triggers(archway)
        archway.db_destination = east
        archway.save(update_fields=["db_destination"])
        archway.ndb.maps_exit_state = None  # as if another process relinked it
        self.assertEqual(self.exits_line(), "|wExits:|n |y<E>|n Archway")
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway", "e", "east"})

    def test_renamed_sibling_heals_on_look(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=_make_room("Yard"))
        built_triggers(archway)
        gate.key = "north"  # at_rename's refresh waits for a commit that never comes here
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway", "n", "north"})
        self.assertEqual(self.exits_line(), "|wExits:|n |y<N>|n and Archway")
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway"})

    def test_exit_removed_by_a_direct_location_write_heals_on_look(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=north)
        built_triggers(archway)
        gate.location = None
        self.assertEqual(self.exits_line(), "|wExits:|n |y<N>|n Archway")
        self.assert_moves_with("n", archway)

    def test_look_query_count_with_a_stale_exit(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=_make_room("Yard"))
        built_triggers(archway)
        built_triggers(gate)
        self.exits_line()
        with CaptureQueriesContext(connection) as fresh:
            self.exits_line()
        gate.db_key = "north"  # no at_rename: the look must heal it
        with CaptureQueriesContext(connection) as stale:
            self.exits_line()
        self.assertEqual(archway.ndb.maps_exit_triggers, {"archway"})
        self.assertEqual(len(stale), len(fresh))

    def exits_line(self):
        return self.origin.get_display_exits(self.char1)


class TestWithoutMixins(ExitTagTestCase):
    """A game without MapsExitMixin sees no change (D15, D20)."""

    def test_appearance_and_commands_unchanged(self):
        from evennia.objects.objects import DefaultRoom

        north = self.placed_room("North", 0, 1)
        declared = self.make_exit("north", destination=_make_room("Far"))
        archway = self.make_exit("Archway", destination=north)
        self.assertNotIsInstance(archway, MapsExitMixin)
        self.assertEqual(
            self.origin.get_display_exits(self.char1),
            DefaultRoom.get_display_exits(self.origin, self.char1),
        )
        self.assertEqual(built_triggers(declared), {"north"})
        self.assertEqual(built_triggers(archway), {"archway"})
        before = [id(c) for e in (declared, archway) for c in e.cmdset.cmdset_stack]
        with self.captureOnCommitCallbacks(execute=True):
            placement.move_tile(north, 1, 0)
        after = [id(c) for e in (declared, archway) for c in e.cmdset.cmdset_stack]
        self.assertEqual(before, after)
        self.assertEqual(built_triggers(archway), {"archway"})


class ExitCommandTestCase(MapsCommandTestCase):
    """+map with MapsExitMixin exits; the fixture exit is deleted."""

    exit_typeclass = MapsTestExit

    def setUp(self):
        super().setUp()
        self.exit.delete()
        self.plane = _make_plane()
        placement.place_tile(self.room1, self.plane, 0, 0)

    def make_exit(self, key, aliases=None, location=None, destination=None, **kwargs):
        return create.create_object(
            kwargs.pop("typeclass", self.exit_typeclass),
            key=key,
            aliases=aliases or [],
            location=location or self.room1,
            destination=destination,
        )

    def placed_room(self, key, x, y, plane=None):
        room = _make_room(key)
        placement.place_tile(room, plane or self.plane, x, y)
        return room


class TestCmdMapExits(ExitCommandTestCase):
    """+map/exits [<room>] (D8, A11)."""

    def test_lists_tags_sources_and_triggers(self):
        self.make_exit("Salt Flats", ["n", "flats"], destination=_make_room("Flats"))
        self.make_exit("Archway", destination=self.placed_room("East", 1, 0))
        self.make_exit("Rickety Ladder", ["ladder"], destination=_make_room("Loft"))
        self.make_exit("Gate", destination=_make_room("Yard"))
        result = self.call(CmdMap(), "/exits", caller=self.char1)
        lines = result.splitlines()
        self.assertEqual(lines[0], f"Exits of {self.room1.key} (4)")
        self.assertEqual(
            lines[1:5],
            [
                "  <N> Salt Flats — tag N (declared) — triggers: salt flats, flats, n, north",
                "  <E> Archway — tag E (map) — triggers: archway, e, east",
                "  Gate — no tag — triggers: gate",
                "  <LADDER> Rickety Ladder — tag LADDER (alias) — triggers: rickety ladder, ladder",
            ],
        )
        self.assertEqual(
            lines[-1], "The tag is shown beside the exit's name; it is not part of the name."
        )

    def test_says_why_an_exit_into_a_secret_room_has_no_tag(self):
        study = self.placed_room("Study", 0, 1)
        study.db.allow_teleport = "secret"
        self.make_exit("Archway", destination=study)
        result = self.call(CmdMap(), "/exits", caller=self.char1)
        self.assertIn(
            "  Archway — no tag (leads into a staff or secret room; such exits never take"
            " a direction from the map) — triggers: archway",
            result,
        )

    def test_names_a_room(self):
        hall = self.placed_room("Hall", 5, 5)
        self.make_exit("north", location=hall, destination=_make_room("Far"))
        result = self.call(CmdMap(), f"/exits #{hall.id}", caller=self.char1)
        self.assertIn("Exits of Hall (1)", result)
        self.assertIn("  <N> — tag N (declared) — triggers: north, n", result)

    def test_stock_exit_and_hidden_exit(self):
        self.make_exit("Lane", destination=_make_room("Lane End"), typeclass=DefaultExit)
        bookcase = self.make_exit("Bookcase", destination=_make_room("Study"))
        bookcase.locks.add("view:perm(Developer)")
        panel = self.make_exit("Panel", destination=_make_room("Vault"), typeclass=DefaultExit)
        panel.locks.add("view:perm(Developer)")
        result = self.call(CmdMap(), "/exits", caller=self.char1)
        self.assertIn("  Lane — (no tag: not a MapsExitMixin exit) — triggers: lane", result)
        self.assertIn(
            "  Panel (hidden from players) — (no tag: not a MapsExitMixin exit) — triggers: panel",
            result,
        )
        self.assertIn("  Bookcase (hidden from players) — no tag — triggers: bookcase", result)

    def test_builds_a_command_nobody_has_used(self):
        salt = self.make_exit("Salt Flats", ["n"], destination=_make_room("Flats"))
        salt.at_init()
        self.assertIsNone(salt.ndb.maps_exit_triggers)
        result = self.call(CmdMap(), "/exits", caller=self.char1)
        self.assertIn("triggers: salt flats, n, north", result)
        self.assertIsNotNone(salt.ndb.maps_exit_triggers)

    def test_heals_a_stale_command_before_printing(self):
        north = self.placed_room("North", 0, 1)
        archway = self.make_exit("Archway", destination=north)
        gate = self.make_exit("Gate", destination=_make_room("Yard"))
        built_triggers(archway)
        gate.db_key = "north"
        result = self.call(CmdMap(), "/exits", caller=self.char1)
        self.assertIn("  Archway — no tag — triggers: archway", result)

    def test_no_exits(self):
        bare = self.placed_room("Bare", 7, 7)
        result = self.call(CmdMap(), f"/exits #{bare.id}", caller=self.char1)
        self.assertIn("Bare: No exits.", result)

    def test_not_a_room(self):
        result = self.call(CmdMap(), f"/exits #{self.obj1.id}", caller=self.char1)
        self.assertIn("That is not a room.", result)

    def test_bad_arguments(self):
        for args in ("not-a-number", "999999999", "#999999999"):
            with self.subTest(args=args):
                result = self.call(CmdMap(), f"/exits {args}", caller=self.char1)
                self.assertIn("Could not find", result)

    def test_players_are_refused(self):
        result = self.call(CmdMap(), "/exits", caller=self.char2)
        self.assertIn("staff permissions", result)


class TestCmdMapCheckExitReports(ExitCommandTestCase):
    """+map/check's exit-tag reports (D9, D21, D25, A7, A14)."""

    def check(self):
        return self.call(CmdMap(), "/check", caller=self.char1)

    def test_sections_present_with_mixin_exits(self):
        self.make_exit("Gate", destination=_make_room("Yard"))
        result = self.check()
        self.assertIn("Declared directions that disagree with the map: 0", result)
        self.assertIn("Triggers shared by two or more exits in one room: 0", result)
        self.assertIn("Exit names that begin with a tag: 0", result)

    def test_planar_disagreement(self):
        self.make_exit("east", destination=self.placed_room("North Room", 0, 1))
        result = self.check()
        self.assertIn("Declared directions that disagree with the map: 1", result)
        self.assertIn(f"  {self.room1.key}: east (E) — expected (1, 0), found (0, 1)", result)

    def test_agreeing_exit_is_not_reported(self):
        self.make_exit("north", destination=self.placed_room("North Room", 0, 1))
        self.assertIn("Declared directions that disagree with the map: 0", self.check())

    def test_cross_plane_disagreement(self):
        annex = _make_plane("Annex")
        self.make_exit("Hall", ["n"], destination=self.placed_room("Annex Hall", 0, 1, annex))
        result = self.check()
        self.assertIn(
            f"  {self.room1.key}: Hall (N) — expected (0, 1), found (0, 1) on Annex", result
        )

    def test_generated_alias_with_a_layout_override_keeps_its_declared_direction(self):
        from evennia_maps.nesting import GENERATED_DIRECTION_CATEGORY

        annex = _make_plane("Annex")
        hall = self.placed_room("Annex Hall", 0, 1, annex)
        door = self.make_exit("Bakery", destination=hall)
        door.aliases.add("in", category=GENERATED_DIRECTION_CATEGORY)

        with self.settings(MAPS_DIRECTION_OFFSETS={"in": (0, 1, 0, "planar")}):
            self.assertEqual(door.get_exit_tag().label, "N")
            self.assertEqual(built_triggers(door), {"bakery", "in", "n", "north"})
            self.assertIn(
                f"  {self.room1.key}: Bakery (N) — expected (0, 1), found (0, 1) on Annex",
                self.check(),
            )

    def test_vertical_disagreement(self):
        ground = _make_plane("Tower 0", zstack="tower", elevation=0)
        upper = _make_plane("Tower 1", zstack="tower", elevation=1)
        hall = self.placed_room("Tower Hall", 0, 0, ground)
        loft = self.placed_room("Loft", 1, 0, upper)
        self.make_exit("up", location=hall, destination=loft)
        result = self.check()
        self.assertIn(
            "  Tower Hall: up (UP) — expected (0, 0) one floor up, found (1, 0) on Tower 1", result
        )

    def test_vertical_exit_from_a_standalone_plane_is_not_reported(self):
        self.make_exit("up", destination=self.placed_room("Annex", 0, 0, _make_plane("Annex")))
        self.assertIn("Declared directions that disagree with the map: 0", self.check())

    def test_in_out_and_unplaced_destinations_are_not_reported(self):
        self.make_exit("in", destination=self.placed_room("Far", 5, 5))
        self.make_exit("north", destination=_make_room("Unplaced"))
        self.assertIn("Declared directions that disagree with the map: 0", self.check())

    def test_shared_direction_reported_on_every_synonym(self):
        self.make_exit("Road", ["n"], destination=_make_room("A"))
        self.make_exit("north", destination=_make_room("B"))
        result = self.check()
        self.assertIn("Triggers shared by two or more exits in one room: 2", result)
        self.assertIn(f'  {self.room1.key}: "n" — north, Road', result)
        self.assertIn(f'  {self.room1.key}: "north" — north, Road', result)

    def test_shared_in_is_reported(self):
        # D25: no exemption for IN or OUT.
        self.make_exit("The Bakery", ["in"], destination=_make_room("Bakery"))
        self.make_exit("The Tavern", ["in"], destination=_make_room("Tavern"))
        self.assertIn(f'  {self.room1.key}: "in" — The Bakery, The Tavern', self.check())

    def test_shared_alias_and_key_against_alias(self):
        self.make_exit("Rope", ["ladder"], destination=_make_room("A"))
        self.make_exit("Rickety Ladder", ["ladder"], destination=_make_room("B"))
        self.make_exit("gate", destination=_make_room("C"))
        self.make_exit("Old Gate", ["Gate"], destination=_make_room("D"))
        result = self.check()
        self.assertIn(f'  {self.room1.key}: "ladder" — Rickety Ladder, Rope', result)
        self.assertIn(f'  {self.room1.key}: "gate" — gate, Old Gate', result)

    def test_stock_exit_sharing_a_mixin_exits_trigger(self):
        self.make_exit("Salt Flats", ["n"], destination=_make_room("A"))
        self.make_exit("north", destination=_make_room("B"), typeclass=DefaultExit)
        self.assertIn(f'  {self.room1.key}: "north" — north, Salt Flats', self.check())

    def test_hidden_exit_counts_for_shared_triggers(self):
        hatch = self.make_exit("Hatch", ["n"], destination=_make_room("A"))
        hatch.locks.add("view:perm(Developer)")
        self.make_exit("Road", ["n"], destination=_make_room("B"))
        self.assertIn(f'  {self.room1.key}: "n" — Hatch, Road', self.check())

    def test_name_beginning_with_a_tag(self):
        self.make_exit("<N> Salt Flats", destination=_make_room("Flats"))
        self.make_exit("<S>Dunes", destination=_make_room("Dunes"))
        self.make_exit("<E>", destination=_make_room("Somewhere East"))
        result = self.check()
        self.assertIn("Exit names that begin with a tag: 3", result)
        self.assertIn(f"  {self.room1.key}: <N> Salt Flats", result)
        self.assertIn(f"  {self.room1.key}: <S>Dunes", result)
        self.assertIn(f"  {self.room1.key}: <E>", result)

    def test_bracketless_tag_format_does_not_flood_the_name_report(self):
        for key in ("Salt Flats", "East Road", "Inn", "n", "Nook"):
            self.make_exit(key, destination=_make_room(f"To {key}"))
        self.make_exit("N Salt Flats", destination=_make_room("Flats"))
        with self.settings(MAPS_EXIT_TAG_FORMAT="|y{tag}|n {name}"):
            result = self.check()
        self.assertIn("Exit names that begin with a tag: 1", result)
        self.assertIn(f"  {self.room1.key}: N Salt Flats", result)

    def test_unplaced_mixin_room_reported_for_triggers_and_names_not_layout(self):
        unplaced = _make_room("Unplaced Room")
        self.make_exit("north", location=unplaced, destination=self.room1)
        self.make_exit("Road", ["n"], location=unplaced, destination=self.room2)
        self.make_exit("<S> Lane", location=unplaced, destination=self.room2)
        result = self.check()
        self.assertIn('  Unplaced Room: "n" — north, Road', result)
        self.assertIn("  Unplaced Room: <S> Lane", result)
        self.assertIn("Declared directions that disagree with the map: 0", result)

    def test_unloadable_typeclass_path_is_skipped_quietly(self):
        self.make_exit("Gate", destination=_make_room("Yard"))
        broken = _make_room("Broken")
        type(broken).objects.filter(id=broken.id).update(
            db_typeclass_path="no_such_contrib.typeclasses.Gone"
        )
        from evennia_maps.commands import mixin_exit_typeclass_paths

        with self.assertNoLogs("evennia", level="ERROR"):
            paths = mixin_exit_typeclass_paths()
        self.assertIn("evennia_maps.test_exit_tags.MapsTestExit", paths)
        self.assertNotIn("no_such_contrib.typeclasses.Gone", paths)


class TestCmdMapCheckWithoutMixins(MapsCommandTestCase):
    """No MapsExitMixin exit anywhere: +map/check is unchanged (D21)."""

    def test_exit_sections_absent(self):
        create.create_object(
            self.exit_typeclass, key="n", location=self.room1, destination=self.room2
        )
        create.create_object(
            self.exit_typeclass, key="north", location=self.room1, destination=self.room2
        )
        placement.place_tile(self.room1, _make_plane(), 0, 0)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertIn("Unmapped neighbors", result)
        self.assertNotIn("Declared directions that disagree", result)
        self.assertNotIn("Triggers shared", result)
        self.assertNotIn("begin with a tag", result)


class TestNestingTags(MixinTestCase):
    """Actual traversal commands reflect changes to an immediate space relationship."""

    def test_current_and_future_floors_share_only_immediate_parent(self):
        from django.core.exceptions import ValidationError

        from evennia_maps.nesting import set_nesting

        town = _make_plane("Town ground", zstack="town")
        gate = self.placed_room("Town gate", 0, 0, plane=town)
        entrance = self.make_exit("City Gate", destination=gate)
        self.assertEqual(built_triggers(entrance), {"city gate"})
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(set_nesting(town, self.origin))
        self.assertEqual(built_triggers(entrance), {"city gate", "in"})
        self.assert_moves_with("in", entrance)
        upper = _make_plane("Town upper", zstack="town", elevation=1)
        roof = self.placed_room("Town roof", 0, 0, plane=upper)
        another = self.placed_room("Street", 2, 0)
        self.make_exit("Roof Ladder", location=gate, destination=roof)
        self.assertEqual(
            next(exit_obj for exit_obj in gate.exits if exit_obj.key == "Roof Ladder")
            .get_exit_tag()
            .label,
            "UP",
        )
        returned = self.make_exit("Gatehouse", location=roof, destination=another)
        self.assertEqual(built_triggers(returned), {"gatehouse", "out", "o"})
        home = _make_plane("Residence")
        bedroom = self.placed_room("Bedroom", 0, 0, plane=home)
        set_nesting(home, roof)
        shortcut = self.make_exit("Skybridge", location=bedroom, destination=self.origin)
        self.assertIsNone(shortcut.get_exit_tag())
        with self.assertRaisesMessage(ValidationError, "cycle"):
            set_nesting(self.plane, bedroom)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(set_nesting(upper))
            self.assertFalse(set_nesting(town))
        self.assertEqual(built_triggers(entrance), {"city gate"})
        self.assertEqual(built_triggers(returned), {"gatehouse"})

    def test_hidden_and_compass_doors_count_against_in_shortcut(self):
        from evennia_maps.nesting import set_nesting

        first = _make_plane("Interior A")
        second = _make_plane("Interior B")
        one = self.placed_room("Inside A", 0, 0, plane=first)
        two = self.placed_room("Inside B", 0, 0, plane=second)
        set_nesting(first, self.origin)
        set_nesting(second, self.origin)
        entrance = self.make_exit("Bakery", destination=one, aliases=["bake"])
        self.assertIn("in", built_triggers(entrance))
        with self.captureOnCommitCallbacks(execute=True):
            self.make_exit("Secret stairs", destination=two, aliases=["north"], locks="view:none()")
        self.assertEqual(built_triggers(entrance), {"bakery", "bake"})

    def test_generated_legacy_aliases_yield_to_structure_and_manual_declarations(self):
        from evennia_maps.nesting import GENERATED_DIRECTION_CATEGORY, set_nesting

        plane = _make_plane("Bakery")
        room = self.placed_room("Front Counter", 0, 0, plane=plane)
        door = self.make_exit("Bakery door", destination=room)
        door.aliases.add("in", category=GENERATED_DIRECTION_CATEGORY)
        self.assertEqual(built_triggers(door), {"bakery door"})
        set_nesting(plane, self.origin)
        self.assertEqual(door.get_exit_tag().source, direction.SOURCE_MAP)
        set_nesting(plane)
        door.aliases.add("in")
        self.assertEqual(door.get_exit_tag().source, direction.SOURCE_DECLARED)
        self.assertEqual(direction.exit_triggers(door, door.get_exit_tag()), ["in"])

    def test_legacy_boundary_alias_keeps_its_configured_non_layout_group(self):
        from evennia_maps.nesting import GENERATED_DIRECTION_CATEGORY, set_nesting

        annex = _make_plane("Annex")
        room = self.placed_room("Annex Hall", 0, 0, plane=annex)
        door = self.make_exit("Bakery door", destination=room)
        door.aliases.add("in", category=GENERATED_DIRECTION_CATEGORY)
        set_nesting(annex, self.origin)

        override = {"in": (0, 0, 0, "spin"), "twirl": (0, 0, 0, "spin")}
        with self.settings(MAPS_DIRECTION_OFFSETS=override):
            self.assertEqual(door.get_exit_tag().label, "TWIRL")
            self.assertIsNone(direction.resolve(door))
            self.assertEqual(built_triggers(door), {"bakery door", "in", "twirl"})
            self.assert_moves_with("in", door)
            self.assert_moves_with("twirl", door)

    def test_retired_parent_key_never_adopts_a_replacement(self):
        from evennia_maps.models import SpaceNesting
        from evennia_maps.nesting import plane_space, set_nesting

        parent = _make_plane("Town ground", zstack="town")
        other_floor = _make_plane("Town loft", zstack="town", elevation=1)
        town = self.placed_room("Market", 0, 0, plane=parent)
        loft = self.placed_room("Loft", 0, 0, plane=other_floor)
        child = _make_plane("Bakery")
        counter = self.placed_room("Front Counter", 0, 0, plane=child)
        entrance = self.make_exit("Bakery door", location=town, destination=counter)
        second = self.make_exit("Second door", location=loft, destination=counter)
        set_nesting(child, town)
        self.assertIn("in", built_triggers(entrance))
        self.assertIn("in", built_triggers(second))
        with self.captureOnCommitCallbacks(execute=True):
            other_floor.delete()
        self.assertFalse(SpaceNesting.objects.get(child=plane_space(child)).parent_retired)
        from django.contrib.admin import AdminSite

        from evennia_maps.admin import MapPlaneAdmin

        with self.captureOnCommitCallbacks(execute=True):
            parent.zstack = "relabeled"
            MapPlaneAdmin(MapPlane, AdminSite()).save_model(None, parent, None, True)
        self.assertEqual(built_triggers(entrance), {"bakery door"})
        self.assertTrue(SpaceNesting.objects.get(child=plane_space(child)).parent_retired)
        successor = _make_plane("Replacement", zstack="town")
        placement.move_tile(town, 0, 0, plane=successor)
        self.assertIsNone(entrance.get_exit_tag())
        with self.captureOnCommitCallbacks(execute=True):
            set_nesting(child, town)
        self.assertIn("in", built_triggers(entrance))
        with self.captureOnCommitCallbacks(execute=True):
            successor.delete()
        self.assertTrue(SpaceNesting.objects.get(child=plane_space(child)).parent_retired)
        self.assertEqual(built_triggers(entrance), {"bakery door"})


class TestCmdMapNesting(ExitCommandTestCase):
    """Use the real MUX command path for creation, lint, and an explicit clear."""

    def test_staff_controls_and_diagnostics_work_with_stock_exit(self):
        from evennia_maps.models import SpaceNesting
        from evennia_maps.nesting import plane_space

        child = _make_plane("Town Hall")
        hall = self.placed_room("Hall", 0, 0, plane=child)
        self.assertIn(
            "staff permissions",
            self.call(CmdMap(), f"/nest {child.name}=#{self.room1.pk}", caller=self.char2),
        )
        self.assertFalse(SpaceNesting.objects.exists())
        self.assertIn(
            "now nested",
            self.call(CmdMap(), f"/ne town hall=#{self.room1.pk}", caller=self.char1),
        )
        self.assertIn(
            "Nesting anchors missing a child exit: 1",
            self.call(CmdMap(), "/check", caller=self.char1),
        )
        exit_obj = self.make_exit("Wrong Way", ["out"], destination=hall, typeclass=DefaultExit)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertIn("Nesting anchors missing a child exit: 0", result)
        self.assertIn(f"{exit_obj.key} declares out, structure is in", result)
        placement.unplace_tile(self.room1)
        result = self.call(CmdMap(), "/check", caller=self.char1)
        self.assertIn("Invalid nesting anchors or retired parents: 1", result)
        self.assertIn("now top-level", self.call(CmdMap(), "/unnest Town Hall", caller=self.char1))
        self.assertIsNone(SpaceNesting.objects.get(child=plane_space(child)).parent)
