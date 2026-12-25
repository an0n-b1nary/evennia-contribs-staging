# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Staff create, edit and reorder boards: the service, ``+bb``, the website and the admin."""

import re
from datetime import timedelta
from html.parser import HTMLParser
from importlib import import_module
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.http import Http404
from django.test import RequestFactory, override_settings
from django.urls import resolve, reverse
from django.utils import timezone
from evennia.utils.eveditor import CmdEditorGroup
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest

from evennia_boards import services
from evennia_boards.commands import CmdBoard
from evennia_boards.models import Board, Post
from evennia_boards.services import (
    BoardError,
    TypeChangeUnconfirmed,
    board_position,
    create_board,
    token_target,
    update_board,
)
from evennia_boards.test_reading import urlpatterns as urlpatterns

IC, OOC = Board.BoardType.IC, Board.BoardType.OOC


class FormValues(HTMLParser):
    """The values a browser would send for the POST form on a page."""

    def __init__(self, html):
        super().__init__()
        self.values = {}
        self._name = None
        self._post = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = attrs.get("name")
        if tag == "form":
            self._post = attrs.get("method", "").lower() == "post"
        if not self._post:
            return
        if tag in ("textarea", "select"):
            self._name = name
            self.values[name] = ""
        elif tag == "option" and ("selected" in attrs or not self.values[self._name]):
            self.values[self._name] = attrs["value"]
        elif tag == "input" and name and attrs.get("type") != "submit":
            if attrs.get("type") != "checkbox":
                self.values[name] = attrs.get("value", "")
            elif "checked" in attrs:
                self.values[name] = "on"

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._name and self.lasttag == "textarea":
            # Browsers drop the first newline in a textarea.
            self.values[self._name] += data.removeprefix("\n")

    def handle_endtag(self, tag):
        if tag in ("textarea", "select"):
            self._name = None
        elif tag == "form":
            self._post = False


class BoardFixture:
    """Boards with chosen orders, and posts of a chosen age."""

    def board(self, name, order=0, **values):
        return Board.objects.create(name=name, order=order, **values)

    def post(self, board, days_ago=0):
        post = Post.create_post(board, None, "Title", "Body")
        if days_ago:
            Post.all_objects.filter(pk=post.pk).update(
                created_at=timezone.now() - timedelta(days=days_ago)
            )
        return post

    def request(self, path, user=None, data=None):
        factory = RequestFactory()
        request = factory.get(path) if data is None else factory.post(path, data)
        request.user = user or self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request._messages = FallbackStorage(request)
        return request

    def numbered(self):
        """Names in ``+bb`` order, after checking the stored orders are 1 to N."""
        rows = list(Board.objects.values_list("name", "order"))
        self.assertEqual([order for _, order in rows], list(range(1, len(rows) + 1)))
        return [name for name, _ in rows]

    def refused(self, text, field, operation, *args, **kwargs):
        with self.assertRaises(BoardError) as caught:
            operation(*args, **kwargs)
        self.assertIn(text, str(caught.exception))
        self.assertEqual(caught.exception.field, field)


class TestBoardNames(BoardFixture, EvenniaTest):
    def test_unusable_names_are_refused_on_create_and_rename(self):
        board = self.board("General")
        for name, text in (
            ("", "Give the board a name."),
            ("  \t ", "Give the board a name."),
            ("x" * 101, "Board names can be up to 100 characters."),
            ("12", "can't be only digits"),
            ("²", "can't be only digits"),
            ("News/Old", "can't contain / or ="),
            ("a=b", "can't contain / or ="),
            ("|rNews|n", "can't contain | or unprintable"),
            ("New\x07s", "can't contain | or unprintable"),
            ("New\u200bs", "can't contain | or unprintable"),
        ):
            with self.subTest(name=name):
                self.refused(text, "name", create_board, name)
                self.refused(text, "name", update_board, board, {"name": name})
        self.assertEqual(list(Board.objects.values_list("name", flat=True)), ["General"])

    def test_duplicates_are_refused_without_regard_to_case(self):
        self.board("Élan")
        other = self.board("Other", order=1)
        # SQLite's iexact would miss the accented letter.
        for name in ("Élan", "élan", " ÉLAN "):
            with self.subTest(name=name):
                text = "There's already a board called Élan."
                self.refused(text, "name", create_board, name)
                self.refused(text, "name", update_board, other, {"name": name})
        self.assertEqual(Board.objects.count(), 2)

    def test_the_database_constraint_reads_as_a_duplicate(self):
        self.board("News")
        other = self.board("Other", order=1)
        with patch.object(services, "_check_name"):
            self.refused("already a board called News", "name", create_board, "News")
            self.refused(
                "already a board called News", "name", update_board, other, {"name": "News"}
            )

    def test_other_database_refusals_are_not_called_duplicates(self):
        board = self.board("News")
        for operation, args, kwargs in (
            (update_board, (board, {"is_read_only": None}), {}),
            (update_board, (board, {"name": "New", "is_read_only": None}), {}),
            (create_board, ("Other",), {"is_read_only": None}),
        ):
            with self.subTest(args=args), self.assertRaises(IntegrityError):
                operation(*args, **kwargs)
        self.assertEqual(list(Board.objects.values_list("name", flat=True)), ["News"])

    def test_unknown_values_are_an_error(self):
        board = self.board("General", 1)
        for operation in (update_board, services.validate):
            with (
                self.subTest(operation=operation.__name__),
                self.assertRaisesMessage(TypeError, "Not a board value: order."),
            ):
                operation(board, {"order": 1, "name": "New"})
        self.assertEqual(Board.objects.get().name, "General")

    def test_spaces_collapse_and_a_board_can_change_its_own_case(self):
        board = create_board("  Town   Crier ")
        self.assertEqual(board.name, "Town Crier")
        change = update_board(board, {"name": "TOWN CRIER"})
        self.assertEqual((change.board.name, change.changed), ("TOWN CRIER", ("name",)))

    def test_an_old_unusable_name_does_not_block_other_edits(self):
        self.board("news")
        for name in ("News", "2024", "Old/News", "Old  News"):
            with self.subTest(name=name):
                board = self.board(name, order=1)
                change = update_board(board, {"name": name, "description": "Kept"})
                self.assertEqual(change.changed, ("description",))
                self.assertEqual(Board.objects.get(pk=board.pk).name, name)

    def test_descriptions_are_trimmed_and_can_be_cleared(self):
        board = create_board("General", " One\r\ntwo \r\n")
        self.assertEqual(board.description, "One\ntwo")
        update_board(board, {"description": ""})
        board.refresh_from_db()
        self.assertEqual(board.description, "")

    def test_a_deleted_board_is_refused(self):
        board = self.board("General")
        Board.objects.all().delete()
        board.pk = 999
        self.refused("That board no longer exists.", None, update_board, board, {"name": "New"})


class TestBoardOrder(BoardFixture, EvenniaTest):
    def test_moving_numbers_every_board_even_from_shared_orders(self):
        for orders in ((0, 0, 0), (5, 9, 9), (1, 2, 3)):
            for position, expected in ((1, "CAB"), (2, "ACB"), (3, "ABC")):
                with self.subTest(orders=orders, position=position):
                    Board.objects.all().delete()
                    boards = [
                        self.board(name, order) for name, order in zip("ABC", orders, strict=True)
                    ]
                    update_board(boards[2], {"position": position})
                    # Already third: nothing to save, so shared orders stay.
                    if position == 3:
                        self.assertEqual("".join(b.name for b in Board.objects.all()), "ABC")
                    else:
                        self.assertEqual("".join(self.numbered()), expected)

    def test_moving_down_lands_on_the_number_asked_for(self):
        first, *_ = [self.board(name) for name in "ABCD"]
        change = update_board(first, {"position": 3})
        self.assertEqual(self.numbered(), ["B", "C", "A", "D"])
        self.assertEqual(change.board.order, 3)
        self.assertEqual(board_position(first), 3)

    def test_renaming_a_tied_board_keeps_every_number(self):
        first, *_ = [self.board(name) for name in "ABC"]
        update_board(first, {"name": "Z"})
        self.assertEqual(self.numbered(), ["Z", "B", "C"])

    def test_rename_and_move_together(self):
        first, *_ = [self.board(name) for name in "ABC"]
        change = update_board(first, {"name": "Z", "position": 2})
        self.assertEqual(self.numbered(), ["B", "Z", "C"])
        self.assertEqual(change.changed, ("name", "position"))

    def test_new_boards_go_last_or_where_asked(self):
        self.board("A")
        self.board("B")
        self.assertEqual(create_board("0 last").order, 3)
        self.assertEqual(create_board("Second", position=2).order, 2)
        create_board("Fifth", position=5)
        self.assertEqual(self.numbered(), ["A", "Second", "B", "0 last", "Fifth"])

    def test_positions_outside_the_list_are_refused_and_save_nothing(self):
        board = self.board("A", order=7)
        self.board("B", order=8)
        for position in (0, 3, -1, None):
            with self.subTest(position=position):
                self.refused(
                    "Choose a position from 1 to 2.",
                    "position",
                    update_board,
                    board,
                    {"name": "New", "position": position},
                )
        self.refused("from 1 to 3.", "position", create_board, "C", position=4)
        self.assertEqual(list(Board.objects.values_list("name", "order")), [("A", 7), ("B", 8)])

    def test_repeating_a_change_saves_nothing(self):
        first, _ = self.board("A"), self.board("B")
        values = {"name": "Z", "description": "Text", "is_read_only": True, "position": 2}
        self.assertEqual(set(update_board(first, values).changed), set(values))
        with patch.object(services, "_renumber") as renumber:
            self.assertEqual(update_board(first, values).changed, ())
        renumber.assert_not_called()

    def test_an_altered_instance_is_read_again(self):
        first, second = self.board("A", 1), self.board("B", 2)
        update_board(second, {"position": 1})
        first.name, first.description = "Never saved", "Never saved"
        change = update_board(first, {"is_read_only": True})
        self.assertEqual(change.board.name, "A")
        self.assertEqual(change.board.description, "")
        self.assertEqual(self.numbered(), ["B", "A"])

    def test_the_api_lists_tied_boards_in_bb_order(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_boards.api.views import BoardViewSet

        for name in "CAB":
            self.board(name)
        request = APIRequestFactory().get("/api/boards/boards/")
        force_authenticate(request, user=self.account)
        response = BoardViewSet.as_view({"get": "list"})(request)
        self.assertEqual([row["name"] for row in response.data["results"]], ["A", "B", "C"])


class TestTypeChange(BoardFixture, EvenniaTest):
    def setUp(self):
        super().setUp()
        self.general = self.board("General", 1)

    def change(self, target=IC, board=None, account=None, token="", **values):
        return update_board(
            board or self.general,
            {"board_type": target, **values},
            account_id=(account or self.account).pk,
            token=token,
        )

    def preview(self, *args, **kwargs):
        with self.assertRaises(TypeChangeUnconfirmed) as caught:
            self.change(*args, **kwargs)
        return caught.exception

    def saved_type(self, board=None):
        return Board.objects.get(pk=(board or self.general).pk).board_type

    def test_no_recent_posts_applies_at_once(self):
        self.post(self.general, days_ago=8)
        self.post(self.general).archive()
        self.assertEqual(self.change().changed, ("board_type",))
        self.assertEqual(self.saved_type(), IC)

    def test_recent_posts_wait_for_the_token(self):
        self.post(self.general)
        self.post(self.general, days_ago=6)
        preview = self.preview(name="Renamed")
        self.assertEqual((preview.count, preview.target, preview.stale), (2, IC, False))
        self.assertIn("Changing General from OOC to IC needs confirming.", str(preview))
        self.assertIn("2 posts from the past 7 days", str(preview))
        self.assertIn("they become eligible", str(preview))
        self.general.refresh_from_db()
        self.assertEqual((self.general.name, self.general.board_type), ("General", OOC))
        self.assertEqual(token_target(preview.token), IC)
        self.change(name="Renamed", token=preview.token)
        self.general.refresh_from_db()
        self.assertEqual((self.general.name, self.general.board_type), ("Renamed", IC))

    def test_preview_wording_for_one_post_and_for_leaving_ic(self):
        self.post(self.general)
        text = str(self.preview())
        self.assertIn("It has 1 post from", text)
        self.assertIn("it becomes eligible", text)
        Board.objects.update(board_type=IC)
        self.assertIn("from IC to OOC", str(self.preview(OOC)))
        self.post(self.general)
        self.assertIn("any not yet paid won't be.", str(self.preview(OOC)))

    def test_other_problems_are_reported_before_the_preview(self):
        self.post(self.general)
        self.refused("Give the board a name.", "name", self.change, name="")
        self.refused("Choose ic or ooc.", "board_type", self.change, "both")

    def test_replaying_a_used_token_changes_nothing(self):
        self.post(self.general)
        token = self.preview().token
        self.change(token=token)
        self.assertEqual(self.change(token=token).changed, ())
        self.assertEqual(self.saved_type(), IC)

    def test_a_new_post_makes_the_token_stale(self):
        self.post(self.general)
        token = self.preview().token
        self.post(self.general)
        again = self.preview(token=token)
        self.assertEqual((again.count, again.stale), (2, True))
        self.assertEqual(self.saved_type(), OOC)
        self.change(token=again.token)
        self.assertEqual(self.saved_type(), IC)

    def test_a_token_still_applies_when_its_posts_are_gone(self):
        post = self.post(self.general)
        token = self.preview().token
        post.archive()
        self.change(token=token)
        self.assertEqual(self.saved_type(), IC)

    def test_a_token_is_only_for_its_board_and_account(self):
        self.post(self.general)
        quiet = self.board("Quiet", 2)
        token = self.preview().token
        text = "That token is for a different change."
        # Quiet has no recent posts, so without the token it would just apply.
        self.refused(text, "board_type", self.change, board=quiet, token=token)
        self.refused(text, "board_type", self.change, account=self.account2, token=token)
        self.assertEqual((self.saved_type(), self.saved_type(quiet)), (OOC, OOC))
        # A token to IC doesn't confirm a change to OOC on the same board.
        Board.objects.filter(pk=self.general.pk).update(board_type=IC)
        self.refused(text, "board_type", self.change, OOC, token=token)
        self.assertEqual(self.saved_type(), IC)
        Board.objects.filter(pk=quiet.pk).update(board_type=IC)
        self.refused(text, "board_type", self.change, OOC, board=quiet, token=token)
        self.assertEqual(self.saved_type(quiet), IC)

    def test_bad_and_expired_tokens_count_as_none(self):
        self.post(self.general)
        with patch.object(signing.time, "time", return_value=signing.time.time() - 901):
            expired = self.preview().token
        for token in (expired, "not:a:token", "junk"):
            with self.subTest(token=token):
                self.refused(
                    "That token is invalid or has expired.", "board_type", token_target, token
                )
                self.assertFalse(self.preview(token=token).stale)
        self.assertEqual(self.saved_type(), OOC)
        Post.all_objects.all().delete()
        self.change(token="junk")
        self.assertEqual(self.saved_type(), IC)

    def test_preview_does_not_need_xp(self):
        self.post(self.general)
        with patch.dict("sys.modules", {"evennia_xp": None}):
            self.assertIn("If this game awards XP for IC posts", str(self.preview()))


class CommandFixture(BoardFixture):
    """Run ``+bb`` and follow what a preview says to type."""

    def bb(self, args, expected=None, caller=None):
        return self.call(CmdBoard(), args, expected, caller=caller or self.char1)

    def unstaff(self):
        for account in (self.account, self.account2):
            account.permissions.clear()
            account.is_superuser = False
            account.save()
        self.char1.permissions.clear()

    def confirm_line(self, output):
        """The ``+bb`` arguments a preview says to repeat."""
        return re.search(r"To confirm: \+bb(/\w+ .+)", output).group(1)


class TestBoardCommands(CommandFixture, EvenniaCommandTest):
    def test_staff_create_and_edit_a_board(self):
        self.bb("/create News=What's new", "Created News as board 1. It's an OOC board")
        self.bb("/create Rumours=", "Created Rumours as board 2.")
        self.bb("/name news=Town News", "Renamed News to Town News.")
        self.bb("/desc 1=Read all about it", "Updated the description of Town News.")
        self.bb("/type 1=IC", "Town News is now an IC board.")
        self.bb("/readonly 1=ON", "Town News is now read-only. Only staff can post on it.")
        self.bb("/order 1=2", "Town News is now board 2.")
        self.assertEqual(self.numbered(), ["Rumours", "Town News"])
        board = Board.objects.get(name="Town News")
        self.assertEqual(
            (board.description, board.board_type, board.is_read_only),
            ("Read all about it", IC, True),
        )
        self.assertIn("2.       Town News [IC] [read-only]", self.bb(""))
        # The same again changes nothing and says so.
        self.bb("/name 2=Town News", "Town News already has that name.")
        self.bb("/desc 2=Read all about it", "Town News already has that description.")
        self.bb("/type 2=ic", "Town News is already an IC board.")
        self.bb("/readonly 2=on", "Town News is already read-only.")
        self.bb("/order 2=2", "Town News is already board 2.")
        self.bb("/desc 2=", "Cleared the description of Town News.")
        self.bb("/readonly 2=off", "Players can now post on Town News.")
        self.bb("/readonly 2=off", "Players can already post on Town News.")

    def test_an_account_with_no_character_can_manage_boards(self):
        self.bb("/create News=", "Created News as board 1.", caller=self.account)
        self.bb("/order News=1", "News is already board 1.", caller=self.account)
        self.post(Board.objects.get())
        preview = self.bb("/type News=ic", caller=self.account)
        # Same person, now in character.
        self.bb(self.confirm_line(preview), "News is now an IC board.")

    def test_non_staff_are_refused_before_any_lookup(self):
        self.board("General", 1)
        self.unstaff()
        with patch("evennia_boards.commands._lookup_board") as lookup:
            for args in (
                "/create News=Text",
                "/name General=News",
                "/desc General=Text",
                "/type General=ic",
                "/order General=1",
                "/readonly General=on",
                "/create",
            ):
                with self.subTest(args=args):
                    self.bb(args, "Only staff can manage boards.")
        lookup.assert_not_called()
        board = Board.objects.get()
        self.assertEqual(
            (board.name, board.board_type, board.is_read_only), ("General", OOC, False)
        )

    def test_usage_and_refusals(self):
        self.board("General", 1)
        self.board("Other", 2)
        for args, expected in (
            ("/create", "Usage: +bb/create <name>=<description>"),
            ("/create News", "Usage: +bb/create <name>=<description>"),
            ("/create general=Again", "There's already a board called General."),
            ("/name", "Usage: +bb/name <board>=<name>"),
            ("/name =News", "Usage: +bb/name <board>=<name>"),
            ("/name Other=GENERAL", "There's already a board called General."),
            ("/name Other=", "Give the board a name."),
            ("/desc General", "Usage: +bb/desc <board>=<description>"),
            ("/type General=both", "Choose ic or ooc."),
            ("/type General=", "Choose ic or ooc."),
            ("/type General=bad:token", "That token is invalid or has expired."),
            ("/order General=first", "Choose a position from 1 to 2."),
            ("/order General=3", "Choose a position from 1 to 2."),
            ("/readonly General=maybe", "Choose on or off."),
            ("/desc Nowhere=Text", "No board named 'Nowhere'."),
        ):
            with self.subTest(args=args):
                self.bb(args, expected)
        self.assertEqual(self.numbered(), ["General", "Other"])

    def test_a_board_deleted_after_lookup_is_refused(self):
        board = self.board("General", 1)
        Board.objects.filter(pk=board.pk).delete()
        with patch("evennia_boards.commands._lookup_board", return_value=(board, None)):
            self.bb("/name General=News", "That board no longer exists.")

    def test_type_change_previews_then_confirms(self):
        board = self.board("Town News", 1)
        self.post(board)
        preview = self.bb("/type 1=ic")
        self.assertIn("It has 1 post from the past 7 days", preview)
        self.assertIn("Nothing has changed yet.", preview)
        self.assertIn("The token lasts 15 minutes.", preview)
        board.refresh_from_db()
        self.assertEqual(board.board_type, OOC)
        self.post(board)
        again = self.bb(self.confirm_line(preview))
        self.assertIn("The number of recent posts changed, so nothing was changed.", again)
        board.refresh_from_db()
        self.assertEqual(board.board_type, OOC)
        # The number now means another board, which has no recent posts.
        create_board("First", position=1)
        self.bb(self.confirm_line(again), "That token is for a different change.")
        self.assertFalse(Board.objects.filter(board_type=IC).exists())
        update_board(board, {"position": 1})
        self.bb(self.confirm_line(again), "Town News is now an IC board.")
        self.bb(self.confirm_line(again), "Town News is already an IC board.")

    def test_another_staff_account_cannot_confirm_a_type_change(self):
        board = self.board("General", 1)
        self.post(board)
        line = self.confirm_line(self.bb("/type General=ic"))
        self.account2.permissions.add("Builder")
        self.bb(line, "That token is for a different change.", caller=self.account2)
        board.refresh_from_db()
        self.assertEqual(board.board_type, OOC)

    def test_empty_list_tells_staff_how_to_add_a_board(self):
        text = "No bulletin boards configured."
        self.assertEqual(self.bb(""), f"{text} Add one with +bb/create <name>=<description>.")
        self.unstaff()
        self.assertEqual(self.bb(""), text)

    def test_digits_python_cannot_convert_are_not_numbers(self):
        self.board("General", 1)
        for digits in ("²", "9" * 4400):
            with self.subTest(length=len(digits)):
                self.bb(digits, f"No board named '{digits}'.")
                self.bb(f"General/{digits}", "Post number must be an integer.")
                self.bb(f"/order General={digits}", "Choose a position from 1 to 1.")

    def test_accented_names_match_in_any_case(self):
        self.board("General", 1)
        board = self.board("Élan", 2)
        self.post(board)
        for name in ("Élan", "élan", "ÉLAN"):
            with self.subTest(name=name):
                self.assertIn("Board: Élan", self.bb(name))
                self.assertIn("Post #1", self.bb(f"{name}/1"))
        self.bb("élans", "No board named 'élans'.")

    def test_names_differing_only_by_case_point_to_the_number(self):
        self.board("News", 1)
        self.board("news", 2)
        self.bb("NEWS", "Multiple boards match 'NEWS'. Use the board's number instead.")
        self.bb("/name 2=Old news", "Renamed news to Old news.")

    def test_wq_on_a_board_now_read_only_returns_the_text(self):
        board = self.board("General", 1)
        post = self.post(board)
        self.unstaff()
        for args in ("/post General=Draft", f"/reply General/{post.post_number}"):
            with self.subTest(args=args):
                update_board(board, {"is_read_only": False})
                self.bb(args)
                self.char1.ndb._eveditor.update_buffer("A long |rdraft|n.")
                update_board(board, {"is_read_only": True})
                output = self.call(CmdEditorGroup(), "", raw_string=":wq")
                self.assertIn(
                    "General is read-only. Only staff can post on it. "
                    "Your text was not posted:\nA long |rdraft|n.",
                    output,
                )
                self.assertEqual(Post.all_objects.count(), 1)
                self.assertFalse(self.char1.attributes.has("boards_editor_context"))


class PageFixture(BoardFixture):
    """Open pages through the URLconf and send their forms as a browser would."""

    def visit(self, path, user=None, data=None):
        """Request a page through the URLconf and render it."""
        request = self.request(path, user, data)
        match = resolve(path)
        response = match.func(request, *match.args, **match.kwargs)
        if hasattr(response, "render"):
            response.render()
        response.messages = [str(message) for message in get_messages(request)]
        return response

    def page(self, path, user=None):
        return self.visit(path, user).content.decode()

    def fill(self, html, **changes):
        """The values on a page's form, with some changed. None unticks a box."""
        data = FormValues(html).values
        for name, value in changes.items():
            data.pop(name, None)
            if value is not None:
                data[name] = value
        return data

    def submit(self, path, html=None, user=None, **changes):
        return self.visit(path, user, self.fill(html or self.page(path), **changes))


@override_settings(ROOT_URLCONF=__name__)
class TestBoardManagePages(PageFixture, EvenniaTest):
    """The website's New board and Edit board, used by staff with no character."""

    def setUp(self):
        super().setUp()
        self.char1.delete()
        self.new_url = reverse("evennia_boards:board-create")
        self.player = self.account2
        self.player.permissions.clear()

    def edit_url(self, board):
        return reverse("evennia_boards:board-edit", args=[board.pk])

    def test_actions_show_only_for_staff_with_and_without_boards(self):
        list_url = reverse("evennia_boards:board-list")
        self.assertIn(f'href="{self.new_url}"', self.page(list_url))
        self.assertIn("Add one with New board, or <code>+bb/create", self.page(list_url))
        board = self.board("General", 1)
        board_url = reverse("evennia_boards:board-detail", args=[board.pk])
        self.assertIn(f'href="{self.new_url}"', self.page(list_url))
        self.assertIn(f'href="{self.edit_url(board)}"', self.page(board_url))
        for user in (self.player, AnonymousUser()):
            with self.subTest(user=user):
                self.assertNotIn("New board", self.page(list_url, user))
                self.assertNotIn("Edit board", self.page(board_url, user))
        Board.objects.all().delete()
        empty = self.page(list_url, self.player)
        self.assertIn("No bulletin boards have been configured.</p>", empty)
        self.assertNotIn("New board", empty)

    def test_players_and_visitors_cannot_open_or_post_either_form(self):
        board = self.board("General", 1)
        for path in (self.new_url, self.edit_url(board)):
            data = self.fill(self.page(path), name="Taken over")
            for method_data in (None, data):
                with self.subTest(path=path, posted=bool(method_data)):
                    with self.assertRaisesMessage(PermissionDenied, "Only staff can manage boards"):
                        self.visit(path, self.player, method_data)
                    response = self.visit(path, AnonymousUser(), method_data)
                    self.assertEqual(response.status_code, 302)
                    self.assertIn("/accounts/login/", response["Location"])
        self.assertEqual(list(Board.objects.values_list("name", flat=True)), ["General"])

    def test_forms_render_labels_and_are_not_cached(self):
        response = self.visit(self.new_url)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        html = response.content.decode()
        for text in ("New board", "Only staff can post", "Number in +bb", "Leave blank to put it"):
            self.assertIn(text, html)
        board = self.board("General", 1, description="Chat")
        html = self.page(self.edit_url(board))
        self.assertIn("Edit General", html)
        self.assertNotIn("Leave blank", html)
        values = FormValues(html).values
        self.assertEqual(
            (values["name"], values["description"], values["board_type"], values["position"]),
            ("General", "Chat", "ooc", "1"),
        )

    def test_create_puts_the_board_last_or_where_asked(self):
        self.board("General", 0)
        response = self.submit(self.new_url, name="News", is_read_only="on", board_type="ic")
        news = Board.objects.get(name="News")
        self.assertEqual(
            response["Location"], reverse("evennia_boards:board-detail", args=[news.pk])
        )
        self.assertEqual(response.messages, ["Created News."])
        self.assertEqual((news.board_type, news.is_read_only, news.order), (IC, True, 2))
        self.submit(self.new_url, name="First", position="1")
        self.assertEqual(self.numbered(), ["First", "General", "News"])

    def test_sending_the_create_form_twice_makes_one_board(self):
        html = self.page(self.new_url)
        self.submit(self.new_url, html, name="News")
        response = self.submit(self.new_url, html, name="News")
        self.assertEqual(response.status_code, 200)
        self.assertIn("There&#x27;s already a board called News.", response.content.decode())
        self.assertEqual(Board.objects.count(), 1)

    def test_edit_saves_every_field_and_can_clear_them(self):
        self.board("Other", 1)
        board = self.board("General", 2, description="Chat", is_read_only=True)
        path = self.edit_url(board)
        response = self.submit(
            path, name="Chat", description="", is_read_only=None, position="1", board_type="ic"
        )
        self.assertEqual(response.messages, ["Saved Chat."])
        board.refresh_from_db()
        self.assertEqual(
            (board.name, board.description, board.is_read_only, board.board_type),
            ("Chat", "", False, IC),
        )
        self.assertEqual(self.numbered(), ["Chat", "Other"])
        self.assertEqual(self.submit(path).messages, ["No changes to save."])

    def test_a_refused_value_saves_nothing(self):
        board = self.board("General", 1)
        for changes, text in (
            ({"name": "New", "position": "9"}, "Choose a position from 1 to 1."),
            ({"name": "New", "position": ""}, "This field is required."),
            ({"name": "", "description": "New"}, "Give the board a name."),
            ({"name": "x" * 101}, "Board names can be up to 100 characters."),
            ({"name": "a/b", "description": "New"}, "contain / or ="),
        ):
            with self.subTest(changes=changes):
                response = self.submit(self.edit_url(board), **changes)
                self.assertIn(text, response.content.decode())
                board.refresh_from_db()
                self.assertEqual((board.name, board.description), ("General", ""))

    def test_an_old_page_keeps_what_others_changed_since(self):
        board = self.board("General", 1)
        self.board("Other", 2)
        path = self.edit_url(board)
        html = self.page(path)
        update_board(board, {"position": 2, "name": "Chat", "is_read_only": True})
        self.submit(path, html, description="Mine")
        self.assertEqual(self.numbered(), ["Other", "Chat"])
        board.refresh_from_db()
        self.assertEqual((board.description, board.is_read_only), ("Mine", True))

    def test_a_deleted_board_is_not_found(self):
        board = self.board("General", 1)
        path = self.edit_url(board)
        html = self.page(path)
        board.delete()
        with self.assertRaises(Http404):
            self.submit(path, html, name="New")

    def test_type_change_with_recent_posts_needs_the_confirm_step(self):
        board = self.board("General", 1)
        self.post(board)
        path = self.edit_url(board)
        response = self.submit(path, name="Tales", board_type="ic")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Changing General from OOC to IC needs confirming.", html)
        self.assertIn("Nothing has been saved yet.", html)
        self.assertIn("Change type and save", html)
        board.refresh_from_db()
        self.assertEqual((board.name, board.board_type), ("General", OOC))

        self.post(board)
        html = self.submit(path, html).content.decode()
        self.assertIn("The number of recent posts changed", html)
        board.refresh_from_db()
        self.assertEqual((board.name, board.board_type), ("General", OOC))

        self.assertEqual(self.submit(path, html).messages, ["Saved Tales."])
        board.refresh_from_db()
        self.assertEqual((board.name, board.board_type), ("Tales", IC))

    def test_another_staff_account_cannot_confirm_a_type_change(self):
        board = self.board("General", 1)
        self.post(board)
        path = self.edit_url(board)
        html = self.submit(path, board_type="ic").content.decode()
        self.player.permissions.add("Builder")
        response = self.submit(path, html, user=self.player)
        self.assertIn("That token is for a different change.", response.content.decode())
        board.refresh_from_db()
        self.assertEqual(board.board_type, OOC)

    def test_a_bad_token_previews_again_and_setting_the_type_back_ignores_it(self):
        board = self.board("General", 1)
        self.post(board)
        path = self.edit_url(board)
        html = self.submit(path, name="Tales", board_type="ic").content.decode()
        again = self.submit(path, html, type_token="junk").content.decode()
        self.assertIn("Change type and save", again)
        self.assertNotIn("The number of recent posts changed", again)
        self.assertNotIn('value="junk"', again)
        self.submit(path, again, board_type="ooc")
        board.refresh_from_db()
        self.assertEqual((board.name, board.board_type), ("Tales", OOC))


@override_settings(ROOT_URLCONF=__name__)
class TestBoardAdmin(BoardFixture, EvenniaTest):
    def setUp(self):
        super().setUp()
        self.admin = admin.site._registry[Board]
        self.account.is_staff = self.account.is_superuser = True
        self.account.save()

    def visit(self, board=None, user=None, data=None):
        request = self.request("/admin/", user, data)
        # The admin applies its own CSRF decorator.
        request._dont_enforce_csrf_checks = True
        object_id = str(board.pk) if board else None
        response = self.admin.changeform_view(request, object_id)
        if hasattr(response, "render"):
            response.render()
        return response

    def submit(self, board=None, **changes):
        data = FormValues(self.visit(board).content.decode()).values
        data.update(changes)
        return self.visit(board, data={**data, "_save": "Save"})

    def test_add_edit_and_move_go_through_the_service(self):
        self.board("A", 0)
        self.board("B", 0)
        self.assertEqual(self.submit(name="  Tales ", board_type="ic").status_code, 302)
        self.assertEqual(self.submit(name="Early", order="1").status_code, 302)
        self.assertEqual(self.submit(name="Late", order="").status_code, 302)
        self.assertEqual(self.numbered(), ["Early", "A", "B", "Tales", "Late"])
        tales = Board.objects.get(name="Tales")
        self.assertEqual(tales.board_type, IC)
        self.assertEqual(self.submit(tales, name="Epics", order="2").status_code, 302)
        self.assertEqual(self.numbered(), ["Early", "Epics", "A", "B", "Late"])

    def test_values_prefilled_from_the_add_link_are_saved(self):
        request = self.request("/admin/?name=Tales&description=Stories&board_type=ic")
        page = self.admin.changeform_view(request)
        page.render()
        data = FormValues(page.content.decode()).values
        self.assertEqual(self.visit(data={**data, "_save": "Save"}).status_code, 302)
        board = Board.objects.get()
        self.assertEqual(
            (board.name, board.description, board.board_type), ("Tales", "Stories", IC)
        )

    def test_the_shown_number_is_the_bb_position(self):
        self.board("A", 5, board_type=IC)
        board = self.board("B", 5)
        values = FormValues(self.visit(board).content.decode()).values
        self.assertEqual(values["order"], "2")
        request = self.request("/admin/?board_type__exact=ooc")
        response = self.admin.changelist_view(request)
        response.render()
        self.assertIn('<td class="field-number">2</td>', response.content.decode())

    def test_type_is_read_only_on_an_existing_board(self):
        board = self.board("General", 1)
        html = self.visit(board).content.decode()
        self.assertNotIn('name="board_type"', html)
        self.assertIn("To change it later, use +bb/type", html)
        self.submit(board, board_type="ic", description="New")
        board.refresh_from_db()
        self.assertEqual((board.board_type, board.description), (OOC, "New"))

    def test_refused_values_are_shown_once_and_save_nothing(self):
        board = self.board("General", 1)
        self.board("News", 2)
        for target, changes, text in (
            (board, {"order": ""}, "This field is required."),
            (board, {"order": "3"}, "Choose a position from 1 to 2."),
            (board, {"name": ""}, "Give the board a name."),
            (board, {"name": "x" * 101}, "Board names can be up to 100 characters."),
            (board, {"name": "news"}, "There&#x27;s already a board called News."),
            (board, {"name": "News"}, "There&#x27;s already a board called News."),
            (None, {"name": ""}, "Give the board a name."),
            (None, {"name": "x" * 101}, "Board names can be up to 100 characters."),
            (None, {"name": "News"}, "There&#x27;s already a board called News."),
        ):
            with self.subTest(board=target, changes=changes):
                response = self.submit(target, description="New", **changes)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertEqual(html.count(text), 1)
                self.assertEqual(html.count('class="errorlist"'), 1)
        rows = list(Board.objects.values_list("name", "description", "order"))
        self.assertEqual(rows, [("General", "", 1), ("News", "", 2)])

    def test_view_permission_alone_opens_the_page(self):
        board = self.board("General", 1)
        viewer = self.account2
        viewer.is_staff = True
        viewer.save()
        viewer.user_permissions.add(Permission.objects.get(codename="view_board"))
        response = self.visit(board, viewer)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('name="order"', response.content.decode())
