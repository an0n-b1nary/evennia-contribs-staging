# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.

from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from evennia.utils.test_resources import EvenniaTest

from evennia_plots import follows, threads
from evennia_plots.commands import CmdPlot
from evennia_plots.models import PlotFollow, PlotOwner, PlotThread, StoryThread, StoryThreadMute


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
        follows.change_mute(self.plot, self.char2, self.thread.number)
        threads.toggle_interest(self.thread, self.char2)
        with patch.object(self.char2, "msg") as msg:
            self.cmd._do_mine()
        result = msg.call_args.args[0]
        for expected in (
            "Explicit follows",
            "parent detail",
            "thread detail",
            "Thread mutes",
            "saved, overridden by an explicit thread follow",
            "Thread interests",
        ):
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

    def test_locked_following_stop_rechecks_scope_and_exact_enrollment(self):
        from evennia_links.notices import NoticeContext

        self.account.characters.add(self.char2)
        context = NoticeContext(self.account, self.char2)
        follows.change_follow(self.plot, self.char2)
        row = PlotFollow.objects.get(character=self.char2, plot=self.plot)
        identity = (row.pk, row.created_at.isoformat(), self.plot.pk, None)
        self.assertTrue(follows.stop_exact(context, identity))
        self.assertFalse(PlotFollow.objects.filter(pk=row.pk).exists())

        follows.change_follow(self.plot, self.char2)
        rebound = PlotFollow.objects.get(character=self.char2, plot=self.plot)
        identity = (rebound.pk, rebound.created_at.isoformat(), self.plot.pk, None)
        PlotFollow.objects.filter(pk=rebound.pk).update(character_id=self.char1.pk)
        self.assertFalse(follows.stop_exact(context, identity))
        self.assertTrue(PlotFollow.objects.filter(pk=rebound.pk, character=self.char1).exists())

        PlotFollow.objects.filter(pk=rebound.pk).delete()
        follows.change_follow(self.plot, self.char2)
        stale = PlotFollow.objects.get(character=self.char2, plot=self.plot)
        identity = (stale.pk, stale.created_at.isoformat(), self.plot.pk, None)
        PlotThread.objects.filter(pk=self.plot.pk).update(privacy=PlotThread.Privacy.PRIVATE)
        self.assertFalse(follows.stop_exact(context, identity))
        self.assertTrue(PlotFollow.objects.filter(pk=stale.pk).exists())

    def test_following_stop_rechecks_late_scope_revocation(self):
        from evennia_links.notices import NoticeContext

        self.account.characters.add(self.char2)
        context = NoticeContext(self.account, self.char2)
        follows.change_follow(self.plot, self.char2)
        row = PlotFollow.objects.get(character=self.char2, plot=self.plot)
        identity = (row.pk, row.created_at.isoformat(), self.plot.pk, None)
        writer = follows.with_plot_writer

        def revoke_inside_writer(plot_id, operation, *, using):
            def revoke_and_check(plot):
                PlotThread.objects.using(using).filter(pk=plot.pk).update(
                    privacy=PlotThread.Privacy.PRIVATE
                )
                plot.refresh_from_db(using=using)
                return operation(plot)

            return writer(plot_id, revoke_and_check, using=using)

        with patch("evennia_plots.follows.with_plot_writer", side_effect=revoke_inside_writer):
            self.assertFalse(follows.stop_exact(context, identity))
        self.assertTrue(PlotFollow.objects.filter(pk=row.pk).exists())

    def test_locked_stop_uses_pinned_plot_for_restricted_thread_visibility(self):
        from django.db import router

        from evennia_links.notices import NoticeContext

        self.account.characters.add(self.char2)
        threads.add_owner(self.plot, self.char1, self.char2)
        self.thread.status = StoryThread.Status.REQUESTED
        self.thread.save(update_fields=["status"])
        follows.change_follow(self.plot, self.char2, self.thread)
        row = PlotFollow.objects.get(character=self.char2, story_thread=self.thread)
        identity = (row.pk, row.created_at.isoformat(), self.plot.pk, self.thread.pk)
        writer = follows.with_plot_writer
        original_read = router.db_for_read
        diverted_hints = []

        def revoke_owner_inside_writer(plot_id, operation, *, using):
            def revoke_and_check(plot):
                PlotOwner.objects.using(using).filter(
                    plot_id=plot.pk, character_id=self.char2.pk
                ).delete()
                return operation(plot)

            return writer(plot_id, revoke_and_check, using=using)

        def divert_thread_parent(model, **hints):
            if model is PlotThread and hints.get("instance") is not None:
                diverted_hints.append(hints["instance"])
                return "replica"
            return original_read(model, **hints)

        with (
            patch(
                "evennia_plots.follows.with_plot_writer",
                side_effect=revoke_owner_inside_writer,
            ),
            patch("django.db.router.db_for_read", side_effect=divert_thread_parent),
        ):
            self.assertFalse(follows.stop_exact(NoticeContext(self.account, self.char2), identity))
        self.assertEqual(diverted_hints, [])
        self.assertTrue(PlotFollow.objects.filter(pk=row.pk).exists())

    def test_following_provider_checks_hinted_owner_read_route(self):
        from django.db import router

        from evennia_links.notices import NoticeContext
        from evennia_notices.following import list_following, stop_following

        self.account.characters.add(self.char2)
        threads.add_owner(self.plot, self.char1, self.char2)
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PRIVATE)
        follows.change_follow(self.plot, self.char2)
        context = NoticeContext(self.account, self.char2)
        before = list_following(context)["character"]
        enrollment = next(row for row in before if row["kind"] == "Plot")
        original = router.db_for_read

        def hinted_route(model, **hints):
            instance = hints.get("instance")
            if model.__name__ == "PlotOwner" and instance is not None:
                return "replica"
            return original(model, **hints)

        with patch("django.db.router.db_for_read", side_effect=hinted_route):
            self.assertEqual(list_following(context)["character"], [])
            self.assertFalse(stop_following(context, enrollment["reference"]))
        self.assertTrue(PlotFollow.objects.filter(character=self.char2, plot=self.plot).exists())

    def test_loss_is_pruned_before_privacy_is_restored(self):
        follows.change_follow(self.plot, self.char2)
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.INVITE_ONLY)
        self.assertTrue(PlotFollow.objects.filter(character=self.char2).exists())
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PRIVATE)
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PUBLIC)
        self.assertFalse(PlotFollow.objects.filter(character=self.char2).exists())

    def test_thread_mute_override_parent_routes_and_last_route_cleanup(self):
        follows.change_follow(self.plot, self.char2)
        self.assertEqual(follows.change_mute(self.plot, self.char2, self.thread.number), "muted")
        self.assertEqual(follows.mute_statuses(self.char2, self.plot), {self.thread.pk: "active"})

        follows.change_follow(self.plot, self.char2, self.thread)
        self.assertTrue(
            StoryThreadMute.objects.filter(character=self.char2, thread=self.thread).exists()
        )
        self.assertEqual(
            follows.mute_statuses(self.char2, self.plot), {self.thread.pk: "overridden"}
        )
        follows.change_follow(self.plot, self.char2, self.thread, follow=False)
        self.assertEqual(follows.mute_statuses(self.char2, self.plot), {self.thread.pk: "active"})

        threads.add_owner(self.plot, self.char1, self.char2)
        self.assertEqual(follows.change_follow(self.plot, self.char2, follow=False), "owner")
        self.account2.characters.add(self.char2)
        row = PlotFollow.objects.get(character=self.char2, plot=self.plot, story_thread=None)
        identity = (row.pk, row.created_at.isoformat(), self.plot.pk, None)
        from evennia_links.notices import NoticeContext

        self.assertTrue(follows.stop_exact(NoticeContext(self.account2, self.char2), identity))
        self.assertTrue(
            StoryThreadMute.objects.filter(character=self.char2, thread=self.thread).exists()
        )
        threads.remove_owner(self.plot, self.char1, self.char2)
        self.assertFalse(
            StoryThreadMute.objects.filter(character=self.char2, thread=self.thread).exists()
        )

        follows.change_follow(self.plot, self.char2, self.thread)
        self.assertEqual(
            follows.change_mute(self.plot, self.char2, self.thread.number), "follow_parent"
        )
        self.assertFalse(
            StoryThreadMute.objects.filter(character=self.char2, thread=self.thread).exists()
        )

    def test_access_restore_and_request_acceptance_clear_stale_mutes(self):
        from evennia_plots.models import PlotNoticeReceipt

        self.account2.characters.add(self.char2)
        follows.change_follow(self.plot, self.char2)
        self.assertEqual(follows.change_mute(self.plot, self.char2, self.thread.number), "muted")
        PlotThread.objects.filter(pk=self.plot.pk).update(privacy=PlotThread.Privacy.PRIVATE)
        self.plot.refresh_from_db()
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PUBLIC)
        self.assertTrue(PlotFollow.objects.filter(character=self.char2, plot=self.plot).exists())
        self.assertFalse(
            StoryThreadMute.objects.filter(character=self.char2, thread=self.thread).exists()
        )
        with self.captureOnCommitCallbacks(execute=True):
            threads.resolve(self.thread, self.char1, "New activity after access returned")
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                character=self.char2,
                thread=self.thread,
                activity__kind="resolved",
            ).exists()
        )

        self.plot.thread_policy = PlotThread.ThreadPolicy.REQUEST
        self.plot.save(update_fields=["thread_policy"])
        request = threads.add_thread(self.plot, self.char2, "Pending access change")
        self.assertEqual(follows.change_mute(self.plot, self.char2, request.number), "muted")
        StoryThread.objects.filter(pk=request.pk).update(created_by=self.char1)
        threads.accept(request, self.char1)
        self.assertFalse(
            StoryThreadMute.objects.filter(character=self.char2, thread=request).exists()
        )
        with self.captureOnCommitCallbacks(execute=True):
            threads.resolve(request, self.char1, "Accepted request reaches the former creator")
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                character=self.char2,
                thread=request,
                activity__kind="resolved",
            ).exists()
        )

    def test_page_mute_hint_rechecks_thread_rows_without_locking_normal_reads(self):
        from evennia_plots.follows import mute_page_state

        follows.change_follow(self.plot, self.char2)
        threads_for_page = [self.thread]
        with patch("evennia_plots.follows.with_plot_writer") as writer:
            self.assertEqual(
                mute_page_state(self.char2, self.plot, threads_for_page),
                ({self.thread.pk}, {}),
            )
        writer.assert_not_called()

        self.assertEqual(follows.change_mute(self.plot, self.char2, self.thread.number), "muted")
        stale_thread = StoryThread.objects.get(pk=self.thread.pk)
        StoryThread.objects.filter(pk=self.thread.pk).update(status=StoryThread.Status.REQUESTED)
        eligible, statuses = mute_page_state(self.char2, self.plot, [stale_thread])
        self.assertEqual(eligible, set())
        self.assertEqual(statuses, {})
        self.assertFalse(StoryThreadMute.objects.filter(character=self.char2, thread=self.thread))

    def test_activity_batches_cold_character_witnesses_and_reuses_safe_cache(self):
        from django.db import connection
        from evennia.objects.models import ObjectDB
        from evennia.utils.create import create_object

        from evennia_plots.activity import _audiences
        from evennia_plots.models import PlotActivity

        follower = create_object(
            "evennia.objects.objects.DefaultCharacter", key="Cold thread follower", nohome=True
        )
        follows.change_follow(self.plot, self.char2)
        follows.change_follow(self.plot, follower, self.thread)
        self.assertEqual(follows.change_mute(self.plot, self.char2, self.thread.number), "muted")
        activity = PlotActivity(
            kind=PlotActivity.Kind.RESOLVED,
            plot=self.plot,
            thread=self.thread,
            actor_ids=[self.char1.pk],
        )
        self.assertIs(ObjectDB.get_cached_instance(follower.pk), follower)
        ObjectDB.flush_cached_instance(self.char1, force=True)
        ObjectDB.flush_cached_instance(self.char2, force=True)
        queries = []

        def capture(execute, sql, params, many, context):
            upper = sql.upper()
            if ' FROM "OBJECTS_OBJECTDB"' in upper and " JOIN " not in upper:
                queries.append((sql, tuple(params or ())))
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(capture):
                [(_, recipients)] = list(_audiences([activity], {}, "default"))
            self.assertEqual(len(queries), 1)
            self.assertIn('"objects_objectdb"."db_key"', queries[0][0])
            self.assertEqual(set(queries[0][1]), {self.char1.pk, self.char2.pk})
            by_id = {character.pk: character for character in recipients}
            self.assertEqual(set(by_id), {self.char1.pk, follower.pk})
            self.assertIs(by_id[follower.pk], follower)
            self.assertIsNone(ObjectDB.get_cached_instance(self.char1.pk))
            self.assertIsNone(ObjectDB.get_cached_instance(self.char2.pk))
        finally:
            for character in (self.char1, self.char2, follower):
                ObjectDB.flush_cached_instance(character, force=True)
            for character in (self.char1, self.char2, follower):
                ObjectDB.cache_instance(character)

    def test_mutes_cascade_with_character_thread_and_parent(self):
        from evennia.utils.create import create_object

        follows.change_follow(self.plot, self.char2)
        follows.change_mute(self.plot, self.char2, self.thread.number)
        self.thread.delete()
        self.assertFalse(StoryThreadMute.objects.filter(character=self.char2).exists())

        second = threads.add_thread(self.plot, self.char1, "Parent cascade")
        another = create_object("evennia.objects.objects.DefaultCharacter", key="Mute cascade")
        follows.change_follow(self.plot, another)
        follows.change_mute(self.plot, another, second.number)
        self.assertTrue(StoryThreadMute.objects.filter(character=another, thread=second).exists())
        another.delete()
        self.assertFalse(StoryThreadMute.objects.filter(thread=second).exists())

        follows.change_mute(self.plot, self.char2, second.number)
        self.plot.delete()
        self.assertFalse(StoryThreadMute.objects.filter(character=self.char2).exists())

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

    def test_scene_link_adds_seated_participants_not_observers(self):
        from django.apps import apps

        if not apps.is_installed("evennia_scenes"):
            self.skipTest("optional Scenes partner is absent")
        from evennia.utils.create import create_object

        from evennia_plots.models import ScenePlotLink
        from evennia_scenes.models import Scene, SceneParticipant

        walk_in = create_object("evennia.objects.objects.DefaultCharacter", key="Walk-in")
        scene = Scene.objects.create(title="Seats and observers", creator=self.char1)
        SceneParticipant.objects.create(
            scene=scene, character=self.char2, is_active=True, role="participant"
        )
        SceneParticipant.objects.create(
            scene=scene, character=walk_in, is_active=True, role="observer"
        )
        ScenePlotLink.create_link(scene, self.plot, self.char1)
        self.assertTrue(self.plot.participants.filter(character=self.char2).exists())
        self.assertFalse(self.plot.participants.filter(character=walk_in).exists())

    def test_stale_lifecycle_commands_recheck_under_writer(self):
        from evennia_plots import models, signals

        threads.add_owner(self.plot, self.char1, self.char2)
        ref = f"#{self.plot.plot_number}"
        before = models.PlotActivity.objects.count(), models.PlotNoticeReceipt.objects.count()
        writer = models.with_plot_writer

        def lose_owner(plot_id, operation, *, using):
            threads.remove_owner(self.plot, self.char1, self.char2)
            return writer(plot_id, operation, using=using)

        with (
            patch.object(models, "with_plot_writer", side_effect=lose_owner),
            patch.object(signals.plot_thread_concluded, "send") as receiver,
            patch.object(self.char2, "msg") as msg,
        ):
            self.cmd._do_conclude(ref)
            self.assertIn("Only the plot's owners", msg.call_args.args[0])
        receiver.assert_not_called()

        def lose_staff(plot_id, operation, *, using):
            with patch("evennia_plots.commands.is_plot_staff", return_value=False):
                return writer(plot_id, operation, using=using)

        with (
            patch.object(models, "with_plot_writer", side_effect=lose_staff),
            patch.object(signals.plot_thread_archived, "send") as receiver,
            patch.object(self.char1, "msg") as msg,
        ):
            self.cmd.caller = self.char1
            self.cmd._do_archive(ref)
            self.assertEqual(msg.call_args.args[0], "Only staff can archive plots.")
        receiver.assert_not_called()
        self.plot.refresh_from_db()
        self.thread.refresh_from_db()
        self.assertEqual(self.plot.status, PlotThread.Status.ACTIVE)
        self.assertEqual(self.thread.status, StoryThread.Status.OPEN)
        self.assertEqual(
            before, (models.PlotActivity.objects.count(), models.PlotNoticeReceipt.objects.count())
        )

    def test_original_thread_creator_cannot_resolve_after_losing_plot_access(self):
        story = threads.add_thread(self.plot, self.char2, "Originally public")
        self.assertTrue(threads.can_resolve(story, self.char2))
        self.plot.edit(self.char1, privacy=PlotThread.Privacy.PRIVATE)
        with self.assertRaises(threads.ThreadError):
            threads.resolve(story, self.char2, "Resolution")
        story.refresh_from_db()
        self.assertEqual(story.status, StoryThread.Status.OPEN)

    def test_link_commands_treat_unreadable_and_missing_endpoints_alike(self):
        from django.apps import apps
        from django.utils import timezone

        for app in ("evennia_boards", "evennia_calendar", "evennia_lore", "evennia_scenes"):
            if not apps.is_installed(app):
                self.skipTest(f"optional {app} partner is absent")
        from evennia_boards.models import Board, Post
        from evennia_calendar.models import CalendarEvent
        from evennia_lore.commands import CmdLore
        from evennia_lore.models import LoreEntry, PlotLoreLink, StoryLoreLink
        from evennia_plots.models import (
            PlotActivity,
            PlotBoardLink,
            PlotCalendarLink,
            PlotNoticeReceipt,
            ScenePlotLink,
        )
        from evennia_scenes.models import Scene

        scene = Scene.objects.create(title="Hidden scene", privacy=Scene.Privacy.VIEW_PRIVATE)
        event = CalendarEvent.objects.create(
            title="Cancelled event",
            scheduled_time=timezone.now(),
            is_cancelled=True,
        )
        board = Board.objects.create(name="Public board")
        post = Post.create_post(board, self.char1, "Hidden post", "Content")
        private = PlotThread.create_thread("Private target", self.char1, privacy="private")
        private.activate()
        entry = LoreEntry.objects.create(entry_number=19, title="Edited lore", author=self.char2)
        lore_cmd = CmdLore()
        lore_cmd.caller = self.char2
        target = f"#{self.plot.plot_number}"
        models = (
            PlotActivity,
            PlotNoticeReceipt,
            PlotBoardLink,
            PlotCalendarLink,
            ScenePlotLink,
            PlotLoreLink,
            StoryLoreLink,
        )
        before = [model.objects.count() for model in models]
        with (
            patch("evennia_boards.presentation.PolicyContext.mode_for", return_value="hide"),
            patch.object(self.char2, "msg") as message,
        ):
            cases = (
                (self.cmd._do_link_scene, target, str(scene.pk), "999999"),
                (self.cmd._do_link_event, target, str(event.pk), "999999"),
                (
                    self.cmd._do_link_post,
                    target,
                    f"{board.name}/{post.post_number}",
                    f"{board.name}/999999",
                ),
                (
                    lore_cmd._do_link_plot,
                    f"#{entry.entry_number}",
                    f"#{private.plot_number}",
                    "#999999",
                ),
                (
                    lore_cmd._do_link_plot,
                    f"#{entry.entry_number}",
                    f"#{private.plot_number}.1",
                    "#999999.1",
                ),
            )
            for command, arg, denied, missing in cases:
                with self.subTest(command=command.__name__, denied=denied):
                    command(arg, denied)
                    refusal = message.call_args.args[0]
                    self.assertIn("No accessible", refusal)
                    command(arg, missing)
                    self.assertEqual(message.call_args.args[0], refusal)
        self.assertEqual([model.objects.count() for model in models], before)

    def test_staff_audit_resolves_only_entries_in_the_requested_slice(self):
        from evennia_plots.relationships import visible_staff_log

        discarded = {"action": "carried thread", "detail": f"{self.thread.ref} → #99.1"}
        recent = [{"action": "added owner", "detail": str(index)} for index in range(12)]
        self.plot.staff_log = [discarded, *recent]
        with self.assertNumQueries(0):
            self.assertEqual(visible_staff_log(self.plot, self.char1, limit=5), recent[-5:])
            self.assertEqual(visible_staff_log(self.plot, self.char1, limit=10), recent[-10:])
        self.assertEqual(self.plot.staff_log, [discarded, *recent])
