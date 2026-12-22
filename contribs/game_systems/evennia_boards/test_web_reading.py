# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reading on the website: the board page, the post page and Mark board read.

Also covers where the website lands after posting, replying and editing, and
the shared accessible form pieces those forms use.

The website follows ``+bb``: listing a board marks nothing read but the
placeholders it shows, opening a post marks that post read, and Mark board
read does what ``+bb/catchup <board>`` does. Like ``test_reading``, this
module needs no Social: authors are hidden or shown as placeholders by a
Links ``ignore_mode_requested`` receiver.
"""

import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.http import Http404
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import resolve_url
from django.test import override_settings
from django.urls import resolve, reverse
from django.utils import timezone
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_boards import presentation
from evennia_boards.commands import CmdBoard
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
    catch_up,
    commit_rendered_state,
    read_marks,
)
from evennia_boards.test_reading import PLACEHOLDER, ReadingFixture, _character
from evennia_boards.test_reading import urlpatterns as urlpatterns
from evennia_boards.views import (
    BoardDetailView,
    BoardListView,
    BoardMarkReadView,
    PostCreateView,
    PostDetailView,
    PostEditView,
    PostReplyView,
)

HIDDEN_LABEL = "[reply to a hidden post]"
STAFF = "evennia_boards.test_web_reading._always_web_staff"


def _always_web_staff(_request):
    """Dotted-path host predicate that makes every logged-in visitor web staff."""
    return True


class WebReadingFixture(ReadingFixture):
    """Render Boards pages as a logged-in account or an anonymous visitor."""

    def web_request(self, user, path="/", method="get", data=None):
        request = self.request(AnonymousUser() if user is None else user, path, method, data)
        request._messages = FallbackStorage(request)
        return request

    def render(self, view, user, path="/", request=None, **kwargs):
        request = request or self.web_request(user, path)
        response = view.as_view()(request, **kwargs)
        response.render()
        return response

    def submit(self, view, user, data=None, **kwargs):
        request = self.web_request(user, "/", "post", data)
        return request, view.as_view()(request, **kwargs)

    def post_page(self, post, user="account", request=None):
        user = self.account if user == "account" else user
        response = self.render(
            PostDetailView, user, request=request, pk=post.board_id, post_id=post.pk
        )
        return response.content.decode()

    def board_page(self, user="account", board=None, query="", request=None):
        user = self.account if user == "account" else user
        board = board or self.general
        response = self.render(
            BoardDetailView, user, path=f"/{query}", request=request, pk=board.pk
        )
        return response.content.decode()

    def url(self, post):
        return reverse(
            "evennia_boards:post-detail", kwargs={"pk": post.board_id, "post_id": post.pk}
        )

    def unread_badge_on(self, post, html):
        """True when the link to ``post`` carries an Unread badge.

        The badge sits inside the link, so its accessible name says "Unread"
        (#372).
        """
        pattern = re.escape(f'href="{self.url(post)}">') + (
            r'[^<]* <span class="badge badge-primary">Unread</span></a>'
        )
        return re.search(pattern, html) is not None

    def head(self, view, **kwargs):
        """Send a logged-in HEAD and finish its response, post-render callbacks included."""
        response = view.as_view()(self.web_request(self.account, method="head"), **kwargs)
        response.render()
        self.assertEqual(response.status_code, 200)

    def page_header(self, html):
        """The page header's markup: the heading column, then the actions column."""
        match = re.search(r'<div class="evennia-boards-page-header mb-3">(.*?)\n</div>', html, re.S)
        return match.group(1)

    def next_unread(self, html):
        match = re.search(r'Next unread on this board: <a href="([^"]+)">', html)
        return match.group(1) if match else None

    def actions(self, html, label):
        """The markup of one labelled action group, or None."""
        match = re.search(rf'role="group" aria-label="{label}">(.*?)</div>', html, re.S)
        return match.group(1) if match else None


@override_settings(ROOT_URLCONF=__name__)
class TestBoardPage(WebReadingFixture, EvenniaCommandTest):
    def test_lists_titles_numbers_authors_dates_in_bb_order_without_content(self):
        root = self.post("Root")
        reply = self.post("Re: Root", parent=root)
        later = self.post("Later")
        html = self.board_page()
        positions = [html.index(f'href="{self.url(post)}"') for post in (root, reply, later)]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("Re: #1", html)
        self.assertIn("Writer", html)
        self.assertIn(root.created_at.strftime("%Y-%m-%d"), html)
        self.assertNotIn("Root body", html)
        self.assertNotIn("Later body", html)
        self.assertNotIn('id="post-', html)

    def test_render_marks_nothing_and_never_raises_the_mark(self):
        self.posts(3)
        self.mark(1)
        with patch.object(presentation, "_raise_marks") as raise_marks:
            self.board_page()
            self.board_page()
            self.board_page(query="?show_replies=0")
        raise_marks.assert_not_called()
        self.assertEqual(read_marks(self.account), {self.general.pk: 1})
        self.assertEqual(self.receipts(), {})

    def test_shown_placeholders_are_read_only_after_render_and_hidden_posts_are_absent(self):
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        hidden = self.post("SECRET HIDDEN", author=self.hidden_author)
        visible = self.post("Visible")
        request = self.web_request(self.account)
        response = BoardDetailView.as_view()(request, pk=self.general.pk)
        self.assertEqual(self.receipts(), {hidden.pk: "ignored"})
        response.render()
        html = response.content.decode()
        self.assertEqual(self.receipts(), {hidden.pk: "ignored", placeholder.pk: "ignored"})
        self.assertIn(PLACEHOLDER, html)
        self.assertNotIn("SECRET", html)
        self.assertFalse(self.unread_badge_on(placeholder, html))
        self.assertTrue(self.unread_badge_on(visible, html))
        self.assertIn("1 unread", html)

    def test_unread_badges_count_and_button_follow_the_predicate(self):
        first, second, third = self.posts(3)
        self.call(CmdBoard(), "General/2")
        html = self.board_page()
        self.assertEqual(
            [self.unread_badge_on(post, html) for post in (first, second, third)],
            [True, False, True],
        )
        self.assertIn('<span class="badge badge-primary">2 unread</span>', html)
        self.assertIn("Mark board read", html)
        catch_up(self.account, [self.general.pk])
        html = self.board_page()
        self.assertNotIn("unread</span>", html)
        self.assertNotIn(">Unread<", html)
        self.assertNotIn("Mark board read", html)

    def test_mark_read_button_hidden_when_nothing_is_unread(self):
        self.posts(2)
        catch_up(self.account, [self.general.pk])
        self.assertNotIn("Mark board read", self.board_page())
        other = Board.objects.create(name="Other", order=2)
        self.post("SECRET PLACEHOLDER", board=other, author=self.placeholder_author)
        # The only unread post is a placeholder the page shows, so it is read now.
        html = self.board_page(board=other)
        self.assertNotIn("Mark board read", html)
        self.assertNotIn("unread", html)

    def test_show_replies_0_lists_top_level_and_leaves_replies_unread(self):
        root = self.post("Root")
        reply = self.post("SECRET REPLY", author=self.placeholder_author, parent=root)
        html = self.board_page(query="?show_replies=0")
        self.assertNotIn(self.url(reply), html)
        self.assertNotIn(PLACEHOLDER, html)
        self.assertEqual(self.receipts(), {})
        # The count covers the whole board, as the button does.
        self.assertIn("2 unread", html)
        self.assertIn('<a href="?show_replies=1">Show all posts</a>', html)

    def test_hidden_parent_with_visible_reply_lists_the_reply_with_the_hidden_label(self):
        root = self.post("SECRET ROOT", author=self.hidden_author)
        reply = self.post("Visible reply", parent=root)
        html = self.board_page()
        self.assertIn(HIDDEN_LABEL, html)
        self.assertIn(self.url(reply), html)
        self.assertNotIn(self.url(root), html)
        self.assertNotIn("SECRET", html)

    def test_archived_posts_are_not_listed_or_counted(self):
        archived, current = self.posts(2)
        archived.archive()
        html = self.board_page()
        self.assertNotIn(self.url(archived), html)
        self.assertIn(self.url(current), html)
        self.assertIn("1 unread", html)

    @override_settings(EVENNIA_WEB_STAFF_PREDICATE=STAFF)
    def test_staff_view_shows_hidden_authors_and_new_post_in_staff_actions_on_read_only_board(
        self,
    ):
        news = Board.objects.create(name="News", order=2, is_read_only=True)
        self.post("Staff can see this", board=news, author=self.hidden_author)
        html = self.board_page(board=news)
        self.assertIn("Staff can see this", html)
        self.assertIn("Hidden author", html)
        staff = self.actions(html, "Staff actions")
        self.assertIn(reverse("evennia_boards:post-create", args=[news.pk]), staff)
        self.assertNotIn("New Post", self.actions(html, "Player actions") or "")
        quiet = Board.objects.create(name="Quiet news", order=3, is_read_only=True)
        self.assertIn(
            "No posts yet. Only staff post on this board. Write the first one with New Post, "
            "or <code>+bb/post Quiet news=&lt;title&gt;</code> in game.",
            self.board_page(board=quiet),
        )

    def test_players_see_no_new_post_on_a_read_only_board(self):
        news = Board.objects.create(name="News", order=2, is_read_only=True)
        html = self.board_page(board=news)
        self.assertNotIn("New Post", html)
        self.assertIsNone(self.actions(html, "Staff actions"))

    def test_header_has_breadcrumb_in_content_one_way_back_and_grouped_actions(self):
        self.posts(1)
        html = self.board_page()
        self.assertEqual(html.count('aria-label="Breadcrumb"'), 1)
        self.assertIn('aria-current="page">General</li>', html)
        self.assertNotIn("All Boards", html)
        self.assertNotIn("Back to Boards", html)
        player = self.actions(html, "Player actions")
        self.assertIn("New Post", player)
        self.assertIn("Mark board read", player)
        self.assertIsNone(self.actions(html, "Staff actions"))
        self.assertIn('<span class="badge badge-secondary">OOC</span>', html)

    def test_actions_sit_right_of_the_heading_on_desktop_and_under_it_below_640px(self):
        (post,) = self.posts(1)
        for html in (self.board_page(), self.post_page(post)):
            header = self.page_header(html)
            order = [
                header.index('<div class="evennia-boards-page-header-main">'),
                header.index("<h1"),
                header.index('<div class="evennia-boards-page-header-actions">'),
                header.index('aria-label="Player actions"'),
            ]
            self.assertEqual(order, sorted(order))
        css = (
            Path(presentation.__file__).parent / "static/evennia_boards/css/evennia_boards.css"
        ).read_text()
        self.assertIn(
            ".evennia-boards-page-header { display: flex; align-items: flex-start; "
            "justify-content: space-between; }",
            css,
        )
        blocks = re.findall(r"@media \(max-width: 640px\) \{(.*?)\n\}", css, re.S)
        mobile = next(block for block in blocks if "evennia-boards-page-header" in block)
        self.assertIn(".evennia-boards-page-header { flex-direction: column; }", mobile)

    def test_actions_column_is_left_out_when_there_are_no_actions(self):
        (post,) = self.posts(1)
        for html in (self.board_page(user=None), self.post_page(post, user=None)):
            self.assertIn("evennia-boards-page-header-main", html)
            self.assertNotIn("evennia-boards-page-header-actions", html)

    def test_head_request_reads_nothing(self):
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        self.head(BoardDetailView, pk=self.general.pk)
        self.assertNotIn(placeholder.pk, self.receipts())
        self.board_page()
        self.assertEqual(self.receipts()[placeholder.pk], "ignored")

    def test_empty_state_names_new_post_and_command_and_read_only_says_staff_only(self):
        self.assertIn(
            "No posts yet. Write the first one with New Post, or <code>+bb/post "
            "General=&lt;title&gt;</code> in game.",
            self.board_page(),
        )
        news = Board.objects.create(name="News", order=2, is_read_only=True)
        html = self.board_page(board=news)
        self.assertIn("No posts yet. Only staff post on this board.</p>", html)
        self.assertIn('<span class="badge badge-warning">Read-only</span>', html)

    def test_anonymous_sees_titles_without_badges_button_or_writes(self):
        self.posts(2)
        self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        with patch.object(presentation, "_lock_account") as lock:
            html = self.board_page(user=None)
        lock.assert_not_called()
        self.assertIn("P1", html)
        self.assertNotIn("unread", html.lower())
        self.assertNotIn("Mark board read", html)
        self.assertNotIn("New Post", html)
        self.assertFalse(PostReadReceipt.objects.exists())
        self.assertFalse(BoardReadMark.objects.exists())


@override_settings(ROOT_URLCONF=__name__)
class TestPostPage(WebReadingFixture, EvenniaCommandTest):
    def test_opening_marks_only_that_post_read_and_replies_stay_unread(self):
        root = self.post("Root")
        replies = [self.post(f"Re: Root {number}", parent=root) for number in range(2)]
        later = self.post("Later")
        html = self.post_page(root)
        self.assertIn("Root body", html)
        self.assertEqual(self.receipts(), {root.pk: "opened"})
        self.assertEqual(self.unread(), [*(reply.pk for reply in replies), later.pk])
        self.assertTrue(all(self.unread_badge_on(reply, html) for reply in replies))
        self.assertEqual(read_marks(self.account), {})

    def test_shown_placeholder_replies_are_read_and_others_not(self):
        root = self.post("Root")
        shown = self.post("SECRET PLACEHOLDER", author=self.placeholder_author, parent=root)
        hidden = self.post("SECRET HIDDEN", author=self.hidden_author, parent=root)
        visible = self.post("Visible reply", parent=root)
        html = self.post_page(root)
        self.assertNotIn("SECRET", html)
        self.assertIn(PLACEHOLDER, html)
        self.assertNotIn(self.url(hidden), html)
        self.assertEqual(
            self.receipts(),
            {root.pk: "opened", shown.pk: "ignored", hidden.pk: "ignored"},
        )
        self.assertEqual(self.unread(), [visible.pk])

    def test_placeholder_root_is_ignored_not_opened_and_shows_no_author_or_body(self):
        root = self.post("SECRET ROOT", author=self.placeholder_author)
        html = self.post_page(root)
        self.assertIn(f"#1 {PLACEHOLDER}", html)
        self.assertNotIn("SECRET", html)
        self.assertNotIn("Author</dt>", html)
        self.assertNotIn("Placeholder author", html)
        self.assertEqual(self.receipts(), {root.pk: "ignored"})

    def test_hidden_root_with_visible_replies_shows_label_and_opens_nothing(self):
        root = self.post("SECRET ROOT", author=self.hidden_author)
        shown = self.post("SECRET PLACEHOLDER", author=self.placeholder_author, parent=root)
        visible = self.post("Visible reply", parent=root)
        with patch.object(self.account, "get_all_puppets", return_value=[self.char1]):
            html = self.post_page(root)
        self.assertIn(f'<h1 class="evennia-boards-heading">{HIDDEN_LABEL}</h1>', html)
        self.assertRegex(html, rf"<title>[^<]*{re.escape(HIDDEN_LABEL)}[^<]*</title>")
        self.assertNotIn("SECRET", html)
        self.assertNotIn("Reply</a>", html)
        self.assertNotIn("Edit</a>", html)
        self.assertIn(self.url(visible), html)
        self.assertEqual(self.receipts(), {root.pk: "ignored", shown.pk: "ignored"})
        self.assertEqual(self.unread(), [visible.pk])

    def test_hidden_root_without_visible_replies_is_404_like_the_command(self):
        root = self.post("SECRET ROOT", author=self.hidden_author)
        with self.assertRaises(Http404):
            self.post_page(root, user=None)
        self.assertFalse(PostReadReceipt.objects.exists())
        with self.assertRaises(Http404):
            self.post_page(root)
        self.assertEqual(self.receipts(), {root.pk: "ignored"})
        self.assertEqual(self.call(CmdBoard(), "General/1"), f"No post #1 on {self.general.name}.")

    def test_archived_post_and_post_from_another_board_are_404(self):
        archived, current = self.posts(2)
        archived.archive()
        other = Board.objects.create(name="Other", order=2)
        for staff in (False, True):
            predicate = STAFF if staff else None
            with (
                self.subTest(staff=staff),
                override_settings(EVENNIA_WEB_STAFF_PREDICATE=predicate),
            ):
                with self.assertRaises(Http404):
                    self.post_page(archived)
                with self.assertRaises(Http404):
                    self.render(PostDetailView, self.account, pk=other.pk, post_id=current.pk)
        self.assertEqual(self.receipts(), {})

    @override_settings(EVENNIA_WEB_STAFF_PREDICATE=STAFF)
    def test_staff_reader_bypasses_ignore_and_opens_the_post(self):
        hidden = self.post("Staff can read", author=self.hidden_author)
        html = self.post_page(hidden)
        self.assertIn("Staff can read body", html)
        self.assertEqual(self.receipts(), {hidden.pk: "opened"})

    def test_reopening_is_idempotent_and_never_downgrades_an_ignore_receipt(self):
        first, second = self.posts(2)
        self.post_page(first)
        self.post_page(first)
        self.assertEqual(PostReadReceipt.objects.filter(account=self.account).count(), 1)
        _save_receipts(self.account, [second.pk])
        self.post_page(second)
        self.assertEqual(self.receipts(), {first.pk: "opened", second.pk: "ignored"})
        self.assertEqual(read_marks(self.account), {})

    def test_never_raises_the_mark(self):
        first, _second, third = self.posts(3)
        self.mark(2)
        with patch.object(presentation, "_raise_marks") as raise_marks:
            self.post_page(first)
            self.post_page(third)
        raise_marks.assert_not_called()
        self.assertEqual(read_marks(self.account), {self.general.pk: 2})
        # An opened receipt is not written at or below the mark.
        self.assertEqual(self.receipts(), {third.pk: "opened"})

    def test_next_unread_link_points_at_the_next_unread_in_bb_order(self):
        first = self.post("First")
        self.post("SECRET HIDDEN", author=self.hidden_author)
        archived = self.post("Archived")
        already = self.post("Already read")
        reply = self.post("Re: First", parent=first)
        last = self.post("Last")
        archived.archive()
        commit_rendered_state(self.account, opened_ids=[already.pk])
        html = self.post_page(first)
        self.assertEqual(self.next_unread(html), self.url(reply))
        self.assertIn(f"#{reply.post_number} Re: First</a>", html)
        self.assertEqual(self.next_unread(self.post_page(reply)), self.url(last))
        self.assertIsNone(self.next_unread(self.post_page(last)))

    def test_next_unread_says_none_left(self):
        first, second = self.posts(2)
        self.post_page(first)
        html = self.post_page(second)
        self.assertIsNone(self.next_unread(html))
        self.assertIn("No more unread posts on this board.", html)

    def test_next_unread_matches_bb_new(self):
        other = Board.objects.create(name="Other", order=0)
        self.post("Elsewhere", board=other)
        self.subscribe()
        posts = self.posts(4)
        self.call(CmdBoard(), "General/2")
        html = self.post_page(posts[0])
        self.assertEqual(self.next_unread(html), self.url(posts[2]))
        self.assertIn("Post #3 — P3", self.call(CmdBoard(), "/new"))

    def test_next_unread_can_be_a_placeholder_and_stays_unread_until_opened(self):
        first = self.post("First")
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        html = self.post_page(first)
        self.assertEqual(self.next_unread(html), self.url(placeholder))
        self.assertIn(f"#2 {PLACEHOLDER}</a>", html)
        self.assertNotIn("SECRET", html)
        self.assertNotIn(placeholder.pk, self.receipts())
        self.post_page(placeholder)
        self.assertEqual(self.receipts()[placeholder.pk], "ignored")

    def test_reply_and_edit_actions_live_here_in_player_and_staff_groups(self):
        own = self.post("Mine", author=self.char1)
        theirs = self.post("Theirs")
        html = self.post_page(own)
        player = self.actions(html, "Player actions")
        self.assertIn(reverse("evennia_boards:post-reply", args=[own.board_id, own.pk]), player)
        self.assertIn(reverse("evennia_boards:post-edit", args=[own.board_id, own.pk]), player)
        self.assertIsNone(self.actions(html, "Staff actions"))
        html = self.post_page(theirs)
        self.assertNotIn("Edit</a>", html)
        self.assertIn("Reply</a>", self.actions(html, "Player actions"))

        with override_settings(EVENNIA_WEB_STAFF_PREDICATE=STAFF):
            staff = self.actions(self.post_page(theirs), "Staff actions")
            self.assertIn(
                reverse("evennia_boards:post-edit", args=[theirs.board_id, theirs.pk]), staff
            )

        news = Board.objects.create(name="News", order=2, is_read_only=True)
        notice = self.post("Notice", board=news)
        html = self.post_page(notice)
        self.assertNotIn("Reply</a>", html)
        self.assertIn("No replies yet. Only staff reply on this board.</li>", html)
        with override_settings(EVENNIA_WEB_STAFF_PREDICATE=STAFF):
            html = self.post_page(notice)
        self.assertIsNone(self.actions(html, "Player actions"))
        self.assertIn(
            "No replies yet. Only staff reply on this board. Use Reply, or "
            "<code>+bb/reply News/1</code> in game.",
            html,
        )
        self.assertIn(
            reverse("evennia_boards:post-reply", args=[news.pk, notice.pk]),
            self.actions(html, "Staff actions"),
        )

        anonymous = self.post_page(theirs, user=None)
        self.assertNotIn("Reply</a>", anonymous)
        self.assertNotIn("Edit</a>", anonymous)
        self.assertIn("No replies yet.</li>", anonymous)

    def test_empty_replies_name_the_reply_action_and_command(self):
        (post,) = self.posts(1)
        self.assertIn(
            "No replies yet. Use Reply, or <code>+bb/reply General/1</code> in game.",
            self.post_page(post),
        )

    def test_reply_to_hidden_parent_has_label_and_no_parent_link(self):
        root = self.post("SECRET ROOT", author=self.hidden_author)
        reply = self.post("Visible reply", parent=root)
        html = self.post_page(reply)
        self.assertIn(f'<dd class="col-sm-10">{HIDDEN_LABEL}</dd>', html)
        self.assertNotIn(self.url(root), html)
        self.assertNotIn("SECRET", html)

    def test_reply_to_archived_parent_shows_number_without_link(self):
        root = self.post("Old root")
        reply = self.post("Re: Old root", parent=root)
        html = self.post_page(reply)
        self.assertIn(f'<a href="{self.url(root)}">#1 &mdash; Old root</a>', html)
        root.archive()
        html = self.post_page(reply)
        self.assertIn("#1 &mdash; Old root</dd>", html)
        self.assertNotIn(self.url(root), html)

    def test_anonymous_can_read_and_creates_no_read_state(self):
        root = self.post("Root")
        self.post("SECRET PLACEHOLDER", author=self.placeholder_author, parent=root)
        self.post("SECRET HIDDEN", author=self.hidden_author, parent=root)
        with patch.object(presentation, "_lock_account") as lock:
            html = self.post_page(root, user=None)
        lock.assert_not_called()
        self.assertIn("Root body", html)
        self.assertNotIn("Next unread", html)
        self.assertNotIn("No more unread", html)
        self.assertNotIn(">Unread<", html)
        self.assertFalse(PostReadReceipt.objects.exists())
        self.assertFalse(BoardReadMark.objects.exists())

    def test_offline_roster_visitor_reads_for_the_logged_in_account(self):
        self.offline_roster()
        first, second = self.posts(2)
        html = self.post_page(first)
        self.assertEqual(self.receipts(), {first.pk: "opened"})
        self.assertEqual(self.next_unread(html), self.url(second))
        self.assertEqual(self.receipts(self.account2), {})

    def test_head_request_opens_nothing(self):
        root = self.post("Root")
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author, parent=root)
        self.head(PostDetailView, pk=root.board_id, post_id=root.pk)
        self.assertEqual(self.receipts(), {})
        self.post_page(root)
        self.assertEqual(self.receipts(), {root.pk: "opened", placeholder.pk: "ignored"})

    def test_date_is_utc_whatever_the_active_timezone(self):
        root = self.post("Root")
        Post.objects.filter(pk=root.pk).update(created_at=datetime(2026, 1, 2, 12, 0, tzinfo=UTC))
        with timezone.override("America/Los_Angeles"):
            html = self.post_page(root)
        self.assertIn("2026-01-02 12:00 UTC", html)
        self.assertNotIn("04:00", html)

    def test_breadcrumb_is_the_one_way_back(self):
        (post,) = self.posts(1)
        html = self.post_page(post)
        self.assertEqual(html.count('aria-label="Breadcrumb"'), 1)
        board_url = reverse("evennia_boards:board-detail", args=[self.general.pk])
        self.assertEqual(html.count(f'href="{board_url}"'), 1)
        self.assertIn('aria-current="page">Post #1</li>', html)
        self.assertNotIn("Back to", html)
        self.assertIn("<title>", html)
        self.assertIn("Post #1: P1", html)


@override_settings(ROOT_URLCONF=__name__)
class TestMarkBoardRead(WebReadingFixture, EvenniaCommandTest):
    def mark_read(self, user="account", board=None):
        user = self.account if user == "account" else user
        board = board or self.general
        return self.submit(BoardMarkReadView, user, pk=board.pk)

    def test_post_matches_bb_catchup(self):
        self.posts(3)
        self.post("SECRET HIDDEN", author=self.hidden_author)
        self.post("Archived").archive()
        _request, response = self.mark_read()
        self.assertEqual(response.status_code, 302)
        self.call(CmdBoard(), "/catchup General", "Marked General read.", caller=self.char2)
        self.assertEqual(read_marks(self.account), {self.general.pk: 4})
        self.assertEqual(read_marks(self.account2), read_marks(self.account))
        later = self.post("Later")
        self.assertEqual(self.unread(), [later.pk])
        self.assertEqual(self.unread(self.char2), [later.pk])

    def test_get_is_refused_with_405_for_players_and_anonymous(self):
        self.posts(2)
        for user in (self.account, AnonymousUser()):
            for method in ("get", "head"):
                with self.subTest(user=user, method=method):
                    request = self.web_request(user, "/", method)
                    response = BoardMarkReadView.as_view()(request, pk=self.general.pk)
                    self.assertEqual(response.status_code, 405)
        self.assertFalse(BoardReadMark.objects.exists())

    def test_csrf_token_is_required(self):
        self.posts(1)
        request = self.web_request(self.account, "/", "post")
        view = BoardMarkReadView.as_view()
        refused = CsrfViewMiddleware(lambda r: None).process_view(
            request, view, (), {"pk": self.general.pk}
        )
        self.assertEqual(refused.status_code, 403)
        self.assertFalse(getattr(view, "csrf_exempt", False))
        self.assertFalse(BoardReadMark.objects.exists())
        html = self.board_page()
        form = re.search(r'<form method="post" action="([^"]+/mark-read/)".*?</form>', html, re.S)
        self.assertEqual(
            form.group(1), reverse("evennia_boards:board-mark-read", args=[self.general.pk])
        )
        self.assertIn('name="csrfmiddlewaretoken"', form.group(0))

    def test_success_message_and_redirect_to_board_page(self):
        self.posts(2)
        request, response = self.mark_read()
        board_url = reverse("evennia_boards:board-detail", args=[self.general.pk])
        self.assertEqual(response["Location"], board_url)
        # The board page the browser follows to shows the message.
        follow = self.web_request(self.account, board_url)
        follow._messages = request._messages
        self.assertIn("Marked General read.", self.board_page(request=follow))
        request, _response = self.mark_read()
        self.assertEqual([str(m) for m in get_messages(request)], ["Marked General read."])

    def test_repeated_post_is_idempotent(self):
        self.posts(2)
        first, _ = self.mark_read()
        second, _ = self.mark_read()
        self.assertEqual(
            [str(m) for m in get_messages(first)], [str(m) for m in get_messages(second)]
        )
        self.assertEqual(list(BoardReadMark.objects.values_list("post_number", flat=True)), [2])

    def test_posts_after_mark_read_stay_unread_and_bring_the_button_back(self):
        self.posts(2)
        self.mark_read()
        self.assertNotIn("Mark board read", self.board_page())
        later = self.post("Later")
        html = self.board_page()
        self.assertIn("Mark board read", html)
        self.assertTrue(self.unread_badge_on(later, html))
        self.assertEqual(self.unread(), [later.pk])

    def test_anonymous_post_redirects_to_login_and_writes_nothing(self):
        self.posts(1)
        _request, response = self.mark_read(user=None)
        self.assertEqual(response.status_code, 302)
        board_url = reverse("evennia_boards:board-detail", args=[self.general.pk])
        login_url = resolve_url(settings.LOGIN_URL)
        self.assertEqual(login_url, "/auth/login/")
        self.assertEqual(response["Location"], f"{login_url}?next={board_url}")
        self.assertFalse(BoardReadMark.objects.exists())

    def test_unknown_board_is_404(self):
        with self.assertRaises(Http404):
            self.submit(BoardMarkReadView, self.account, pk=self.general.pk + 100)
        self.assertFalse(BoardReadMark.objects.exists())

    def test_mark_read_and_post_page_leave_alert_state_alone(self):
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
        self.board_page()
        self.post_page(posts[1])
        self.mark_read()
        self.assertEqual(snapshot(), before)

    def test_account_without_pk_writes_nothing(self):
        (post,) = self.posts(1)
        loner = _character("Loner")
        policy = PolicyContext(loner, staff=False)
        self.assertIsNone(policy.account)
        with patch.object(presentation, "_lock_account") as lock:
            self.assertEqual(catch_up(None, [self.general.pk]), {})
            policy.commit_thread(policy.open_thread(post))
            self.assertEqual(presentation.unread_on_board(policy, self.general.pk), [])
        lock.assert_not_called()
        self.assertFalse(PostReadReceipt.objects.exists())
        self.assertFalse(BoardReadMark.objects.exists())


@override_settings(ROOT_URLCONF=__name__)
class TestWebAndGameAgree(WebReadingFixture, EvenniaCommandTest):
    def test_post_read_on_the_website_is_skipped_by_bb_new(self):
        self.subscribe()
        first, _second = self.posts(2)
        self.post_page(first)
        self.assertIn("Post #2 — P2", self.call(CmdBoard(), "/new"))
        self.assertIn("You have no unread posts", self.call(CmdBoard(), "/new"))

    def test_post_read_with_bb_new_shows_read_on_the_website(self):
        self.subscribe()
        first, second, third = self.posts(3)
        self.assertEqual(self.web_unread(self.account), 3)
        self.assertIn("Post #1 — P1", self.call(CmdBoard(), "/new"))
        html = self.board_page()
        self.assertFalse(self.unread_badge_on(first, html))
        self.assertTrue(self.unread_badge_on(second, html))
        self.assertEqual(self.web_unread(self.account), 2)
        self.call(CmdBoard(), "General/2")
        self.assertEqual(self.next_unread(self.post_page(first)), self.url(third))

    def test_direct_bb_read_and_post_page_write_the_same_receipts(self):
        root = self.post("Root")
        self.post("SECRET PLACEHOLDER", author=self.placeholder_author, parent=root)
        self.post("SECRET HIDDEN", author=self.hidden_author, parent=root)
        self.post("Visible reply", parent=root)
        elsewhere = self.post("SECRET ELSEWHERE", author=self.hidden_author)
        self.call(CmdBoard(), "General/1")
        self.post_page(root, user=self.account2)
        in_game, on_web = self.receipts(), self.receipts(self.account2)
        self.assertEqual(in_game, on_web)
        self.assertEqual(sorted(in_game.values()), ["ignored", "ignored", "opened"])
        self.assertNotIn(elsewhere.pk, in_game)
        self.assertNotIn(elsewhere.pk, on_web)


@override_settings(ROOT_URLCONF=__name__)
class TestWritingRedirects(WebReadingFixture, EvenniaCommandTest):
    def write(self, view, data, **kwargs):
        request, response = self.submit(view, self.account, data, **kwargs)
        return request, response, [str(message) for message in get_messages(request)]

    def test_new_post_goes_to_its_page_with_a_message_and_is_read(self):
        self.posts(2)
        before = self.web_unread(self.account)
        request, response = self.submit(
            PostCreateView,
            self.account,
            {"title": "Fresh", "content": "Fresh words"},
            pk=self.general.pk,
        )
        created = Post.objects.get(title="Fresh")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.url(created))
        self.assertEqual(self.receipts()[created.pk], "opened")
        follow = self.web_request(self.account, self.url(created))
        follow._messages = request._messages
        html = self.post_page(created, request=follow)
        self.assertIn("Post created on General.", html)
        self.assertIn("Fresh words", html)
        board = self.board_page()
        self.assertIn(self.url(created), board)
        self.assertFalse(self.unread_badge_on(created, board))
        self.assertEqual(self.web_unread(self.account), before)

    def test_reply_goes_to_the_reply_page_with_a_message(self):
        (parent,) = self.posts(1)
        _request, response, messages = self.write(
            PostReplyView,
            {"title": "Re: P1", "content": "Answer"},
            pk=self.general.pk,
            post_id=parent.pk,
        )
        reply = Post.objects.get(content="Answer")
        self.assertEqual(response["Location"], self.url(reply))
        self.assertEqual(messages, ["Reply posted on General."])
        self.assertEqual(self.receipts(), {reply.pk: "opened"})

    def test_edit_goes_to_the_post_page_with_a_message(self):
        own = self.post("Mine", author=self.char1)
        _request, response, messages = self.write(
            PostEditView,
            {"title": "Mine, edited", "content": "New words"},
            pk=self.general.pk,
            post_id=own.pk,
        )
        self.assertEqual(response["Location"], self.url(own))
        self.assertEqual(messages, ["Post updated."])
        own.refresh_from_db()
        self.assertEqual(own.content, "New words")

    def test_invalid_submit_stays_on_the_form(self):
        _request, response, messages = self.write(
            PostCreateView, {"title": "Empty", "content": "  "}, pk=self.general.pk
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(messages, [])
        self.assertFalse(Post.objects.exists())


@override_settings(ROOT_URLCONF=__name__)
class TestAccessibleForms(WebReadingFixture, EvenniaCommandTest):
    def form_page(self, view, path="/", method="get", data=None, **kwargs):
        request = self.web_request(self.account, path, method, data)
        response = view.as_view()(request, **kwargs)
        response.render()
        return response.content.decode()

    def test_create_reply_and_edit_forms_use_the_shared_partials(self):
        own = self.post("Mine", author=self.char1)
        board_url = reverse("evennia_boards:board-detail", args=[self.general.pk])
        pages = {
            "create": (self.form_page(PostCreateView, pk=self.general.pk), board_url, "New Post"),
            "reply": (
                self.form_page(PostReplyView, pk=self.general.pk, post_id=own.pk),
                self.url(own),
                "Reply",
            ),
            "edit": (
                self.form_page(PostEditView, pk=self.general.pk, post_id=own.pk),
                self.url(own),
                "Edit",
            ),
        }
        for name, (html, cancel, crumb) in pages.items():
            with self.subTest(form=name):
                self.assertIn('id="id_title_errors"', html)
                self.assertIn('aria-describedby="id_title_errors', html)
                self.assertIn("(required)", html)
                self.assertIn("Posting as", html)
                self.assertIn('name="csrfmiddlewaretoken"', html)
                self.assertRegex(html, rf'<a href="{re.escape(cancel)}" class="[^"]*">\s*Cancel')
                self.assertEqual(html.count('aria-label="Breadcrumb"'), 1)
                self.assertIn(f'aria-current="page">{crumb}</li>', html)
        self.assertIn(f'<a href="{self.url(own)}">Post #1</a>', pages["reply"][0])
        self.assertIn(f'<a href="{self.url(own)}">Post #1</a>', pages["edit"][0])

    def test_field_errors_render_in_the_alert_region(self):
        html = self.form_page(
            PostCreateView, method="post", data={"title": "T", "content": ""}, pk=self.general.pk
        )
        region = re.search(r'<div id="id_content_errors"(.*?)</div>', html, re.S).group(1)
        self.assertIn('role="alert"', region)
        self.assertIn("This field is required.", region)


@override_settings(ROOT_URLCONF=__name__)
class TestBoardIndex(WebReadingFixture, EvenniaCommandTest):
    def index(self, user="account"):
        user = self.account if user == "account" else user
        return self.render(BoardListView, user, path="/boards/").content.decode()

    def row(self, html, board):
        """The index row for one board."""
        link = reverse("evennia_boards:board-detail", args=[board.pk])
        start = html.index(f'<a href="{link}">')
        return html[html.rindex("<tr", 0, start) : html.index("</tr>", start)]

    def test_last_post_cell_merges_title_author_and_date_and_links_the_post_page(self):
        self.post("Older")
        latest = self.post("Newest")
        html = self.index()
        self.assertNotIn("Last author", html)
        self.assertNotIn('scope="col">Type</th>', html)
        row = self.row(html, self.general)
        self.assertIn(f'<a href="{self.url(latest)}">Newest</a>', row)
        self.assertIn(f"Writer &middot; {latest.created_at:%Y-%m-%d %H:%M}", row)

    def test_last_post_link_opens_and_marks_the_post_read(self):
        self.posts(2)
        latest = self.post("Newest")
        html = self.index()
        self.assertIn("3 unread", html)
        href = re.search(r'<a href="(/boards/\d+/posts/\d+/)">Newest</a>', html).group(1)
        match = resolve(href)
        request = self.web_request(self.account, href)
        match.func(request, **match.kwargs).render()
        self.assertEqual(self.receipts(), {latest.pk: "opened"})
        self.assertIn("2 unread", self.index())

    def test_empty_board_shows_no_unattributed_or_read_and_names_new_post_and_bb_post(self):
        html = self.index()
        row = self.row(html, self.general)
        self.assertNotIn("Unattributed", row)
        self.assertNotIn(">Read<", row)
        self.assertNotIn("unread", row)
        self.assertIn(
            "No posts yet. Write one with New Post on the board's page, or "
            "<code>+bb/post</code> in game.",
            row,
        )

    def test_read_only_board_has_badge_and_staff_only_empty_state(self):
        news = Board.objects.create(name="News", order=2, is_read_only=True)
        row = self.row(self.index(), news)
        self.assertIn('<span class="badge badge-warning">Read-only</span>', row)
        self.assertIn("No posts yet. Only staff post on this board.</span>", row)
        self.assertNotIn("Read-only", self.row(self.index(), self.general))
        with override_settings(EVENNIA_WEB_STAFF_PREDICATE=STAFF):
            staff_row = self.row(self.index(), news)
        self.assertIn(
            "No posts yet. Only staff post on this board. Write one with New Post on the "
            "board's page, or <code>+bb/post</code> in game.</span>",
            staff_row,
        )

    def test_board_type_badge_ic_and_ooc(self):
        scenes = Board.objects.create(name="Scenes", order=2, board_type=Board.BoardType.IC)
        html = self.index()
        self.assertIn(
            '<span class="badge badge-secondary">OOC</span>', self.row(html, self.general)
        )
        self.assertIn('<span class="badge badge-info">IC</span>', self.row(html, scenes))

    def test_unread_badge_only_when_count_is_positive(self):
        self.posts(2)
        html = self.index()
        self.assertIn('<span class="badge badge-primary">2 unread</span>', html)
        # The board link's accessible name carries the count (#372).
        self.assertIn('>General<span class="sr-only">, 2 unread</span></a>', html)
        catch_up(self.account, [self.general.pk])
        html = self.index()
        self.assertIn(">General</a>", html)
        self.assertNotIn("unread</span>", html)
        self.assertNotIn(">Read<", html)
        self.assertNotIn("unread", self.index(user=None).lower())

    def test_head_request_reads_nothing(self):
        placeholder = self.post("SECRET PLACEHOLDER", author=self.placeholder_author)
        self.head(BoardListView)
        self.assertNotIn(placeholder.pk, self.receipts())
        self.index()
        self.assertEqual(self.receipts()[placeholder.pk], "ignored")

    def test_stacked_mobile_markup_keeps_headers_and_labels_every_shown_cell(self):
        Board.objects.create(name="Empty", order=2)
        self.posts(1)
        html = self.index()
        self.assertIn(
            '<div class="evennia-boards-table-scroll" role="region" '
            'aria-label="Bulletin boards" tabindex="0">',
            html,
        )
        self.assertEqual(html.count('role="columnheader" scope="col"'), 4)
        body = html[html.index("<tbody") : html.index("</tbody>")]
        cells = re.findall(r"<td([^>]*)>(.*?)</td>", body, re.S)
        self.assertEqual(len(cells), 8)
        for attrs, content in cells:
            if "evennia-boards-cell-empty" in attrs:
                self.assertEqual(content, "")
            else:
                self.assertTrue(
                    content.startswith(
                        '<span class="evennia-boards-cell-label" aria-hidden="true">'
                    ),
                    content,
                )
        self.assertEqual(sum("evennia-boards-cell-empty" in attrs for attrs, _ in cells), 1)

    def test_stylesheet_stacks_rows_and_hides_empty_cells_below_640px(self):
        css = (
            Path(presentation.__file__).parent / "static/evennia_boards/css/evennia_boards.css"
        ).read_text()
        blocks = re.findall(r"@media \(max-width: 640px\) \{(.*?)\n\}", css, re.S)
        stack = next(block for block in blocks if "evennia-boards-table-stack" in block)
        self.assertIn(".evennia-boards-table-stack td", stack)
        self.assertIn("display: block", stack)
        self.assertIn(
            ".evennia-boards-table-stack .evennia-boards-cell-empty { display: none; }", stack
        )
