# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Real editor restoration with nonpersistent state discarded."""

from unittest.mock import patch

from django.db import transaction
from evennia.utils.eveditor import EvEditorCmdSet
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_links.testing import EditorPersistenceMixin
from evennia_plots.commands import CmdArc, CmdPlot, StoryEditorCmdSet
from evennia_plots.models import PlotArc, PlotParticipant, PlotThread, PlotUpdate
from evennia_plots.story import save_story


class PlotsEditorPersistence(EditorPersistenceMixin, EvenniaCommandTest):
    def parents(self):
        plot = PlotThread.create_thread("The harbour", self.char1)
        plot.activate()
        arc = PlotArc.create_arc("The storm", self.char1)
        return [(CmdPlot, plot, plot.plot_number), (CmdArc, arc, arc.arc_number)]

    def test_new_and_existing_plot_and_arc_updates_survive_reload(self):
        for cls, parent, number in self.parents():
            for mode in ("new", "edit"):
                with self.subTest(command=cls.__name__, mode=mode):
                    if mode == "new":
                        args = f"/update #{number}"
                    else:
                        block = parent.updates.get()
                        args = f"/revise #{number}/{block.block_number}"
                    self.call(cls(), args)
                    editor = self.reload_editor(self.char1, f"{cls.__name__} {mode} restored")
                    self.save_and_quit_editor(self.char1, editor, "plots_update_editor")
                    saved = parent.updates.get()
                    self.assertEqual(saved.content, editor._buffer)
                    if mode == "edit":
                        self.assertEqual(saved.pk, block.pk)

    def test_deleted_parent_or_block_refuses_save(self):
        for cls, parent, number in self.parents():
            for mode in ("edit", "new"):
                with self.subTest(command=cls.__name__, mode=mode):
                    block = PlotUpdate.create_update(parent, self.char1, "Old")
                    args = (
                        f"/update #{number}"
                        if mode == "new"
                        else f"/revise #{number}/{block.block_number}"
                    )
                    self.call(cls(), args)
                    editor = self.reload_editor(self.char1)
                    if mode == "new":
                        parent.delete()
                    else:
                        block.delete()
                    with patch.object(self.char1, "msg") as msg:
                        self.assertFalse(editor._savefunc(self.char1, editor._buffer))
                    self.assertIn("no longer exists", msg.call_args[0][0])
                    editor.quit()


class StoryEditorPersistence(EditorPersistenceMixin, EvenniaCommandTest):
    """Story so far through Evennia's own command handler, so ``:wq`` is the real one."""

    def setUp(self):
        super().setUp()
        # char2 isn't staff.
        self.plot = PlotThread.create_thread("The harbour", self.char2)
        self.plot.activate()
        self.ref = f"#{self.plot.plot_number}"
        save_story(self.plot, self.char2, "The bell rang.")

    def open(self):
        self.call(CmdPlot(), f"/story {self.ref}", caller=self.char2)
        self.assertIsNotNone(self.char2.ndb._eveditor)

    def enter(self, line):
        """Send *line* as the player would and return what they're told."""
        with patch.object(self.char2, "msg") as msg:
            self.char2.execute_cmd(line)
        return "\n".join(str(call.args or call.kwargs) for call in msg.call_args_list)

    def reload(self, text):
        editor = self.reload_editor(self.char2, text)
        # A restart rebuilds the command sets from what was stored.
        self.char2.cmdset.update(init_mode=True)
        return editor

    def story(self):
        self.plot.refresh_from_db()
        return self.plot.story_so_far

    def assertClosed(self):
        self.assertIsNone(self.char2.ndb._eveditor)
        self.assertFalse(self.char2.attributes.has("plots_story_editor"))
        self.assertFalse(self.char2.cmdset.has(StoryEditorCmdSet))
        self.assertFalse(self.char2.cmdset.has(EvEditorCmdSet))

    def assertOpen(self, text):
        self.assertEqual(self.char2.ndb._eveditor.get_buffer(), text)
        self.assertTrue(self.char2.cmdset.has(StoryEditorCmdSet))
        self.assertTrue(self.char2.cmdset.has(EvEditorCmdSet))

    def test_typed_text_saves_and_quits(self):
        self.open()
        self.enter("Then it stopped.")
        self.assertIn("saved", self.enter(":wq"))
        self.assertEqual(self.story(), "The bell rang.\nThen it stopped.")
        self.assertClosed()

    def test_text_survives_two_reloads_with_nothing_typed_between(self):
        """Evennia forgets that the text is unsaved on the second reload."""
        self.open()
        text = "The bell rang.\nThen it stopped."
        self.reload(text)
        self.reload_again()
        self.enter(":wq")
        self.assertEqual(self.story(), text)
        self.assertClosed()

    def reload_again(self):
        self.char2.nattributes.clear()
        self.char2.attributes.reset_cache()
        self.char2.cmdset.update(init_mode=True)
        self.assertIsNone(self.char2.ndb._eveditor)

    def test_a_change_made_during_a_reload_is_not_overwritten(self):
        self.open()
        save_story(self.plot, self.char1, "The bell fell.")
        self.reload("Mine")
        out = self.enter(":wq")
        self.assertIn("changed while you were writing", out)
        self.assertIn("The bell fell.", out)
        self.assertEqual(self.story(), "The bell fell.")
        self.assertOpen("Mine")

    def test_a_refused_save_keeps_the_text_until_merged(self):
        self.open()
        self.enter("Mine")
        text = "The bell rang.\nMine"
        # Back to the same words, so only the version shows it changed.
        save_story(self.plot, self.char1, "Something else.")
        save_story(self.plot, self.char1, "The bell rang.")
        for theirs in ("The bell rang.", "|rTheirs"):
            save_story(self.plot, self.char1, theirs)
            out = self.enter(":wq")
            self.assertIn("nothing was saved", out)
            self.assertIn(theirs.replace("|", "||"), out)
            self.assertEqual(self.story(), theirs)
            self.assertOpen(text)
        # The text also outlives reloads after the refusal.
        self.reload_again()
        self.reload_again()
        self.assertIn("saved", self.enter(":w"))
        self.assertEqual(self.story(), text)
        self.assertOpen(text)
        # The next save in the same editor isn't stale.
        self.enter("More")
        self.enter(":wq")
        self.assertEqual(self.story(), f"{text}\nMore")
        self.assertClosed()

    def test_quit_asks_for_a_choice_while_text_is_unsaved(self):
        self.open()
        self.enter("Mine")
        self.assertIn("unsaved text", self.enter(":q"))
        self.assertOpen("The bell rang.\nMine")
        self.enter(":q!")
        self.assertClosed()
        self.assertEqual(self.story(), "The bell rang.")

    def test_quit_closes_an_unchanged_editor(self):
        for command in (":q", ":wq"):
            with self.subTest(command):
                self.open()
                self.enter(command)
                self.assertClosed()
        self.assertEqual(self.plot.story_versions.count(), 1)

    def test_undo_after_a_save_is_saved(self):
        self.open()
        self.enter("Mine")
        self.enter(":w")
        self.enter(":u")
        self.enter(":wq")
        self.assertEqual(self.story(), "The bell rang.")
        self.assertClosed()

    def test_an_empty_editor_clears_the_story(self):
        self.open()
        self.enter(":DD")
        self.assertIn("cleared", self.enter(":wq"))
        self.assertEqual(self.story(), "")
        self.assertEqual(self.plot.story_versions.first().content, "The bell rang.")
        self.assertClosed()

    def test_losing_access_while_writing_keeps_the_text(self):
        rows = PlotThread.objects.filter(pk=self.plot.pk)
        writer = self.char2

        def participant():
            self.plot.owners.all().delete()
            PlotParticipant.objects.create(thread=self.plot, character=writer)

        def removed():
            participant()
            self.plot.participants.update(is_active=False)

        def by_request():
            participant()
            rows.update(contribution_policy="request")

        def private():
            participant()
            rows.update(privacy="private")

        for name, lose, reason in (
            ("archived", lambda: rows.update(status="archived"), "archived"),
            ("removed", removed, "Only the owners, invited characters"),
            ("by request", by_request, "+plot/note"),
            ("private", private, "No plot"),
            ("too long", lambda: None, "at most 2,000"),
            ("deleted", lambda: rows.delete(), "no longer exists"),
        ):
            with self.subTest(name), transaction.atomic():
                self.open()
                text = "x" * 2001 if name == "too long" else "Mine"
                self.enter(":DD")
                self.enter(text)
                lose()
                out = self.enter(":wq")
                self.assertIn(reason, out)
                self.assertIn("still in the editor", out)
                self.assertOpen(text)
                self.enter(":q!")
                self.assertClosed()
                transaction.set_rollback(True)

    def test_a_vanished_editor_lets_the_character_go(self):
        self.open()
        for name in ("saved", "buffer_temp", "unsaved", "indent"):
            self.char2.attributes.remove(f"_eveditor_{name}")
        self.reload_again()
        self.enter(":q")
        self.assertClosed()
        with patch("evennia.commands.default.general.CmdLook.func") as look:
            self.char2.execute_cmd("look")
        look.assert_called_once()

    def test_a_vanished_editor_leaves_the_next_one_alone(self):
        for command, story in ((":q", None), (":wq", "An update.")):
            with self.subTest(command):
                self.open()
                for name in ("saved", "buffer_temp", "unsaved", "indent"):
                    self.char2.attributes.remove(f"_eveditor_{name}")
                self.reload_again()
                self.enter("An ordinary line")
                self.assertTrue(self.char2.cmdset.has(StoryEditorCmdSet))
                self.call(CmdPlot(), f"/update {self.ref}", caller=self.char2)
                if story:
                    self.enter(story)
                self.assertNotIn("unsaved text", self.enter(command))
                self.assertClosed()
                self.assertEqual(self.plot.updates.count(), 1 if story else 0)
                self.assertEqual(self.story(), "The bell rang.")

    def test_an_open_editor_is_not_replaced(self):
        self.open()
        self.enter("Mine")
        out = self.call(CmdPlot(), f"/story {self.ref}", caller=self.char2)
        self.assertIn("already have an editor open", out)
        self.assertOpen("The bell rang.\nMine")

    def test_a_leftover_context_does_not_block_a_new_editor(self):
        self.char2.attributes.add("plots_story_editor", {"plot_pk": 0, "text": "", "version": 0})
        self.open()
        self.assertOpen("The bell rang.")
