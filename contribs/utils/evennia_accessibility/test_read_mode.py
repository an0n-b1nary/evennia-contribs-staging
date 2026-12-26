# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""+readmode with only this contrib and evennia-links: what waits, and what doesn't."""

import ast
import json
from pathlib import Path
from unittest.mock import PropertyMock, patch

import evennia
from django.test import override_settings
from evennia.objects.objects import DefaultCharacter, DefaultExit, DefaultRoom
from evennia.server.serversession import ServerSession
from evennia.utils.ansi import strip_ansi
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_links import room_lines

from .commands import CmdCatchup, CmdNext, CmdReadMode, scene_links
from .models import QueuedLine, ReadingFollow, ReadingQueue
from .typeclasses import QUEUED_KINDS, READING_MARKER, ReadModeCharacterMixin, ReadModeRoomMixin

LOGGER = "evennia_accessibility.typeclasses.logger"


class Reader(ReadModeCharacterMixin, DefaultCharacter):
    pass


class ListingRoom(DefaultRoom):
    """A host room that lists characters its own way."""

    def get_display_characters(self, looker, **kwargs):
        names = (
            f"* {char.key} {getattr(char, 'reading_marker', '')}"
            for char in self.contents_get(content_type="character")
            if char != looker
        )
        return "\n".join(names)


class MarkedRoom(ReadModeRoomMixin, DefaultRoom):
    pass


class MarkedAbove(ReadModeRoomMixin, ListingRoom):
    pass


class ListingAbove(ListingRoom, ReadModeRoomMixin):
    """The listing sits above the mixin, as when a host adds it last."""


def register_options(account):
    options = dict(account.options.options_dict)
    options["read_mode"] = ("Read at your own pace.", "Boolean", False)
    options["read_names_live"] = ("Lines with your name are live.", "Boolean", True)
    options["screenreader_mode"] = ("Plain output.", "Boolean", False)
    account.options.options_dict = options


class ReadModeTestCase(EvenniaCommandTest):
    """Ana (char1, connected) reads; Bob (char2) acts."""

    character_typeclass = Reader

    def setUp(self):
        super().setUp()
        self.char1.key, self.char2.key = "Ana", "Bob"
        for account in (self.account, self.account2):
            register_options(account)
        self.account.options.set("read_mode", "True")
        self.extras = []
        self.sent()

    def tearDown(self):
        for session in self.extras:
            session.account.unpuppet_object(session)
            del evennia.SESSION_HANDLER[session.sessid]
        super().tearDown()

    def connect(self, account, character, sessid=2):
        """A further real session, puppeting *character*."""
        portal_side = ServerSession()
        portal_side.init_session("telnet", ("localhost", "testmode"), evennia.SESSION_HANDLER)
        portal_side.sessid = sessid
        evennia.SESSION_HANDLER.portal_connect(portal_side.get_sync_data())
        session = evennia.SESSION_HANDLER.session_from_sessid(sessid)
        self.extras.append(session)
        evennia.SESSION_HANDLER.login(session, account, testmode=True)
        if session.puppet != character:
            account.puppet_object(session, character)
        return session

    def sent(self, *, raw=False):
        """Text (or whole kwargs) sent to clients since the last call."""
        calls = [call.kwargs for call in evennia.SESSION_HANDLER.data_out.call_args_list]
        evennia.SESSION_HANDLER.data_out.reset_mock()
        if raw:
            return calls
        texts = [call["text"] for call in calls if "text" in call]
        return [text[0] if isinstance(text, tuple) else text for text in texts]

    def room_line(self, text, kind="pose", from_obj=None, **kwargs):
        self.room1.msg_contents((text, {"type": kind}), from_obj=from_obj, **kwargs)

    def queued(self, character=None, account=None):
        return list(
            QueuedLine.objects.filter(
                queue__account=account or self.account, queue__character=character or self.char1
            ).values_list("text", flat=True)
        )

    def assertLive(self, text):
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.sent(), [text])

    def assertWaits(self, text):
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.queued(), [text])
        QueuedLine.objects.all().delete()


class TestWhatWaits(ReadModeTestCase):
    def test_every_queued_kind_waits(self):
        for kind in sorted(QUEUED_KINDS - {"combat", "contest"}):
            with self.subTest(kind=kind):
                self.room_line("Something happens.", kind, self.char2)
                self.assertWaits("Something happens.")

    def test_marked_combat_and_contest_lines_wait(self):
        for kind, message_type in (("combat", "rp_combat"), ("contest", "rp_test")):
            with self.subTest(kind=kind):
                with room_lines.marked(kind=kind, by=[self.char2], about=[self.char2]):
                    self.room_line("A blow lands.", message_type)
                self.assertWaits("A blow lands.")

    def test_everything_else_is_live(self):
        for kind in ("ooc", "page", "whisper", "system", "look", "rp_combat", "rp_test", "new"):
            with self.subTest(kind=kind):
                self.room_line("Read this now.", kind, self.char2)
                self.assertLive("Read this now.")
        self.room1.msg_contents("Untyped.", from_obj=self.char2)
        self.assertLive("Untyped.")

    def test_replies_and_extra_data_are_live(self):
        line = ("Bob waves.", {"type": "pose"})
        for kwargs in ({"session": self.session}, {"options": {"raw": True}}, {"prompt": "hp"}):
            with self.subTest(kwargs=kwargs):
                self.char1.msg(line, from_obj=self.char2, **kwargs)
                self.assertLive("Bob waves.")

    def test_nothing_waits_when_off_or_disconnected(self):
        self.account.options.set("read_mode", "False")
        self.room_line("Bob waves.", from_obj=self.char2)
        self.assertLive("Bob waves.")
        self.account.options.set("read_mode", "True")
        with patch.object(self.char1.sessions, "count", return_value=0):
            self.room_line("Bob waves.", from_obj=self.char2)
        self.assertEqual(self.queued(), [])

    def test_movement_waits(self):
        way = create_object(
            DefaultExit, key="way", location=self.room1, destination=self.room2, home=self.room1
        )
        way.at_traverse(self.char2, self.room2)
        self.char2.move_to(self.room1, move_type="teleport")
        self.char2.move_to(self.room2)
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.queued()), 3)

    def test_own_lines_are_live_with_names_off(self):
        self.account.options.set("read_names_live", "False")
        self.room_line("Ana bows.", from_obj=self.char1)
        self.assertLive("Ana bows.")
        self.char1.at_say("Hello.")
        self.assertEqual(self.sent(), ['Ana says, "Hello."'])

    def test_lines_by_or_about_the_reader_are_live(self):
        for marks in ({"by": [self.char1]}, {"about": [self.char1]}):
            with self.subTest(marks=marks):
                with room_lines.marked(kind="combat", **marks):
                    self.room_line("A blow lands.", "rp_combat")
                self.assertLive("A blow lands.")

    def test_lines_from_the_readers_account_are_live(self):
        self.room_line("A line.", from_obj=self.account)
        self.assertLive("A line.")

    def test_any_error_is_live(self):
        self.char1.msg(("Bob waves.", {"type": ["pose"]}), from_obj=self.char2)
        self.assertLive("Bob waves.")
        broken = PropertyMock(side_effect=RuntimeError)
        with patch.object(type(self.account), "options", broken), patch(LOGGER):
            self.room_line("Bob waves.", from_obj=self.char2)
        self.assertLive("Bob waves.")

    def test_options_that_json_would_change_are_live(self):
        for extra in ({1: "one"}, {"obj": self.char2}, {"pair": (1, 2)}):
            with self.subTest(extra=extra):
                self.char1.msg(("Bob waves.", {"type": "pose", **extra}), from_obj=self.char2)
                self.assertLive("Bob waves.")

    def test_a_failed_write_is_live_and_logs_no_text(self):
        with (
            patch.object(ReadModeCharacterMixin, "_append_line", side_effect=ValueError("secret")),
            patch(LOGGER) as logger,
        ):
            self.room_line("Bob waves.", from_obj=self.char2)
        self.assertLive("Bob waves.")
        self.assertNotIn("secret", str(logger.log_err.call_args))

    def test_one_event_for_two_sessions_waits_once(self):
        second = self.connect(self.account, self.char1)
        self.sent()
        line = ("Bob murmurs.", {"type": "say"})
        with room_lines.marked(event=object()):
            for session in (self.session, second):
                self.char1.msg(line, from_obj=self.char2, session=session)
        self.assertWaits("Bob murmurs.")
        # The same line again is a new event.
        with room_lines.marked(event=object()):
            self.char1.msg(line, from_obj=self.char2, session=second)
        self.assertWaits("Bob murmurs.")

    def test_a_failed_event_is_live_for_every_session(self):
        second = self.connect(self.account, self.char1)
        self.sent()
        append = ReadModeCharacterMixin._append_line
        with (
            patch.object(
                ReadModeCharacterMixin,
                "_append_line",
                autospec=True,
                side_effect=[ValueError, append],
            ),
            patch(LOGGER),
            room_lines.marked(event=object()),
        ):
            for session in (self.session, second):
                self.char1.msg(("Hi.", {"type": "say"}), from_obj=self.char2, session=session)
        self.assertEqual(self.sent(), ["Hi.", "Hi."])
        self.assertEqual(self.queued(), [])


class TestNamesAndFollows(ReadModeTestCase):
    def names(self, text):
        self.room_line(text, from_obj=self.char2)
        live = bool(self.sent())
        self.assertEqual(bool(self.queued()), not live)
        QueuedLine.objects.all().delete()
        return live

    def test_whole_word_names_and_aliases_are_live(self):
        self.char1.aliases.add("Sparrow")
        for text in (
            "Bob nods to Ana.",
            "Bob nods to ANA!",
            "|wAna|n's cup is empty.",
            "The |rA|yna|n line.",
            "|/Ana",
            "A sparrow lands.",
            # Literal: someone else's longer name counts too.
            "--- Ana Maria ---",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.names(text))
        for text in ("Annabel nods.", "Bananas.", "Sparrows land.", "Bob nods."):
            with self.subTest(text=text):
                self.assertFalse(self.names(text))

    def test_names_in_link_labels(self):
        for text in (
            "See |luhttp://x.test/a|ltthe |wAna|n page|le.",
            "|lclook ana|ltAna|le waits.",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.names(text))
        self.assertFalse(self.names("See |luhttp://x.test/ana|ltthis|le."))

    def test_names_with_pattern_characters(self):
        self.char1.key = "J.R. (the 3rd)"
        self.assertTrue(self.names("Bob greets J.R. (the 3rd), again."))
        self.assertFalse(self.names("Bob greets JxR. (the 3rd)."))

    def test_names_off_lets_them_wait(self):
        self.account.options.set("read_names_live", "False")
        self.assertFalse(self.names("Bob nods to Ana."))

    def follow(self, target, account=None):
        return ReadingFollow.objects.create(
            account=account or self.account, character=self.char1, target=target
        )

    def test_followed_characters_are_live(self):
        self.follow(self.char2)
        self.room_line("Bob waves.", from_obj=self.char2)
        self.assertLive("Bob waves.")
        with room_lines.marked(kind="combat", by=[self.char2]):
            self.room_line("A blow lands.", "rp_combat")
        self.assertLive("A blow lands.")

    def test_a_line_aimed_at_a_followed_character_waits(self):
        self.follow(self.char2)
        with room_lines.marked(kind="combat", about=[self.char2]):
            self.room_line("A blow lands.", "rp_combat")
        self.assertWaits("A blow lands.")

    def test_an_account_is_not_the_object_with_its_pk(self):
        self.account2.pk = self.char2.pk
        self.follow(self.char2)
        self.char1.msg(("A line.", {"type": "pose"}), from_obj=self.account2)
        self.assertWaits("A line.")

    def test_following_does_not_reveal_an_unseen_speaker(self):
        self.follow(self.char2)
        self.char2.locks.add("view:false()")
        self.char1.permissions.clear()
        self.account.permissions.clear()
        self.account.is_superuser = False
        self.char1.locks.reset()
        self.room_line("Someone waves.", from_obj=self.char2)
        self.assertWaits("Someone waves.")

    def test_follows_belong_to_one_account(self):
        self.follow(self.char2, account=self.account2)
        self.room_line("Bob waves.", from_obj=self.char2)
        self.assertWaits("Bob waves.")
        self.call(CmdReadMode(), "", "Reading at your own pace: on.")
        self.assertNotIn("Bob", self.call(CmdReadMode(), ""))


class TestReading(ReadModeTestCase):
    def fill(self, *texts):
        for text in texts:
            self.room_line(text, from_obj=self.char2)
        self.sent()

    def test_next_reads_in_order(self):
        self.fill("one", "two", "three", "four")
        self.call(CmdNext(), "", "3 unread.")
        self.assertEqual(self.sent(), ["one"])
        self.call(CmdNext(), "2", "1 unread.")
        self.assertEqual(self.sent(), ["two", "three"])
        self.call(CmdNext(), "50", "You're caught up.")
        self.assertEqual(self.sent(), ["four"])
        self.call(CmdNext(), "", "Nothing to read.")

    def test_next_refuses_other_counts(self):
        self.fill("one")
        for count in ("0", "-1", "two", "1.5", "/2"):
            with self.subTest(count=count):
                self.call(CmdNext(), count, "Unknown" if count == "/2" else "Usage: +next")
        self.call(CmdNext(), "9" * 30, "You're caught up.")

    def test_catchup_reads_everything(self):
        self.fill("one", "two")
        self.call(CmdCatchup(), "", "You're caught up.")
        self.assertEqual(self.sent(), ["one", "two"])
        self.call(CmdCatchup(), "", "Nothing to read.")

    def test_a_line_is_replayed_exactly_and_not_queued_again(self):
        options = {"type": "pose", "cls": "fancy", "n": 1}
        self.char1.msg(("|rBob|n waves.", dict(options)), from_obj=self.char2)
        self.assertEqual(self.sent(), [])
        self.char1.read_queued()
        self.assertEqual(
            self.sent(raw=True), [{"text": ("|rBob|n waves.", options), "options": None}]
        )
        self.assertEqual(self.char1.unread_count(), 0)

    def test_lines_from_another_room_are_labelled(self):
        self.room1.key = "Red ||Room"
        self.fill("one", "two")
        self.char1.move_to(self.room2, quiet=True)
        self.sent()
        self.char1.read_queued()
        lines = [strip_ansi(line) for line in self.sent()]
        self.assertEqual(lines, ["[From Red |Room]\none", "[From Red |Room]\ntwo"])

    def test_screenreader_output_is_plain(self):
        self.account.options.set("screenreader_mode", "True")
        self.fill("|rBob|n shows |luhttp://example.test|lthis sign|le and ||r.")
        self.char1.move_to(self.room2, quiet=True)
        self.sent()
        self.char1.read_queued()
        self.assertEqual(self.sent(), ["From Room:\nBob shows http://example.test and ||r."])

    @override_settings(ACCESSIBILITY_READ_QUEUE_LIMIT=3)
    def test_the_oldest_are_dropped_and_counted_once(self):
        self.fill("one", "two", "three", "four", "five")
        self.assertEqual(self.queued(), ["three", "four", "five"])
        self.assertIn("Dropped because the queue was full: 2.", self.call(CmdReadMode(), ""))
        self.call(CmdNext(), "", "2 unread.")
        self.assertEqual(
            self.sent(), ["2 older lines were dropped because the queue was full.", "three"]
        )
        self.call(CmdNext(), "", "1 unread.")
        self.assertEqual(self.sent(), ["four"])

    def test_a_failed_delivery_keeps_the_rest(self):
        self.fill("one", "two", "three")
        send = DefaultCharacter.msg

        def fail_on_two(character, text=None, **kwargs):
            if isinstance(text, tuple) and text[0] == "two":
                raise RuntimeError
            return send(character, text=text, **kwargs)

        with patch.object(DefaultCharacter, "msg", fail_on_two), patch(LOGGER):
            reading = self.char1.read_queued()
        self.assertTrue(reading.failed)
        self.assertEqual(self.queued(), ["two", "three"])

    def test_nothing_is_read_while_disconnected(self):
        self.fill("one")
        with patch.object(self.char1.sessions, "count", return_value=0):
            self.assertEqual(self.char1.read_queued().delivered, 0)
        self.assertEqual(self.queued(), ["one"])

    def test_the_queue_is_kept_for_the_account_that_was_playing(self):
        self.fill("for the first player")
        self.account.unpuppet_object(self.session)
        self.connect(self.account2, self.char1)
        self.assertNotIn("unread", "".join(self.sent()))
        self.assertEqual(self.char1.unread_count(), 0)
        self.assertEqual(self.char1.reading_marker, "")
        self.char1.read_queued()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.queued(), ["for the first player"])

    def test_login_mentions_unread_lines_even_when_off(self):
        self.fill("one", "two")
        self.account.options.set("read_mode", "False")
        self.account.unpuppet_object(self.session)
        self.account.puppet_object(self.session, self.char1)
        notice = "You have 2 unread lines. Use +next or +catchup."
        self.assertIn(notice, [strip_ansi(line) for line in self.sent()])

    def test_deletions_cascade(self):
        self.fill("one")
        ReadingFollow.objects.create(account=self.account, character=self.char1, target=self.char2)
        self.char2.delete()
        self.assertFalse(ReadingFollow.objects.exists())
        self.assertTrue(QueuedLine.objects.exists())
        self.char1.delete()
        self.assertFalse(ReadingQueue.objects.exists() or QueuedLine.objects.exists())
        other = create_object(Reader, key="Cid", location=self.room1)
        guest = evennia.create_account("Passing", "", "testpassword")
        ReadingQueue.objects.create(account=guest, character=other).lines.create(text="one")
        ReadingFollow.objects.create(account=guest, character=other, target=other)
        guest.delete()
        self.assertFalse(ReadingFollow.objects.exists() or QueuedLine.objects.exists())

    def test_no_scene_link_without_scenes(self):
        with patch("evennia_accessibility.commands.apps.is_installed", return_value=False):
            self.assertEqual(scene_links(self.char1, [1]), [])


class TestCmdReadMode(ReadModeTestCase):
    def test_on_and_off(self):
        self.account.options.set("read_mode", "False")
        self.call(CmdReadMode(), "", "Reading at your own pace: off.")
        for _ in range(2):
            self.call(CmdReadMode(), "/on", "You're reading at your own pace.")
            self.assertTrue(self.account.options.get("read_mode"))
        self.room_line("Bob waves.", from_obj=self.char2)
        self.sent()
        self.call(CmdReadMode(), "/off", "Room lines arrive as they happen.")
        self.assertEqual(self.sent(), ["Bob waves."])
        self.assertFalse(self.account.options.get("read_mode"))
        self.call(CmdReadMode(), "/off", "Room lines arrive as they happen.")

    def test_off_still_turns_off_when_delivery_stops(self):
        self.room_line("Bob waves.", from_obj=self.char2)
        with patch.object(Reader, "_render_line", side_effect=RuntimeError), patch(LOGGER):
            self.call(
                CmdReadMode(),
                "/off",
                "Room lines arrive as they happen. 1 still unread; use +next to read them.",
            )
        self.assertFalse(self.account.options.get("read_mode"))

    def test_off_mentions_other_characters_queues(self):
        for character in (self.char2, self.char1):
            queue = ReadingQueue.objects.create(account=self.account, character=character)
            queue.lines.create(text="one")
        ReadingQueue.objects.create(
            account=self.account, character=create_object(Reader, key="Empty")
        )
        self.call(
            CmdReadMode(),
            "/off",
            "Room lines arrive as they happen. Lines are also waiting for Bob; "
            "read them when you next play there.",
        )
        self.assertEqual(self.queued(self.char2), ["one"])

    def test_names(self):
        self.call(CmdReadMode(), "/names off", "Lines with your name wait like the rest.")
        self.assertFalse(self.account.options.get("read_names_live"))
        self.assertTrue(self.account.options.get("read_mode"))
        self.call(CmdReadMode(), "/names ON", "Lines with your name arrive at once.")
        self.assertTrue(self.account.options.get("read_names_live"))
        self.call(CmdReadMode(), "/names", "Usage: +readmode/names")
        self.call(CmdReadMode(), "/names maybe", "Usage: +readmode/names")

    def test_bare_shows_everything(self):
        self.room_line("Bob waves.", from_obj=self.char2)
        ReadingFollow.objects.create(account=self.account, character=self.char1, target=self.char2)
        self.call(
            CmdReadMode(),
            "",
            "Reading at your own pace: on. Use +next or +catchup to read.\n"
            "Lines with your name: arrive at once.\nFollowing: Bob.\nUnread: 1.",
        )

    def test_follow_finds_a_subclass_and_unfollow_undoes_it(self):
        # Every game has its own Character class, as Reader is here.
        create_object("evennia.objects.objects.DefaultObject", key="Bob", location=self.room2)
        for _ in range(2):
            self.call(CmdReadMode(), "/follow bob", "Bob's lines arrive at once.")
        self.assertEqual(ReadingFollow.objects.get().target, self.char2)
        self.call(CmdReadMode(), "/unfollow Bob", "Bob's lines wait like the rest.")
        self.assertFalse(ReadingFollow.objects.exists())
        self.call(CmdReadMode(), "/unfollow Bob", "You aren't following anyone called 'Bob'.")

    def test_unfollow_takes_the_alias_follow_took(self):
        self.char2.aliases.add("Red")
        # Part of another followed name is a weaker match than the alias.
        fred = create_object(Reader, key="Fred", location=self.room1)
        ReadingFollow.objects.create(account=self.account, character=self.char1, target=fred)
        self.call(CmdReadMode(), "/follow red", "Bob's lines arrive at once.")
        self.call(CmdReadMode(), "/unfollow red", "Bob's lines wait like the rest.")
        self.assertEqual(ReadingFollow.objects.get().target, fred)
        # Someone found but not followed doesn't hide a followed name.
        self.call(CmdReadMode(), "/unfollow red", "Fred's lines wait like the rest.")
        self.assertFalse(ReadingFollow.objects.exists())

    def test_follow_refusals(self):
        self.call(CmdReadMode(), "/follow", "Usage: +readmode/follow")
        self.call(CmdReadMode(), "/unfollow", "Usage: +readmode/unfollow")
        self.call(CmdReadMode(), "/follow Nobody", "No character called 'Nobody' was found.")
        self.call(CmdReadMode(), "/follow Obj", "No character called 'Obj' was found.")
        self.call(CmdReadMode(), "/follow Ana", "Your own lines always arrive at once.")
        self.assertFalse(ReadingFollow.objects.exists())

    def test_several_matches(self):
        create_object(Reader, key="Bobby", location=self.room1, aliases=["Bob"])
        self.call(CmdReadMode(), "/follow Bobby", "Bobby's lines arrive at once.")
        # An exact key wins over an alias.
        self.call(CmdReadMode(), "/follow Bob", "Bob's lines arrive at once.")
        self.call(CmdReadMode(), "/unfollow bo", "Several characters match 'bo': ")
        create_object(Reader, key="Bob", location=self.room2)
        self.call(CmdReadMode(), "/follow Bob", "Several characters match 'Bob': ")

    def test_out_of_character(self):
        self.call(CmdReadMode(), "/on", "You're reading at your own pace.", caller=self.account)
        self.call(CmdReadMode(), "/names off", "Lines with your name wait", caller=self.account)
        self.call(
            CmdReadMode(),
            "",
            "Reading at your own pace: on. Use +next or +catchup to read.\n"
            "Lines with your name: wait like the rest.\n"
            "Follows and unread lines are kept for each character you play.",
            caller=self.account,
        )
        self.call(CmdReadMode(), "/follow Bob", "Play a character first.", caller=self.account)
        self.call(CmdNext(), "", "Play a character first.", caller=self.account)
        self.call(CmdCatchup(), "", "Play a character first.", caller=self.account)
        self.call(CmdReadMode(), "/off", "Room lines arrive as they happen.", caller=self.account)

    def test_a_character_without_the_mixin(self):
        plain = create_object(DefaultCharacter, key="Plain", location=self.room1)
        plain.account = self.account
        self.call(CmdNext(), "", "next isn't available for this character.", caller=plain)
        answer = "Reading at your own pace: on, but this character can't hold lines."
        self.call(CmdReadMode(), "", answer, caller=plain)
        self.account.options.set("read_mode", "False")
        answer = self.call(CmdReadMode(), "/on", caller=plain)
        self.assertIn("this character can't hold lines", answer)
        self.assertNotIn("wait for", answer)
        self.assertTrue(self.account.options.get("read_mode"))

    def test_unregistered_options(self):
        for key in ("read_mode", "read_names_live"):
            self.account.options.options_dict.pop(key)
        answer = "Reading at your own pace isn't available on this game yet."
        with patch("evennia_accessibility.commands.logger") as logger:
            for args in ("/on", "/off", "/names on"):
                self.call(CmdReadMode(), args, answer)
        self.assertEqual(logger.log_warn.call_count, 3)
        self.call(CmdReadMode(), "", "Reading at your own pace: off.")


class TestMarker(ReadModeTestCase):
    def listing(self, typeclass):
        room = create_object(typeclass, key="Hall", nohome=True)
        self.char1.location = self.char2.location = room
        return room.get_display_characters(self.char2)

    def test_shown_once_in_every_layering(self):
        self.assertEqual(self.listing(MarkedRoom), f"|wCharacters:|n Ana {READING_MARKER}")
        self.assertEqual(self.listing(MarkedAbove), f"* Ana {READING_MARKER}")
        self.assertEqual(self.listing(ListingAbove), f"* Ana {READING_MARKER}")

    def test_the_stock_heading_is_translated(self):
        with patch("evennia_accessibility.typeclasses._", side_effect=str.upper):
            self.assertIn("|wCHARACTERS:|n", self.listing(MarkedRoom))

    def test_gone_when_off(self):
        self.account.options.set("read_mode", "False")
        self.assertEqual(self.listing(MarkedRoom), self.listing(DefaultRoom))

    def test_not_part_of_the_name(self):
        self.assertTrue(self.char1.reading_marker)
        self.assertNotIn("pace", self.char1.get_display_name(self.char2))


class TestBoundary(ReadModeTestCase):
    def test_no_sender_is_imported(self):
        """Every other contrib used here is soft: only links is imported outright."""
        root = Path(__file__).parent
        for path in root.glob("*.py"):
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.ImportFrom) and not node.level:
                    top = node.module.split(".")[0]
                    if top.startswith("evennia_"):
                        self.assertIn(top, ("evennia_links", "evennia_accessibility"), path.name)

    def test_stored_options_are_json(self):
        self.room_line("Bob waves.", from_obj=self.char2)
        self.assertEqual(json.dumps(QueuedLine.objects.get().options), '{"type": "pose"}')
