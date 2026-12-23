# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Upgrade 0.6.3 read state: suppression rows and website read Attributes."""

from importlib import import_module
from types import SimpleNamespace

from django.apps import apps as global_apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_boards.models import Board, BoardReadMark, Post, PostReadReceipt
from evennia_boards.presentation import commit_rendered_state, read_marks

BEFORE = [("evennia_boards", "0003_activity_notice_state")]
COPY = import_module("evennia_boards.migrations.0005_copy_web_read_marks")


class ReadStateUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.board = Board.objects.create(name="Upgrade board", order=1)
        self.other = Board.objects.create(name="Other board", order=2)
        # System posts write no own-post receipts.
        self.posts = [Post.create_post(self.board, None, f"Post {n}", "body") for n in range(1, 6)]
        self.leaf = MigrationExecutor(connection).loader.graph.leaf_nodes("evennia_boards")

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def test_web_read_attribute_becomes_board_marks(self):
        old = self.migrate(BEFORE)
        try:
            Suppression = old.get_model("evennia_boards", "PostReadSuppression")
            Suppression.objects.create(account_id=self.account.pk, post_id=self.posts[3].pk)
            self.account.db.boards_web_read = {
                str(self.board.pk): 2,
                str(self.other.pk): "4",
                "999999": 7,
                "not-a-board": 3,
            }
            self.account2.db.boards_web_read = {
                str(self.board.pk): True,
                str(self.other.pk): -2,
            }
            self.char1.db.boards_web_read = {str(self.board.pk): 5}
        finally:
            self.migrate(self.leaf)

        self.assertEqual(read_marks(self.account), {self.board.pk: 2, self.other.pk: 4})
        self.assertEqual(read_marks(self.account2), {})
        self.assertEqual(BoardReadMark.objects.count(), 2)
        self.assertEqual(
            list(PostReadReceipt.objects.values_list("account_id", "post_id", "reason")),
            [(self.account.pk, self.posts[3].pk, "ignored")],
        )
        self.assertFalse(PostReadReceipt.objects.filter(reason="opened").exists())
        self.account.attributes.reset_cache()
        self.assertEqual(self.account.db.boards_web_read[str(self.board.pk)], 2)

    def test_replay_is_idempotent_and_never_lowers(self):
        self.account.db.boards_web_read = {str(self.board.pk): 2}
        schema_editor = SimpleNamespace(connection=connection)
        COPY.copy_web_read_marks(global_apps, schema_editor)
        self.assertEqual(read_marks(self.account), {self.board.pk: 2})
        BoardReadMark.objects.filter(account=self.account, board=self.board).update(post_number=5)
        COPY.copy_web_read_marks(global_apps, schema_editor)
        COPY.copy_web_read_marks(global_apps, schema_editor)
        self.assertEqual(read_marks(self.account), {self.board.pk: 5})
        self.assertEqual(BoardReadMark.objects.count(), 1)

    def test_non_mapping_attribute_values_are_skipped(self):
        self.account.db.boards_web_read = "7"
        self.account2.db.boards_web_read = [self.board.pk, 3]
        COPY.copy_web_read_marks(global_apps, SimpleNamespace(connection=connection))
        self.assertFalse(BoardReadMark.objects.exists())

    def test_oversized_decimal_markers_are_skipped(self):
        oversized = "9" * 5000
        self.account.db.boards_web_read = {
            str(self.board.pk): oversized,
            oversized: 1,
            str(self.other.pk): 3,
        }
        COPY.copy_web_read_marks(global_apps, SimpleNamespace(connection=connection))
        self.assertEqual(read_marks(self.account), {self.other.pk: 3})

    def test_out_of_range_markers_are_skipped(self):
        _, maximum = connection.ops.integer_field_range("PositiveIntegerField")
        self.account.db.boards_web_read = {str(self.board.pk): maximum + 1, str(self.other.pk): 3}
        self.account2.db.boards_web_read = {
            str(self.board.pk): maximum,
            str(self.other.pk): str(maximum + 1),
        }
        COPY.copy_web_read_marks(global_apps, SimpleNamespace(connection=connection))
        self.assertEqual(read_marks(self.account), {self.other.pk: 3})
        self.assertEqual(read_marks(self.account2), {self.board.pk: maximum})

    def test_reverse_drops_opened_receipts_and_marks_only(self):
        self.account.db.boards_web_read = {str(self.board.pk): 1}
        PostReadReceipt.objects.create(account=self.account, post=self.posts[1])
        commit_rendered_state(self.account, opened_ids=[self.posts[2].pk])
        BoardReadMark.objects.create(account=self.account, board=self.other, post_number=3)
        old = self.migrate(BEFORE)
        try:
            Suppression = old.get_model("evennia_boards", "PostReadSuppression")
            self.assertEqual(
                list(Suppression.objects.values_list("account_id", "post_id")),
                [(self.account.pk, self.posts[1].pk)],
            )
        finally:
            self.migrate(self.leaf)
        self.assertEqual(
            list(PostReadReceipt.objects.values_list("post_id", "reason")),
            [(self.posts[1].pk, "ignored")],
        )
        # Marks raised after the upgrade are lost; the Attribute is copied again.
        self.assertEqual(read_marks(self.account), {self.board.pk: 1})
