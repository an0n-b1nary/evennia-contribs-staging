# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Real installed producers, occurrence arbitration, and live visibility."""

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
        self.assertEqual(activity.state, BoardPostActivity.State.RESOLVED)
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
    def test_read_before_whole_plot_link_does_not_create_topic_receipt_or_hint(self):
        self.require("plots", "boards")
        from evennia_boards.models import Board, Post, PostReadReceipt, Subscription
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import set_preference
        from evennia_plots.models import PlotBoardLink, PlotTag, PlotThread

        board = Board.objects.create(name="Read before linked Plot")
        Subscription.objects.create(account=self.account, board=board)
        tag = PlotTag.objects.create(name="Read before link", is_major=True)
        plot = PlotThread.create_thread("Read before link Plot", self.char2)
        plot.activate()
        plot.tags.add(tag)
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
        from evennia_notices.models import BoardPostActivity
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
        self.assertEqual(activity.current_source, "topics")
        self.assertEqual(activity.state, BoardPostActivity.State.ACTIVE)
        from evennia_boards.presentation import commit_rendered_state

        commit_rendered_state(self.account, opened_ids={post.pk})
        self.assertFalse(project(self.context))
        [history] = project(self.context, status="history")
        self.assertEqual(history.notice.source, "topics")
        self.assertFalse(history.unread)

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

        with self.captureOnCommitCallbacks(execute=True):
            PlotBoardLink.create_link(first_plot, post, linked_by=self.char2)

        self.assertEqual({item.notice.source for item in project(self.context)}, {"topics"})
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
