# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Exercise Boards writers and socket claims against a physical SQLite database."""

import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, Lock, local
from unittest.mock import patch

from django.apps import apps
from django.db import connections, transaction
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from evennia.accounts.models import AccountDB

from evennia_boards import notices
from evennia_boards.models import (
    Board,
    BoardArchived,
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
from evennia_boards.services import (
    BoardError,
    archive_board,
    create_board,
    restore_board,
    update_board,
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
        from evennia_notices.models import DeliveryReceipt, NoticeEvent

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
            first, second = first.result(timeout=15), second.result(timeout=15)
            latest = max(first.pk, second.pk)
        sub.refresh_from_db()
        self.assertEqual(sub.discovery_post_id, latest)
        self.assertEqual(sub.inbox_witness_post_id, latest)
        post_ids = {first.pk, second.pk}
        events = list(NoticeEvent.objects.filter(inactive_at__isnull=True, notice__source="boards"))
        self.assertEqual({event.payload["post"] for event in events}, post_ids)
        self.assertEqual(len(events), len(post_ids))
        self.assertEqual(len({event.notice_id for event in events}), 1)
        receipts = DeliveryReceipt.objects.filter(
            source="boards",
            event_id__in=[f"boards-{sub.pk}-{post_id}" for post_id in post_ids],
        )
        self.assertEqual(receipts.count(), len(post_ids))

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

    def test_concurrent_creates_differing_only_by_case_leave_one_board(self):
        def create(name):
            try:
                return create_board(name).name
            except BoardError as error:
                return str(error)

        results = self.run_together(lambda: create("News"), lambda: create("news"))
        (name,) = Board.objects.filter(name__iexact="news").values_list("name", flat=True)
        self.assertCountEqual(results, [name, f"There's already a board called {name}."])

    def test_concurrent_moves_leave_numbers_without_ties_or_gaps(self):
        first, second, third = [create_board(name) for name in ("First", "Second", "Third")]
        self.run_together(
            lambda: update_board(first, {"position": 4}),
            lambda: update_board(third, {"position": 1}),
            lambda: update_board(second, {"name": "Renamed"}),
        )
        rows = list(Board.objects.values_list("name", "order"))
        self.assertEqual(
            rows, [("Third", 1), ("Concurrent Boards", 2), ("Renamed", 3), ("First", 4)]
        )

    def test_a_post_racing_an_archive_comes_first_or_is_refused(self):
        def post():
            try:
                return self.create_post()
            except BoardArchived:
                return None

        for _ in range(5):
            created, _ = self.run_together(post, lambda: archive_board(self.board))
            archived_at = Board.all_objects.get(pk=self.board.pk).archived_at
            if created:
                self.assertLessEqual(created.created_at, archived_at)
            self.assertFalse(Post.all_objects.filter(created_at__gt=archived_at).exists())
            restore_board(self.board)

    def test_concurrent_archives_succeed_once(self):
        def archive():
            try:
                archive_board(self.board)
            except BoardError as error:
                return str(error)

        results = self.run_together(archive, archive)
        self.assertCountEqual(results, [None, f"{self.board.name} is already archived."])

    def test_an_archive_racing_a_move_leaves_no_ties_or_gaps(self):
        first, second, third = [create_board(name) for name in ("First", "Second", "Third")]
        self.run_together(
            lambda: archive_board(second), lambda: update_board(third, {"position": 1})
        )
        rows = list(Board.objects.values_list("name", "order"))
        self.assertEqual([order for _, order in rows], [1, 2, 3])
        self.assertEqual(rows[0][0], third.name)
        self.assertNotIn(second.name, dict(rows))
        self.assertIn(first.name, dict(rows))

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
    def test_shared_character_readers_lock_retained_recipients_in_identity_order(self):
        from evennia.utils.create import create_account, create_object

        from evennia_notices import services as notice_services
        from evennia_notices.board_activity import post_key
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, Recipient

        first = create_account("Reverse recipient reader one", "", "synthetic-reverse-lock")
        second = create_account("Reverse recipient reader two", "", "synthetic-reverse-lock")
        old_character = create_object(
            "evennia.DefaultCharacter", key="Retained old roster character", nohome=True
        )
        current_character = create_object(
            "evennia.DefaultCharacter", key="Current shared character", nohome=True
        )
        author_account = create_account("Reverse recipient author", "", "synthetic-reverse-lock")
        author = create_object(
            "evennia.DefaultCharacter", key="Reverse recipient author", nohome=True
        )
        author_account.characters.add(author)
        first.characters.add(old_character)
        first.characters.add(current_character)
        second.characters.add(old_character)
        second.characters.add(current_character)

        board = Board.objects.create(name="Reverse recipient lock board")
        with patch.object(notices, "post_committed"):
            old_post = Post.create_post(board, author, "Old retained grant", "")
            current_post = Post.create_post(board, author, "Current shared grant", "")

        # Deliberately make recipient primary-key order disagree with character
        # order. Account one later drops the character whose grant it retains.
        current_recipient = Recipient.objects.create(character=current_character)
        old_recipient = Recipient.objects.create(character=old_character)
        first_owner = Recipient.objects.create(account=first)
        second_owner = Recipient.objects.create(account=second)
        self.assertGreater(old_recipient.pk, current_recipient.pk)
        first.characters.remove(old_character)

        old_activity = BoardPostActivity.objects.create(
            account=first,
            post_key=post_key(old_post.pk, old_post.created_at),
            post_id=old_post.pk,
            board_id=board.pk,
            post_created_at=old_post.created_at,
            current_source="topics",
            state=BoardPostActivity.State.ACTIVE,
            delivery_mode="summary",
        )
        old_delivery = BoardPostDelivery.objects.create(
            activity=old_activity,
            account=first,
            recipient=old_recipient,
            source="topics",
            event_id="retained-character-topic-event",
            state=BoardPostDelivery.State.ACTIVE,
        )
        old_activity.current_delivery = old_delivery
        old_activity.save(update_fields=("current_delivery",))
        current_activity = BoardPostActivity.objects.create(
            account=second,
            post_key=post_key(current_post.pk, current_post.created_at),
            post_id=current_post.pk,
            board_id=board.pk,
            post_created_at=current_post.created_at,
            current_source="topics",
            state=BoardPostActivity.State.ACTIVE,
            delivery_mode="summary",
        )
        current_delivery = BoardPostDelivery.objects.create(
            activity=current_activity,
            account=second,
            recipient=current_recipient,
            source="topics",
            event_id="current-character-topic-event",
            state=BoardPostDelivery.State.ACTIVE,
        )
        current_activity.current_delivery = current_delivery
        current_activity.save(update_fields=("current_delivery",))

        lock_barrier = Barrier(2)
        observation_lock = Lock()
        trace = local()
        orders = {first.pk: [], second.pk: []}
        lock_recipients = notice_services._lock_recipients

        def record_lock_order(identities, *, using):
            order = tuple(
                sorted(
                    identities,
                    key=lambda identity: (0 if identity[0] == "account" else 1, identity[1]),
                )
            )
            with observation_lock:
                orders[trace.account_id].append(order)
            lock_barrier.wait(timeout=10)
            return lock_recipients(identities, using=using)

        def read_activity(account_id, post_id):
            try:
                trace.account_id = account_id
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                account = AccountDB.objects.get(pk=account_id)
                commit_rendered_state(account, opened_ids={post_id})
            finally:
                connections.close_all()

        expected = (
            ("account", first.pk),
            ("character", old_character.pk),
            ("character", current_character.pk),
        )
        second_expected = (
            ("account", second.pk),
            ("character", old_character.pk),
            ("character", current_character.pk),
        )
        with (
            patch.object(notice_services, "_lock_recipients", side_effect=record_lock_order),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first_read = pool.submit(read_activity, first.pk, old_post.pk)
            second_read = pool.submit(read_activity, second.pk, current_post.pk)
            first_read.result(timeout=20)
            second_read.result(timeout=20)

        self.assertEqual(old_delivery.__class__.objects.get(pk=old_delivery.pk).state, "resolved")
        self.assertEqual(
            current_delivery.__class__.objects.get(pk=current_delivery.pk).state,
            "resolved",
        )
        self.assertTrue(orders[first.pk])
        self.assertTrue(orders[second.pk])
        self.assertTrue(all(order == expected for order in orders[first.pk]))
        self.assertTrue(all(order == second_expected for order in orders[second.pk]))
        self.assertEqual(first_owner.pk, Recipient.objects.get(account=first).pk)
        self.assertEqual(second_owner.pk, Recipient.objects.get(account=second).pk)

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_linked_shared_topic_read_and_ignore_lock_retained_roster_in_order(self):
        from evennia.utils.create import create_account, create_object

        from evennia_links.notices import NoticeContext
        from evennia_links.topics import make_topic
        from evennia_notices import services as notice_services
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, Recipient
        from evennia_notices.services import set_preference
        from evennia_notices.topics import change_follow
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        first = create_account("Linked lock reader one", "", "synthetic-linked-lock")
        second = create_account("Linked lock reader two", "", "synthetic-linked-lock")
        newly_shared = create_object(
            "evennia.DefaultCharacter", key="Linked newly shared lower character", nohome=True
        )
        Recipient.objects.create(character=newly_shared)
        old_character = create_object(
            "evennia.DefaultCharacter", key="Linked retained old character", nohome=True
        )
        current_character = create_object(
            "evennia.DefaultCharacter", key="Linked current character", nohome=True
        )
        author_account = create_account("Linked lock author", "", "synthetic-linked-lock")
        author = create_object("evennia.DefaultCharacter", key="Linked lock author", nohome=True)
        author_account.characters.add(author)
        first.characters.add(old_character)
        first.characters.add(current_character)
        second.characters.add(old_character)
        second.characters.add(current_character)

        # Character PK and Recipient PK order deliberately disagree.
        current_recipient = Recipient.objects.create(character=current_character)
        old_recipient = Recipient.objects.create(character=old_character)
        self.assertLess(old_character.pk, current_character.pk)
        self.assertGreater(old_recipient.pk, current_recipient.pk)
        Recipient.objects.create(account=first)
        Recipient.objects.create(account=second)

        board = Board.objects.create(name="Linked shared lock board")
        post = Post.create_post(board, author, "Linked shared lock post", "")
        plot = PlotThread.create_thread("Linked shared lock Plot", author)
        plot.activate()
        event_tag = PlotTag.objects.create(name="Linked shared lock tag", is_major=True)
        plot.tags.add(event_tag)
        for character in (old_character, current_character):
            follow_plot(plot, character)
            change_follow(NoticeContext(first, character), make_topic("tag", event_tag.name).key)
        set_preference(NoticeContext(first, current_character), "topics", "immediate")
        set_preference(NoticeContext(second, current_character), "topics", "immediate")
        set_preference(NoticeContext(first, current_character), "plots", "off")
        set_preference(NoticeContext(second, current_character), "plots", "off")
        PlotBoardLink.create_link(plot, post, linked_by=author)

        self.assertTrue(
            BoardPostDelivery.objects.filter(
                account=first, activity__post_id=post.pk, source="topics"
            ).exists()
        )
        first.characters.remove(old_character)

        lock_barrier = Barrier(2)
        observation_lock = Lock()
        trace = local()
        orders = {first.pk: [], second.pk: []}
        lock_recipients = notice_services._lock_recipients

        def record_lock_order(identities, *, using):
            order = tuple(
                sorted(identities, key=lambda item: (0 if item[0] == "account" else 1, item[1]))
            )
            with observation_lock:
                orders[trace.account_id].append(order)
            if not getattr(trace, "entered", False):
                trace.entered = True
                lock_barrier.wait(timeout=10)
            return lock_recipients(identities, using=using)

        def read_post():
            try:
                trace.account_id = first.pk
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                account = AccountDB.objects.get(pk=first.pk)
                commit_rendered_state(account, opened_ids={post.pk})
            finally:
                connections.close_all()

        def snapshot_other_account():
            try:
                trace.account_id = second.pk
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                account = AccountDB.objects.get(pk=second.pk)
                notice_services.snapshot_ignore(None, account, kind="notices")
            finally:
                connections.close_all()

        with (
            patch.object(notice_services, "_lock_recipients", side_effect=record_lock_order),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            read = pool.submit(read_post)
            snapshot = pool.submit(snapshot_other_account)
            read.result(timeout=20)
            snapshot.result(timeout=20)

        expected_first = (
            ("account", first.pk),
            ("character", old_character.pk),
            ("character", current_character.pk),
        )
        expected_second = (
            ("account", second.pk),
            ("character", old_character.pk),
            ("character", current_character.pk),
        )
        self.assertEqual(orders[first.pk], [expected_first])
        self.assertEqual(orders[second.pk], [expected_second])
        self.assertTrue(
            BoardPostActivity.objects.filter(
                account=first, post_id=post.pk, state="resolved"
            ).exists()
        )
        self.assertTrue(
            BoardPostDelivery.objects.filter(
                account=second, activity__post_id=post.pk, state="active"
            ).exists()
        )

        # Discover a previously unshared, lower-key persisted owner after
        # the first set is already locked. The operation must abort without
        # acquiring a second lock set or committing a read.
        from evennia_notices.services import RetryRouting

        untouched = Post.create_post(board, author, "Lock expansion post", "")
        acquisitions = []

        def expand_after_lock(identities, *, using):
            acquisitions.append(set(identities))
            result = lock_recipients(identities, using=using)
            AccountDB.objects.get(pk=second.pk).characters.add(newly_shared)
            return result

        with (
            patch.object(notice_services, "_lock_recipients", side_effect=expand_after_lock),
            self.assertRaises(RetryRouting),
        ):
            commit_rendered_state(second, opened_ids={untouched.pk})
        self.assertEqual(len(acquisitions), 1)
        self.assertNotIn(("character", newly_shared.pk), acquisitions[0])
        self.assertFalse(PostReadReceipt.objects.filter(account=second, post=untouched).exists())

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_handled_marker_serializes_with_native_unsubscribe_and_reenrollment(self):
        from evennia.utils.create import create_account, create_object

        from evennia_boards.models import SubscriptionPostHandling
        from evennia_boards.subscriptions import unsubscribe
        from evennia_links.notices import NoticeContext
        from evennia_notices.models import NoticeEvent
        from evennia_notices.services import set_preference

        account = create_account("Marker unsubscribe race", "", "synthetic-board-lock-fixture")
        reader = create_object("evennia.DefaultCharacter", key="Marker race reader", nohome=True)
        author = create_object("evennia.DefaultCharacter", key="Marker race author", nohome=True)
        account.characters.add(reader)
        board = Board.objects.create(name="Marker race board")
        old = Subscription.objects.create(account=account, board=board)
        set_preference(NoticeContext(account, reader), "boards", "off")
        with patch.object(notices, "post_committed"):
            post = Post.create_post(board, author, "Consumed old generation", "")

        marker_written = Event()
        release_marker = Event()
        unsubscribe_started = Event()
        write_marker = notices.record_handled

        def pause_after_marker(subscription, witness, reason):
            result = write_marker(subscription, witness, reason)
            marker_written.set()
            if not release_marker.wait(timeout=10):
                raise AssertionError("Native unsubscribe did not release the marker writer")
            return result

        def prepare():
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                notices.prepare_account(account.pk)
            finally:
                connections.close_all()

        def unsubscribe_and_resubscribe():
            unsubscribe_started.set()
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                removed = unsubscribe(account, board)
                replacement = Subscription.objects.create(account=account, board=board)
                return removed, replacement
            finally:
                connections.close_all()

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(notices, "record_handled", side_effect=pause_after_marker),
        ):
            writer = pool.submit(prepare)
            self.assertTrue(marker_written.wait(timeout=10))
            remover = pool.submit(unsubscribe_and_resubscribe)
            self.assertTrue(unsubscribe_started.wait(timeout=10))
            release_marker.set()
            writer.result(timeout=15)
            removed, replacement = remover.result(timeout=15)

        self.assertTrue(removed)
        self.assertFalse(Subscription.objects.filter(pk=old.pk).exists())
        self.assertNotEqual(old.created_at, replacement.created_at)
        self.assertFalse(SubscriptionPostHandling.objects.filter(subscription_id=old.pk).exists())
        self.assertFalse(
            SubscriptionPostHandling.objects.filter(
                subscription=replacement, post_id=post.pk
            ).exists()
        )
        set_preference(NoticeContext(account, reader), "boards", "summary")
        notices.prepare_account(account.pk)
        self.assertFalse(NoticeEvent.objects.filter(payload__post=post.pk).exists())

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
        ):
            with topic_write(Post, author):
                post.title = "Edited while linking"
                post.save(update_fields=["title"])
                discovery = pool.submit(discover)
                self.assertTrue(account_locked.wait(timeout=10))
                linking.set()
                # Discovery must release its account lock even while this
                # producer still holds the conflicting post row lock.
                discovery.result(timeout=10)
                subscription.refresh_from_db()
                self.assertEqual(subscription.discovery_post_id, before)
                self.assertFalse(
                    DeliveryReceipt.objects.filter(
                        recipient__account=account, source="boards"
                    ).exists()
                )
                self.assertTrue(
                    StandaloneNoticeClaim.objects.filter(account=account, status="pending").exists()
                )
                _, created = PlotBoardLink.create_link(plot, post, linked_by=author)
                self.assertTrue(created)
            discovery.result(timeout=15)

        subscription.refresh_from_db()
        self.assertEqual(subscription.discovery_post_id, before)
        receipts = DeliveryReceipt.objects.filter(recipient__account=account, source="boards")
        self.assertFalse(receipts.exists())
        notices.prepare_account(account.pk)
        subscription.refresh_from_db()
        self.assertEqual(subscription.discovery_post_id, post.pk)
        self.assertEqual(receipts.count(), 1)

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_move_waits_for_an_open_post_on_another_board(self):
        from evennia_notices.models import TopicIngress

        TopicIngress.objects.get_or_create(pk=1)
        first, _, third = [create_board(name) for name in ("First", "Second", "Third")]
        moving = Event()

        def move():
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                moving.set()
                return update_board(third, {"position": 1})
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Post.create_post(first, None, "Open post", "Body")
                result = pool.submit(move)
                self.assertTrue(moving.wait(timeout=10))
                with self.assertRaises(TimeoutError):
                    result.result(timeout=0.5)
            self.assertEqual(result.result(timeout=15).changed, ("position",))
        self.assertEqual(
            list(Board.objects.values_list("name", "order")),
            [("Third", 1), ("First", 2), ("Second", 3)],
        )
        self.assertEqual(Post.objects.get().board_id, first.pk)

    def in_thread(self, pool, operation, started=None):
        """Run *operation* on its own connection, giving up on a lock after 10 seconds."""

        def worker():
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                if started:
                    started.set()
                return operation()
            finally:
                connections.close_all()

        return pool.submit(worker)

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_an_archive_waits_for_an_open_post_then_refuses_the_next(self):
        from evennia_notices.models import TopicIngress

        TopicIngress.objects.get_or_create(pk=1)
        board = create_board("First")
        archiving = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Post.create_post(board, None, "Open post", "Body")
                result = self.in_thread(pool, lambda: archive_board(board), archiving)
                self.assertTrue(archiving.wait(timeout=10))
                with self.assertRaises(TimeoutError):
                    result.result(timeout=0.5)
            self.assertTrue(result.result(timeout=15).is_archived)
        with self.assertRaises(BoardArchived):
            Post.create_post(board, None, "Late post", "Body")
        self.assertEqual(Post.objects.get().title, "Open post")

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_concurrent_restores_of_the_only_board_succeed_once(self):
        # With no board in use, only a lock on the archived row keeps these apart.
        board = create_board("Only")
        archive_board(board)
        together = Barrier(2, timeout=10)

        def restore():
            together.wait()
            try:
                restore_board(board)
            except BoardError as error:
                return str(error)

        for _ in range(5):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [self.in_thread(pool, restore) for _ in range(2)]
                results = [result.result(timeout=20) for result in results]
            self.assertCountEqual(results, [None, "Only isn't archived."])
            archive_board(board)
