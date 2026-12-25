# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Archived boards: hidden from every list, closed to writes, and restorable.

Notices, XP and Social are optional, so nothing here imports them unless the
test needs them. Alerts are covered in ``test_notice_adapter``.
"""

import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from evennia.utils.eveditor import CmdEditorGroup
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest

from evennia_boards import services
from evennia_boards.commands import CmdBoard
from evennia_boards.models import (
    Board,
    BoardArchived,
    BoardReadMark,
    Post,
    PostReadReceipt,
    PostVersion,
    Subscription,
)
from evennia_boards.presentation import catch_up, commit_rendered_state
from evennia_boards.services import (
    archive_board,
    archive_token,
    board_position,
    check_archive_token,
    create_board,
    restore_board,
    update_board,
)
from evennia_boards.test_board_management import CommandFixture, FormValues, PageFixture
from evennia_boards.test_reading import urlpatterns as urlpatterns
from evennia_boards.urls import urlpatterns as board_routes

ARCHIVE_FIELDS = ("is_archived", "archived_at", "archived_by", "archived_by_name")


def stored(board, *fields):
    """Read *fields* of a board from the database, archived or not."""
    return Board.all_objects.values_list(*fields).get(pk=board.pk)


class TestArchiveService(PageFixture, EvenniaTest):
    def test_archive_closes_the_gap_and_restore_goes_last(self):
        first, *_ = [self.board(name) for name in "ABC"]
        archive_board(first)
        self.assertEqual(self.numbered(), ["B", "C"])
        self.assertIsNone(board_position(first))
        restored = restore_board(first)
        self.assertEqual(restored.order, 3)
        self.assertEqual(self.numbered(), ["B", "C", "A"])

    def test_the_model_methods_renumber_too(self):
        first, _ = self.board("A"), self.board("B")
        first.archive(editor=self.char1)
        self.assertTrue(first.is_archived)
        self.assertEqual(self.numbered(), ["B"])
        first.unarchive()
        self.assertEqual((first.is_archived, first.order), (False, 2))
        self.assertEqual(self.numbered(), ["B", "A"])

    def test_repeating_either_is_refused_and_changes_nothing(self):
        first, _ = self.board("A"), self.board("B")
        self.refused("A isn't archived.", None, restore_board, first)
        archive_board(first, self.char1)
        before = stored(first, *ARCHIVE_FIELDS)
        with patch.object(services, "_renumber") as renumber:
            self.refused("A is already archived.", None, archive_board, first, self.char2)
        renumber.assert_not_called()
        self.assertEqual(stored(first, *ARCHIVE_FIELDS), before)
        restore_board(first)
        update_board(first, {"position": 1})
        self.refused("A isn't archived.", None, restore_board, first)
        self.assertEqual(self.numbered(), ["A", "B"])

    def test_a_deleted_board_is_refused(self):
        board = self.board("A")
        Board.objects.all().delete()
        board.pk = 999
        for operation in (archive_board, restore_board):
            self.refused("That board no longer exists.", None, operation, board)

    def test_who_archived_it(self):
        board = self.board("A")
        for editor, expected in (
            (self.char1, (self.char1.pk, self.char1.key)),
            (self.account, (None, self.account.key)),
            (None, (None, "System")),
        ):
            with self.subTest(editor=editor):
                archive_board(board, editor)
                self.assertEqual(stored(board, "archived_by", "archived_by_name"), expected)
                restore_board(board)
                self.assertEqual(stored(board, *ARCHIVE_FIELDS), (False, None, None, ""))

    def test_the_name_stays_taken(self):
        board, other = self.board("Élan"), self.board("Other")
        archive_board(board)
        text = "There's already an archived board called Élan."
        for name in ("Élan", "élan"):
            with self.subTest(name=name):
                self.refused(text, "name", create_board, name)
                self.refused(text, "name", update_board, other, {"name": name})
        with patch.object(services, "_check_name"):
            self.refused(text, "name", create_board, "Élan")
        self.assertEqual(Board.all_objects.count(), 2)

    def test_an_archived_board_cannot_be_changed(self):
        board = self.board("A")
        archive_board(board)
        for operation in (update_board, services.validate):
            self.refused(
                "A is archived. Restore it before changing it.",
                None,
                operation,
                board,
                {"name": "New"},
            )
        self.assertEqual(stored(board, "name"), ("A",))

    def test_a_restore_that_fails_partway_changes_nothing(self):
        board = self.board("A")
        archive_board(board)
        for name in "BC":
            self.board(name)  # Both have order 0, so a restore renumbers them.
        with (
            patch.object(Board, "save", side_effect=RuntimeError("stop")),
            self.assertRaisesMessage(RuntimeError, "stop"),
        ):
            restore_board(board)
        self.assertTrue(stored(board, "is_archived")[0])
        self.assertEqual(list(Board.objects.values_list("order", flat=True)), [0, 0])

    def test_nobody_can_write_to_an_archived_board(self):
        board = self.board("A")
        post = self.post(board)
        archive_board(board)
        for operation in (
            lambda: Post.create_post(board, self.char1, "Title", "Body"),
            lambda: Post.create_post(board, None, "Title", "Body"),
            lambda: Post.create_post(board, self.char1, "Re", "Body", parent_post=post),
            lambda: post.edit(self.char1, "New", title="New"),
            lambda: Subscription.objects.get_or_create(account=self.account, board=board),
            lambda: Subscription.objects.create(
                account=self.account, board=board, inbox_start_post_id=0
            ),
        ):
            with self.assertRaisesMessage(BoardArchived, "This board is archived.") as caught:
                operation()
            self.assertEqual(caught.exception.board, board)
        self.assertEqual(Post.all_objects.values_list("title", "content").get(), ("Title", "Body"))
        self.assertFalse(PostVersion.objects.exists())
        self.assertFalse(Subscription.objects.exists())

    def test_a_new_subscription_keeps_the_cursor_it_was_given(self):
        board = self.board("A")
        self.post(board)
        Subscription.objects.create(account=self.account, board=board, inbox_start_post_id=0)
        self.assertEqual(Subscription.objects.get().inbox_start_post_id, 0)

    def test_posts_subscription_and_read_state_come_back(self):
        board = self.board("A")
        account = self.account2
        subscription = Subscription.objects.create(
            account=account, board=board, last_notified_at=timezone.now() - timedelta(days=1)
        )
        posts = [self.post(board) for _ in range(4)]
        BoardReadMark.objects.create(account=account, board=board, post_number=1)
        commit_rendered_state(account, opened_ids=[posts[2].pk])

        def state():
            return [
                list(model.all_objects.order_by("pk").values())
                if model is Post
                else list(model.objects.order_by("pk").values())
                for model in (Post, Subscription, BoardReadMark, PostReadReceipt)
            ]

        before = state()
        self.assertEqual(subscription.unread_count(), 2)
        archive_board(board)
        self.assertEqual(subscription.unread_count(), 0)
        self.assertEqual(state(), before)
        restore_board(board)
        self.assertEqual(state(), before)
        self.assertEqual(subscription.unread_count(), 2)

    def test_tokens_are_for_one_board_account_and_change(self):
        board, other = self.board("A"), self.board("B")
        account_id = self.account.pk
        token = archive_token(board, account_id)
        check_archive_token(board, account_id, token)
        different = "That token is for a different change. Nothing was changed."
        self.refused(different, None, check_archive_token, other, account_id, token)
        self.refused(different, None, check_archive_token, board, self.account2.pk, token)
        self.post(board)
        with self.assertRaises(services.TypeChangeUnconfirmed) as preview:
            update_board(board, {"board_type": "ic"}, account_id=account_id)
        with patch.object(signing.time, "time", return_value=signing.time.time() - 901):
            expired = archive_token(board, account_id)
        for bad in (preview.exception.token, expired, "junk", "not:a:token"):
            with self.subTest(token=bad):
                self.refused(
                    "That token is invalid or has expired. Nothing was changed.",
                    None,
                    check_archive_token,
                    board,
                    account_id,
                    bad,
                )
        self.refused(
            "That token is invalid or has expired.", "board_type", services.token_target, token
        )

    def test_the_preview_counts_posts_that_are_not_archived(self):
        board = self.board("A")
        self.assertIn("hides it from +bb,", services.archive_text(board))
        self.assertIn("Links to it still work.", services.archive_text(board))
        post = self.post(board)
        self.assertIn("hides it and its 1 post from +bb,", services.archive_text(board))
        self.post(board)
        self.assertIn("hides it and its 2 posts from +bb,", services.archive_text(board))
        post.archive()
        self.assertIn("its 1 post from", services.archive_text(board))

    def test_ic_posts_still_earn_xp_and_are_still_swept(self):
        if not apps.is_installed("evennia_xp"):
            self.skipTest("Requires evennia-xp")
        from evennia_boards.integrations.xp import collect_cutscene_posts, sweep_cutscene_spam

        board = self.board("Tales", board_type="ic")
        posts = [Post.create_post(board, self.char1, "Title", "Body") for _ in range(3)]
        archive_board(board)
        now = timezone.now()
        with patch("evennia_xp.gating.resolve_xp_multiplier", return_value=Decimal("1.0")):
            awards = list(collect_cutscene_posts(now))
        self.assertEqual({award.source_ref_id for award in awards}, {post.pk for post in posts})
        sweep_cutscene_spam(now)
        self.assertEqual(Post.objects.filter(xp_flagged=True).count(), 3)


class TestArchiveCommands(CommandFixture, EvenniaCommandTest):
    def test_preview_then_confirm_then_restore(self):
        self.board("Other", 1)
        board = self.board("Town News", 2)
        self.post(board)
        preview = self.bb("/archive 2")
        for text in (
            "Archiving Town News hides it and its 1 post from +bb, the website's board list "
            "and notices. Nobody can post there until it's restored. Links to its posts "
            "still work.",
            "To archive one post instead: +bb/archive Town News/<post#>",
            "Nothing has changed yet. To confirm: +bb/archive 2=",
            "The token lasts 15 minutes.",
        ):
            self.assertIn(text, preview)
        self.assertEqual(self.numbered(), ["Other", "Town News"])
        self.bb(
            self.confirm_line(preview),
            "Archived Town News. Bring it back with +bb/restore Town News.",
        )
        self.assertEqual(self.numbered(), ["Other"])
        self.assertEqual(stored(board, "archived_by_name"), (self.char1.key,))
        self.bb("/archive town news", "Town News is already archived.")
        listing = self.bb("/restore")
        today = timezone.now().strftime("%Y-%m-%d")
        self.assertEqual(
            listing.splitlines(),
            [
                "Archived boards:",
                f"  Town News, archived {today} by {self.char1.key}",
                "Bring one back with +bb/restore <board>.",
            ],
        )
        self.bb("/restore TOWN NEWS", "Restored Town News as board 2.")
        self.bb("/restore Town News", "Town News isn't archived.")
        self.bb("/restore", "No archived boards.")
        self.bb("/restore Nowhere", "No archived board named 'Nowhere'.")

    def test_a_used_token_cannot_archive_twice_or_another_board(self):
        board = self.board("General", 1)
        self.board("Other", 2)
        by_number = self.confirm_line(self.bb("/archive 1"))
        by_name = self.confirm_line(self.bb("/archive General"))
        self.bb(by_name, "Archived General.")
        before = stored(board, *ARCHIVE_FIELDS)
        self.bb(by_name, "General is already archived.")
        self.assertEqual(stored(board, *ARCHIVE_FIELDS), before)
        # Board 1 is Other now.
        self.bb(by_number, "That token is for a different change. Nothing was changed.")
        self.assertEqual(self.numbered(), ["Other"])

    def test_refused_tokens_archive_nothing(self):
        self.board("General", 1)
        line = self.confirm_line(self.bb("/archive General"))
        self.account2.permissions.add("Builder")
        self.bb(line, "That token is for a different change.", caller=self.account2)
        self.bb(
            "/archive General=junk",
            "That token is invalid or has expired. Nothing was changed. "
            "Use +bb/archive <board> for a new one.",
        )
        self.assertIn("Nothing has changed yet.", self.bb("/archive General="))
        self.assertEqual(self.numbered(), ["General"])

    def test_a_forgotten_post_number_never_reaches_the_board(self):
        board = self.board("General", 1)
        self.post(board)
        token = archive_token(board, self.account.pk)
        self.bb("/archive General/", "Post number must be an integer.")
        self.bb(f"/archive General/={token}", "Post number must be an integer.")
        self.bb("/archive", "Usage: +bb/archive <board> or +bb/archive <board>/<post#>")
        self.bb(f"/archive ={token}", "Usage: +bb/archive <board>")
        self.assertEqual(self.numbered(), ["General"])
        self.assertEqual(Post.objects.count(), 1)

    def test_an_account_with_no_character_can_archive_boards_and_posts(self):
        board = self.board("General", 1)
        posts = [self.post(board) for _ in range(3)]
        self.bb("/archive General/1", "Post #1 on General archived.", caller=self.account)
        line = self.confirm_line(self.bb("/archive General", caller=self.account))
        self.bb(line, "Archived General.", caller=self.account)
        credit = (None, self.account.key)
        self.assertEqual(stored(board, "archived_by", "archived_by_name"), credit)
        # One post can still be archived there.
        self.bb("/archive General/2", "Post #2 on General archived.", caller=self.account)
        rows = Post.all_objects.values_list("archived_by", "archived_by_name")
        self.assertEqual([rows.get(pk=post.pk) for post in posts[:2]], [credit, credit])
        self.bb("/archive General/3", "Post #3 on General archived.")
        self.assertEqual(rows.get(pk=posts[2].pk), (self.char1.pk, self.char1.key))
        self.assertFalse(Post.objects.exists())
        self.bb("/restore General", "Restored General as board 1.", caller=self.account)

    def test_players_are_refused_before_any_lookup(self):
        board = self.board("General", 1)
        token = archive_token(board, self.account.pk)
        self.unstaff()
        with patch("evennia_boards.commands._lookup_board") as lookup:
            for args in ("/archive General", f"/archive General={token}", "/archive General/1"):
                self.bb(args, "Only staff can archive posts or boards.")
        lookup.assert_not_called()
        archive_board(board)
        for args in ("/restore", "/restore General"):
            self.bb(args, "Only staff can manage boards.")
        self.assertTrue(stored(board, "is_archived")[0])

    def test_names_find_archived_boards_but_numbers_never_do(self):
        board = self.board("Élan", 1)
        self.post(board)
        archive_board(board)
        self.assertIn("Board: Élan [archived]", self.bb("élan"))
        self.assertIn("Board:  Élan [archived]", self.bb("élan/1"))
        with patch("evennia_boards.commands.uses_screenreader", return_value=True):
            self.assertIn("Board: Élan (archived)", self.bb("élan"))
            self.assertIn("Board:  Élan (archived)", self.bb("élan/1"))
        self.bb("1", "No board at position 1.")
        self.bb("1/1", "No board at position 1.")

    def test_a_board_in_use_wins_over_an_archived_one_of_the_same_name(self):
        # From before names had to differ by more than case.
        old, new = self.board("News", 1), self.board("news", 2)
        archive_board(old)
        self.assertNotIn("[archived]", self.bb("NEWS"))
        self.bb("/restore NEWS", "Restored News as board 2.")
        for board in (old, new):
            archive_board(board)
        text = "Multiple archived boards match 'NEWS'. Use the website's archived boards list."
        self.bb("NEWS", text)
        self.bb("/restore NEWS", text)

    def test_old_names_the_command_cannot_split_can_be_restored(self):
        for name in ("2024", "Old/News", "a=b"):
            with self.subTest(name=name):
                archive_board(self.board(name))
                self.bb(f"/restore {name}", f"Restored {name} as board")

    def test_a_post_on_an_old_board_with_an_equals_sign_can_be_archived(self):
        board = self.board("A=B")
        in_use, archived = self.post(board), self.post(board)
        self.bb("/archive A=B/1", "Post #1 on A=B archived.")
        self.assertEqual(Post.objects.get(), archived)
        self.assertEqual(Post.all_objects.get(is_archived=True), in_use)
        archive_board(board)
        self.bb("/archive A=B/2", "Post #2 on A=B archived.")
        self.assertFalse(Post.objects.exists())

    def test_wq_after_an_archive_returns_the_text(self):
        board = self.board("General", 1)
        post = Post.create_post(board, self.char1, "Title", "Body")
        self.unstaff()
        for args in ("/post General=Draft", "/reply General/1", "/edit General/1"):
            with self.subTest(args=args):
                self.bb(args)
                self.char1.ndb._eveditor.update_buffer("A long |rdraft|n.")
                archive_board(board)
                output = self.call(CmdEditorGroup(), "", raw_string=":wq")
                self.assertIn(
                    "General is archived. Your text was not saved:\nA long |rdraft|n.", output
                )
                self.assertFalse(self.char1.attributes.has("boards_editor_context"))
                restore_board(board)
        self.assertEqual(Post.all_objects.values_list("pk", "content").get(), (post.pk, "Body"))
        self.assertFalse(PostVersion.objects.exists())

    def test_wq_after_an_archive_and_a_restore_saves(self):
        board = self.board("General", 1)
        self.post(board)
        self.bb("/reply General/1")
        self.char1.ndb._eveditor.update_buffer("Still here.")
        archive_board(board)
        restore_board(board)
        self.call(CmdEditorGroup(), "", raw_string=":wq")
        self.assertEqual(Post.objects.get(post_number=2).content, "Still here.")

    def test_subscribing_while_it_is_archived_is_refused(self):
        board = self.board("General", 1)
        archive_board(board)
        board.is_archived = False  # Looked up just before the archive.
        with patch("evennia_boards.commands._lookup_board", return_value=(board, None)):
            self.bb("/subscribe General", "General is archived. Use +bb/restore General first.")
        self.assertFalse(Subscription.objects.exists())


@override_settings(ROOT_URLCONF=__name__)
class TestArchivePages(PageFixture, EvenniaTest):
    """The website's archive and restore, used by staff with no character."""

    def setUp(self):
        super().setUp()
        self.char1.delete()
        self.player = self.account2
        self.player.permissions.clear()
        self.list_url = reverse("evennia_boards:board-archived")

    def url(self, name, board):
        return reverse(f"evennia_boards:{name}", args=[board.pk])

    def test_archive_asks_first_then_archives(self):
        self.board("Other", 1)
        board = self.board("General", 2)
        self.post(board)
        board_url, path = self.url("board-detail", board), self.url("board-archive", board)
        self.assertIn(f'href="{path}"', self.page(board_url))
        html = self.page(path)
        self.assertIn("Archive General?", html)
        self.assertIn("hides it and its 1 post from +bb", html)
        self.assertIn(f'href="{board_url}"', html)
        self.assertEqual(self.numbered(), ["Other", "General"])
        response = self.submit(path)
        self.assertEqual(response["Location"], board_url)
        self.assertEqual(response.messages, ["Archived General."])
        self.assertEqual(stored(board, "archived_by", "archived_by_name"), (None, self.account.key))
        for data in (None, {}):
            response = self.visit(path, data=data)
            self.assertEqual(response["Location"], board_url)
            self.assertEqual(response.messages, ["General is already archived."])

    def test_restore_from_the_list(self):
        self.board("Other", 1)
        board = self.board("General", 2)
        self.assertIn(
            "No archived boards. Archive one from its page, or with "
            "<code>+bb/archive &lt;board&gt;</code> in game.",
            self.page(self.list_url),
        )
        archive_board(board, self.account)
        html = self.page(self.list_url)
        path = self.url("board-restore", board)
        for text in (
            f'href="{self.url("board-detail", board)}">General</a>',
            f'action="{path}"',
            'aria-label="Restore General"',
            timezone.now().strftime("%Y-%m-%d"),
            self.account.key,
        ):
            self.assertIn(text, html)
        self.assertNotIn("Other", html)
        self.assertEqual(self.visit(path).status_code, 405)
        response = self.visit(path, data=FormValues(html).values)
        self.assertEqual(response["Location"], self.url("board-detail", board))
        self.assertEqual(response.messages, ["Restored General as board 2."])
        self.assertEqual(self.visit(path, data={}).messages, ["General isn't archived."])
        self.assertEqual(self.numbered(), ["Other", "General"])

    def test_players_and_visitors_are_kept_out(self):
        board, archived = self.board("General", 1), self.board("Old", 2)
        archive_board(archived)
        archive, restore = self.url("board-archive", board), self.url("board-restore", archived)
        for path, back in (
            (self.list_url, self.list_url),
            (archive, archive),
            # Login leads back with a GET, which Restore doesn't take.
            (restore, self.list_url),
        ):
            for data in (None, {}):
                with self.subTest(path=path, posted=data is not None):
                    with self.assertRaisesMessage(PermissionDenied, "Only staff can manage boards"):
                        self.visit(path, self.player, data)
                    response = self.visit(path, AnonymousUser(), data)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response["Location"], f"/accounts/login/?next={back}")
        self.assertEqual(self.numbered(), ["General"])
        index = reverse("evennia_boards:board-list")
        self.assertIn(f'href="{self.list_url}"', self.page(index))
        for path in (index, self.url("board-detail", board), self.url("board-detail", archived)):
            for text in ("Archive board", "Archived boards"):
                self.assertNotIn(text, self.page(path, self.player))

    def test_an_edit_page_left_open_is_refused(self):
        board = self.board("General", 1)
        path = self.url("board-edit", board)
        html = self.page(path)
        archive_board(board)
        response = self.submit(path, html, name="New")
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "General is archived. Restore it before changing it.", response.content.decode()
        )
        self.assertEqual(stored(board, "name"), ("General",))


class ArchivedBoard(PageFixture):
    """An archived board with a player's post, beside one in use."""

    def setUp(self):
        super().setUp()
        self.staff, self.player = self.account, self.account2
        self.staff.characters.add(self.char1)
        self.player.characters.add(self.char2)
        self.player.permissions.clear()
        self.char2.permissions.clear()
        self.board_ = self.board("Relic", 1)
        self.other = self.board("Other", 2)
        self.own = Post.create_post(self.board_, self.char2, "Relic title", "Relic body")
        self.unread = self.post(self.board_)
        for account in (self.staff, self.player):
            Subscription.objects.create(account=account, board=self.board_)

    def path(self, name):
        args = {
            "board-list": [],
            "board-create": [],
            "board-archived": [],
            "post-detail": [self.board_.pk, self.own.pk],
            "post-reply": [self.board_.pk, self.own.pk],
            "post-edit": [self.board_.pk, self.own.pk],
        }.get(name, [self.board_.pk])
        return reverse(f"evennia_boards:{name}", args=args)


@override_settings(ROOT_URLCONF=__name__)
class TestArchivedPages(ArchivedBoard, EvenniaTest):
    """Every route, for a player and for staff. A new route must be placed here."""

    OPEN = {"board-detail", "post-detail"}  # noqa: RUF012
    CLOSED = {"post-create", "post-reply", "post-edit"}  # noqa: RUF012
    OTHER = {  # noqa: RUF012
        "board-list",
        "board-create",
        "board-edit",
        "board-mark-read",
        # Covered by TestArchivePages.
        "board-archived",
        "board-archive",
        "board-restore",
    }

    def test_every_route_is_placed(self):
        names = {route.name for route in board_routes}
        self.assertTrue(names)
        self.assertEqual(names, self.OPEN | self.CLOSED | self.OTHER)

    def test_the_list_leaves_it_out(self):
        for user in (self.player, self.staff, AnonymousUser()):
            with self.subTest(user=user):
                self.assertIn("Relic", self.page(self.path("board-list"), user))
        archive_board(self.board_)
        for user in (self.player, self.staff, AnonymousUser()):
            with self.subTest(user=user):
                html = self.page(self.path("board-list"), user)
                self.assertNotIn("Relic", html)
                self.assertIn("Other", html)

    def test_board_and_post_pages_open_marked_and_without_actions(self):
        actions = (
            "New Post",
            "Mark board read",
            "Edit board",
            "Archive board",
            "post-create",
            ">Reply</a>",
            ">Edit</a>",
            "nread",
        )
        badge = '<span class="badge badge-warning">Archived</span>'
        before = {
            user: "".join(self.page(self.path(name), user) for name in sorted(self.OPEN))
            for user in (self.player, self.staff)
        }
        for text in ("New Post", "Mark board read", ">Reply</a>", ">Edit</a>", "1 unread"):
            self.assertIn(text, before[self.player])
        self.assertIn("Edit board", before[self.staff])
        self.assertNotIn(badge, "".join(before.values()))
        archive_board(self.board_)
        for user in (self.player, self.staff, AnonymousUser()):
            for name in self.OPEN:
                with self.subTest(user=user, name=name):
                    html = self.page(self.path(name), user)
                    self.assertIn("Relic title", html)
                    self.assertIn(badge, html)
                    for text in actions:
                        self.assertNotIn(text, html)
        html = self.page(self.path("board-detail"), self.player)
        self.assertIn(
            "This board is archived. You can read its posts, but nobody can post or edit here.",
            html,
        )
        self.assertIn(f'href="{self.path("board-archived")}"', self.page(self.path("board-detail")))

    def test_empty_texts_do_not_invite_a_post(self):
        Board.objects.filter(pk=self.board_.pk).update(is_read_only=True)
        archive_board(self.board_)
        for user in (self.player, self.staff):
            html = self.page(self.path("post-detail"), user)
            self.assertIn('<li class="text-muted">No replies yet.</li>', html)
            self.assertNotIn("Only staff reply", html)
        Post.objects.all().delete()
        for user in (self.player, self.staff):
            html = self.page(self.path("board-detail"), user)
            self.assertIn('<p class="text-muted">No posts.</p>', html)
            self.assertNotIn("No posts yet", html)

    def test_reading_a_post_by_link_marks_only_that_post_read(self):
        archive_board(self.board_)
        self.page(self.path("post-detail"), self.staff)
        receipts = PostReadReceipt.objects.filter(account=self.staff)
        self.assertEqual([row.post_id for row in receipts], [self.own.pk])
        self.assertFalse(BoardReadMark.objects.exists())

    def test_forms_open_or_left_open_are_refused_for_everyone(self):
        forms = {
            (user, name): self.fill(
                self.page(self.path(name), user), title="New title", content="New body"
            )
            for user in (self.player, self.staff)
            for name in self.CLOSED
        }
        archive_board(self.board_)
        for (user, name), data in forms.items():
            for sent in (None, data):
                with (
                    self.subTest(user=user, name=name, posted=bool(sent)),
                    self.assertRaises(BoardArchived),
                ):
                    self.visit(self.path(name), user, sent)
            # Archived after the view's own check: the write refuses it.
            view = {
                "post-create": "PostCreateView",
                "post-reply": "PostReplyView",
                "post-edit": "PostEditView",
            }[name]
            with (
                self.subTest(user=user, name=name, race=True),
                patch(f"evennia_boards.views.{view}.check_permission"),
                self.assertRaises(BoardArchived),
            ):
                self.visit(self.path(name), user, data)
        self.assertEqual(Post.all_objects.count(), 2)
        self.assertEqual(Post.objects.get(pk=self.own.pk).content, "Relic body")
        self.assertFalse(PostVersion.objects.exists())

    def test_an_edit_saves_a_version_when_the_board_is_open(self):
        data = self.fill(self.page(self.path("post-edit"), self.player), title="T", content="New")
        self.visit(self.path("post-edit"), self.player, data)
        self.own.refresh_from_db()
        self.assertEqual((self.own.title, self.own.content), ("T", "New"))
        version = PostVersion.objects.get()
        self.assertEqual((version.content, version.editor), ("Relic body", self.char2))

    def test_managing_and_marking_read_are_refused(self):
        archive_board(self.board_)
        with self.assertRaisesMessage(
            PermissionDenied, "This board is archived. Restore it before changing it."
        ):
            self.visit(self.path("board-edit"), self.staff)
        response = self.visit(self.path("board-mark-read"), self.player, {})
        self.assertEqual(response["Location"], self.path("board-detail"))
        self.assertEqual(response.messages, ["This board is archived."])
        self.assertFalse(BoardReadMark.objects.exists())
        data = self.fill(self.page(self.path("board-create")), name="relic")
        html = self.visit(self.path("board-create"), self.staff, data).content.decode()
        self.assertIn("There&#x27;s already an archived board called Relic.", html)

    def test_the_api_lists_neither_and_opens_both(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_boards.api.views import BoardViewSet, PostViewSet

        def get(viewset, pk=None, **params):
            request = APIRequestFactory().get("/", params)
            force_authenticate(request, user=self.player)
            view = viewset.as_view({"get": "retrieve" if pk else "list"})
            response = view(request, **({"pk": pk} if pk else {}))
            self.assertEqual(response.status_code, 200)
            return response.data if pk else [row["id"] for row in response.data["results"]]

        self.assertEqual(get(BoardViewSet), [self.board_.pk, self.other.pk])
        self.assertEqual(len(get(PostViewSet)), 2)
        self.assertEqual(len(get(PostViewSet, board=self.board_.pk)), 2)
        self.assertIs(get(BoardViewSet, self.board_.pk)["is_archived"], False)
        self.assertIs(get(PostViewSet, self.own.pk)["board_is_archived"], False)
        archive_board(self.board_)
        self.assertEqual(get(BoardViewSet), [self.other.pk])
        self.assertEqual(get(PostViewSet), [])
        self.assertEqual(get(PostViewSet, board=self.board_.pk), [])
        self.assertIs(get(BoardViewSet, self.board_.pk)["is_archived"], True)
        data = get(PostViewSet, self.own.pk)
        self.assertEqual((data["title"], data["board_is_archived"]), ("Relic title", True))


class TestArchivedSwitches(ArchivedBoard, CommandFixture, EvenniaCommandTest):
    """Every ``+bb`` switch, for a player and for staff. A new switch must be placed here."""

    # Arguments naming the archived board, for each switch it must refuse.
    REFUSED = {  # noqa: RUF012
        "post": "Relic=Title",
        "reply": "Relic/1",
        "edit": "Relic/1",
        "subscribe": "Relic",
        "catchup": "Relic",
        "name": "Relic=New",
        "desc": "Relic=New",
        "type": "Relic=ic",
        "order": "Relic=1",
        "readonly": "Relic=on",
    }
    STAFF_ONLY = {"name", "desc", "type", "order", "readonly"}  # noqa: RUF012
    # Covered below, or by TestArchiveCommands.
    OTHER = {"new", "unsubscribe", "create", "archive", "restore"}  # noqa: RUF012

    def test_every_switch_is_placed(self):
        switches = set(CmdBoard.switch_options)
        self.assertTrue(switches)
        self.assertEqual(switches, self.REFUSED.keys() | self.OTHER)

    def test_writes_and_changes_are_refused(self):
        archive_board(self.board_)
        before = list(Board.all_objects.values())
        for switch, args in self.REFUSED.items():
            with self.subTest(switch=switch):
                self.assertEqual(
                    self.bb(f"/{switch} {args}"),
                    "Relic is archived. Use +bb/restore Relic first.",
                )
                self.assertEqual(
                    self.bb(f"/{switch} {args}", caller=self.char2),
                    "Only staff can manage boards."
                    if switch in self.STAFF_ONLY
                    else "Relic is archived.",
                )
        self.assertEqual(list(Board.all_objects.values()), before)
        self.assertFalse(BoardReadMark.objects.exists())
        self.assertFalse(self.char1.attributes.has("boards_editor_context"))

    def test_lists_and_unread_leave_it_out_until_it_is_restored(self):
        for caller in (self.char1, self.char2):
            self.assertIn("1. [sub] Relic", self.bb("", caller=caller))
        archive_board(self.board_)
        for caller in (self.char1, self.char2):
            listing = self.bb("", caller=caller)
            self.assertNotIn("Relic", listing)
            self.assertIn("1.       Other", listing)
            self.bb("/new", "You aren't subscribed to any boards.", caller=caller)
            self.bb("/catchup", "You aren't subscribed to any boards.", caller=caller)
        catch_up(self.player, [self.other.pk])
        restore_board(self.board_)
        self.assertIn("Post #2", self.bb("/new", caller=self.char2))

    def test_unsubscribing_works_and_the_name_stays_taken(self):
        archive_board(self.board_)
        self.bb("/create relic=Text", "There's already an archived board called Relic.")
        self.bb("/unsubscribe Relic", "Unsubscribed from Relic.", caller=self.char2)
        self.assertFalse(Subscription.objects.filter(account=self.player).exists())


@override_settings(ROOT_URLCONF=__name__)
class TestArchiveAdmin(ArchivedBoard, EvenniaTest):
    def setUp(self):
        super().setUp()
        self.staff.is_staff = self.staff.is_superuser = True
        self.staff.save()
        archive_board(self.board_, self.staff)

    def change(self, model, instance=None, data=None):
        request = self.request("/admin/", self.staff, data)
        request._dont_enforce_csrf_checks = True
        view = admin.site._registry[model].changeform_view
        response = view(request, str(instance.pk) if instance else None)
        if hasattr(response, "render"):
            response.render()
        return response

    def values(self, *args):
        return FormValues(self.change(*args).content.decode()).values

    def test_an_archived_board_is_listed_and_opens_read_only(self):
        request = self.request("/admin/?is_archived__exact=1", self.staff)
        board_admin = admin.site._registry[Board]
        response = board_admin.changelist_view(request)
        response.render()
        self.assertIn("Relic", response.content.decode())
        self.assertNotIn("Other</a>", response.content.decode())
        html = self.change(Board, self.board_).content.decode()
        self.assertNotIn('name="name"', html)
        self.assertNotIn("Number in +bb", html)
        self.assertIn("Archived by name", html)
        self.assertIn(self.staff.key, html)
        self.assertTrue(board_admin.has_delete_permission(request, self.board_))
        with self.assertRaises(PermissionDenied):
            self.change(Board, self.board_, {"name": "New", "_save": "Save"})
        self.assertIn('name="name"', self.change(Board, self.other).content.decode())

    def test_only_archiving_and_xp_flags_are_open_on_its_posts(self):
        self.assertEqual(
            self.values(Post, self.own).keys() - {"csrfmiddlewaretoken"}, {"xp_flag_reason"}
        )
        data = {"is_archived": "on", "xp_flagged": "on", "xp_flag_reason": "Why", "title": "New"}
        response = self.change(Post, self.own, {**data, "_save": "Save"})
        self.assertEqual(response.status_code, 302)
        row = Post.all_objects.get(pk=self.own.pk)
        self.assertEqual(
            (row.is_archived, row.xp_flagged, row.xp_flag_reason, row.title),
            (True, True, "Why", "Relic title"),
        )

    def test_new_posts_and_subscriptions_are_offered_only_boards_in_use(self):
        elsewhere = self.post(self.other)
        for model, instance in ((Post, None), (Post, elsewhere), (Subscription, None)):
            with self.subTest(model=model, instance=instance):
                html = self.change(model, instance).content.decode()
                choices = re.search(r'<select name="board".*?</select>', html, re.S).group()
                self.assertIn("Board: Other", choices)
                self.assertNotIn("Relic", choices)
        # An existing subscription must keep its board to be saved.
        existing = Subscription.objects.get(account=self.player)
        self.assertEqual(self.values(Subscription, existing)["board"], str(self.board_.pk))
