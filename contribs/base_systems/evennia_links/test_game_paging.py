# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The in-game list pager, driven by typed input.

Input goes through the session's own text handler. Calling a pager command
object directly would pass even when the parser refuses the letter.
"""

from unittest import mock, skipIf, skipUnless

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from evennia.accounts.models import AccountDB
from evennia.commands.cmdset import CmdSet
from evennia.commands.command import Command
from evennia.objects.objects import DefaultExit
from evennia.server.inputfuncs import text as typed_text
from evennia.utils import evmore
from evennia.utils.ansi import strip_ansi
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaTest

from evennia_links import game_paging
from evennia_links.game_paging import page_list

try:
    import evennia_accessibility
except ImportError:
    evennia_accessibility = None


def _rows(rows, plain):
    lines = [f"row {row}" for row in rows]
    return "\n".join(lines if plain else ["-----", *lines])


class CmdPageShortcut(Command):
    """A game's own command with the same name as a pager letter."""

    key = "p"

    def func(self):
        self.caller.msg(f"You page{self.args}")


class GameCmdSet(CmdSet):
    key = "game"

    def at_cmdset_creation(self):
        self.add(CmdPageShortcut())


class PagerCase(EvenniaTest):
    plain = False

    def setUp(self):
        super().setUp()
        # Games with AUTO_PUPPET_ON_LOGIN off leave the test session unpuppeted.
        if not self.session.puppet:
            self.account.puppet_object(self.session, self.char1)
        self.sent = []
        self.enterContext(
            mock.patch.object(self.session, "data_out", side_effect=self._record_output)
        )
        self.enterContext(
            mock.patch.object(game_paging, "uses_screenreader", return_value=self.plain)
        )

    def _record_output(self, **kwargs):
        text = kwargs.get("text")
        if isinstance(text, (list, tuple)):
            text = text[0]
        if text:
            self.sent.append(strip_ansi(str(text)))

    def output(self):
        text = "\n".join(self.sent)
        self.sent.clear()
        return text

    def type(self, line):
        self.sent.clear()
        typed_text(self.session, line)
        return self.output()

    def open(self, items=25, caller=None, **kwargs):
        self.sent.clear()
        items = list(range(1, items + 1)) if isinstance(items, int) else items
        options = {"title": "Things", "noun": ("thing", "things"), "empty": "Nothing here."}
        page_list(caller or self.char1, items, _rows, session=self.session, **options | kwargs)
        return self.output()

    def assertOpen(self, caller=None):
        caller = caller or self.char1
        self.assertIsNotNone(caller.ndb._more)
        self.assertTrue(caller.cmdset.has("list_pager"))

    def assertClosed(self, caller=None):
        caller = caller or self.char1
        self.assertIsNone(caller.ndb._more)
        self.assertFalse(caller.cmdset.has("list_pager"))


class TestListPager(PagerCase):
    def test_first_page_has_the_count_and_the_prompt(self):
        shown = self.open()
        self.assertIn("== Things == (25 things)\n-----\nrow 1\n", shown)
        self.assertIn("row 10", shown)
        self.assertNotIn("row 11", shown)
        self.assertIn("Page [1/3] next", shown)
        self.assertNotIn("Page 1 of 3.", shown)
        self.assertOpen()

    def test_every_letter_turns_the_page(self):
        self.open(45)
        for typed, first in (
            ("n", 11),
            ("next", 21),
            ("p", 11),
            ("previous", 1),
            ("p", 1),
            ("", 11),
            ("n", 21),
            ("t", 1),
            ("n", 11),
            ("top", 1),
        ):
            with self.subTest(typed=typed):
                shown = self.type(typed)
                self.assertIn(f"(45 things)\n-----\nrow {first}\n", shown)
                self.assertNotIn("More than one match", shown)
                self.assertOpen()

    def test_the_last_page_closes_the_list(self):
        for typed in (["n", "n"], ["", ""], ["e"], ["end"]):
            with self.subTest(typed=typed):
                self.open()
                for line in typed:
                    shown = self.type(line)
                self.assertIn("row 25", shown)
                self.assertTrue(shown.endswith("Page 3 of 3."), shown)
                self.assertNotIn("quit", shown)
                self.assertNotIn("Exited pager", shown)
                self.assertClosed()

    def test_quitting_closes_the_list_and_stays_in_the_game(self):
        for typed in ("q", "quit", "a", "abort"):
            with self.subTest(typed=typed):
                self.open()
                self.assertEqual(self.type(typed), "Exited pager.")
                self.assertIs(self.session.puppet, self.char1)
                self.assertClosed()

    def test_another_command_closes_the_list_and_runs(self):
        self.open()
        shown = self.type("look")
        self.assertIn("Exited pager.", shown)
        self.assertIn(self.room1.key, shown)
        self.assertClosed()

    def test_a_pager_word_with_more_after_it_is_an_ordinary_command(self):
        self.char1.cmdset.add(GameCmdSet)
        create_object(
            DefaultExit, key="top of the stairs", location=self.room1, destination=self.room2
        )
        with self.subTest("command"):
            self.open()
            shown = self.type("p Bob=hi")
            self.assertIn("Exited pager.", shown)
            self.assertIn("You page Bob=hi", shown)
            self.assertClosed()
        with self.subTest("exit"):
            self.open()
            self.assertIn("Exited pager.", self.type("top of the stairs"))
            self.assertEqual(self.char1.location, self.room2)
            self.assertClosed()
        with self.subTest("bare word"):
            self.open()
            self.assertIn("row 11", self.type("n "))
            self.assertIn("row 1\n", self.type("p"))
            self.assertOpen()

    def test_one_page_does_not_open_the_pager(self):
        shown = self.open(10)
        self.assertIn("row 10", shown)
        self.assertNotIn("Page", shown)
        self.assertClosed()
        self.assertIn("(1 thing)", self.open(1))

    def test_empty(self):
        self.assertEqual(self.open(0), "Nothing here.")
        self.assertClosed()

    def test_a_caller_without_a_session_gets_the_first_page(self):
        with mock.patch.object(self.char2, "msg") as msg:
            page_list(
                self.char2,
                list(range(25)),
                _rows,
                title="Things",
                noun=("thing", "things"),
                empty="",
            )
        self.assertIn("(25 things)", msg.call_args[0][0])
        self.assertClosed(self.char2)

    def test_the_footer_ends_the_last_page(self):
        self.assertNotIn("See more.", self.open(footer="See more."))
        self.assertNotIn("See more.", self.type("n"))
        self.assertTrue(self.type("n").endswith("row 25\nPage 3 of 3.\nSee more."))
        self.assertTrue(self.open(3, footer="See more.").endswith("row 3\nSee more."))
        self.assertEqual(self.open(0, footer="See more."), "Nothing here.")

    def test_the_footer_without_a_session(self):
        for count, ends in ((3, True), (25, False)):
            with self.subTest(count=count), mock.patch.object(self.char2, "msg") as msg:
                page_list(
                    self.char2,
                    list(range(count)),
                    _rows,
                    title="Things",
                    noun=("thing", "things"),
                    empty="",
                    footer="See more.",
                )
                self.assertEqual(msg.call_args[0][0].endswith("\nSee more."), ends)

    def test_an_account_can_read_a_list_while_puppeting(self):
        self.assertIn("row 1\n", self.open(caller=self.account))
        self.assertOpen(self.account)
        self.assertIn("row 11\n", self.type("n"))
        self.assertIn("row 25", self.type("n"))
        self.assertClosed(self.account)

    def test_a_shorter_list_shows_its_new_last_page(self):
        items = list(range(1, 46))
        self.open(items)
        self.type("n")
        del items[15:]
        shown = self.type("n")
        self.assertIn("(15 things)", shown)
        self.assertIn("row 15", shown)
        self.assertIn("Page 2 of 2.", shown)
        self.assertClosed()

    def test_an_emptied_list_says_so(self):
        items = list(range(1, 46))
        self.open(items)
        items.clear()
        self.assertEqual(self.type("n"), "Nothing here.")
        self.assertClosed()

    def test_a_function_is_called_for_each_page(self):
        rows = list(range(1, 26))
        self.assertIn("(25 things)", self.open(lambda: list(rows)))
        rows[10:] = [99]
        shown = self.type("n")
        self.assertIn("(11 things)\n-----\nrow 99", shown)
        self.assertNotIn("row 11", shown)
        self.assertClosed()

    def test_a_second_list_replaces_the_first(self):
        self.open()
        shown = self.open(title="Others")
        self.assertIn("== Others ==", shown)
        self.assertIn("== Others ==", self.type("n"))
        self.type("n")
        self.assertClosed()

    def test_a_list_without_pages_closes_the_one_before(self):
        for items, shown in ((0, "Nothing here."), (1, "(1 thing)")):
            with self.subTest(items=items):
                self.open()
                self.assertOpen()
                self.assertIn(shown, self.open(items))
                self.assertClosed()
                self.assertNotIn("row", self.type("n"))

    def test_a_list_closes_evennias_own_pager(self):
        evmore.msg(self.char1, "\n".join(map(str, range(300))), session=self.session)
        self.assertTrue(self.char1.cmdset.has("more_commands"))
        self.open(1)
        self.assertClosed()
        self.assertFalse(self.char1.cmdset.has("more_commands"))

    def test_a_queryset_loads_one_page_at_a_time(self):
        for number in range(12):
            AccountDB.objects.create(username=f"reader{number:02}")
        readers = AccountDB.objects.filter(username__startswith="reader").order_by("pk")
        rendered = []

        def render(rows, plain):
            rendered.append([row.username for row in rows])
            return "rows"

        page_list(
            self.char1,
            readers,
            render,
            title="Readers",
            noun=("reader", "readers"),
            empty="",
            session=self.session,
            per_page=5,
        )
        self.assertEqual(rendered, [[f"reader{number:02}" for number in range(5)]])
        self.type("n")
        self.assertEqual(rendered[1], [f"reader{number:02}" for number in range(5, 10)])

    @override_settings(LINKS_GAME_PAGE_SIZE=4)
    def test_the_setting_changes_only_the_default(self):
        self.assertIn("[1/7]", self.open())
        self.type("q")
        self.assertIn("[1/2]", self.open(per_page=20))

    @override_settings(LINKS_GAME_PAGE_SIZE=0)
    def test_a_bad_setting_is_named(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "LINKS_GAME_PAGE_SIZE"):
            self.open()


class TestListPagerScreenreader(PagerCase):
    plain = True
    commands = "Type n for next, p for previous, t for top, e for end or q to quit."

    def test_pages_are_plain_and_name_the_commands(self):
        shown = self.open()
        self.assertTrue(shown.startswith("Things: 25 things\nrow 1\n"), shown)
        self.assertTrue(shown.endswith(f"row 10\nPage 1 of 3. {self.commands}"), shown)
        for drawing in ("==", "---", "[1/3]", "|"):
            self.assertNotIn(drawing, shown)

    def test_the_named_commands_work(self):
        self.open(45)
        self.assertIn(f"row 20\nPage 2 of 5. {self.commands}", self.type("n"))
        self.assertIn("Page 1 of 5.", self.type("p"))
        self.assertIn("Page 2 of 5.", self.type(""))
        self.assertIn("Page 1 of 5.", self.type("t"))
        self.assertEqual(self.type("q"), "Exited pager.")
        self.assertClosed()

    def test_the_last_page_closes_the_list(self):
        self.open()
        self.type("n")
        for typed in ("n", "e"):
            with self.subTest(typed=typed):
                self.open()
                self.type("n")
                shown = self.type(typed)
                self.assertTrue(shown.endswith("row 25\nPage 3 of 3."), shown)
                self.assertClosed()

    def test_the_footer_ends_the_last_page(self):
        self.assertNotIn("See more.", self.open(15, footer="See more."))
        self.assertTrue(self.type("n").endswith("row 15\nPage 2 of 2.\nSee more."))
        self.assertEqual(self.open(1, footer="See more."), "Things: 1 thing\nrow 1\nSee more.")
        self.assertEqual(self.open(0, footer="See more."), "Nothing here.")

    def test_one_page_and_empty(self):
        self.assertEqual(self.open(1), "Things: 1 thing\nrow 1")
        self.assertEqual(self.open(0), "Nothing here.")
        self.assertClosed()


class TestScreenreaderOption(EvenniaTest):
    """Which mode is used, without standing in for the accessibility contrib."""

    def heading(self):
        with mock.patch.object(self.char1, "msg") as msg:
            page_list(self.char1, [1], _rows, title="Things", noun=("thing", "things"), empty="")
        shown = msg.call_args.kwargs.get("text") or msg.call_args.args[0]
        return shown[0] if isinstance(shown, tuple) else shown

    def setUp(self):
        super().setUp()
        if not self.session.puppet:
            self.account.puppet_object(self.session, self.char1)

    @skipUnless(evennia_accessibility, "evennia_accessibility is not installed")
    def test_the_account_option_is_followed(self):
        options = {
            **settings.OPTIONS_ACCOUNT_DEFAULT,
            "screenreader_mode": ("Screen-reader output.", "Boolean", False),
        }
        with override_settings(OPTIONS_ACCOUNT_DEFAULT=options):
            self.assertIn("|w== Things ==|n", self.heading())
            self.account.options.set("screenreader_mode", "on")
            self.assertIn("Things: 1 thing", self.heading())

    @skipIf(evennia_accessibility, "evennia_accessibility is installed")
    def test_without_accessibility_pages_are_visual(self):
        self.assertIn("|w== Things ==|n", self.heading())
