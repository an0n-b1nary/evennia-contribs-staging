# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Use independent SQLite connections to exercise Plots writer and route ordering."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

from django.db import OperationalError, connections, transaction
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.models.query import QuerySet
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from evennia.utils.create import create_account, create_object

from evennia_links.notices import NoticeContext
from evennia_plots import notices, signals, threads
from evennia_plots.models import (
    ArcPlotsChanged,
    PlotArc,
    PlotNoticeReceipt,
    PlotThread,
    StoryThread,
)
from evennia_plots.story import StoryChanged, StoryError, read_story, save_story
from evennia_plots.test_notice_adapter import HAS_INBOX, REGISTRY, SESSION_LIST, connected

State = PlotNoticeReceipt.State
Kind = PlotNoticeReceipt.Kind

ARC_SETTINGS = override_settings(PLOTS_JOIN_CURRENT_ARC=True, PLOTS_ARC_END_CONCLUDES_PLOTS=True)


@override_settings(LINKS_NOTICE_SOURCES=REGISTRY, NOTICES_ENABLED=False)
class PlotNoticeConcurrencyTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        original = connections["default"]
        if original.vendor != "sqlite":
            self.skipTest("Physical independent SQLite writer contention")
        original.ensure_connection()
        original_config = original.settings_dict.copy()
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(self._restore, original, original_config)
        db_path = Path(scratch.name) / "plot-writers.sqlite3"
        with sqlite3.connect(db_path) as db:
            original.connection.backup(db)
        config = {**original_config, "NAME": str(db_path), "OPTIONS": {"timeout": 10}}
        connections.databases["default"] = config
        connections["default"] = DatabaseWrapper(config, "default")
        self.account = create_account("Plot race owner", "", "twenty-giant-falcons-83")
        self.requester_account = create_account(
            "Plot race requester", "", "twenty-giant-falcons-83"
        )
        self.owner = create_object("evennia.DefaultCharacter", key="Race owner", nohome=True)
        self.requester = create_object(
            "evennia.DefaultCharacter", key="Race requester", nohome=True
        )
        self.account.characters.add(self.owner)
        self.requester_account.characters.add(self.requester)

    def tearDown(self):
        self.doCleanups()
        super().tearDown()

    def _restore(self, original, config):
        connections.close_all()
        connections.databases["default"] = config
        connections["default"] = original

    def plot(self):
        plot = PlotThread.create_thread(
            "Plot race", self.owner, contribution_policy=PlotThread.ContributionPolicy.REQUEST
        )
        plot.activate()
        return plot

    def request(self, plot):
        return threads.add_thread(plot, self.requester, "Pending race request")

    def overlap(self, winner, later, table="evennia_plots_plotthread"):
        entered = Event()

        def observe(execute, sql, params, many, context):
            if sql.startswith(f'UPDATE "{table}"'):
                entered.set()
            return execute(sql, params, many, context)

        def worker():
            try:
                with connections["default"].execute_wrapper(observe):
                    return later()
            except threads.ThreadError as exc:
                return exc
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                prior = winner()
                future = pool.submit(worker)
                self.assertTrue(entered.wait(timeout=5), "Second writer did not reach its guard")
            return prior, future.result(timeout=10)

    def test_accept_and_decline_race_records_exactly_one_original_decision(self):
        for accept_first in (True, False):
            with self.subTest(accept_first=accept_first):
                request = self.request(self.plot())
                first = threads.accept if accept_first else threads.decline
                later = threads.decline if accept_first else threads.accept
                _, loser = self.overlap(
                    lambda first=first, request=request: first(request, self.owner),
                    lambda later=later, request=request: later(
                        StoryThread.objects.get(pk=request.pk), self.owner
                    ),
                )
                self.assertIsInstance(loser, threads.ThreadError)
                row = PlotNoticeReceipt.objects.get(
                    thread=request, kind__in=(Kind.ACCEPT, Kind.DECLINE)
                )
                self.assertEqual(row.kind, Kind.ACCEPT if accept_first else Kind.DECLINE)
                self.assertEqual(row.actor_id, self.owner.pk)
                self.assertEqual(row.character_id, self.requester.pk)

    def test_a_story_save_sees_what_won_the_race(self):
        def end(plot):
            plot.archive()

        def write(plot):
            save_story(plot, self.owner, "First")

        for winner, error, story in ((write, StoryChanged, "First"), (end, StoryError, "")):
            with self.subTest(winner=winner.__name__):
                plot = self.plot()
                late = PlotThread.objects.get(pk=plot.pk)

                def later(late=late):
                    try:
                        return save_story(late, self.owner, "Second", seen=0)
                    except StoryError as exc:
                        return exc

                _, loser = self.overlap(lambda winner=winner, plot=plot: winner(plot), later)
                self.assertIs(type(loser), error)
                self.assertEqual(read_story(plot), (story, 1 if story else 0))

    def test_archive_serializes_against_accept_request_and_withdraw(self):
        for action in ("accept", "request", "withdraw"):
            for archives_first in (True, False):
                with self.subTest(action=action, archives_first=archives_first):
                    plot = self.plot()
                    request = None if action == "request" else self.request(plot)

                    def close(plot=plot):
                        PlotThread.objects.get(pk=plot.pk).archive()

                    def act(plot=plot, request=request, action=action):
                        if action == "request":
                            return self.request(plot)
                        current = StoryThread.objects.get(pk=request.pk)
                        if action == "accept":
                            return threads.accept(current, self.owner)
                        return threads.withdraw(current, self.requester)

                    if archives_first:
                        _, loser = self.overlap(close, act)
                        self.assertIsInstance(loser, threads.ThreadError)
                        if request is not None:
                            request.refresh_from_db()
                            self.assertEqual(request.status, StoryThread.Status.DECLINED)
                            self.assertIsNone(request.decided_by_id)
                    else:
                        applied, _ = self.overlap(act, close)
                        if action == "accept":
                            request.refresh_from_db()
                            self.assertEqual(request.status, StoryThread.Status.LOOSE_END)
                            self.assertEqual(request.decided_by_id, self.owner.pk)
                            self.assertEqual(
                                PlotNoticeReceipt.objects.filter(
                                    thread=request, kind=Kind.ACCEPT
                                ).count(),
                                1,
                            )
                        elif action == "request":
                            applied.refresh_from_db()
                            self.assertEqual(applied.status, StoryThread.Status.DECLINED)
                            self.assertIsNone(applied.decided_by_id)
                        else:
                            self.assertFalse(StoryThread.objects.filter(pk=request.pk).exists())
                    plot.refresh_from_db()
                    self.assertEqual(plot.status, PlotThread.Status.ARCHIVED)
                    self.assertFalse(
                        plot.story_threads.filter(
                            status__in=(StoryThread.Status.REQUESTED, StoryThread.Status.OPEN)
                        ).exists()
                    )

    def test_two_writers_leave_the_later_activity_time(self):
        now = timezone.now()
        earlier, later = now + timedelta(days=1), now + timedelta(days=2)
        for first, second in ((earlier, later), (later, earlier)):
            with self.subTest(first=first):
                plot = self.plot()
                stale = PlotThread.objects.get(pk=plot.pk)
                self.overlap(
                    lambda plot=plot, at=first: plot.record_activity(at),
                    lambda plot=stale, at=second: plot.record_activity(at),
                )
                plot.refresh_from_db()
                self.assertEqual(plot.last_activity_at, later)

    def test_direct_close_uses_same_guard_and_archive_rolls_back_both_sweeps(self):
        plot = self.plot()
        first = self.request(plot)
        result, loser = self.overlap(
            plot.close_story_threads, lambda: threads.accept(first, self.owner)
        )
        self.assertEqual(result, (0, 1))
        self.assertIsInstance(loser, threads.ThreadError)
        first.refresh_from_db()
        self.assertIsNone(first.decided_by_id)

        open_thread = threads.add_thread(plot, self.owner, "Open during archive")
        pending = self.request(plot)
        original_update = QuerySet.update

        def reject_second_sweep(query, **fields):
            if query.model == StoryThread and fields.get("status") == StoryThread.Status.DECLINED:
                raise RuntimeError("Second sweep failed")
            return original_update(query, **fields)

        with (
            patch.object(QuerySet, "update", autospec=True, side_effect=reject_second_sweep),
            patch.object(signals.plot_thread_archived, "send") as signal,
            self.assertRaisesRegex(RuntimeError, "Second sweep failed"),
        ):
            plot.archive()
        signal.assert_not_called()
        self.assertEqual(plot.status, PlotThread.Status.ACTIVE)
        self.assertIsNone(plot.archived_at)
        open_thread.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(open_thread.status, StoryThread.Status.OPEN)
        self.assertEqual(pending.status, StoryThread.Status.REQUESTED)

    def test_owner_grant_wins_once_and_request_snapshots_only_current_generation(self):
        other_account = create_account("Second race owner", "", "twenty-giant-falcons-83")
        other = create_object("evennia.DefaultCharacter", key="Second race owner", nohome=True)
        other_account.characters.add(other)
        plot = self.plot()
        owner, loser = self.overlap(
            lambda: threads.add_owner(plot, self.owner, other),
            lambda: threads.add_owner(plot, self.owner, other),
        )
        self.assertIsInstance(loser, threads.ThreadError)
        self.assertEqual(PlotNoticeReceipt.objects.filter(kind=Kind.GRANT, owner=owner).count(), 1)

        _, request = self.overlap(
            lambda: threads.remove_owner(plot, self.owner, other),
            lambda: self.request(plot),
        )
        self.assertEqual(
            list(
                PlotNoticeReceipt.objects.filter(thread=request).values_list(
                    "character_id", flat=True
                )
            ),
            [self.owner.pk],
        )
        _, later_owner = self.overlap(
            lambda: self.request(plot), lambda: threads.add_owner(plot, self.owner, other)
        )
        self.assertNotEqual(owner.pk, later_owner.pk)
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(kind=Kind.REQUEST, owner=later_owner).exists()
        )

    def test_concurrent_puppet_does_not_repeat_an_inflight_send(self):
        plot = self.plot()
        puppet = connected(self.account, self.owner)
        started, release = Event(), Event()

        def send(_text):
            started.set()
            if not release.wait(timeout=10):
                raise AssertionError("Another puppet did not return")

        puppet.msg.side_effect = send
        with patch(SESSION_LIST, return_value=[puppet]), ThreadPoolExecutor(max_workers=2) as pool:

            def work(operation):
                try:
                    return operation()
                finally:
                    connections.close_all()

            first = pool.submit(work, lambda: self.request(plot))
            try:
                self.assertTrue(started.wait(timeout=5))
                row = PlotNoticeReceipt.objects.get()
                self.assertEqual(row.state, State.ATTEMPTING)
                second = connected(self.account, self.owner)
                pool.submit(work, lambda: notices._puppet(self.owner, session=second)).result(
                    timeout=10
                )
            finally:
                release.set()
            first.result(timeout=10)
        puppet.msg.assert_called_once()
        row.refresh_from_db()
        self.assertEqual(row.state, State.FALLBACK_DELIVERED)

    @override_settings(NOTICES_ENABLED=True)
    def test_initial_offer_and_quiet_transfer_use_the_same_claim(self):
        if not HAS_INBOX:
            self.skipTest("Inbox physically absent")
        from evennia_notices.models import DeliveryReceipt, SourcePreference

        plot = self.plot()
        context = NoticeContext(self.account, self.owner)
        with patch.object(notices, "_safe_route"):
            request = self.request(plot)
        row = PlotNoticeReceipt.objects.get(thread=request)
        SourcePreference.objects.create(account=self.account, source="plots", mode="immediate")
        puppet = connected(self.account, self.owner)
        start = Barrier(2, timeout=10)

        def run(fresh):
            try:
                start.wait()
                if fresh:
                    notices._safe_route(row, fresh=True)
                else:
                    notices.prepare(context)
            finally:
                connections.close_all()

        with patch(SESSION_LIST, return_value=[puppet]), ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [pool.submit(run, fresh) for fresh in (True, False)]
            first.result(timeout=15)
            second.result(timeout=15)
        self.assertEqual(DeliveryReceipt.objects.filter(source="plots").count(), 1)
        self.assertLessEqual(puppet.msg.call_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.state, State.INBOX)

    def _observe_account_writer_order(self, operation):
        order = []

        def observe(execute, sql, params, many, context):
            if sql.startswith('UPDATE "accounts_accountdb"') and '"id" = %s' in sql:
                order.append(params[-1])
            return execute(sql, params, many, context)

        with connections["default"].execute_wrapper(observe):
            operation()
        return order

    def test_accept_locks_union_of_owner_follow_and_legacy_requester_in_order(self):
        plot = self.plot()
        request = self.request(plot)
        order = self._observe_account_writer_order(lambda: threads.accept(request, self.owner))
        self.assertEqual(order, sorted([self.account.pk, self.requester_account.pk]))
        self.assertEqual(
            set(
                PlotNoticeReceipt.objects.filter(thread=request).values_list("kind", "character_id")
            ),
            {
                (Kind.REQUEST, self.owner.pk),
                (Kind.ACCEPT, self.requester.pk),
                (Kind.FOLLOW, self.owner.pk),
            },
        )
        with self.assertRaises(threads.ThreadError):
            threads.accept(request, self.owner)

    def test_closure_locks_union_of_plot_and_thread_subscribers_in_order(self):
        from evennia_plots.follows import change_follow
        from evennia_plots.models import PlotActivity

        plot = PlotThread.create_thread("Closure race", self.requester)
        plot.activate()
        thread = threads.add_thread(plot, self.requester, "Different scope")
        change_follow(plot, self.owner, thread)
        stale = PlotThread.objects.get(pk=plot.pk)
        concluded = signals.plot_thread_concluded
        with (
            patch.object(
                PlotThread, "_bonus_xp_checklist", return_value=[(3, "advance notice")]
            ) as checklist,
            patch.object(concluded, "send", wraps=concluded.send) as send,
        ):
            order = self._observe_account_writer_order(
                lambda: self.assertEqual(self.overlap(plot.conclude, stale.conclude), (3, 3))
            )
        self.assertEqual(order, sorted([self.account.pk, self.requester_account.pk]))
        checklist.assert_called_once_with()
        send.assert_called_once()
        self.assertEqual(stale.status, PlotThread.Status.CONCLUDED)
        self.assertEqual(stale.bonus_xp_computed, 3)
        self.assertEqual(stale.concluded_at, plot.concluded_at)
        relevant = PlotNoticeReceipt.objects.filter(
            plot=plot, activity__kind__in=(PlotActivity.Kind.CONCLUDED, PlotActivity.Kind.CLOSED)
        )
        self.assertEqual(
            set(relevant.values_list("activity__kind", "character_id")),
            {
                (PlotActivity.Kind.CONCLUDED, self.requester.pk),
                (PlotActivity.Kind.CLOSED, self.requester.pk),
                (PlotActivity.Kind.CLOSED, self.owner.pk),
            },
        )
        with self.assertRaisesMessage(ValueError, "is already Concluded."):
            stale.conclude_with_checklist()
        self.assertEqual(relevant.count(), 3)

    def test_thread_mute_and_activity_staging_share_plot_writer_order(self):
        from evennia_plots.follows import change_follow, change_mute
        from evennia_plots.models import PlotActivity, StoryThreadMute

        for mute_first in (True, False):
            with self.subTest(mute_first=mute_first):
                plot = self.plot()
                story = threads.add_thread(plot, self.owner, "Mute ordering")
                change_follow(plot, self.requester)

                def mute(story=story, plot=plot):
                    return change_mute(plot, self.requester, story.number)

                def resolve(story=story):
                    return threads.resolve(
                        StoryThread.objects.get(pk=story.pk),
                        self.owner,
                        "Ordered occurrence",
                    )

                if mute_first:
                    result, _ = self.overlap(mute, resolve)
                else:
                    _, result = self.overlap(resolve, mute)
                self.assertEqual(result, "muted")
                [activity] = PlotActivity.objects.filter(
                    thread=story, kind=PlotActivity.Kind.RESOLVED
                )
                self.assertTrue(
                    StoryThreadMute.objects.filter(character=self.requester, thread=story).exists()
                )
                self.assertEqual(
                    PlotNoticeReceipt.objects.filter(
                        activity=activity, character=self.requester
                    ).exists(),
                    not mute_first,
                )

    def test_stale_conclusion_and_archive_emit_only_actual_transitions(self):
        from evennia_plots.models import PlotActivity

        for first in ("archive", "conclude"):
            with self.subTest(first=first):
                plot = self.plot()
                staged = threads.add_thread(plot, self.owner, "Open during transition")
                stale = PlotThread.objects.get(pk=plot.pk)

                def later(first=first, stale=stale):
                    try:
                        return stale.conclude() if first == "archive" else stale.archive()
                    except ValueError as exc:
                        return exc

                _, result = self.overlap(getattr(plot, first), later)
                expected = {"opened", "closed", "archived"}
                if first == "archive":
                    self.assertIsInstance(result, ValueError)
                else:
                    self.assertIsNone(result)
                    expected.add("concluded")
                self.assertEqual(
                    set(PlotActivity.objects.filter(plot=plot).values_list("kind", flat=True)),
                    expected,
                )
                self.assertEqual(
                    PlotActivity.objects.filter(thread=staged, kind="closed").count(), 1
                )
                with self.assertRaises(ValueError):
                    plot.archive()
                self.assertEqual(PlotActivity.objects.filter(plot=plot, kind="archived").count(), 1)

    def test_same_sequel_and_carry_are_staged_once(self):
        from evennia_plots.models import PlotActivity, ThreadLink

        source, target = self.plot(), self.plot()
        old_thread = threads.add_thread(source, self.owner, "Open before conclusion")
        source.conclude()
        old_thread.refresh_from_db()
        first, second = self.overlap(
            lambda: ThreadLink.create_sequel(target, source, self.owner),
            lambda: ThreadLink.create_sequel(target, source, self.owner),
        )
        self.assertEqual((first[1], second[1]), (True, False))
        self.assertEqual(PlotActivity.objects.filter(plot=source, kind="sequel").count(), 1)
        (new_thread, _), loser = self.overlap(
            lambda: threads.carry(old_thread, self.owner, target),
            lambda: threads.carry(old_thread, self.owner, target),
        )
        self.assertIsInstance(loser, threads.ThreadError)
        self.assertEqual(PlotActivity.objects.filter(thread=old_thread, kind="carried").count(), 1)
        self.assertEqual(PlotActivity.objects.filter(thread=new_thread, kind="opened").count(), 1)

    def current_arc(self, *plots):
        """Create a current story arc holding *plots*."""
        PlotArc.objects.filter(is_current=True).delete()
        arc = PlotArc.create_arc("Race arc", self.owner)
        arc.is_current = True
        arc.save(update_fields=["is_current"])
        PlotThread.objects.filter(pk__in=[plot.pk for plot in plots]).update(arc=arc)
        return arc

    def ending(self, arc, **kwargs):
        """Return a call that concludes a fresh copy of *arc*, giving back any refusal."""

        def conclude():
            try:
                return PlotArc.objects.get(pk=arc.pk).conclude(self.owner, **kwargs)
            except (ArcPlotsChanged, ValueError) as exc:
                return exc

        return conclude

    def endings(self, plot):
        """Return the plot's status and how often an arc's end was logged on it."""
        plot = PlotThread.objects.get(pk=plot.pk)
        return plot.status, sum("with arc" in entry["action"] for entry in plot.staff_log)

    @ARC_SETTINGS
    def test_a_plot_that_joins_first_is_not_missed_by_the_arcs_end(self):
        for asked in (True, False):
            with self.subTest(asked=asked):
                arc = self.current_arc()
                plot = PlotThread.create_thread("Joining", self.owner)
                kwargs = {"confirmed": arc.plots_to_end()} if asked else {}
                _, result = self.overlap(
                    plot.activate, self.ending(arc, **kwargs), table="evennia_plots_plotarc"
                )
                arc.refresh_from_db()
                if asked:
                    self.assertIsInstance(result, ArcPlotsChanged)
                    self.assertEqual(result.plots.concluding, (plot,))
                    self.assertEqual(arc.status, PlotArc.Status.ACTIVE)
                    self.assertEqual(self.endings(plot), ("active", 0))
                else:
                    self.assertEqual(result.concluded, [plot])
                    self.assertEqual(self.endings(plot), ("concluded", 1))

    @ARC_SETTINGS
    def test_a_plot_activated_after_the_arc_ends_does_not_join_it(self):
        arc = self.current_arc()
        plot = PlotThread.create_thread("Too late", self.owner)
        self.overlap(self.ending(arc), plot.activate)
        plot.refresh_from_db()
        self.assertEqual((plot.status, plot.arc), (PlotThread.Status.ACTIVE, None))

    @ARC_SETTINGS
    def test_two_staff_ending_one_arc_end_its_plots_once(self):
        plot = self.plot()
        arc = self.current_arc(plot)
        concluded = signals.plot_thread_concluded
        with patch.object(concluded, "send", wraps=concluded.send) as send:
            first, second = self.overlap(
                self.ending(arc), self.ending(arc), table="evennia_plots_plotarc"
            )
        self.assertEqual(first.concluded, [plot])
        self.assertIsInstance(second, ValueError)
        send.assert_called_once()
        self.assertEqual(self.endings(plot), ("concluded", 1))

    @ARC_SETTINGS
    def test_owners_and_the_arcs_end_finish_each_plot_once(self):
        def refused(operation):
            try:
                return operation()
            except ValueError as exc:
                return exc

        active, proposed = self.plot(), PlotThread.create_thread("Unstarted", self.owner)
        for plot, act, expected in (
            (active, active.conclude_with_checklist, "concluded"),
            (proposed, lambda: proposed.activate(require_proposed=True), "archived"),
        ):
            with self.subTest(expected):
                arc = self.current_arc(plot)
                _, result = self.overlap(self.ending(arc), lambda act=act: refused(act))
                self.assertIsInstance(result, ValueError)
                self.assertEqual(self.endings(plot), (expected, 1))

        plot = self.plot()
        arc = self.current_arc(plot)
        _, outcome = self.overlap(
            plot.conclude_with_checklist, self.ending(arc), table="evennia_plots_plotarc"
        )
        self.assertEqual(outcome.concluded, [])
        self.assertEqual(self.endings(plot), ("concluded", 0))

    @ARC_SETTINGS
    def test_each_plot_is_saved_before_the_next_one_ends(self):
        first, second, third = self.plot(), self.plot(), self.plot()
        arc = self.current_arc(first, second, third)
        seen = []

        def look(thread, **kwargs):
            if thread.pk != second.pk:
                return
            with closing(sqlite3.connect(connections.databases["default"]["NAME"])) as db:
                seen.extend(
                    db.execute("SELECT status FROM evennia_plots_plotthread ORDER BY id").fetchall()
                )
            raise RuntimeError("Partner refused")

        signals.plot_thread_concluded.connect(look)
        self.addCleanup(signals.plot_thread_concluded.disconnect, look)
        with self.assertLogs("evennia", "ERROR"):
            outcome = self.ending(arc)()
        self.assertEqual(seen, [("concluded",), ("active",), ("active",)])
        self.assertEqual(outcome.concluded, [first, third])
        self.assertEqual(outcome.failed, [second])
        self.assertEqual(self.endings(second), ("active", 0))

    @ARC_SETTINGS
    def test_a_failing_commit_callback_does_not_hide_an_ended_plot(self):
        for error, level in (
            (RuntimeError("Follow-up failed"), "exception"),
            (OperationalError("database is locked"), "warning"),
        ):
            with self.subTest(error=error):
                first, second = self.plot(), self.plot()
                arc = self.current_arc(first, second)

                def fail(error=error):
                    raise error

                def follow_up(thread, first=first, fail=fail, **kwargs):
                    if thread.pk == first.pk:
                        transaction.on_commit(fail)

                signals.plot_thread_concluded.connect(follow_up)
                try:
                    with patch("evennia_plots.models.logger") as logger:
                        outcome = self.ending(arc)()
                finally:
                    signals.plot_thread_concluded.disconnect(follow_up)
                self.assertEqual([name for name, *_ in logger.method_calls], [level])
                self.assertEqual(outcome.concluded, [first, second])
                self.assertEqual(outcome.failed, [])
                self.assertEqual(self.endings(first), ("concluded", 1))

    @ARC_SETTINGS
    def test_a_commit_that_finds_the_database_locked_is_tried_again(self):
        for owner_ends_it in (False, True):
            with self.subTest(owner_ends_it=owner_ends_it):
                plot = self.plot()
                arc = self.current_arc(plot)
                connection = connections["default"]
                attempts = []

                def locked(connection=connection):
                    del connection.commit
                    raise OperationalError("database is locked")

                def lock_first_commit(thread, attempts=attempts, locked=locked, **kwargs):
                    attempts.append(thread)
                    if len(attempts) == 1:
                        connections["default"].commit = locked

                def between(_seconds, plot=plot, owner_ends_it=owner_ends_it):
                    if owner_ends_it:
                        PlotThread.objects.get(pk=plot.pk).conclude(self.owner)

                signals.plot_thread_concluded.connect(lock_first_commit)
                try:
                    with (
                        patch("evennia_plots.models.sleep", side_effect=between) as waited,
                        patch("evennia_plots.models.logger") as logger,
                    ):
                        outcome = self.ending(arc)()
                finally:
                    signals.plot_thread_concluded.disconnect(lock_first_commit)
                waited.assert_called_once()
                self.assertEqual(len(attempts), 2)
                self.assertEqual(logger.method_calls, [])
                self.assertEqual(outcome.failed, [])
                self.assertEqual(self.endings(plot), ("concluded", 0 if owner_ends_it else 1))
                if owner_ends_it:
                    self.assertEqual(outcome.concluded, [])
                else:
                    [ended] = outcome.concluded
                    saved = PlotThread.objects.get(pk=plot.pk)
                    self.assertEqual(ended.concluded_at, saved.concluded_at)
                    self.assertEqual(ended.staff_log, saved.staff_log)
