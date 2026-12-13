# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Targeted checks for exact writer, deployment and replay boundaries."""

from unittest.mock import Mock, patch

from django.db import connection
from django.test import override_settings
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTest

from evennia_links.notices import NoticeContext
from evennia_links.topics import make_topic
from evennia_notices.models import TopicItemReceipt, TopicOutbox
from evennia_notices.services import project
from evennia_notices.topics import change_follow, drain

from .test_topic_routing import REGISTRY


@override_settings(LINKS_NOTICE_SOURCES=REGISTRY)
class TopicRepairTests(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.context = NoticeContext(self.account, self.char1)

    def require(self, *labels):
        from django.apps import apps

        if not all(apps.is_installed(f"evennia_{label}") for label in labels):
            self.skipTest(f"Requires {labels}")

    def test_topic_replay_cannot_use_a_recreated_bridge_pk(self):
        self.require("calendar", "scenes")
        from evennia_calendar.models import CalendarEvent, EventTag, SceneCalendarLink
        from evennia_scenes.models import Scene

        event = CalendarEvent.create_event(self.char2, "Parent event", timezone.now())
        tag = EventTag.objects.create(name="Recreated")
        event.tags.add(tag)
        key = make_topic("tag", tag.name).key
        change_follow(self.context, key)
        scene = Scene.objects.create(title="Original link", creator=self.char2)
        bridge, _ = SceneCalendarLink.create_link(event, scene.pk, linked_by=self.char2)
        number = bridge.pk
        bridge.delete()
        change_follow(self.context, key, stop=True)
        SceneCalendarLink.objects.create(
            pk=number, event=event, scene_id=scene.pk, created_by=self.char2
        )
        # Restore the exact old enrollment only to isolate the replaced bridge.
        # The active follow's own race behavior is covered independently.
        from evennia_notices.models import TopicFollow

        path = TopicOutbox.objects.get().paths.get()
        TopicFollow.objects.create(
            pk=path.enrollment_id,
            generation=path.generation,
            character=self.char1,
            namespace=key.namespace,
            name=key.name,
        )
        drain(self.char1)
        self.assertFalse(project(self.context))
        self.assertFalse(TopicItemReceipt.objects.exists())

    def test_normal_privacy_command_records_ignored_non_author(self):
        self.require("plots", "social")
        from evennia.utils.create import create_account, create_object

        from evennia_plots.commands import CmdPlot
        from evennia_plots.models import PlotOwner, PlotTag, PlotThread
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        creator_account = create_account("Independent author", "", "topic-test-author")
        creator = create_object("evennia.DefaultCharacter", key="Actual creator", nohome=True)
        creator_account.characters.add(creator)
        plot = PlotThread.create_thread("Private until a co-owner acts", creator, privacy="private")
        plot.activate()
        PlotOwner.objects.create(
            plot=plot,
            character=self.char2,
            character_name=self.char2.key,
            added_by=creator,
            added_by_name=creator.key,
        )
        tag = PlotTag.objects.create(name="Ignored co-owner", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        ignore.set_entry(self.account, self.char2)
        cmd = CmdPlot()
        cmd.caller = self.char2
        cmd._do_privacy(f"#{plot.plot_number}", "public")
        plot.refresh_from_db()
        self.assertEqual(plot.privacy, "public")
        drain(self.char1)
        self.assertFalse(project(self.context, source="topics"))
        independent = PlotThread.create_thread("Allowed independent path", creator)
        independent.tags.add(tag)
        drain(self.char1)
        self.assertIn("Allowed independent path", project(self.context, source="topics")[0].text)

    def test_recorded_schema_and_disabled_writes_are_distinguished(self):
        self.require("lore")
        from evennia_lore.models import LoreTag
        from evennia_notices.topics import storage_ready

        affected = {("evennia_notices", "0003_topicingress_topicorigin_topicitemreceipt_and_more")}
        self.assertTrue(storage_ready("default"))
        with (
            patch.object(connection, "_topic_schema_checked", {}, create=True),
            patch(
                "django.db.migrations.recorder.MigrationRecorder.applied_migrations",
                return_value={},
            ),
        ):
            self.assertFalse(storage_ready("default"))
            LoreTag.objects.create(name="Native pre-migration write", is_major=True)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                change_follow(self.context, make_topic("tag", "Native pre-migration write").key)
        with (
            patch.object(connection, "_topic_schema_checked", {}, create=True),
            patch(
                "django.db.migrations.recorder.MigrationRecorder.applied_migrations",
                return_value=affected,
            ),
            patch.object(connection.introspection, "table_names", return_value=[]),
            self.assertRaisesRegex(RuntimeError, "applied but storage is missing"),
        ):
            storage_ready("default")
        key = make_topic("tag", "Native pre-migration write").key
        change_follow(self.context, key)
        with override_settings(NOTICES_TOPICS_ENABLED=False):
            self.assertTrue(change_follow(self.context, key, stop=True))
            with self.assertRaisesRegex(ValueError, "unavailable"):
                change_follow(self.context, key)

    def test_managed_proven_no_send_uncertainty_and_offline_restore(self):
        self.require("plots", "scenes")
        from evennia_notices.models import DeliveryReceipt, TopicOccurrenceReceipt
        from evennia_plots import notices
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_plots.test_notice_adapter import SESSION_LIST, connected
        from evennia_scenes.models import Scene

        plot = PlotThread.create_thread("Managed fallback", self.char2)
        plot.activate()
        tag = PlotTag.objects.create(name="Managed", is_major=True)
        plot.tags.add(tag)
        follow_plot(plot, self.char1)
        change_follow(self.context, make_topic("tag", tag.name).key)

        def stage(title):
            scene = Scene.objects.create(title=title, creator=self.char2)
            ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
            row = PlotNoticeReceipt.objects.filter(character=self.char1).latest("pk")
            self.assertEqual(row.state, row.State.MANAGED_PENDING)
            return row, scene

        no_send, subject = stage("Late reassignment")
        uncertain, _ = stage("Uncertain transport")
        offline, _ = stage("Quiet transfer")
        exact = connected(self.account, self.char1)
        with override_settings(NOTICES_ENABLED=False):
            with patch(SESSION_LIST, return_value=[exact]):
                claimed, sessions = notices._route(no_send.pk, self.char1, fresh=True)
                subject.creator = self.char1
                subject.save(update_fields=["creator"])
                attempted, delivered, _ = notices._send(claimed, sessions)
                self.assertFalse(attempted or delivered)
                notices._settle(claimed, attempted, delivered)
                no_send.refresh_from_db()
                self.assertEqual(no_send.state, no_send.State.MANAGED_PENDING)
                exact.msg.assert_not_called()
                exact.msg.side_effect = OSError("Transport did not acknowledge")
                notices._safe_route(uncertain, fresh=True)
                uncertain.refresh_from_db()
                self.assertEqual(uncertain.state, uncertain.State.MANAGED_UNCERTAIN)
            with patch(SESSION_LIST, return_value=[]):
                notices._safe_route(offline, fresh=True)
                offline.refresh_from_db()
                self.assertEqual(offline.state, offline.State.MANAGED_OFFLINE)
        exact.msg.reset_mock(side_effect=True)
        with patch(SESSION_LIST, return_value=[exact]):
            drain(self.char1)
            drain(self.char1)
        exact.msg.assert_not_called()
        self.assertFalse(
            DeliveryReceipt.objects.filter(
                recipient__character=self.char1,
                event_id=uncertain.event_key,
            ).exists()
        )
        self.assertTrue(
            TopicOccurrenceReceipt.objects.filter(occurrence=uncertain.event_key).exists()
        )
        self.assertIn("Quiet transfer", project(self.context, source="topics")[0].text)

    def test_late_ignore_before_live_hint_is_rechecked(self):
        self.require("lore", "social")
        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices import services
        from evennia_notices.models import DeliveryReceipt
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        tag = LoreTag.objects.create(name="Late ignore", is_major=True)
        item = LoreEntry.create_entry("Don't hint after Ignore", self.char2)
        change_follow(self.context, make_topic("tag", tag.name).key)
        services.set_preference(self.context, "topics", "immediate")
        session = Mock(logged_in=True)
        session.get_account.return_value = self.account
        session.get_puppet.return_value = self.char1
        original = services.project
        seen = []

        def before_write(context, **kwargs):
            if not seen:
                seen.append(True)
                result = original(context, **kwargs)
                self.assertTrue(result)
                ignore.set_entry(self.account, self.char2)
                return result
            return original(context, **kwargs)

        with (
            patch("evennia.server.sessionhandler.SESSIONS.get_sessions", return_value=[session]),
            patch.object(services, "project", side_effect=before_write),
            self.captureOnCommitCallbacks(execute=True),
        ):
            item.tags.add(tag)
        self.assertTrue(seen)
        session.msg.assert_not_called()
        self.assertTrue(DeliveryReceipt.objects.filter(source="topics").exists())
        self.assertFalse(project(self.context, source="topics"))

    def test_stopped_enrollment_preserves_a_distinct_attested_path(self):
        self.require("lore")
        from evennia_lore.models import LoreEntry, LoreTag

        first = LoreTag.objects.create(name="First enrollment", is_major=True)
        second = LoreTag.objects.create(name="Still-active enrollment", is_major=True)
        first_key = make_topic("tag", first.name).key
        second_key = make_topic("tag", second.name).key
        change_follow(self.context, first_key)
        change_follow(self.context, second_key)
        item = LoreEntry.create_entry("Two independent paths", self.char2)
        item.tags.add(first, second)
        row = TopicOutbox.objects.get()
        self.assertEqual(row.paths.count(), 2)
        change_follow(self.context, first_key, stop=True)
        change_follow(self.context, first_key)
        drain(self.char1)
        drain(self.char1)
        retained = TopicItemReceipt.objects.get()
        self.assertEqual(retained.paths.count(), 1)
        self.assertEqual(retained.paths.get().witness["topic"]["name"], second_key.name)
        self.assertIn("Two independent paths", project(self.context, source="topics")[0].text)

    def test_pending_tag_path_cannot_authenticate_a_recreated_membership(self):
        self.require("lore", "social")
        from evennia.utils.create import create_object

        from evennia_links.topics import topic_actor
        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        author = create_object("evennia.DefaultCharacter", key="Allowed tag author", nohome=True)
        tag = LoreTag.objects.create(name="Retag witness", is_major=True)
        filler_tag = LoreTag.objects.create(name="Through sequence filler", is_major=True)
        entry = LoreEntry.create_entry("Deferred retag", author)
        filler = LoreEntry.create_entry("Unrelated through row", author)
        change_follow(self.context, make_topic("tag", tag.name).key)

        with patch("evennia_notices.topics._dispatch"):
            with topic_actor(author):
                entry.tags.add(tag)
            filler.tags.add(filler_tag)
            original_path = TopicOutbox.objects.order_by("pk").first().paths.get()
            original_membership = original_path.witness["anchors"][0]
            ignore.set_entry(self.account, self.char2)
            entry.tags.remove(tag)
            with topic_actor(self.char2):
                entry.tags.add(tag)

        self.assertEqual(TopicOutbox.objects.filter(settled_at__isnull=True).count(), 2)
        paths = list(TopicOutbox.objects.order_by("pk").last().paths.all())
        self.assertNotEqual(original_membership, paths[0].witness["anchors"][0])

        drain(self.char1)
        self.assertFalse(project(self.context, source="topics"))
        self.assertFalse(TopicItemReceipt.objects.exists())
        self.assertFalse(TopicOutbox.objects.filter(settled_at__isnull=True).exists())

    def test_region_resolver_renders_the_entry_checked_as_published(self):
        self.require("lore", "regions")
        from evennia_lore.integrations.topics import LoreTopics
        from evennia_lore.models import LoreEntry, LoreRegionLink
        from evennia_regions.models import Region

        region = Region.create_region("Check-use coast", self.char2)
        entry = LoreEntry.create_entry(
            "Public at check time", self.char2, summary="Public summary at check time"
        )
        key = make_topic("region", region.name).key
        change_follow(self.context, key)
        LoreRegionLink.create_link(entry, region.pk, linked_by=self.char2)
        drain(self.char1)

        from evennia_notices.topics import _witness

        path = TopicOutbox.objects.get().paths.get()
        evidence = _witness(path.witness)
        original = LoreTopics._region_paths

        def unpublish_after_check(provider, using, links):
            for evidence, checked_entry in original(provider, using, links):
                LoreEntry.objects.using(using).filter(pk=checked_entry.pk).update(
                    status=LoreEntry.Status.SUBMITTED,
                    title="Private after check",
                    summary="Private summary after check",
                )
                yield evidence, checked_entry

        provider = LoreTopics(LoreEntry)
        with patch.object(LoreTopics, "_region_paths", unpublish_after_check):
            rendered = provider.resolve(
                LoreEntry,
                evidence,
                self.context,
                "default",
            )
        self.assertEqual(LoreEntry.objects.get(pk=entry.pk).status, LoreEntry.Status.SUBMITTED)
        self.assertIn("Public at check time", rendered.text)
        self.assertIn("Public summary at check time", rendered.text)
        self.assertNotIn("Private after check", rendered.text)
        self.assertNotIn("Private summary after check", rendered.text)

    def test_pending_deleted_managed_link_is_settled_and_next_item_routes(self):
        self.require("plots", "scenes")
        from evennia_notices.models import TopicOccurrenceReceipt
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene

        plot = PlotThread.create_thread("Managed link deletion", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Managed link topic", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)

        deleted_scene = Scene.objects.create(title="Deleted managed scene", creator=self.char2)
        deleted_link, _ = ScenePlotLink.create_link(deleted_scene, plot, linked_by=self.char2)
        deleted_row = PlotNoticeReceipt.objects.get(
            character=self.char1, activity__subject_id=deleted_link.pk
        )
        self.assertEqual(deleted_row.state, PlotNoticeReceipt.State.MANAGED_PENDING)
        deleted_link.delete()

        next_scene = Scene.objects.create(title="Next managed scene", creator=self.char2)
        next_link, _ = ScenePlotLink.create_link(next_scene, plot, linked_by=self.char2)
        next_row = PlotNoticeReceipt.objects.get(
            character=self.char1, activity__subject_id=next_link.pk
        )
        self.assertEqual(next_row.state, PlotNoticeReceipt.State.MANAGED_PENDING)

        drain(self.char1)

        deleted_row.refresh_from_db()
        next_row.refresh_from_db()
        self.assertEqual(deleted_row.state, PlotNoticeReceipt.State.SUPPRESSED)
        self.assertEqual(next_row.state, PlotNoticeReceipt.State.MANAGED_INBOX)
        self.assertEqual(
            TopicOccurrenceReceipt.objects.get(occurrence=deleted_row.event_key).grants, {}
        )
        self.assertEqual(
            TopicOccurrenceReceipt.objects.get(occurrence=next_row.event_key).grants,
            {str(self.account.pk): "plots"},
        )
        self.assertFalse(TopicOutbox.objects.filter(settled_at__isnull=True).exists())
        self.assertEqual(len(project(self.context, source="plots")), 1)

    def test_managed_ignore_snapshot_is_independent_of_plot_delivery_binding(self):
        self.require("plots", "scenes", "social")
        from evennia_notices.models import TopicOccurrenceReceipt
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        plot = PlotThread.create_thread("Snapshot with missing adapter", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Independent snapshot", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        scene = Scene.objects.create(title="Retained managed scene", creator=self.char2)
        ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        drain(self.char1)

        occurrence = TopicOccurrenceReceipt.objects.get()
        self.assertEqual(occurrence.grants, {str(self.account.pk): "plots"})
        plot_row = PlotNoticeReceipt.objects.get(character=self.char1, state="managed_inbox")
        self.assertNotIn(self.account.pk, plot_row.suppressed_accounts)

        disabled = {key: value for key, value in REGISTRY.items() if key != "plots"}
        with override_settings(LINKS_NOTICE_SOURCES=disabled):
            ignore.set_entry(self.account, self.char2)
            ignore.remove_entry(self.account, self.char2)

        plot_row.refresh_from_db()
        self.assertIn(self.account.pk, plot_row.suppressed_accounts)
        with override_settings(LINKS_NOTICE_SOURCES=REGISTRY):
            self.assertFalse(project(self.context, source="plots"))

    def test_missing_managed_ignore_receiver_uses_stored_plot_actors(self):
        self.require("plots", "scenes", "social")
        from evennia_notices.models import TopicOccurrenceReceipt, ViewerSuppression
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        plot = PlotThread.create_thread("Stored actor suppression", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Stored actor topic", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        scene = Scene.objects.create(title="Stored actor scene", creator=self.char2)
        ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        drain(self.char1)

        occurrence = TopicOccurrenceReceipt.objects.get()
        PlotNoticeReceipt.objects.get(character=self.char1, state="managed_inbox")
        receipt_id = occurrence.plots_id
        with patch("evennia_notices.topics.managed_ignore_snapshot.send", return_value=[]):
            ignore.set_entry(self.account, self.char2)
            ignore.remove_entry(self.account, self.char2)

        suppressions = ViewerSuppression.objects.filter(
            receipt_id=receipt_id, account=self.account, reason="hidden"
        )
        self.assertTrue(
            suppressions.exists(),
            f"stored actors={occurrence.plots.stored_event.actors}, suppressions={list(suppressions)}",
        )
        self.assertFalse(project(self.context, source="plots"))

    def test_deleted_managed_actor_does_not_block_ignore_snapshot(self):
        self.require("plots", "scenes", "social")
        from evennia_plots import notices
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        plot = PlotThread.create_thread("Deleted managed actor", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Deleted actor topic", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        scene = Scene.objects.create(title="Deleted actor scene", creator=self.char2)
        ScenePlotLink.create_link(scene, plot, linked_by=self.char2)

        with patch.object(notices.Witnesses, "actors", return_value=None):
            ignore.set_entry(self.account, self.char2)
            ignore.remove_entry(self.account, self.char2)

    def test_pending_native_ignore_survives_unfollow_while_plots_is_unavailable(self):
        self.require("plots", "scenes", "social")
        from evennia_notices.models import TopicOccurrenceReceipt
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene
        from evennia_social import ignore

        for account in (self.account, self.account2):
            account.is_superuser = False
            account.save(update_fields=["is_superuser"])
            account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        plot = PlotThread.create_thread("Pending native Ignore", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Pending native topic", is_major=True)
        plot.tags.add(tag)
        topic = make_topic("tag", tag.name).key
        change_follow(self.context, topic)
        scene = Scene.objects.create(title="Pending native scene", creator=self.char2)
        with self.captureOnCommitCallbacks(execute=False):
            link, _ = ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        row = PlotNoticeReceipt.objects.get(character=self.char1, activity__subject_id=link.pk)
        outbox = TopicOutbox.objects.get(occurrence=row.event_key)

        with patch("evennia_notices.topics.managed_ignore_snapshot.send", return_value=[]):
            ignore.set_entry(self.account, self.char2)
            ignore.remove_entry(self.account, self.char2)
        witness = outbox.paths.get().witness
        self.assertEqual(
            witness["ignored_actors"][str(self.account.pk)],
            [{"kind": "character", "id": self.char2.pk}],
        )
        change_follow(self.context, topic, stop=True)

        drain(self.char1)

        row.refresh_from_db()
        occurrence = TopicOccurrenceReceipt.objects.get(occurrence=row.event_key)
        self.assertEqual(row.state, PlotNoticeReceipt.State.SUPPRESSED)
        self.assertEqual(occurrence.grants, {})
        self.assertFalse(project(self.context, source="plots"))

    def test_topic_only_ignored_actor_does_not_suppress_native_plot_route(self):
        self.require("plots", "scenes", "social")
        from evennia.utils.create import create_account, create_object

        from evennia_notices.models import TopicOccurrenceReceipt
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene
        from evennia_social import ignore

        self.account.is_superuser = False
        self.account.save(update_fields=["is_superuser"])
        self.account.permissions.clear()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        other_account = create_account("Independent topic actor", "", "topic-test-author")
        other_actor = create_object(
            "evennia.DefaultCharacter", key="Topic-only actor character", nohome=True
        )
        other_account.characters.add(other_actor)
        plot = PlotThread.create_thread("Independent native Plot route", other_actor)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Independent native topic", is_major=True)
        plot.tags.add(tag)
        topic = make_topic("tag", tag.name).key
        change_follow(self.context, topic)
        scene = Scene.objects.create(title="Native actor scene", creator=self.char2)
        with self.captureOnCommitCallbacks(execute=False):
            link, _ = ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        row = PlotNoticeReceipt.objects.get(character=self.char1, activity__subject_id=link.pk)

        with patch("evennia_notices.topics.managed_ignore_snapshot.send", return_value=[]):
            ignore.set_entry(self.account, other_actor)
            ignore.remove_entry(self.account, other_actor)

        witness = TopicOutbox.objects.get(occurrence=row.event_key).paths.get().witness
        self.assertEqual(
            witness["ignored_actors"][str(self.account.pk)],
            [{"kind": "character", "id": other_actor.pk}],
        )
        drain(self.char1)

        occurrence = TopicOccurrenceReceipt.objects.get(occurrence=row.event_key)
        self.assertEqual(occurrence.grants, {str(self.account.pk): "plots"})
        self.assertTrue(project(self.context, source="plots"))

    def test_managed_pending_falls_back_on_the_real_puppet_drain(self):
        self.require("plots", "scenes")
        from evennia_plots import notices
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_plots.test_notice_adapter import SESSION_LIST, connected
        from evennia_scenes.models import Scene

        plot = PlotThread.create_thread("Puppet fallback after Inbox removal", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Puppet fallback topic", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        scene = Scene.objects.create(title="Puppet fallback scene", creator=self.char2)
        with patch("evennia_notices.topics._dispatch"):
            ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        row = PlotNoticeReceipt.objects.get(character=self.char1)
        self.assertEqual(row.state, PlotNoticeReceipt.State.MANAGED_PENDING)

        session = connected(self.account, self.char1)
        with (
            override_settings(NOTICES_ENABLED=False),
            patch(SESSION_LIST, return_value=[session]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            notices._puppet(self.char1, session=session)

        row.refresh_from_db()
        self.assertEqual(row.state, PlotNoticeReceipt.State.MANAGED_FALLBACK_DELIVERED)
        session.msg.assert_called_once()

    def test_deferred_managed_rows_move_behind_ready_rows_in_small_drain(self):
        self.require("plots", "scenes")
        from evennia_plots import notices
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_plots.test_notice_adapter import SESSION_LIST, connected
        from evennia_scenes.models import Scene

        plot = PlotThread.create_thread("Fair managed fallback", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Fair managed topic", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        deferred_scene = Scene.objects.create(title="Deferred scene", creator=self.char2)
        ready_scene = Scene.objects.create(title="Ready scene", creator=self.char2)
        with self.captureOnCommitCallbacks(execute=False):
            deferred_link, _ = ScenePlotLink.create_link(deferred_scene, plot, linked_by=self.char2)
            ready_link, _ = ScenePlotLink.create_link(ready_scene, plot, linked_by=self.char2)
        deferred = PlotNoticeReceipt.objects.get(
            character=self.char1, activity__subject_id=deferred_link.pk
        )
        ready = PlotNoticeReceipt.objects.get(
            character=self.char1, activity__subject_id=ready_link.pk
        )
        session = connected(self.account, self.char1)
        original_status = notices.Witnesses.status

        def defer_first(witnesses, row, *, account=None):
            if row.pk == deferred.pk:
                return "defer"
            return original_status(witnesses, row, account=account)

        with (
            override_settings(NOTICES_ENABLED=False),
            patch(SESSION_LIST, return_value=[session]),
            patch.object(notices.Witnesses, "status", autospec=True, side_effect=defer_first),
        ):
            notices._drain_committed(self.char1, 1, None)
            deferred.refresh_from_db()
            ready.refresh_from_db()
            self.assertEqual(deferred.state, PlotNoticeReceipt.State.MANAGED_PENDING)
            self.assertIsNotNone(deferred.last_attempt)
            self.assertIsNone(ready.last_attempt)
            session.msg.assert_not_called()

            notices._drain_committed(self.char1, 1, None)

        deferred.refresh_from_db()
        ready.refresh_from_db()
        self.assertEqual(deferred.state, PlotNoticeReceipt.State.MANAGED_PENDING)
        self.assertEqual(ready.state, PlotNoticeReceipt.State.MANAGED_FALLBACK_DELIVERED)
        session.msg.assert_called_once()

    def test_sqlite_topic_ingress_retries_before_domain_effects(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite ingress retry behavior")
        from django.db import OperationalError
        from django.db.models.query import QuerySet

        from evennia_notices.models import TopicIngress
        from evennia_notices.topics import _ingress_transaction

        original_update = QuerySet.update
        attempts = []
        writes = []

        def locked_once(query, **kwargs):
            if query.model is TopicIngress and set(kwargs) == {"revision"}:
                attempts.append(None)
                if len(attempts) == 1:
                    raise OperationalError("database is locked")
            return original_update(query, **kwargs)

        with patch.object(QuerySet, "update", locked_once), _ingress_transaction("default"):
            writes.append("once")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(writes, ["once"])

        attempts.clear()
        writes.clear()

        def counted_update(query, **kwargs):
            if query.model is TopicIngress and set(kwargs) == {"revision"}:
                attempts.append(None)
            return original_update(query, **kwargs)

        def locked_after_ingress():
            with _ingress_transaction("default"):
                writes.append("once")
                raise OperationalError("database is locked")

        with (
            patch.object(QuerySet, "update", counted_update),
            self.assertRaises(OperationalError),
        ):
            locked_after_ingress()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(writes, ["once"])

    def test_staged_native_accounts_match_guest_and_cache_filters(self):
        from evennia.accounts.accounts import DefaultGuest
        from evennia.accounts.models import AccountDB
        from evennia.utils.create import create_account, create_object

        from evennia_notices import topics

        guest = create_account(
            "Topics guest audience",
            None,
            "twenty-giant-falcons-83",
            typeclass=DefaultGuest,
        )
        guest_character = create_object(
            "evennia.DefaultCharacter", key="Topics guest character", nohome=True
        )
        guest.characters.add(guest_character)
        observed = {}

        def native_write(by_character, managed):
            observed[self.char1.pk] = [
                account.pk for account in by_character.get(self.char1.pk, ())
            ]
            observed[guest_character.pk] = [
                account.pk for account in by_character.get(guest_character.pk, ())
            ]

        reset_cache = self.account.attributes.reset_cache
        with (
            patch("evennia_notices.topics._lock_account", return_value=self.account),
            patch.object(self.account.attributes, "reset_cache", wraps=reset_cache) as reset,
            topics.TopicBackend.unit("default"),
        ):
            topics.TopicBackend.native_stage((self.char1, guest_character), native_write, "default")

        self.assertEqual(observed[self.char1.pk], [self.account.pk])
        self.assertEqual(observed[guest_character.pk], [])
        reset.assert_called_once()

        observed.clear()
        with (
            patch(
                "evennia_notices.topics._lock_account",
                side_effect=AccountDB.DoesNotExist,
            ),
            topics.TopicBackend.unit("default"),
        ):
            topics.TopicBackend.native_stage((self.char1,), native_write, "default")
        self.assertEqual(observed[self.char1.pk], [])

    def test_outbox_error_is_recorded_and_later_rows_continue(self):
        self.require("lore")
        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices import topics

        first_tag = LoreTag.objects.create(name="First outbox", is_major=True)
        second_tag = LoreTag.objects.create(name="Second outbox", is_major=True)
        change_follow(self.context, make_topic("tag", first_tag.name).key)
        change_follow(self.context, make_topic("tag", second_tag.name).key)
        first_entry = LoreEntry.create_entry("First outbox item", self.char2)
        second_entry = LoreEntry.create_entry("Second outbox item", self.char2)
        with self.captureOnCommitCallbacks(execute=False):
            first_entry.tags.add(first_tag)
            second_entry.tags.add(second_tag)
        first, second = list(TopicOutbox.objects.order_by("pk"))
        route_outbox = topics._route_outbox

        def fail_first(owner, outbox, accounts, using, *, fresh):
            if outbox.pk == first.pk:
                raise ValueError("Injected provider route failure")
            return route_outbox(owner, outbox, accounts, using, fresh=fresh)

        with patch.object(topics, "_route_outbox", side_effect=fail_first):
            drain(self.char1)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(first.settled_at)
        self.assertIsNotNone(first.last_attempt)
        self.assertIsNotNone(second.settled_at)

    def test_ignore_defer_does_not_rollback_a_topic_source_write(self):
        self.require("lore")
        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices import topics

        tag = LoreTag.objects.create(name="Deferred ingress policy", is_major=True)
        change_follow(self.context, make_topic("tag", tag.name).key)
        entry = LoreEntry.create_entry("Committed despite deferred Ignore", self.char2)
        with (
            self.captureOnCommitCallbacks(execute=False),
            patch.object(topics, "_actor_policy", return_value="defer"),
        ):
            entry.tags.add(tag)

        self.assertTrue(entry.tags.filter(pk=tag.pk).exists())
        outbox = TopicOutbox.objects.get()
        self.assertEqual(outbox.paths.get().suppressed_accounts, [])
        self.assertIsNone(outbox.settled_at)
        with patch.object(topics, "_actor_policy", return_value="allow"):
            drain(self.char1)
        outbox.refresh_from_db()
        self.assertIsNotNone(outbox.settled_at)
        self.assertTrue(project(self.context))

    def test_provider_render_error_keeps_source_write_and_withholds_transition(self):
        self.require("lore")
        from django.db import OperationalError

        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices import topics

        tag = LoreTag.objects.create(name="Renderer failure", is_major=True)
        change_follow(self.context, make_topic("tag", tag.name).key)
        entry = LoreEntry.create_entry("Committed after renderer failure", self.char2)
        with (
            self.captureOnCommitCallbacks(execute=False),
            patch.object(
                topics,
                "project_evidence",
                side_effect=OperationalError("database is locked"),
            ),
        ):
            entry.tags.add(tag)

        self.assertTrue(entry.tags.filter(pk=tag.pk).exists())
        self.assertEqual(TopicOutbox.objects.count(), 0)

    def test_renderer_error_is_per_account_and_unknown_before_does_not_gain(self):
        self.require("lore")
        from django.db import OperationalError

        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices import topics

        self.account2.characters.add(self.char1)
        tag = LoreTag.objects.create(name="Per-account render", is_major=True)
        change_follow(self.context, make_topic("tag", tag.name).key)
        entry = LoreEntry.create_entry("One viewer renderer fails", self.char2)

        def one_known_viewer(witness, context, using):
            if context.account.pk == self.account.pk:
                raise OperationalError("database is locked")
            return object()

        with (
            self.captureOnCommitCallbacks(execute=False),
            patch.object(topics, "project_evidence", side_effect=one_known_viewer),
        ):
            entry.tags.add(tag)

        path = TopicOutbox.objects.get().paths.get()
        self.assertEqual(path.witness["viewers"], [self.account2.pk])

        # Existing evidence that was unknown before the write must not be
        # turned into a new notice when its renderer recovers afterward.
        second_tag = LoreTag.objects.create(name="Unknown before", is_major=True)
        second_entry = LoreEntry.create_entry("Unknown historical visibility", self.char2)
        second_entry.tags.add(second_tag)
        second_topic = make_topic("tag", second_tag.name).key
        change_follow(self.context, second_topic)
        TopicOutbox.objects.all().delete()
        renders = {self.account.pk: 0, self.account2.pk: 0}

        def recovers_after_before(witness, context, using):
            aid = context.account.pk
            renders[aid] += 1
            if aid == self.account.pk and renders[aid] == 1:
                raise OperationalError("database is locked")
            return object()

        with (
            self.captureOnCommitCallbacks(execute=False),
            patch.object(topics, "project_evidence", side_effect=recovers_after_before),
        ):
            second_entry.save(update_fields=["is_archived"])

        self.assertTrue(second_entry.tags.filter(pk=second_tag.pk).exists())
        self.assertFalse(TopicOutbox.objects.exists())

    def test_audience_churn_keeps_only_locked_witness_viewers(self):
        self.require("lore")
        from evennia_lore.models import LoreEntry, LoreTag
        from evennia_notices import topics

        tag = LoreTag.objects.create(name="Audience churn", is_major=True)
        change_follow(self.context, make_topic("tag", tag.name).key)
        entry = LoreEntry.create_entry("Audience snapshot", self.char2)
        roster_states = [
            {self.char1.pk: {self.account.pk, self.account2.pk}},
            {self.char1.pk: {self.account.pk}},
            {self.char1.pk: {self.account.pk, self.account2.pk}},
        ]

        def changing_roster(character_ids, using):
            return roster_states.pop(0)

        with (
            self.captureOnCommitCallbacks(execute=False),
            patch.object(topics, "_account_map", side_effect=changing_roster),
        ):
            entry.tags.add(tag)

        self.assertTrue(entry.tags.filter(pk=tag.pk).exists())
        path = TopicOutbox.objects.get().paths.get()
        self.assertEqual(path.witness["viewers"], [self.account.pk])
        self.assertNotIn(self.account2.pk, path.witness["viewers"])

    def test_canonical_topic_renames_remain_supported_without_topic_fanout(self):
        self.require("lore")
        from django.apps import apps

        from evennia_lore.models import LoreEntry, LoreRegionLink, LoreTag
        from evennia_notices.models import TopicFollow

        tag = LoreTag.objects.create(name="Stable topic key", is_major=True)
        entry = LoreEntry.create_entry("Rename witness", self.char2)
        entry.tags.add(tag)
        target = make_topic("tag", "Renamed topic key").key.name
        TopicFollow.objects.create(character=self.char1, namespace="tag", name=target)
        tag.name = "Renamed topic key"
        with self.captureOnCommitCallbacks(execute=False):
            tag.save()
        self.assertFalse(TopicOutbox.objects.exists())

        queryset_target = make_topic("tag", "Renamed through queryset").key.name
        TopicFollow.objects.create(character=self.char1, namespace="tag", name=queryset_target)
        with self.captureOnCommitCallbacks(execute=False):
            LoreTag.objects.filter(pk=tag.pk).update(name="Renamed through queryset")
        tag.refresh_from_db()
        self.assertEqual(tag.name, "Renamed through queryset")
        self.assertFalse(TopicOutbox.objects.exists())

        if apps.is_installed("evennia_regions"):
            from evennia_regions.models import Region

            region = Region.create_region("Stable region key", self.char2)
            LoreRegionLink.create_link(entry, region.pk, linked_by=self.char2)
            region_target = make_topic("region", "Renamed region key").key.name
            TopicFollow.objects.create(character=self.char1, namespace="region", name=region_target)
            region.name = "Renamed region key"
            with self.captureOnCommitCallbacks(execute=False):
                region.save(update_fields=["name"])
            region.refresh_from_db()
            self.assertEqual(region.name, "Renamed region key")
            self.assertFalse(TopicOutbox.objects.exists())

    def test_renamed_first_qualifications_still_stage_topic_activity(self):
        self.require("lore", "regions")
        from evennia_lore.models import LoreEntry, LoreRegionLink, LoreTag
        from evennia_notices.models import TopicFollow
        from evennia_regions.models import Region

        entry = LoreEntry.create_entry("First qualify after rename", self.char2)
        minor = LoreTag.objects.create(name="Minor source", is_major=False)
        entry.tags.add(minor)
        promoted_target = make_topic("tag", "Promoted source").key.name
        TopicFollow.objects.create(
            character=self.char1,
            namespace="tag",
            name=promoted_target,
        )
        minor.name = "Promoted source"
        minor.is_major = True
        with self.captureOnCommitCallbacks(execute=False):
            minor.save(update_fields=["name", "is_major"])

        tag_outbox = TopicOutbox.objects.get()
        self.assertEqual(tag_outbox.paths.get().witness["topic"]["name"], promoted_target)

        archived = Region.create_region("Archived source", self.char2)
        archived.is_archived = True
        archived.save(update_fields=["is_archived"])
        LoreRegionLink.create_link(entry, archived.pk, linked_by=self.char2)
        restored_target = make_topic("region", "Restored source").key.name
        TopicFollow.objects.create(
            character=self.char1,
            namespace="region",
            name=restored_target,
        )
        archived.name = "Restored source"
        archived.is_archived = False
        with self.captureOnCommitCallbacks(execute=False):
            archived.save(update_fields=["name", "is_archived"])

        region_outbox = TopicOutbox.objects.order_by("pk").last()
        self.assertEqual(region_outbox.paths.get().witness["topic"]["name"], restored_target)

    def test_calendar_tag_rename_skips_capture_without_major_field(self):
        self.require("calendar")
        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_notices.models import TopicFollow

        tag = EventTag.objects.create(name="Original calendar tag")
        event = CalendarEvent.create_event(self.char2, "Tagged calendar event", timezone.now())
        event.tags.add(tag)
        target = make_topic("tag", "Renamed calendar tag").key.name
        TopicFollow.objects.create(character=self.char1, namespace="tag", name=target)
        tag.name = "Renamed calendar tag"
        with self.captureOnCommitCallbacks(execute=False):
            tag.save()

        tag.refresh_from_db()
        self.assertEqual(tag.name, "Renamed calendar tag")
        self.assertFalse(TopicOutbox.objects.exists())

    def test_managed_plot_render_rejects_a_retargeted_link_after_evaluation(self):
        self.require("plots", "scenes")
        from evennia_plots.follows import change_follow as follow_plot
        from evennia_plots.integrations import notices
        from evennia_plots.models import PlotNoticeReceipt, PlotTag, PlotThread, ScenePlotLink
        from evennia_scenes.models import Scene

        plot = PlotThread.create_thread("Exact managed link", self.char2)
        plot.activate()
        follow_plot(plot, self.char1)
        tag = PlotTag.objects.create(name="Exact link", is_major=True)
        plot.tags.add(tag)
        change_follow(self.context, make_topic("tag", tag.name).key)
        scene = Scene.objects.create(title="Original managed scene", creator=self.char2)
        link, _ = ScenePlotLink.create_link(scene, plot, linked_by=self.char2)
        drain(self.char1)
        row = PlotNoticeReceipt.objects.get(character=self.char1, state="managed_inbox")
        event = notices.stored_event(row)
        source = notices.PlotNoticeSource()
        self.assertIsNotNone(source.render([event], self.context))
        replacement = Scene.objects.create(title="Reassigned scene", creator=self.char2)
        original_evaluate = notices.evaluate

        def retarget(*args):
            outcomes = original_evaluate(*args)
            self.assertEqual(outcomes[event.event_id].status, "visible")
            ScenePlotLink.objects.filter(pk=link.pk).update(scene_id=replacement.pk)
            return outcomes

        with (
            patch.object(notices, "evaluate", side_effect=retarget),
            self.assertRaisesRegex(ValueError, "No current plot notice"),
        ):
            source.render([event], self.context)
