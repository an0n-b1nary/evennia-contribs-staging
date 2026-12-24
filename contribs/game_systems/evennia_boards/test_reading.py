# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reading unread posts in game, catching up, and the shared account read state.

Social is not needed: hidden and placeholder authors come from a Links
``ignore_mode_requested`` receiver, so this module also runs with Social absent.
Fixtures author with characters no account owns, because a new post is read
for the account that wrote it, unless the test is about a reader's own posts.
"""

import re
from datetime import UTC, datetime
from importlib import import_module
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.utils import create
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_boards import commands, notices
from evennia_boards.commands import CmdBoard, _bb_save
from evennia_boards.models import (
    Board,
    BoardReadMark,
    Post,
    PostReadReceipt,
    StandaloneNoticeClaim,
    Subscription,
)
from evennia_boards.presentation import (
    PolicyContext,
    _save_receipts,
    account_for,
    catch_up,
    commit_rendered_state,
    read_marks,
    unread_posts,
)
from evennia_boards.views import (
    BoardDetailView,
    BoardListView,
    PostCreateView,
    PostDetailView,
    PostReplyView,
)
from evennia_links.ignoring import ignore_mode_requested

urlpatterns = [
    path("", include(("evennia_boards.urls", "evennia_boards"))),
    path("admin/", admin.site.urls),
    *evennia_default_urlpatterns,
]

PLACEHOLDER = "[A post by an ignored player.]"


def _character(key):
    """A character no account owns: its posts are unread for every reader."""
    return create.create_object("evennia.objects.objects.DefaultCharacter", key=key)


class ReadingFixture:
    """Non-staff readers, account-less authors and a Links ignore provider."""

    def setUp(self):
        super().setUp()
        for account in (self.account, self.account2):
            account.permissions.clear()
            account.is_superuser = False
            account.save()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        self.writer = _character("Writer")
        self.hidden_author = _character("Hidden author")
        self.placeholder_author = _character("Placeholder author")
        self.general = Board.objects.create(name="General", order=1)
        self.modes = {self.hidden_author.pk: "hide", self.placeholder_author.pk: "placeholder"}

        def provider(sender, viewer, sender_object, kind, **kwargs):
            return self.modes.get(getattr(sender_object, "pk", None))

        uid = f"boards-reading-{id(self)}"
        ignore_mode_requested.connect(provider, weak=False, dispatch_uid=uid)
        self.addCleanup(ignore_mode_requested.disconnect, dispatch_uid=uid)

    def offline_roster(self, key="Offline"):
        """Make the website act as a roster character nobody is puppeting."""
        from evennia_links.characters import web_character

        offline = _character(key)
        self.account.characters.remove(self.char1)
        self.account.characters.add(offline)
        # The website request comes from a browser, not the in-game session.
        offline_web = patch.object(self.account, "get_all_puppets", return_value=[])
        offline_web.start()
        self.addCleanup(offline_web.stop)
        acting = web_character(self.account)
        self.assertEqual(acting, offline)
        self.assertIsNone(account_for(acting))
        return acting

    def post(self, title, *, board=None, author=None, parent=None):
        return Post.create_post(
            board or self.general, author or self.writer, title, f"{title} body", parent
        )

    def posts(self, count, board=None):
        return [self.post(f"P{number}", board=board) for number in range(1, count + 1)]

    def subscribe(self, *boards, account=None):
        for board in boards or (self.general,):
            Subscription.objects.create(account=account or self.account, board=board)

    def receipts(self, account=None):
        rows = PostReadReceipt.objects.filter(account=account or self.account)
        return dict(rows.values_list("post_id", "reason"))

    def unread(self, viewer=None, board=None):
        rows = Post.objects.filter(board=board or self.general).select_related(
            "author", "board", "parent_post", "parent_post__author"
        )
        return [row.pk for row in unread_posts(viewer or self.char1, rows)]

    def request(self, user, path="/boards/", method="get", data=None):
        request = getattr(RequestFactory(), method)(path, data or {})
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def web_unread(self, user, board=None):
        response = BoardListView.as_view()(self.request(user))
        response.render()
        counts = {row.pk: row.unread_count for row in response.context_data["boards"]}
        return counts[(board or self.general).pk]

    def mark(self, number, board=None, account=None):
        """Write a board mark preserved from an earlier release or set by catch-up."""
        BoardReadMark.objects.update_or_create(
            account=account or self.account,
            board=board or self.general,
            defaults={"post_number": number},
        )

    def render_post(self, user, post):
        response = PostDetailView.as_view()(self.request(user), pk=post.board_id, post_id=post.pk)
        response.render()
        return response

    def render_board(self, user, board=None):
        board = board or self.general
        response = BoardDetailView.as_view()(self.request(user), pk=board.pk)
        response.render()
        return response


class TestReadPredicate(ReadingFixture, EvenniaTest):
    def test_unread_needs_visible_post_above_mark_without_receipt(self):
        first, second, third, fourth = self.posts(4)
        hidden = self.post("Hidden", author=self.hidden_author)
        self.mark(1)
        commit_rendered_state(self.account, opened_ids=[third.pk])
        self.assertEqual(self.unread(), [second.pk, fourth.pk])
        self.assertEqual(self.receipts(), {third.pk: "opened", hidden.pk: "ignored"})
        self.assertNotIn(first.pk, self.unread())

    def test_open_does_not_downgrade_ignore_receipt(self):
        (post,) = self.posts(1)
        _save_receipts(self.account, [post.pk])
        commit_rendered_state(self.account, opened_ids=[post.pk])
        self.assertEqual(self.receipts(), {post.pk: "ignored"})

    def test_hide_upgrades_opened_receipt_to_ignored(self):
        (post,) = self.posts(1)
        commit_rendered_state(self.account, opened_ids=[post.pk])
        self.assertEqual(self.receipts(), {post.pk: "opened"})
        self.modes[self.writer.pk] = "hide"
        PolicyContext(self.char1, staff=False).project_many(
            Post.objects.filter(pk=post.pk).select_related("author", "board")
        )
        self.assertEqual(self.receipts(), {post.pk: "ignored"})

    def test_opened_receipt_not_written_at_or_below_mark(self):
        first, second, third = self.posts(3)
        self.mark(2)
        commit_rendered_state(self.account, opened_ids=[first.pk, second.pk, third.pk])
        self.assertEqual(self.receipts(), {third.pk: "opened"})

    def test_catchup_keeps_a_higher_preserved_mark_and_repeat_is_idempotent(self):
        self.posts(2)
        self.mark(5)
        self.assertEqual(catch_up(self.account, [self.general.pk]), {self.general.pk: 2})
        catch_up(self.account, [self.general.pk])
        self.assertEqual(read_marks(self.account), {self.general.pk: 5})
        self.assertEqual(BoardReadMark.objects.count(), 1)

    def test_read_state_is_per_account(self):
        first, second = self.posts(2)
        catch_up(self.account, [self.general.pk])
        self.assertEqual(self.unread(), [])
        commit_rendered_state(self.account2, opened_ids=[first.pk])
        self.assertEqual(self.unread(self.char2), [second.pk])
        self.assertEqual(read_marks(self.account2), {})


@override_settings(ROOT_URLCONF=__name__)
class TestReadNext(ReadingFixture, EvenniaCommandTest):
    def test_new_visits_subscribed_boards_in_listing_order(self):
        alpha = Board.objects.create(name="Alpha", order=3)
        zulu = Board.objects.create(name="Zulu", order=2)
        unsubscribed = Board.objects.create(name="Aardvark", order=0)
        self.post("Unsubscribed news", board=unsubscribed)
        self.post("Alpha news", board=alpha)
        self.post("Zulu news", board=zulu)
        self.subscribe(alpha, zulu)
        self.assertIn("Zulu news", self.call(CmdBoard(), "/new"))
        self.assertIn("Alpha news", self.call(CmdBoard(), "/new"))
        self.assertIn(
            "You have no unread posts on your subscribed boards.", self.call(CmdBoard(), "/new")
        )
        self.assertEqual(len(self.unread(board=unsubscribed)), 1)

    def test_new_opens_oldest_first_including_replies_with_reply_line(self):
        self.subscribe()
        root = self.post("Root")
        reply = self.post("Re: Root", parent=root)
        later = self.post("Later")
        first = self.call(CmdBoard(), "/new")
        self.assertIn("Post #1 — Root", first)
        self.assertIn("Replies:", first)
        second = self.call(CmdBoard(), "/new")
        self.assertIn(f"Post #{reply.post_number} — Re: Root", second)
        self.assertIn("Reply to: #1 — Root", second)
        self.assertIn(f"Post #{later.post_number} — Later", self.call(CmdBoard(), "/new"))

    def test_new_reports_remaining_and_then_says_none_left(self):
        self.subscribe()
        self.posts(3)
        self.assertIn(
            "2 unread posts remain on your subscribed boards.", self.call(CmdBoard(), "/new")
        )
        self.assertIn(
            "1 unread post remains on your subscribed boards.", self.call(CmdBoard(), "/new")
        )
        self.assertIn(
            "That was your last unread post on your subscribed boards.",
            self.call(CmdBoard(), "/new"),
        )
        self.call(CmdBoard(), "/new", "You have no unread posts on your subscribed boards.")

    def test_new_without_subscriptions_explains(self):
        self.posts(1)
        self.call(
            CmdBoard(),
            "/new",
            "You aren't subscribed to any boards. Use +bb/subscribe <board> first.",
        )

    def test_new_rejects_arguments(self):
        self.subscribe()
        self.posts(1)
        self.call(CmdBoard(), "/new General", "Usage: +bb/new")
        self.assertEqual(self.receipts(), {})

    def test_direct_read_out_of_order_leaves_earlier_posts_unread(self):
        self.subscribe()
        posts = self.posts(5)
        self.call(CmdBoard(), "General/5")
        self.assertEqual(self.unread(), [post.pk for post in posts[:4]])
        self.assertEqual(read_marks(self.account), {})
        self.assertIn("Post #1 — P1", self.call(CmdBoard(), "/new"))
        self.assertEqual(self.receipts(), {posts[4].pk: "opened", posts[0].pk: "opened"})

    def test_direct_read_receipts_root_only_not_listed_replies(self):
        root = self.post("Root")
        replies = [self.post(f"Re: Root {n}", parent=root) for n in range(2)]
        output = self.call(CmdBoard(), "General/1")
        self.assertIn("Re: Root 1", output)
        self.assertEqual(self.receipts(), {root.pk: "opened"})
        self.assertEqual(self.unread(), [reply.pk for reply in replies])

    def test_new_skips_hidden_and_opens_placeholder_once(self):
        self.subscribe()
        hidden = self.post("SECRET HIDDEN", author=self.hidden_author)
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        visible = self.post("Visible")
        first = self.call(CmdBoard(), "/new")
        self.assertIn(PLACEHOLDER, first)
        self.assertNotIn("SECRET", first)
        self.assertEqual(self.receipts(), {hidden.pk: "ignored", placeholder.pk: "ignored"})
        self.assertIn("Post #3 — Visible", self.call(CmdBoard(), "/new"))
        self.assertEqual(self.receipts()[visible.pk], "opened")

    def test_hidden_root_read_marks_only_shown_placeholder_replies(self):
        root = self.post("SECRET ROOT", author=self.hidden_author)
        shown = self.post("Placeholder reply", author=self.placeholder_author, parent=root)
        visible = self.post("Visible reply", parent=root)
        output = self.call(CmdBoard(), "General/1")
        self.assertIn("[reply to a hidden post]", output)
        self.assertNotIn("SECRET ROOT", output)
        self.assertEqual(self.receipts(), {root.pk: "ignored", shown.pk: "ignored"})
        self.assertEqual(self.unread(), [visible.pk])

    def test_new_skips_archived_posts(self):
        self.subscribe()
        archived, _current = self.posts(2)
        archived.archive()
        self.assertIn("Post #2 — P2", self.call(CmdBoard(), "/new"))
        self.assertIn("You have no unread posts", self.call(CmdBoard(), "/new"))
        self.assertNotIn(archived.pk, self.receipts())

    def test_without_ignore_provider_every_post_is_eligible(self):
        self.modes.clear()
        self.subscribe()
        self.post("From the hidden author", author=self.hidden_author)
        self.post("From the placeholder author", author=self.placeholder_author)
        self.assertIn("From the hidden author", self.call(CmdBoard(), "/new"))
        self.assertIn("From the placeholder author", self.call(CmdBoard(), "/new"))
        self.assertEqual(set(self.receipts().values()), {"opened"})

    @override_settings(BOARDS_STAFF_LOCK="cmd:true()")
    def test_staff_reader_bypasses_ignore(self):
        self.subscribe()
        hidden = self.post("Staff can read", author=self.hidden_author)
        self.assertIn("Staff can read", self.call(CmdBoard(), "/new"))
        self.assertEqual(self.receipts(), {hidden.pk: "opened"})

    def test_account_level_caller_shares_character_read_state(self):
        self.subscribe()
        self.posts(2)
        self.assertIn("Post #1 — P1", self.call(CmdBoard(), "/new", caller=self.account))
        self.assertIn("Post #2 — P2", self.call(CmdBoard(), "/new"))
        self.call(CmdBoard(), "/catchup General", "Marked General read.", caller=self.account)
        self.assertEqual(read_marks(self.account), {self.general.pk: 2})

    def change_before_display(self, change):
        """Run ``change(post)`` after /new selects a post and before it is shown."""
        original = CmdBoard._read_post

        def read_post(command, board, post, **kwargs):
            change(post)
            return original(command, board, post, **kwargs)

        return patch.object(CmdBoard, "_read_post", read_post)

    def test_post_hidden_before_display_is_not_shown_or_opened(self):
        self.subscribe()
        (post,) = self.posts(1)
        with self.change_before_display(lambda _post: self.modes.update({self.writer.pk: "hide"})):
            output = self.call(CmdBoard(), "/new")
        self.assertEqual(output, "That post is no longer available. Use +bb/new again.")
        self.assertEqual(self.receipts(), {post.pk: "ignored"})

    def test_post_archived_before_display_is_not_shown_or_opened(self):
        self.subscribe()
        self.posts(1)
        with self.change_before_display(lambda selected: selected.archive()):
            output = self.call(CmdBoard(), "/new")
        self.assertEqual(output, "That post is no longer available. Use +bb/new again.")
        self.assertEqual(self.receipts(), {})
        self.assertFalse(BoardReadMark.objects.exists())

    def test_direct_read_of_a_post_archived_mid_read_says_so(self):
        (post,) = self.posts(1)
        command = CmdBoard()
        command.caller = self.char1
        post.archive()
        with patch.object(self.char1, "msg") as msg:
            self.assertFalse(command._read_post(self.general, post))
        msg.assert_called_once_with("That post is no longer available.")
        self.assertEqual(self.receipts(), {})

    def test_caller_without_account_sees_counts_without_unread(self):
        loner = _character("Loner")
        self.posts(2)
        listing = self.call(CmdBoard(), "", caller=loner)
        self.assertIn("General — 2 posts\n", listing + "\n")
        self.assertNotIn("unread", listing.replace("unread post", ""))
        self.call(CmdBoard(), "/new", "Reading needs an account.", caller=loner)
        self.call(CmdBoard(), "/catchup", "Reading needs an account.", caller=loner)
        self.assertFalse(BoardReadMark.objects.exists())
        self.assertFalse(PostReadReceipt.objects.exists())

    def test_direct_read_output_is_unchanged(self):
        """Pin the whole ``+bb <board>/<post>`` and ``+bb/new`` output."""
        self.maxDiff = None
        root = self.post("Root")
        middle = self.post("Middle", parent=root)
        self.post("Visible reply", parent=middle)
        self.post("SECRET PLACEHOLDER REPLY", author=self.placeholder_author, parent=middle)
        self.post("SECRET HIDDEN REPLY", author=self.hidden_author, parent=middle)
        hidden_root = self.post("SECRET HIDDEN ROOT", author=self.hidden_author)
        self.post("SECRET PLACEHOLDER", author=self.placeholder_author, parent=hidden_root)
        self.post("Visible under hidden", parent=hidden_root)
        self.post("SECRET PLACEHOLDER ROOT", author=self.placeholder_author)
        Post.objects.update(created_at=datetime(2026, 3, 4, 5, 6, tzinfo=UTC))
        rule = "-" * 60
        self.assertEqual(
            self.call(CmdBoard(), "General/2"),
            "\n".join(
                [
                    "Post #2 — Middle",
                    "  Board:  General",
                    "  Author: Writer",
                    "  Date:   2026-03-04 05:06 UTC",
                    "  Reply to: #1 — Root",
                    rule,
                    "Middle body",
                    rule,
                    "Replies:",
                    "  #3 Visible reply — Writer (2026-03-04)",
                    f"  #4 {PLACEHOLDER} (2026-03-04)",
                ]
            ),
        )
        self.assertEqual(
            self.call(CmdBoard(), "General/6"),
            "\n".join(
                [
                    "[reply to a hidden post]",
                    f"  #7 {PLACEHOLDER} (2026-03-04)",
                    "  #8 Visible under hidden — Writer (2026-03-04)",
                ]
            ),
        )
        self.assertEqual(
            self.call(CmdBoard(), "General/9"),
            "\n".join(
                [
                    f"Post #9 — {PLACEHOLDER}",
                    "  Board:  General",
                    "  Date:   2026-03-04 05:06 UTC",
                    rule,
                    rule,
                ]
            ),
        )
        self.subscribe()
        self.assertEqual(
            self.call(CmdBoard(), "/new"),
            "\n".join(
                [
                    "Post #1 — Root",
                    "  Board:  General",
                    "  Author: Writer",
                    "  Date:   2026-03-04 05:06 UTC",
                    rule,
                    "Root body",
                    rule,
                    "Replies:",
                    "  #2 Middle — Writer (2026-03-04)",
                    "2 unread posts remain on your subscribed boards.",
                ]
            ),
        )

    def test_board_listing_marks_nothing_but_shown_placeholders(self):
        self.subscribe()
        self.post("Readable")
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        hidden = self.post("SECRET HIDDEN", author=self.hidden_author)
        self.assertIn("General — 2 posts, 2 unread", self.call(CmdBoard(), ""))
        self.call(CmdBoard(), "General")
        self.assertFalse(BoardReadMark.objects.exists())
        self.assertEqual(self.receipts(), {placeholder.pk: "ignored", hidden.pk: "ignored"})
        self.assertIn("General — 2 posts, 1 unread", self.call(CmdBoard(), ""))


@override_settings(ROOT_URLCONF=__name__)
class TestOwnPosts(ReadingFixture, EvenniaCommandTest):
    def save(self, character, context, text):
        character.attributes.add("boards_editor_context", context)
        with patch.object(character, "msg"):
            self.assertTrue(_bb_save(character, text))
        character.attributes.remove("boards_editor_context")
        return Post.objects.get(content=text)

    def test_in_game_post_and_reply_are_read_for_author(self):
        self.subscribe()
        self.subscribe(account=self.account2)
        earlier = self.post("Earlier")
        parent = self.post("Parent")
        own = self.save(
            self.char1,
            {"mode": "post", "board_pk": self.general.pk, "title": "Mine"},
            "My own post",
        )
        reply = self.save(
            self.char1,
            {"mode": "reply", "board_pk": self.general.pk, "parent_post_pk": parent.pk},
            "My own reply",
        )
        self.assertEqual(self.receipts(), {own.pk: "opened", reply.pk: "opened"})
        self.assertEqual(read_marks(self.account), {})
        # The parent stays unread: replying is not reading it.
        self.assertEqual(self.unread(), [earlier.pk, parent.pk])
        self.assertIn("Post #1 — Earlier", self.call(CmdBoard(), "/new"))
        self.assertIn("Post #2 — Parent", self.call(CmdBoard(), "/new"))
        self.assertIn("You have no unread posts", self.call(CmdBoard(), "/new"))
        listing = self.call(CmdBoard(), "")
        self.assertIn("General — 4 posts", listing)
        self.assertNotIn("unread", listing.split("General — 4 posts")[1].split("\n")[0])
        opened = [self.call(CmdBoard(), "/new", caller=self.char2) for _ in range(4)]
        self.assertEqual(
            [output.split("\n")[0] for output in opened],
            ["Post #1 — Earlier", "Post #2 — Parent", "Post #3 — Mine", "Post #4 — Re: Parent"],
        )

    def test_web_post_is_read_for_author_and_other_accounts_still_see_it(self):
        acting = self.offline_roster("Offline author")
        parent = self.post("Parent")
        for view, kwargs in (
            (PostCreateView, {"pk": self.general.pk}),
            (PostReplyView, {"pk": self.general.pk, "post_id": parent.pk}),
        ):
            with self.subTest(view=view.__name__):
                body = f"{view.__name__} body"
                request = self.request(self.account, "/", "post", {"title": "Web", "content": body})
                response = view.as_view()(request, **kwargs)
                self.assertEqual(response.status_code, 302)
                created = Post.objects.get(content=body)
                self.assertEqual(created.author_id, acting.pk)
                self.assertEqual(self.receipts()[created.pk], "opened")
        self.assertEqual(self.web_unread(self.account), 1)
        self.assertEqual(self.web_unread(self.account2), 3)

    def test_system_posts_and_unresolved_authors_write_no_receipt(self):
        Post.create_post(self.general, None, "System", "body")
        Post.create_post(self.general, _character("Nobody's"), "Unowned", "body")
        self.assertFalse(PostReadReceipt.objects.exists())

    def test_own_post_receipt_never_downgrades_or_blocks_ignore(self):
        own = self.post("Mine", author=self.char1)
        self.assertEqual(self.receipts(), {own.pk: "opened"})
        _save_receipts(self.account, [own.pk])
        self.assertEqual(self.receipts(), {own.pk: "ignored"})
        commit_rendered_state(self.account, opened_ids=[own.pk])
        self.assertEqual(self.receipts(), {own.pk: "ignored"})


@override_settings(ROOT_URLCONF=__name__)
class TestCatchup(ReadingFixture, EvenniaCommandTest):
    def test_named_catchup_marks_newest_active_post_and_later_posts_stay_unread(self):
        self.subscribe()
        self.posts(3)
        self.call(CmdBoard(), "/catchup General", "Marked General read.")
        self.assertEqual(read_marks(self.account), {self.general.pk: 3})
        later = self.post("Later")
        self.assertEqual(self.unread(), [later.pk])
        self.assertIn("Post #4 — Later", self.call(CmdBoard(), "/new"))

    def test_catchup_works_on_unsubscribed_board(self):
        self.posts(2)
        self.call(CmdBoard(), "/catchup 1", "Marked General read.")
        self.assertEqual(read_marks(self.account), {self.general.pk: 2})
        self.assertFalse(Subscription.objects.exists())

    def test_bare_catchup_covers_only_subscribed_boards(self):
        other = Board.objects.create(name="Other", order=2)
        third = Board.objects.create(name="Third", order=3)
        for board in (self.general, other, third):
            self.posts(2, board=board)
        self.subscribe(self.general, third)
        self.call(CmdBoard(), "/catchup", "Marked 2 subscribed boards read.")
        self.assertEqual(read_marks(self.account), {self.general.pk: 2, third.pk: 2})
        self.assertEqual(len(self.unread(board=other)), 2)

    def test_bare_catchup_without_subscriptions_explains(self):
        self.posts(1)
        self.call(
            CmdBoard(),
            "/catchup",
            "You aren't subscribed to any boards. Use +bb/catchup <board> to mark one board read.",
        )
        self.assertFalse(BoardReadMark.objects.exists())

    def test_repeated_catchup_is_idempotent(self):
        self.subscribe()
        self.posts(2)
        first = self.call(CmdBoard(), "/catchup")
        self.assertEqual(first, self.call(CmdBoard(), "/catchup"))
        self.assertEqual(first, "Marked 1 subscribed board read.")
        self.assertEqual(list(BoardReadMark.objects.values_list("post_number", flat=True)), [2])

    def test_catchup_never_lowers_a_higher_web_mark(self):
        posts = self.posts(7)
        # A mark recorded by a full-board web view before 0.6.5.
        self.mark(7)
        for post in posts[5:]:
            post.archive()
        self.assertEqual(catch_up(self.account, [self.general.pk]), {self.general.pk: 5})
        self.assertEqual(read_marks(self.account), {self.general.pk: 7})

    def test_catchup_then_open_and_new_post(self):
        other = Board.objects.create(name="Other", order=2)
        self.subscribe(self.general, other)
        *_, third = self.posts(3)
        elsewhere = self.post("Elsewhere", board=other)
        self.call(CmdBoard(), "General/3")
        self.call(CmdBoard(), "/catchup General")
        self.assertEqual(self.receipts(), {third.pk: "opened"})
        self.assertEqual(read_marks(self.account), {self.general.pk: 3})
        self.assertEqual(self.unread(board=other), [elsewhere.pk])
        later = self.post("Later")
        self.assertEqual(self.unread(), [later.pk])

    def test_unknown_board_catchup_writes_nothing(self):
        self.posts(1)
        self.call(CmdBoard(), "/catchup Nowhere", "No board named 'Nowhere'.")
        self.assertFalse(BoardReadMark.objects.exists())

    def test_reading_and_catchup_leave_alert_state_alone(self):
        self.subscribe()
        posts = self.posts(3)
        Subscription.objects.update(
            discovery_post_id=posts[0].pk,
            inbox_start_post_id=posts[0].pk,
            inbox_witness_post_id=posts[0].pk,
        )
        StandaloneNoticeClaim.objects.create(account=self.account, ranges={"1": [0, 1, None]})

        def snapshot():
            return (
                list(Subscription.objects.values()),
                list(StandaloneNoticeClaim.objects.values()),
            )

        before = snapshot()
        self.call(CmdBoard(), "/new")
        self.call(CmdBoard(), "General/3")
        self.call(CmdBoard(), "/catchup")
        self.call(CmdBoard(), "/catchup General")
        self.assertEqual(snapshot(), before)


class TestSwitchSyntax(ReadingFixture, EvenniaCommandTest):
    def test_stacked_switches_refused_before_lookup_or_write(self):
        self.subscribe()
        self.posts(1)
        with patch.object(commands, "_lookup_board") as lookup:
            for args in ("/new/catchup", "/catchup/new General"):
                with self.subTest(args=args):
                    self.call(CmdBoard(), args, "Use one switch at a time.")
        lookup.assert_not_called()
        self.assertFalse(BoardReadMark.objects.exists())
        self.assertFalse(PostReadReceipt.objects.exists())

    def test_unique_prefixes_resolve(self):
        self.subscribe()
        self.posts(2)
        self.assertIn("Post #1 — P1", self.call(CmdBoard(), "/ne"))
        self.call(CmdBoard(), "/catch General", "Marked General read.")
        self.assertEqual(read_marks(self.account), {self.general.pk: 2})

    def test_prefixes_shared_with_the_board_switches_are_refused(self):
        for switch in ("n", "c", "r", "re"):
            with self.subTest(switch=switch):
                self.call(CmdBoard(), f"/{switch} General", "Unknown or ambiguous switch.")


@override_settings(ROOT_URLCONF=__name__)
class TestCountsAgree(ReadingFixture, EvenniaCommandTest):
    def test_listing_shows_unread_counts_in_both_layouts(self):
        quiet = Board.objects.create(name="Quiet", order=2, description="Nothing new")
        self.subscribe()
        self.posts(3)
        self.post("Old news", board=quiet)
        catch_up(self.account, [quiet.pk])
        self.call(CmdBoard(), "General/1")
        listing = self.call(CmdBoard(), "")
        self.assertIn("[sub] General — 3 posts, 2 unread", listing)
        self.assertIn("Quiet — 1 post\n", listing)
        self.assertIn("Use +bb <board> to list a board's posts", listing)
        self.assertIn(
            "Use +bb/new to read your next unread post on your subscribed boards.", listing
        )
        with patch.object(commands, "uses_screenreader", return_value=True):
            screenreader = self.call(CmdBoard(), "")
        self.assertIn("1. General (subscribed) — 3 posts, 2 unread", screenreader)
        self.assertIn("2. Quiet — 1 post: Nothing new", screenreader)

    def test_command_reads_and_web_counts_agree_across_account(self):
        self.subscribe()
        self.posts(2)
        self.assertEqual(self.web_unread(self.account), 2)
        self.call(CmdBoard(), "/new")
        self.assertEqual(self.web_unread(self.account), 1)
        self.assertEqual(self.web_unread(self.account2), 2)
        self.render_post(self.account, Post.objects.get(post_number=2))
        self.call(CmdBoard(), "/new", "You have no unread posts on your subscribed boards.")
        self.post("Fresh")
        self.assertEqual(self.web_unread(self.account), 1)
        self.assertIn("General — 3 posts, 1 unread", self.call(CmdBoard(), ""))

    def test_list_render_with_nothing_to_commit_takes_no_account_lock(self):
        from evennia_boards import presentation

        self.posts(2)
        with patch.object(presentation, "_lock_account", wraps=presentation._lock_account) as lock:
            self.assertEqual(self.web_unread(self.account), 2)
            commit_rendered_state(self.account)
            self.render_board(self.account)
            self.render_post(AnonymousUser(), Post.objects.first())
            lock.assert_not_called()
            commit_rendered_state(self.account, opened_ids=[Post.objects.first().pk])
            lock.assert_called_once()
        self.assertEqual(set(self.receipts().values()), {"opened"})
        self.assertEqual(read_marks(self.account), {})

    def test_offline_roster_visitor_web_count_uses_logged_in_account(self):
        self.offline_roster()
        self.subscribe()
        self.post("Read in game")
        self.post("Still unread")
        self.call(CmdBoard(), "/new")
        own = self.save_own_post()
        self.assertEqual(self.receipts()[own.pk], "opened")
        self.assertEqual(self.web_unread(self.account), 1)

    def save_own_post(self):
        self.char1.attributes.add(
            "boards_editor_context",
            {"mode": "post", "board_pk": self.general.pk, "title": "Mine"},
        )
        with patch.object(self.char1, "msg"):
            _bb_save(self.char1, "my own words")
        return Post.objects.get(content="my own words")

    def test_every_count_surface_uses_one_predicate(self):
        """Every unread surface agrees on one fixture.

        Post 9, the latest, is a visible non-placeholder post: the website
        list treats a latest placeholder as "will show" and leaves it out,
        which would legitimately differ by one. ``+bb/new`` runs last
        because it writes receipts.
        """
        self.offline_roster()
        self.subscribe()
        posts = {number: self.post(f"P{number}") for number in range(1, 6)}
        posts[6] = self.post("P6", author=self.hidden_author)
        posts[7] = self.post("P7", author=self.placeholder_author)
        posts[8] = self.post("P8")
        posts[9] = self.post("P9")
        self.mark(2)
        commit_rendered_state(self.account, opened_ids=[posts[4].pk])
        _save_receipts(self.account, [posts[5].pk])
        posts[8].archive()
        expected = [posts[3].pk, posts[7].pk, posts[9].pk]

        self.assertEqual(self.unread(), expected)
        self.assertIn("General — 7 posts, 3 unread", self.call(CmdBoard(), ""))
        self.assertEqual(self.web_unread(self.account), 3)
        subscription = Subscription.objects.get(account=self.account)
        self.assertIsNone(subscription.last_notified_at)
        self.assertEqual(subscription.unread_count(), 3)
        policy = PolicyContext(self.account, staff=False)
        scope = notices._scope(subscription)
        self.assertEqual(
            notices._legacy_count(self.account, subscription, scope, policy, persist_hidden=False),
            3,
        )
        # The board page shows P7 as a placeholder, so it counts as read once
        # shown, like the index's latest placeholder. ``rendered_content``
        # renders without the post-render write.
        board_page = BoardDetailView.as_view()(self.request(self.account), pk=self.general.pk)
        html = board_page.rendered_content
        self.assertIn('<span class="badge badge-primary">2 unread</span>', html)
        badged = re.findall(
            r'/posts/(\d+)/">[^<]* <span class="badge badge-primary">Unread</span></a>', html
        )
        self.assertEqual([int(pk) for pk in badged], [posts[3].pk, posts[9].pk])
        self.assertIn(PLACEHOLDER, html)
        post_page = PostDetailView.as_view()(
            self.request(self.account), pk=self.general.pk, post_id=posts[1].pk
        )
        self.assertIn(
            f'Next unread on this board: <a href="/boards/{self.general.pk}/posts/{posts[3].pk}/">',
            post_page.rendered_content,
        )
        self.assertEqual(
            self.receipts(), {posts[4].pk: "opened", posts[5].pk: "ignored", posts[6].pk: "ignored"}
        )
        opened = []
        while "You have no unread posts" not in (output := self.call(CmdBoard(), "/new")):
            opened.append(output.split("\n")[0])
        self.assertEqual(opened, ["Post #3 — P3", f"Post #7 — {PLACEHOLDER}", "Post #9 — P9"])
