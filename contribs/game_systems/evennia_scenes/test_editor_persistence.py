# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Real editor restoration with nonpersistent state discarded."""

from unittest.mock import patch

from evennia.utils.test_resources import EvenniaCommandTest

from evennia_links.testing import EditorPersistenceMixin
from evennia_scenes.commands import CmdLog, CmdScene
from evennia_scenes.models import LogEntry, LogEntryVersion, Scene, SceneParticipant


class ScenesEditorPersistence(EditorPersistenceMixin, EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.scene = Scene.objects.create(title="A meeting", room=self.room1, creator=self.char1)

    def test_description_survives_reload(self):
        self.call(CmdScene(), f"/desc {self.scene.scene_number}")
        editor = self.reload_editor(self.char1)
        self.save_and_quit_editor(self.char1, editor, "scenes_description_editor")
        self.scene.refresh_from_db()
        self.assertEqual(self.scene.description, editor._buffer)

    def test_log_edit_survives_reload_with_version(self):
        entry = LogEntry.create_entry(self.scene, self.char1, "Original pose")
        self.call(CmdLog(), f"/edit {entry.pk}")
        editor = self.reload_editor(self.char1)
        self.save_and_quit_editor(self.char1, editor, "links_editing_context")
        entry.refresh_from_db()
        self.assertEqual(entry.content, editor._buffer)
        self.assertEqual(LogEntryVersion.objects.get(parent=entry).content, "Original pose")

    def test_deleted_scene_refuses_save(self):
        self.call(CmdScene(), f"/desc {self.scene.scene_number}")
        editor = self.reload_editor(self.char1)
        self.scene.delete()
        with patch.object(self.char1, "msg") as msg:
            self.assertFalse(editor._savefunc(self.char1, editor._buffer))
        self.assertIn("no longer exists", msg.call_args[0][0])
        editor.quit()

    def _restore_and_try_saving(self, caller):
        """Reload *caller*'s editor, then save; return all text they were sent."""
        with patch.object(caller, "msg") as msg:
            editor = self.reload_editor(caller)
            self.assertFalse(editor._savefunc(caller, "An edit after losing access"))
        editor.quit()
        return "\n".join(str(call) for call in msg.call_args_list)

    def test_log_edit_restored_after_scene_turns_private_shows_and_saves_nothing(self):
        entry = LogEntry.create_entry(self.scene, self.char2, "A public pose")
        self.call(CmdLog(), f"/edit {entry.pk}", caller=self.char2)
        # The author isn't invited, so a view-private scene shuts them out.
        Scene.all_objects.filter(pk=self.scene.pk).update(privacy=Scene.Privacy.VIEW_PRIVATE)
        LogEntry.objects.filter(pk=entry.pk).update(content="A private revision")
        output = self._restore_and_try_saving(self.char2)
        self.assertNotIn("A private revision", output)
        self.assertIn("You can no longer edit this", output)
        entry.refresh_from_db()
        self.assertEqual(entry.content, "A private revision")
        self.assertFalse(LogEntryVersion.objects.filter(parent=entry).exists())

    def test_description_restored_after_archive_shows_and_saves_nothing(self):
        Scene.all_objects.filter(pk=self.scene.pk).update(creator=self.char2)
        self.call(CmdScene(), f"/desc {self.scene.scene_number}", caller=self.char2)
        Scene.all_objects.filter(pk=self.scene.pk).update(
            is_archived=True, description="An archived summary"
        )
        output = self._restore_and_try_saving(self.char2)
        self.assertNotIn("An archived summary", output)
        self.assertIn("You can no longer edit this scene's description", output)
        self.scene.refresh_from_db()
        self.assertEqual(self.scene.description, "An archived summary")

    def _invited_author_editing(self, privacy):
        """char2 is invited to a *privacy* scene by char1 and has its own pose open in the editor."""
        Scene.all_objects.filter(pk=self.scene.pk).update(privacy=privacy)
        self.scene.refresh_from_db()
        SceneParticipant.objects.invite(self.scene, self.char2, activate=True)
        entry = LogEntry.create_entry(self.scene, self.char2, "An invited pose")
        self.assertFalse(entry.seat_refused)
        self.call(CmdLog(), f"/edit {entry.pk}", caller=self.char2)
        return entry

    def test_log_edit_open_across_uninvite_in_view_private_saves_nothing(self):
        entry = self._invited_author_editing(Scene.Privacy.VIEW_PRIVATE)
        self.room1.active_scene_id = self.scene.pk
        self.call(CmdScene(), "/uninvite Char2", caller=self.char1)
        self.assertIsNone(
            SceneParticipant.objects.filter(scene=self.scene, is_invited=True).first()
        )
        LogEntry.objects.filter(pk=entry.pk).update(content="A revision after the uninvite")
        output = self._restore_and_try_saving(self.char2)
        self.assertNotIn("A revision after the uninvite", output)
        self.assertIn("You can no longer edit this", output)
        entry.refresh_from_db()
        self.assertEqual(entry.content, "A revision after the uninvite")
        self.assertFalse(LogEntryVersion.objects.filter(parent=entry).exists())

    def test_log_edit_open_across_uninvite_in_pose_private_still_saves(self):
        entry = self._invited_author_editing(Scene.Privacy.POSE_PRIVATE)
        self.assertIsNotNone(SceneParticipant.objects.revoke(self.scene, self.char2))
        editor = self.reload_editor(self.char2)
        self.save_and_quit_editor(self.char2, editor, "links_editing_context")
        entry.refresh_from_db()
        self.assertEqual(entry.content, editor._buffer)
        self.assertEqual(LogEntryVersion.objects.get(parent=entry).content, "An invited pose")
