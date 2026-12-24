# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Populated Board grant backfill preserves exact legacy Topic provenance."""

from dataclasses import asdict
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from evennia.utils.create import create_account
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_links.notices import NoticeEvent
from evennia_notices.models import (
    BoardPostActivity,
    BoardPostDelivery,
    DeliveryReceipt,
    Notice,
    Recipient,
    TopicEvidence,
    TopicItemReceipt,
    TopicOccurrenceReceipt,
    TopicOutbox,
    ViewerSuppression,
)
from evennia_notices.models import (
    NoticeEvent as StoredNoticeEvent,
)
from evennia_notices.services import _fingerprint
from evennia_notices.topics import _witness_data


@skipUnless(
    apps.is_installed("evennia_boards") and apps.is_installed("evennia_plots"),
    "Requires the installed Board and Plot providers",
)
@override_settings(
    LINKS_NOTICE_SOURCES={"topics": "evennia_notices.topics.TopicsSource"},
    NOTICES_ENABLED=True,
)
class BoardActivityBackfillTests(EvenniaTestMixin, TransactionTestCase):
    def store_receipt(self, recipient, source, event, *, hinted=False):
        notice = Notice.objects.create(recipient=recipient, source=source)
        stored = StoredNoticeEvent.objects.create(
            notice=notice,
            event_id=event.event_id,
            occurred_at=event.occurred_at,
            replacement_key=event.replacement_key,
            subject=asdict(event.subject) if event.subject else None,
            actors=[asdict(actor) for actor in event.actors],
            payload=event.payload,
            action_kind=event.action_kind,
            hint_attempted_at=timezone.now() if hinted else None,
        )
        return DeliveryReceipt.objects.create(
            recipient=recipient,
            source=source,
            event_id=event.event_id,
            fingerprint=_fingerprint(event),
            disposition="retained",
            stored_event=stored,
        )

    def target_without_board_activity(self, leaves):
        replace = {
            ("evennia_notices", "0005_backfill_board_post_activity"): (
                "evennia_notices",
                "0003_topicingress_topicorigin_topicitemreceipt_and_more",
            ),
            ("evennia_notices", "0006_boardpostdelivery_occurrence"): (
                "evennia_notices",
                "0003_topicingress_topicorigin_topicitemreceipt_and_more",
            ),
            ("evennia_boards", "0007_alter_subscriptionposthandling_reason"): (
                "evennia_boards",
                "0005_copy_web_read_marks",
            ),
        }
        return [replace.get(node, node) for node in leaves]

    def test_backfill_uses_original_topic_viewers_and_retained_evidence(self):
        from evennia_boards.integrations.notices import POST_FIELDS, event_for
        from evennia_boards.models import Board, Post, Subscription

        account = self.account
        plot_winner = self.account2
        account.characters.add(self.char1)
        plot_winner.characters.add(self.char2)
        suppressed = create_account("Backfill suppressed owner", None, "topic-test-password")
        appended = create_account("Backfill appended owner", None, "topic-test-password")
        deleted_witness = create_account("Backfill deleted witness", None, "topic-test-password")
        deleted_witness_id = deleted_witness.pk
        for owner in (plot_winner, suppressed, appended):
            owner.characters.add(self.char1)
        board = Board.objects.create(name="Legacy grant backfill")
        subscription = Subscription.objects.create(account=account, board=board)
        with patch("evennia_boards.notices.post_committed"):
            primary_post = Post.create_post(board, self.char2, "Retained Topic grant", "")
            pruned_post = Post.create_post(board, self.char2, "Pruned Topic grant", "")
            cleared_post = Post.create_post(board, self.char2, "Cleared Topic grant", "")

        from evennia_plots.integrations.topics import provider
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        plot = PlotThread.create_thread("Legacy grant plot", self.char2)
        plot.activate()
        plot.tags.add(PlotTag.objects.create(name="Legacy grant tag", is_major=True))
        linked_provider = next(link for link in provider.links if link.bridge is PlotBoardLink)
        board_recipient = Recipient.objects.create(account=account)
        character_recipient = Recipient.objects.create(character=self.char1)
        board_events = []
        topic_fixtures = []
        fixtures = (
            (primary_post, False, False),
            (pruned_post, True, False),
            (cleared_post, False, True),
        )
        for post, should_prune, should_clear in fixtures:
            post_row = Post.objects.filter(pk=post.pk).values_list(*POST_FIELDS).get()
            board_event = event_for(subscription, post_row)
            board_receipt = self.store_receipt(board_recipient, "boards", board_event)
            board_events.append((post.pk, board_receipt.pk))

            link, _ = PlotBoardLink.create_link(plot, post, linked_by=self.char2)
            [witness] = linked_provider.capture_links("default", (link.pk,))
            subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
            outbox = TopicOutbox.objects.create(
                recipient=character_recipient,
                occurrence=f"plot-follow-{post.pk}",
                subject=subject,
                settled_at=timezone.now(),
            )
            claim = TopicItemReceipt.objects.create(
                recipient=character_recipient,
                subject=subject,
            )
            TopicEvidence.objects.create(
                outbox=outbox,
                claim=claim,
                enrollment_id=post.pk,
                generation=uuid4(),
                witness=_witness_data(
                    witness, [account.pk, plot_winner.pk, suppressed.pk, deleted_witness.pk], None
                ),
            )
            if post.pk == primary_post.pk:
                # A later appended witness is not part of the immutable
                # original delivery whose receipt is being reconstructed.
                appended_outbox = TopicOutbox.objects.create(
                    recipient=character_recipient,
                    occurrence=outbox.occurrence,
                    subject=subject,
                    settled_at=timezone.now(),
                )
                TopicEvidence.objects.create(
                    outbox=appended_outbox,
                    claim=claim,
                    enrollment_id=post.pk,
                    generation=uuid4(),
                    witness=_witness_data(witness, [appended.pk], None),
                )
            topic_event = NoticeEvent(
                f"topic-follow-{outbox.pk}",
                outbox.created_at,
                payload={"claim": claim.pk, "group": "legacy-board-grant"},
            )
            topic_receipt = self.store_receipt(
                character_recipient,
                "topics",
                topic_event,
                hinted=not should_prune,
            )
            if should_clear:
                topic_receipt.stored_event.cleared_at = timezone.now()
                topic_receipt.stored_event.save(update_fields=("cleared_at",))
            plot_event = NoticeEvent(
                f"plot-follow-{post.pk}",
                outbox.created_at,
                payload={"occurrence": outbox.occurrence},
            )
            plot_receipt = self.store_receipt(character_recipient, "plots", plot_event)
            claim.delivery = topic_receipt
            claim.save(update_fields=("delivery",))
            ViewerSuppression.objects.create(
                receipt=topic_receipt,
                account=suppressed,
                reason="ignored",
            )
            TopicOccurrenceReceipt.objects.create(
                recipient=character_recipient,
                occurrence=outbox.occurrence,
                plots=plot_receipt,
                topics=topic_receipt,
                grants={
                    str(account.pk): "topics",
                    str(plot_winner.pk): "plots",
                    str(suppressed.pk): "topics",
                    str(deleted_witness.pk): "topics",
                },
            )
            if should_prune:
                TopicEvidence.objects.filter(outbox=outbox).delete()
            topic_fixtures.append(
                (post.pk, board_receipt.pk, topic_receipt.pk, should_prune, should_clear)
            )

        deleted_witness.delete()
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        old = self.target_without_board_activity(latest)
        try:
            executor.migrate(old)
            old_applied = MigrationRecorder(connection).applied_migrations()
            for migration in (
                "0004_boardpostactivity_boardpostdelivery_and_more",
                "0005_backfill_board_post_activity",
                "0006_boardpostdelivery_occurrence",
            ):
                self.assertNotIn(("evennia_notices", migration), old_applied)
            old_tables = set(connection.introspection.table_names())
            self.assertNotIn(BoardPostActivity._meta.db_table, old_tables)
            self.assertNotIn(BoardPostDelivery._meta.db_table, old_tables)
            from evennia_links.notices import NoticeContext
            from evennia_notices.services import project, snapshot_ignore
            from evennia_notices.topics import prune_evidence

            # Current code stays usable while only the prior Topics schema
            # exists. Exercise the actual pre-ledger database before applying
            # the new migrations, including pruning settled evidence.
            old_context = NoticeContext(account, self.char1)
            self.assertIn(primary_post.title, project(old_context, source="topics")[0].text)
            with override_settings(
                LINKS_NOTICE_SOURCES={
                    "topics": "evennia_notices.topics.TopicsSource",
                    "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
                }
            ):
                snapshot_ignore(None, account)
            prune_evidence(timezone.now())
            MigrationExecutor(connection).migrate(latest)
        finally:
            MigrationExecutor(connection).migrate(latest)

        primary = BoardPostActivity.objects.get(account=account, post_id=primary_post.pk)
        self.assertEqual(primary.current_source, "topics")
        self.assertEqual(
            primary.deliveries.get(source="boards").receipt_id,
            dict((post_id, receipt_id) for post_id, receipt_id in board_events)[primary_post.pk],
        )
        topic_delivery = primary.deliveries.get(
            source="topics", state=BoardPostDelivery.State.ACTIVE
        )
        self.assertEqual(topic_delivery.account_id, account.pk)
        self.assertEqual(
            topic_delivery.receipt_id,
            next(row[2] for row in topic_fixtures if row[0] == primary_post.pk),
        )
        self.assertFalse(
            BoardPostActivity.objects.filter(account=plot_winner, post_id=primary_post.pk).exists()
        )
        self.assertFalse(
            BoardPostActivity.objects.filter(account=suppressed, post_id=primary_post.pk).exists()
        )
        self.assertFalse(
            BoardPostActivity.objects.filter(
                account_id=deleted_witness_id, post_id=primary_post.pk
            ).exists()
        )
        self.assertFalse(
            BoardPostActivity.objects.filter(account=appended, post_id=primary_post.pk).exists()
        )

        pruned = BoardPostActivity.objects.get(account=account, post_id=pruned_post.pk)
        self.assertEqual(pruned.current_source, "boards")
        self.assertFalse(pruned.deliveries.filter(source="topics").exists())
        self.assertTrue(pruned.deliveries.filter(source="boards", state="active").exists())
        self.assertEqual(
            set(
                DeliveryReceipt.objects.filter(pk__in=[row[1] for row in board_events]).values_list(
                    "pk", flat=True
                )
            ),
            {row[1] for row in board_events},
        )

        cleared = BoardPostActivity.objects.get(account=account, post_id=cleared_post.pk)
        self.assertEqual(cleared.state, BoardPostActivity.State.ACKNOWLEDGED)
        self.assertIsNone(cleared.current_delivery_id)
        self.assertFalse(cleared.deliveries.filter(state=BoardPostDelivery.State.ACTIVE).exists())

        from evennia_links.notices import NoticeContext
        from evennia_notices.services import mutate, project

        context = NoticeContext(account, self.char1)
        visible = project(context, source="topics")
        visible_events = [event for item in visible for event in item.events]
        original_outbox = topic_delivery.evidence.get().outbox
        self.assertEqual(
            {event.event_id for event in visible_events}, {f"topic-follow-{original_outbox.pk}"}
        )
        self.assertEqual(visible_events[0].payload["claim"], topic_delivery.item_receipt_id)
        self.assertIn(primary_post.title, visible[0].text)
        [(_, command, _)] = visible[0].actions
        self.assertEqual(command, f"+bb {board.name}/{primary_post.post_number}")
        self.assertFalse(project(NoticeContext(appended, self.char1), source="topics"))
        self.assertFalse(project(NoticeContext(suppressed, self.char1), source="topics"))
        self.assertFalse(project(NoticeContext(plot_winner, self.char1), source="topics"))
        mutate(context, visible[0].notice.public_ref, "clear")
        self.assertFalse(project(context, source="topics"))
