# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reference game seam: presence (evennia_social 0.4) across commands and the home page,
and +watch (evennia_social 0.12.2) through the reference Character."""

from datetime import timedelta
from unittest.mock import patch

import evennia
from django.apps import apps
from django.test import override_settings
from django.urls import include, path
from django.utils import timezone
from evennia.server.serversession import ServerSession
from evennia.utils.ansi import strip_ansi
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from typeclasses.accounts import Account
from typeclasses.characters import Character
from typeclasses.rooms import Room

urlpatterns = [path("", include("web.urls"))]


class TestPresenceCommandsMounted(EvenniaTest):
    def test_unfindable_in_character_and_who_replaced_for_accounts(self):
        from commands.default_cmdsets import AccountCmdSet, CharacterCmdSet
        from commands.guests import GuestAccountCmdSet, GuestCharacterCmdSet

        from evennia_social.commands import CmdWho

        self.assertIn("+unfindable", {cmd.key for cmd in CharacterCmdSet().commands})
        self.assertIn("+watch", {cmd.key for cmd in CharacterCmdSet().commands})
        for guest_cmdset in (GuestAccountCmdSet(), GuestCharacterCmdSet()):
            self.assertNotIn("+watch", {cmd.key for cmd in guest_cmdset.commands})
        who = [cmd for cmd in AccountCmdSet().commands if cmd.key == "who"]
        self.assertEqual(len(who), 1)
        self.assertIsInstance(who[0], CmdWho)


@override_settings(ROOT_URLCONF=__name__)
class TestRecentlyConnected(EvenniaTest):
    """The home page lists characters played lately, never accounts (#91)."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        now = timezone.now()
        # char1 is a Developer's; char2 an ordinary player's, seen more recently.
        self.char1.attributes.add("sandbox_last_seen", now - timedelta(hours=2))
        self.char2.attributes.add("sandbox_last_seen", now - timedelta(hours=1))

    def listed(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["accounts_connected_recent"])
        names = [entry["character"].key for entry in response.context["recently_connected"]]
        return names, response.content.decode()

    def test_every_character_played_lately_newest_first(self):
        alt = create_object(Character, key="Quiet Alt", location=self.room1)
        self.account2.characters.add(alt)
        alt.attributes.add("sandbox_last_seen", timezone.now())
        names, html = self.listed()
        self.assertEqual(names, ["Quiet Alt", self.char2.key, self.char1.key])
        self.assertIn(f">{self.char2.key}</a>", html)
        self.assertNotRegex(html, rf"\b{self.account.username}\b")
        self.assertNotIn(self.account2.username, html)

    def test_unlisted_characters_are_left_out(self):
        from evennia_social import presence

        # Distinct keys, so the page check can't match "Char" in other text.
        self.char1.key = "Quiet Staffer"
        self.char2.key = "Quiet Player"
        presence.set_visibility(self.char2, presence.UNFINDABLE)
        self.char1.attributes.add(presence.ATTRIBUTE, "dark")  # retired level, still stored
        names, html = self.listed()
        self.assertEqual(names, [])
        self.assertNotIn(self.char1.key, html)
        self.assertNotIn(self.char2.key, html)

    def test_characters_not_seen_lately_are_left_out(self):
        self.char1.attributes.add("sandbox_last_seen", timezone.now() - timedelta(days=8))
        self.char2.attributes.remove("sandbox_last_seen")
        self.assertEqual(self.listed()[0], [])

    def test_characters_the_visitor_may_not_view_are_left_out(self):
        self.char2.locks.add("view:false()")
        self.assertEqual(self.listed()[0], [self.char1.key])

    def test_guests_are_left_out_with_or_without_social(self):
        visitor = create_object(Character, key="Wanderer", location=self.room1)
        visitor.tags.add("character", category="guest")
        visitor.attributes.add("sandbox_last_seen", timezone.now())
        expected = [self.char2.key, self.char1.key]
        self.assertEqual(self.listed()[0], expected)
        installed = apps.is_installed
        with patch(
            "web.website.views.index.apps.is_installed",
            side_effect=lambda label: label != "evennia_social" and installed(label),
        ):
            self.assertEqual(self.listed()[0], expected)


class TestWatchThroughReferenceCharacter(EvenniaCommandTest):
    """+watch alerts through the full reference Character MRO and its hooks.

    Six cooperative mixins and the host's own at_post_unpuppet sit between
    Evennia and Social's watch hooks; the contrib suite composes only Social
    and Posing. Sandbox settings are MULTISESSION_MODE 3 without auto puppet.
    """

    account_typeclass = Account
    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.account.permissions.clear()
        self.char1.permissions.clear()
        for character, account in ((self.char1, self.account), (self.char2, self.account2)):
            character.locks.add(f"puppet:pid({account.pk})")
            account.characters.add(character)
        self.sessions = []
        self.account.puppet_object(self.session, self.char1)

    def tearDown(self):
        for session in self.sessions:
            if session.puppet:
                session.account.unpuppet_object(session)
            evennia.SESSION_HANDLER.pop(session.sessid, None)
        if self.session.puppet:
            self.account.unpuppet_object(self.session)
        super().tearDown()

    def login(self, account):
        session = ServerSession()
        session.init_session("telnet", ("localhost", "watch"), evennia.SESSION_HANDLER)
        session.sessid = 200 + len(self.sessions)
        evennia.SESSION_HANDLER[session.sessid] = session
        self.sessions.append(session)
        evennia.SESSION_HANDLER.login(session, account, testmode=True)
        return session

    def connect(self):
        session = self.login(self.account2)
        self.account2.puppet_object(session, self.char2)
        self.assertIs(session.puppet, self.char2)
        return session

    def drop(self, session):
        session.at_disconnect()
        evennia.SESSION_HANDLER.pop(session.sessid, None)

    def alerts(self):
        found = []
        for call in evennia.SESSION_HANDLER.data_out.call_args_list:
            if not call.args or call.args[0] is not self.session:
                continue
            text = call.kwargs.get("text")
            text = strip_ansi(str(text[0] if isinstance(text, tuple) else text))
            if "[Watch]" in text:
                found.append(text)
        return found

    def test_one_alert_each_way_and_none_at_shutdown(self):
        from commands.default_cmdsets import CharacterCmdSet

        command = CharacterCmdSet().get("+watch")
        self.assertIsNotNone(command)
        self.call(command, "Char2", "You're now watching Char2.")
        evennia.SESSION_HANDLER.data_out.reset_mock()
        first, second = self.connect(), self.connect()
        self.assertEqual(self.char2.sessions.count(), 2)
        self.drop(second)
        self.drop(first)
        self.assertEqual(
            self.alerts(), ["[Watch] Char2 has connected.", "[Watch] Char2 has disconnected."]
        )
        # Shutdown, as Evennia's server service runs it: accounts are marked
        # disconnected, then their puppets are unpuppeted.
        self.connect()
        evennia.SESSION_HANDLER.data_out.reset_mock()
        for account in (self.account, self.account2):
            account.is_connected = False
        self.char2.at_server_shutdown()
        self.char1.at_server_shutdown()
        self.account2.unpuppet_all()
        self.assertEqual(self.alerts(), [])
        self.assertFalse(self.char2.attributes.has("watch_connection"))
        self.account.is_connected = True
