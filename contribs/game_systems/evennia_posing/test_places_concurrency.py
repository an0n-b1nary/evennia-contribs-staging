# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""File-backed Places writer races; run serially in a disposable database."""

from django.test import TransactionTestCase
from evennia.objects.models import ObjectDB
from evennia.objects.objects import DefaultCharacter, DefaultRoom
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_links.test_transactions import committed_race, requires_file_backed_db
from evennia_posing import PosingCharacterMixin, PosingRoomMixin
from evennia_posing.models import PlaceSeat
from evennia_posing.places import PlaceError, create_place, join_place, remove_place


class RaceCharacter(PosingCharacterMixin, DefaultCharacter):
    pass


class RaceRoom(PosingRoomMixin, DefaultRoom):
    pass


@requires_file_backed_db
class PlaceCapacityRace(EvenniaTestMixin, TransactionTestCase):
    character_typeclass = RaceCharacter
    room_typeclass = RaceRoom

    def setUp(self):
        super().setUp()
        self.char1.permissions.add("Builder")
        self.place = create_place(self.char1, self.room1, "Single Seat", capacity=1)

    def test_capacity_one_serializes_concurrent_joiners(self):
        with self.assertRaisesMessage(PlaceError, "is full"):
            committed_race(
                lambda: join_place(self.char1, self.room1, self.place.name),
                lambda: join_place(self.char2, self.room1, self.place.name),
            )
        self.assertEqual(PlaceSeat.objects.filter(place=self.place).count(), 1)

    def test_failed_full_join_keeps_the_existing_seat(self):
        join_place(self.char1, self.room1, self.place.name)
        second = create_place(self.char1, self.room1, "Other Table")
        join_place(self.char2, self.room1, second.name)
        with self.assertRaisesMessage(PlaceError, "is full"):
            join_place(self.char2, self.room1, self.place.name)
        self.assertEqual(PlaceSeat.objects.get(character=self.char2).place_id, second.pk)

    def move(self, character, room):
        """Change location the way Evennia persists it, on this thread's copy."""
        fresh = type(character).objects.get(pk=character.pk)
        fresh.location = room

    def assert_no_seat_outside_its_room(self):
        for seat in PlaceSeat.objects.select_related("place"):
            location = (
                ObjectDB.objects.filter(pk=seat.character_id)
                .values_list("db_location_id", flat=True)
                .get()
            )
            self.assertEqual(seat.place.room_id, location)

    def test_join_after_a_competing_move_is_refused(self):
        with self.assertRaisesMessage(PlaceError, "You must be in the room to join"):
            committed_race(
                lambda: self.move(self.char1, self.room2),
                lambda: join_place(self.char1, self.room1, self.place.name),
            )
        self.assertFalse(PlaceSeat.objects.exists())

    def test_move_after_a_competing_join_clears_the_new_seat(self):
        committed_race(
            lambda: join_place(self.char1, self.room1, self.place.name),
            lambda: self.move(self.char1, self.room2),
        )
        self.assertFalse(PlaceSeat.objects.exists())
        self.assert_no_seat_outside_its_room()

    def test_removing_a_place_and_joining_it_leave_no_orphan(self):
        with self.assertRaisesMessage(PlaceError, "There is no place named"):
            committed_race(
                lambda: remove_place(self.char1, self.room1, self.place.name),
                lambda: join_place(self.char2, self.room1, self.place.name),
            )
        self.assertFalse(PlaceSeat.objects.exists())
