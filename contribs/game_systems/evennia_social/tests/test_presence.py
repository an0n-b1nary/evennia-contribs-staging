# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Presence: +unfindable (unlisted), stored values from the retired dark level,
and the surfaces that honour them.

EvenniaTest defaults: char1 is Developer (staff), char2 is not. Both start
in room1.
"""

import re
from types import SimpleNamespace
from unittest.mock import patch

from django.test import override_settings
from evennia.utils import create
from evennia.utils.ansi import strip_ansi

from evennia_social import presence
from evennia_social.commands import CmdHangouts, CmdUnfindable, CmdWhere, CmdWho
from evennia_social.tests.base import SocialCommandTestCase, SocialTestCase, SocialTestCharacter

_CONNECTED = "evennia_social.commands.discovery.get_connected_characters"
# The retired staff level. Stored values still read as unfindable.
_DARK = "dark"

# Rooms asked of the counting visibility policy below, in order.
_VISIBILITY_CALLS = []


def counted_visibility(room, viewer=None):
    """A LINKS_ROOM_VISIBILITY policy that records each room it is asked about."""
    _VISIBILITY_CALLS.append(room.pk)
    return room.attributes.get("test_visibility")


class TestPresenceRules(SocialTestCase):
    def test_default_is_findable(self):
        self.assertEqual(presence.visibility(self.char2), presence.FINDABLE)
        self.assertTrue(presence.is_findable(self.char2))
        self.assertTrue(presence.is_listed(self.char2))

    def test_unfindable_is_unlisted(self):
        presence.set_visibility(self.char2, presence.UNFINDABLE)
        self.assertFalse(presence.is_publicly_findable(self.char2))
        self.assertFalse(presence.is_publicly_listed(self.char2))
        self.assertTrue(presence.is_listed(self.char2, self.char1))  # staff viewer
        self.assertFalse(presence.is_listed(self.char2))  # no viewer to see through

    def test_findable_again_clears_the_attribute(self):
        presence.set_visibility(self.char2, presence.UNFINDABLE)
        presence.set_visibility(self.char2, presence.FINDABLE)
        self.assertFalse(self.char2.attributes.has(presence.ATTRIBUTE))

    def test_stored_dark_reads_as_unfindable_and_is_kept(self):
        for character in (self.char1, self.char2):  # staff and player
            with self.subTest(character=character.key):
                character.attributes.add(presence.ATTRIBUTE, _DARK)
                self.assertEqual(presence.visibility(character), presence.UNFINDABLE)
                self.assertFalse(presence.is_publicly_listed(character))
                self.assertEqual(presence.staff_marker(character), " (unfindable)")
                self.assertEqual(character.attributes.get(presence.ATTRIBUTE), _DARK)

    def test_dark_can_no_longer_be_set(self):
        for character in (self.char1, self.char2):
            with self.subTest(character=character.key):
                presence.set_visibility(character, presence.UNFINDABLE)
                with self.assertRaises(ValueError):
                    presence.set_visibility(character, _DARK)
                self.assertEqual(presence.visibility(character), presence.UNFINDABLE)

    def test_same_room_and_staff_see_through(self):
        presence.set_visibility(self.char1, presence.UNFINDABLE)
        self.assertTrue(presence.is_findable(self.char1, self.char2))  # same room
        self.assertTrue(presence.is_listed(self.char1, self.char2))
        self.char2.location = self.room2
        self.assertFalse(presence.is_findable(self.char1, self.char2))
        self.assertFalse(presence.is_listed(self.char1, self.char2))
        presence.set_visibility(self.char2, presence.UNFINDABLE)
        self.assertTrue(presence.is_findable(self.char2, self.char1))  # staff viewer

    def test_staff_marker(self):
        self.assertEqual(presence.staff_marker(self.char2), "")
        presence.set_visibility(self.char2, presence.UNFINDABLE)
        self.assertEqual(presence.staff_marker(self.char2), " (unfindable)")


class TestWebViewer(SocialTestCase):
    def test_a_connected_viewer_is_kept(self):
        with patch.object(self.char2.sessions, "count", return_value=1):
            self.assertIs(presence.web_viewer(self.char2), self.char2)

    def test_an_offline_viewer_is_the_public(self):
        self.assertIsNone(presence.web_viewer(self.char2))

    def test_no_viewer_is_the_public(self):
        self.assertIsNone(presence.web_viewer(None))


@override_settings(LINKS_ROOM_VISIBILITY="evennia_social.tests.test_presence.counted_visibility")
class TestFindableAmong(SocialTestCase):
    def setUp(self):
        super().setUp()
        _VISIBILITY_CALLS.clear()
        self.addCleanup(_VISIBILITY_CALLS.clear)
        self.char3 = create.create_object(
            SocialTestCharacter, key="Ashwren", location=self.room2, home=self.room2
        )
        self.char4 = create.create_object(
            SocialTestCharacter, key="Brisk", location=self.room2, home=self.room2
        )
        self.everyone = [self.char1, self.char2, self.char3, self.char4]

    def _one_by_one(self, viewer=None):
        return {c.pk for c in self.everyone if presence.is_findable(c, viewer)}

    def test_matches_is_findable_for_each_viewer(self):
        presence.set_visibility(self.char2, presence.UNFINDABLE)
        presence.set_visibility(self.char4, presence.UNFINDABLE)
        self.room1.db.test_visibility = False
        for viewer in (None, self.char1, self.char2, self.char3):
            with self.subTest(viewer=getattr(viewer, "key", None)):
                self.assertEqual(
                    presence.findable_among(self.everyone, viewer), self._one_by_one(viewer)
                )
        self.assertEqual(presence.findable_among(self.everyone), {self.char3.pk})

    def test_asks_the_room_policy_once_per_room(self):
        presence.findable_among(self.everyone)
        self.assertEqual(sorted(_VISIBILITY_CALLS), sorted([self.room1.pk, self.room2.pk]))

    def test_a_batch_policy_is_asked_once_for_every_room(self):
        def many(rooms, viewer=None):
            batches.append(sorted(room.pk for room in rooms))
            return {room.pk: counted_visibility(room, viewer) for room in rooms}

        batches = []
        self.room1.db.test_visibility = False
        with patch.object(counted_visibility, "many", many, create=True):
            self.assertEqual(presence.findable_among(self.everyone), {self.char3.pk, self.char4.pk})
        self.assertEqual(batches, [sorted([self.room1.pk, self.room2.pk])])

    def test_nothing_in_nothing_out(self):
        self.assertEqual(presence.findable_among([]), set())
        self.assertEqual(presence.findable_among([None]), set())


class TestDiscoveryHonoursPresence(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.char1.key = "HiddenStaff"
        self.char1.location = self.room2  # staff, elsewhere
        presence.set_visibility(self.char1, presence.UNFINDABLE)

    def test_where_leaves_out_an_unfindable_character_elsewhere(self):
        with patch(_CONNECTED, return_value=[self.char1, self.char2]):
            shown = CmdWhere._format(self.char2)
        self.assertNotIn(self.room2.key, shown)
        self.assertIn("1 character online", shown)

    def test_where_shows_them_to_someone_in_the_same_room(self):
        self.char2.location = self.room2
        with patch(_CONNECTED, return_value=[self.char1, self.char2]):
            shown = CmdWhere._format(self.char2)
        self.assertIn(self.char1.key, shown)

    def test_staff_see_unfindable_and_stored_dark_marked_unfindable(self):
        for stored in (presence.UNFINDABLE, _DARK):
            with self.subTest(stored=stored):
                self.char1.attributes.add(presence.ATTRIBUTE, stored)
                with patch(_CONNECTED, return_value=[self.char1, self.char2]):
                    shown = CmdWhere._format(self.char1)
                self.assertIn(f"{self.char1.key} (unfindable)", shown)
                self.assertNotIn("(dark)", shown)

    def test_stored_dark_is_left_out_like_unfindable(self):
        self.char1.attributes.add(presence.ATTRIBUTE, _DARK)
        self.room2.hangout_type = "bar"
        with patch(_CONNECTED, return_value=[self.char1, self.char2]):
            shown = CmdWhere._format(self.char2)
            counts = CmdWhere._format_count(self.char2)
            venues = CmdHangouts._format(self.char2)
        self.assertNotIn(self.char1.key, shown)
        self.assertNotIn(self.room2.key, counts)
        self.assertNotIn(self.room2.key, venues)

    def test_where_count_and_hangouts_leave_them_out(self):
        self.room2.hangout_type = "bar"
        with patch(_CONNECTED, return_value=[self.char1, self.char2]):
            counts = CmdWhere._format_count(self.char2)
            venues = CmdHangouts._format(self.char2)
        self.assertNotIn(self.room2.key, counts)
        self.assertNotIn(self.room2.key, venues)


class TestCmdUnfindable(SocialCommandTestCase):
    def test_status_on_off(self):
        self.call(CmdUnfindable(), "", "You are findable", caller=self.char2)
        self.call(CmdUnfindable(), "on", "You are unfindable", caller=self.char2)
        self.assertEqual(presence.visibility(self.char2), presence.UNFINDABLE)
        self.call(CmdUnfindable(), "off", "You are findable", caller=self.char2)
        self.assertEqual(presence.visibility(self.char2), presence.FINDABLE)

    def test_dark_is_no_longer_an_option(self):
        for caller in (self.char1, self.char2):  # staff and player
            with self.subTest(caller=caller.key):
                presence.set_visibility(caller, presence.UNFINDABLE)
                output = self.call(CmdUnfindable(), _DARK, caller=caller)
                self.assertEqual(output, "Usage: +unfindable [on|off]")
                self.assertEqual(caller.attributes.get(presence.ATTRIBUTE), presence.UNFINDABLE)

    def test_stored_dark_status_is_explained_as_unfindable(self):
        self.char1.attributes.add(presence.ATTRIBUTE, _DARK)
        self.call(
            CmdUnfindable(),
            "",
            "You are unfindable: left out of who, +where, venue counts and the map. "
            "Anyone in the same room still sees you, and staff see you marked (unfindable).",
            caller=self.char1,
            use_assertequal=True,
        )

    def test_bad_argument(self):
        self.call(CmdUnfindable(), "maybe", "Usage: +unfindable", caller=self.char2)


class TestCmdWho(SocialTestCase):
    """who for an unprivileged account, against stand-in sessions."""

    def _session(self, account, puppet):
        return SimpleNamespace(
            logged_in=True,
            account=account,
            get_account=lambda: account,
            get_puppet=lambda: puppet,
            conn_time=0,
            cmd_last_visible=0,
            protocol_flags={},
        )

    def _who(self, viewer_puppet):
        output = []
        cmd = CmdWho()
        cmd.caller = cmd.account = self.account2
        cmd.session = self._session(self.account2, viewer_puppet)
        cmd.cmdstring = "who"
        cmd.msg = lambda text=None, **kwargs: output.append(text)
        sessions = [self._session(self.account, self.char1), cmd.session]
        with patch("evennia.SESSION_HANDLER.get_sessions", return_value=sessions):
            cmd.func()
        # ANSI codes end in a letter, which would defeat the \b in the
        # account-name assertions below.
        return strip_ansi(str(output[0]))

    def test_stored_dark_staff_left_out_for_players(self):
        self.char1.attributes.add(presence.ATTRIBUTE, _DARK)
        self.char2.location = self.room2
        shown = self._who(self.char2)
        self.assertNotRegex(shown, rf"\b{re.escape(self.account.key)}\b")
        self.assertIn("One unique account logged in", shown)

    def test_unfindable_left_out_for_players(self):
        presence.set_visibility(self.char1, presence.UNFINDABLE)
        self.char2.location = self.room2
        self.assertNotRegex(self._who(self.char2), rf"\b{re.escape(self.account.key)}\b")

    def test_same_room_reveals_unfindable(self):
        presence.set_visibility(self.char1, presence.UNFINDABLE)
        shown = self._who(self.char2)  # both in room1
        self.assertRegex(shown, rf"\b{re.escape(self.account.key)}\b")

    def test_same_room_reveals_stored_dark_staff(self):
        self.char1.attributes.add(presence.ATTRIBUTE, _DARK)
        shown = self._who(self.char2)  # both in room1
        self.assertRegex(shown, rf"\b{re.escape(self.account.key)}\b")
