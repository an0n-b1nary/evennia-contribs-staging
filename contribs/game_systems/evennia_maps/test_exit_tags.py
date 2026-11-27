# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for exit tags: the direction-group vocabulary, tag order, MapsExitMixin
triggers and their refresh, the tagged exit list and the exit reports.

Run:
    evennia test evennia_maps.test_exit_tags --settings settings.py
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from evennia.utils import create

from evennia_maps import direction, layout, placement
from evennia_maps.models import RoomTile
from evennia_maps.tests import MapsTestCase, _make_plane, _make_room

CANONICAL_LABELS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW", "UP", "DOWN", "IN", "OUT"]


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
        far = self.placed_room("Far", 1, 1)
        self.make_exit("Track", destination=far)
        placement.apply_plan(layout.plan(self.origin))
        tile = RoomTile.objects.get(room=far)
        self.assertEqual((tile.x, tile.y), (1, 1))
