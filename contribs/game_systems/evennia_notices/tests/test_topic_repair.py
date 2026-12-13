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
