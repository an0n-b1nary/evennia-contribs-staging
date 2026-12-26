# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Real installed producers, occurrence arbitration, and live visibility."""

from contextlib import suppress
from itertools import product
from unittest.mock import patch

from django.apps import apps
from django.test import override_settings
from evennia.utils.test_resources import EvenniaCommandTestMixin, EvenniaTest

from evennia_links.notices import NoticeContext
from evennia_links.topics import catalog, make_topic
from evennia_notices.models import TopicItemReceipt, TopicOccurrenceReceipt, TopicOutbox
from evennia_notices.services import project, set_preference
from evennia_notices.topics import change_follow, drain

REGISTRY = {
    "topics": "evennia_notices.topics.TopicsSource",
    "plots": "evennia_plots.integrations.notices.PlotNoticeSource",
}


@override_settings(LINKS_NOTICE_SOURCES=REGISTRY)
class TopicRoutingTests(EvenniaCommandTestMixin, EvenniaTest):
    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.context = NoticeContext(self.account, self.char1)

    def require(self, *labels):
        for label in labels:
            if not apps.is_installed(f"evennia_{label}"):
                self.skipTest(f"Requires {label}")

    def test_lore_major_promotion_and_public_metadata_only(self):
        self.require("lore")
        from evennia_lore.models import LoreEntry, LoreTag

        tag = LoreTag.objects.create(name="Summer", is_major=True)
        another = LoreTag.objects.create(name="SUMMER", is_major=False)
        key = make_topic("tag", "summer").key
        self.assertIn(key, catalog())
        change_follow(self.context, key)
        item = LoreEntry.create_entry(
            "Known title",
            self.char2,
            body="Secret words",
            summary="Known teaser",
            privacy=LoreEntry.Privacy.RESTRICTED,
        )
        another.entries.add(item)
        drain(self.char1)
        self.assertFalse(TopicOutbox.objects.exists())
        another.is_major = True
        another.save(update_fields=["is_major"])
        drain(self.char1)
        alerts = project(self.context)
        self.assertEqual(len(alerts), 1)
        self.assertIn("Known teaser", alerts[0].text)
        self.assertNotIn("Secret words", alerts[0].text)
        item.tags.add(tag)
        drain(self.char1)
        self.assertEqual(TopicItemReceipt.objects.count(), 1)
        self.assertEqual(len(project(self.context)), 1)
        from evennia_notices.services import mutate, snapshot_ignore

        snapshot_ignore(None, self.account)
        mutate(self.context, alerts[0].notice.public_ref, "read")
        self.assertFalse(project(self.context)[0].unread)
        item.archive()
        self.assertFalse(project(self.context))

    def test_social_profile_theme_offers_private_topic_follow_action(self):
        self.require("lore", "social")
        from evennia.utils.create import create_object

        from evennia_lore.models import LoreTag
        from evennia_social.commands.finger import CmdFinger
        from evennia_social.tests.base import SocialTestCharacter

        LoreTag.objects.create(name="Signal", is_major=True)
        LoreTag.objects.create(name="Hidden Signal", is_major=True)
        viewer = create_object(SocialTestCharacter, key="Topic Profile Viewer", location=self.room1)
        target = create_object(SocialTestCharacter, key="Topic Profile Target", location=self.room1)
        self.account.characters.add(viewer)
        self.account2.characters.add(target)
        target.followed_themes = {
            "Signal": {"public": True, "detail": "visible matched detail"},
            "Unmatched": {"public": True, "detail": "visible unmatched detail"},
            "Hidden Signal": {"public": False, "detail": "private detail"},
        }

        formatted = CmdFinger._format_themes(viewer, target)
        result = self.call(CmdFinger(), f"/themes {target.key}", caller=viewer)

        self.assertIn("|lc+follow Signal|ltFollow this topic|le", formatted)
        self.assertNotIn("+follow Unmatched", formatted)
        self.assertNotIn("Hidden Signal", formatted)
        self.assertIn("Signal (public)", result)
        self.assertIn("Follow this topic", result)
        self.assertIn('"visible matched detail"', result)
        self.assertIn("Unmatched (public)", result)
        self.assertIn('"visible unmatched detail"', result)
        self.assertNotIn("Hidden Signal", result)
        self.assertNotIn("private detail", result)

    def test_stopped_generation_cannot_replay(self):
        self.require("calendar")
        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent, EventTag

        topic = EventTag.objects.create(name="Summer")
        key = make_topic("tag", topic.name).key
        change_follow(self.context, key)
        event = CalendarEvent.create_event(self.char2, "A fresh event", timezone.now())
        event.tags.add(topic)
        self.assertEqual(TopicOutbox.objects.count(), 1)
        change_follow(self.context, key, stop=True)
        change_follow(self.context, key)
        drain(self.char1)
        self.assertFalse(project(self.context))
        event.tags.remove(topic)
        event.tags.add(topic)
        drain(self.char1)
        self.assertEqual(len(project(self.context)), 1)

    def test_preference_matrix_selects_one_native_group(self):
        self.require("plots", "scenes")
        from evennia_plots import threads
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.follows import change_mute
        from evennia_plots.models import (
            PlotActivity,
            PlotNoticeReceipt,
            PlotTag,
            PlotThread,
            ScenePlotLink,
            StorySceneLink,
        )
        from evennia_scenes.models import Scene

        tag = PlotTag.objects.create(name="Summer", is_major=True)
        key = make_topic("tag", tag.name).key
        plot = PlotThread.create_thread("The summer plot", self.char2)
        plot.activate()
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, key)
        rank = {"off": 0, "summary": 1, "immediate": 2}
        for plot_mode, topic_mode in product(rank, repeat=2):
            with self.subTest(plots=plot_mode, topics=topic_mode):
                set_preference(self.context, "plots", plot_mode)
                set_preference(self.context, "topics", topic_mode)
                scene = Scene.objects.create(title=f"{plot_mode}/{topic_mode}", creator=self.char2)
                ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
                drain(self.char1)
                receipt = TopicOccurrenceReceipt.objects.latest("pk")
                expected = (
                    "topics"
                    if rank[topic_mode] > rank[plot_mode]
                    else "plots"
                    if rank[plot_mode]
                    else None
                )
                self.assertEqual(receipt.grants.get(str(self.account.pk)), expected)
                self.assertEqual(
                    sum(bool(side) for side in (receipt.plots_id, receipt.topics_id)),
                    int(expected is not None),
                )

        story = threads.add_thread(plot, self.char2, "Muted scoped link")
        self.assertEqual(change_mute(plot, self.char1, story.number), "muted")
        set_preference(self.context, "plots", "summary")
        set_preference(self.context, "topics", "immediate")
        scene = Scene.objects.create(title="Muted overlap scene", creator=self.char2)

        ScenePlotLink.create_link(scene, plot, linked_by=self.char2, story_thread=story)
        scoped = StorySceneLink.objects.get(scene_id=scene.pk, story_thread=story)
        scoped_activity = PlotActivity.objects.get(subject_id=scoped.pk, thread=story)
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(
                character=self.char1,
                thread=story,
                activity__kind=PlotActivity.Kind.SCENE,
            ).exists()
        )
        drain(self.char1)
        self.assertFalse(
            TopicOccurrenceReceipt.objects.filter(
                occurrence=f"plot-follow-{scoped_activity.pk}"
            ).exists()
        )

        whole, _ = ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        whole_activity = PlotActivity.objects.get(subject_id=whole.pk, thread__isnull=True)
        drain(self.char1)
        occurrence = TopicOccurrenceReceipt.objects.get(
            occurrence=f"plot-follow-{whole_activity.pk}"
        )
        self.assertEqual(occurrence.grants.get(str(self.account.pk)), "topics")
        self.assertEqual(sum(bool(side) for side in (occurrence.plots_id, occurrence.topics_id)), 1)
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(activity=whole_activity, character=self.char1).exists()
        )

    def test_stage_rollback_removes_outbox(self):
        self.require("calendar")
        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent, EventTag

        tag = EventTag.objects.create(name="Summer")
        change_follow(self.context, make_topic("tag", tag.name).key)
        event = CalendarEvent.create_event(self.char2, "Rolled back", timezone.now())
        with (
            patch("evennia_notices.topics.TopicEvidence.objects.using", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            event.tags.add(tag)
        self.assertFalse(event.tags.exists())
        self.assertFalse(TopicOutbox.objects.exists())

    def test_region_namespace_collision_is_lore_only(self):
        self.require("lore", "regions")
        from evennia_lore.models import LoreEntry, LoreRegionLink, LoreTag
        from evennia_regions.models import Region

        tag = LoreTag.objects.create(name="Coast", is_major=True)
        region = Region.create_region("Coast", self.char2)
        change_follow(self.context, make_topic("region", region.name).key)
        item = LoreEntry.create_entry("Region example", self.char2)
        item.tags.add(tag)
        drain(self.char1)
        self.assertFalse(TopicOutbox.objects.exists())
        LoreRegionLink.create_link(item, region.pk, linked_by=self.char2)
        drain(self.char1)
        self.assertEqual(len(project(self.context)), 1)
        region.archive()
        self.assertFalse(project(self.context))

    def test_plots_alone_discover_major_tags(self):
        self.require("plots")
        from evennia_plots.models import PlotTag, PlotThread

        major = PlotTag.objects.create(name="Coast", is_major=True)
        minor = PlotTag.objects.create(name="Moor", is_major=False)
        key = make_topic("tag", major.name).key
        self.assertIn(key, catalog())
        self.assertNotIn(make_topic("tag", minor.name).key, catalog())
        change_follow(self.context, key)
        plot = PlotThread.create_thread("Local plot", self.char2, privacy="private")
        plot.tags.add(major)
        drain(self.char1)
        self.assertFalse(TopicOutbox.objects.exists())
        plot.edit(self.char2, privacy="invite_only")
        drain(self.char1)
        self.assertEqual(len(project(self.context)), 1)

    def test_calendar_scene_direct_link_and_privacy(self):
        self.require("calendar", "scenes")
        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent, EventTag, SceneCalendarLink
        from evennia_scenes.models import Scene

        tag = EventTag.objects.create(name="Coast")
        event = CalendarEvent.create_event(self.char2, "Local event", timezone.now())
        event.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        scene = Scene.objects.create(
            title="Private witness",
            creator=self.char2,
            privacy=Scene.Privacy.VIEW_PRIVATE,
        )
        with patch("evennia_scenes.commands._is_staff", return_value=False):
            SceneCalendarLink.create_link(event, scene.pk, linked_by=self.char2)
            drain(self.char1)
            self.assertFalse(project(self.context))
            scene.privacy = Scene.Privacy.PUBLIC
            scene.save(update_fields=["privacy"])
            drain(self.char1)
            self.assertIn("Private witness", project(self.context)[0].text)
            scene.archive()
            self.assertFalse(project(self.context))

    @override_settings(BOARDS_CALENDAR_APP_LABEL="evennia_calendar")
    def test_calendar_boards_direct_link_and_post_archive(self):
        self.require("calendar", "boards")
        from django.utils import timezone

        from evennia_boards.models import Board, Post, PostCalendarLink
        from evennia_calendar.models import CalendarEvent, EventTag

        tag = EventTag.objects.create(name="Coast")
        event = CalendarEvent.create_event(self.char2, "Local event", timezone.now())
        event.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        post = Post.create_post(
            Board.objects.create(name="Topic board"), self.char2, "Public post", ""
        )
        PostCalendarLink.create_link(post, event.pk, linked_by=self.char2)
        drain(self.char1)
        self.assertIn("Public post", project(self.context)[0].text)
        post.archive()
        self.assertFalse(project(self.context))

    def test_shared_character_accounts_see_only_their_winning_projection(self):
        self.require("plots", "scenes")
        from evennia_notices.services import mutate
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene

        self.account2.characters.add(self.char1)
        alternate = NoticeContext(self.account2, self.char1)
        tag = PlotTag.objects.create(name="Shared", is_major=True)
        plot = PlotThread.create_thread("Shared plot", self.char2)
        plot.activate()
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "plots", "immediate")
        set_preference(alternate, "topics", "immediate")
        scene = Scene.objects.create(title="Shared scene", creator=self.char2)
        ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        drain(self.char1)
        self.assertEqual([item.notice.source for item in project(self.context)], ["plots"])
        self.assertEqual([item.notice.source for item in project(alternate)], ["topics"])
        self.assertEqual(TopicOccurrenceReceipt.objects.count(), 1)
        if apps.is_installed("evennia_social"):
            from evennia.utils.create import create_account, create_object

            from evennia_social import ignore

            account = create_account("Unrelated ignore account", "", "topic-test-password")
            unrelated = create_object("evennia.DefaultCharacter", key="Unrelated", nohome=True)
            account.characters.add(unrelated)
            scene.archive()
            self.assertTrue(ignore.set_entry(self.account2, unrelated))
            self.assertIsNotNone(ignore.remove_entry(self.account2, unrelated))
            scene.unarchive()
            self.assertEqual([item.notice.source for item in project(self.context)], ["plots"])
            self.assertEqual([item.notice.source for item in project(alternate)], ["topics"])
        topic = project(alternate)[0]
        mutate(alternate, topic.notice.public_ref, "clear")
        self.assertFalse(project(self.context, status="unread"))
        self.assertFalse(project(alternate, status="unread"))

    def test_actorless_calendar_requires_factory_provenance(self):
        self.require("calendar")
        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent, EventTag

        tag = EventTag.objects.create(name="Feed")
        change_follow(self.context, make_topic("tag", tag.name).key)
        imported = CalendarEvent.objects.create(
            title="Ambiguous origin", scheduled_time=timezone.now()
        )
        attested = CalendarEvent.create_event(None, "Scheduled feed", timezone.now())
        imported.tags.add(tag)
        attested.tags.add(tag)
        drain(self.char1)
        self.assertEqual(len(project(self.context)), 1)
        self.assertIn("Scheduled feed", project(self.context)[0].text)

    def test_pruned_history_retains_lifetime_claim(self):
        self.require("lore")
        from datetime import timedelta

        from django.utils import timezone

        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import maintain, mutate

        tag = LoreTag.objects.create(name="Prune", is_major=True)
        change_follow(self.context, make_topic("tag", tag.name).key)
        item = LoreEntry.create_entry("Retained claim", self.char2)
        item.tags.add(tag)
        drain(self.char1)
        mutate(self.context, project(self.context)[0].notice.public_ref, "clear")
        maintain(timezone.now() + timedelta(days=60))
        self.assertEqual(TopicItemReceipt.objects.count(), 1)
        self.assertFalse(TopicOutbox.objects.exists())
        self.assertFalse(DeliveryReceipt.objects.get(source="topics").stored_event_id)
        item.tags.remove(tag)
        item.tags.add(tag)
        drain(self.char1)
        self.assertEqual(DeliveryReceipt.objects.filter(source="topics").count(), 1)
        self.assertFalse(project(self.context))

    def test_plots_board_direct_link(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        plot = PlotThread.create_thread("Plot for linked Board post", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Board linkage", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        board = Board.objects.create(name="Topic/2 linked Board")
        post = Post.create_post(board, self.char2, "Direct linked Board post", "")
        PlotBoardLink.create_link(plot, post, linked_by=self.char2)
        drain(self.char1)
        [item] = project(self.context, source="topics")
        self.assertIn("Direct linked Board post", item.text)
        from evennia_boards.integrations.topics import render

        [action] = render(None, post, self.context).actions
        self.assertEqual(action.command, f"+bb 1/{post.post_number}")
        self.assertEqual(action.label, "Read post on board")
        self.assertEqual(action.route_name, "evennia_boards:post-detail")
        self.assertEqual(action.route_args, (board.pk, post.pk))
        post.archive()
        self.assertFalse(project(self.context, source="topics"))

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        }
    )
    def test_legacy_board_and_topic_receipts_reconcile_from_exact_provenance(self):
        self.require("boards")
        from dataclasses import asdict
        from uuid import uuid4

        from django.utils import timezone
        from evennia.utils.create import create_account

        from evennia_boards.integrations.notices import POST_FIELDS, event_for
        from evennia_boards.models import Board, Post, Subscription
        from evennia_links.notices import NoticeEvent as LinkNoticeEvent
        from evennia_notices.board_activity import reconcile_legacy_account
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
        from evennia_notices.services import _fingerprint, route

        board = Board.objects.create(name="Legacy receipt reconciliation")
        subscription = Subscription.objects.create(account=self.account, board=board)
        with patch("evennia_boards.notices.post_committed"):
            post = Post.create_post(board, self.char2, "Legacy linked item", "")
        row = Post.objects.filter(pk=post.pk).values_list(*POST_FIELDS).get()
        board_event = event_for(subscription, row)
        board_result = route(self.account, source="boards", event=board_event)
        self.assertEqual(board_result.status, "retained")
        board_receipt = DeliveryReceipt.objects.get(pk=board_result.receipt)

        topic_subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        occurrence_key = f"legacy-occurrence-{uuid4()}"
        recipient, _ = Recipient.objects.get_or_create(character=self.char1)
        outbox = TopicOutbox.objects.create(
            recipient=recipient,
            occurrence=occurrence_key,
            subject=topic_subject,
            settled_at=timezone.now(),
        )
        claim = TopicItemReceipt.objects.create(recipient=recipient, subject=topic_subject)
        TopicEvidence.objects.create(
            outbox=outbox,
            claim=claim,
            enrollment_id=post.pk,
            generation=uuid4(),
            witness={"viewers": [self.account.pk, self.account2.pk]},
        )
        topic_event = LinkNoticeEvent(
            f"topic-follow-{outbox.pk}",
            outbox.created_at,
            payload={"claim": claim.pk, "group": "legacy-reconciliation"},
        )
        topic_notice = Notice.objects.create(recipient=recipient, source="topics")
        topic_stored = StoredNoticeEvent.objects.create(
            notice=topic_notice,
            event_id=topic_event.event_id,
            occurred_at=topic_event.occurred_at,
            replacement_key=topic_event.replacement_key,
            subject=asdict(topic_event.subject) if topic_event.subject else None,
            actors=[asdict(actor) for actor in topic_event.actors],
            payload=topic_event.payload,
            action_kind=topic_event.action_kind,
            hint_attempted_at=timezone.now(),
        )
        topic_receipt = DeliveryReceipt.objects.create(
            recipient=recipient,
            source="topics",
            event_id=topic_event.event_id,
            fingerprint=_fingerprint(topic_event),
            disposition="retained",
            stored_event=topic_stored,
        )
        plot_event = LinkNoticeEvent(
            f"legacy-plot-{uuid4()}",
            timezone.now(),
            payload={"occurrence": occurrence_key},
        )
        plot_notice = Notice.objects.create(recipient=recipient, source="plots")
        plot_stored = StoredNoticeEvent.objects.create(
            notice=plot_notice,
            event_id=plot_event.event_id,
            occurred_at=plot_event.occurred_at,
            replacement_key=plot_event.replacement_key,
            subject=asdict(plot_event.subject) if plot_event.subject else None,
            actors=[asdict(actor) for actor in plot_event.actors],
            payload=plot_event.payload,
            action_kind=plot_event.action_kind,
        )
        plot_receipt = DeliveryReceipt.objects.create(
            recipient=recipient,
            source="plots",
            event_id=plot_event.event_id,
            fingerprint=_fingerprint(plot_event),
            disposition="retained",
            stored_event=plot_stored,
        )
        native_occurrence = TopicOccurrenceReceipt.objects.create(
            recipient=recipient,
            occurrence=occurrence_key,
            plots=plot_receipt,
            topics=topic_receipt,
            grants={str(self.account.pk): "topics", str(self.account2.pk): "plots"},
        )
        claim.delivery = topic_receipt
        claim.save(update_fields=("delivery",))
        original_payload = dict(topic_stored.payload)
        original_fingerprint = topic_receipt.fingerprint
        ViewerSuppression.objects.create(
            receipt=topic_receipt,
            account=self.account2,
            reason="ignored",
        )
        appended = create_account("Legacy appended viewer", None, "topic-test-password")
        appended.characters.add(self.char1)

        self.assertFalse(project(self.context, source="topics"))
        self.assertEqual(reconcile_legacy_account(self.account), 1)
        self.assertEqual(topic_stored.payload, original_payload)
        self.assertEqual(topic_receipt.fingerprint, original_fingerprint)
        self.account2.characters.add(self.char1)
        self.assertFalse(project(NoticeContext(self.account2, self.char1), source="topics"))
        self.assertFalse(project(NoticeContext(appended, self.char1), source="topics"))
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(
            activity.deliveries.get(source="boards").receipt_id,
            board_receipt.pk,
        )
        self.assertEqual(
            activity.deliveries.get(source="topics").receipt_id,
            topic_receipt.pk,
        )
        self.assertEqual(
            activity.deliveries.get(source="topics").occurrence_id,
            native_occurrence.pk,
        )
        from evennia_notices.board_activity import _topic_receipt_grants

        self.assertEqual(
            [row["account_id"] for row in _topic_receipt_grants(topic_receipt.pk, using="default")],
            [self.account.pk],
        )
        self.assertFalse(
            BoardPostActivity.objects.filter(account=self.account2, post_id=post.pk).exists()
        )
        self.assertFalse(
            BoardPostActivity.objects.filter(account=appended, post_id=post.pk).exists()
        )
        receipt_count = DeliveryReceipt.objects.count()
        reconcile_legacy_account(self.account)
        self.assertEqual(DeliveryReceipt.objects.count(), receipt_count)
        self.assertEqual(BoardPostDelivery.objects.filter(activity=activity).count(), 2)

        from evennia_boards.presentation import commit_rendered_state

        commit_rendered_state(self.account, opened_ids={post.pk})
        activity.refresh_from_db()
        plot_stored.refresh_from_db()
        board_notice = board_receipt.stored_event.notice
        board_notice.refresh_from_db()
        self.assertEqual(activity.state, BoardPostActivity.State.RESOLVED)
        self.assertIsNotNone(board_notice.retired_at)
        self.assertIsNone(plot_stored.read_at)

        with patch("evennia_boards.notices.post_committed"):
            settled_post = Post.create_post(board, self.char2, "Already cleared item", "")
        settled_fields = Post.objects.filter(pk=settled_post.pk).values_list(*POST_FIELDS).get()
        settled_result = route(
            self.account,
            source="boards",
            event=event_for(subscription, settled_fields),
        )
        settled_receipt = DeliveryReceipt.objects.get(pk=settled_result.receipt)
        settled_event = settled_receipt.stored_event
        settled_event.cleared_at = timezone.now()
        settled_event.save(update_fields=("cleared_at",))
        reconcile_legacy_account(self.account)
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=settled_post.pk).state,
            BoardPostActivity.State.ACKNOWLEDGED,
        )

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_native_plot_winner_does_not_suppress_independent_board_post_alert(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostActivity, TopicOccurrenceReceipt
        from evennia_notices.services import set_preference
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Plot-linked Board")
        Subscription.objects.create(account=self.account, board=board)
        plot = PlotThread.create_thread("Native Plot winner", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Native overlap", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "topics", "summary")
        set_preference(self.context, "plots", "summary")

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "A linked post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)

        visible = project(self.context)
        self.assertEqual({item.notice.source for item in visible}, {"boards", "plots"})
        self.assertFalse(project(self.context, source="topics"))
        occurrence = TopicOccurrenceReceipt.objects.get()
        self.assertEqual(occurrence.grants.get(str(self.account.pk)), "plots")
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertEqual(activity.current_source, "boards")
        self.assertEqual(activity.state, BoardPostActivity.State.ACTIVE)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_board_callback_probes_pending_native_plot_before_topics_dispatch(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_boards.notices import post_committed
        from evennia_notices.models import BoardPostActivity, DeliveryReceipt
        from evennia_notices.topics import _dispatch_fresh_board_subject
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        scenarios = (
            ("native-winner", "immediate", "immediate", "boards", True),
            ("topic-survivor", "off", "immediate", "topics", False),
        )
        for suffix, plot_mode, topic_mode, expected, expect_board_receipt in scenarios:
            with self.subTest(scenario=suffix):
                board = Board.objects.create(name=f"Callback order {suffix}")
                Subscription.objects.create(account=self.account, board=board)
                plot = PlotThread.create_thread(f"Callback order plot {suffix}", self.char2)
                plot.activate()
                tag = PlotTag.objects.create(name=f"Callback order tag {suffix}", is_major=True)
                plot.tags.add(tag)
                follow_plot(plot, self.char1)
                change_follow(self.context, make_topic("tag", tag.name).key)
                set_preference(self.context, "boards", "summary")
                set_preference(self.context, "topics", topic_mode)
                set_preference(self.context, "plots", plot_mode)

                with patch("evennia_boards.notices.post_committed"):
                    post = Post.create_post(board, self.char2, f"Post {suffix}", "")
                # Keep the producer's exact outbox pending while native Plot
                # staging and the later Boards callback race ahead of Topics.
                with (
                    self.captureOnCommitCallbacks(execute=True),
                    patch("evennia_notices.topics._dispatch_fresh_board_subject"),
                ):
                    PlotBoardLink.create_link(plot, post, linked_by=self.char2)
                subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
                [outbox] = TopicOutbox.objects.filter(subject=subject)

                with self.captureOnCommitCallbacks(execute=True):
                    post_committed(board.pk, post.pk)
                if outbox.settled_at is None:
                    _dispatch_fresh_board_subject(subject, "default", {outbox.pk})

                activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
                self.assertEqual(activity.current_source, expected)
                self.assertEqual(
                    DeliveryReceipt.objects.filter(
                        source="boards",
                        event_id__contains=f"-{post.pk}",
                    ).exists(),
                    expect_board_receipt,
                )
                if expected == "boards":
                    self.assertTrue(
                        DeliveryReceipt.objects.filter(
                            source="plots", event_id=outbox.occurrence
                        ).exists()
                    )
                    self.assertFalse(
                        DeliveryReceipt.objects.filter(
                            source="topics", event_id__startswith="board-topic-"
                        ).exists()
                    )
                else:
                    self.assertTrue(
                        DeliveryReceipt.objects.filter(
                            source="topics", event_id__startswith="board-topic-"
                        ).exists()
                    )

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_consumed_board_off_marker_does_not_block_late_topic_in_frozen_gap(self):
        self.require("plots", "boards")
        from datetime import timedelta

        from django.utils import timezone

        from evennia_boards.models import (
            Board,
            Post,
            StandaloneNoticeClaim,
            Subscription,
            SubscriptionPostHandling,
        )
        from evennia_notices.models import BoardPostActivity, DeliveryReceipt
        from evennia_notices.services import set_preference
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Frozen Topic gap")
        subscription = Subscription.objects.create(account=self.account, board=board)
        with patch("evennia_boards.notices.post_committed"):
            older = Post.create_post(board, self.char2, "Older gap", "")
            linked = Post.create_post(board, self.char2, "Handled linked post", "")
        now = timezone.now()
        Post.objects.filter(pk=older.pk).update(created_at=now - timedelta(minutes=2))
        Post.objects.filter(pk=linked.pk).update(created_at=now - timedelta(minutes=1))
        older.refresh_from_db()
        linked.refresh_from_db()
        Subscription.objects.filter(pk=subscription.pk).update(
            discovery_post_id=linked.pk,
            last_notified_at=older.created_at,
        )
        StandaloneNoticeClaim.objects.create(
            account=self.account,
            ranges={str(subscription.pk): [0, linked.pk, None]},
        )
        SubscriptionPostHandling.objects.create(
            subscription=subscription,
            post_id=linked.pk,
            post_created_at=linked.created_at,
            reason=SubscriptionPostHandling.Reason.OFF,
        )

        plot = PlotThread.create_thread("Frozen gap topic", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Frozen gap tag", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "off")
        set_preference(self.context, "topics", "immediate")
        set_preference(self.context, "plots", "off")
        set_preference(self.context, "boards", "summary")

        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, linked, linked_by=self.char2)

        activity = BoardPostActivity.objects.get(account=self.account, post_id=linked.pk)
        self.assertEqual(activity.current_source, "topics")
        self.assertTrue(
            DeliveryReceipt.objects.filter(
                source="topics", event_id__startswith="board-topic-"
            ).exists()
        )
        self.assertFalse(
            DeliveryReceipt.objects.filter(
                source="boards", event_id=f"boards-{subscription.pk}-{linked.pk}"
            ).exists()
        )
        self.assertTrue(
            SubscriptionPostHandling.objects.filter(
                subscription=subscription,
                post_id=linked.pk,
                reason=SubscriptionPostHandling.Reason.OFF,
            ).exists()
        )
        subscription.refresh_from_db()
        self.assertEqual(subscription.discovery_post_id, linked.pk)

    @override_settings(
        LINKS_NOTICE_SOURCES=REGISTRY,
        BOARDS_CALENDAR_APP_LABEL="evennia_calendar",
        NOTICES_ENABLED=True,
    )
    def test_old_boards_capability_uses_exact_legacy_topic_projection(self):
        self.require("calendar", "boards")
        from django.utils import timezone

        from evennia_boards.models import Board, Post, PostCalendarLink
        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.models import DeliveryReceipt

        board = Board.objects.create(name="Prior Boards capability")
        event_tag = EventTag.objects.create(name="Prior Boards capability tag")
        calendar_event = CalendarEvent.create_event(
            self.char2, "Prior Boards linked item", timezone.now()
        )
        calendar_event.tags.add(event_tag)
        change_follow(self.context, make_topic("tag", event_tag.name).key)
        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Prior Boards link", "")
        with (
            patch("evennia_notices.board_activity.integration_ready", return_value=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PostCalendarLink.create_link(post, calendar_event.pk, linked_by=self.char2)

        receipt = DeliveryReceipt.objects.get(source="topics", event_id__startswith="topic-follow-")
        self.assertIs(type(receipt.stored_event.payload.get("claim")), int)
        with patch("evennia_notices.board_activity.reconcile_legacy_account", return_value=0):
            [item] = project(self.context, source="topics", reconcile=False)
        self.assertEqual(item.notice.source, "topics")
        self.assertEqual(item.events[0].event_id, receipt.event_id)

    def test_old_boards_capability_preserves_native_plot_topic_receipt(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post
        from evennia_notices.models import DeliveryReceipt
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Prior Boards native capability")
        plot = PlotThread.create_thread("Prior native Plot", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Prior native Plot tag", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "plots", "off")
        post = Post.create_post(board, self.char2, "Prior native linked post", "")
        with (
            patch("evennia_notices.board_activity.integration_ready", return_value=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)
        subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        outbox = TopicOutbox.objects.get(subject=subject)
        receipt = DeliveryReceipt.objects.get(source="topics", event_id=f"topic-follow-{outbox.pk}")
        occurrence = TopicOccurrenceReceipt.objects.get(occurrence=outbox.occurrence)
        self.assertEqual(occurrence.topics_id, receipt.pk)
        self.assertEqual(occurrence.grants, {str(self.account.pk): "topics"})
        [item] = project(self.context, source="topics", reconcile=False)
        self.assertEqual(item.events[0].event_id, receipt.event_id)
        self.assertIn(post.title, item.text)

    def test_native_scoped_retry_and_read_restore_for_shared_character(self):
        self.require("plots", "boards")
        from evennia.utils.create import create_account

        from evennia_boards.models import Board, Post, PostReadReceipt
        from evennia_notices import services
        from evennia_notices.board_activity import reconcile_legacy_account
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery
        from evennia_notices.services import RetryRouting
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        shared = create_account("Shared native Topic retry", None, "topic-test-password")
        shared.characters.add(self.char1)
        shared_context = NoticeContext(shared, self.char1)
        board = Board.objects.create(name="Shared native retry board")
        plot = PlotThread.create_thread("Shared native retry plot", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Shared native retry tag", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        for context in (self.context, shared_context):
            set_preference(context, "plots", "off")
            set_preference(context, "topics", "summary")
        post = Post.create_post(board, self.char2, "Shared native retry post", "")
        original_route = services._route_locked

        def fail_one_account(*args, **kwargs):
            if kwargs.get("source") == "topics" and kwargs.get("grants") == {shared.pk}:
                raise RetryRouting
            return original_route(*args, **kwargs)

        with (
            patch.object(services, "_route_locked", side_effect=fail_one_account),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)
        subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        outbox = TopicOutbox.objects.get(subject=subject)
        self.assertIsNone(outbox.settled_at)
        grants = BoardPostDelivery.objects.filter(activity__post_id=post.pk, source="topics")
        self.assertEqual(set(grants.values_list("account_id", flat=True)), {self.account.pk})
        drain(self.char1)
        outbox.refresh_from_db()
        self.assertIsNotNone(outbox.settled_at)
        self.assertEqual(
            set(grants.values_list("account_id", flat=True)), {self.account.pk, shared.pk}
        )
        occurrence = TopicOccurrenceReceipt.objects.get(occurrence=outbox.occurrence)
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "topics", str(shared.pk): "topics"}
        )
        self.assertEqual(grants.values("receipt_id").distinct().count(), 2)
        # Simulate a shared Board read made while an older Notices wheel is installed.
        PostReadReceipt.objects.create(
            account=self.account, post=post, reason=PostReadReceipt.Reason.OPENED
        )
        reconcile_legacy_account(self.account)
        self.assertEqual(
            BoardPostActivity.objects.get(account=self.account, post_id=post.pk).state,
            BoardPostActivity.State.RESOLVED,
        )
        self.assertEqual(grants.get(account=self.account).state, BoardPostDelivery.State.RESOLVED)
        self.assertEqual(grants.get(account=shared).state, BoardPostDelivery.State.ACTIVE)
        self.assertFalse(project(self.context, source="topics"))
        self.assertTrue(project(shared_context, source="topics"))

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_native_board_winner_reverses_with_only_saved_topic_path(self):
        self.require("plots", "boards")
        from evennia.utils.create import create_account

        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostActivity, BoardPostCandidate, BoardPostDelivery
        from evennia_notices.topics import _dispatch_board_subject
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        shared = create_account("Independent native Plot viewer", None, "topic-test-password")
        shared.characters.add(self.char1)
        shared_context = NoticeContext(shared, self.char1)
        board = Board.objects.create(name="Reversible native Board")
        subscription = Subscription.objects.create(account=self.account, board=board)
        plot = PlotThread.create_thread("Reversible native Plot", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Reversible native Topic", is_major=True)
        plot.tags.add(tag)
        set_preference(shared_context, "plots", "summary")
        set_preference(shared_context, "topics", "summary")
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "plots", "off")
        set_preference(self.context, "topics", "summary")
        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Reversible native post", "")
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertEqual(activity.current_source, "boards")
        candidate = BoardPostCandidate.objects.get(activity=activity)
        outbox = candidate.evidence.outbox
        self.assertIsNotNone(outbox.settled_at)
        occurrence = TopicOccurrenceReceipt.objects.get(occurrence=outbox.occurrence)
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "boards", str(shared.pk): "plots"}
        )
        set_preference(self.context, "topics", "immediate")
        self.assertTrue(_dispatch_board_subject(outbox.subject, "default"))
        activity.refresh_from_db()
        occurrence.refresh_from_db()
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "topics", str(shared.pk): "plots"}
        )
        self.assertEqual(
            activity.deliveries.get(source="boards").state, BoardPostDelivery.State.TRANSFERRED
        )
        self.assertIsNone(activity.hint_attempted_at)
        self.assertEqual(len(project(self.context, source="topics")), 1)
        self.assertFalse(project(self.context, source="boards"))

        # A pending Board retry must revalidate a quiet Topics winner whose
        # actual enrollment generation was stopped after the first transfer.
        from django.db import transaction

        from evennia_boards.integrations.notices import POST_FIELDS, event_for
        from evennia_notices.board_activity import lock_account_recipients, route_board_post
        from evennia_notices.services import _lock_account

        change_follow(self.context, make_topic("tag", tag.name).key, stop=True)
        fields = Post.objects.filter(pk=post.pk).values_list(*POST_FIELDS).get()
        with transaction.atomic():
            account = _lock_account(self.account.pk)
            lock_account_recipients(account)
            result = route_board_post(
                account, subscription, fields, event_for(subscription, fields)
            )
        self.assertEqual(result.status, "duplicate")
        activity.refresh_from_db()
        occurrence.refresh_from_db()
        self.assertEqual(activity.current_source, "boards")
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "boards", str(shared.pk): "plots"}
        )
        self.assertTrue(project(shared_context, source="plots"))
        self.assertEqual(
            activity.deliveries.get(source="boards").state, BoardPostDelivery.State.ACTIVE
        )
        self.assertFalse(project(self.context, source="topics"))
        self.assertEqual(len(project(self.context, source="boards")), 1)

    def test_native_plot_partial_defer_can_complete_exact_second_viewer(self):
        self.require("plots", "boards")
        from evennia.utils.create import create_account

        from evennia_boards.models import Board, Post
        from evennia_links.notices import Evaluation
        from evennia_notices import topics
        from evennia_notices.models import DeliveryReceipt, ViewerSuppression
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        shared = create_account("Native deferred plot owner", None, "topic-test-password")
        shared.characters.add(self.char1)
        shared_context = NoticeContext(shared, self.char1)
        board = Board.objects.create(name="Native partial defer board")
        plot = PlotThread.create_thread("Native partial defer plot", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Native partial defer tag", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        for context in (self.context, shared_context):
            set_preference(context, "plots", "summary")
            set_preference(context, "topics", "summary")
        post = Post.create_post(board, self.char2, "Native partial defer post", "")
        original_evaluate = topics.evaluate

        def defer_one_account(adapter, events, context):
            if context.account.pk == shared.pk:
                return {event.event_id: Evaluation("defer") for event in events}
            return original_evaluate(adapter, events, context)

        with (
            patch.object(topics, "evaluate", side_effect=defer_one_account),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)
        subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        outbox = TopicOutbox.objects.get(subject=subject)
        self.assertIsNone(outbox.settled_at)
        occurrence = TopicOccurrenceReceipt.objects.get(occurrence=outbox.occurrence)
        self.assertEqual(occurrence.grants, {str(self.account.pk): "plots"})
        receipt = DeliveryReceipt.objects.get(
            pk=occurrence.plots_id,
            recipient__character=self.char1,
            source="plots",
            event_id=outbox.occurrence,
        )
        self.assertTrue(
            ViewerSuppression.objects.filter(
                receipt=receipt, account=shared, reason="native-deferred"
            ).exists()
        )
        drain(self.char1)
        outbox.refresh_from_db()
        occurrence.refresh_from_db()
        self.assertIsNotNone(outbox.settled_at)
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "plots", str(shared.pk): "plots"}
        )
        self.assertFalse(ViewerSuppression.objects.filter(receipt=receipt, account=shared).exists())
        self.assertIsNone(receipt.stored_event.hint_attempted_at)
        self.assertEqual(
            project(shared_context, source="plots")[0].events[0].event_id, receipt.event_id
        )
        self.assertFalse(project(shared_context, source="topics"))

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_legacy_shared_topic_sibling_clear_preserves_reversible_grant(self):
        self.require("plots", "boards")
        from datetime import timedelta

        from django.db import transaction
        from django.utils import timezone
        from evennia.utils.create import create_account, create_object

        from evennia_boards.integrations.notices import POST_FIELDS, event_for
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.board_activity import (
            lock_account_recipients,
            reconcile_legacy_account,
            route_board_post,
        )
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, DeliveryReceipt
        from evennia_notices.services import _lock_account, maintain, mutate
        from evennia_notices.topics import _dispatch_board_subject
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        shared = create_account("Legacy independently cleared owner", None, "topic-test-password")
        shared.characters.add(self.char1)
        shared_context = NoticeContext(shared, self.char1)
        self.account2.characters.remove(self.char2)
        self.account.characters.add(self.char2)
        author_account = create_account(
            "Separate legacy transfer author", None, "topic-test-password"
        )
        author = create_object(
            "evennia.DefaultCharacter", key="Separate legacy transfer author", nohome=True
        )
        author_account.characters.add(author)
        board = Board.objects.create(name="Legacy shared transfer board")
        subscription = Subscription.objects.create(account=self.account, board=board)
        plot = PlotThread.create_thread("Legacy shared transfer plot", author)
        plot.activate()
        tag = PlotTag.objects.create(name="Legacy shared transfer tag", is_major=True)
        plot.tags.add(tag)
        for character in (self.char1, self.char2):
            follow_plot(plot, character)
            change_follow(NoticeContext(self.account, character), make_topic("tag", tag.name).key)
        for context in (self.context, shared_context):
            set_preference(context, "plots", "off")
            set_preference(context, "topics", "summary")
        set_preference(self.context, "boards", "summary")
        with patch("evennia_boards.notices.post_committed"):
            post = Post.create_post(board, author, "Legacy independently cleared post", "")
        with (
            patch("evennia_notices.board_activity.integration_ready", return_value=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PlotBoardLink.create_link(plot, post, linked_by=author)
        subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        outbox = TopicOutbox.objects.get(subject=subject, recipient__character=self.char1)
        other_outbox = TopicOutbox.objects.get(subject=subject, recipient__character=self.char2)
        receipt = DeliveryReceipt.objects.get(source="topics", event_id=f"topic-follow-{outbox.pk}")
        other_receipt = DeliveryReceipt.objects.get(
            source="topics", event_id=f"topic-follow-{other_outbox.pk}"
        )
        receipt_keys = {
            receipt.pk: receipt.stored_event_id,
            other_receipt.pk: other_receipt.stored_event_id,
        }
        reconcile_legacy_account(self.account)
        reconcile_legacy_account(shared)
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        topic_deliveries = activity.deliveries.filter(source="topics")
        self.assertEqual(
            set(topic_deliveries.values_list("receipt_id", "state")),
            {
                (receipt.pk, BoardPostDelivery.State.ACTIVE),
                (other_receipt.pk, BoardPostDelivery.State.TRANSFERRED),
            },
        )
        occurrence = TopicOccurrenceReceipt.objects.get(
            occurrence=outbox.occurrence,
            recipient=outbox.recipient,
        )
        other_occurrence = TopicOccurrenceReceipt.objects.get(
            occurrence=other_outbox.occurrence,
            recipient=other_outbox.recipient,
        )
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "topics", str(shared.pk): "topics"}
        )
        self.assertEqual(other_occurrence.grants, {str(self.account.pk): "topics"})
        fields = Post.objects.filter(pk=post.pk).values_list(*POST_FIELDS).get()
        with transaction.atomic():
            account = _lock_account(self.account.pk)
            lock_account_recipients(account, create_account_owner=True)
            result = route_board_post(
                account, subscription, fields, event_for(subscription, fields)
            )
        self.assertEqual(result.status, "retained")
        occurrence.refresh_from_db()
        other_occurrence.refresh_from_db()
        self.assertEqual(
            occurrence.grants,
            {str(self.account.pk): "boards", str(shared.pk): "topics"},
        )
        self.assertEqual(other_occurrence.grants, {str(self.account.pk): "boards"})
        self.assertEqual(occurrence.topics_id, receipt.pk)
        self.assertEqual(other_occurrence.topics_id, other_receipt.pk)
        self.assertEqual(
            dict(
                DeliveryReceipt.objects.filter(pk__in=receipt_keys).values_list(
                    "pk", "stored_event_id"
                )
            ),
            receipt_keys,
        )
        activity.refresh_from_db()
        self.assertEqual(activity.current_source, "boards")
        self.assertEqual(
            set(topic_deliveries.values_list("state", flat=True)),
            {BoardPostDelivery.State.TRANSFERRED},
        )
        transferred = activity.deliveries.get(source="topics", receipt=receipt)
        self.assertEqual(transferred.state, BoardPostDelivery.State.TRANSFERRED)
        self.assertEqual(transferred.receipt_id, receipt.pk)
        shared_item = project(shared_context, source="topics")[0]
        mutate(shared_context, shared_item.notice.public_ref, "clear")
        receipt.stored_event.refresh_from_db()
        self.assertIsNone(receipt.stored_event.cleared_at)
        self.assertIsNone(receipt.stored_event.read_at)
        maintain(timezone.now() + timedelta(days=60))
        receipt.refresh_from_db()
        self.assertIsNotNone(receipt.stored_event_id)
        set_preference(self.context, "topics", "immediate")
        self.assertTrue(_dispatch_board_subject(subject, "default"))
        activity.refresh_from_db()
        transferred.refresh_from_db()
        occurrence.refresh_from_db()
        self.assertEqual(
            occurrence.grants, {str(self.account.pk): "topics", str(shared.pk): "topics"}
        )
        self.assertEqual(occurrence.topics_id, receipt.pk)
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(transferred.state, BoardPostDelivery.State.ACTIVE)
        self.assertEqual(transferred.receipt_id, receipt.pk)
        # The other account's acknowledgement and current reader's original
        # event identity are both preserved through the round trip.
        self.assertFalse(project(shared_context, source="topics"))
        [item] = project(self.context, source="topics")
        self.assertEqual(item.events[0].event_id, receipt.event_id)
        mutate(self.context, item.notice.public_ref, "clear")
        receipt.stored_event.refresh_from_db()
        self.assertIsNotNone(receipt.stored_event.cleared_at)

    @override_settings(
        LINKS_NOTICE_SOURCES=REGISTRY,
        BOARDS_CALENDAR_APP_LABEL="evennia_calendar",
        NOTICES_ENABLED=True,
    )
    def test_scoped_topic_read_restoration_settles_unsubscribed_board_post(self):
        self.require("calendar", "boards")
        from datetime import timedelta

        from django.utils import timezone

        from evennia_boards.models import Board, Post, PostCalendarLink, PostReadReceipt
        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.board_activity import reconcile_legacy_account
        from evennia_notices.models import (
            BoardPostActivity,
            BoardPostDelivery,
            DeliveryReceipt,
            NoticeEvent,
        )
        from evennia_notices.services import maintain

        board = Board.objects.create(name="Scoped restored Board read")
        event_tag = EventTag.objects.create(name="Scoped restored Board read tag")
        calendar_event = CalendarEvent.create_event(
            self.char2, "Scoped restored item", timezone.now()
        )
        calendar_event.tags.add(event_tag)
        change_follow(self.context, make_topic("tag", event_tag.name).key)
        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Scoped read post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PostCalendarLink.create_link(post, calendar_event.pk, linked_by=self.char2)

        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        delivery = BoardPostDelivery.objects.get(activity=activity, source="topics")
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(delivery.state, BoardPostDelivery.State.ACTIVE)
        PostReadReceipt.objects.create(
            account=self.account,
            post=post,
            reason=PostReadReceipt.Reason.OPENED,
        )

        reconcile_legacy_account(self.account)
        activity.refresh_from_db()
        delivery.refresh_from_db()
        self.assertEqual(activity.state, BoardPostActivity.State.RESOLVED)
        self.assertEqual(delivery.state, BoardPostDelivery.State.RESOLVED)
        self.assertFalse(project(self.context, source="topics"))

        receipt = DeliveryReceipt.objects.get(pk=delivery.receipt_id)
        old_event_id = receipt.stored_event_id
        NoticeEvent.objects.filter(pk=old_event_id).update(
            inactive_at=timezone.now() - timedelta(days=60),
            inactive_reason="resolved",
        )
        with self.captureOnCommitCallbacks(execute=True):
            later_event = CalendarEvent.create_event(
                self.char2, "Later independent Topic history", timezone.now()
            )
            later_event.tags.add(event_tag)

        future = timezone.now() + timedelta(days=60)
        maintain(now=future)
        receipt.refresh_from_db()
        self.assertIsNone(receipt.stored_event_id)
        self.assertFalse(NoticeEvent.objects.filter(pk=old_event_id).exists())
        self.assertTrue(project(self.context, source="topics"))
        self.assertTrue(DeliveryReceipt.objects.filter(pk=receipt.pk).exists())

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        BOARDS_CALENDAR_APP_LABEL="evennia_calendar",
        NOTICES_ENABLED=True,
    )
    def test_pruned_board_winner_keeps_unbound_topic_path_until_reversal(self):
        self.require("calendar", "boards")
        from datetime import timedelta

        from django.utils import timezone

        from evennia_boards.models import Board, Post, PostCalendarLink, Subscription
        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.models import (
            BoardPostActivity,
            BoardPostCandidate,
            BoardPostDelivery,
            DeliveryReceipt,
            TopicItemReceipt,
        )
        from evennia_notices.services import set_preference
        from evennia_notices.topics import _dispatch_board_subject, prune_evidence

        board = Board.objects.create(name="Reversible saved Topic path")
        Subscription.objects.create(account=self.account, board=board)
        tag = EventTag.objects.create(name="Reversible saved Topic path tag")
        calendar_event = CalendarEvent.create_event(self.char2, "Saved Topic event", timezone.now())
        calendar_event.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "topics", "summary")

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Saved Topic candidate", "")
        with self.captureOnCommitCallbacks(execute=True):
            PostCalendarLink.create_link(post, calendar_event.pk, linked_by=self.char2)

        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertEqual(activity.current_source, "boards")
        candidate = BoardPostCandidate.objects.get(activity=activity)
        self.assertEqual(candidate.settled_reason, "boards")
        outbox = candidate.evidence.outbox
        evidence_id = candidate.evidence_id

        # Model a saved, reversible candidate after its former scoped receipt
        # was compacted away. Its candidate is the remaining positive proof.
        topic_deliveries = list(
            BoardPostDelivery.objects.filter(activity=activity, source="topics")
        )
        old_receipts = []
        for delivery in topic_deliveries:
            if delivery.item_receipt_id:
                TopicItemReceipt.objects.filter(pk=delivery.item_receipt_id).update(delivery=None)
            if delivery.receipt_id:
                old_receipts.append(delivery.receipt_id)
            delivery.delete()
        for receipt in DeliveryReceipt.objects.filter(pk__in=old_receipts):
            if receipt.stored_event_id:
                receipt.stored_event.delete()
            receipt.delete()
        cutoff = timezone.now() - timedelta(days=60)
        BoardPostCandidate.objects.filter(pk=candidate.pk).update(
            settled_at=cutoff - timedelta(seconds=1)
        )
        type(outbox).objects.filter(pk=outbox.pk).update(settled_at=cutoff - timedelta(seconds=1))

        prune_evidence(cutoff)
        self.assertTrue(type(outbox).objects.filter(pk=outbox.pk).exists())
        self.assertTrue(type(candidate.evidence).objects.filter(pk=evidence_id).exists())

        set_preference(self.context, "topics", "immediate")
        subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        self.assertTrue(_dispatch_board_subject(subject, "default"))
        activity.refresh_from_db()
        self.assertEqual(activity.current_source, "topics")
        self.assertTrue(
            BoardPostDelivery.objects.filter(
                activity=activity,
                source="topics",
                state=BoardPostDelivery.State.ACTIVE,
            ).exists()
        )

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        BOARDS_CALENDAR_APP_LABEL="evennia_calendar",
        NOTICES_ENABLED=True,
    )
    def test_multi_character_topic_winner_without_board_subscription_stays_deterministic(self):
        self.require("calendar", "boards")
        from django.utils import timezone
        from evennia.utils.create import create_account, create_object

        from evennia_boards.models import Board, Post, PostCalendarLink
        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery
        from evennia_notices.services import set_preference

        self.account.characters.add(self.char2)
        author_account = create_account("Multi-character topic author", "", "topic-test-password")
        author = create_object(
            "evennia.DefaultCharacter", key="Multi-character topic author", nohome=True
        )
        author_account.characters.add(author)
        board = Board.objects.create(name="Unsubscribed multi-character Board")
        tag = EventTag.objects.create(name="Unsubscribed lower-character topic")
        first_event = CalendarEvent.create_event(author, "Lower-character item", timezone.now())
        first_event.tags.add(tag)
        change_follow(NoticeContext(self.account, self.char1), make_topic("tag", tag.name).key)
        set_preference(self.context, "topics", "summary")
        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, author, "Unsubscribed Topic post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PostCalendarLink.create_link(post, first_event.pk, linked_by=author)

        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        first_delivery = activity.current_delivery
        self.assertEqual(first_delivery.recipient.character_id, self.char1.pk)

        later_tag = EventTag.objects.create(name="Unsubscribed higher-character topic")
        second_event = CalendarEvent.create_event(author, "Higher-character item", timezone.now())
        second_event.tags.add(later_tag)
        change_follow(
            NoticeContext(self.account, self.char2), make_topic("tag", later_tag.name).key
        )
        with self.captureOnCommitCallbacks(execute=True):
            PostCalendarLink.create_link(post, second_event.pk, linked_by=author)

        activity.refresh_from_db()
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(activity.current_delivery.recipient.character_id, self.char1.pk)
        self.assertEqual(
            BoardPostDelivery.objects.filter(
                activity=activity,
                state=BoardPostDelivery.State.ACTIVE,
                recipient__character_id=self.char1.pk,
            ).count(),
            1,
        )

    def test_shared_topic_group_hints_only_the_eligible_exact_session_once(self):
        self.require("calendar")
        from unittest.mock import Mock

        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.models import NoticeEvent, RoutineGroupViewer
        from evennia_notices.services import set_preference

        self.account2.characters.add(self.char1)
        other_context = NoticeContext(self.account2, self.char1)
        topic_tag = EventTag.objects.create(name="Shared routine Topic")
        change_follow(self.context, make_topic("tag", topic_tag.name).key)
        set_preference(self.context, "topics", "summary")
        set_preference(other_context, "topics", "immediate")
        first_session = Mock(logged_in=True)
        first_session.get_account.return_value = self.account
        first_session.get_puppet.return_value = self.char1
        second_session = Mock(logged_in=True)
        second_session.get_account.return_value = self.account2
        second_session.get_puppet.return_value = self.char1

        with (
            patch(
                "evennia.server.sessionhandler.SESSIONS.get_sessions",
                return_value=[first_session, second_session],
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            first_event = CalendarEvent.create_event(
                self.char2, "First shared routine event", timezone.now()
            )
            first_event.tags.add(topic_tag)

        [first_notice] = project(other_context, source="topics")
        first_session.msg.assert_not_called()
        second_session.msg.assert_called_once_with(
            f"{first_notice.text}\nUse +notices to read or manage this alert."
        )
        first_notice_event = NoticeEvent.objects.get(pk=first_notice.events[0].pk)
        self.assertIsNotNone(first_notice_event.hint_attempted_at)
        self.assertTrue(
            RoutineGroupViewer.objects.filter(
                epoch__window__envelope__events=first_notice_event,
                account=self.account,
            ).exists()
        )
        self.assertTrue(
            RoutineGroupViewer.objects.filter(
                epoch__window__envelope__events=first_notice_event,
                account=self.account2,
            ).exists()
        )

        with (
            patch(
                "evennia.server.sessionhandler.SESSIONS.get_sessions",
                return_value=[first_session, second_session],
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            second_event = CalendarEvent.create_event(
                self.char2, "Second shared routine event", timezone.now()
            )
            second_event.tags.add(topic_tag)
        second_session.msg.assert_called_once()

    def test_failed_fresh_topic_cohort_marks_only_its_fresh_outbox(self):
        from evennia_notices.models import Recipient
        from evennia_notices.topics import _dispatch_fresh_board_subject

        subject = "evennia_boards.post:731:2026-12-19T00:00:00+00:00"
        recipient, _ = Recipient.objects.get_or_create(character=self.char1)
        deferred = TopicOutbox.objects.create(recipient=recipient, subject=subject)
        fresh = TopicOutbox.objects.create(recipient=recipient, subject=subject)
        with patch(
            "evennia_notices.topics._dispatch_board_subject",
            side_effect=RuntimeError("recipient set expanded"),
        ):
            _dispatch_fresh_board_subject(subject, "default", {fresh.pk})

        deferred.refresh_from_db()
        fresh.refresh_from_db()
        self.assertIsNone(deferred.last_attempt)
        self.assertIsNotNone(fresh.last_attempt)
        self.assertIsNone(fresh.settled_at)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_read_before_whole_plot_link_does_not_create_topic_receipt_or_hint(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, PostReadReceipt, Subscription
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import set_preference
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotNoticeReceipt, PlotTag, PlotThread
        from evennia_plots.notices import _drain_committed

        board = Board.objects.create(name="Read before linked Plot")
        Subscription.objects.create(account=self.account, board=board)
        tag = PlotTag.objects.create(name="Read before link", is_major=True)
        plot = PlotThread.create_thread("Read before link Plot", self.char2)
        plot.activate()
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "off")
        set_preference(self.context, "topics", "immediate")
        set_preference(self.context, "plots", "off")

        with patch("evennia_boards.notices.post_committed"):
            post = Post.create_post(board, self.char2, "Already read post", "")
        PostReadReceipt.objects.create(
            account=self.account,
            post=post,
            reason=PostReadReceipt.Reason.OPENED,
        )

        with patch("evennia_notices.services._immediate") as send_hint:
            with self.captureOnCommitCallbacks(execute=True):
                PlotBoardLink.create_link(plot, post, linked_by=self.char2)
            drain(self.char1)

        self.assertFalse(
            DeliveryReceipt.objects.filter(
                recipient__character=self.char1, source="topics"
            ).exists()
        )
        self.assertFalse(project(self.context, source="topics"))
        send_hint.assert_not_called()

        already_read = post
        set_preference(self.context, "topics", "off")
        with patch("evennia_boards.notices.post_committed"):
            both_off = Post.create_post(board, self.char2, "Neither source enabled", "")
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, both_off, linked_by=self.char2)
        drain(self.char1)
        native_ids = set()
        for consumed in (already_read, both_off):
            subject = f"evennia_boards.post:{consumed.pk}:{consumed.created_at.isoformat()}"
            outbox = TopicOutbox.objects.get(subject=subject, recipient__character=self.char1)
            self.assertIsNotNone(outbox.settled_at)
            occurrence = TopicOccurrenceReceipt.objects.get(
                occurrence=outbox.occurrence, recipient__character=self.char1
            )
            self.assertEqual(occurrence.grants, {})
            self.assertIsNone(occurrence.topics_id)
            self.assertIsNone(occurrence.plots_id)
            native = PlotNoticeReceipt.objects.get(
                character=self.char1, event_key=outbox.occurrence
            )
            self.assertEqual(native.state, native.State.SUPPRESSED)
            native_ids.add(native.pk)

        with (
            override_settings(NOTICES_ENABLED=False),
            patch("evennia_plots.notices._safe_route") as standalone,
        ):
            _drain_committed(self.char1, 100, self.context)
        self.assertFalse(
            native_ids.intersection(call.args[0].pk for call in standalone.call_args_list)
        )
        self.assertEqual(
            set(
                PlotNoticeReceipt.objects.filter(pk__in=native_ids).values_list("state", flat=True)
            ),
            {PlotNoticeReceipt.State.SUPPRESSED},
        )

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_own_board_post_does_not_create_topic_receipt_after_plot_link(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import set_preference
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Own linked Plot post")
        Subscription.objects.create(account=self.account, board=board)
        tag = PlotTag.objects.create(name="Own linked post", is_major=True)
        plot = PlotThread.create_thread("Own linked Plot", self.char1)
        plot.activate()
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "topics", "immediate")
        set_preference(self.context, "plots", "off")

        with patch("evennia_boards.notices.post_committed"):
            post = Post.create_post(board, self.char1, "My own post", "")
        with patch("evennia_notices.services._immediate") as send_hint:
            with self.captureOnCommitCallbacks(execute=True):
                PlotBoardLink.create_link(plot, post, linked_by=self.char1)
            drain(self.char1)

        self.assertFalse(
            DeliveryReceipt.objects.filter(
                recipient__character=self.char1, source="topics"
            ).exists()
        )
        self.assertFalse(project(self.context, source="topics"))
        send_hint.assert_not_called()

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_attempted_board_hint_is_terminal_when_plot_links_later(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, DeliveryReceipt
        from evennia_notices.services import set_preference
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Attempted Board before Plot")
        Subscription.objects.create(account=self.account, board=board)
        tag = PlotTag.objects.create(name="Attempted Board hint", is_major=True)
        plot = PlotThread.create_thread("Late link after Board hint", self.char2)
        plot.activate()
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "immediate")
        set_preference(self.context, "topics", "immediate")
        set_preference(self.context, "plots", "off")

        with patch("evennia_notices.services._immediate") as send_hint:
            with self.captureOnCommitCallbacks(execute=True):
                post = Post.create_post(board, self.char2, "Already attempted", "")
            activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
            delivery = BoardPostDelivery.objects.get(activity=activity, source="boards")
            self.assertIsNotNone(activity.hint_attempted_at)
            topic_receipts_before = DeliveryReceipt.objects.filter(
                recipient__character=self.char1,
                source="topics",
            ).count()

            with self.captureOnCommitCallbacks(execute=True):
                PlotBoardLink.create_link(plot, post, linked_by=self.char2)
            drain(self.char1)

        activity.refresh_from_db()
        delivery.refresh_from_db()
        self.assertEqual(activity.current_source, "boards")
        self.assertEqual(delivery.state, BoardPostDelivery.State.ACTIVE)
        self.assertIsNotNone(activity.hint_attempted_at)
        self.assertEqual(
            DeliveryReceipt.objects.filter(
                recipient__character=self.char1,
                source="topics",
            ).count(),
            topic_receipts_before,
        )
        self.assertFalse(project(self.context, source="topics"))
        self.assertEqual(send_hint.call_count, 1)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_topics_winner_transfers_an_unattempted_board_summary_for_linked_post(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery
        from evennia_notices.services import set_preference
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Topic-winning Board")
        Subscription.objects.create(account=self.account, board=board)
        plot = PlotThread.create_thread("Topics beat Plot summary", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Topic-winning overlap", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "topics", "immediate")
        set_preference(self.context, "plots", "summary")

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Linked post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)

        visible = project(self.context)
        self.assertEqual({item.notice.source for item in visible}, {"topics"})
        self.assertNotIn(
            "boards",
            {item.notice.source for item in project(self.context, status="all")},
        )
        self.assertTrue(
            any(
                event.payload.get("scope") == "board-post-v1" and event.payload.get("claim") is None
                for item in visible
                for event in item.events
            )
        )
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        board_delivery = BoardPostDelivery.objects.get(activity=activity, source="boards")
        board_event = board_delivery.receipt.stored_event
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(activity.state, BoardPostActivity.State.ACTIVE)
        self.assertEqual(board_delivery.state, BoardPostDelivery.State.TRANSFERRED)
        from evennia_boards.presentation import commit_rendered_state

        commit_rendered_state(self.account, opened_ids={post.pk})
        board_delivery.refresh_from_db()
        board_event.refresh_from_db()
        self.assertEqual(board_delivery.state, BoardPostDelivery.State.TRANSFERRED)
        self.assertIsNotNone(board_delivery.read_at)
        self.assertIsNotNone(board_delivery.resolved_at)
        self.assertEqual(board_event.inactive_reason, "transferred")
        self.assertIsNone(board_event.read_at)
        self.assertFalse(project(self.context))
        self.assertFalse(project(self.context, source="boards", status="history"))
        history_items = project(self.context, status="history")
        [history] = history_items
        self.assertEqual(history.notice.source, "topics")
        self.assertFalse(history.unread)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_late_topic_uses_current_boards_preference_for_quiet_winner(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_boards.notices import prepare_account
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, DeliveryReceipt
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        for old_mode, current_mode, winner in (
            ("summary", "immediate", "boards"),
            ("immediate", "summary", "topics"),
        ):
            with self.subTest(old_mode=old_mode, current_mode=current_mode):
                board = Board.objects.create(name=f"Current preference {old_mode}")
                Subscription.objects.create(account=self.account, board=board)
                plot = PlotThread.create_thread(f"Current preference plot {old_mode}", self.char2)
                plot.activate()
                tag = PlotTag.objects.create(
                    name=f"Current preference tag {old_mode}", is_major=True
                )
                plot.tags.add(tag)
                follow_plot(plot, self.char1)
                change_follow(self.context, make_topic("tag", tag.name).key)
                set_preference(self.context, "plots", "off")
                set_preference(self.context, "topics", "immediate")
                set_preference(self.context, "boards", old_mode)
                # Both modes can produce a quiet retained backlog receipt.
                with patch("evennia_boards.notices.post_committed"):
                    post = Post.create_post(board, self.char2, "Quiet Board post", "")
                prepare_account(self.account.pk)
                activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
                board_delivery = activity.current_delivery
                self.assertEqual(activity.current_source, "boards")
                self.assertIsNone(activity.hint_attempted_at)
                receipt_id = board_delivery.receipt_id
                set_preference(self.context, "boards", current_mode)
                with self.captureOnCommitCallbacks(execute=True):
                    PlotBoardLink.create_link(plot, post, linked_by=self.char2)
                activity.refresh_from_db()
                board_delivery.refresh_from_db()
                self.assertEqual(activity.current_source, winner)
                self.assertEqual(board_delivery.receipt_id, receipt_id)
                self.assertIsNone(board_delivery.hint_attempted_at)
                if winner == "boards":
                    self.assertEqual(board_delivery.state, BoardPostDelivery.State.ACTIVE)
                    self.assertFalse(activity.deliveries.filter(source="topics").exists())
                    self.assertIsNone(activity.hint_attempted_at)
                else:
                    self.assertEqual(board_delivery.state, BoardPostDelivery.State.TRANSFERRED)
                    self.assertTrue(
                        activity.deliveries.filter(source="topics", state="active").exists()
                    )
                self.assertEqual(DeliveryReceipt.objects.filter(pk=receipt_id).count(), 1)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_topic_can_take_over_an_unattempted_board_winner(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, NoticeEvent
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Board to topic transfer")
        Subscription.objects.create(account=self.account, board=board)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "plots", "off")
        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Board first", "")

        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        delivery = BoardPostDelivery.objects.get(activity=activity, source="boards")
        receipt_id = delivery.receipt_id
        event_id = delivery.receipt.stored_event_id
        self.assertIsNone(activity.hint_attempted_at)

        plot = PlotThread.create_thread("Late topic route", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Late linked topic", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "topics", "summary")
        set_preference(self.context, "boards", "off")
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)

        activity.refresh_from_db()
        delivery.refresh_from_db()
        self.assertEqual(activity.current_source, "topics")
        self.assertIsNone(activity.hint_attempted_at)
        self.assertEqual(delivery.state, BoardPostDelivery.State.TRANSFERRED)
        self.assertEqual(delivery.receipt_id, receipt_id)
        event = NoticeEvent.objects.get(pk=event_id)
        self.assertEqual(event.inactive_reason, "transferred")
        self.assertEqual({item.notice.source for item in project(self.context)}, {"topics"})

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_fresh_board_activity_gets_a_new_slot_after_previous_slot_was_read(self):
        self.require("boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_boards.presentation import commit_rendered_state
        from evennia_notices.models import Notice, NoticeEvent
        from evennia_notices.services import mutate

        board = Board.objects.create(name="Settled board slot")
        Subscription.objects.create(account=self.account, board=board)
        with self.captureOnCommitCallbacks(execute=True):
            first = Post.create_post(board, self.char2, "First slot post", "")
        [old_notice] = Notice.objects.filter(source="boards", recipient__account=self.account)
        old_ref = old_notice.public_ref
        [old_event] = old_notice.events.all()
        commit_rendered_state(self.account, opened_ids={first.pk})
        old_event.refresh_from_db()
        self.assertIsNotNone(old_event.read_at)

        with self.captureOnCommitCallbacks(execute=True):
            second = Post.create_post(board, self.char2, "Second slot post", "")
        [new_item] = project(self.context)
        [new_event] = new_item.events
        self.assertEqual(
            new_event.event_id, f"boards-{Subscription.objects.get(board=board).pk}-{second.pk}"
        )
        self.assertNotEqual(new_item.notice.public_ref, old_ref)
        self.assertNotEqual(new_item.notice.pk, old_notice.pk)

        mutate(self.context, old_ref, "read")
        new_event = NoticeEvent.objects.get(pk=new_event.pk)
        self.assertIsNone(new_event.read_at)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_settled_transferred_board_duplicate_does_not_hold_a_new_slot(self):
        self.require("boards")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostActivity, BoardPostDelivery, Notice, NoticeEvent
        from evennia_notices.services import mutate

        board = Board.objects.create(name="Transferred stale Board slot")
        subscription = Subscription.objects.create(account=self.account, board=board)
        with self.captureOnCommitCallbacks(execute=True):
            old_post = Post.create_post(board, self.char2, "Old transferred post", "")
        activity = BoardPostActivity.objects.get(account=self.account, post_id=old_post.pk)
        delivery = BoardPostDelivery.objects.get(activity=activity, source="boards")
        old_notice = Notice.objects.get(pk=delivery.receipt.stored_event.notice_id)
        old_ref = old_notice.public_ref
        old_event = delivery.receipt.stored_event

        # This is the legacy migration shape: the activity is terminal and its
        # grant is transferred, while the old mutable source payload survived.
        BoardPostDelivery.objects.filter(pk=delivery.pk).update(
            state=BoardPostDelivery.State.TRANSFERRED,
            hint_attempted_at=None,
            acknowledged_at=None,
            read_at=None,
            cleared_at=None,
            resolved_at=None,
        )
        BoardPostActivity.objects.filter(pk=activity.pk).update(
            state=BoardPostActivity.State.SETTLED,
            current_source="",
            current_delivery=None,
            hint_attempted_at=None,
            read_at=None,
            cleared_at=None,
            resolved_at=None,
        )
        NoticeEvent.objects.filter(pk=old_event.pk).update(
            read_at=None, cleared_at=None, inactive_at=None, inactive_reason=""
        )

        with self.captureOnCommitCallbacks(execute=True):
            new_post = Post.create_post(board, self.char2, "Fresh post after stale slot", "")
        [new_item] = project(self.context, source="boards")
        self.assertEqual(new_item.events[0].event_id, f"boards-{subscription.pk}-{new_post.pk}")
        self.assertNotEqual(new_item.notice.public_ref, old_ref)
        self.assertTrue(Notice.objects.get(pk=old_notice.pk).retired_at)

        with suppress(ValueError):
            mutate(self.context, old_ref, "read")
        new_event = NoticeEvent.objects.get(pk=new_item.events[0].pk)
        self.assertIsNone(new_event.read_at)

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_board_winner_reactivates_the_same_receipt_after_topic_transfer(self):
        self.require("plots", "boards")
        from datetime import timedelta

        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import (
            BoardPostActivity,
            BoardPostDelivery,
            DeliveryReceipt,
            NoticeEvent,
        )
        from evennia_notices.services import maintain
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Round-trip Board")
        Subscription.objects.create(account=self.account, board=board)
        first_plot = PlotThread.create_thread("First topic path", self.char2)
        first_plot.activate()
        first_tag = PlotTag.objects.create(name="First round-trip topic", is_major=True)
        first_plot.tags.add(first_tag)
        follow_plot(first_plot, self.char1)
        change_follow(self.context, make_topic("tag", first_tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "topics", "immediate")
        set_preference(self.context, "plots", "summary")
        from django.utils import timezone

        from evennia_notices.services import _recipient, _topic_group_envelope
        from evennia_notices.topics import _group_key

        _topic_group_envelope(
            _recipient("character", self.char1.pk),
            _group_key(make_topic("tag", first_tag.name).key),
            timezone.now(),
            {self.account.pk},
        )

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Round-trip post", "")

        board_delivery = BoardPostDelivery.objects.get(
            activity__account=self.account,
            activity__post_id=post.pk,
            source="boards",
        )
        receipt_id = board_delivery.receipt_id
        event_id = board_delivery.receipt.stored_event_id
        fingerprint = board_delivery.fingerprint
        self.assertEqual(board_delivery.state, BoardPostDelivery.State.ACTIVE)
        other_board = Board.objects.create(name="Independent compacted Board")
        Subscription.objects.create(account=self.account, board=other_board)
        with (
            override_settings(NOTICES_ROUTINE_LIMIT=1),
            self.captureOnCommitCallbacks(execute=True),
        ):
            unrelated = Post.create_post(other_board, self.char2, "Unrelated compacted post", "")
        self.assertTrue(NoticeEvent.objects.get(pk=event_id).notice.is_compacted)

        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(first_plot, post, linked_by=self.char2)

        self.assertEqual(
            {item.notice.source for item in project(self.context)}, {"boards", "topics"}
        )
        self.assertEqual(
            {
                event.payload["post"]
                for item in project(self.context, source="boards")
                for event in item.events
            },
            {unrelated.pk},
        )
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertIsNone(activity.hint_attempted_at)
        board_delivery.refresh_from_db()
        self.assertEqual(board_delivery.state, BoardPostDelivery.State.TRANSFERRED)
        self.assertEqual(board_delivery.receipt_id, receipt_id)
        self.assertEqual(
            NoticeEvent.objects.get(pk=event_id).inactive_reason,
            "transferred",
        )
        maintain(timezone.now() + timedelta(days=60))
        self.assertEqual(
            NoticeEvent.objects.get(pk=event_id).inactive_reason,
            "transferred",
        )

        with self.captureOnCommitCallbacks(execute=True):
            later = Post.create_post(board, self.char2, "Later same Board post", "")
        set_preference(self.context, "topics", "summary")
        second_plot = PlotThread.create_thread("Second topic path", self.char2)
        second_plot.activate()
        second_tag = PlotTag.objects.create(name="Second round-trip topic", is_major=True)
        second_plot.tags.add(second_tag)
        follow_plot(second_plot, self.char1)
        change_follow(self.context, make_topic("tag", second_tag.name).key)
        set_preference(self.context, "plots", "off")
        board_receipt_count = DeliveryReceipt.objects.filter(source="boards").count()
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(second_plot, post, linked_by=self.char2)

        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertEqual({item.notice.source for item in project(self.context)}, {"boards"})
        self.assertEqual(activity.current_source, "boards")
        board_delivery.refresh_from_db()
        self.assertEqual(board_delivery.state, BoardPostDelivery.State.ACTIVE)
        self.assertEqual(board_delivery.receipt_id, receipt_id)
        self.assertEqual(board_delivery.fingerprint, fingerprint)
        self.assertEqual(board_delivery.receipt.stored_event_id, event_id)
        event = NoticeEvent.objects.get(pk=event_id)
        self.assertIsNone(event.inactive_at)
        self.assertIsNone(event.hint_attempted_at)
        board_items = project(self.context, source="boards")
        same_board = [
            item
            for item in board_items
            if any(
                constituent.payload["post"] in {post.pk, later.pk} for constituent in item.events
            )
        ]
        self.assertEqual(len(same_board), 1)
        self.assertTrue(
            {post.pk, later.pk} <= {row.payload["post"] for row in same_board[0].events}
        )
        self.assertEqual(
            {row.payload["post"] for item in board_items for row in item.events},
            {post.pk, later.pk, unrelated.pk},
        )
        self.assertEqual(
            DeliveryReceipt.objects.filter(source="boards").count(), board_receipt_count
        )

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_clearing_board_topic_does_not_mutate_shared_native_plot(self):
        self.require("plots", "boards")
        from evennia.utils.create import create_account, create_object

        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.models import BoardPostDelivery, NoticeEvent, TopicOccurrenceReceipt
        from evennia_notices.services import mutate
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotNoticeReceipt, PlotTag, PlotThread

        self.account2.characters.add(self.char1)
        alternate = NoticeContext(self.account2, self.char1)
        author_account = create_account("Shared Board topic author", "", "topic-test-password")
        author = create_object(
            "evennia.DefaultCharacter", key="Shared Board topic author", nohome=True
        )
        author_account.characters.add(author)

        board = Board.objects.create(name="Shared occurrence Board")
        Subscription.objects.create(account=self.account2, board=board)
        plot = PlotThread.create_thread("Shared native and Board topic", author)
        plot.activate()
        tag = PlotTag.objects.create(name="Shared Board topic tag", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "plots", "immediate")
        set_preference(self.context, "topics", "summary")
        set_preference(alternate, "plots", "off")
        set_preference(alternate, "topics", "immediate")
        set_preference(alternate, "boards", "summary")

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, author, "Shared occurrence post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, post, linked_by=author)
        drain(self.char1)

        self.assertEqual([item.notice.source for item in project(self.context)], ["plots"])
        [topic] = project(alternate, source="topics")
        occurrence = TopicOccurrenceReceipt.objects.get(recipient__character=self.char1)
        self.assertEqual(occurrence.grants[str(self.account.pk)], "plots")
        self.assertEqual(occurrence.grants[str(self.account2.pk)], "topics")
        native_plot = PlotNoticeReceipt.objects.get(
            character=self.char1,
            event_key=occurrence.occurrence,
        )
        self.assertEqual(native_plot.state, PlotNoticeReceipt.State.MANAGED_INBOX)
        topic_delivery = BoardPostDelivery.objects.get(
            account=self.account2,
            activity__post_id=post.pk,
            source="topics",
            state=BoardPostDelivery.State.ACTIVE,
        )
        self.assertEqual(topic_delivery.occurrence_id, occurrence.pk)

        native_event = NoticeEvent.objects.get(pk=occurrence.plots.stored_event_id)
        mutate(alternate, topic.notice.public_ref, "clear")

        self.assertEqual([item.notice.source for item in project(self.context)], ["plots"])
        native_event.refresh_from_db()
        self.assertIsNone(native_event.read_at)
        self.assertIsNone(native_event.cleared_at)
        self.assertFalse(project(alternate, status="unread"))

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        BOARDS_CALENDAR_APP_LABEL="evennia_calendar",
        NOTICES_ENABLED=True,
    )
    def test_calendar_linked_post_transfers_board_summary_to_scoped_topic(self):
        self.require("calendar", "boards")
        from datetime import timedelta
        from uuid import uuid4

        from django.utils import timezone

        from evennia_boards.models import Board, Post, PostCalendarLink, Subscription
        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.board_activity import _topic_receipt_grants
        from evennia_notices.models import (
            BoardPostActivity,
            BoardPostCandidate,
            BoardPostDelivery,
            Recipient,
            TopicEvidence,
        )
        from evennia_notices.services import set_preference
        from evennia_notices.topics import prune_evidence

        board = Board.objects.create(name="Calendar-linked Board")
        Subscription.objects.create(account=self.account, board=board)
        tag = EventTag.objects.create(name="Calendar overlap")
        calendar_event = CalendarEvent.create_event(self.char2, "Calendar item", timezone.now())
        calendar_event.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "topics", "immediate")

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Calendar-linked post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PostCalendarLink.create_link(post, calendar_event.pk, linked_by=self.char2)

        visible = project(self.context)
        self.assertEqual({item.notice.source for item in visible}, {"topics"})
        activity = BoardPostActivity.objects.get(account=self.account, post_id=post.pk)
        self.assertEqual(activity.current_source, "topics")
        delivery = BoardPostDelivery.objects.get(activity=activity, state="active")
        self.assertEqual(delivery.source, "topics")
        self.assertTrue(delivery.evidence.exists())
        self.assertEqual(
            [
                row["account_id"]
                for row in _topic_receipt_grants(delivery.receipt_id, using="default")
            ],
            [self.account.pk],
        )

        outbox = TopicOutbox.objects.get()
        evidence = delivery.evidence.get()
        candidate = BoardPostCandidate.objects.get(activity=activity, evidence=evidence)
        cutoff = timezone.now() - timedelta(days=60)
        TopicOutbox.objects.filter(pk=outbox.pk).update(settled_at=cutoff - timedelta(seconds=1))
        delivery.evidence.remove(evidence)
        BoardPostCandidate.objects.filter(pk=candidate.pk).update(settled_at=None)
        prune_evidence(cutoff)
        self.assertTrue(TopicEvidence.objects.filter(pk=evidence.pk).exists())
        self.assertTrue(TopicOutbox.objects.filter(pk=outbox.pk).exists())

        BoardPostCandidate.objects.filter(pk=candidate.pk).update(
            settled_at=timezone.now(), settled_reason="topics"
        )
        delivery.evidence.add(evidence)
        BoardPostDelivery.objects.filter(pk=delivery.pk).update(state="transferred")
        prune_evidence(cutoff)
        self.assertTrue(TopicEvidence.objects.filter(pk=evidence.pk).exists())
        self.assertTrue(TopicOutbox.objects.filter(pk=outbox.pk).exists())

        recipient = Recipient.objects.get(character=self.char1)
        unused = TopicOutbox.objects.create(
            recipient=recipient,
            subject="unused:path",
            settled_at=cutoff - timedelta(seconds=1),
        )
        unused_path = TopicEvidence.objects.create(
            outbox=unused,
            enrollment_id=999,
            generation=uuid4(),
            witness={},
        )
        prune_evidence(cutoff)
        self.assertFalse(TopicOutbox.objects.filter(pk=unused.pk).exists())
        self.assertFalse(TopicEvidence.objects.filter(pk=unused_path.pk).exists())

    @override_settings(
        LINKS_NOTICE_SOURCES={
            **REGISTRY,
            "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
        },
        NOTICES_ENABLED=True,
    )
    def test_ignored_board_author_does_not_win_board_or_topic_alert(self):
        self.require("plots", "boards", "social")
        from evennia_boards.models import Board, Post, Subscription
        from evennia_notices.services import set_preference
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread
        from evennia_social import ignore

        self.account.is_superuser = False
        self.account.permissions.clear()
        self.account2.is_superuser = False
        self.account2.permissions.clear()
        board = Board.objects.create(name="Ignored linked Board")
        Subscription.objects.create(account=self.account, board=board)
        plot = PlotThread.create_thread("Ignored post topic", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Ignored post overlap", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)
        set_preference(self.context, "boards", "summary")
        set_preference(self.context, "topics", "immediate")
        ignore.set_entry(self.char1, self.char2, ignore.HIDDEN)

        with self.captureOnCommitCallbacks(execute=True):
            post = Post.create_post(board, self.char2, "Ignored linked post", "")
        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(plot, post, linked_by=self.char2)

        self.assertFalse(project(self.context, source="boards"))
        self.assertFalse(project(self.context, source="topics"))


@override_settings(
    LINKS_NOTICE_SOURCES={
        **REGISTRY,
        "boards": "evennia_boards.integrations.notices.BoardNoticeSource",
    },
    NOTICES_ENABLED=True,
)
class ArchivedBoardTopicTests(EvenniaTest):
    """Topic alerts still to be sent when a linked post's board is archived."""

    def setUp(self):
        super().setUp()
        for label in ("plots", "boards"):
            if not apps.is_installed(f"evennia_{label}"):
                self.skipTest(f"Requires {label}")
        from evennia.utils.create import create_account, create_object

        from evennia_boards.models import Board, Post
        from evennia_plots.models import PlotTag, PlotThread

        self.contexts = []
        for number in range(3):
            account = create_account(f"Topic reader {number}", None, "synthetic-archive-topic")
            character = create_object(
                "evennia.DefaultCharacter", key=f"Topic reader {number}", nohome=True
            )
            account.characters.add(character)
            self.contexts.append(NoticeContext(account, character))
        self.board = Board.objects.create(name="Linked board")
        self.plot = PlotThread.create_thread("Linked plot", self.char2)
        self.plot.activate()
        tag = PlotTag.objects.create(name="Linked topic", is_major=True)
        self.plot.tags.add(tag)
        for context in self.contexts:
            change_follow(context, make_topic("tag", tag.name).key)
        self.post = Post.create_post(self.board, self.char2, "Linked post", "Body")

    def link(self, post=None):
        """Link a post to the plot. Its alerts wait, as no commit callback runs."""
        from evennia_plots.models import PlotBoardLink

        PlotBoardLink.create_link(self.plot, post or self.post, linked_by=self.char2)

    def waiting(self):
        return TopicOutbox.objects.filter(settled_at__isnull=True).count()

    def alerts(self):
        return [
            [(item.notice.source, item.text) for item in project(context)]
            for context in self.contexts
        ]

    def test_waiting_alerts_are_sent_once_after_a_restore(self):
        self.link()
        self.assertEqual(self.waiting(), 3)
        self.board.archive()
        for _ in range(2):
            drain()
            self.assertEqual(self.waiting(), 3)
            self.assertEqual(self.alerts(), [[], [], []])
        self.board.unarchive()
        for _ in range(2):
            drain()
            self.assertEqual(self.waiting(), 0)
            sent = self.alerts()
            self.assertEqual([len(items) for items in sent], [1, 1, 1])
            self.assertEqual({items[0][0] for items in sent}, {"topics"})

    def test_waiting_alerts_lock_no_account_while_the_board_is_archived(self):
        from evennia_notices import topics

        self.link()
        self.board.archive()
        with patch.object(topics, "_lock_account", wraps=topics._lock_account) as lock:
            drain()
            lock.assert_not_called()
            self.board.unarchive()
            drain()
            lock.assert_called()

    def test_a_plot_follower_with_topics_off_also_waits(self):
        from evennia_notices.models import DeliveryReceipt
        from evennia_plots.follows import change_follow as follow_plot

        context = self.contexts[0]
        follow_plot(self.plot, context.character)
        set_preference(context, "topics", "off")
        receipts = DeliveryReceipt.objects.filter(recipient__character=context.character)
        before = receipts.count()
        self.link()
        self.board.archive()
        drain()
        self.assertEqual((self.waiting(), receipts.count()), (3, before))
        self.board.unarchive()
        drain()
        self.assertEqual((self.waiting(), receipts.count()), (0, before + 1))

    def test_an_archive_during_a_dispatch_keeps_the_alerts(self):
        from evennia_notices import topics

        self.link()
        visible_path = topics._visible_path

        def archive_first(*args, **kwargs):
            # The retry rolls this archive back, so each dispatch makes its own.
            path = visible_path(*args, **kwargs)
            self.board.refresh_from_db()
            if not self.board.is_archived:
                self.board.archive()
            return path

        with patch.object(topics, "_visible_path", side_effect=archive_first):
            drain()
        self.assertEqual(self.waiting(), 3)
        self.assertFalse(TopicItemReceipt.objects.exists())
        drain()
        self.assertEqual([len(items) for items in self.alerts()], [1, 1, 1])

    def test_an_archive_between_two_deliveries_undoes_both(self):
        from evennia_notices import topics

        self.link()
        deliver = topics._create_scoped_topic_delivery
        calls = []

        def archive_on_the_second(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                self.board.archive()
            return deliver(*args, **kwargs)

        with patch.object(
            topics, "_create_scoped_topic_delivery", side_effect=archive_on_the_second
        ):
            topics._dispatch(TopicOutbox.objects.first().pk, "default")
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(self.waiting(), 3)
        self.assertFalse(TopicItemReceipt.objects.exists())
        # The retry rolled the archive back too. Archive for good, then restore.
        self.board.refresh_from_db()
        self.board.archive()
        drain()
        self.assertEqual(self.waiting(), 3)
        self.board.unarchive()
        drain()
        self.assertEqual([len(items) for items in self.alerts()], [1, 1, 1])

    def test_an_archive_just_before_a_fresh_dispatch_waits_without_an_error(self):
        with self.captureOnCommitCallbacks() as callbacks:
            self.link()
        self.board.archive()
        with self.assertNoLogs("evennia", level="ERROR"):
            for callback in callbacks:
                callback()
        self.assertEqual(self.waiting(), 3)
        self.assertFalse(TopicOutbox.objects.filter(last_attempt__isnull=True).exists())
        self.board.unarchive()
        drain()
        self.assertEqual([len(items) for items in self.alerts()], [1, 1, 1])
