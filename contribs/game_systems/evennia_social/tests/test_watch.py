# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
+watch: lists, live connect/disconnect alerts, visibility and hiding.

Sessions are real ServerSessions logged in through
``SESSION_HANDLER.login(..., testmode=True)`` and puppeted through
``puppet_object``, so every alert comes from Evennia's own hook order. The
contrib suite runs Evennia's stock settings (MULTISESSION_MODE 0, auto
puppet on); the module globals that read them are patched to the sandbox's
MODE 3 with auto puppet off (and objects' session cap to match), so one
account can play several characters and share one across sessions.
"""

from unittest.mock import patch

import evennia
from evennia.accounts.models import AccountDB
from evennia.objects.models import ObjectDB
from evennia.objects.objects import DefaultCharacter
from evennia.server.serversession import ServerSession
from evennia.utils import create
from evennia.utils.ansi import strip_ansi

from evennia_social import presence, watch
from evennia_social.commands import CmdWatch, CmdWhere, CmdWho
from evennia_social.ignore import FULL, HIDDEN, POSTS, set_entry
from evennia_social.tests.base import SocialCommandTestCase, SocialTestCharacter

_EMPTY = "You aren't watching anyone. +watch <character> adds one."


class BypassCharacter(SocialTestCharacter):
    """A host whose at_post_puppet skips the chain, as evennia_npcs' NPCs do."""

    def at_post_puppet(self, **kwargs):
        return DefaultCharacter.at_post_puppet(self, **kwargs)


class WatchTestCase(SocialCommandTestCase):
    """V (char1, account) watches; W (char2, account2) is watched."""

    def setUp(self):
        super().setUp()
        for target, value in (
            ("evennia.accounts.accounts._MULTISESSION_MODE", 3),
            ("evennia.server.sessionhandler._MULTISESSION_MODE", 3),
            ("evennia.objects.objects._MULTISESSION_MODE", 3),
            ("evennia.objects.objects._SESSID_MAX", 16),
            ("evennia.accounts.accounts._AUTO_PUPPET_ON_LOGIN", False),
            ("evennia.accounts.accounts._MAX_NR_SIMULTANEOUS_PUPPETS", None),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        if self.session.puppet:
            # Stock settings auto-puppeted char1 at login: end it for real.
            self.account.unpuppet_object(self.session)
        self.account.permissions.clear()
        self.char1.permissions.clear()
        self.V, self.W = self.char1, self.char2
        self.alt = create.create_object(SocialTestCharacter, key="Alt", location=self.room1)
        self.wren = create.create_object(SocialTestCharacter, key="Wren", location=self.room1)
        self.staff = create.create_account(
            "WatchStaff", email="staff@test.com", password="testpassword", permissions=["Builder"]
        )
        self.S = create.create_object(SocialTestCharacter, key="Steward", location=self.room1)
        for character, account in (
            (self.V, self.account),
            (self.alt, self.account),
            (self.W, self.account2),
            (self.wren, self.account2),
            (self.S, self.staff),
        ):
            self.own(character, account)
        self.extra_sessions = []
        self._next_sessid = 100

    def tearDown(self):
        for session in self.extra_sessions:
            if session.puppet:
                session.account.unpuppet_object(session)
            evennia.SESSION_HANDLER.pop(session.sessid, None)
        if self.session.puppet:
            self.account.unpuppet_object(self.session)
        super().tearDown()

    # -- helpers --------------------------------------------------------------

    def own(self, character, account):
        character.locks.add(f"puppet:pid({account.pk})")
        account.characters.add(character)

    def login(self, account):
        session = ServerSession()
        session.init_session("telnet", ("localhost", "watch"), evennia.SESSION_HANDLER)
        session.sessid = self._next_sessid
        self._next_sessid += 1
        evennia.SESSION_HANDLER[session.sessid] = session
        self.extra_sessions.append(session)
        evennia.SESSION_HANDLER.login(session, account, testmode=True)
        return session

    def connect(self, account, character, session=None):
        session = session or self.login(account)
        account.puppet_object(session, character)
        self.assertIs(session.puppet, character)
        return session

    def play_v(self):
        """V on the fixture's session 1."""
        self.account.puppet_object(self.session, self.V)
        return self.session

    def play_staff(self):
        return self.connect(self.staff, self.S)

    def drop(self, session):
        """The real quit path: unpuppet, then the account's disconnect."""
        session.at_disconnect()
        evennia.SESSION_HANDLER.pop(session.sessid, None)

    def reset(self):
        evennia.SESSION_HANDLER.data_out.reset_mock()

    def alerts(self, *sessions):
        """Watch lines sent to these sessions (or to any session), in order."""
        found = []
        for call in evennia.SESSION_HANDLER.data_out.call_args_list:
            if sessions and not any(call.args and call.args[0] is s for s in sessions):
                continue
            text = call.kwargs.get("text")
            if isinstance(text, tuple):
                text = text[0]
            text = strip_ansi(str(text)) if text is not None else ""
            if "[Watch]" in text:
                found.append(text)
        return found

    def watch(self, caller, args=""):
        return self.call(CmdWatch(), args, caller=caller)

    def listing(self, caller):
        return self.watch(caller).splitlines()

    def watch_attributes(self, obj):
        return {
            key
            for key in (watch.LIST, watch.HIDE, watch.NEXT, watch.CONNECTION)
            if obj.attributes.has(key)
        }


class TestWatchCommand(WatchTestCase):
    def test_add_list_remove_round_trip(self):
        self.assertEqual(self.watch(self.V, "Char2"), "You're now watching Char2.")
        self.assertEqual(self.listing(self.V), ["Watching (0 online)", "  Char2 (offline)"])
        self.assertEqual(self.watch(self.V, "/remove char2"), "You stop watching Char2.")
        self.assertEqual(self.watch(self.V), _EMPTY)
        self.assertEqual(self.watch(self.V, "/remove Char2"), "Char2 isn't on your watch list.")
        self.assertEqual(self.watch(self.V, "/remove"), "Usage: +watch/remove <character>")

    def test_lists_are_per_character_and_persist(self):
        self.watch(self.V, "Char2")
        self.assertEqual(self.watch(self.alt), _EMPTY)  # same account, another character
        self.assertFalse(self.account.attributes.has(watch.LIST))
        self.assertTrue(
            ObjectDB.objects.filter(pk=self.V.pk, db_attributes__db_key=watch.LIST).exists()
        )
        self.V.attributes.reset_cache()
        fresh = ObjectDB.objects.get(pk=self.V.pk)
        self.assertEqual(
            [(pk, name) for pk, _, name in watch.entries(fresh)], [(self.W.pk, "Char2")]
        )

    def test_repeat_add_self_and_unknown(self):
        self.watch(self.V, "Char2")
        self.assertEqual(self.watch(self.V, "Char2"), "You're already watching Char2.")
        self.assertEqual(len(watch.entries(self.V)), 1)
        self.assertEqual(self.watch(self.alt, "Alt"), "You can't watch yourself.")
        self.assertEqual(self.watch(self.alt, "Nobody"), "Could not find 'Nobody'.")
        self.assertFalse(self.alt.attributes.has(watch.LIST))

    def test_guests_cannot_watch_or_be_watched(self):
        guest = create.create_object(SocialTestCharacter, key="Visitor", location=self.room1)
        guest.tags.add("character", category="guest")
        for args in ("", "Char2", "/remove Char2", "/hide", "/hide on", "/hide next"):
            with self.subTest(args=args):
                self.assertEqual(self.watch(guest, args), "Guests can't use +watch.")
        self.assertEqual(self.watch_attributes(guest), set())
        self.assertEqual(self.watch(self.V, "Visitor"), "Guest characters can't be watched.")
        self.assertEqual(self.watch(self.V), _EMPTY)

    def test_remove_deleted_and_renamed(self):
        ghost = create.create_object(SocialTestCharacter, key="Ghost", location=self.room1)
        self.watch(self.V, "Ghost")
        self.watch(self.V, "Char2")
        ghost.delete()
        self.assertIn("  Ghost (offline)", self.listing(self.V))
        self.assertEqual(self.watch(self.V, "/remove ghost"), "You stop watching Ghost.")
        self.W.key = "Renamed"
        self.assertEqual(self.listing(self.V), ["Watching (0 online)", "  Renamed (offline)"])
        # The current name, while the stored name is still "Char2".
        self.assertEqual(self.watch(self.V, "/remove renamed"), "You stop watching Renamed.")
        self.W.key = "Char2"
        self.watch(self.V, "Char2")
        self.W.key = "Renamed"
        # The stored name.
        self.assertEqual(self.watch(self.V, "/remove Char2"), "You stop watching Renamed.")
        self.assertEqual(self.watch(self.V), _EMPTY)

    def test_online_first_then_alphabetical(self):
        zed = create.create_object(SocialTestCharacter, key="Zed", location=self.room1)
        alder = create.create_object(SocialTestCharacter, key="Alder", location=self.room1)
        self.own(zed, self.account2)
        for name in ("Char2", "Zed", "Alder"):
            self.watch(self.V, name)
        self.connect(self.account2, zed)
        self.assertEqual(
            self.listing(self.V),
            ["Watching (1 online)", "  Zed (online)", "  Alder (offline)", "  Char2 (offline)"],
        )
        self.assertTrue(alder.pk)

    def test_one_switch_rule_refuses_before_changes(self):
        self.watch(self.V, "Char2")
        before = (watch.entries(self.V), self.watch_attributes(self.V))
        for args, reply in (
            ("/remove/hide Char2", "Use one switch at a time."),
            ("/hide/next", "Use one switch at a time."),
            ("/bogus Char2", "Unknown or ambiguous switch."),
            ("/hide maybe", "Usage: +watch/hide on, off or next"),
        ):
            with self.subTest(args=args):
                self.assertTrue(self.watch(self.V, args).startswith(reply))
                self.assertEqual((watch.entries(self.V), self.watch_attributes(self.V)), before)
        self.assertEqual(self.watch(self.V, "/rem Char2"), "You stop watching Char2.")
        self.assertTrue(self.watch(self.V, "/h on").startswith("Watch hiding is on"))
        self.assertTrue(watch.standing_hidden(self.V))

    def test_hide_status_display(self):
        self.assertEqual(self.watch(self.W, "/hide"), "Watch hiding is off.")
        self.watch(self.W, "/hide on")
        self.assertEqual(self.watch(self.W, "/hide on"), "Watch hiding is already on.")
        self.assertEqual(
            self.watch(self.W, "/hide"), "Watch hiding is on: watchers see you as offline."
        )
        self.watch(self.W, "/hide next")
        self.connect(self.account2, self.W)  # consumes the armed next
        self.watch(self.W, "/hide next")
        self.assertEqual(
            self.watch(self.W, "/hide").splitlines(),
            [
                "Watch hiding is on: watchers see you as offline.",
                "This connection is hidden from watchers.",
                "Your next connection will be hidden from watchers.",
            ],
        )

    def test_hide_settings_are_per_character(self):
        self.play_v()
        self.watch(self.V, "Char2")
        self.watch(self.V, "Wren")
        session = self.connect(self.account2, self.W)
        self.watch(self.W, "/hide on")
        self.watch(self.W, "/hide next")
        self.drop(session)
        self.reset()
        self.connect(self.account2, self.wren)
        self.assertEqual(self.alerts(self.session), ["[Watch] Wren has connected."])
        self.assertIn("  Wren (online)", self.listing(self.V))
        self.assertEqual(self.watch_attributes(self.wren), {watch.CONNECTION})
        self.assertFalse(
            any(self.account2.attributes.has(key) for key in (watch.LIST, watch.HIDE, watch.NEXT))
        )


class TestWatchAlerts(WatchTestCase):
    def test_one_alert_per_transition_with_multiple_sessions(self):
        v1 = self.play_v()
        v2 = self.connect(self.account, self.V)
        self.watch(self.V, "Char2")
        self.reset()
        a = self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(v1), ["[Watch] Char2 has connected."])
        self.assertEqual(self.alerts(v2), ["[Watch] Char2 has connected."])
        self.reset()
        b = self.connect(self.account2, self.W)
        self.assertEqual(self.W.sessions.count(), 2)
        self.drop(b)
        self.assertEqual(self.alerts(), [])
        self.drop(a)
        self.assertEqual(self.alerts(v1), ["[Watch] Char2 has disconnected."])
        self.assertEqual(self.alerts(v2), ["[Watch] Char2 has disconnected."])

    def test_account_only_login_is_not_a_connection(self):
        self.play_v()
        self.watch(self.V, "Char2")
        self.reset()
        session = self.login(self.account2)
        self.assertEqual(self.alerts(), [])
        self.assertIn("  Char2 (offline)", self.listing(self.V))
        self.connect(self.account2, self.W, session=session)
        self.assertEqual(self.alerts(self.session), ["[Watch] Char2 has connected."])

    def test_offline_watcher_gets_nothing_and_no_backlog(self):
        watch.add(self.V, self.W)  # V's account is logged in, V isn't played
        self.reset()
        self.drop(self.connect(self.account2, self.W))
        self.assertEqual(self.alerts(), [])
        self.play_v()
        self.assertEqual(self.alerts(), [])

    def test_switching_puppets_on_one_session(self):
        self.play_v()
        self.watch(self.V, "Char2")
        self.watch(self.V, "Wren")
        session = self.connect(self.account2, self.W)
        self.reset()
        self.account2.puppet_object(session, self.wren)
        self.assertEqual(
            self.alerts(self.session),
            ["[Watch] Char2 has disconnected.", "[Watch] Wren has connected."],
        )

    def test_watching_an_alt_on_the_same_account(self):
        self.play_v()
        self.watch(self.V, "Alt")
        self.reset()
        self.connect(self.account, self.alt)
        self.assertEqual(self.alerts(self.session), ["[Watch] Alt has connected."])

    def test_alerts_are_watch_type_without_sender(self):
        self.play_v()
        self.watch(self.V, "Char2")
        with patch.object(self.V, "msg", wraps=self.V.msg) as spy:
            self.connect(self.account2, self.W)
        calls = [c for c in spy.call_args_list if "[Watch]" in str(c.kwargs.get("text"))]
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0].kwargs["text"], ("|w[Watch]|n Char2 has connected.", {"type": "watch"})
        )
        self.assertIsNone(calls[0].kwargs.get("from_obj"))
        self.assertEqual(calls[0].args, ())

    def test_one_failing_watcher_does_not_block_others_or_leave_state(self):
        self.play_v()
        staff = self.play_staff()
        self.watch(self.V, "Char2")
        self.watch(self.S, "Char2")
        self.assertLess(self.V.pk, self.S.pk)  # V is asked first
        self.reset()
        deliver = self.V.msg

        def failing(*args, **kwargs):
            if "[Watch]" in str(kwargs.get("text")):
                raise RuntimeError("boom")
            return deliver(*args, **kwargs)

        with (
            patch.object(self.V, "msg", side_effect=failing),
            self.assertLogs("evennia", level="ERROR"),
        ):
            session = self.connect(self.account2, self.W)
            self.assertEqual(self.alerts(staff), ["[Watch] Char2 has connected."])
            self.assertEqual(self.W.attributes.get(watch.CONNECTION), watch.CONNECTED)
            self.drop(session)
        self.assertEqual(
            self.alerts(staff), ["[Watch] Char2 has connected.", "[Watch] Char2 has disconnected."]
        )
        self.assertFalse(self.W.attributes.has(watch.CONNECTION))

    def test_a_malformed_list_on_one_watcher_doesnt_block_others(self):
        self.play_v()
        staff = self.play_staff()
        self.V.attributes.add(watch.LIST, 5)
        self.watch(self.S, "Char2")
        self.reset()
        self.connect(self.account2, self.W)  # V's list isn't a mapping: skipped
        self.assertEqual(self.alerts(staff), ["[Watch] Char2 has connected."])


class TestWatchVisibility(WatchTestCase):
    def test_shows_refuses_guests_on_either_side(self):
        guests = create.create_account(
            "WatchGuest", email="guest@test.com", password="testpassword"
        )
        guest = create.create_object(SocialTestCharacter, key="Visitor", location=self.room1)
        guest.tags.add("character", category="guest")
        self.own(guest, guests)
        # The API bypasses the command's guard, so only shows() can refuse.
        watch.add(self.V, guest)
        watch.add(guest, self.W)
        self.assertIs(watch.shows(guest, self.V), False)
        self.assertIs(watch.shows(self.W, guest), False)
        self.assertIs(watch.shows(self.W, self.V), True)
        v = self.play_v()
        self.reset()
        visitor = self.connect(guests, guest)  # watched guest
        self.assertEqual(self.alerts(v), [])
        self.reset()
        self.connect(self.account2, self.W)  # guest watcher
        self.assertEqual(self.alerts(visitor), [])

    def test_shows_matches_who_for_unfindable(self):
        v = self.play_v()
        staff = self.play_staff()
        self.V.location = self.room2
        self.S.location = self.room2
        self.watch(self.V, "Char2")
        self.watch(self.S, "Char2")
        presence.set_visibility(self.W, presence.UNFINDABLE)
        self.reset()
        session = self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(v), [])
        self.assertEqual(self.alerts(staff), ["[Watch] Char2 has connected."])
        self.assertIn("  Char2 (offline)", self.listing(self.V))
        self.assertIn("  Char2 (online)", self.listing(self.S))
        self.V.location = self.room1  # W's room
        self.assertIn("  Char2 (online)", self.listing(self.V))
        for viewer, expected in ((self.V, True), (self.S, True), (self.alt, False)):
            if viewer is self.alt:
                self.alt.location = self.room2
            with self.subTest(viewer=viewer.key):
                self.assertEqual(watch.shows(self.W, viewer), expected)
                self.assertEqual(watch.shows(self.W, viewer), presence.is_listed(self.W, viewer))
        self.drop(session)
        self.reset()
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(v), ["[Watch] Char2 has connected."])

    def test_disconnect_alert_is_judged_before_the_character_is_stowed(self):
        self.play_v()
        self.watch(self.V, "Char2")
        presence.set_visibility(self.W, presence.UNFINDABLE)
        session = self.connect(self.account2, self.W)  # both in room1
        self.reset()
        self.drop(session)
        self.assertIsNone(self.W.location)  # stock at_post_unpuppet stowed it
        self.assertEqual(self.alerts(self.session), ["[Watch] Char2 has disconnected."])

    def test_ignore_suppresses_status_and_alerts_in_both_directions_at_every_level(self):
        v = self.play_v()
        self.watch(self.V, "Char2")
        cases = (
            ("none", None),
            ("watcher hides", lambda: set_entry(self.V, self.W, HIDDEN)),
            ("watcher excepts", lambda: set_entry(self.V, self.W, POSTS)),
            ("watcher full via alt", lambda: set_entry(self.V, self.wren, FULL)),
            # W is offline here, so its account sets the entries.
            ("watched hides", lambda: set_entry(self.account2, self.V, HIDDEN)),
            ("watched excepts", lambda: set_entry(self.account2, self.V, POSTS)),
            ("watched full via alt", lambda: set_entry(self.account2, self.alt, FULL)),
        )
        for label, setup in cases:
            with self.subTest(label):
                for account in (self.account, self.account2):
                    account.db.ignore_entries = {}
                if setup:
                    setup()
                shown = setup is None
                self.reset()
                session = self.connect(self.account2, self.W)
                expected = ["[Watch] Char2 has connected."] if shown else []
                self.assertEqual(self.alerts(v), expected)
                status = "online" if shown else "offline"
                self.assertIn(f"  Char2 ({status})", self.listing(self.V))
                self.reset()
                self.drop(session)
                expected = ["[Watch] Char2 has disconnected."] if shown else []
                self.assertEqual(self.alerts(v), expected)

    def test_ignore_doesnt_hide_from_staff(self):
        staff = self.play_staff()
        self.watch(self.S, "Char2")
        set_entry(self.account2, self.S, HIDDEN)
        self.reset()
        self.drop(self.connect(self.account2, self.W))
        self.assertEqual(
            self.alerts(staff),
            ["[Watch] Char2 has connected.", "[Watch] Char2 has disconnected."],
        )

    def test_standing_hide_hides_from_every_watcher_and_leaves_who_alone(self):
        v = self.play_v()
        staff = self.play_staff()
        self.watch(self.V, "Char2")
        self.watch(self.S, "Char2")
        self.watch(self.W, "/hide on")
        self.reset()
        session = self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(), [])
        self.assertIn("  Char2 (offline)", self.listing(self.V))
        self.assertIn("  Char2 (offline)", self.listing(self.S))
        who = self.call(CmdWho(), "", caller=self.account)
        self.assertIn(self.account2.key, who)
        self.assertIn("Char2", self.call(CmdWhere(), "", caller=self.V))
        self.watch(self.W, "/hide off")
        self.assertIn("  Char2 (online)", self.listing(self.V))
        self.reset()
        self.drop(session)
        self.assertEqual(self.alerts(v), ["[Watch] Char2 has disconnected."])
        self.assertEqual(self.alerts(staff), ["[Watch] Char2 has disconnected."])

    def test_hide_next_covers_exactly_the_following_connection(self):
        v = self.play_v()
        self.watch(self.V, "Char2")
        first = self.connect(self.account2, self.W)
        self.assertEqual(
            self.watch(self.W, "/hide next"),
            "Your next connection will be hidden from watchers, until it ends.",
        )
        self.assertIn("  Char2 (online)", self.listing(self.V))
        self.reset()
        self.drop(first)
        self.assertEqual(self.alerts(v), ["[Watch] Char2 has disconnected."])
        # Connection 2: hidden from its first session to its last.
        self.reset()
        a = self.connect(self.account2, self.W)
        b = self.connect(self.account2, self.W)
        self.drop(b)
        self.assertIn("  Char2 (offline)", self.listing(self.V))
        self.assertIn(self.account2.key, self.call(CmdWho(), "", caller=self.account))
        self.drop(a)
        self.assertEqual(self.alerts(), [])
        # Connection 3: the standing setting (off).
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(v), ["[Watch] Char2 has connected."])
        self.assertIn("  Char2 (online)", self.listing(self.V))

    def test_next_during_a_hidden_connection_arms_the_one_after(self):
        v = self.play_v()
        self.watch(self.V, "Char2")
        self.watch(self.W, "/hide next")
        self.reset()
        second = self.connect(self.account2, self.W)
        self.watch(self.W, "/hide next")
        self.drop(second)
        self.drop(self.connect(self.account2, self.W))  # connection 3, hidden too
        self.assertEqual(self.alerts(), [])
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(v), ["[Watch] Char2 has connected."])

    def test_repeated_next_arms_one_connection(self):
        v = self.play_v()
        self.watch(self.V, "Char2")
        self.watch(self.W, "/hide next")
        self.assertEqual(
            self.watch(self.W, "/hide next"),
            "Your next connection is already hidden from watchers.",
        )
        self.reset()
        self.drop(self.connect(self.account2, self.W))
        self.assertEqual(self.alerts(), [])
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(v), ["[Watch] Char2 has connected."])

    def test_hide_changes_send_no_alerts(self):
        self.play_v()
        self.connect(self.account, self.V)
        self.play_staff()
        self.watch(self.V, "Char2")
        self.watch(self.S, "Char2")
        session = self.connect(self.account2, self.W)
        self.assertIn("  Char2 (online)", self.listing(self.V))
        for args, status in (
            ("/hide on", "offline"),
            ("/hide off", "online"),
            ("/hide next", None),
        ):
            with self.subTest(args=args):
                self.reset()
                self.watch(self.W, args)
                self.assertEqual(self.alerts(), [])
                if status:
                    self.assertIn(f"  Char2 ({status})", self.listing(self.V))
        self.reset()
        self.watch(self.W, "/hide on")
        self.drop(session)
        self.assertEqual(self.alerts(), [])

    def test_off_cancels_every_hide(self):
        v1 = self.play_v()
        v2 = self.connect(self.account, self.V)
        self.watch(self.V, "Char2")
        connected = ["[Watch] Char2 has connected."]
        disconnected = ["[Watch] Char2 has disconnected."]

        with self.subTest("standing"):
            session = self.connect(self.account2, self.W)
            self.watch(self.W, "/hide on")
            self.assertEqual(
                self.watch(self.W, "/hide off"),
                "Watch hiding is off. Watchers see you again, and your next connection "
                "won't be hidden.",
            )
            self.assertEqual(self.watch(self.W, "/hide off"), "Watch hiding is already off.")
            self.drop(session)
            self.reset()
            session = self.connect(self.account2, self.W)
            self.assertEqual((self.alerts(v1), self.alerts(v2)), (connected, connected))
            self.assertIn("  Char2 (online)", self.listing(self.V))
            self.drop(session)

        with self.subTest("armed next"):
            self.watch(self.W, "/hide next")
            self.watch(self.W, "/hide off")
            self.assertIsNone(self.W.attributes.get(watch.NEXT))
            self.assertNotIn("Your next connection will be hidden", self.watch(self.W, "/hide"))
            self.reset()
            session = self.connect(self.account2, self.W)
            self.assertEqual((self.alerts(v1), self.alerts(v2)), (connected, connected))
            self.assertIn("  Char2 (online)", self.listing(self.V))
            self.drop(session)

        with self.subTest("one-time hide in progress"):
            self.watch(self.W, "/hide next")
            self.reset()
            session = self.connect(self.account2, self.W)
            self.assertEqual(self.W.attributes.get(watch.CONNECTION), watch.CONNECTED_HIDDEN)
            self.watch(self.W, "/hide off")
            self.assertEqual(self.alerts(), [])
            self.assertEqual(self.W.attributes.get(watch.CONNECTION), watch.CONNECTED)
            self.assertIn("  Char2 (online)", self.listing(self.V))
            self.drop(session)
            self.assertEqual((self.alerts(v1), self.alerts(v2)), (disconnected, disconnected))


class TestWatchLifecycle(WatchTestCase):
    """Reload, shutdown, crashes and hosts that bypass the hook chain."""

    def setUp(self):
        super().setUp()
        self.v = self.play_v()
        self.watch(self.V, "Char2")

    def test_post_puppet_rerun_is_a_no_op(self):
        self.connect(self.account2, self.W)
        self.reset()
        self.W.at_post_puppet()
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.W.attributes.get(watch.CONNECTION), watch.CONNECTED)

    def online_before_upgrade(self):
        """W is played but has no status, as when a reload loaded this release."""
        first = self.connect(self.account2, self.W)
        self.W.attributes.remove(watch.CONNECTION)
        return first

    def test_second_session_after_upgrade_starts_no_connection(self):
        first = self.online_before_upgrade()
        self.reset()
        second = self.connect(self.account2, self.W)
        self.assertEqual(self.W.sessions.count(), 2)
        self.assertEqual(self.alerts(), [])
        self.assertFalse(self.W.attributes.has(watch.CONNECTION))
        self.drop(second)
        self.drop(first)
        self.assertEqual(self.alerts(), [])
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(self.v), ["[Watch] Char2 has connected."])

    def test_second_session_after_upgrade_keeps_an_armed_next(self):
        first = self.online_before_upgrade()
        self.watch(self.W, "/hide next")
        self.reset()
        second = self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.W.attributes.get(watch.NEXT), watch.ARMED)
        self.assertFalse(self.W.attributes.has(watch.CONNECTION))
        self.drop(second)
        self.drop(first)
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.W.attributes.get(watch.CONNECTION), watch.CONNECTED_HIDDEN)
        self.assertFalse(self.W.attributes.has(watch.NEXT))

    def test_reload_in_a_new_process_keeps_connection_state(self):
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                W = ObjectDB.objects.get(pk=self.char2.pk)
                if hidden:
                    self.drop(self.connect(self.account2, W))
                    self.watch(W, "/hide next")
                session = self.connect(self.account2, W)
                expected = watch.CONNECTED_HIDDEN if hidden else watch.CONNECTED
                self.assertEqual(W.attributes.get(watch.CONNECTION), expected)
                # A new process: no ndb, no cached instance.
                W.nattributes.clear()
                ObjectDB.flush_cached_instance(W, force=True)
                reloaded = ObjectDB.objects.get(pk=W.pk)
                self.assertIsNot(reloaded, W)
                self.assertEqual(reloaded.attributes.get(watch.CONNECTION), expected)
                # ServerSession.at_sync's re-attach, which runs no hooks.
                self.reset()
                # The old process's session and character instance are gone.
                evennia.SESSION_HANDLER.pop(session.sessid)
                self.extra_sessions.remove(session)
                session.puppet = None
                # As SessionHandler.portal_sessions_sync builds it.
                resynced = ServerSession()
                resynced.sessionhandler = evennia.SESSION_HANDLER
                resynced.load_sync_data(session.get_sync_data())
                resynced.account = AccountDB.objects.get_account_from_uid(resynced.uid)
                evennia.SESSION_HANDLER[resynced.sessid] = resynced
                self.extra_sessions.append(resynced)
                resynced.at_sync()
                self.assertIs(resynced.puppet, reloaded)
                self.assertEqual(self.alerts(), [])
                self.drop(resynced)
                if hidden:
                    self.assertEqual(self.alerts(), [])
                    self.connect(self.account2, reloaded)
                    self.assertEqual(self.alerts(self.v), ["[Watch] Char2 has connected."])
                else:
                    self.assertEqual(self.alerts(self.v), ["[Watch] Char2 has disconnected."])

    def _shutdown(self):
        """Replay service.py's shutdown for W's account, leaving V played."""
        for account in (self.account, self.account2):
            account.is_connected = False
        self.W.at_server_shutdown()
        self.V.at_server_shutdown()
        self.account2.unpuppet_all()

    def test_shutdown_unpuppets_silently_and_next_start_uses_standing(self):
        for rearm in (True, False):
            with self.subTest(rearm=rearm):
                # A visible connection: shutdown must silence it.
                self.connect(self.account2, self.W)
                if rearm:
                    self.watch(self.W, "/hide next")
                self.reset()
                self._shutdown()
                self.assertEqual(self.alerts(), [])
                self.assertIsNone(self.W.attributes.get(watch.CONNECTION))
                self.assertEqual(watch.next_armed(self.W), rearm)
                # The restart: W's account logs in again and plays W.
                self.connect(self.account2, self.W)
                expected = [] if rearm else ["[Watch] Char2 has connected."]
                self.assertEqual(self.alerts(self.v), expected)
                self.account.is_connected = True
                for session in list(self.extra_sessions):
                    if session.account == self.account2:
                        self.drop(session)

    def test_unpuppet_while_account_connected_alerts(self):
        session = self.connect(self.account2, self.W)
        self.reset()
        self.drop(session)
        self.assertEqual(self.alerts(self.v), ["[Watch] Char2 has disconnected."])

    def test_link_dead_cleanup_is_silent_and_next_connection_alerts(self):
        self.W.attributes.add(watch.CONNECTION, watch.CONNECTED_HIDDEN)  # left by a crash
        self.reset()
        self.W.at_pre_unpuppet()
        self.W.at_post_unpuppet(None, reason=" (connection lost)")
        self.assertEqual(self.alerts(), [])
        self.connect(self.account2, self.W)
        self.assertEqual(self.alerts(self.v), ["[Watch] Char2 has connected."])
        self.assertEqual(self.W.attributes.get(watch.CONNECTION), watch.CONNECTED)

    def test_direct_post_puppet_on_offline_character_does_nothing(self):
        self.reset()
        self.W.at_post_puppet()
        self.assertEqual(self.alerts(), [])
        self.assertFalse(self.W.attributes.has(watch.CONNECTION))

    def test_bypassed_post_puppet_starts_no_connection(self):
        npc = create.create_object(BypassCharacter, key="Bypass", location=self.room1)
        self.own(npc, self.account2)
        self.watch(self.V, "Bypass")
        self.reset()
        self.drop(self.connect(self.account2, npc))
        self.assertEqual(self.alerts(), [])
        self.assertFalse(npc.attributes.has(watch.CONNECTION))
