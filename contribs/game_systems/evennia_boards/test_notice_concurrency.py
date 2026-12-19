# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Exercise Boards writers and socket claims against a physical SQLite database."""

import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from django.apps import apps
from django.db import connections, transaction
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from evennia.accounts.models import AccountDB

from evennia_boards import notices
from evennia_boards.models import (
    Board,
    BoardReadMark,
    Post,
    PostReadReceipt,
    StandaloneNoticeClaim,
    Subscription,
)
from evennia_boards.notice_test_helpers import connected_session
from evennia_boards.presentation import (
    _save_receipts,
    catch_up,
    commit_rendered_state,
    read_marks,
    unread_posts,
)
from evennia_boards.test_notice_adapter import SOURCE


@override_settings(LINKS_NOTICE_SOURCES=SOURCE, NOTICES_ENABLED=False)
class BoardsWriterTests(TransactionTestCase):
    """Use a cloned test database to test actual commits between connections."""

    def setUp(self):
        super().setUp()
        original = connections["default"]
        original.ensure_connection()
        config = original.settings_dict.copy()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(self.restore_database, original, config)
        db_path = Path(scratch.name) / "boards-writers.sqlite3"
        with sqlite3.connect(db_path) as db:
            original.connection.backup(db)
        file_config = {**config, "NAME": str(db_path), "OPTIONS": {"timeout": 10}}
        connections.databases["default"] = file_config
        connections["default"] = DatabaseWrapper(file_config, "default")
        self.account = AccountDB.objects.create(username="board-writer")
        self.board = Board.objects.create(name="Concurrent Boards")

    def tearDown(self):
        # Restore before TransactionTestCase flushes the original database.
        self.doCleanups()
        super().tearDown()

    def restore_database(self, original, config):
        """Restore the original suite connection."""
        connections.close_all()
        connections.databases["default"] = config
        connections["default"] = original

    def create_post(self):
        """Write through the shared board writer and commit callback."""
        return Post.create_post(self.board, None, "Private title", "Private prose")

    def subscribe(self):
        """Use the ordinary subscription generation allocation."""
        return Subscription.objects.create(account=self.account, board=self.board)

    def fork(self, pool, operation):
        """Run one operation in a separate database connection."""

        def worker():
            try:
                return operation()
            finally:
                connections.close_all()

        return pool.submit(worker)

    def test_subscription_fence_orders_with_both_sides_of_post_insert(self):
        for post_first in (True, False):
            with self.subTest(post_first=post_first), ThreadPoolExecutor(max_workers=1) as pool:
                entered = Event()

                def other_insert(entered=entered, post_first=post_first):
                    entered.set()
                    return self.subscribe() if post_first else self.create_post()

                previous = Post.all_objects.filter(board=self.board).order_by("pk").last()
                with transaction.atomic():
                    first = self.create_post() if post_first else self.subscribe()
                    second = self.fork(pool, other_insert)
                    self.assertTrue(entered.wait(timeout=5))
                result = second.result(timeout=10)
                post, sub = (first, result) if post_first else (result, first)
                self.assertEqual(sub.inbox_start_post_id, post.pk if post_first else previous.pk)
                sub.delete()

    @override_settings(NOTICES_ENABLED=True)
    def test_two_committed_post_callbacks_keep_the_latest_slot(self):
        if not apps.is_installed("evennia_notices"):
            self.skipTest("Inbox is physically optional")
        from evennia_notices.models import NoticeEvent

        sub = self.subscribe()
        both_committed = Barrier(2, timeout=10)
        route = notices.post_committed

        def overlap(*args, **kwargs):
            both_committed.wait()
            route(*args, **kwargs)

        with (
            patch.object(notices, "post_committed", side_effect=overlap),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = self.fork(pool, self.create_post)
            second = self.fork(pool, self.create_post)
            latest = max(first.result(timeout=15).pk, second.result(timeout=15).pk)
        sub.refresh_from_db()
        self.assertEqual(sub.discovery_post_id, latest)
        self.assertEqual(sub.inbox_witness_post_id, latest)
        [item] = NoticeEvent.objects.filter(inactive_at__isnull=True, notice__source="boards")
        self.assertEqual(item.payload["post"], latest)

    @override_settings(NOTICES_ENABLED=True)
    def test_post_commit_discovery_uses_the_post_database_alias(self):
        if not apps.is_installed("evennia_notices"):
            self.skipTest("Inbox is physically optional")
        from evennia_notices.models import DeliveryReceipt

        original = connections["default"]
        original.ensure_connection()
        alias = "boards_source_alias"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "boards-source.sqlite3"
            with sqlite3.connect(path) as database:
                original.connection.backup(database)
            config = {**original.settings_dict, "NAME": str(path), "OPTIONS": {"timeout": 10}}
            connection = DatabaseWrapper(config, alias)
            allowed_databases = type(self).databases
            type(self).databases = {*allowed_databases, alias}
            connections.databases[alias] = config
            connections[alias] = connection
            try:
                account = AccountDB.objects.using(alias).create(username="alias-only-reader")
                board = Board.objects.using(alias).create(name="Alias source board")
                Subscription.objects.using(alias).create(account=account, board=board)
                with patch("evennia_boards.models.router.db_for_write", return_value=alias):
                    post = Post.create_post(board, None, "Alias-only title", "")

                self.assertEqual(post._state.db, alias)
                self.assertTrue(
                    DeliveryReceipt.objects.using(alias)
                    .filter(recipient__account=account, source="boards")
                    .exists()
                )
                self.assertFalse(
                    DeliveryReceipt.objects.using("default")
                    .filter(recipient__account_id=account.pk, source="boards")
                    .exists()
                )
            finally:
                connection.close()
                del connections[alias]
                del connections.databases[alias]
                type(self).databases = allowed_databases

    def run_together(self, *operations):
        """Release every operation at once, each on its own connection."""
        start = Barrier(len(operations), timeout=10)

        def released(operation):
            def run():
                start.wait()
                return operation()

            return run

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            futures = [self.fork(pool, released(operation)) for operation in operations]
            return [future.result(timeout=15) for future in futures]

    def test_concurrent_catchup_and_new_post_keep_later_posts_unread(self):
        for _ in range(3):
            self.create_post()
        for _ in range(3):
            BoardReadMark.objects.all().delete()
            tops, post = self.run_together(
                lambda: catch_up(self.account, [self.board.pk]),
                self.create_post,
            )
            top = Post.objects.filter(board=self.board).count()
            mark = read_marks(self.account)[self.board.pk]
            self.assertEqual(
                [
                    row.pk
                    for row in unread_posts(self.account, Post.objects.filter(board=self.board))
                ],
                [post.pk] if mark < post.post_number else [],
            )
            # Catch-up covers the post only if it saw it inside the account lock.
            self.assertEqual(mark, tops[self.board.pk])
            self.assertIn(mark, (post.post_number - 1, post.post_number))
            self.assertLessEqual(mark, top)
            self.assertEqual(BoardReadMark.objects.count(), 1)

    def test_concurrent_catchups_keep_a_higher_preserved_mark(self):
        for _ in range(3):
            self.create_post()
        BoardReadMark.objects.create(account=self.account, board=self.board, post_number=9)
        self.run_together(
            lambda: catch_up(self.account, [self.board.pk]),
            lambda: catch_up(self.account, [self.board.pk]),
        )
        self.assertEqual(read_marks(self.account), {self.board.pk: 9})
        self.assertEqual(BoardReadMark.objects.count(), 1)

    def test_concurrent_open_and_hide_receipts_end_ignored(self):
        for _ in range(3):
            post = self.create_post()
            self.run_together(
                lambda post=post: commit_rendered_state(self.account, opened_ids=[post.pk]),
                lambda post=post: _save_receipts(self.account, [post.pk]),
            )
            self.assertEqual(
                list(PostReadReceipt.objects.filter(post=post).values_list("reason", flat=True)),
                ["ignored"],
            )

    def test_overlapping_login_does_not_repeat_a_started_claim(self):
        sub = self.subscribe()
        post = self.create_post()
        started, release = Event(), Event()

        def send(_text):
            started.set()
            if not release.wait(timeout=10):
                raise AssertionError("Concurrent login never returned")

        with connected_session(self.account) as session, ThreadPoolExecutor(max_workers=2) as pool:
            session.msg.side_effect = send
            first = self.fork(pool, lambda: notices.notify_login(self.account, session))
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertEqual(StandaloneNoticeClaim.objects.get().status, "attempting")
                second = self.fork(pool, lambda: notices.notify_login(self.account, session))
                second.result(timeout=10)
            finally:
                release.set()
            first.result(timeout=10)
            session.msg.assert_called_once()
        self.assertEqual(StandaloneNoticeClaim.objects.get().status, "delivered")
        sub.refresh_from_db()
        self.assertEqual(sub.discovery_post_id, post.pk)


@override_settings(
    LINKS_NOTICE_SOURCES={
        **SOURCE,
        "plots": "evennia_plots.integrations.notices.PlotNoticeSource",
        "topics": "evennia_notices.topics.TopicsSource",
    }
)
class BoardsRowLockTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_compound_edit_and_link_defers_contending_discovery(self):
        from evennia.utils.create import create_account, create_object

        from evennia_links.notices import NoticeContext
        from evennia_links.topics import make_topic, topic_write
        from evennia_notices.models import DeliveryReceipt, TopicIngress
        from evennia_notices.topics import change_follow
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        TopicIngress.objects.get_or_create(pk=1)
        account = create_account("Row lock reader", "", "synthetic-board-row-lock")
        reader = create_object("evennia.DefaultCharacter", key="Row lock reader", nohome=True)
        author = create_object("evennia.DefaultCharacter", key="Row lock writer", nohome=True)
        account.characters.add(reader)
        board = Board.objects.create(name="Row lock board")
        subscription = Subscription.objects.create(account=account, board=board)
        before = subscription.discovery_post_id
        with patch.object(notices, "post_committed"):
            post = Post.create_post(board, author, "Original post", "Body")
        plot = PlotThread.create_thread("Row lock plot", author)
        plot.activate()
        follow_plot(plot, reader)
        tag = PlotTag.objects.create(name="Row lock topic", is_major=True)
        plot.tags.add(tag)
        change_follow(NoticeContext(account, reader), make_topic("tag", tag.name).key)

        account_locked, linking = Event(), Event()
        route = notices._route_witness

        def reserve(*args, **kwargs):
            account_locked.set()
            self.assertTrue(linking.wait(timeout=10))
            return route(*args, **kwargs)

        def discover():
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                notices.prepare_account(account.pk)
            finally:
                connections.close_all()

        with (
            patch.object(notices, "_route_witness", side_effect=reserve),
            ThreadPoolExecutor(max_workers=1) as pool,
            self.assertLogs("evennia", level="WARNING") as logs,
        ):
            with topic_write(Post, author):
                post.title = "Edited while linking"
                post.save(update_fields=["title"])
                discovery = pool.submit(discover)
                self.assertTrue(account_locked.wait(timeout=10))
                linking.set()
                _, created = PlotBoardLink.create_link(plot, post, linked_by=author)
                self.assertTrue(created)
            discovery.result(timeout=15)

        self.assertTrue(any("could not obtain lock on row" in message for message in logs.output))
        subscription.refresh_from_db()
        self.assertEqual(subscription.discovery_post_id, before)
        receipts = DeliveryReceipt.objects.filter(recipient__account=account, source="boards")
        self.assertFalse(receipts.exists())
        notices.prepare_account(account.pk)
        subscription.refresh_from_db()
        self.assertEqual(subscription.discovery_post_id, post.pk)
        self.assertEqual(receipts.count(), 1)
