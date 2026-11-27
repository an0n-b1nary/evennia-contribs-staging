# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for exit tags: the direction-group vocabulary, tag order, MapsExitMixin
triggers and their refresh, the tagged exit list and the exit reports.

Run:
    evennia test evennia_maps.test_exit_tags --settings settings.py
"""

from evennia.utils import create

from evennia_maps import direction
from evennia_maps.tests import MapsTestCase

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
