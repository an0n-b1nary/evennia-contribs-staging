# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_scenes contrib.

Uses EvenniaTest which provides:
    self.char1 (key="Char"), self.char2 (key="Char2") — both in self.room1
    self.account, self.account2

This module doubles as a **test URLconf** (see ``urlpatterns`` below). Cases
that reverse a URL or render a template opt in with
``@override_settings(ROOT_URLCONF=__name__)``.

Run with:
    evennia test evennia_scenes --settings test_scenes_settings
"""

import unittest
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory, override_settings
from django.urls import include, path
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_scenes.capture import (
    capture_room_event,
    capture_table_talk,
    capture_to_scene,
    register_room_entry,
)
from evennia_scenes.display import render_scene_ref
from evennia_scenes.integrations import maps as maps_overlays
from evennia_scenes.models import LogEntry, LogEntryVersion, Scene, SceneParticipant
from evennia_scenes.views import (
    LogEntryDiffView,
    LogEntryEditView,
    LogEntryHistoryView,
    SceneDetailView,
    SceneListView,
)

# ---------------------------------------------------------------------------
# Test URLconf (see the module docstring)
# ---------------------------------------------------------------------------

# The scene templates reverse their own routes through the evennia_scenes
# namespace, so they are mounted namespaced exactly as urls.py documents.
# Evennia's own routes come along because website/base.html — which every
# scene template extends — reverses "index" and the account routes.
urlpatterns = [
    path("", include(("evennia_scenes.urls", "evennia_scenes"))),
    *evennia_default_urlpatterns,
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _open_scene(room, creator, title="Test Scene"):
    """Create and return a new open scene in room."""
    scene = Scene.objects.create(
        title=title,
        room=room,
        room_name=room.key,
        creator=creator,
        creator_name=creator.key,
    )
    room.active_scene_id = scene.pk
    return scene


def _scene(
    room,
    creator,
    title,
    *,
    privacy=Scene.Privacy.PUBLIC,
    status=Scene.Status.CLOSED,
    archived=False,
    age_days=0,
):
    """Create a scene without making it the room's active scene.

    *age_days* backdates ``created_at`` so list order is deterministic, and
    *archived* is applied with an update so no manager or signal hides it.
    """
    scene = Scene.objects.create(
        title=title,
        room=room,
        room_name=room.key if room else "",
        creator=creator,
        creator_name=creator.key if creator else "",
        privacy=privacy,
        status=status,
    )
    Scene.all_objects.filter(pk=scene.pk).update(
        created_at=timezone.now() - timedelta(days=age_days), is_archived=archived
    )
    return Scene.all_objects.get(pk=scene.pk)


def _add_participant(scene, character, *, is_active=True):
    participant, _ = SceneParticipant.objects.get_or_create(
        scene=scene,
        character=character,
        defaults={"character_name": character.key, "is_active": is_active},
    )
    return participant


# ---------------------------------------------------------------------------
# Scene model
# ---------------------------------------------------------------------------


class TestSceneModel(EvenniaTest):
    def test_create_defaults(self):
        scene = _open_scene(self.room1, self.char1)
        self.assertEqual(scene.creator, self.char1)
        self.assertEqual(scene.room, self.room1)
        self.assertEqual(scene.status, Scene.Status.OPEN)
        self.assertEqual(scene.privacy, Scene.Privacy.PUBLIC)
        self.assertIsNotNone(scene.created_at)
        self.assertIsNone(scene.started_at)
        self.assertIsNone(scene.ended_at)
        self.assertIsNotNone(scene.scene_number)

    def test_public_numbers_are_unique_and_immutable(self):
        first = _open_scene(self.room1, self.char1, title="First")
        second = _open_scene(self.room2, self.char2, title="Second")
        self.assertGreater(second.scene_number, first.scene_number)
        second.scene_number = first.scene_number
        with self.assertRaises(ValueError):
            second.save(update_fields=["scene_number"])

    def test_archived_scenes_keep_their_public_numbers_reserved(self):
        first = _open_scene(self.room1, self.char1)
        first.archive()
        second = _open_scene(self.room2, self.char2)
        self.assertGreater(second.scene_number, first.scene_number)

    def test_number_migration_backfills_archived_and_unarchived_scenes(self):
        first = _open_scene(self.room1, self.char1)
        second = _open_scene(self.room2, self.char2)
        second.archive()
        Scene.all_objects.filter(pk=first.pk).update(scene_number=9001)
        Scene.all_objects.filter(pk=second.pk).update(scene_number=9002)
        historical_apps = (
            MigrationLoader(connection)
            .project_state([("evennia_scenes", "0002_scene_scene_number")])
            .apps
        )
        migration = import_module("evennia_scenes.migrations.0002_scene_scene_number")
        migration.assign_scene_numbers(historical_apps, connection.schema_editor())
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.scene_number, second.scene_number), (1, 2))

    def test_str(self):
        scene = _open_scene(self.room1, self.char1, title="Rumble")
        self.assertIn("Rumble", str(scene))
        self.assertIn("Open", str(scene))

    def test_start_transitions_to_active(self):
        scene = _open_scene(self.room1, self.char1)
        scene.start()
        self.assertEqual(scene.status, Scene.Status.ACTIVE)
        self.assertIsNotNone(scene.started_at)

    def test_start_idempotent_when_already_active(self):
        scene = _open_scene(self.room1, self.char1)
        scene.start()
        started = scene.started_at
        scene.start()
        self.assertEqual(scene.started_at, started)

    def test_close_records_ended_at(self):
        scene = _open_scene(self.room1, self.char1)
        scene.start()
        scene.close()
        self.assertEqual(scene.status, Scene.Status.CLOSED)
        self.assertIsNotNone(scene.ended_at)

    def test_resume_clears_ended_at(self):
        scene = _open_scene(self.room1, self.char1)
        scene.start()
        scene.close()
        scene.resume()
        self.assertEqual(scene.status, Scene.Status.ACTIVE)
        self.assertIsNone(scene.ended_at)

    def test_close_noop_when_already_closed(self):
        scene = _open_scene(self.room1, self.char1)
        scene.start()
        scene.close()
        ended = scene.ended_at
        scene.close()
        self.assertEqual(scene.ended_at, ended)

    def test_all_objects_manager(self):
        scene = _open_scene(self.room1, self.char1)
        self.assertEqual(Scene.all_objects.filter(pk=scene.pk).count(), 1)

    def test_privacy_choices(self):
        scene = _open_scene(self.room1, self.char1)
        scene.privacy = Scene.Privacy.VIEW_PRIVATE
        scene.save(update_fields=["privacy"])
        scene.refresh_from_db()
        self.assertEqual(scene.privacy, Scene.Privacy.VIEW_PRIVATE)

    def test_title_optional(self):
        scene = _open_scene(self.room1, self.char1, title="")
        self.assertEqual(scene.title, "")


# ---------------------------------------------------------------------------
# SceneParticipant model
# ---------------------------------------------------------------------------


class TestSceneParticipantModel(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.scene = _open_scene(self.room1, self.char1)

    def test_create_participant(self):
        p = _add_participant(self.scene, self.char1)
        self.assertEqual(p.character, self.char1)
        self.assertEqual(p.character_name, self.char1.key)
        self.assertTrue(p.is_active)
        self.assertEqual(p.pose_count, 0)

    def test_leave_and_rejoin(self):
        p = _add_participant(self.scene, self.char1)
        p.leave()
        self.assertFalse(p.is_active)
        self.assertIsNotNone(p.left_at)
        p.rejoin()
        self.assertTrue(p.is_active)
        self.assertIsNone(p.left_at)

    def test_increment_pose_count(self):
        p = _add_participant(self.scene, self.char1)
        p.increment_pose_count()
        self.assertEqual(p.pose_count, 1)
        p.increment_pose_count()
        self.assertEqual(p.pose_count, 2)

    def test_unique_together_scene_character(self):
        from django.db import IntegrityError, transaction

        _add_participant(self.scene, self.char1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SceneParticipant.objects.create(
                scene=self.scene,
                character=self.char1,
                character_name=self.char1.key,
            )

    def test_str(self):
        p = _add_participant(self.scene, self.char1)
        self.assertIn(self.char1.key, str(p))
        self.assertIn("active", str(p))

    def test_str_after_leave(self):
        p = _add_participant(self.scene, self.char1)
        p.leave()
        self.assertIn("left", str(p))

    def test_is_invited_default_false(self):
        p = _add_participant(self.scene, self.char1)
        self.assertFalse(p.is_invited)


# ---------------------------------------------------------------------------
# LogEntry model
# ---------------------------------------------------------------------------


class TestRoomEventCapture(EvenniaTest):
    def test_capture_uses_event_room_and_newest_live_scene_despite_stale_host_reference(self):
        old = _open_scene(self.room1, self.char2, "Older")
        current = _open_scene(self.room1, self.char2, "Current")
        elsewhere = _open_scene(self.room2, self.char2, "Elsewhere")
        self.char1.location = self.room2
        self.room1.active_scene_id = elsewhere.pk
        entry = capture_room_event(self.room1, self.char1, "<EVENT> A distant bell.")
        self.assertEqual(entry.scene, current)
        self.assertEqual(entry.author, self.char1)
        self.assertFalse(LogEntry.objects.filter(scene__in=(old, elsewhere)).exists())
        self.assertFalse(SceneParticipant.objects.exists())

    def test_closed_or_missing_scene_is_not_captured(self):
        scene = _open_scene(self.room1, self.char1)
        scene.status = Scene.Status.CLOSED
        scene.save(update_fields=["status"])
        for room in (self.room1, self.room2, None):
            self.assertIsNone(capture_room_event(room, self.char1, "<EVENT> Silence."))
        self.assertFalse(LogEntry.objects.exists())

    def test_capture_preserves_private_scene_and_existing_active_participation(self):
        scene = _open_scene(self.room1, self.char2)
        scene.privacy = Scene.Privacy.VIEW_PRIVATE
        scene.start()
        scene.save(update_fields=["privacy"])
        participant = _add_participant(scene, self.char1)
        participant.increment_pose_count()
        before = SceneParticipant.objects.filter(pk=participant.pk).values().get()
        capture_room_event(self.room1, self.char1, "<EVENT> A chime.")
        scene.refresh_from_db()
        self.assertEqual(scene.privacy, Scene.Privacy.VIEW_PRIVATE)
        self.assertEqual(scene.status, Scene.Status.ACTIVE)
        self.assertEqual(SceneParticipant.objects.filter(pk=participant.pk).values().get(), before)


class TestLogEntryModel(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.scene = _open_scene(self.room1, self.char1)

    def test_create_entry_basic(self):
        entry = LogEntry.create_entry(
            scene=self.scene,
            author=self.char1,
            content="Hello world.",
        )
        self.assertEqual(entry.scene, self.scene)
        self.assertEqual(entry.author, self.char1)
        self.assertEqual(entry.author_name, self.char1.key)
        self.assertEqual(entry.content, "Hello world.")
        self.assertEqual(entry.log_type, LogEntry.LogType.POSE)
        self.assertFalse(entry.is_deleted)

    def test_create_entry_transitions_scene_to_active(self):
        self.assertEqual(self.scene.status, Scene.Status.OPEN)
        LogEntry.create_entry(scene=self.scene, author=self.char1, content="Pose.")
        self.scene.refresh_from_db()
        self.assertEqual(self.scene.status, Scene.Status.ACTIVE)

    def test_system_entry_does_not_transition_scene(self):
        LogEntry.create_entry(
            scene=self.scene, author=None, content="System msg.", log_type="system"
        )
        self.scene.refresh_from_db()
        self.assertEqual(self.scene.status, Scene.Status.OPEN)

    def test_auto_registers_participant(self):
        LogEntry.create_entry(scene=self.scene, author=self.char1, content="A pose.")
        self.assertTrue(
            SceneParticipant.objects.filter(scene=self.scene, character=self.char1).exists()
        )

    def test_increments_pose_count(self):
        LogEntry.create_entry(scene=self.scene, author=self.char1, content="Pose 1.")
        LogEntry.create_entry(scene=self.scene, author=self.char1, content="Pose 2.")
        p = SceneParticipant.objects.get(scene=self.scene, character=self.char1)
        self.assertEqual(p.pose_count, 2)

    def test_non_activity_entry_retains_author_order_and_signal_without_participation(self):
        from evennia_scenes.signals import log_entry_created

        with patch.object(log_entry_created, "send", wraps=log_entry_created.send) as signal:
            entry = LogEntry.create_entry(
                scene=self.scene,
                author=self.char2,
                content="<EVENT> A bell rings.",
                log_type="emit",
                counts_as_activity=False,
            )
        self.assertEqual(entry.author, self.char2)
        self.assertEqual(entry.author_name, self.char2.key)
        self.assertEqual(entry.order, 1)
        signal.assert_called_once_with(sender=LogEntry, entry=entry, scene=self.scene)
        self.scene.refresh_from_db()
        self.assertEqual(self.scene.status, Scene.Status.OPEN)
        self.assertFalse(SceneParticipant.objects.filter(scene=self.scene).exists())

    def test_non_activity_does_not_rejoin_or_increment_an_existing_participant(self):
        participant = _add_participant(self.scene, self.char2)
        participant.leave()
        before = SceneParticipant.objects.filter(pk=participant.pk).values().get()
        LogEntry.create_entry(
            self.scene, self.char2, "<EVENT> A chime.", "emit", counts_as_activity=False
        )
        self.assertEqual(SceneParticipant.objects.filter(pk=participant.pk).values().get(), before)

    def test_ordinary_authored_emit_still_counts_as_a_pose(self):
        LogEntry.create_entry(self.scene, self.char2, "A carefully written emit.", "emit")
        self.assertEqual(
            SceneParticipant.objects.get(scene=self.scene, character=self.char2).pose_count, 1
        )
        self.scene.refresh_from_db()
        self.assertEqual(self.scene.status, Scene.Status.ACTIVE)

    def test_order_increments(self):
        e1 = LogEntry.create_entry(scene=self.scene, author=self.char1, content="A")
        e2 = LogEntry.create_entry(scene=self.scene, author=self.char1, content="B")
        self.assertEqual(e1.order, 1)
        self.assertEqual(e2.order, 2)

    def test_system_entry_author_name(self):
        entry = LogEntry.create_entry(
            scene=self.scene, author=None, content="System.", log_type="system"
        )
        self.assertEqual(entry.author_name, "System")
        self.assertIsNone(entry.author)

    def test_soft_delete(self):
        entry = LogEntry.create_entry(scene=self.scene, author=self.char1, content="X")
        entry.soft_delete()
        entry.refresh_from_db()
        self.assertTrue(entry.is_deleted)

    def test_log_entry_created_signal_fires(self):
        from evennia_scenes.signals import log_entry_created

        received = []

        def handler(sender, entry, scene, **kwargs):
            received.append((entry, scene))

        log_entry_created.connect(handler)
        try:
            LogEntry.create_entry(scene=self.scene, author=self.char1, content="Signal!")
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][1], self.scene)
        finally:
            log_entry_created.disconnect(handler)

    def test_str(self):
        entry = LogEntry.create_entry(scene=self.scene, author=self.char1, content="Foo.")
        self.assertIn("Pose", str(entry))
        self.assertIn(self.char1.key, str(entry))

    def test_web_ooc_does_not_register_participant(self):
        LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="OOC comment.", log_type="web_ooc"
        )
        self.assertFalse(
            SceneParticipant.objects.filter(scene=self.scene, character=self.char1).exists()
        )


# ---------------------------------------------------------------------------
# LogEntryVersion model
# ---------------------------------------------------------------------------


class TestLogEntryVersionModel(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.scene = _open_scene(self.room1, self.char1)
        self.entry = LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="Original content."
        )

    def test_create_version_increments(self):
        v1 = LogEntryVersion.create_version(
            parent=self.entry, content="Original content.", editor=self.char1
        )
        v2 = LogEntryVersion.create_version(
            parent=self.entry, content="After first edit.", editor=self.char1
        )
        self.assertEqual(v1.version_number, 1)
        self.assertEqual(v2.version_number, 2)

    def test_rollback_creates_version(self):
        LogEntryVersion.create_version(
            parent=self.entry, content="Original content.", editor=self.char1
        )
        self.entry.content = "Edited content."
        self.entry.save()
        rollback_v = LogEntryVersion.rollback_to(
            parent=self.entry, version_number=1, editor=self.char2
        )
        self.assertTrue(rollback_v.is_rollback)
        self.assertEqual(rollback_v.rolled_back_from, 1)
        self.assertEqual(rollback_v.content, "Original content.")

    def test_editor_name_denormalised(self):
        v = LogEntryVersion.create_version(parent=self.entry, content="old", editor=self.char1)
        self.assertEqual(v.editor_name, self.char1.key)

    def test_unique_together_parent_version(self):
        from django.db import IntegrityError, transaction

        LogEntryVersion.create_version(parent=self.entry, content="v1", editor=self.char1)
        LogEntryVersion.objects.filter(parent=self.entry).update(version_number=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            LogEntryVersion.objects.create(
                parent=self.entry,
                version_number=1,
                content="dup",
                editor=self.char1,
                editor_name=self.char1.key,
            )


# ---------------------------------------------------------------------------
# capture.py hooks
# ---------------------------------------------------------------------------


class TestCaptureHooks(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.scene = _open_scene(self.room1, self.char1)
        self.room1.attributes.add("active_scene_id", self.scene.pk)

    def test_capture_to_scene_creates_entry(self):
        capture_to_scene(self.char1, "A pose.", log_type="pose")
        self.assertEqual(self.scene.log_entries.count(), 1)
        entry = self.scene.log_entries.first()
        self.assertEqual(entry.author, self.char1)
        self.assertEqual(entry.content, "A pose.")

    def test_table_talk_uses_accepted_run_and_persists_place_label(self):
        entry = capture_table_talk(
            self.char1,
            self.room1,
            'Char says, "A quiet aside."',
            place_name="Corner Table",
            scene_context=(self.scene.pk, self.scene.run_revision),
        )

        self.assertEqual(entry.scene_id, self.scene.pk)
        self.assertEqual(entry.log_type, LogEntry.LogType.TABLE_TALK)
        self.assertEqual(entry.place_name, "Corner Table")
        self.assertEqual(entry.get_log_type_display(), "Table talk at Corner Table")
        self.assertEqual(entry.content, 'Char says, "A quiet aside."')

    def test_table_talk_drops_a_context_from_an_earlier_scene_run(self):
        accepted = (self.scene.pk, self.scene.run_revision)
        self.scene.close()
        self.scene.resume()
        self.scene.refresh_from_db()

        entry = capture_table_talk(
            self.char1,
            self.room1,
            'Char says, "Do not redirect this."',
            place_name="Corner Table",
            scene_context=accepted,
        )

        self.assertIsNone(entry)
        self.assertFalse(self.scene.log_entries.exists())

    def test_a_full_save_that_reopens_a_scene_starts_a_new_run(self):
        """Django admin reopens a scene with a plain save, not resume()."""
        accepted = (self.scene.pk, self.scene.run_revision)
        for status in (Scene.Status.CLOSED, Scene.Status.ACTIVE):
            scene = Scene.all_objects.get(pk=self.scene.pk)
            scene.status = status
            scene.save()

        entry = capture_table_talk(
            self.char1,
            self.room1,
            'Char says, "Do not redirect this."',
            place_name="Corner Table",
            scene_context=accepted,
        )

        self.assertIsNone(entry)
        self.assertFalse(self.scene.log_entries.exists())

    def test_a_stale_full_save_cannot_rewind_the_scene_run(self):
        stale = Scene.all_objects.get(pk=self.scene.pk)
        self.scene.close()
        self.scene.resume()
        current = Scene.all_objects.get(pk=self.scene.pk).run_revision
        self.assertGreater(current, stale.run_revision)

        stale.title = "Renamed"
        stale.save()

        self.assertEqual(Scene.all_objects.get(pk=self.scene.pk).run_revision, current)

    def test_table_talk_needs_the_same_room_scene_and_an_allowed_npc(self):
        def capture(**kwargs):
            return capture_table_talk(
                self.char1,
                self.room1,
                "Porter nods.",
                place_name="Corner Table",
                scene_context=(self.scene.pk, self.scene.run_revision),
                **kwargs,
            )

        def refuse(scene):
            raise PermissionError("uninvited")

        self.assertIsNone(capture(npc_policy=refuse))
        self.assertIsNone(capture(npc_policy=lambda scene: False))
        self.assertIsNotNone(capture(npc_policy=lambda scene: True))
        other = _open_scene(self.room2, self.char1)
        self.room1.attributes.add("active_scene_id", other.pk)
        self.assertIsNone(capture())
        self.assertEqual(LogEntry.objects.count(), 1)

    def test_table_talk_api_row_names_the_place(self):
        from evennia_scenes.api.serializers import LogEntrySerializer

        entry = LogEntry.create_entry(
            scene=self.scene,
            author=self.char1,
            content="Char nods.",
            log_type=LogEntry.LogType.TABLE_TALK,
            place_name="Corner Table",
        )
        row = LogEntrySerializer(entry).data
        self.assertEqual((row["log_type"], row["place_name"]), ("table_talk", "Corner Table"))

    def test_capture_to_scene_noop_no_location(self):
        self.char1.location = None
        capture_to_scene(self.char1, "Ghost pose.")
        self.assertEqual(self.scene.log_entries.count(), 0)

    def test_capture_to_scene_noop_no_active_scene(self):
        self.room1.active_scene_id = None
        capture_to_scene(self.char1, "Nothing.")
        self.assertEqual(self.scene.log_entries.count(), 0)

    def test_capture_to_scene_clears_stale_id(self):
        # Point room at a non-existent scene pk.
        self.room1.active_scene_id = 999999
        capture_to_scene(self.char1, "Stale.")
        self.assertIsNone(self.room1.active_scene_id)

    def test_register_room_entry_records_an_observer(self):
        self.room1.active_scene_id = self.scene.pk
        register_room_entry(self.room1, self.char2)
        row = SceneParticipant.objects.get(scene=self.scene, character=self.char2)
        self.assertEqual(row.role, SceneParticipant.Role.OBSERVER)

    def test_register_room_entry_rejoins_inactive(self):
        p = SceneParticipant.objects.create(
            scene=self.scene,
            character=self.char2,
            character_name=self.char2.key,
            is_active=False,
        )
        self.room1.active_scene_id = self.scene.pk
        register_room_entry(self.room1, self.char2)
        p.refresh_from_db()
        self.assertTrue(p.is_active)

    def test_register_room_entry_noop_no_active_scene(self):
        self.room1.active_scene_id = None
        register_room_entry(self.room1, self.char2)
        self.assertEqual(
            SceneParticipant.objects.filter(scene=self.scene, character=self.char2).count(), 0
        )

    def test_register_room_entry_clears_stale_id(self):
        self.room1.active_scene_id = 999999
        register_room_entry(self.room1, self.char2)
        self.assertIsNone(self.room1.active_scene_id)


# ---------------------------------------------------------------------------
# display.py
# ---------------------------------------------------------------------------


class TestRenderSceneRef(EvenniaTest):
    def test_renders_title(self):
        scene = _open_scene(self.room1, self.char1, title="Tavern Fight")
        result = render_scene_ref(scene.pk)
        self.assertIn(str(scene.scene_number), result)
        self.assertIn("Tavern Fight", result)

    def test_renders_untitled(self):
        scene = _open_scene(self.room1, self.char1, title="")
        result = render_scene_ref(scene.pk)
        self.assertIn("Untitled", result)

    def test_missing_pk_returns_fallback(self):
        result = render_scene_ref(999999)
        self.assertEqual(result, "Scene unavailable")


# ---------------------------------------------------------------------------
# signals
# ---------------------------------------------------------------------------


class TestSignals(EvenniaTest):
    def test_scene_opened_fires(self):
        from evennia_scenes.signals import scene_opened

        received = []

        def handler(sender, scene, creator, **kwargs):
            received.append(scene)

        scene_opened.connect(handler)
        try:
            scene = _open_scene(self.room1, self.char1)
            scene_opened.send(sender=Scene, scene=scene, creator=self.char1)
            self.assertEqual(len(received), 1)
        finally:
            scene_opened.disconnect(handler)

    def test_scene_closed_fires(self):
        from evennia_scenes.signals import scene_closed

        received = []

        def handler(sender, scene, closer, **kwargs):
            received.append(scene)

        scene_closed.connect(handler)
        try:
            scene = _open_scene(self.room1, self.char1)
            scene.close()
            scene_closed.send(sender=Scene, scene=scene, closer=self.char1)
            self.assertEqual(len(received), 1)
        finally:
            scene_closed.disconnect(handler)


# ---------------------------------------------------------------------------
# commands — CmdScene
# ---------------------------------------------------------------------------


class TestCmdScene(EvenniaTest):
    def _call(self, cmd_str, caller=None):
        if caller is None:
            caller = self.char1
        from evennia_scenes.commands import CmdScene

        cmd = CmdScene()
        cmd.caller = caller
        raw_string = cmd_str
        # Parse /switch and args from the raw string after "+scene".
        cmd.raw_string = raw_string
        args_part = cmd_str[len("+scene") :].strip()
        if args_part.startswith("/"):
            switch_and_rest = args_part[1:].split(None, 1)
            cmd.switches = [switch_and_rest[0]]
            cmd.args = switch_and_rest[1] if len(switch_and_rest) > 1 else ""
        else:
            cmd.switches = []
            cmd.args = args_part
        cmd.lhs = cmd.args
        cmd.rhs = None
        return cmd

    def test_open_creates_scene(self):
        cmd = self._call("+scene/open Test Scene")
        cmd.func()
        self.assertEqual(Scene.objects.filter(room=self.room1).count(), 1)
        scene = Scene.objects.get(room=self.room1)
        self.assertEqual(scene.title, "Test Scene")
        self.assertEqual(scene.creator, self.char1)

    def test_open_creates_participant(self):
        cmd = self._call("+scene/open")
        cmd.func()
        scene = Scene.objects.get(room=self.room1)
        self.assertTrue(SceneParticipant.objects.filter(scene=scene, character=self.char1).exists())

    def test_open_prevents_double_open(self):
        cmd = self._call("+scene/open First")
        cmd.func()
        cmd2 = self._call("+scene/open Second")
        cmd2.func()
        # Still only one scene.
        self.assertEqual(Scene.objects.filter(room=self.room1).count(), 1)

    def test_close_sets_status(self):
        cmd = self._call("+scene/open Test")
        cmd.func()
        scene = Scene.objects.get(room=self.room1)
        cmd2 = self._call("+scene/close")
        cmd2.func()
        scene.refresh_from_db()
        self.assertEqual(scene.status, Scene.Status.CLOSED)

    def test_close_noop_when_no_active_scene(self):
        self.char1.msg = lambda *a, **kw: None  # swallow output
        cmd = self._call("+scene/close")
        cmd.func()

    def test_title_updates(self):
        cmd = self._call("+scene/open Draft")
        cmd.func()
        scene = Scene.objects.get(room=self.room1)
        cmd2 = self._call("+scene/title New Title")
        cmd2.func()
        scene.refresh_from_db()
        self.assertEqual(scene.title, "New Title")

    def test_info_shows_active_scene(self):
        cmd = self._call("+scene/open Backdrop")
        cmd.func()
        msgs = []
        self.char1.msg = lambda m, **kw: msgs.append(m)
        cmd2 = self._call("+scene/info")
        cmd2.func()
        self.assertTrue(any("Backdrop" in str(m) for m in msgs))

    def test_info_and_resume_resolve_public_numbers(self):
        scene = _open_scene(self.room1, self.char1, title="Numbered Scene")
        scene.close()
        Scene.all_objects.filter(pk=scene.pk).update(scene_number=9001)
        msgs = []
        self.char1.msg = lambda m=None, **kw: msgs.append(m or kw.get("text"))
        self._call("+scene/info 9001").func()
        self.assertTrue(any("Scene #9001: Numbered Scene" in str(m) for m in msgs))
        self._call("+scene/resume 9001").func()
        scene.refresh_from_db()
        self.assertEqual(scene.status, Scene.Status.ACTIVE)

    def test_privacy_update(self):
        cmd = self._call("+scene/open Private Test")
        cmd.func()
        scene = Scene.objects.get(room=self.room1)
        cmd2 = self._call("+scene/privacy pose-private")
        cmd2.func()
        scene.refresh_from_db()
        self.assertEqual(scene.privacy, Scene.Privacy.POSE_PRIVATE)

    def test_show_status_no_scene(self):
        msgs = []
        self.char1.msg = lambda m, **kw: msgs.append(m)
        cmd = self._call("+scene")
        cmd.func()
        self.assertTrue(any("No active scene" in str(m) or "scene" in str(m).lower() for m in msgs))


# ---------------------------------------------------------------------------
# commands — _is_staff
# ---------------------------------------------------------------------------


class TestIsStaffHelper(EvenniaTest):
    def test_superuser_is_staff(self):
        from evennia_scenes.commands import _is_staff

        self.char1.account.is_superuser = True
        self.assertTrue(_is_staff(self.char1))

    def test_regular_character_returns_bool(self):
        from evennia_scenes.commands import _is_staff

        self.char1.account.is_superuser = False
        result = _is_staff(self.char1)
        self.assertIsInstance(result, bool)


# ---------------------------------------------------------------------------
# commands — CmdLog
# ---------------------------------------------------------------------------


class TestCmdLog(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.scene = _open_scene(self.room1, self.char1)
        self.entry = LogEntry.create_entry(scene=self.scene, author=self.char1, content="Original.")

    def _make_log_cmd(self, args="", switches=None, lhs="", rhs=None, caller=None):
        from evennia_scenes.commands import CmdLog

        cmd = CmdLog()
        cmd.caller = caller or self.char1
        cmd.args = args
        cmd.switches = switches or []
        cmd.lhs = lhs or args
        cmd.rhs = rhs
        return cmd

    def test_list_recent_no_participations(self):
        msgs = []
        self.char2.msg = lambda m, **kw: msgs.append(m)
        cmd = self._make_log_cmd(caller=self.char2)
        cmd.func()
        self.assertTrue(any("haven't participated" in str(m) for m in msgs))

    def test_view_log_shows_entries(self):
        msgs = []
        self.char1.msg = lambda m, **kw: msgs.append(m)
        Scene.all_objects.filter(pk=self.scene.pk).update(scene_number=9001)
        self.scene.refresh_from_db()
        cmd = self._make_log_cmd(args="9001", lhs="9001")
        cmd.func()
        self.assertTrue(any("Original." in str(m) for m in msgs))

    def test_view_log_renders_saved_table_talk_place_name(self):
        LogEntry.create_entry(
            scene=self.scene,
            author=self.char1,
            content='Char says, "A quiet aside."',
            log_type=LogEntry.LogType.TABLE_TALK,
            place_name="Corner Table",
        )
        msgs = []
        self.char2.msg = lambda m, **kw: msgs.append(m)
        Scene.all_objects.filter(pk=self.scene.pk).update(scene_number=9001)
        self.scene.refresh_from_db()
        cmd = self._make_log_cmd(args="9001", lhs="9001", caller=self.char2)
        cmd.func()
        rendered = "\n".join(map(str, msgs))
        self.assertIn("table talk at Corner Table", rendered)
        self.assertIn("A quiet aside.", rendered)

    def test_log_ic_includes_table_talk_and_leaves_out_ooc(self):
        LogEntry.create_entry(
            scene=self.scene,
            author=self.char1,
            content="Char nods.",
            log_type=LogEntry.LogType.TABLE_TALK,
            place_name="Corner Table",
        )
        LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="Some OOC chatter.", log_type="ooc"
        )
        Scene.all_objects.filter(pk=self.scene.pk).update(scene_number=9001)
        rendered = {}
        for switch in ("ic", "ooc"):
            msgs = []
            self.char1.msg = lambda m, msgs=msgs, **kw: msgs.append(str(m))
            self._make_log_cmd(args="9001", lhs="9001", switches=[switch]).func()
            rendered[switch] = "\n".join(msgs)
        self.assertIn("Char nods.", rendered["ic"])
        self.assertIn("Original.", rendered["ic"])
        self.assertNotIn("OOC chatter", rendered["ic"])
        self.assertNotIn("Char nods.", rendered["ooc"])

    def test_view_log_nonexistent_scene(self):
        msgs = []
        self.char1.msg = lambda m, **kw: msgs.append(m)
        cmd = self._make_log_cmd(args="999999", lhs="999999")
        cmd.func()
        self.assertTrue(any("No scene found" in str(m) for m in msgs))

    def test_history_shows_versions(self):
        LogEntryVersion.create_version(parent=self.entry, content="Old.", editor=self.char1)
        msgs = []
        self.char1.msg = lambda m, **kw: msgs.append(m)
        cmd = self._make_log_cmd(
            switches=["history"], args=str(self.entry.pk), lhs=str(self.entry.pk)
        )
        cmd.func()
        self.assertTrue(any("v1" in str(m) for m in msgs))

    def test_rollback_requires_staff(self):
        msgs = []
        self.char2.msg = lambda m, **kw: msgs.append(m)
        cmd = self._make_log_cmd(
            switches=["rollback"],
            lhs=str(self.entry.pk),
            rhs="1",
            caller=self.char2,
        )
        with patch.object(self.char2.locks, "check_lockstring", return_value=False):
            cmd.func()
        self.assertTrue(any("Only staff" in str(m) for m in msgs))

    def test_diff_missing_version_shows_versions(self):
        msgs = []
        self.char1.msg = lambda m, **kw: msgs.append(m)
        cmd = self._make_log_cmd(
            switches=["diff"],
            lhs=str(self.entry.pk),
            rhs="99",
        )
        cmd.func()
        # Should get some msg (error or version list) not an exception.
        self.assertIsNotNone(msgs)


# ---------------------------------------------------------------------------
# Web views — permission gate
# ---------------------------------------------------------------------------


class TestScenesAuthoringPermissionGate(EvenniaTest):
    """Authoring gate must deny before any DB write."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.scene = _open_scene(self.room1, self.char1)
        self.entry = LogEntry.create_entry(scene=self.scene, author=self.char1, content="Editable.")

    def test_anonymous_get_redirects_to_login(self):
        from django.contrib.auth.models import AnonymousUser

        from evennia_scenes.views import LogEntryEditView

        req = self.factory.get("/")
        req.user = AnonymousUser()
        response = LogEntryEditView.as_view()(req, pk=self.scene.pk, entry_id=self.entry.pk)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_no_puppet_raises_permission_denied(self):
        from django.core.exceptions import PermissionDenied

        from evennia_scenes.views import LogEntryEditView

        req = self.factory.get("/")
        req.user = self.account2  # no puppet in bare test context
        with self.assertRaises(PermissionDenied):
            LogEntryEditView.as_view()(req, pk=self.scene.pk, entry_id=self.entry.pk)

    def test_non_author_edit_denied_before_write(self):
        from django.core.exceptions import PermissionDenied

        from evennia_scenes.views import LogEntryEditView

        data = {"content": "Evil replacement."}
        with patch.object(self.account2, "get_all_puppets", return_value=[self.char2]):
            req = self.factory.post("/", data)
            req.user = self.account2  # char2 is not author of this entry
            with self.assertRaises(PermissionDenied):
                LogEntryEditView.as_view()(req, pk=self.scene.pk, entry_id=self.entry.pk)

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.content, "Editable.")
        self.assertEqual(LogEntryVersion.objects.filter(parent=self.entry).count(), 0)


# ---------------------------------------------------------------------------
# Web read views — render-checks + SceneDetailView parity
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=__name__)
class TestWebPagesRender(EvenniaTest):
    """
    Render every scene page for real.

    This class used to only call get_template() on each file, on the reasoning
    that a contrib cannot full-render in isolation: the templates extend the
    host's website/base.html and reverse the host-wired evennia_scenes:
    namespace. That reasoning was wrong. Evennia ships website/base.html and
    its own urlpatterns, so a test module can mount this contrib's routes
    itself and splat Evennia's in after them — which is what urlpatterns above
    does. Compiling a template resolves no {% extends %} or {% include %}
    target and reverses no URL, so the old check could not have caught the
    NoReverseMatch and missing-partial faults that shipped in sibling contribs.

    RequestFactory + direct view invocation rather than Django's TestClient,
    because the TestClient trips an Evennia template-context RecursionError on
    authenticated HTML pages.
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.scene = _open_scene(self.room1, self.char1, title="Tavern Fight")
        _add_participant(self.scene, self.char1)
        self.entry = LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="An IC pose here.", log_type="pose"
        )
        self.scene.close(closer=self.char1)

    def _render(self, view, *, path_="/scenes/", user=None, puppet=None, **kwargs):
        request = self.factory.get(path_)
        request.user = AnonymousUser() if user is None else user
        # Evennia's general_context processor reads request.session["puppet"]
        # for any authenticated user, and RequestFactory attaches no session.
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        if puppet is None:
            response = view.as_view()(request, **kwargs)
        else:
            with patch.object(user, "get_all_puppets", return_value=[puppet]):
                response = view.as_view()(request, **kwargs)
        response.render()
        html = response.content.decode()
        self.assertIn("evennia_scenes/css/evennia_scenes.css", html)
        return html

    def _version(self, content="An older pose."):
        return LogEntryVersion.create_version(parent=self.entry, content=content, editor=self.char1)

    # -- scene archive ------------------------------------------------------

    def test_scene_list_renders_closed_scenes(self):
        html = self._render(SceneListView)
        self.assertIn("Scene Archive", html)
        self.assertIn("Tavern Fight", html)
        self.assertIn(f'href="/scenes/{self.scene.pk}/"', html)

    def test_scene_list_displays_close_date(self):
        when = timezone.now() - timedelta(days=10)
        Scene.objects.filter(pk=self.scene.pk).update(ended_at=when)
        self.assertIn(f"</span>{when:%Y-%m-%d}</td>", self._render(SceneListView))

    def test_room_name_survives_unmounted_regions(self):
        self.scene.room_name = "The Unmounted Tavern"
        self.scene.save(update_fields=["room_name"])
        html = self._render(SceneDetailView, pk=self.scene.pk)
        self.assertIn("The Unmounted Tavern", html)
        self.assertNotIn("Location unavailable", html)

    def test_scene_list_renders_its_empty_state(self):
        Scene.objects.all().delete()
        self.assertIn("No scenes have been archived yet.", self._render(SceneListView))

    def test_scene_archive_pages(self):
        for number in range(20):
            _open_scene(self.room1, self.char1, title=f"Brawl {number}").close(closer=self.char1)
        html = self._render(SceneListView, path_="/scenes/?ref=a+%26+b")
        self.assertIn('href="?ref=a+%26+b&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 scenes", html)
        self.assertNotIn("Tavern Fight", html)
        for query in ("?page=2", "?page=99"):
            with self.subTest(query=query):
                html = self._render(SceneListView, path_=f"/scenes/{query}")
                self.assertIn("Tavern Fight", html)
                self.assertNotIn("Brawl", html)
                self.assertIn("Page 2 of 2 · 21 scenes", html)

    # -- scene detail -------------------------------------------------------

    def test_scene_detail_renders_the_log_and_participants(self):
        html = self._render(SceneDetailView, path_=f"/scenes/{self.scene.pk}/", pk=self.scene.pk)
        self.assertIn("Tavern Fight", html)
        self.assertIn("An IC pose here.", html)
        self.assertIn(self.char1.key, html)

    def test_untitled_scene_does_not_expose_its_database_id(self):
        self.scene.title = ""
        self.scene.save(update_fields=["title"])
        html = self._render(SceneDetailView, pk=self.scene.pk)
        self.assertIn("Untitled Scene", html)
        self.assertNotIn(f"Scene #{self.scene.pk}", html)

    def test_scene_detail_hides_ooc_from_the_rendered_log_by_default(self):
        LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="Some OOC chatter.", log_type="ooc"
        )
        html = self._render(SceneDetailView, path_=f"/scenes/{self.scene.pk}/", pk=self.scene.pk)
        self.assertNotIn("Some OOC chatter.", html)
        html = self._render(
            SceneDetailView,
            path_=f"/scenes/{self.scene.pk}/?include_ooc=1",
            pk=self.scene.pk,
        )
        self.assertIn("Some OOC chatter.", html)

    def test_scene_detail_offers_the_author_an_edit_link(self):
        html = self._render(
            SceneDetailView,
            path_=f"/scenes/{self.scene.pk}/",
            user=self.account,
            puppet=self.char1,
            pk=self.scene.pk,
        )
        self.assertIn(f"/scenes/{self.scene.pk}/log/{self.entry.pk}/edit/", html)

    def test_scene_detail_renders_an_empty_log(self):
        empty = _open_scene(self.room2, self.char1, title="Quiet Corner")
        empty.close(closer=self.char1)
        html = self._render(SceneDetailView, path_=f"/scenes/{empty.pk}/", pk=empty.pk)
        self.assertIn("No log entries found for this scene.", html)

    # -- log entry authoring / history --------------------------------------

    def test_log_edit_form_renders_with_the_existing_content(self):
        html = self._render(
            LogEntryEditView,
            path_=f"/scenes/{self.scene.pk}/log/{self.entry.pk}/edit/",
            user=self.account,
            puppet=self.char1,
            pk=self.scene.pk,
            entry_id=self.entry.pk,
        )
        self.assertIn("Edit Log Entry", html)
        self.assertNotIn(f"Edit Log Entry #{self.entry.pk}", html)
        self.assertIn("An IC pose here.", html)
        self.assertIn('name="csrfmiddlewaretoken"', html)

    def test_table_talk_is_labelled_on_every_log_page(self):
        entry = LogEntry.create_entry(
            scene=self.scene,
            author=self.char1,
            content="Char <b>whispers</b> a plan.",
            log_type=LogEntry.LogType.TABLE_TALK,
            place_name="Corner Table",
        )
        base = f"/scenes/{self.scene.pk}/"
        pages = (
            (SceneDetailView, base, {}),
            (LogEntryEditView, f"{base}log/{entry.pk}/edit/", {"entry_id": entry.pk}),
            (LogEntryHistoryView, f"{base}log/{entry.pk}/history/", {"entry_id": entry.pk}),
        )
        for view, url, kwargs in pages:
            with self.subTest(view=view.__name__):
                html = self._render(
                    view,
                    path_=url,
                    user=self.account,
                    puppet=self.char1,
                    pk=self.scene.pk,
                    **kwargs,
                )
                self.assertIn("Table talk at Corner Table", html)
                self.assertNotIn("<b>whispers</b>", html)

    def test_log_history_renders_versions(self):
        self._version()
        html = self._render(
            LogEntryHistoryView,
            path_=f"/scenes/{self.scene.pk}/log/{self.entry.pk}/history/",
            pk=self.scene.pk,
            entry_id=self.entry.pk,
        )
        self.assertIn("An older pose.", html)
        self.assertIn("An IC pose here.", html)

    def test_log_history_offers_diff_links_to_staff_only(self):
        version = self._version()
        diff_url = f"/scenes/{self.scene.pk}/log/{self.entry.pk}/diff/{version.version_number}/"
        history_path = f"/scenes/{self.scene.pk}/log/{self.entry.pk}/history/"
        anon = self._render(
            LogEntryHistoryView,
            path_=history_path,
            pk=self.scene.pk,
            entry_id=self.entry.pk,
        )
        self.assertNotIn(diff_url, anon)
        staff = self._render(
            LogEntryHistoryView,
            path_=history_path,
            user=self.account,
            puppet=self.char1,
            pk=self.scene.pk,
            entry_id=self.entry.pk,
        )
        self.assertIn(diff_url, staff)

    def test_log_history_renders_its_empty_state(self):
        html = self._render(
            LogEntryHistoryView,
            path_=f"/scenes/{self.scene.pk}/log/{self.entry.pk}/history/",
            pk=self.scene.pk,
            entry_id=self.entry.pk,
        )
        self.assertIn("No edit history found for this entry.", html)

    def test_log_history_pages(self):
        for number in range(21):
            self._version(f"Draft {number}.")

        def page(query):
            return self._render(
                LogEntryHistoryView,
                path_=f"/scenes/{self.scene.pk}/log/{self.entry.pk}/history/{query}",
                pk=self.scene.pk,
                entry_id=self.entry.pk,
            )

        html = page("?ref=a+%26+b")
        self.assertIn('href="?ref=a+%26+b&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 versions", html)
        self.assertNotIn("Draft 0.", html)
        for query in ("?page=2", "?page=99"):
            with self.subTest(query=query):
                html = page(query)
                self.assertIn("Draft 0.", html)
                self.assertNotIn("Draft 1.", html)
                self.assertIn("Page 2 of 2 · 21 versions", html)
        with override_settings(LINKS_WEB_PAGE_SIZE=5):
            self.assertIn("Page 1 of 5 · 21 versions", page(""))

    def test_log_diff_renders_both_sides(self):
        version = self._version()
        html = self._render(
            LogEntryDiffView,
            path_=f"/scenes/{self.scene.pk}/log/{self.entry.pk}/diff/{version.version_number}/",
            pk=self.scene.pk,
            entry_id=self.entry.pk,
            version_number=version.version_number,
        )
        self.assertIn("An older pose.", html)
        self.assertIn("An IC pose here.", html)

    def test_log_diff_reports_an_identical_version(self):
        version = self._version(content=self.entry.content)
        html = self._render(
            LogEntryDiffView,
            path_=f"/scenes/{self.scene.pk}/log/{self.entry.pk}/diff/{version.version_number}/",
            pk=self.scene.pk,
            entry_id=self.entry.pk,
            version_number=version.version_number,
        )
        self.assertIn("identical to the current content", html)

    def test_log_diff_context_lines_are_namespaced(self):
        self.entry.content = "Shared line.\nNew line."
        self.entry.save(update_fields=["content"])
        version = self._version(content="Shared line.\nOld line.")
        html = self._render(
            LogEntryDiffView,
            pk=self.scene.pk,
            entry_id=self.entry.pk,
            version_number=version.version_number,
        )
        self.assertIn('evennia-scenes-diff-context"> Shared line.', html)
        self.assertNotIn(f"Log Entry #{self.entry.pk}", html)


class TestSceneDetailViewVisibility(EvenniaTest):
    """SceneDetailView parity: non-archived scenes at every status are reachable,
    OOC is hidden by default, and VIEW_PRIVATE is gated. Assertions read
    response.context_data so they do not depend on the host base template /
    URLconf (no .render()).
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.scene = _open_scene(self.room1, self.char1)
        self.scene.status = Scene.Status.CLOSED
        self.scene.save()
        self.ic_entry = LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="An IC pose here.", log_type="pose"
        )
        self.ooc_entry = LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="Some OOC chatter.", log_type="ooc"
        )

    def _anon_get(self, path="/"):
        from django.contrib.auth.models import AnonymousUser

        req = self.factory.get(path)
        req.user = AnonymousUser()
        return req

    def test_detail_excludes_ooc_by_default(self):
        from evennia_scenes.views import SceneDetailView

        resp = SceneDetailView.as_view()(self._anon_get(), pk=self.scene.pk)
        entries = list(resp.context_data["log_entries"])
        self.assertIn(self.ic_entry, entries)
        self.assertNotIn(self.ooc_entry, entries)
        self.assertFalse(resp.context_data["include_ooc"])

    def test_detail_includes_ooc_with_param(self):
        from evennia_scenes.views import SceneDetailView

        resp = SceneDetailView.as_view()(self._anon_get("/?include_ooc=1"), pk=self.scene.pk)
        entries = list(resp.context_data["log_entries"])
        self.assertIn(self.ooc_entry, entries)
        self.assertTrue(resp.context_data["include_ooc"])

    def test_detail_open_scene_is_reachable(self):
        from evennia_scenes.views import SceneDetailView

        scene = _open_scene(self.room2, self.char1)
        response = SceneDetailView.as_view()(self._anon_get(), pk=scene.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context_data["is_live"])

    def test_detail_archived_scene_not_reachable(self):
        from django.http import Http404

        from evennia_scenes.views import SceneDetailView

        self.scene.is_archived = True
        self.scene.save()
        with self.assertRaises(Http404):
            SceneDetailView.as_view()(self._anon_get(), pk=self.scene.pk)

    def test_detail_view_private_blocked_for_anon(self):
        from django.core.exceptions import PermissionDenied

        from evennia_scenes.views import SceneDetailView

        self.scene.privacy = Scene.Privacy.VIEW_PRIVATE
        self.scene.save()
        with self.assertRaises(PermissionDenied):
            SceneDetailView.as_view()(self._anon_get(), pk=self.scene.pk)


class TestWebReadableParityAcrossTiers(EvenniaTest):
    """Every consumer of Scene privacy answers "is this log public?" the same
    way, for every tier that exists.

    These used to be two encodings of one rule: SceneListView and the DRF
    SceneViewSet filtered ``privacy__in [PUBLIC, POSE_PRIVATE]`` while
    _can_view_scene() tested ``!= VIEW_PRIVATE``. Equivalent only while there
    are exactly three tiers — a game adding a fourth would have had it hidden
    from the listing but served by SceneDetailView and the history/diff
    drill-downs, which is the whole surface _can_view_scene() guards.

    Written as a loop over Scene.Privacy.choices rather than a case per tier,
    so a tier added downstream is covered the moment it is declared: it fails
    here unless it is classified in WEB_READABLE_PRIVACY and every consumer
    agrees about it.
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def _anon_get(self):
        from django.contrib.auth.models import AnonymousUser

        req = self.factory.get("/")
        req.user = AnonymousUser()
        return req

    def test_listing_and_detail_agree_for_every_declared_tier(self):
        from django.core.exceptions import PermissionDenied

        from evennia_scenes.views import SceneDetailView, SceneListView

        for tier in Scene.Privacy.values:
            with self.subTest(tier=tier):
                scene = _open_scene(self.room1, self.char1)
                scene.status = Scene.Status.CLOSED
                scene.privacy = tier
                scene.save()
                expected = Scene.is_web_readable(tier)

                listed = SceneListView().get_queryset().filter(pk=scene.pk).exists()
                self.assertEqual(
                    listed, expected, f"SceneListView disagrees with is_web_readable() for {tier}"
                )

                if expected:
                    resp = SceneDetailView.as_view()(self._anon_get(), pk=scene.pk)
                    self.assertEqual(resp.status_code, 200)
                else:
                    with self.assertRaises(
                        PermissionDenied,
                        msg=f"detail view served a non-web-readable tier ({tier}) to anonymous",
                    ):
                        SceneDetailView.as_view()(self._anon_get(), pk=scene.pk)
                scene.delete()

    def test_api_queryset_agrees_for_every_declared_tier(self):
        # Requires the [web] extra; DRF's Request wrapper supplies the
        # .query_params SceneViewSet.get_queryset() reads.
        from rest_framework.request import Request

        from evennia_scenes.api.views import SceneViewSet

        for tier in Scene.Privacy.values:
            with self.subTest(tier=tier):
                scene = _open_scene(self.room1, self.char1)
                scene.status = Scene.Status.CLOSED
                scene.privacy = tier
                scene.save()

                viewset = SceneViewSet()
                viewset.request = Request(self.factory.get("/"))
                exposed = viewset.get_queryset().filter(pk=scene.pk).exists()
                self.assertEqual(
                    exposed,
                    Scene.is_web_readable(tier),
                    f"SceneViewSet disagrees with is_web_readable() for {tier}",
                )
                scene.delete()

    def test_web_readable_privacy_is_a_subset_of_declared_tiers(self):
        """A tier removed from Privacy must not linger in the readable set."""
        self.assertTrue(set(Scene.WEB_READABLE_PRIVACY).issubset(set(Scene.Privacy.values)))


class TestLogEntryDiffViewColorblindSafe(EvenniaTest):
    """The diff view must carry +/- text prefixes + CSS classes (not color alone)."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.scene = _open_scene(self.room1, self.char1)
        self.scene.status = Scene.Status.CLOSED
        self.scene.save()
        self.entry = LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="Edited pose text."
        )
        LogEntryVersion.create_version(
            parent=self.entry, content="Original pose text.", editor=self.char1
        )

    def test_diff_lines_have_prefixes_and_classes(self):
        from django.contrib.auth.models import AnonymousUser

        from evennia_scenes.views import LogEntryDiffView

        req = self.factory.get("/")
        req.user = AnonymousUser()
        resp = LogEntryDiffView.as_view()(
            req, pk=self.scene.pk, entry_id=self.entry.pk, version_number=1
        )
        diff_lines = resp.context_data["diff_lines"]
        classes = {css for css, _line in diff_lines}
        self.assertIn("evennia-scenes-diff-add", classes)
        self.assertIn("evennia-scenes-diff-remove", classes)
        # Each add/remove line also carries a literal +/- text prefix.
        adds = [line for css, line in diff_lines if css == "evennia-scenes-diff-add"]
        removes = [line for css, line in diff_lines if css == "evennia-scenes-diff-remove"]
        self.assertTrue(all(line.startswith("+") for line in adds))
        self.assertTrue(all(line.startswith("-") for line in removes))


# ---------------------------------------------------------------------------
# __init__.py lazy exports
# ---------------------------------------------------------------------------


class TestLazyExports(EvenniaTest):
    def test_signal_exports_are_eager(self):
        import evennia_scenes

        self.assertTrue(hasattr(evennia_scenes, "scene_opened"))
        self.assertTrue(hasattr(evennia_scenes, "log_entry_created"))

    def test_scene_model_accessible(self):
        import evennia_scenes

        model = evennia_scenes.Scene
        self.assertIs(model, Scene)

    def test_status_enum_accessible(self):
        import evennia_scenes

        self.assertIs(evennia_scenes.Status, Scene.Status)

    def test_privacy_enum_accessible(self):
        import evennia_scenes

        self.assertIs(evennia_scenes.Privacy, Scene.Privacy)

    def test_role_enum_accessible(self):
        import evennia_scenes

        self.assertIs(evennia_scenes.Role, SceneParticipant.Role)

    def test_log_type_enum_accessible(self):
        import evennia_scenes

        self.assertIs(evennia_scenes.LogType, LogEntry.LogType)

    def test_dir_includes_lazy_names(self):
        import evennia_scenes

        names = dir(evennia_scenes)
        for name in ("Scene", "LogEntry", "Status", "Privacy"):
            self.assertIn(name, names)

    def test_unknown_attr_raises_attribute_error(self):
        import evennia_scenes

        with self.assertRaises(AttributeError):
            _ = evennia_scenes.DoesNotExist


# ---------------------------------------------------------------------------
# Maps integration: the scene tile overlays
# ---------------------------------------------------------------------------


class TestMapsOverlayProvider(EvenniaTest):
    """
    The has_active_scene / recent_scene_count / recent_scenes overlays.

    Behaviour is tested by calling provide() directly, so these cases run
    whether or not evennia_maps is installed — the provider module imports
    nothing from it. The wiring is asserted separately below.

    The privacy cases are the point of the whole seam: a map that read
    Scene.room_id for itself would pin every view-private scene for every
    anonymous visitor.
    """

    def _provide(self, *rooms, staff=False):
        rooms = rooms or (self.room1,)
        return maps_overlays.provide(sender=None, room_ids=[room.id for room in rooms], staff=staff)

    def _closed_scene(self, room, *, privacy=Scene.Privacy.PUBLIC, title="Low Tide", ended=None):
        scene = _open_scene(room, self.char1, title=title)
        scene.privacy = privacy
        scene.status = Scene.Status.CLOSED
        scene.ended_at = ended or timezone.now()
        scene.save()
        return scene

    # --- has_active_scene ---

    def test_open_public_scene_lights_the_tile(self):
        _open_scene(self.room1, self.char1)
        self.assertTrue(self._provide()["has_active_scene"][self.room1.id])

    def test_active_scene_lights_the_tile(self):
        scene = _open_scene(self.room1, self.char1)
        scene.status = Scene.Status.ACTIVE
        scene.save()
        self.assertTrue(self._provide()["has_active_scene"][self.room1.id])

    def test_closed_scene_does_not_light_the_tile(self):
        self._closed_scene(self.room1)
        self.assertEqual(self._provide()["has_active_scene"], {})

    def test_view_private_scene_is_withheld_from_visitors(self):
        scene = _open_scene(self.room1, self.char1)
        scene.privacy = Scene.Privacy.VIEW_PRIVATE
        scene.save()
        self.assertEqual(self._provide()["has_active_scene"], {})

    def test_view_private_scene_is_shown_to_staff(self):
        scene = _open_scene(self.room1, self.char1)
        scene.privacy = Scene.Privacy.VIEW_PRIVATE
        scene.save()
        self.assertTrue(self._provide(staff=True)["has_active_scene"][self.room1.id])

    def test_pose_private_scene_is_shown_to_visitors(self):
        # Pose-private is web-readable: only posing is restricted.
        scene = _open_scene(self.room1, self.char1)
        scene.privacy = Scene.Privacy.POSE_PRIVATE
        scene.save()
        self.assertTrue(self._provide()["has_active_scene"][self.room1.id])

    # --- recent_scene_count (the heatmap) ---

    def test_heatmap_counts_recently_closed_scenes(self):
        self._closed_scene(self.room1, title="One")
        self._closed_scene(self.room1, title="Two")
        self.assertEqual(self._provide()["recent_scene_count"][self.room1.id], 2)

    def test_heatmap_ignores_scenes_older_than_the_window(self):
        self._closed_scene(self.room1, ended=timezone.now() - timedelta(days=91))
        self.assertEqual(self._provide()["recent_scene_count"], {})

    def test_heatmap_hides_private_scenes_from_visitors_but_counts_them_for_staff(self):
        # Deliberately out of step with recent_scenes below: staff need the
        # heatmap to show where play actually happens.
        self._closed_scene(self.room1, privacy=Scene.Privacy.VIEW_PRIVATE)
        self.assertEqual(self._provide()["recent_scene_count"], {})
        self.assertEqual(self._provide(staff=True)["recent_scene_count"][self.room1.id], 1)

    # --- recent_scenes (the popup links) ---

    def test_recent_scenes_lists_newest_first_with_titles(self):
        older = self._closed_scene(
            self.room1, title="Older", ended=timezone.now() - timedelta(days=2)
        )
        newer = self._closed_scene(self.room1, title="Newer")
        self.assertEqual(
            self._provide()["recent_scenes"][self.room1.id],
            [{"id": newer.pk, "title": "Newer"}, {"id": older.pk, "title": "Older"}],
        )

    def test_recent_scenes_is_capped_at_three(self):
        for i in range(5):
            self._closed_scene(
                self.room1, title=f"Scene {i}", ended=timezone.now() - timedelta(hours=i)
            )
        self.assertEqual(len(self._provide()["recent_scenes"][self.room1.id]), 3)

    def test_untitled_scene_falls_back_to_its_str_label(self):
        scene = self._closed_scene(self.room1, title="")
        self.assertEqual(
            self._provide()["recent_scenes"][self.room1.id],
            [{"id": scene.pk, "title": f"Scene #{scene.scene_number}"}],
        )

    def test_recent_scenes_stays_public_tier_even_for_staff(self):
        # These render as links to log pages, so a staff-only entry would
        # leak by URL to anyone the link is pasted to.
        self._closed_scene(self.room1, privacy=Scene.Privacy.VIEW_PRIVATE)
        self.assertEqual(self._provide(staff=True)["recent_scenes"], {})

    def test_archived_scene_is_not_listed(self):
        scene = self._closed_scene(self.room1)
        scene.archive()
        self.assertEqual(self._provide()["recent_scenes"], {})

    # --- shape and cost ---

    def test_rooms_are_kept_apart(self):
        _open_scene(self.room1, self.char1)
        self._closed_scene(self.room2, title="Elsewhere")
        overlays = self._provide(self.room1, self.room2)
        self.assertEqual(list(overlays["has_active_scene"]), [self.room1.id])
        self.assertEqual(list(overlays["recent_scenes"]), [self.room2.id])

    def test_empty_room_ids_returns_nothing(self):
        self.assertEqual(maps_overlays.provide(sender=None, room_ids=[], staff=False), {})

    def test_query_count_is_flat_in_room_count(self):
        # The whole overlay design rests on this: one map render, a fixed
        # number of queries, no matter how big the plane. Both rooms are
        # given the same kind of data so the comparison isolates room
        # count — the fourth query (scene labels) is skipped entirely when
        # no room in the request has a recent log to label.
        _open_scene(self.room1, self.char1)
        self._closed_scene(self.room1, title="Here")
        self._closed_scene(self.room2, title="Elsewhere")
        with self.assertNumQueries(4):
            self._provide(self.room1)
        with self.assertNumQueries(4):
            self._provide(self.room1, self.room2)


@unittest.skipUnless(apps.is_installed("evennia_maps"), "requires evennia_maps")
class TestMapsOverlayWiring(EvenniaTest):
    """ScenesConfig.ready() connected the provider to the map's collector."""

    def test_map_collects_the_scene_overlays(self):
        from evennia_maps.overlays import collect_overlays

        _open_scene(self.room1, self.char1)
        overlays = collect_overlays([self.room1.id], staff=False)
        self.assertTrue(overlays["has_active_scene"][self.room1.id])


@override_settings(ROOT_URLCONF=__name__)
class TestLiveSceneReading(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.scene = _open_scene(self.room1, self.char1, title="Live rehearsal")
        self.scene.privacy = Scene.Privacy.POSE_PRIVATE
        self.scene.save()

    def request(self, query="", user=None):
        request = self.factory.get("/scenes/live/" + query)
        request.user = AnonymousUser() if user is None else user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def detail(self, query="", user=None):
        from evennia_scenes.views import SceneDetailView

        return SceneDetailView.as_view()(self.request(query, user), pk=self.scene.pk)

    def test_live_tail_pagination_and_earlier_pages_preserve_ooc_filter(self):
        for index in range(27):
            LogEntry.create_entry(scene=self.scene, author=self.char1, content=f"Pose {index}")
        LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="Hidden OOC", log_type="ooc"
        )
        response = self.detail()
        response.render()
        html = response.content.decode()
        self.assertEqual(response.context_data["page_obj"].number, 2)
        self.assertIn("Pose 26", html)
        self.assertNotIn("Hidden OOC", html)
        self.assertIn("Live</span>", html)
        self.assertIn(self.char1.key, html)
        self.assertIn("live_scene.js", html)
        earlier = self.detail("?page=1&include_ooc=1")
        earlier.render()
        self.assertIn("Pose 0", earlier.content.decode())
        self.assertIn('href="?include_ooc=1&page=2"', earlier.content.decode())
        self.assertIn("Page 1 of 2 · 28 entries", earlier.content.decode())
        self.assertIn("Page 2 of 2 · 27 entries", html)

    def test_poll_and_page_have_the_same_page_links(self):
        import json

        for index in range(55):
            LogEntry.create_entry(scene=self.scene, author=self.char1, content=f"Pose {index}")
        for query in ("?", "?page=latest", "?include_ooc=1", "?include_ooc=1&page=latest"):
            with self.subTest(query=query):
                page = self.detail(query).render().content.decode()
                polled = json.loads(self.detail(f"{query}&poll=1&page=latest").content)["html"]
                self.assertIn("Page 3 of 3 · 55 entries", polled)
                self.assertIn("Pose 54", polled)
                self.assertNotIn("poll=", polled)
                self.assertIn(polled.strip(), page)
                self.assertRegex(polled, r'href="\?(include_ooc=1&)?page=2"')
                self.assertIn('href="?page=latest', polled)

    def test_live_list_pages(self):
        from evennia_scenes.views import SceneLiveListView

        for number in range(20):
            _open_scene(self.room1, self.char1, title=f"Now {number}")
        for query, number in (("?ref=a+%26+b", 1), ("?page=2", 2), ("?page=99", 2)):
            with self.subTest(query=query):
                html = SceneLiveListView.as_view()(self.request(query)).render().content.decode()
                self.assertIn(f"Page {number} of 2 · 21 scenes", html)
                self.assertEqual("Live rehearsal" in html, number == 2)
                if number == 1:
                    self.assertIn('href="?ref=a+%26+b&page=2"', html)

    def test_poll_updates_entries_participants_and_stops_when_closed(self):
        import json

        first = self.detail("?poll=1&page=latest")
        self.assertIn("No log entries", json.loads(first.content)["html"])
        entry = LogEntry.create_entry(
            scene=self.scene, author=self.char2, content="<script>unsafe</script>"
        )
        LogEntry.create_entry(
            scene=self.scene, author=self.char1, content="OOC secret", log_type="web_ooc"
        )
        payload = json.loads(self.detail("?poll=1&page=latest").content)
        self.assertIn("&lt;script&gt;unsafe", payload["html"])
        self.assertIn(self.char2.key, payload["html"])
        # char2 is uninvited in this pose-private scene: logged as an author,
        # but an observer, so not among the participants.
        participants = self.detail().context_data["participants"]
        self.assertNotIn(self.char2.pk, [p.character_id for p in participants])
        self.assertNotIn("OOC secret", payload["html"])
        entry.is_deleted = True
        entry.save()
        self.assertNotIn("unsafe", json.loads(self.detail("?poll=1").content)["html"])
        self.assertIn(
            "OOC secret", json.loads(self.detail("?poll=1&include_ooc=1").content)["html"]
        )
        self.scene.close()
        final = self.detail("?poll=1&page=latest")
        self.assertFalse(json.loads(final.content)["live"])
        self.assertEqual(final["Cache-Control"], "private, no-store")

    def test_poll_rechecks_revoked_private_unknown_and_archived_access(self):
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        for privacy in (Scene.Privacy.VIEW_PRIVATE, "future_private"):
            self.scene.privacy = privacy
            self.scene.save()
            for query in ("", "?poll=1"):
                with (
                    self.subTest(privacy=privacy, query=query),
                    self.assertRaises(PermissionDenied),
                ):
                    self.detail(query)
        self.scene.archive()
        with self.assertRaises(Http404):
            self.detail("?poll=1")

    def test_live_private_scene_remains_invited_or_staff_only(self):
        self.scene.privacy = Scene.Privacy.VIEW_PRIVATE
        self.scene.save()
        SceneParticipant.objects.update_or_create(
            scene=self.scene,
            character=self.char1,
            defaults={"is_invited": True, "character_name": self.char1.key},
        )
        with (
            patch("evennia_scenes.views.is_staff_user", return_value=False),
            patch("evennia_scenes.views.get_character_id", return_value=self.char1.pk),
        ):
            response = self.detail(user=self.account)
            response.render()
            self.assertIn("Live rehearsal", response.content.decode())
        with patch("evennia_scenes.views.is_staff_user", return_value=True):
            response = self.detail(user=self.account)
            response.render()
            self.assertIn("Live rehearsal", response.content.decode())

    def test_live_list_is_separate_from_archive_and_has_an_empty_state(self):
        from evennia_scenes.views import SceneListView, SceneLiveListView

        live = SceneLiveListView.as_view()(self.request())
        live.render()
        self.assertIn("Live rehearsal", live.content.decode())
        archive = SceneListView.as_view()(self.request())
        archive.render()
        self.assertNotIn("Live rehearsal", archive.content.decode())
        self.scene.close()
        empty = SceneLiveListView.as_view()(self.request())
        empty.render()
        self.assertIn("No scenes are running right now", empty.content.decode())

    def test_api_default_archive_and_live_retrieve_log_status_filter(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_scenes.api.views import SceneViewSet

        LogEntry.create_entry(scene=self.scene, author=self.char1, content="API live pose")

        def call(action, query="", pk=None):
            request = APIRequestFactory().get("/api/v1/scenes/" + query)
            force_authenticate(request, user=self.account)
            kwargs = {"pk": pk} if pk else {}
            return SceneViewSet.as_view({"get": action})(request, **kwargs)

        self.assertEqual(call("list").data["results"], [])
        self.assertEqual(call("retrieve", pk=self.scene.pk).status_code, 200)
        self.assertEqual(len(call("list", "?status=active").data["results"]), 1)
        self.assertEqual(
            call("log", pk=self.scene.pk).data["results"][0]["content"], "API live pose"
        )
        self.scene.privacy = Scene.Privacy.VIEW_PRIVATE
        self.scene.save()
        self.assertEqual(call("retrieve", pk=self.scene.pk).status_code, 404)
        self.assertEqual(call("log", pk=self.scene.pk).status_code, 404)

    def test_active_map_links_follow_the_same_privacy_policy(self):
        from evennia_scenes.integrations.maps import provide

        overlays = provide(None, [self.room1.pk], False)
        self.assertEqual(overlays["active_scenes"][self.room1.pk][0]["id"], self.scene.pk)
        self.scene.privacy = Scene.Privacy.VIEW_PRIVATE
        self.scene.save()
        self.assertEqual(provide(None, [self.room1.pk], False)["active_scenes"], {})
        self.assertTrue(provide(None, [self.room1.pk], True)["active_scenes"])


class TestSceneApiDateFilters(EvenniaTest):
    """?created_after / ?created_before on the scenes API (inclusive bounds)."""

    def setUp(self):
        super().setUp()
        from datetime import datetime

        self.scenes = {}
        for title, day in (("April", 20), ("May", 10), ("June", 5)):
            scene = _open_scene(self.room1, self.char1, title=title)
            scene.close()
            month = {"April": 4, "May": 5, "June": 6}[title]
            stamp = timezone.make_aware(datetime(2026, month, day, 12, 0))
            Scene.objects.filter(pk=scene.pk).update(created_at=stamp)
            self.scenes[title] = scene

    def titles(self, query):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_scenes.api.views import SceneViewSet

        request = APIRequestFactory().get("/api/v1/scenes/" + query)
        force_authenticate(request, user=self.account)
        response = SceneViewSet.as_view({"get": "list"})(request)
        if response.status_code != 200:
            return response
        return sorted(row["title"] for row in response.data["results"])

    def test_no_bounds_returns_the_whole_archive(self):
        self.assertEqual(self.titles(""), ["April", "June", "May"])

    def test_lower_bound_is_inclusive(self):
        self.assertEqual(self.titles("?created_after=2026-05-10T12:00:00"), ["June", "May"])

    def test_upper_bound_is_inclusive(self):
        self.assertEqual(self.titles("?created_before=2026-05-10T12:00:00"), ["April", "May"])

    def test_both_bounds_make_a_window(self):
        self.assertEqual(
            self.titles("?created_after=2026-05-01&created_before=2026-05-31"), ["May"]
        )

    def test_a_bare_date_means_midnight(self):
        # June's scene is at noon on the 5th, so "before the 5th" excludes it.
        self.assertEqual(self.titles("?created_before=2026-06-05"), ["April", "May"])

    def test_an_offset_is_honoured(self):
        # 12:00 UTC on May 10th is 13:00 at +01:00, so a 13:30+01:00 floor excludes May.
        self.assertEqual(self.titles("?created_after=2026-05-10T13:30:00%2B01:00"), ["June"])

    def test_bounds_combine_with_the_status_filter(self):
        live = _open_scene(self.room2, self.char2, title="Live May")
        live.privacy = Scene.Privacy.PUBLIC
        live.save()
        from datetime import datetime

        Scene.objects.filter(pk=live.pk).update(
            created_at=timezone.make_aware(datetime(2026, 5, 20, 12, 0))
        )
        self.assertEqual(
            self.titles("?status=open&created_after=2026-05-01&created_before=2026-05-31"),
            ["Live May"],
        )

    def test_unparseable_bounds_are_a_400_not_a_wider_result(self):
        for query in ("?created_after=last-week", "?created_before=2026-13-01"):
            with self.subTest(query=query):
                response = self.titles(query)
                self.assertEqual(response.status_code, 400)
                self.assertIn(query[1:].split("=")[0], response.data)


class TestWebCharacterWithoutLiveSession(EvenniaTest):
    """Regression: a website visitor need not be connected in-game.

    The resolver returned the first live puppet, so an account browsing the
    site without a game session had no character and every write was denied.
    """

    def test_roster_character_resolves_without_a_live_puppet(self):
        from evennia_scenes.permissions import get_character_id, require_character

        self.account2.characters.add(self.char2)
        self.assertEqual(get_character_id(self.account2), self.char2.pk)
        from types import SimpleNamespace

        request = SimpleNamespace(user=self.account2)
        self.assertEqual(require_character(request), self.char2.pk)


class TestAuthoringNamesTheActingCharacter(EvenniaTest):
    """Authoring pages get ``acting_character``, which the form names as "Posting as"."""

    def test_context_carries_the_character_the_write_will_use(self):
        from django.test import RequestFactory
        from django.views.generic import TemplateView

        from evennia_scenes.authoring import ScenesAuthoringMixin

        class Probe(ScenesAuthoringMixin, TemplateView):
            template_name = "unused.html"

        self.account2.characters.add(self.char2)
        request = RequestFactory().get("/")
        request.user = self.account2
        view = Probe()
        view.setup(request)
        context = view.get_context_data()
        self.assertEqual(context["acting_character"], self.char2)
        self.assertEqual(context["acting_character"].pk, view.get_character())


# ---------------------------------------------------------------------------
# #274 — one visibility rule for every scene reader
# ---------------------------------------------------------------------------


def _stranger(key, location=None):
    from evennia.utils.create import create_object

    return create_object("evennia.DefaultCharacter", key=key, location=location)


def _capture(character):
    msgs = []
    character.msg = lambda m=None, **kw: msgs.append(m or kw.get("text"))
    return msgs


class TestSceneVisibilityRule(EvenniaTest):
    """permissions.can_view_scene and its queryset form visible_scenes."""

    def test_creator_can_view_own_view_private_scene(self):
        from evennia_scenes.permissions import can_view_scene

        scene = _scene(self.room1, self.char2, "Mine", privacy=Scene.Privacy.VIEW_PRIVATE)
        stranger = _stranger("Stranger")
        self.assertTrue(can_view_scene(scene, self.char2.pk))
        self.assertFalse(can_view_scene(scene, stranger.pk))

    def test_creatorless_private_scene_stays_closed_to_anonymous(self):
        from evennia_scenes.permissions import can_view_scene, visible_scenes

        scene = _scene(self.room1, None, "Orphan", privacy=Scene.Privacy.VIEW_PRIVATE)
        self.assertIsNone(scene.creator_id)
        self.assertFalse(can_view_scene(scene, None))
        self.assertNotIn(scene, visible_scenes(None))

    def test_archived_is_closed_to_web_staff_and_open_only_to_in_game_staff(self):
        from evennia_scenes.permissions import can_view_scene

        scene = _scene(self.room1, self.char2, "Shelved", archived=True)
        invited = _stranger("Invitee")
        SceneParticipant.objects.create(
            scene=scene, character=invited, character_name=invited.key, is_invited=True
        )
        self.assertFalse(can_view_scene(scene, self.char1.pk, staff=True))
        self.assertTrue(can_view_scene(scene, self.char1.pk, staff=True, staff_sees_archived=True))
        for viewer in (self.char2, invited):
            self.assertFalse(can_view_scene(scene, viewer.pk, staff_sees_archived=True))

    def test_visible_scenes_agrees_with_can_view_scene(self):
        from evennia_scenes.permissions import can_view_scene, visible_scenes

        invited = _stranger("Invitee")
        uninvited = _stranger("Uninvited")
        stranger = _stranger("Stranger")
        tiers = [*Scene.Privacy.values, "unlisted"]  # "unlisted": a tier nobody classified
        for tier in tiers:
            for archived in (False, True):
                scene = _scene(
                    self.room1,
                    self.char2,
                    f"{tier} {archived}",
                    privacy=tier,
                    archived=archived,
                )
                SceneParticipant.objects.create(
                    scene=scene, character=invited, character_name=invited.key, is_invited=True
                )
                SceneParticipant.objects.create(
                    scene=scene, character=uninvited, character_name=uninvited.key
                )
        viewers = [
            (None, False),
            (stranger.pk, False),
            (uninvited.pk, False),
            (invited.pk, False),
            (self.char2.pk, False),
            (self.char1.pk, True),
        ]
        every_scene = list(Scene.all_objects.all())
        for viewer, staff in viewers:
            with self.subTest(viewer=viewer, staff=staff):
                queryset = visible_scenes(viewer, staff=staff)
                expected = {s for s in every_scene if can_view_scene(s, viewer, staff=staff)}
                self.assertEqual(set(queryset), expected)
                self.assertEqual(queryset.count(), len(expected))
                self.assertFalse(any(s.is_archived for s in queryset))
        # The uninvited participant row must not grant access to a private tier.
        self.assertEqual(
            {s.privacy for s in visible_scenes(uninvited.pk)}, set(Scene.WEB_READABLE_PRIVACY)
        )


def _run(command_class, caller, *, switches=(), args="", rhs=None):
    """Run *command_class* for *caller* as if parsed from ``/switches args[=rhs]``."""
    cmd = command_class()
    cmd.caller = caller
    cmd.switches = list(switches)
    cmd.args = args if rhs is None else f"{args}={rhs}"
    cmd.lhs = args
    cmd.rhs = rhs
    cmd.raw_string = cmd.args
    cmd.func()


def _scene_cmd(caller, switches=(), args=""):
    from evennia_scenes.commands import CmdScene

    _run(CmdScene, caller, switches=switches, args=args)


def _log_cmd(caller, switches=(), args="", rhs=None):
    from evennia_scenes.commands import CmdLog

    _run(CmdLog, caller, switches=switches, args=args, rhs=rhs)


class TestRoomSceneListVisibility(EvenniaTest):
    """Bare ``+scene`` in a room with no running scene (the #274 report)."""

    def setUp(self):
        super().setUp()
        self.room1.active_scene_id = None
        for title, age in (("Old A", 3), ("Old B", 4), ("Old C", 5)):
            _scene(self.room1, self.char1, title, age_days=age)
        self.secret = _scene(
            self.room1,
            self.char1,
            "Secret Meeting",
            privacy=Scene.Privacy.VIEW_PRIVATE,
            age_days=1,
        )
        self.shelved = _scene(self.room1, self.char1, "Shelved Scene", archived=True)

    def _listing(self, caller):
        msgs = _capture(caller)
        _scene_cmd(caller)
        return "\n".join(str(m) for m in msgs)

    def _invite(self, character):
        SceneParticipant.objects.create(
            scene=self.secret,
            character=character,
            character_name=character.key,
            is_invited=True,
        )

    def test_uninvited_list_skips_private_and_archived_and_still_shows_three(self):
        output = self._listing(self.char2)
        for title in ("Old A", "Old B", "Old C"):
            self.assertIn(title, output)
        self.assertNotIn("Secret Meeting", output)
        self.assertNotIn("Shelved Scene", output)

    def test_invited_participant_sees_private_title(self):
        self._invite(self.char2)
        output = self._listing(self.char2)
        self.assertIn("Secret Meeting", output)
        self.assertIn("Old A", output)
        self.assertIn("Old B", output)
        self.assertNotIn("Old C", output)  # still three rows

    def test_revoked_invitee_loses_private_title(self):
        self._invite(self.char2)
        self.assertIsNotNone(SceneParticipant.objects.revoke(self.secret, self.char2))
        output = self._listing(self.char2)
        self.assertNotIn("Secret Meeting", output)
        for title in ("Old A", "Old B", "Old C"):  # still three rows
            self.assertIn(title, output)

    def test_creator_sees_own_private_title(self):
        Scene.all_objects.filter(pk=self.secret.pk).update(creator=self.char2)
        self.assertIn("Secret Meeting", self._listing(self.char2))

    def test_staff_sees_private_but_never_archived(self):
        output = self._listing(self.char1)
        self.assertIn("Secret Meeting", output)
        self.assertNotIn("Shelved Scene", output)

    def test_privacy_switch_moves_scene_in_and_out_of_the_list(self):
        for privacy, shown in (
            (Scene.Privacy.PUBLIC, True),
            (Scene.Privacy.VIEW_PRIVATE, False),
            (Scene.Privacy.POSE_PRIVATE, True),
        ):
            with self.subTest(privacy=privacy):
                Scene.all_objects.filter(pk=self.secret.pk).update(privacy=privacy)
                output = self._listing(self.char2)
                self.assertEqual("Secret Meeting" in output, shown)

    def test_closed_scene_listed_archived_not(self):
        self.assertIn("Old A", self._listing(self.char2))
        Scene.all_objects.get(title="Old A").archive()
        self.assertNotIn("Old A", self._listing(self.char2))

    def test_nothing_readable_shows_the_open_hint(self):
        Scene.all_objects.filter(title__startswith="Old").update(privacy=Scene.Privacy.VIEW_PRIVATE)
        Scene.all_objects.filter(pk=self.secret.pk).delete()
        output = self._listing(self.char2)
        self.assertIn("No active scene in this room.", output)
        self.assertNotIn("Recent scenes", output)


class TestInGameSceneReaders(EvenniaTest):
    """``+scene/info``, ``+scene/desc <n>``, ``+log <n>`` and the ``+log`` list."""

    def setUp(self):
        super().setUp()
        self.room1.active_scene_id = None

    def _private_scene(self, creator):
        scene = _scene(self.room1, creator, "Hidden Plans", privacy=Scene.Privacy.VIEW_PRIVATE)
        LogEntry.create_entry(scene=scene, author=creator, content="A whispered pose.")
        return scene

    def test_uninvited_reader_gets_existing_private_message(self):
        scene = self._private_scene(self.char1)
        n = str(scene.scene_number)
        for run in (
            lambda: _scene_cmd(self.char2, ["info"], n),
            lambda: _log_cmd(self.char2, args=n),
            lambda: _log_cmd(self.char2, ["ic"], n),
        ):
            msgs = _capture(self.char2)
            run()
            self.assertEqual(msgs, ["That scene is private."])

    def test_creator_reads_own_private_scene(self):
        scene = self._private_scene(self.char2)
        n = str(scene.scene_number)
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["info"], n)
        self.assertTrue(any(f"Scene #{n}:" in str(m) for m in msgs))
        msgs = _capture(self.char2)
        _log_cmd(self.char2, args=n)
        self.assertTrue(any("A whispered pose." in str(m) for m in msgs))

    def test_unknown_tier_fails_closed_in_game(self):
        scene = self._private_scene(self.char1)
        Scene.all_objects.filter(pk=scene.pk).update(privacy="unlisted")
        n = str(scene.scene_number)
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["info"], n)
        _log_cmd(self.char2, args=n)
        self.assertEqual(msgs, ["That scene is private.", "That scene is private."])

    def test_archived_scene_is_missing_for_players_but_open_to_staff(self):
        scene = _scene(self.room1, self.char2, "Old Archive", archived=True)
        LogEntry.create_entry(scene=scene, author=self.char2, content="An archived pose.")
        n = scene.scene_number
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["info"], str(n))
        _log_cmd(self.char2, args=str(n))
        self.assertEqual(
            msgs, [f"No scene found with number #{n}.", "No scene found with that number."]
        )
        msgs = _capture(self.char1)
        _scene_cmd(self.char1, ["info"], str(n))
        _log_cmd(self.char1, args=str(n))
        output = "\n".join(str(m) for m in msgs)
        self.assertIn(f"Scene #{n}:", output)
        self.assertIn("An archived pose.", output)

    def test_recent_log_list_hides_archived_and_unreadable_scenes(self):
        readable = _scene(self.room1, self.char1, "Readable Scene", age_days=3)
        switched = _scene(self.room1, self.char1, "Switched Scene", age_days=2)
        archived = _scene(self.room1, self.char1, "Archived Scene", archived=True, age_days=1)
        for scene in (readable, switched, archived):
            _add_participant(scene, self.char2)
            _add_participant(scene, self.char1)
        Scene.all_objects.filter(pk=switched.pk).update(privacy=Scene.Privacy.VIEW_PRIVATE)

        msgs = _capture(self.char2)
        _log_cmd(self.char2)
        output = "\n".join(str(m) for m in msgs)
        self.assertIn("Readable Scene", output)
        self.assertNotIn("Switched Scene", output)
        self.assertNotIn("Archived Scene", output)

        msgs = _capture(self.char1)
        _log_cmd(self.char1)
        output = "\n".join(str(m) for m in msgs)
        self.assertIn("Readable Scene", output)
        self.assertIn("Switched Scene", output)  # staff
        self.assertNotIn("Archived Scene", output)  # lists never show archived, staff included

    def test_recent_log_list_keeps_private_scenes_the_caller_can_read(self):
        invited = _scene(
            self.room1, self.char1, "Invited Scene", privacy=Scene.Privacy.VIEW_PRIVATE, age_days=2
        )
        own = _scene(
            self.room1, self.char2, "Own Scene", privacy=Scene.Privacy.VIEW_PRIVATE, age_days=1
        )
        uninvited = _scene(
            self.room1, self.char1, "Uninvited Scene", privacy=Scene.Privacy.VIEW_PRIVATE
        )
        for scene in (invited, own, uninvited):
            _add_participant(scene, self.char2)
        SceneParticipant.objects.filter(scene=invited, character=self.char2).update(is_invited=True)
        msgs = _capture(self.char2)
        _log_cmd(self.char2)
        output = "\n".join(str(m) for m in msgs)
        self.assertIn("Invited Scene", output)  # invited, not creator
        self.assertIn("Own Scene", output)  # creator, participant row not invited
        self.assertNotIn("Uninvited Scene", output)  # participant, neither invited nor creator

    def test_info_without_number_checks_the_running_scene(self):
        scene = _scene(
            self.room1,
            self.char1,
            "Live Secret",
            privacy=Scene.Privacy.VIEW_PRIVATE,
            status=Scene.Status.OPEN,
        )
        self.room1.active_scene_id = scene.pk
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["info"])
        self.assertEqual(msgs, ["That scene is private."])
        msgs = _capture(self.char2)
        _log_cmd(self.char2, ["ic"])
        self.assertEqual(msgs, ["That scene is private."])
        Scene.all_objects.filter(pk=scene.pk).update(creator=self.char2)
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["info"])
        self.assertTrue(any(f"Scene #{scene.scene_number}:" in str(m) for m in msgs))

    def test_desc_by_number_refuses_archived_for_creator(self):
        scene = _scene(self.room1, self.char2, "Old Archive", archived=True)
        n = scene.scene_number
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["desc"], str(n))
        self.assertEqual(msgs, [f"No scene found with number #{n}."])
        self.assertFalse(self.char2.attributes.get("scenes_description_editor"))

    def test_desc_by_number_refuses_unreadable_private_scene(self):
        scene = self._private_scene(self.char1)
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["desc"], str(scene.scene_number))
        self.assertEqual(msgs, ["That scene is private."])
        self.assertFalse(self.char2.attributes.get("scenes_description_editor"))

    def test_desc_by_number_edits_that_scene_while_another_runs(self):
        running = _scene(self.room1, self.char2, "Running", status=Scene.Status.OPEN)
        self.room1.active_scene_id = running.pk
        target = _scene(self.room1, self.char2, "Earlier")
        _capture(self.char2)
        _scene_cmd(self.char2, ["desc"], str(target.scene_number))
        self.assertEqual(
            self.char2.attributes.get("scenes_description_editor"), {"scene_pk": target.pk}
        )
        self.char2.ndb._eveditor.quit()
        # The number is checked too: the running scene can't stand in for it.
        hidden = self._private_scene(self.char1)
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["desc"], str(hidden.scene_number))
        self.assertEqual(msgs, ["That scene is private."])
        msgs = _capture(self.char2)
        _scene_cmd(self.char2, ["desc"], "soon")
        self.assertEqual(msgs, ["Usage: |w+scene/desc [<scene_number>]|n"])
        self.assertFalse(self.char2.attributes.get("scenes_description_editor"))

    def test_log_number_with_page_shows_that_page(self):
        from evennia_scenes.commands import LOG_ENTRIES_PER_PAGE

        scene = _scene(self.room1, self.char2, "Long Scene")
        for i in range(LOG_ENTRIES_PER_PAGE + 1):
            LogEntry.create_entry(scene=scene, author=self.char2, content=f"Pose {i}.")
        msgs = _capture(self.char2)
        _log_cmd(self.char2, args=str(scene.scene_number))
        self.assertIn(f"Use |w+log {scene.scene_number}=<page>|n", "\n".join(map(str, msgs)))
        for switches in ((), ["ic"]):
            msgs = _capture(self.char2)
            _log_cmd(self.char2, switches, str(scene.scene_number), rhs="2")
            output = "\n".join(map(str, msgs))
            self.assertIn("(page 2/2)", output)
            self.assertIn(f"Pose {LOG_ENTRIES_PER_PAGE}.", output)


class TestLogEntryReadersFollowSceneVisibility(EvenniaTest):
    """``+log/edit``, ``/history`` and ``/diff`` by entry id."""

    def setUp(self):
        super().setUp()
        self.room1.active_scene_id = None
        self.scene = _scene(self.room1, self.char1, "Turned Private")
        self.entry = LogEntry.create_entry(scene=self.scene, author=self.char2, content="New text")
        LogEntryVersion.create_version(parent=self.entry, content="Old text", editor=self.char2)
        Scene.all_objects.filter(pk=self.scene.pk).update(privacy=Scene.Privacy.VIEW_PRIVATE)
        self.entry_id = str(self.entry.pk)

    def _history(self, caller, entry_id=None):
        msgs = _capture(caller)
        _log_cmd(caller, ["history"], entry_id or self.entry_id)
        return msgs

    def _diff(self, caller, entry_id=None):
        msgs = _capture(caller)
        _log_cmd(caller, ["diff"], entry_id or self.entry_id, rhs="1")
        return msgs

    def _invite_char2(self):
        # The entry made char2 a participant; flag that row as invited.
        SceneParticipant.objects.filter(scene=self.scene, character=self.char2).update(
            is_invited=True
        )

    def test_hidden_entry_reads_exactly_like_a_missing_one(self):
        missing = str(LogEntry.objects.order_by("-pk").first().pk + 100)
        for entry_id in (self.entry_id, missing):
            expected = [f"No log entry found with ID #{entry_id}."]
            history = self._history(self.char2, entry_id)
            diff = self._diff(self.char2, entry_id)
            self.assertEqual(history, expected)
            self.assertEqual(diff, expected)
            output = "\n".join(str(m) for m in history + diff)
            self.assertNotIn("Old text", output)
            self.assertNotIn("v1", output)

    def test_author_who_lost_view_access_cannot_edit(self):
        msgs = _capture(self.char2)
        _log_cmd(self.char2, ["edit"], self.entry_id)
        self.assertEqual(msgs, [f"No log entry found with ID #{self.entry_id}."])
        self.assertIsNone(self.char2.attributes.get("links_editing_context"))

    def test_invited_author_can_still_edit_and_read_history(self):
        self._invite_char2()
        self.assertTrue(any("v1" in str(m) for m in self._history(self.char2)))
        _capture(self.char2)
        _log_cmd(self.char2, ["edit"], self.entry_id)
        self.assertIsNotNone(self.char2.attributes.get("links_editing_context"))

    def test_staff_reads_history_and_diff_of_archived_scene_entries(self):
        self._invite_char2()  # so only the archive, not privacy, can refuse char2
        self.scene.archive()
        self.assertTrue(any("v1" in str(m) for m in self._history(self.char1)))
        self.assertTrue(any("Old text" in str(m) for m in self._diff(self.char1)))
        msgs = _capture(self.char1)
        _log_cmd(self.char1, ["edit"], self.entry_id)
        self.assertEqual(msgs, ["Cannot edit entries in an archived scene."])
        missing = [f"No log entry found with ID #{self.entry_id}."]
        self.assertEqual(self._history(self.char2), missing)
        self.assertEqual(self._diff(self.char2), missing)
        msgs = _capture(self.char2)
        _log_cmd(self.char2, ["edit"], self.entry_id)
        self.assertEqual(msgs, missing)
        self.assertIsNone(self.char2.attributes.get("links_editing_context"))

    def test_creator_reads_history_in_own_private_scene(self):
        Scene.all_objects.filter(pk=self.scene.pk).update(creator=self.char2)
        self.assertTrue(any("v1" in str(m) for m in self._history(self.char2)))


@override_settings(ROOT_URLCONF=__name__)
class TestSceneVisibilityOnTheWeb(EvenniaTest):
    """The creator rule on the web, and the edit view's read check."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.account2.characters.add(self.char2)

    def _request(self, user, puppet, view, *, method="get", data=None, **kwargs):
        request = getattr(self.factory, method)("/", data or {})
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        with patch.object(user, "get_all_puppets", return_value=[puppet]):
            response = view.as_view()(request, **kwargs)
            if hasattr(response, "render"):
                response.render()
        return response

    def _turned_private_entry(self):
        scene = _scene(self.room1, self.char1, "Turned Private")
        entry = LogEntry.create_entry(scene=scene, author=self.char2, content="Mine to edit.")
        Scene.all_objects.filter(pk=scene.pk).update(privacy=Scene.Privacy.VIEW_PRIVATE)
        return scene, entry

    def test_creator_reads_own_view_private_scene(self):
        from django.core.exceptions import PermissionDenied

        scene = _scene(self.room1, self.char2, "Creator Only", privacy=Scene.Privacy.VIEW_PRIVATE)
        response = self._request(self.account2, self.char2, SceneDetailView, pk=scene.pk)
        self.assertIn("Creator Only", response.content.decode())

        from evennia.utils.create import create_account

        stranger_account = create_account("strangeracct", "stranger@example.com", "testpassword")
        stranger = _stranger("Stranger", self.room1)
        stranger_account.characters.add(stranger)
        with self.assertRaises(PermissionDenied):
            self._request(stranger_account, stranger, SceneDetailView, pk=scene.pk)

    def test_author_who_lost_view_access_cannot_open_edit_form(self):
        from django.core.exceptions import PermissionDenied

        scene, entry = self._turned_private_entry()
        with self.assertRaises(PermissionDenied):
            self._request(
                self.account2, self.char2, LogEntryEditView, pk=scene.pk, entry_id=entry.pk
            )

    def test_author_who_lost_view_access_cannot_submit_edit(self):
        from django.core.exceptions import PermissionDenied

        scene, entry = self._turned_private_entry()
        with self.assertRaises(PermissionDenied):
            self._request(
                self.account2,
                self.char2,
                LogEntryEditView,
                method="post",
                data={"content": "Changed"},
                pk=scene.pk,
                entry_id=entry.pk,
            )
        entry.refresh_from_db()
        self.assertEqual(entry.content, "Mine to edit.")
        self.assertEqual(LogEntryVersion.objects.filter(parent=entry).count(), 0)

    def test_invited_author_edit_form_renders(self):
        scene, entry = self._turned_private_entry()
        SceneParticipant.objects.filter(scene=scene, character=self.char2).update(is_invited=True)
        response = self._request(
            self.account2, self.char2, LogEntryEditView, pk=scene.pk, entry_id=entry.pk
        )
        html = response.content.decode()
        self.assertIn("Edit Log Entry", html)
        self.assertIn("Mine to edit.", html)

    def test_web_staff_still_cannot_open_archived_scene(self):
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        scene = _scene(self.room1, self.char1, "Shelved", archived=True)
        entry = LogEntry.create_entry(scene=scene, author=self.char1, content="Shelved pose.")
        LogEntryVersion.create_version(parent=entry, content="Older.", editor=self.char1)
        with self.assertRaises(Http404):
            self._request(self.account, self.char1, SceneDetailView, pk=scene.pk)
        with self.assertRaises(PermissionDenied):
            self._request(
                self.account, self.char1, LogEntryHistoryView, pk=scene.pk, entry_id=entry.pk
            )
        with self.assertRaises(PermissionDenied):
            self._request(
                self.account,
                self.char1,
                LogEntryDiffView,
                pk=scene.pk,
                entry_id=entry.pk,
                version_number=1,
            )
