# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Account ownership, source checkpoints and standalone delivery boundaries."""

from datetime import timedelta
from importlib import import_module
from unittest.mock import Mock, patch

from django.apps import apps
from django.db import OperationalError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_boards.models import (
    Board,
    BoardReadMark,
    Post,
    PostReadReceipt,
    StandaloneNoticeClaim,
    Subscription,
    subscription_post_handling_ready,
)
from evennia_boards.notice_test_helpers import connected_session
from evennia_boards.notices import notify_login, post_committed, prepare_account
from evennia_boards.presentation import catch_up, commit_rendered_state
from evennia_links.notices import NoticeContext, RouteResult

SOURCE = {"boards": "evennia_boards.integrations.notices.BoardNoticeSource"}
urlpatterns = [
    path("", include(("evennia_boards.urls", "evennia_boards"))),
    *evennia_default_urlpatterns,
]


def project_for(account):
    """Read another account's live Inbox projection."""
    from evennia_notices.services import project

    return project(NoticeContext(account))


@override_settings(ROOT_URLCONF=__name__, LINKS_NOTICE_SOURCES=SOURCE, NOTICES_ENABLED=True)
class BoardsActivityTests(EvenniaTest):
    """Exercise Boards on the real optional Inbox when installed."""

    def setUp(self):
        super().setUp()
        if not apps.is_installed("evennia_notices"):
            self.skipTest("Inbox is physically optional")
        self.board = Board.objects.create(name="Activity")
        self.subscription = Subscription.objects.create(account=self.account, board=self.board)
        self.context = NoticeContext(self.account)

    def post(self, board=None, *, author=None, live=True):
        """Use the public creator with isolated on-commit dispatch."""
        with self.captureOnCommitCallbacks(execute=live):
            return Post.create_post(board or self.board, author, "Private title", "Private prose")

    def alerts(self):
        """Read live Inbox projection with no selected character."""
        from evennia_notices.services import project

        return project(self.context)

    def alerts_for_history(self):
        """Read retained source history for this account."""
        from evennia_notices.services import project

        return project(self.context, status="history")

    def test_new_activity_replaces_only_its_board_alert(self):
        from evennia_notices.services import mutate

        other = Board.objects.create(name="Another board")
        Subscription.objects.create(account=self.account, board=other)
        first = self.post()
        second = self.post(other)
        third = self.post(author=self.char2)
        by_post = {event.payload["post"]: row for row in self.alerts() for event in row.events}
        self.assertEqual(set(by_post), {first.pk, second.pk, third.pk})
        self.assertEqual(by_post[third.pk].text, "New activity on Activity")
        self.subscription.refresh_from_db()
        checkpoint = self.subscription.last_notified_at
        mutate(self.context, by_post[third.pk].notice.public_ref, "clear")
        prepare_account(self.account.pk)
        self.assertEqual([row.events[0].payload["post"] for row in self.alerts()], [second.pk])
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.last_notified_at, checkpoint)
        self.assertFalse(PostReadReceipt.objects.filter(reason="ignored").exists())
        self.assertFalse(BoardReadMark.objects.exists())

    def test_board_read_path_survives_notices_without_activity_module(self):
        import builtins

        original_import = builtins.__import__

        def prior_notices_import(name, *args, **kwargs):
            if name == "evennia_notices.board_activity":
                raise ImportError("simulated prior Notices wheel")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=prior_notices_import):
            post = self.post()
            alerts = self.alerts()
            self.assertEqual(
                [event.payload["post"] for row in alerts for event in row.events],
                [post.pk],
            )
            commit_rendered_state(self.account, opened_ids={post.pk})
            self.assertFalse(self.alerts())

    def test_maintenance_restores_read_history_before_retention_expiry(self):
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, DeliveryReceipt
        from evennia_notices.services import maintain

        post = self.post(author=self.char2)
        delivery = BoardPostDelivery.objects.get(
            activity__account=self.account,
            activity__post_id=post.pk,
            source="boards",
        )
        receipt_id = delivery.receipt_id
        event_id = delivery.receipt.stored_event_id
        # A prior Notices wheel does not receive the Board read-resolution hook.
        with patch("evennia_boards.presentation._resolve_notice_activity", return_value=0):
            commit_rendered_state(self.account, opened_ids={post.pk})
        self.assertTrue(PostReadReceipt.objects.filter(account=self.account, post=post).exists())
        receipt = DeliveryReceipt.objects.get(pk=receipt_id)
        self.assertIsNone(receipt.stored_event.read_at)

        maintain()

        delivery.refresh_from_db()
        receipt.refresh_from_db()
        self.assertEqual(receipt.stored_event_id, event_id)
        self.assertEqual(delivery.state, BoardPostDelivery.State.RESOLVED)
        self.assertEqual(delivery.activity.state, BoardPostActivity.State.RESOLVED)
        self.assertIsNotNone(receipt.stored_event.read_at)
        self.assertFalse(self.alerts())
        [history] = self.alerts_for_history()
        self.assertEqual(history.events[0].event_id, receipt.event_id)
        self.assertFalse(history.unread)
        maintain(timezone.now() + timedelta(days=60))
        receipt.refresh_from_db()
        self.assertIsNone(receipt.stored_event_id)
        self.assertFalse(self.alerts_for_history())

    @override_settings(
        LINKS_NOTICE_SOURCES={**SOURCE, "topics": "evennia_notices.topics.TopicsSource"}
    )
    def test_unavailable_post_reservation_defers_without_checkpoint(self):
        from django.db.models.query import QuerySet

        post = self.post(author=self.char2, live=False)
        previous = self.subscription.discovery_post_id
        original = QuerySet.select_for_update
        requested = []

        def busy(query, *args, **kwargs):
            if query.model is Post:
                requested.append(kwargs.get("nowait", False))
                raise OperationalError("Post witness is held")
            return original(query, *args, **kwargs)

        with (
            patch.object(connection.features, "has_select_for_update_nowait", True),
            patch.object(QuerySet, "select_for_update", busy),
        ):
            prepare_account(self.account.pk)
        self.assertEqual(requested, [True])
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.discovery_post_id, previous)
        self.assertFalse(self.alerts())
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], post.pk)

    def test_own_posts_do_not_alert_or_renew_the_board_alert(self):
        self.account.characters.add(self.char1)
        self.post(author=self.char1)
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts(), [])
        other = self.post(author=self.char2)
        self.post(author=self.char1)
        prepare_account(self.account.pk)
        self.assertEqual([row.events[0].payload["post"] for row in self.alerts()], [other.pk])

    def test_own_post_receipt_leaves_inbox_unchanged(self):
        self.account.characters.add(self.char1)
        Subscription.objects.create(account=self.account2, board=self.board)
        prepare_account(self.account.pk)
        self.subscription.refresh_from_db()
        before = Subscription.objects.filter(pk=self.subscription.pk).values().get()
        own = self.post(author=self.char1)
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(
            list(PostReadReceipt.objects.values_list("account_id", "post_id", "reason")),
            [(self.account.pk, own.pk, "opened")],
        )
        after = Subscription.objects.filter(pk=self.subscription.pk).values().get()
        self.assertEqual(after["inbox_witness_post_id"], before["inbox_witness_post_id"])
        [entry] = project_for(self.account2)
        self.assertEqual(entry.events[0].payload["post"], own.pk)

    def test_reads_before_discovery_do_not_create_board_inbox_alerts(self):
        opened = self.post(live=False)
        commit_rendered_state(self.account, opened_ids=[opened.pk])
        catch_up(self.account, [self.board.pk])
        prepare_account(self.account.pk)
        self.assertFalse(self.alerts())
        ignored = self.post(live=False)
        PostReadReceipt.objects.create(account=self.account, post=ignored, reason="ignored")
        prepare_account(self.account.pk)
        self.assertFalse(self.alerts())

    def test_other_accounts_ignore_receipt_does_not_hide_my_witness(self):
        post = self.post(live=False)
        PostReadReceipt.objects.create(account=self.account2, post=post, reason="ignored")
        prepare_account(self.account.pk)
        self.assertEqual([row.events[0].payload["post"] for row in self.alerts()], [post.pk])

    def test_retained_board_history_renders_after_board_is_deleted(self):
        from evennia_notices.services import mutate

        self.post(author=self.char2)
        [item] = self.alerts()
        mutate(self.context, item.notice.public_ref, "clear")
        self.board.delete()

        [history] = self.alerts_for_history()
        self.assertEqual(history.text, "New activity on a board you followed.")

    def test_handled_marker_waits_for_timestamp_readers_and_unrelated_frozen_ranges(self):
        from evennia_boards.models import StandaloneNoticeClaim, SubscriptionPostHandling
        from evennia_boards.notices import _cleanup_handled_markers, _legacy_activity

        now = timezone.now()
        older = self.post(live=False)
        handled = self.post(live=False)
        Post.objects.filter(pk=older.pk).update(created_at=now - timedelta(minutes=2))
        Post.objects.filter(pk=handled.pk).update(created_at=now - timedelta(minutes=1))
        older.refresh_from_db()
        handled.refresh_from_db()
        SubscriptionPostHandling.objects.create(
            subscription=self.subscription,
            post_id=handled.pk,
            post_created_at=handled.created_at,
            reason=SubscriptionPostHandling.Reason.TOPICS,
        )
        old_timestamp = now - timedelta(minutes=3)
        Subscription.objects.filter(pk=self.subscription.pk).update(
            discovery_post_id=handled.pk,
            last_notified_at=old_timestamp,
        )
        self.subscription.refresh_from_db()
        StandaloneNoticeClaim.objects.create(
            account=self.account,
            ranges={str(self.subscription.pk): [0, older.pk, None]},
        )

        self.assertEqual(self.subscription.unread_count(), 1)
        self.assertEqual(_cleanup_handled_markers(self.subscription), 0)
        self.assertTrue(
            SubscriptionPostHandling.objects.filter(
                subscription=self.subscription, post_id=handled.pk
            ).exists()
        )
        self.assertEqual(
            _legacy_activity(self.account, {str(self.subscription.pk): [0, older.pk, None]}),
            [(self.board, 1)],
        )

        Subscription.objects.filter(pk=self.subscription.pk).update(
            last_notified_at=handled.created_at
        )
        self.subscription.refresh_from_db()
        self.assertEqual(_cleanup_handled_markers(self.subscription), 1)
        self.assertFalse(
            SubscriptionPostHandling.objects.filter(
                subscription=self.subscription, post_id=handled.pk
            ).exists()
        )

    def test_gap_progress_survives_disabled_notices_without_standalone_replay(self):
        from evennia_boards.models import SubscriptionPostHandling
        from evennia_boards.notices import RetryDiscovery, _legacy_activity, _scope
        from evennia_boards.presentation import unread_post_count
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import project

        older = self.post(live=False)
        newer = self.post(live=False)
        older_time = timezone.now() - timedelta(minutes=2)
        newer_time = timezone.now() - timedelta(minutes=1)
        Post.objects.filter(pk=older.pk).update(created_at=older_time)
        Post.objects.filter(pk=newer.pk).update(created_at=newer_time)
        older.refresh_from_db()
        newer.refresh_from_db()

        from evennia_notices import board_activity

        route_board_post = board_activity.route_board_post

        def defer_only_older(account, subscription, post, event, **kwargs):
            if post[0] == older.pk:
                raise RetryDiscovery("older post is temporarily unresolved")
            return route_board_post(account, subscription, post, event, **kwargs)

        with patch(
            "evennia_notices.board_activity.route_board_post",
            side_effect=defer_only_older,
        ):
            prepare_account(self.account.pk, board_id=self.board.pk, fresh_post=newer.pk)

        self.subscription.refresh_from_db()
        self.assertIsNone(self.subscription.discovery_post_id)
        self.assertEqual(
            list(
                SubscriptionPostHandling.objects.filter(subscription=self.subscription).values_list(
                    "post_id", flat=True
                )
            ),
            [newer.pk],
        )
        self.assertEqual(
            DeliveryReceipt.objects.filter(
                source="boards", event_id__endswith=f"-{newer.pk}"
            ).count(),
            1,
        )
        self.assertEqual(
            unread_post_count(self.account, Post.objects.filter(pk__in=[older.pk, newer.pk])), 2
        )

        with override_settings(NOTICES_ENABLED=False):
            scope = _scope(self.subscription)
            self.assertEqual(
                _legacy_activity(self.account, {str(self.subscription.pk): scope}),
                [(self.board, 1)],
            )
            self.assertEqual(self.subscription.unread_count(), 1)

        prepare_account(self.account.pk)
        self.subscription.refresh_from_db()
        self.assertGreaterEqual(self.subscription.discovery_post_id, newer.pk)
        self.assertEqual(
            DeliveryReceipt.objects.filter(
                source="boards", event_id__endswith=f"-{newer.pk}"
            ).count(),
            1,
        )
        self.assertEqual(
            {event.payload["post"] for item in project(self.context) for event in item.events},
            {older.pk, newer.pk},
        )

    def test_marker_write_failure_rolls_back_receipt_and_hint_then_retries(self):
        from evennia_boards import notices
        from evennia_boards.models import SubscriptionPostHandling
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import set_preference

        set_preference(self.context, "boards", "immediate")
        post = self.post(live=False)
        original = notices.record_handled

        def fail_board_marker(subscription, candidate, reason):
            if reason == SubscriptionPostHandling.Reason.BOARDS:
                raise OperationalError("simulated marker write failure")
            return original(subscription, candidate, reason)

        with patch("evennia_notices.services._immediate") as send_hint:
            with (
                patch.object(notices, "record_handled", side_effect=fail_board_marker),
                self.captureOnCommitCallbacks(execute=True),
            ):
                post_committed(self.board.pk, post.pk)
            self.assertFalse(
                DeliveryReceipt.objects.filter(
                    source="boards", event_id__endswith=f"-{post.pk}"
                ).exists()
            )
            self.assertFalse(
                SubscriptionPostHandling.objects.filter(
                    subscription=self.subscription, post_id=post.pk
                ).exists()
            )
            send_hint.assert_not_called()

            with self.captureOnCommitCallbacks(execute=True):
                post_committed(self.board.pk, post.pk)

            self.assertEqual(
                DeliveryReceipt.objects.filter(
                    source="boards", event_id__endswith=f"-{post.pk}"
                ).count(),
                1,
            )
            self.assertEqual(
                SubscriptionPostHandling.objects.get(
                    subscription=self.subscription, post_id=post.pk
                ).reason,
                SubscriptionPostHandling.Reason.BOARDS,
            )
            send_hint.assert_called_once()

    def test_reading_resolves_inbox_alert_without_advancing_checkpoints(self):
        from evennia_boards.commands import CmdBoard

        self.post()
        self.post()
        alerts = [(row.notice.public_ref, row.events[0].payload) for row in self.alerts()]
        self.assertTrue(alerts)
        post_ids = {event.payload["post"] for row in self.alerts() for event in row.events}
        before = Subscription.objects.filter(pk=self.subscription.pk).values().get()
        for switch, args in (("new", ""), ("new", ""), ("catchup", "")):
            command = CmdBoard()
            command.caller = self.char1
            command.switches = [switch]
            command.args = args
            with patch.object(self.char1, "msg"):
                command.func()
        self.assertEqual(
            set(
                PostReadReceipt.objects.filter(account=self.account).values_list(
                    "reason", flat=True
                )
            ),
            {"opened"},
        )
        self.assertFalse(self.alerts())
        [history] = self.alerts_for_history()
        self.assertEqual({event.payload["post"] for event in history.events}, post_ids)
        after = Subscription.objects.filter(pk=self.subscription.pk).values().get()
        self.assertEqual(after, before)
        later = self.post()
        [alert] = self.alerts()
        self.assertEqual([event.payload["post"] for event in alert.events], [later.pk])

    def test_read_then_unread_does_not_reopen_covered_activity(self):
        from evennia_boards.presentation import unread_post_count
        from evennia_notices.models import BoardPostActivity

        older = self.post(author=self.char2)
        newer = self.post(author=self.char2)
        self.assertEqual(
            {event.payload["post"] for item in self.alerts() for event in item.events},
            {older.pk, newer.pk},
        )

        commit_rendered_state(self.account, opened_ids={older.pk})
        older_activity = BoardPostActivity.objects.get(account=self.account, post_id=older.pk)
        newer_activity = BoardPostActivity.objects.get(account=self.account, post_id=newer.pk)
        self.assertEqual(older_activity.state, BoardPostActivity.State.RESOLVED)
        self.assertEqual(newer_activity.state, BoardPostActivity.State.ACTIVE)

        # Model the future mark-unread transition after durable Inbox read
        # resolution. The Inbox decision remains settled while Boards is
        # unread again.
        PostReadReceipt.objects.filter(account=self.account, post=older).delete()
        self.assertEqual(
            unread_post_count(
                self.account,
                Post.objects.filter(pk=older.pk),
                persist_hidden=False,
            ),
            1,
        )
        prepare_account(self.account.pk)
        self.assertEqual(
            {event.payload["post"] for item in self.alerts() for event in item.events},
            {newer.pk},
        )

        commit_rendered_state(self.account, opened_ids={newer.pk})
        self.assertEqual(self.alerts(), [])
        self.assertEqual(
            {event.payload["post"] for item in self.alerts_for_history() for event in item.events},
            {older.pk, newer.pk},
        )
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=older.pk).state,
            BoardPostActivity.State.RESOLVED,
        )

    def test_clearing_alert_preserves_board_unread_state_and_never_replays(self):
        from evennia_boards.presentation import unread_posts
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery
        from evennia_notices.services import mutate

        post = self.post()
        [alert] = self.alerts()
        checkpoint = Subscription.objects.get(pk=self.subscription.pk).last_notified_at
        self.assertTrue(unread_posts(self.account, [post]))

        mutate(self.context, alert.notice.public_ref, "clear")

        self.assertFalse(self.alerts())
        self.assertTrue(unread_posts(self.account, [post]))
        self.assertFalse(BoardReadMark.objects.filter(account=self.account).exists())
        self.assertFalse(PostReadReceipt.objects.filter(account=self.account, post=post).exists())
        self.assertEqual(
            Subscription.objects.get(pk=self.subscription.pk).last_notified_at,
            checkpoint,
        )
        post_committed(self.board.pk, post.pk)
        prepare_account(self.account.pk)
        self.assertFalse(self.alerts())
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=post.pk).state,
            BoardPostActivity.State.ACKNOWLEDGED,
        )
        self.assertEqual(
            BoardPostDelivery.objects.get(account=self.account, activity__post_id=post.pk).state,
            BoardPostDelivery.State.ACKNOWLEDGED,
        )
        [history] = self.alerts_for_history()
        self.assertTrue(history.events[0].cleared_at)

    def test_rendered_hidden_placeholder_resolves_its_post_alert(self):
        from django.conf import settings
        from django.test import RequestFactory

        from evennia_boards.views import BoardDetailView
        from evennia_links.ignoring import ignore_mode_requested
        from evennia_notices.models import BoardPostActivity

        def placeholder(sender, viewer, sender_object, kind, **kwargs):
            return "placeholder"

        self.account.permissions.clear()
        self.account.is_superuser = False
        self.account.save()
        self.char1.permissions.clear()

        post = self.post(author=self.char2)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], post.pk)
        ignore_mode_requested.connect(placeholder, dispatch_uid="boards-notice-placeholder")
        try:
            request = RequestFactory().get(f"/boards/{self.board.pk}/")
            request.user = self.account
            request.session = import_module(settings.SESSION_ENGINE).SessionStore()
            response = BoardDetailView.as_view()(request, pk=self.board.pk)
            [projected] = response.context_data["posts"]
            self.assertTrue(projected.is_placeholder)
            self.assertEqual(projected.pk, post.pk)
            rendered = response.render()
            page = rendered.content.decode()
            self.assertIn("[A post by an ignored player.]", page)
            self.assertNotIn("Private title", page)
            self.assertNotIn("Private prose", page)
        finally:
            ignore_mode_requested.disconnect(dispatch_uid="boards-notice-placeholder")

        self.assertFalse(self.alerts())
        self.assertEqual(
            PostReadReceipt.objects.get(account=self.account, post=post).reason,
            PostReadReceipt.Reason.IGNORED,
        )
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=post.pk).state,
            BoardPostActivity.State.RESOLVED,
        )

    def test_per_post_read_resolves_only_that_accounts_covered_constituent(self):
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery

        Subscription.objects.create(account=self.account2, board=self.board)
        older = self.post()
        newer = self.post()

        [account_alert] = self.alerts()
        self.assertEqual(
            {event.payload["post"] for event in account_alert.events}, {older.pk, newer.pk}
        )
        self.assertEqual(
            set(
                BoardPostActivity.objects.filter(account=self.account).values_list(
                    "post_id", "state"
                )
            ),
            {(older.pk, "active"), (newer.pk, "active")},
        )

        commit_rendered_state(self.account, opened_ids={newer.pk})

        [account_alert] = self.alerts()
        self.assertEqual([event.payload["post"] for event in account_alert.events], [older.pk])
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=newer.pk).state,
            BoardPostActivity.State.RESOLVED,
        )
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=older.pk).state,
            BoardPostActivity.State.ACTIVE,
        )
        self.assertEqual(
            BoardPostDelivery.objects.filter(account=self.account, state="resolved").count(), 1
        )
        self.assertEqual(len(project_for(self.account2)[0].events), 2)

        commit_rendered_state(self.account, opened_ids={older.pk})

        self.assertFalse(self.alerts())
        [history] = self.alerts_for_history()
        self.assertEqual({event.payload["post"] for event in history.events}, {older.pk, newer.pk})

    def test_web_post_page_and_mark_read_resolve_only_covered_activity(self):
        from django.conf import settings
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from django.urls import reverse

        from evennia_boards.views import BoardDetailView, BoardMarkReadView, PostDetailView
        from evennia_notices.models import BoardPostActivity

        first = self.post()
        second = self.post()
        factory = RequestFactory()

        def request(method, url):
            req = getattr(factory, method)(url)
            req.user = self.account
            req.session = import_module(settings.SESSION_ENGINE).SessionStore()
            req._messages = FallbackStorage(req)
            return req

        board_url = reverse("evennia_boards:board-detail", args=[self.board.pk])
        BoardDetailView.as_view()(request("get", board_url), pk=self.board.pk).render()
        self.assertEqual(len(self.alerts()[0].events), 2)
        self.assertFalse(BoardReadMark.objects.filter(account=self.account).exists())

        post_url = reverse("evennia_boards:post-detail", args=[self.board.pk, first.pk])
        response = PostDetailView.as_view()(
            request("get", post_url), pk=self.board.pk, post_id=first.pk
        )
        self.assertEqual(len(self.alerts()[0].events), 2)
        response.render()
        self.assertEqual(
            dict(
                BoardPostActivity.objects.filter(account=self.account).values_list(
                    "post_id", "state"
                )
            ),
            {first.pk: BoardPostActivity.State.RESOLVED, second.pk: BoardPostActivity.State.ACTIVE},
        )
        self.assertContains(response, "Private prose")
        self.assertEqual([event.payload["post"] for event in self.alerts()[0].events], [second.pk])
        self.assertContains(
            response, reverse("evennia_boards:post-detail", args=[self.board.pk, second.pk])
        )
        self.assertFalse(BoardReadMark.objects.filter(account=self.account).exists())

        mark_url = reverse("evennia_boards:board-mark-read", args=[self.board.pk])
        response = BoardMarkReadView.as_view()(request("post", mark_url), pk=self.board.pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            set(
                BoardPostActivity.objects.filter(account=self.account).values_list(
                    "state", flat=True
                )
            ),
            {BoardPostActivity.State.RESOLVED},
        )
        self.assertFalse(self.alerts())

    def test_resubscribe_requires_fresh_inbox_activity(self):
        self.post()
        self.subscription.delete()
        sub = Subscription.objects.create(account=self.account, board=self.board)
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(sub.unread_count(), 1)
        post = self.post()
        self.assertEqual(self.alerts()[0].events[0].payload["post"], post.pk)

    def test_hidden_and_temporarily_invalid_witnesses_do_not_consume_older_activity(self):
        from evennia_notices import board_activity

        older = self.post(live=False)
        newest = self.post(live=False)
        original = board_activity.route_board_post

        def invalidate(account, subscription, post, event, **kwargs):
            if event.payload["post"] == newest.pk:
                Post.all_objects.filter(pk=newest.pk).update(is_archived=True)
                return RouteResult("retry")
            return original(account, subscription, post, event, **kwargs)

        with patch.object(board_activity, "route_board_post", side_effect=invalidate):
            prepare_account(self.account.pk)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], older.pk)

    def test_off_precedes_provider_failure(self):
        from evennia_boards import notices
        from evennia_boards.models import SubscriptionPostHandling
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import set_preference

        set_preference(self.context, "boards", "off")
        self.assertTrue(notices.subscription_post_handling_ready())
        with (
            patch("evennia_links.ignoring.notice_ignore_status", return_value="defer"),
            patch.object(notices, "record_handled", wraps=notices.record_handled) as handled,
        ):
            post = self.post(author=self.char2)
            prepare_account(self.account.pk)
        self.assertTrue(handled.called, handled.call_args_list)
        self.assertEqual(handled.call_args_list[0].args[2], SubscriptionPostHandling.Reason.OFF)
        self.assertEqual(self.alerts(), [])
        self.assertFalse(DeliveryReceipt.objects.filter(source="boards").exists())
        set_preference(self.context, "boards", "summary")
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts(), [])
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.discovery_post_id, post.pk)

    @override_settings(NOTICES_ROUTINE_LIMIT=1)
    def test_compaction_reevaluates_each_live_witness(self):
        from evennia_notices.models import NoticeEvent

        other = Board.objects.create(name="Other public board")
        Subscription.objects.create(account=self.account, board=other)
        self.post()
        self.post(other, author=self.char2)
        [item] = self.alerts()
        self.assertTrue(item.notice.is_compacted)
        self.assertEqual(len(item.events), 2)
        bad = NoticeEvent.objects.get(payload__board=other.pk)
        bad.actors = []
        bad.save(update_fields=["actors"])
        [item] = self.alerts()
        self.assertEqual(len(item.events), 1)
        self.assertEqual(item.text, "New activity on Activity")

    def test_previously_suppressed_duplicate_does_not_consume_older_valid_post(self):
        from evennia_boards.integrations.notices import POST_FIELDS, event_for
        from evennia_boards.models import SubscriptionPostHandling
        from evennia_links.notices import notify
        from evennia_notices.services import set_preference

        first = self.post(live=False)
        second = self.post(live=False)
        self.assertTrue(subscription_post_handling_ready())
        row = Post.objects.values_list(*POST_FIELDS).get(pk=second.pk)
        set_preference(self.context, "boards", "off")
        result = notify(self.account, source="boards", event=event_for(self.subscription, row))
        self.assertEqual(result.status, "suppressed")
        set_preference(self.context, "boards", "summary")
        from evennia_boards import notices

        with patch.object(notices, "record_handled", wraps=notices.record_handled) as handled:
            prepare_account(self.account.pk)
        self.assertTrue(handled.called, handled.call_args_list)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], first.pk)
        self.assertTrue(
            any(
                call.args[1][0] == second.pk
                and call.args[2] == SubscriptionPostHandling.Reason.SUPPRESSED
                for call in handled.call_args_list
            ),
            handled.call_args_list,
        )

    def cursors(self):
        return list(Subscription.objects.order_by("pk").values())

    def test_archiving_a_board_hides_its_alert_and_a_restore_brings_it_back(self):
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.models import NoticeEvent as StoredNotice
        from evennia_notices.services import maintain, snapshot_ignore

        first = self.post()
        [before] = self.alerts()
        cursors = self.cursors()
        # Written just before the archive, and not discovered yet.
        second = self.post(live=False)
        self.board.archive()
        self.assertEqual(self.alerts(), [])
        prepare_account(self.account.pk)
        maintain()
        snapshot_ignore(None, self.account)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.cursors(), cursors)
        self.assertEqual(StoredNotice.objects.count(), 1)
        self.assertFalse(PostReadReceipt.objects.exists())

        self.board.unarchive()
        [after] = self.alerts()
        self.assertEqual(after.notice.public_ref, before.notice.public_ref)
        self.assertTrue(after.unread)
        self.assertEqual([event.payload["post"] for event in after.events], [first.pk])
        prepare_account(self.account.pk)
        [item] = self.alerts()
        self.assertEqual({event.payload["post"] for event in item.events}, {first.pk, second.pk})
        self.assertEqual(DeliveryReceipt.objects.filter(source="boards").count(), 2)

    def test_reading_an_archived_boards_post_by_link_settles_its_alert(self):
        post = self.post()
        self.board.archive()
        commit_rendered_state(self.account, opened_ids=[post.pk])
        self.assertEqual(len(self.alerts_for_history()), 1)
        self.board.unarchive()
        self.assertEqual(self.alerts(), [])

    def test_an_ignore_changed_while_archived_still_applies_after_a_restore(self):
        from evennia_links.ignoring import ignore_mode_requested

        self.post(author=self.char2)
        self.assertEqual(len(self.alerts()), 1)
        self.board.archive()

        def hide(sender, viewer, sender_object, kind, **kwargs):
            return "hide" if sender_object == self.char2 else None

        ignore_mode_requested.connect(hide, weak=False, dispatch_uid="archived-board-ignore")
        self.addCleanup(ignore_mode_requested.disconnect, dispatch_uid="archived-board-ignore")
        self.board.unarchive()
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts(), [])

    def test_a_standalone_claim_for_an_archived_board_waits_for_the_restore(self):
        other = Board.objects.create(name="Another board")
        Subscription.objects.create(account=self.account, board=other)
        held, sent = self.post(live=False), self.post(other, live=False)
        with (
            override_settings(NOTICES_ENABLED=False),
            connected_session(self.account) as session,
            self.captureOnCommitCallbacks(execute=True),
        ):
            notify_login(self.account, session)
            session.get_account.return_value = None
        claim = StandaloneNoticeClaim.objects.get()
        key = str(self.subscription.pk)
        scope = claim.ranges[key]
        self.assertEqual(len(claim.ranges), 2)
        self.board.archive()
        for _ in range(2):
            prepare_account(self.account.pk)
            [pending] = StandaloneNoticeClaim.objects.filter(status="pending")
            self.assertEqual(pending.ranges, {key: scope})
            self.assertEqual([row.events[0].payload["post"] for row in self.alerts()], [sent.pk])
        self.board.unarchive()
        prepare_account(self.account.pk)
        self.assertFalse(StandaloneNoticeClaim.objects.filter(status="pending").exists())
        self.assertEqual(
            {row.events[0].payload["post"] for row in self.alerts()}, {held.pk, sent.pk}
        )

    def test_following_leaves_out_an_archived_board_and_keeps_the_subscription(self):
        from evennia_boards.integrations.following import provide

        def names():
            return [row.title for row in provide(None, self.context)["boards"]]

        self.assertEqual(names(), ["Activity"])
        self.board.archive()
        self.assertEqual(names(), [])
        self.board.unarchive()
        self.assertEqual(names(), ["Activity"])
        self.assertTrue(Subscription.objects.filter(pk=self.subscription.pk).exists())

    def test_topic_alerts_about_an_archived_boards_post_are_not_rendered(self):
        from evennia_boards.integrations.topics import render

        post = self.post()
        self.assertEqual(render(Post, post, self.context).text, "Private title")
        self.board.archive()
        self.assertIsNone(render(Post, Post.objects.get(pk=post.pk), self.context))

    def test_malformed_configured_source_does_not_fall_back(self):
        with (
            override_settings(LINKS_NOTICE_SOURCES={"boards": "broken.adapter.Source"}),
            connected_session(self.account) as session,
        ):
            post = self.post()
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_not_called()
        self.assertFalse(StandaloneNoticeClaim.objects.exists())
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], post.pk)

    def test_real_summary_and_immediate_listeners_use_one_owned_transport(self):
        from evennia.server.signals import SIGNAL_ACCOUNT_POST_LOGIN, SIGNAL_OBJECT_POST_PUPPET

        from evennia_notices.services import set_preference

        self.account.characters.add(self.char1)
        with connected_session(self.account) as session:
            session._notice_summaries = {}
            self.post()
            session.msg.assert_not_called()
            SIGNAL_ACCOUNT_POST_LOGIN.send(sender=self.account, session=session)
            session.get_puppet.return_value = self.char1
            SIGNAL_OBJECT_POST_PUPPET.send(sender=self.char1, session=session)
            self.assertEqual(session.msg.call_count, 1)
            self.assertEqual(
                session.msg.call_args.args[0],
                "Notices: Boards 1 unread.\nUse +notices for details.",
            )
            set_preference(self.context, "boards", "immediate")
            with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
                Post.create_post(self.board, None, "Private title", "Private prose")
                self.assertEqual(session.msg.call_count, 1)
            self.assertEqual(session.msg.call_count, 2)
            self.assertEqual(
                session.msg.call_args.args[0],
                "New activity on Activity\nUse +notices to read or manage this alert.",
            )
            set_preference(self.context, "boards", "off")
            self.post()
            self.assertEqual(session.msg.call_count, 2)

    def test_guest_disconnect_after_render_retries_without_durable_or_ephemeral_ack(self):
        from evennia.utils.create import create_account

        from evennia_boards.integrations.notices import BoardNoticeSource

        guest = create_account(
            "Disconnecting Boards Guest",
            None,
            "synthetic-password",
            typeclass="evennia.accounts.accounts.DefaultGuest",
        )
        subscription = Subscription.objects.create(account=guest, board=self.board)
        self.post(live=False)
        render = BoardNoticeSource.render
        with connected_session(guest) as session:
            session._boards_notice_positions = (None, {})

            def render_then_disconnect(source, events, context):
                value = render(source, events, context)
                session.get_account.return_value = None
                return value

            with patch.object(
                BoardNoticeSource, "render", autospec=True, side_effect=render_then_disconnect
            ):
                notify_login(guest, session)
            session.msg.assert_not_called()
            self.assertEqual(session._boards_notice_positions, (None, {}))
            session.get_account.return_value = guest
            notify_login(guest, session)
            session.msg.assert_called_once_with("New activity on Activity")
            notify_login(guest, session)
            session.msg.assert_called_once()
        subscription.refresh_from_db()
        self.assertIsNone(subscription.discovery_post_id)
        self.assertFalse(StandaloneNoticeClaim.objects.filter(account=guest).exists())

    def test_connected_guest_receives_strict_fresh_activity_ephemerally(self):
        from evennia.utils.create import create_account

        from evennia_notices.models import DeliveryReceipt

        guest = create_account(
            "Transient Boards Guest",
            None,
            "synthetic-password",
            typeclass="evennia.accounts.accounts.DefaultGuest",
        )
        subscription = Subscription.objects.create(account=guest, board=self.board)
        with connected_session(guest) as session:
            session._boards_notice_positions = (None, {})
            with patch("evennia_boards.notices.notice_ignore_status", return_value="suppress"):
                self.post(author=self.char2)
            session.msg.assert_not_called()
            self.post()
            notify_login(guest, session)
            session.msg.assert_called_once_with("New activity on Activity")
        subscription.refresh_from_db()
        self.assertIsNone(subscription.discovery_post_id)
        self.assertIsNone(subscription.last_notified_at)
        self.assertFalse(DeliveryReceipt.objects.filter(recipient__account=guest).exists())
        self.assertFalse(StandaloneNoticeClaim.objects.filter(account=guest).exists())
        self.assertFalse(PostReadReceipt.objects.filter(account=guest).exists())

    def test_retry_and_ambiguous_legacy_sender(self):
        from evennia_notices import board_activity

        with patch.object(
            board_activity, "route_board_post", return_value=RouteResult("retry")
        ) as route:
            system = self.post()
        route.assert_called_once()
        self.subscription.refresh_from_db()
        self.assertIsNone(self.subscription.discovery_post_id)
        Post.objects.create(board=self.board, post_number=2, title="Old system?", content="secret")
        prepare_account(self.account.pk)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], system.pk)
        system.archive()
        self.assertEqual(self.alerts(), [])

    def test_no_precommit_delivery_and_hard_deleted_display_number_reuse(self):
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            post = Post.create_post(self.board, None, "Private title", "Private prose")
            self.assertEqual(self.alerts(), [])
        old_number = post.post_number
        old_id = post.pk
        post.delete()
        next_post = self.post()
        self.assertEqual(next_post.post_number, old_number)
        self.assertGreater(next_post.pk, old_id)
        self.assertEqual(self.alerts()[0].events[0].payload["post"], next_post.pk)

    def test_delayed_fresh_callback_does_not_silently_consume_next_post(self):
        from evennia_notices.models import BoardPostDelivery, DeliveryReceipt
        from evennia_notices.services import set_preference

        set_preference(self.context, "boards", "immediate")
        first = self.post(live=False)
        second = self.post(live=False)
        self.account.characters.add(self.char1)
        with connected_session(self.account) as session:
            session._notice_summaries = {}
            session.get_puppet.return_value = self.char1
            with self.captureOnCommitCallbacks(execute=True):
                post_committed(self.board.pk, first.pk)
            self.assertEqual(session.msg.call_count, 1)
            with self.captureOnCommitCallbacks(execute=True):
                post_committed(self.board.pk, second.pk)
            self.assertEqual(session.msg.call_count, 2)
            with self.captureOnCommitCallbacks(execute=True):
                post_committed(self.board.pk, first.pk)
            self.assertEqual(session.msg.call_count, 2)
            self.assertEqual(
                [call.args[0] for call in session.msg.call_args_list],
                ["New activity on Activity\nUse +notices to read or manage this alert."] * 2,
            )
        [item] = self.alerts()
        self.assertEqual({event.payload["post"] for event in item.events}, {first.pk, second.pk})
        self.assertEqual(
            set(
                DeliveryReceipt.objects.filter(
                    source="boards",
                    event_id__in=(
                        f"boards-{self.subscription.pk}-{first.pk}",
                        f"boards-{self.subscription.pk}-{second.pk}",
                    ),
                ).values_list("event_id", flat=True)
            ),
            {
                f"boards-{self.subscription.pk}-{first.pk}",
                f"boards-{self.subscription.pk}-{second.pk}",
            },
        )
        self.assertEqual(
            BoardPostDelivery.objects.filter(
                account=self.account,
                source="boards",
                activity__post_id__in=(first.pk, second.pk),
                state=BoardPostDelivery.State.ACTIVE,
            ).count(),
            2,
        )
        self.assertFalse(
            DeliveryReceipt.objects.filter(source="boards", transfer_id__isnull=False).exists()
        )

    def test_no_write_standalone_scope_can_move_quietly_into_inbox(self):
        first = self.post(live=False)
        self.subscription.delete()
        self.subscription = Subscription.objects.create(account=self.account, board=self.board)
        newer = self.post(live=False)
        with (
            override_settings(NOTICES_ENABLED=False),
            connected_session(self.account) as session,
            self.captureOnCommitCallbacks(execute=True),
        ):
            notify_login(self.account, session)
            session.get_account.return_value = None
        self.assertEqual(StandaloneNoticeClaim.objects.get().status, "pending")
        prepare_account(self.account.pk)
        self.assertEqual(StandaloneNoticeClaim.objects.get().status, "transferred")
        self.assertEqual(self.alerts()[0].events[0].payload["post"], newer.pk)
        from evennia_notices.models import DeliveryReceipt

        self.assertFalse(DeliveryReceipt.objects.filter(event_id__endswith=f"-{first.pk}").exists())

    def test_pending_standalone_backlog_respects_new_subscription_inbox_start(self):
        self.subscription.delete()
        self.post(live=False)
        Subscription.objects.create(account=self.account, board=self.board)
        with (
            override_settings(NOTICES_ENABLED=False),
            connected_session(self.account) as session,
            self.captureOnCommitCallbacks(execute=True),
        ):
            notify_login(self.account, session)
            session.get_account.return_value = None
        self.assertEqual(StandaloneNoticeClaim.objects.get().status, "pending")
        prepare_account(self.account.pk)
        self.assertEqual(StandaloneNoticeClaim.objects.get().status, "transferred")
        self.assertEqual(self.alerts(), [])

    def test_acknowledged_ranges_survive_disabling_and_reenabling(self):
        self.post()
        with (
            override_settings(NOTICES_ENABLED=False),
            connected_session(self.account) as session,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_not_called()
            standalone = self.post()
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            self.assertIn("1 new post", session.msg.call_args.args[0])
        prepare_account(self.account.pk)
        post_ids = [row.events[0].payload["post"] for row in self.alerts()]
        self.assertNotIn(standalone.pk, post_ids)

    def test_legacy_checkpoint_and_inbox_projection_use_metadata_only(self):
        old = self.post(live=False)
        cutoff = timezone.now() - timedelta(hours=1)
        Post.all_objects.filter(pk=old.pk).update(created_at=cutoff)
        Subscription.objects.filter(pk=self.subscription.pk).update(
            last_notified_at=cutoff, inbox_start_post_id=None
        )
        newest = self.post(live=False)
        with CaptureQueriesContext(connection) as captured:
            prepare_account(self.account.pk)
            self.assertEqual(self.alerts()[0].events[0].payload["post"], newest.pk)
        self.assertFalse(
            any('"evennia_boards_post"."content"' in query["sql"] for query in captured)
        )


@override_settings(LINKS_NOTICE_SOURCES=SOURCE, NOTICES_ENABLED=False)
class StandaloneActivityTests(EvenniaTest):
    """Transport tests continue to run with Inbox and Social physically absent."""

    def setUp(self):
        super().setUp()
        self.board = Board.objects.create(name="Activity")
        self.subscription = Subscription.objects.create(account=self.account, board=self.board)
        self.post = Post.create_post(self.board, None, "First", "Prose")

    def test_session_loses_account_before_send_so_no_output_and_later_retry(self):
        with connected_session(self.account) as session:
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
                session.get_account.return_value = None
            session.msg.assert_not_called()
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "pending")
            self.subscription.refresh_from_db()
            self.assertIsNone(self.subscription.last_notified_at)
            session.get_account.return_value = self.account
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_called_once()
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "delivered")

    def test_handled_gap_marker_excludes_frozen_fallback_without_notices(self):
        if apps.is_installed("evennia_notices"):
            self.skipTest("Runs in the physical Notices-absent Boards profile")
        from evennia_boards.models import SubscriptionPostHandling
        from evennia_boards.notices import _cleanup_handled_markers, _legacy_activity

        now = timezone.now()
        older = self.post
        handled = Post.create_post(self.board, None, "Topic handled gap", "")
        Post.all_objects.filter(pk=older.pk).update(created_at=now - timedelta(minutes=2))
        Post.all_objects.filter(pk=handled.pk).update(created_at=now - timedelta(minutes=1))
        older.refresh_from_db()
        handled.refresh_from_db()
        SubscriptionPostHandling.objects.create(
            subscription=self.subscription,
            post_id=handled.pk,
            post_created_at=handled.created_at,
            reason=SubscriptionPostHandling.Reason.TOPICS,
        )
        Subscription.objects.filter(pk=self.subscription.pk).update(
            discovery_post_id=handled.pk,
            last_notified_at=now - timedelta(minutes=3),
        )
        self.subscription.refresh_from_db()
        StandaloneNoticeClaim.objects.create(
            account=self.account,
            ranges={str(self.subscription.pk): [0, handled.pk, None]},
        )

        self.assertEqual(self.subscription.unread_count(), 1)
        self.assertEqual(_cleanup_handled_markers(self.subscription), 0)
        self.assertEqual(
            _legacy_activity(
                self.account,
                {str(self.subscription.pk): [0, handled.pk, None]},
            ),
            [(self.board, 1)],
        )
        self.assertTrue(
            SubscriptionPostHandling.objects.filter(
                subscription=self.subscription, post_id=handled.pk
            ).exists()
        )

        Subscription.objects.filter(pk=self.subscription.pk).update(
            last_notified_at=handled.created_at
        )
        self.subscription.refresh_from_db()
        self.assertEqual(_cleanup_handled_markers(self.subscription), 0)
        StandaloneNoticeClaim.objects.all().delete()
        self.assertEqual(_cleanup_handled_markers(self.subscription), 1)
        self.assertEqual(self.subscription.unread_count(), 0)

    def test_session_recheck_error_precedes_socket_attempt(self):
        from evennia_boards import notices

        with connected_session(self.account) as session:
            with (
                patch.object(
                    notices,
                    "_live_session",
                    side_effect=[True] * 4 + [ValueError("session changed")],
                ),
                self.captureOnCommitCallbacks(execute=True),
            ):
                notify_login(self.account, session)
            session.msg.assert_not_called()
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "pending")

    def test_post_claim_mutations_prevent_stale_standalone_counts(self):
        from evennia_boards import notices

        changes = {
            "archive": self.post.archive,
            "unsubscribe": lambda: Subscription.objects.filter(pk=self.subscription.pk).delete(),
            "receipt": lambda: PostReadReceipt.objects.create(account=self.account, post=self.post),
            "opened": lambda: commit_rendered_state(self.account, opened_ids=[self.post.pk]),
            "catchup": lambda: catch_up(self.account, [self.board.pk]),
        }
        live = notices._live_session
        for name, mutate in changes.items():
            with self.subTest(change=name), transaction.atomic():
                changed = False

                def revoke_after_reservation(session, account, mutate=mutate):
                    nonlocal changed
                    if (
                        not changed
                        and StandaloneNoticeClaim.objects.filter(status="attempting").exists()
                    ):
                        changed = True
                        mutate()
                    return live(session, account)

                with (
                    patch.object(notices, "_live_session", side_effect=revoke_after_reservation),
                    connected_session(self.account) as session,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    notify_login(self.account, session)
                self.assertTrue(changed)
                session.msg.assert_not_called()
                self.assertEqual(StandaloneNoticeClaim.objects.get().status, "pending")
                transaction.set_rollback(True)

    def test_prewrite_render_failure_and_locked_reset_recover_without_duplicate(self):
        from evennia_boards import notices

        finish = notices._finish_standalone
        attempts = []

        def finish_after_contention(*args):
            attempts.append(args[-1])
            if len(attempts) == 1:
                raise OperationalError("database is locked")
            finish(*args)

        def broken_render(_activity):
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "attempting")
            raise ValueError("render unavailable")

        with connected_session(self.account) as session:
            with (
                patch.object(notices, "_legacy_text", side_effect=broken_render),
                patch.object(notices, "_finish_standalone", side_effect=finish_after_contention),
                self.captureOnCommitCallbacks(execute=True),
            ):
                notify_login(self.account, session)
            session.msg.assert_not_called()
            self.assertEqual(attempts, ["pending", "pending"])
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "pending")
            self.subscription.refresh_from_db()
            self.assertIsNone(self.subscription.last_notified_at)
            for _ in range(2):
                with self.captureOnCommitCallbacks(execute=True):
                    notify_login(self.account, session)
            session.msg.assert_called_once()
        self.assertEqual(StandaloneNoticeClaim.objects.get().status, "delivered")

    def test_socket_failure_leaves_uncertainty_without_replay(self):
        with connected_session(self.account) as session:
            session.msg.side_effect = OSError("connection closed")
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "uncertain")
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_called_once()

    def test_failure_on_one_session_does_not_stop_another(self):
        with connected_session(self.account) as first:
            second = Mock()
            second.get_account.return_value = self.account
            first.msg.side_effect = OSError("connection closed")
            with (
                patch(
                    "evennia.server.sessionhandler.SESSIONS.get_sessions",
                    return_value=[first, second],
                ),
                self.captureOnCommitCallbacks(execute=True),
            ):
                notify_login(self.account)
            first.msg.assert_called_once()
            second.msg.assert_called_once()
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "delivered")

    def test_login_count_excludes_posts_read_in_game_or_web(self):
        second = Post.create_post(self.board, None, "Second", "Prose")
        Post.create_post(self.board, None, "Third", "Prose")
        before = Subscription.objects.filter(pk=self.subscription.pk).values().get()
        commit_rendered_state(self.account, opened_ids=[second.pk])
        BoardReadMark.objects.create(account=self.account, board=self.board, post_number=1)
        self.assertEqual(
            Subscription.objects.filter(pk=self.subscription.pk).values().get(), before
        )
        with connected_session(self.account) as session:
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_called_once()
            self.assertIn("1 new post", session.msg.call_args.args[0])
            claims = StandaloneNoticeClaim.objects.count()
            first_checkpoint = Subscription.objects.get(pk=self.subscription.pk).last_notified_at
            latest = Post.create_post(self.board, None, "Fourth", "Prose")
            catch_up(self.account, [self.board.pk])
            self.assertEqual(
                Subscription.objects.get(pk=self.subscription.pk).last_notified_at,
                first_checkpoint,
            )
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_called_once()
        self.assertEqual(StandaloneNoticeClaim.objects.count(), claims)
        self.subscription.refresh_from_db()
        self.assertGreater(self.subscription.last_notified_at, first_checkpoint)
        self.assertEqual(self.subscription.discovery_post_id, latest.pk)

    def test_standalone_login_count_excludes_own_new_post(self):
        self.post.delete()
        Post.create_post(self.board, self.char1, "Mine", "Prose")
        with connected_session(self.account) as session:
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_not_called()
            Post.create_post(self.board, self.char2, "Theirs", "Prose")
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_called_once()
            self.assertIn("1 new post", session.msg.call_args.args[0])

    def test_stale_no_write_claim_does_not_starve_newer_activity(self):
        with connected_session(self.account) as session:
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
                session.get_account.return_value = None
            self.post.archive()
            Post.create_post(self.board, None, "Second", "Prose")
            session.get_account.return_value = self.account
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
            session.msg.assert_called_once()
        self.assertEqual(
            list(StandaloneNoticeClaim.objects.order_by("pk").values_list("status", flat=True)),
            ["pending", "delivered"],
        )

    def test_guest_scope_is_per_session_and_has_no_durable_writes(self):
        with (
            patch("evennia_boards.notices.is_guest", return_value=True),
            connected_session(self.account) as session,
        ):
            session._boards_notice_positions = (None, {})
            notify_login(self.account, session)
            notify_login(self.account, session)
            session.msg.assert_called_once()
        self.assertFalse(StandaloneNoticeClaim.objects.exists())
        self.assertFalse(PostReadReceipt.objects.exists())
        self.subscription.refresh_from_db()
        self.assertIsNone(self.subscription.discovery_post_id)
        self.assertIsNone(self.subscription.last_notified_at)

    def login(self, session):
        with self.captureOnCommitCallbacks(execute=True):
            notify_login(self.account, session)
        return [call.args[0] for call in session.msg.call_args_list]

    def test_an_archived_board_is_not_announced_until_it_is_restored(self):
        def cursors():
            return Subscription.objects.values().get(pk=self.subscription.pk)

        before = cursors()
        self.board.archive()
        with connected_session(self.account) as session:
            self.assertEqual(self.login(session), [])
            self.assertEqual(cursors(), before)
            self.assertFalse(StandaloneNoticeClaim.objects.exists())
            self.board.unarchive()
            [message] = self.login(session)
        self.assertIn("Activity: 1 new post", message.replace("|w", "").replace("|n", ""))

    def test_a_claim_with_an_archived_board_announces_only_the_other(self):
        other = Board.objects.create(name="Other")
        Subscription.objects.create(account=self.account, board=other)
        Post.create_post(other, None, "Second", "Prose")
        with connected_session(self.account) as session:
            with self.captureOnCommitCallbacks(execute=True):
                notify_login(self.account, session)
                session.get_account.return_value = None
            session.get_account.return_value = self.account
            claim = StandaloneNoticeClaim.objects.get()
            key = str(self.subscription.pk)
            scope = claim.ranges[key]
            self.assertEqual((claim.status, len(claim.ranges)), ("pending", 2))
            self.board.archive()
            [message] = self.login(session)
            self.assertIn("Other", message)
            self.assertNotIn("Activity", message)
            self.assertEqual(
                list(StandaloneNoticeClaim.objects.order_by("pk").values_list("status", "ranges")),
                [
                    ("delivered", {k: v for k, v in claim.ranges.items() if k != key}),
                    ("pending", {key: scope}),
                ],
            )
            self.subscription.refresh_from_db()
            self.assertIsNone(self.subscription.last_notified_at)
            self.assertEqual(len(self.login(session)), 1)
            self.board.unarchive()
            messages = self.login(session)
            self.assertEqual(len(messages), 2)
            self.assertIn("Activity", messages[1])
            self.assertNotIn("Other", messages[1])
            self.assertEqual(len(self.login(session)), 2)

    def test_a_board_archived_after_it_was_announced_is_not_announced_again(self):
        with connected_session(self.account) as session:
            session.msg.side_effect = lambda _text: self.board.archive()
            self.assertEqual(len(self.login(session)), 1)
            self.assertEqual(StandaloneNoticeClaim.objects.get().status, "delivered")
            self.subscription.refresh_from_db()
            self.assertIsNotNone(self.subscription.last_notified_at)
            self.board.unarchive()
            self.assertEqual(len(self.login(session)), 1)

    def test_guests_are_not_told_about_an_archived_board(self):
        with (
            patch("evennia_boards.notices.is_guest", return_value=True),
            connected_session(self.account) as session,
        ):
            session._boards_notice_positions = (None, {})
            self.board.archive()
            self.assertEqual(self.login(session), [])
            self.board.unarchive()
            self.assertEqual(len(self.login(session)), 1)
