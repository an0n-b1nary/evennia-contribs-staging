# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""File-backed races between coordinate-space graph edits."""

from django.core.exceptions import ValidationError
from django.test import TransactionTestCase
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_links.test_transactions import committed_race, requires_file_backed_db
from evennia_maps.models import SpaceNesting
from evennia_maps.nesting import set_nesting
from evennia_maps.placement import place_tile
from evennia_maps.tests import _make_plane, _make_room


@requires_file_backed_db
class TestNestingRace(EvenniaTestMixin, TransactionTestCase):
    """Confirm separate proposed edges still share the same graph writer."""

    def test_disjoint_child_writes_cannot_complete_a_cycle(self):
        a, b, c = (_make_plane(label) for label in ("A", "B", "C"))
        room_a, room_b, room_c = (_make_room(label) for label in ("A", "B", "C"))
        for plane, room in ((a, room_a), (b, room_b), (c, room_c)):
            place_tile(room, plane, 0, 0)
        self.assertFalse(SpaceNesting.objects.exists())

        def winning_writer():
            set_nesting(a, room_b)
            set_nesting(b, room_c)

        with self.assertRaisesMessage(ValidationError, "cycle"):
            committed_race(winning_writer, lambda: set_nesting(c, room_a))
        self.assertEqual(SpaceNesting.objects.count(), 2)
