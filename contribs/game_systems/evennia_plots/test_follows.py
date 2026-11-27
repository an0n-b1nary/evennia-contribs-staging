# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.

from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from evennia.utils.test_resources import EvenniaTest

from evennia_plots import follows, threads
from evennia_plots.commands import CmdPlot
from evennia_plots.models import PlotFollow, PlotThread, StoryThread


class PlotFollowTests(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.plot = PlotThread.create_thread("The Flood", self.char1)
        self.plot.activate()
        self.thread = threads.add_thread(self.plot, self.char1, "The Bells")
        self.cmd = CmdPlot()
        self.cmd.caller = self.char2

    def test_plot_and_thread_details_and_roles_are_character_owned(self):
        self.cmd._do_follow(f"#{self.plot.plot_number}", "parent detail")
        self.cmd._do_follow(self.thread.ref, "thread detail")
        self.cmd._do_follow(self.thread.ref, "")
        threads.toggle_interest(self.thread, self.char2)
        with patch.object(self.char2, "msg") as msg:
            self.cmd._do_mine()
        result = msg.call_args.args[0]
        for expected in ("Explicit follows", "parent detail", "thread detail", "Thread interests"):
            self.assertIn(expected, result)
        self.assertFalse(follows.subscriptions(self.char1))
        self.assertEqual(len(follows.subscriptions(self.char2)), 2)

    def test_explicit_and_owner_follow_end_independently(self):
        follows.change_follow(self.plot, self.char2, detail="retain")
        threads.add_owner(self.plot, self.char1, self.char2)
        self.assertEqual(follows.change_follow(self.plot, self.char2, follow=False), "owner")
        self.assertEqual(PlotFollow.objects.get(character=self.char2).detail, "retain")
        follows.change_follow(self.plot, self.char2, self.thread)
        self.assertEqual(
            follows.change_follow(self.plot, self.char2, self.thread, follow=False), "removed"
        )
        threads.remove_owner(self.plot, self.char1, self.char2)
        self.assertEqual(PlotFollow.objects.get(character=self.char2).detail, "retain")
        self.assertFalse(self.plot.is_owner(self.char2))

    def test_loss_is_pruned_before_privacy_is_restored(self):
        follows.change_follow(self.plot, self.char2)
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.INVITE_ONLY)
        self.assertTrue(PlotFollow.objects.filter(character=self.char2).exists())
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PRIVATE)
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PUBLIC)
        self.assertFalse(PlotFollow.objects.filter(character=self.char2).exists())

    def test_cover_private_owner_loss_and_thread_scope_denials(self):
        threads.add_owner(self.plot, self.char1, self.char2)
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PRIVATE)
        follows.change_follow(self.plot, self.char2)
        follows.change_follow(self.plot, self.char2, self.thread)
        threads.remove_owner(self.plot, self.char1, self.char2)
        self.assertFalse(PlotFollow.objects.filter(character=self.char2).exists())
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PUBLIC)
        self.thread.status = StoryThread.Status.REQUESTED
        self.thread.save(update_fields=["status"])
        with self.assertRaises(PermissionDenied):
            follows.change_follow(self.plot, self.char2, self.thread)

    def test_whole_plot_limit_excludes_thread_follows(self):
        plots = [
            PlotThread.create_thread(f"Public plot {i}", self.char1)
            for i in range(follows.MAX_PLOT_FOLLOWS + 1)
        ]
        for plot in plots[:-1]:
            self.assertEqual(follows.change_follow(plot, self.char2), "following")
        self.assertEqual(follows.change_follow(plots[-1], self.char2), "limit")
        self.assertEqual(follows.change_follow(self.plot, self.char2, self.thread), "following")

    def test_story_scene_link_does_not_grant_parent_participation(self):
        from django.apps import apps

        if not apps.is_installed("evennia_scenes"):
            self.skipTest("optional Scenes partner is absent")
        from evennia_plots.linked_subjects import Kind, project_links, scoped_scene_plot_ids
        from evennia_plots.models import ScenePlotLink
        from evennia_scenes.models import Scene, SceneParticipant

        self.thread.status = StoryThread.Status.DECLINED
        self.thread.save(update_fields=["status"])
        scene = Scene.objects.create(title="Hidden scene relation", creator=self.char1)
        SceneParticipant.objects.create(scene=scene, character=self.char2, is_active=True)
        _, created = ScenePlotLink.create_link(
            scene,
            self.plot,
            self.char1,
            story_thread=self.thread,
        )
        self.assertTrue(created)
        self.assertFalse(self.plot.participants.filter(character=self.char2).exists())
        self.assertFalse(self.plot.can_update(self.char2))
        self.assertFalse(project_links(self.plot, Kind.SCENE, self.char2))
        self.assertEqual(scoped_scene_plot_ids(scene.pk, self.char2), set())
        self.assertEqual(scoped_scene_plot_ids(scene.pk, self.char1), {self.plot.pk})
        ScenePlotLink.create_link(scene, self.plot, self.char1)
        ScenePlotLink.create_link(scene, self.plot, self.char1)
        self.assertEqual(self.plot.participants.filter(character=self.char2).count(), 1)
        self.assertEqual(len(project_links(self.plot, Kind.SCENE, self.char1)), 1)
