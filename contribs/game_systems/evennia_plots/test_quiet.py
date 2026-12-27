# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for plot activity, quiet plots and arc currency periods.

Partner packages are imported inside the tests that need them, so this module
loads in games without Calendar, Lore, Scenes, Boards or Jobs.

EvenniaTest defaults: account/char1 is staff (Developer); account2/char2 isn't.
"""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from itertools import product
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError, connection, connections, router, transaction
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest

from evennia_links import topic_writers
from evennia_plots import commands, follows, quiet, signals, threads
from evennia_plots import models as plot_models
from evennia_plots.admin import PlotUpdateInline
from evennia_plots.checks import check_quiet_setting
from evennia_plots.commands import CmdArc, CmdPlot, CmdThread
from evennia_plots.models import (
    ArcCurrencyPeriod,
    PlotActivity,
    PlotArc,
    PlotBoardLink,
    PlotCalendarLink,
    PlotNoticeReceipt,
    PlotTag,
    PlotThread,
    PlotUpdate,
    PlotUpdateVersion,
    ScenePlotLink,
    StoryCalendarLink,
    StoryThread,
    ThreadLink,
    lock_plot_parents,
)
from evennia_plots.test_follow_admin import AdminFormMixin

# The plot pages reverse their own routes. Named, not imported: a game without
# the web extra still runs QuietWithoutPartnersTests.
URLS = "evennia_plots.tests"

PLOT_TABLE = PlotThread._meta.db_table


def make_plot(creator=None, name="The Drowned Bell", days=None, **kwargs):
    """Create an active plot whose last activity was *days* ago."""
    plot = PlotThread.create_thread(name=name, creator=creator, **kwargs)
    plot.activate()
    return backdate(plot, days) if days is not None else plot


def backdate(plot, days):
    PlotThread.objects.filter(pk=plot.pk).update(
        last_activity_at=timezone.now() - timedelta(days=days)
    )
    plot.refresh_from_db()
    return plot


class WebMixin:
    def web_request(self, path="/plots/", *, user=None, data=None):
        factory = RequestFactory()
        request = factory.get(path) if data is None else factory.post(path, data)
        request.user = AnonymousUser() if user is None else user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request._messages = _Messages()
        return request

    def web(self, view, path="/plots/", *, user=None, puppet=None, data=None, **kwargs):
        request = self.web_request(path, user=user, data=data)
        if user is None:
            return view.as_view()(request, **kwargs)
        with patch.object(user, "get_all_puppets", return_value=[puppet] if puppet else []):
            return view.as_view()(request, **kwargs)

    def html(self, view, path="/plots/", **kwargs):
        response = self.web(view, path, **kwargs)
        return response.render().content.decode()


class _Messages(list):
    """Stands in for Django's message storage, which RequestFactory doesn't add."""

    def add(self, level, message, extra_tags=""):
        self.append(message)


# ---------------------------------------------------------------------------
# Which arc is current, and since when
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=URLS)
class ArcCurrencyTests(WebMixin, EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.first = PlotArc.create_arc("First", self.char1)
        self.second = PlotArc.create_arc("Second", self.char1, arc_type="downtime")

    def make_current(self, arc):
        arc.is_current = True
        arc.save(update_fields=["is_current"])

    def assertCurrent(self, *arcs):
        """The open period, if any, belongs to these arcs."""
        rows = ArcCurrencyPeriod.objects.filter(ended_at=None).values_list("arc_id", "arc_type")
        self.assertEqual(list(rows), [(arc.pk, arc.arc_type) for arc in arcs])

    def post(self, view, arc, data=None):
        response = self.web(view, user=self.account, puppet=self.char1, data=data or {}, pk=arc.pk)
        self.assertEqual(response.status_code, 302)
        arc.refresh_from_db()

    def test_command_sets_and_clears_the_current_arc(self):
        self.call(CmdArc(), f"/current #{self.first.arc_number}", caller=self.char1)
        self.assertCurrent(self.first)
        self.call(CmdArc(), "/uncurrent", caller=self.char1)
        self.assertCurrent()
        self.assertEqual(ArcCurrencyPeriod.objects.count(), 1)

    def test_web_sets_and_clears_the_current_arc(self):
        from evennia_plots.views import PlotArcClearCurrentView, PlotArcSetCurrentView

        self.post(PlotArcSetCurrentView, self.first)
        self.assertCurrent(self.first)
        self.post(PlotArcClearCurrentView, self.first)
        self.assertCurrent()

    def test_switching_arcs_closes_one_period_and_opens_another(self):
        from evennia_plots.views import PlotArcSetCurrentView

        def command(arc):
            self.call(CmdArc(), f"/current #{arc.arc_number}", caller=self.char1)

        for name, switch in (
            ("command", command),
            ("web", lambda arc: self.post(PlotArcSetCurrentView, arc)),
        ):
            with self.subTest(name):
                PlotArc.objects.get(pk=self.second.pk).delete()
                self.second = PlotArc.create_arc("Second", self.char1, arc_type="downtime")
                ArcCurrencyPeriod.objects.all().delete()
                self.first.refresh_from_db()
                self.make_current(self.first)
                switch(self.second)
                closed = ArcCurrencyPeriod.objects.get(ended_at__isnull=False)
                opened = ArcCurrencyPeriod.objects.get(ended_at=None)
                self.assertEqual((closed.arc, opened.arc), (self.first, self.second))
                self.assertLessEqual(closed.ended_at, opened.started_at)

    def test_type_change_while_current_shares_one_timestamp(self):
        from evennia_plots.views import PlotArcEditView

        def command(arc):
            self.call(CmdArc(), f"/type #{arc.arc_number}=downtime", caller=self.char1)

        def web(arc):
            self.post(PlotArcEditView, arc, {"name": arc.name, "arc_type": "downtime"})

        for name, change in (("command", command), ("web", web)):
            with self.subTest(name):
                arc = PlotArc.create_arc(name, self.char1)
                PlotArc.objects.get(pk=self.first.pk).conclude()
                self.make_current(arc)
                change(arc)
                periods = ArcCurrencyPeriod.objects.filter(arc=arc)
                closed = periods.get(ended_at__isnull=False)
                opened = periods.get(ended_at=None)
                self.assertEqual((closed.arc_type, opened.arc_type), ("story", "downtime"))
                self.assertEqual(closed.ended_at, opened.started_at)
                arc.refresh_from_db()
                arc.conclude()

    def test_concluding_or_deleting_the_current_arc_closes_its_period(self):
        self.make_current(self.first)
        self.first.conclude()
        self.assertCurrent()

        self.make_current(self.second)
        self.second.delete()
        self.assertCurrent()
        kept = ArcCurrencyPeriod.objects.get(arc=None)
        self.assertEqual(kept.arc_type, "downtime")
        self.assertIsNotNone(kept.ended_at)

    def test_deleting_through_a_queryset_closes_the_period(self):
        self.make_current(self.second)
        PlotArc.objects.filter(pk=self.second.pk).delete()
        self.assertCurrent()

    def test_repeated_and_unrelated_saves_keep_one_period(self):
        self.make_current(self.first)
        started = ArcCurrencyPeriod.objects.get().started_at
        self.make_current(self.first)
        self.first.name = "Renamed"
        self.first.save()
        self.second.arc_type = "story"
        self.second.save()
        self.assertEqual(ArcCurrencyPeriod.objects.get().started_at, started)

    def test_archiving_the_current_arc_leaves_it_current(self):
        self.make_current(self.first)
        self.first.archive()
        self.assertCurrent(self.first)

    def test_rolled_back_switch_leaves_the_periods_alone(self):
        self.make_current(self.first)
        before = list(ArcCurrencyPeriod.objects.values())
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.first.is_current = False
            self.first.save(update_fields=["is_current"])
            self.make_current(self.second)
            raise RuntimeError
        self.assertEqual(list(ArcCurrencyPeriod.objects.values()), before)

    def test_second_open_period_is_rejected(self):
        now = timezone.now()
        ArcCurrencyPeriod.objects.create(arc=self.first, arc_type="story", started_at=now)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArcCurrencyPeriod.objects.create(arc=self.second, arc_type="downtime", started_at=now)
        ArcCurrencyPeriod.objects.create(
            arc=self.second, arc_type="downtime", started_at=now, ended_at=now
        )

    def test_unrelated_save_skips_sync(self):
        with patch.object(ArcCurrencyPeriod, "sync") as sync:
            self.first.save(update_fields=["description"])
            sync.assert_not_called()
            self.first.save()
            self.first.save(update_fields=["is_current"])
            self.first.save(update_fields=(name for name in ["name", "arc_type"]))
        self.assertEqual(sync.call_count, 3)

    def test_sync_reads_again_after_locking(self):
        self.make_current(self.first)
        with CaptureQueriesContext(connection) as queries:
            ArcCurrencyPeriod.sync("default")
        reads = [query["sql"] for query in queries if query["sql"].startswith("SELECT")]
        self.assertEqual(len(reads), 3)
        periods, arcs = ArcCurrencyPeriod._meta.db_table, PlotArc._meta.db_table
        for sql, table in zip(reads, (periods, arcs, periods), strict=True):
            self.assertIn(f'FROM "{table}"', sql)


# ---------------------------------------------------------------------------
# What counts as activity
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=URLS)
class RecordActivityTests(WebMixin, EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.plot = make_plot(self.char1, days=100)

    def assertWakes(self, action, plot=None):
        plot = backdate(plot or self.plot, 100)
        action()
        plot.refresh_from_db()
        self.assertLess(timezone.now() - plot.last_activity_at, timedelta(minutes=1))

    def assertAsleep(self, action, plot=None):
        plot = backdate(plot or self.plot, 100)
        before = plot.last_activity_at
        result = action()
        plot.refresh_from_db()
        self.assertEqual(plot.last_activity_at, before)
        return result

    def thread(self, title="Who rang it?", plot=None):
        return threads.add_thread(plot or self.plot, self.char1, title)

    def request(self):
        threads.set_contribution_policy(self.plot, self.char1, "request")
        return threads.add_thread(self.plot, self.char2, "Asked for")

    def loose_end(self):
        """Return a loose end in a concluded plot, and that plot's sequel."""
        source = make_plot(self.char1, "Source")
        thread = self.thread("Unfinished", source)
        source.conclude()
        target = make_plot(self.char1, "Sequel")
        ThreadLink.create_sequel(target, source, self.char1)
        thread.refresh_from_db()
        return thread, target

    # -- moving forward only ------------------------------------------------

    def test_older_times_never_move_it_back(self):
        self.plot.record_activity()
        stored = PlotThread.objects.get(pk=self.plot.pk).last_activity_at
        self.plot.record_activity(at=timezone.now() - timedelta(days=5))
        self.assertEqual(PlotThread.objects.get(pk=self.plot.pk).last_activity_at, stored)
        self.assertEqual(self.plot.last_activity_at, stored)

    def test_a_stale_copy_does_not_overwrite_it(self):
        stale = PlotThread.objects.get(pk=self.plot.pk)
        self.plot.record_activity()
        stale.name = "Renamed"
        stale.save(update_fields=["name"])
        stale.refresh_from_db()
        self.assertEqual(stale.last_activity_at, self.plot.last_activity_at)

    def test_a_failed_write_takes_its_timestamp_with_it(self):
        def fail(**kwargs):
            raise RuntimeError

        def write():
            with self.assertRaises(RuntimeError):
                PlotUpdate.create_update(self.plot, self.char1, "Lost")

        signals.plot_update_created.connect(fail)
        self.addCleanup(signals.plot_update_created.disconnect, fail)
        self.assertAsleep(write)
        self.assertFalse(self.plot.updates.exists())

    # -- lifecycle and updates ----------------------------------------------

    def test_activation_counts_once(self):
        plot = PlotThread.create_thread("Proposed", self.char1)
        self.assertWakes(plot.activate, plot)
        self.assertEqual(plot.status, "active")
        with patch.object(PlotThread, "record_activity") as record:
            plot.activate()
        record.assert_not_called()

    def test_a_failed_activation_restores_the_instance(self):
        def fail(**kwargs):
            raise RuntimeError

        plot = PlotThread.create_thread("Proposed", self.char1)
        signals.plot_thread_activated.connect(fail)
        self.addCleanup(signals.plot_thread_activated.disconnect, fail)
        with self.assertRaises(RuntimeError):
            plot.activate()
        self.assertEqual(plot.status, "proposed")

    def test_updates_and_notes(self):
        for kind in ("ic", "ooc"):
            with self.subTest(kind):
                self.assertWakes(
                    lambda kind=kind: PlotUpdate.create_update(self.plot, self.char1, "x", kind)
                )

    def edit_in_game(self, block, text):
        self.char1.attributes.add("plots_update_editor", {"mode": "edit", "block_pk": block.pk})
        with patch.object(self.char1, "msg"):
            self.assertTrue(commands._update_save(self.char1, text))

    def edit_on_web(self, block, text, kind="ic"):
        from evennia_plots.views import PlotUpdateEditView

        response = self.web(
            PlotUpdateEditView,
            user=self.account,
            puppet=self.char1,
            data={"content": text, "update_type": kind},
            pk=self.plot.pk,
            update_id=block.pk,
        )
        self.assertEqual(response.status_code, 302)

    def test_edited_updates(self):
        block = PlotUpdate.create_update(self.plot, self.char1, "First")
        self.assertWakes(lambda: self.edit_in_game(block, "Second"))
        block.refresh_from_db()
        self.assertEqual((block.content, block.versions.count()), ("Second", 0))

        self.assertWakes(lambda: self.edit_on_web(block, "Third"))
        self.assertWakes(lambda: self.edit_on_web(block, "Third", "ooc"))
        block.refresh_from_db()
        self.assertEqual((block.content, block.update_type), ("Third", "ooc"))
        versions = block.versions.order_by("version_number")
        self.assertEqual(list(versions.values_list("content", flat=True)), ["Second", "Third"])

    def test_unchanged_edit_does_not_wake(self):
        block = PlotUpdate.create_update(self.plot, self.char1, "Same")
        self.assertAsleep(lambda: self.edit_in_game(block, " Same "))
        self.assertAsleep(lambda: self.edit_on_web(block, "Same"))
        block.refresh_from_db()
        self.assertIsNone(block.edited_at)
        self.assertFalse(PlotUpdateVersion.objects.exists())

    def test_line_endings_are_not_a_change(self):
        """Browsers send CRLF; the in-game editor stores LF."""
        block = PlotUpdate.create_update(self.plot, self.char1, "One\nTwo")
        self.assertAsleep(lambda: self.edit_on_web(block, "One\r\nTwo"))
        block.refresh_from_db()
        self.assertEqual((block.content, block.edited_at), ("One\nTwo", None))
        self.assertFalse(PlotUpdateVersion.objects.exists())

        self.assertWakes(lambda: self.edit_on_web(block, "One\r\nThree"))
        block.refresh_from_db()
        self.assertEqual(block.content, "One\nThree")

        # Updates written on the web keep the browser's line endings until edited.
        block = PlotUpdate.create_update(self.plot, self.char1, "One\r\nTwo")
        self.assertAsleep(lambda: self.edit_in_game(block, "One\nTwo"))

    def test_a_diff_ignores_line_endings(self):
        from evennia_plots.views import PlotUpdateDiffView

        block = PlotUpdate.create_update(self.plot, self.char1, "One\r\nTwo")
        self.edit_on_web(block, "One\r\nThree")
        page = self.web(
            PlotUpdateDiffView,
            user=self.account,
            puppet=self.char1,
            pk=self.plot.pk,
            update_id=block.pk,
            version_number=1,
        )
        lines = [line for _, line in page.context_data["diff_lines"]]
        self.assertEqual([line.strip() for line in lines[-3:]], ["One", "-Two", "+Three"])

    def test_arc_updates_do_not_wake_member_plots(self):
        arc = PlotArc.create_arc("Winter", self.char1)
        self.plot.arc = arc
        self.plot.save(update_fields=["arc"])

        def write():
            block = PlotUpdate.create_update(arc, self.char1, "Snow")
            self.edit_in_game(block, "More snow")
            block.refresh_from_db()
            self.assertEqual(block.content, "More snow")

        self.assertAsleep(write)

    # -- threads ------------------------------------------------------------

    def test_thread_transitions(self):
        self.assertWakes(self.thread)
        thread = self.thread()
        for name, action in (
            ("resolve", lambda: threads.resolve(thread, self.char1, "The wind")),
            ("reopen", lambda: threads.reopen(thread, self.char1)),
            ("drop", lambda: threads.drop(thread, self.char1)),
        ):
            with self.subTest(name):
                self.assertWakes(action)

    def test_request_wakes_but_decline_does_not(self):
        self.assertWakes(self.request)
        request = StoryThread.objects.get()
        self.assertAsleep(lambda: threads.decline(request, self.char1))
        request = self.request()
        self.assertWakes(lambda: threads.accept(request, self.char1))
        request = self.request()
        self.assertAsleep(lambda: threads.withdraw(request, self.char2))

    def test_carry_wakes_target_only(self):
        thread, target = self.loose_end()
        source = backdate(thread.plot, 100)
        before = source.last_activity_at
        self.assertWakes(lambda: threads.carry(thread, self.char1, target), target)
        source.refresh_from_db()
        self.assertEqual(source.last_activity_at, before)

    # -- links --------------------------------------------------------------

    def linkers(self):
        """Yield (name, link function taking an optional thread) for installed partners."""
        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(title="Harbor", creator=self.char1)
            yield (
                "scene",
                lambda thread=None: ScenePlotLink.create_link(
                    scene, self.plot, linked_by=self.char1, story_thread=thread
                ),
            )
        if apps.is_installed("evennia_boards"):
            from evennia_boards.models import Board, Post

            board = Board.objects.create(name="Notices")
            post = Post.create_post(board, self.char1, "Reward", "Coin")
            yield (
                "post",
                lambda thread=None: PlotBoardLink.create_link(
                    self.plot, post, linked_by=self.char1, story_thread=thread
                ),
            )
        if apps.is_installed("evennia_calendar"):
            event = make_event(1, creator=self.char1)
            yield (
                "event",
                lambda thread=None: PlotCalendarLink.create_link(
                    self.plot, event, linked_by=self.char1, story_thread=thread
                ),
            )
        if apps.is_installed("evennia_lore"):
            from evennia_lore.models import LoreEntry
            from evennia_lore.plot_links import create_link

            entry = LoreEntry.objects.create(
                entry_number=1, title="Tides", author=self.char1, status="draft"
            )
            yield (
                "lore",
                lambda thread=None: create_link(entry, self.plot, self.char1, thread),
            )

    def test_whole_plot_links(self):
        for name, link in self.linkers():
            with self.subTest(name):
                self.assertWakes(link)
                _, created = self.assertAsleep(link)
                self.assertFalse(created)

    def test_thread_scoped_link_wakes_plot(self):
        thread = self.thread()
        for name, link in self.linkers():
            with self.subTest(name):
                self.assertWakes(lambda link=link: link(thread))
                self.assertAsleep(lambda link=link: link(thread))

    def test_fixture_suppression_still_records(self):
        from evennia_plots.activity import suppress_fixture_activity

        for name, link in self.linkers():
            with self.subTest(name), suppress_fixture_activity():
                self.assertWakes(link)

    # -- everything else ----------------------------------------------------

    def test_non_activity_does_not_wake(self):
        from evennia_plots.views import PlotDetailView

        thread = self.thread()
        other = make_plot(self.char1, "Other")

        def attribute(name, value):
            setattr(self.plot, name, value)
            self.plot.save(update_fields=[name])

        number = self.plot.plot_number
        for name, action in (
            ("follow", lambda: follows.change_follow(self.plot, self.char2)),
            ("mute", lambda: follows.change_mute(self.plot, self.char2, thread.number)),
            ("unfollow", lambda: follows.change_follow(self.plot, self.char2, follow=False)),
            ("interest", lambda: threads.toggle_interest(thread, self.char2)),
            ("lead", lambda: threads.toggle_lead(thread, self.char2)),
            ("view", lambda: self.call(CmdPlot(), f"#{number}", caller=self.char2)),
            ("web view", lambda: self.html(PlotDetailView, pk=self.plot.pk)),
            ("detail", lambda: threads.set_detail(thread, self.char1, "Listen")),
            ("seal", lambda: threads.seal(thread, self.char1, "The king")),
            ("tagline", lambda: attribute("description", "Ding")),
            ("privacy", lambda: attribute("privacy", "invite_only")),
            ("policy", lambda: threads.set_contribution_policy(self.plot, self.char1, "owners")),
            ("owner", lambda: threads.add_owner(self.plot, self.char1, self.char2)),
            ("tag", lambda: self.call(CmdPlot(), f"/tag #{number}=Bells", caller=self.char1)),
            ("sequel", lambda: ThreadLink.create_sequel(self.plot, other, self.char1)),
            ("conclude", self.plot.conclude),
        ):
            with self.subTest(name):
                self.assertAsleep(action)


class ActivityAdminTests(AdminFormMixin, EvenniaTest):
    """Repairs made in the admin follow the same rules as play."""

    def setUp(self):
        super().setUp()
        self.account.is_staff = self.account.is_superuser = True
        self.account.save(update_fields=["is_staff", "is_superuser"])
        self.factory = RequestFactory()
        self.plot = make_plot(self.char1, days=100)

    def change(self, obj, changes, *, wakes):
        """Save *obj*'s page, or the add page when *obj* is a model."""
        backdate(self.plot, 100)
        save = self._add if isinstance(obj, type) else self._change
        with override_settings(ROOT_URLCONF="evennia_plots.test_follow_admin"):
            save(obj, changes)
        self.plot.refresh_from_db()
        woke = timezone.now() - self.plot.last_activity_at < timedelta(minutes=1)
        self.assertEqual(woke, wakes, changes)

    def test_plot_page(self):
        thread = threads.add_thread(self.plot, self.char1, "Who?")
        PlotUpdate.create_update(self.plot, self.char1, "First")
        self.change(self.plot, {"name": "Renamed"}, wakes=False)
        self.change(self.plot, {"story_threads-0-title": "Who rang?"}, wakes=False)
        self.change(self.plot, {"updates-0-content": "Second"}, wakes=True)
        self.change(self.plot, {"story_threads-0-status": "resolved"}, wakes=True)
        self.change(self.plot, {"story_threads-0-status": "declined"}, wakes=False)
        thread.refresh_from_db()
        self.assertEqual(thread.status, "declined")

    def test_line_endings_are_not_a_change(self):
        update = PlotUpdate.create_update(self.plot, self.char1, "One\nTwo")
        text = "One\r\nTwo"
        self.change(self.plot, {"name": "Renamed", "updates-0-content": text}, wakes=False)
        self.change(update, {"author_name": "Someone", "content": text}, wakes=False)
        update.refresh_from_db()
        self.assertEqual((update.author_name, update.content), ("Someone", "One\nTwo"))
        self.change(self.plot, {"updates-0-content": "One\r\nThree"}, wakes=True)
        self.change(update, {"content": "One\r\nFour"}, wakes=True)
        update.refresh_from_db()
        self.assertEqual(update.content, "One\nFour")

    def test_an_update_stored_with_crlf(self):
        """Updates posted on the web keep the browser's line endings."""
        update = PlotUpdate.create_update(self.plot, self.char1, "One\r\nTwo")
        for name, obj, changes, wakes in (
            ("rename the plot", self.plot, {"name": "Renamed"}, False),
            ("save the update unchanged", update, {}, False),
            ("edit on the plot page", self.plot, {"updates-0-content": "One\r\nThree"}, True),
            ("edit on its own page", update, {"content": "One\r\nThree"}, True),
        ):
            with self.subTest(name):
                PlotUpdate.objects.filter(pk=update.pk).update(content="One\r\nTwo")
                self.change(obj, changes, wakes=wakes)

    def test_added_links(self):
        for model, field in (
            (ScenePlotLink, "scene_id"),
            (PlotCalendarLink, "event_id"),
            (PlotBoardLink, "post_id"),
        ):
            with self.subTest(model.__name__):
                self.change(model, {field: 5, "thread": self.plot.pk}, wakes=True)
                self.assertTrue(model.objects.filter(**{field: 5}, thread=self.plot).exists())

    def test_an_added_inline_row(self):
        # The stock inline leaves out the required block number, so only a game
        # that makes it editable can add a row there.
        with (
            patch.object(PlotUpdateInline, "fields", ["block_number", "update_type", "content"]),
            patch.object(PlotUpdateInline, "readonly_fields", []),
        ):
            row = {"block_number": 1, "update_type": "ic", "content": "New"}
            data = {f"updates-0-{name}": value for name, value in row.items()}
            self.change(self.plot, {"updates-TOTAL_FORMS": 1, **data}, wakes=True)
        self.assertEqual(self.plot.updates.get().content, "New")

    def assertPlotsLockedFirst(self, obj, changes, *plots):
        """Saving writes the row only after these plots are locked in key order."""
        model = obj if isinstance(obj, type) else type(obj)
        writes = (f'UPDATE "{model._meta.db_table}"', f'INSERT INTO "{model._meta.db_table}"')
        with (
            CaptureQueriesContext(connection) as queries,
            patch.object(plot_models, "lock_plot_parents", wraps=lock_plot_parents) as lock,
            override_settings(ROOT_URLCONF="evennia_plots.test_follow_admin"),
        ):
            (self._add if isinstance(obj, type) else self._change)(obj, changes)
        lock.assert_called()
        self.assertEqual(sorted(lock.call_args_list[0].args[0]), sorted(p.pk for p in plots))
        statements = [query["sql"] for query in queries]
        locked = next(
            i for i, sql in enumerate(statements) if sql.startswith(f'UPDATE "{PLOT_TABLE}"')
        )
        written = next(i for i, sql in enumerate(statements) if sql.startswith(writes))
        self.assertLess(locked, written)

    def test_plots_are_locked_before_the_row_is_written(self):
        other = make_plot(self.char1, "Other")
        update = PlotUpdate.create_update(self.plot, self.char1, "First")
        self.assertPlotsLockedFirst(update, {"content": "Second"}, self.plot)
        self.assertPlotsLockedFirst(update, {"thread": other.pk}, self.plot, other)
        for model, field in (
            (ScenePlotLink, "scene_id"),
            (PlotCalendarLink, "event_id"),
            (PlotBoardLink, "post_id"),
        ):
            with self.subTest(model.__name__):
                self.assertPlotsLockedFirst(model, {field: 5, "thread": self.plot.pk}, self.plot)
                link = model.objects.get(**{field: 5})
                self.assertPlotsLockedFirst(link, {field: 6}, self.plot)
                self.assertPlotsLockedFirst(link, {"thread": other.pk}, self.plot, other)

    def test_topics_guard_is_entered_before_the_plot_lock(self):
        """Play takes the two in this order, so the admin must as well."""
        events = []
        topic_write = topic_writers.topic_write

        @contextmanager
        def guard(*args):
            with topic_write(*args) as using:
                events.append("topics")
                yield using
                events.append("topics released")

        def lock(*args):
            events.append("plot")
            return lock_plot_parents(*args)

        for model, field in ((ScenePlotLink, "scene_id"), (PlotBoardLink, "post_id")):
            link = model.objects.create(thread=self.plot, **{field: 5})
            for obj, changes in (
                (model, {field: 6, "thread": self.plot.pk}),
                (link, {field: 7}),
            ):
                events.clear()
                with (
                    self.subTest(model.__name__, adding=obj is model),
                    patch.object(topic_writers, "topic_write", guard),
                    patch.object(plot_models, "lock_plot_parents", lock),
                ):
                    self.change(obj, changes, wakes=True)
                    self.assertEqual(events, ["topics", "plot", "topics released"])

    def test_a_missing_plot_is_a_form_error(self):
        link = PlotCalendarLink.objects.create(thread=self.plot, event_id=5)
        with override_settings(ROOT_URLCONF="evennia_plots.test_follow_admin"):
            for value in ("", "x", self.plot.pk + 100):
                with self.subTest(value):
                    self.assertEqual(self._post(link, {"thread": value}).status_code, 200)

    def test_plot_status(self):
        self.change(self.plot, {"status": "proposed"}, wakes=False)
        self.change(self.plot, {"status": "active"}, wakes=True)

    def test_standalone_pages(self):
        thread = threads.add_thread(self.plot, self.char1, "Who?")
        update = PlotUpdate.create_update(self.plot, self.char1, "First")
        link = PlotCalendarLink.objects.create(thread=self.plot, event_id=5)
        self.change(thread, {"detail": "Listen"}, wakes=False)
        self.change(thread, {"status": "dropped"}, wakes=True)
        self.change(update, {"author_name": "Someone"}, wakes=False)
        self.change(update, {"content": "Second"}, wakes=True)
        self.change(link, {"advance_notice_met": "on"}, wakes=False)
        self.change(link, {"event_id": 6}, wakes=True)

    def test_arc_updates_have_no_plot_to_wake(self):
        update = PlotUpdate.create_update(PlotArc.create_arc("Arc", self.char1), self.char1, "x")
        with patch.object(plot_models, "lock_plot_parents") as lock:
            self.change(update, {"content": "Second"}, wakes=False)
        lock.assert_not_called()
        update.refresh_from_db()
        self.assertEqual(update.content, "Second")

    def test_periods_are_read_only(self):
        from django.contrib import admin

        page = admin.site._registry[ArcCurrencyPeriod]
        request = SimpleNamespace(user=self.account)
        self.assertFalse(page.has_add_permission(request))
        self.assertFalse(page.has_change_permission(request))
        self.assertFalse(page.has_delete_permission(request))


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def make_event(days, *, cancelled=False, creator=None):
    """Create a calendar event *days* from now; negative is in the past."""
    from evennia_calendar.models import CalendarEvent

    return CalendarEvent.objects.create(
        title="Vigil",
        creator=creator,
        scheduled_time=timezone.now() + timedelta(days=days),
        is_cancelled=cancelled,
    )


def add_period(start, end=None, arc_type="downtime"):
    """Record an arc as current from *start* to *end* days ago."""
    now = timezone.now()
    return ArcCurrencyPeriod.objects.create(
        arc_type=arc_type,
        started_at=now - timedelta(days=start),
        ended_at=None if end is None else now - timedelta(days=end),
    )


class QuietAssertions:
    def quiet_date(self, plot):
        """The single-plot answer, after checking that the lists agree with it."""
        [marked] = quiet.mark_quiet([PlotThread.objects.get(pk=plot.pk)])
        rows = PlotThread.objects.filter(pk=plot.pk)
        self.assertEqual(quiet.only_quiet(rows).exists(), marked.quiet_since is not None)
        self.assertEqual(quiet.exclude_quiet(rows).exists(), marked.quiet_since is None)
        return marked.quiet_since

    def assertQuiet(self, plot, days):
        """*plot* is quiet, and was last active *days* ago."""
        expected = timezone.localdate(timezone.now() - timedelta(days=days))
        self.assertEqual(self.quiet_date(plot), expected)

    def assertAwake(self, plot):
        self.assertIsNone(self.quiet_date(plot))


class QuietRuleTests(QuietAssertions, EvenniaTest):
    def test_default_period_is_sixty_days(self):
        with override_settings():
            if hasattr(settings, "PLOTS_QUIET_AFTER_DAYS"):
                del settings.PLOTS_QUIET_AFTER_DAYS
            self.assertEqual(quiet.quiet_after_days(), 60)
        self.assertAwake(make_plot(days=59))
        self.assertQuiet(make_plot(days=61), 61)

    @override_settings(PLOTS_QUIET_AFTER_DAYS=5)
    def test_period_is_configurable(self):
        self.assertAwake(make_plot(days=4))
        self.assertQuiet(make_plot(days=6), 6)

    def test_exact_boundary_is_not_quiet(self):
        now = timezone.now()
        plot = make_plot()
        cutoff = quiet.quiet_cutoff(now=now)
        self.assertEqual(cutoff, now - timedelta(days=60))
        rows = PlotThread.objects.filter(quiet.quiet_q(now=now))
        for at, expected in ((cutoff, False), (cutoff - timedelta(microseconds=1), True)):
            PlotThread.objects.filter(pk=plot.pk).update(last_activity_at=at)
            self.assertEqual(rows.exists(), expected)
        if not apps.is_installed("evennia_calendar"):
            return
        event = make_event(-60)
        PlotCalendarLink.objects.create(thread=plot, event_id=event.pk)
        for at, expected in ((cutoff, False), (cutoff - timedelta(microseconds=1), True)):
            type(event).objects.filter(pk=event.pk).update(scheduled_time=at)
            self.assertEqual(rows.exists(), expected)

    def test_only_active_plots(self):
        plot = make_plot(days=100)
        self.assertQuiet(plot, 100)
        for status in ("proposed", "concluded", "archived"):
            PlotThread.objects.filter(pk=plot.pk).update(status=status)
            self.assertAwake(plot)

    def test_marks_are_worked_out_again_each_time(self):
        plot = make_plot(days=100)
        quiet.mark_quiet([plot])
        self.assertIsNotNone(plot.quiet_since)
        plot.record_activity()
        quiet.mark_quiet([plot])
        self.assertIsNone(plot.quiet_since)

    @override_settings(PLOTS_QUIET_AFTER_DAYS=None)
    def test_none_disables(self):
        plot = make_plot(days=1000)
        self.assertAwake(plot)
        self.assertEqual(check_quiet_setting(), [])
        with self.assertNumQueries(0):
            self.assertIsNone(quiet.quiet_q())
            quiet.mark_quiet([plot])

    def test_invalid_settings_disable_and_warn(self):
        plot = make_plot(days=100)
        for value in (True, False, 0, -1, 1.5, "60", 36501):
            with self.subTest(value=value), override_settings(PLOTS_QUIET_AFTER_DAYS=value):
                self.assertAwake(plot)
                self.assertEqual(
                    [check.id for check in check_quiet_setting()], ["evennia_plots.W001"]
                )
        with override_settings(PLOTS_QUIET_AFTER_DAYS=36500):
            self.assertAwake(plot)
            self.assertEqual(check_quiet_setting(), [])

    def test_check_is_registered(self):
        from django.core.checks.registry import registry

        self.assertIn(check_quiet_setting, registry.registered_checks)

    def test_list_and_single_plot_agree_on_state_and_date(self):
        """Compare every combination with the rule worked out in plain Python."""
        with_events = apps.is_installed("evennia_calendar")
        events = (None, 5, -30, -80, -200) if with_events else (None,)
        breaks = ((), ((50, 20),), ((90, 75), (10, None)))
        for index, (days, whole, scoped, periods) in enumerate(
            product((10, 65, 150), events, events, breaks)
        ):
            ArcCurrencyPeriod.objects.all().delete()
            for period in periods:
                add_period(*period)
            plot = make_plot(name=f"Plot {index}", days=days)
            moments = [days]
            if whole is not None:
                event = make_event(whole)
                PlotCalendarLink.objects.create(thread=plot, event_id=event.pk)
                moments.append(-whole)
            if scoped is not None:
                story = StoryThread.objects.create(plot=plot, number=1, title="T", status="open")
                event = make_event(scoped)
                StoryCalendarLink.objects.create(story_thread=story, event_id=event.pk)
                moments.append(-scoped)
            latest = min(moments)
            paused = sum(
                max(0, min(start, latest) - (end or 0)) for start, end in periods if latest > 0
            )
            with self.subTest(days=days, whole=whole, scoped=scoped, periods=periods):
                if latest - paused > 60:
                    self.assertQuiet(plot, latest)
                else:
                    self.assertAwake(plot)

    def test_going_quiet_sends_nothing(self):
        """Move the clock past the cutoff and read every list."""
        plot = make_plot(self.char1, days=59)
        follows.change_follow(plot, self.char2)
        if apps.is_installed("evennia_calendar"):
            passed = make_plot(self.char1, "Event just passed", days=59)
            event = make_event(-59)
            PlotCalendarLink.objects.create(thread=passed, event_id=event.pk)
        plots = PlotThread.objects.all()
        self.assertFalse(quiet.only_quiet(plots).exists())
        before = PlotActivity.objects.count(), PlotNoticeReceipt.objects.count()
        later = timezone.now() + timedelta(days=2)
        clock = SimpleNamespace(now=lambda: later, localdate=timezone.localdate)
        with (
            patch.object(quiet, "timezone", clock),
            patch.object(type(self.char1), "msg") as message,
        ):
            self.assertEqual(quiet.only_quiet(plots).count(), plots.count())
            self.assertFalse(quiet.exclude_quiet(plots).exists())
            self.assertTrue(all(row.quiet_since for row in quiet.mark_quiet(plots)))
        message.assert_not_called()
        after = PlotActivity.objects.count(), PlotNoticeReceipt.objects.count()
        self.assertEqual(after, before)


class QuietEventTests(QuietAssertions, EvenniaTest):
    def setUp(self):
        super().setUp()
        if not apps.is_installed("evennia_calendar"):
            self.skipTest("optional Calendar package is absent")
        self.plot = make_plot(self.char1, days=100)

    def link(self, days, plot=None, **kwargs):
        event = make_event(days, **kwargs)
        PlotCalendarLink.objects.create(thread=plot or self.plot, event_id=event.pk)
        return event

    def link_thread(self, days, status="open", plot=None):
        plot = plot or self.plot
        number = plot.story_threads.count() + 1
        thread = StoryThread.objects.create(plot=plot, number=number, title="T", status=status)
        event = make_event(days)
        StoryCalendarLink.objects.create(story_thread=thread, event_id=event.pk)
        return event

    def test_upcoming_event_keeps_plot_awake(self):
        for link in (self.link, self.link_thread):
            with self.subTest(link.__name__):
                event = link(3)
                self.assertAwake(self.plot)
                event.delete()
                self.assertQuiet(self.plot, 100)

    def test_event_yesterday_with_old_activity_is_not_quiet(self):
        self.link(-1)
        self.assertAwake(self.plot)

    def test_event_older_than_cutoff_is_quiet(self):
        self.link(-61)
        self.assertQuiet(self.plot, 61)

    def test_cancelled_events_do_not_count(self):
        self.link(-1, cancelled=True)
        self.link(5, cancelled=True)
        self.assertQuiet(self.plot, 100)

    def test_thread_scope_past_event_counts(self):
        for status in ("open", "resolved"):
            with self.subTest(status):
                plot = make_plot(name=status, days=100)
                self.link_thread(-20, status, plot)
                self.assertAwake(plot)

    def test_event_on_another_plot_does_not_count(self):
        self.link(3, make_plot(name="Other"))
        self.assertQuiet(self.plot, 100)

    def test_past_event_with_downtime_since_is_not_quiet(self):
        self.link(-70)
        self.assertQuiet(self.plot, 70)
        add_period(40, 10)
        self.assertAwake(self.plot)

    def test_event_during_downtime_counts_from_its_end(self):
        self.link(-90)
        add_period(95, 55)
        self.assertAwake(self.plot)
        ArcCurrencyPeriod.objects.all().delete()
        add_period(105, 65)
        self.assertQuiet(self.plot, 90)

    def test_reschedule_cancel_and_delete_change_the_result(self):
        before = self.plot.last_activity_at
        event = self.link(-90)
        self.assertQuiet(self.plot, 90)
        event.scheduled_time = timezone.now() + timedelta(days=1)
        event.save(update_fields=["scheduled_time"])
        self.assertAwake(self.plot)
        event.cancel()
        self.assertQuiet(self.plot, 100)
        event.is_cancelled = False
        event.save(update_fields=["is_cancelled"])
        self.assertAwake(self.plot)
        event.delete()
        self.assertQuiet(self.plot, 100)
        self.plot.refresh_from_db()
        self.assertEqual(self.plot.last_activity_at, before)

    def test_event_passing_leaves_last_activity_at_alone(self):
        self.link(-5)
        before = self.plot.last_activity_at
        self.assertAwake(self.plot)
        self.plot.refresh_from_db()
        self.assertEqual(self.plot.last_activity_at, before)

    def test_calendar_absent_or_unusable(self):
        self.link(3)
        self.link_thread(-5)
        with override_settings(PLOTS_CALENDAR_APP_LABEL="missing_calendar"):
            self.assertQuiet(self.plot, 100)
        with patch.object(quiet.apps, "get_model", return_value=PlotThread):
            self.assertQuiet(self.plot, 100)

    def test_calendar_on_another_database(self):
        from evennia_calendar.models import CalendarEvent

        if connection.vendor != "sqlite":
            self.skipTest("an in-memory SQLite database stands in for the second one")
        alias = "quiet_calendar"
        other = connection.copy(alias=alias)
        other.settings_dict["NAME"] = ":memory:"
        other.ensure_connection()
        connections.databases[alias] = other.settings_dict
        connections[alias] = other
        original = router.db_for_read

        def read_route(model, **hints):
            return alias if model is CalendarEvent else original(model, **hints)

        try:
            with other.schema_editor() as editor:
                editor.create_model(CalendarEvent)
            # The tables its foreign keys point to aren't in this database.
            other.disable_constraint_checking()
            now = timezone.now()
            past, upcoming = (
                CalendarEvent.objects.using(alias).create(
                    title="Elsewhere", scheduled_time=now + timedelta(days=days)
                )
                for days in (-80, 5)
            )
            PlotCalendarLink.objects.create(thread=self.plot, event_id=past.pk)
            with patch.object(router, "db_for_read", side_effect=read_route):
                self.assertQuiet(self.plot, 80)
                PlotCalendarLink.objects.create(thread=self.plot, event_id=upcoming.pk)
                self.assertAwake(self.plot)
        finally:
            other.close()
            del connections[alias]
            del connections.databases[alias]


@override_settings(ROOT_URLCONF=URLS)
class QuietDateTests(QuietAssertions, WebMixin, EvenniaCommandTest):
    def test_latest_of_activity_and_events(self):
        if not apps.is_installed("evennia_calendar"):
            self.skipTest("optional Calendar package is absent")
        plot = make_plot(days=100)
        story = StoryThread.objects.create(plot=plot, number=1, title="T", status="open")
        PlotCalendarLink.objects.create(thread=plot, event_id=make_event(-120).pk)
        self.assertQuiet(plot, 100)
        PlotCalendarLink.objects.create(thread=plot, event_id=make_event(-90).pk)
        PlotCalendarLink.objects.create(thread=plot, event_id=make_event(-65, cancelled=True).pk)
        self.assertQuiet(plot, 90)
        StoryCalendarLink.objects.create(story_thread=story, event_id=make_event(-80).pk)
        self.assertQuiet(plot, 80)

    @override_settings(TIME_ZONE="America/New_York")
    def test_same_date_on_every_surface(self):
        """02:30 UTC is still the day before in New York."""
        from evennia_plots.views import PlotDetailView, PlotListView

        plot = make_plot(self.char1)
        at = datetime(2026, 1, 4, 2, 30, tzinfo=UTC)
        PlotThread.objects.filter(pk=plot.pk).update(last_activity_at=at)
        self.assertEqual(self.quiet_date(plot), date(2026, 1, 3))
        outputs = {
            "/list quiet": self.call(CmdPlot(), "/list quiet", caller=self.char2),
            "+plot #N": self.call(CmdPlot(), f"#{plot.plot_number}", caller=self.char2),
            "web list": self.html(PlotListView, "/plots/?quiet=1"),
            "plot page": self.html(PlotDetailView, pk=plot.pk),
        }
        for name, output in outputs.items():
            with self.subTest(name):
                self.assertRegex(output.lower(), "no activity since 2026-01-03")
        [row] = api_get(self.account2, "?quiet=true").data["results"]
        self.assertEqual(row["quiet_since"], "2026-01-03")

    @override_settings(TIME_ZONE="America/New_York")
    def test_update_dates_use_the_same_time_zone(self):
        plot = make_plot(self.char1)
        arc = PlotArc.create_arc("Winter", self.char1)
        for parent in (plot, arc):
            block = PlotUpdate.create_update(parent, self.char1, "Snow")
            PlotUpdate.objects.filter(pk=block.pk).update(
                created_at=datetime(2026, 1, 4, 2, 30, tzinfo=UTC),
                edited_at=datetime(2026, 1, 6, 2, 30, tzinfo=UTC),
            )
        for screenreader in (False, True):
            for command, args in (
                (CmdPlot(), f"#{plot.plot_number}"),
                (CmdArc(), f"#{arc.arc_number}"),
            ):
                with (
                    self.subTest(command=command.key, screenreader=screenreader),
                    patch.object(commands, "uses_screenreader", return_value=screenreader),
                ):
                    output = self.call(command, args, caller=self.char1)
                    self.assertIn("2026-01-03", output)
                    self.assertIn(
                        "edited: 2026-01-05" if "Last" in output else "edited 2026-01-05", output
                    )
                    self.assertNotRegex(output, "2026-01-0[46]")


class DowntimeQuietTests(QuietAssertions, EvenniaTest):
    def cutoff_days(self):
        now = timezone.now()
        return round((now - quiet.quiet_cutoff(now=now)) / timedelta(days=1), 3)

    def test_downtime_does_not_make_a_plot_quiet(self):
        plot = make_plot(days=100)
        self.assertQuiet(plot, 100)
        add_period(90)
        self.assertAwake(plot)

    def test_already_quiet_stays_quiet(self):
        plot = make_plot(days=100)
        add_period(30)
        self.assertQuiet(plot, 100)

    def test_activity_during_downtime_counts_from_its_end(self):
        plot = make_plot(days=100)
        add_period(120, 59)
        self.assertAwake(plot)
        ArcCurrencyPeriod.objects.all().delete()
        add_period(120, 61)
        self.assertQuiet(plot, 100)

    def test_repeated_periods(self):
        add_period(20, 10)
        add_period(50, 45)
        add_period(80, 74)
        self.assertEqual(self.cutoff_days(), 81)
        add_period(200, 100)
        self.assertEqual(self.cutoff_days(), 81)

    def test_overlapping_periods_count_once(self):
        for name, periods, expected in (
            ("overlapping", ((40, 20), (30, 10)), 90),
            ("adjacent", ((40, 25), (25, 10)), 90),
            ("nested", ((40, 10), (30, 20)), 90),
            ("nested in an open period", ((30, None), (20, 10)), 90),
        ):
            with self.subTest(name):
                ArcCurrencyPeriod.objects.all().delete()
                for period in periods:
                    add_period(*period)
                self.assertEqual(self.cutoff_days(), expected)

    def test_story_arc_does_not_pause(self):
        add_period(90, arc_type="story")
        self.assertQuiet(make_plot(days=70), 70)


# ---------------------------------------------------------------------------
# In game
# ---------------------------------------------------------------------------


class QuietCommandTests(EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.active = make_plot(self.char1, "Awake")
        self.quiet = make_plot(self.char1, "Sleeper", days=100)
        self.hidden = make_plot(self.char1, "Hidden", days=100, privacy="private")
        self.proposed = PlotThread.create_thread("Proposed", self.char1)
        tag = PlotTag.objects.create(name="Bells")
        for plot in (self.active, self.quiet):
            plot.tags.add(tag)
        self.date = f"{timezone.localdate(self.quiet.last_activity_at):%Y-%m-%d}"

    def names(self, command, args, caller):
        output = self.call(command, args, caller=caller)
        plots = (self.active, self.quiet, self.hidden, self.proposed)
        return [plot.name for plot in plots if plot.name in output], output

    def both_modes(self):
        """Run the caller's checks in normal and screenreader output."""
        for reader in (False, True):
            with (
                self.subTest(screenreader=reader),
                patch("evennia_plots.commands.uses_screenreader", return_value=reader),
            ):
                yield reader

    def test_active_lists_leave_quiet_plots_out(self):
        for _ in self.both_modes():
            for args in ("", "/list", "/list active"):
                self.assertEqual(self.names(CmdPlot(), args, self.char2)[0], ["Awake"])

    def test_staff_bare_list_matches_players(self):
        for args in ("", "/list", "/list active"):
            self.assertEqual(self.names(CmdPlot(), args, self.char1)[0], ["Awake"])
        self.assertEqual(self.names(CmdPlot(), "/list proposed", self.char1)[0], ["Proposed"])

    def test_quiet_list(self):
        for _ in self.both_modes():
            names, output = self.names(CmdPlot(), "/list quiet", self.char2)
            self.assertEqual(names, ["Sleeper"])
            self.assertIn(f"Active (quiet, no activity since {self.date})", output)
            names, _output = self.names(CmdPlot(), "/list quiet", self.char1)
            self.assertEqual(names, ["Sleeper", "Hidden"])

    def test_empty_quiet_list(self):
        PlotThread.objects.update(last_activity_at=timezone.now())
        self.call(CmdPlot(), "/list quiet", "No plots found.", caller=self.char2)

    def test_unknown_status_shows_the_choices(self):
        self.call(
            CmdPlot(),
            "/list sleepy",
            "Usage: +plot/list [<status>], where status is active, quiet, proposed, "
            "concluded or archived.",
            caller=self.char2,
        )

    def test_tag_list_keeps_and_marks_quiet_plots(self):
        for _ in self.both_modes():
            names, output = self.names(CmdPlot(), "/tags Bells", self.char2)
            self.assertEqual(names, ["Awake", "Sleeper"])
            self.assertEqual(output.count(f"(quiet, no activity since {self.date})"), 1)

    def test_direct_lookup_says_quiet(self):
        for _ in self.both_modes():
            for ref in (f"#{self.quiet.plot_number}", "Sleeper"):
                output = self.call(CmdPlot(), ref, caller=self.char2)
                self.assertIn(f"Quiet: no activity since {self.date}.", output)
                self.assertLess(output.index("Status:"), output.index("Quiet:"))
            output = self.call(CmdPlot(), "Awake", caller=self.char2)
            self.assertNotIn("Quiet:", output)

    def test_arc_view_lists_all_and_marks_quiet(self):
        arc = PlotArc.create_arc("Winter", self.char1)
        PlotThread.objects.update(arc=arc)
        names, output = self.names(CmdArc(), f"#{arc.arc_number}", self.char1)
        self.assertEqual(names, ["Awake", "Sleeper", "Hidden", "Proposed"])
        self.assertIn("Plots (4):", output)
        self.assertIn(f"Sleeper [Active] (quiet, no activity since {self.date})", output)
        self.assertNotIn("Awake [Active] (quiet", output)

    @override_settings(PLOTS_QUIET_AFTER_DAYS=None)
    def test_none_restores_the_lists(self):
        self.assertEqual(self.names(CmdPlot(), "", self.char2)[0], ["Awake", "Sleeper"])
        self.assertEqual(self.names(CmdPlot(), "", self.char1)[0], ["Awake", "Sleeper", "Hidden"])
        for caller in (self.char1, self.char2):
            self.call(
                CmdPlot(), "/list quiet", "Quiet plots are turned off in this game.", caller=caller
            )
        output = self.call(CmdPlot(), f"#{self.quiet.plot_number}", caller=self.char2)
        self.assertNotIn("Quiet:", output)


class QuietNudgeTests(EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.plot = make_plot(self.char1)
        self.note = (
            f"That was the last open thread. +plot/conclude #{self.plot.plot_number} ends the plot."
        )

    def close(self, thread, how="resolve", caller=None):
        args = f"/resolve {thread.ref}=Done" if how == "resolve" else f"/drop {thread.ref}"
        return self.call(CmdThread(), args, caller=caller or self.char1)

    def test_closing_the_last_thread_mentions_conclude(self):
        for how in ("resolve", "drop"):
            with self.subTest(how):
                first = threads.add_thread(self.plot, self.char1, "First")
                last = threads.add_thread(self.plot, self.char1, "Last")
                self.assertNotIn("last open thread", self.close(first, how))
                self.assertIn(self.note, self.close(last, how))

    def test_pending_requests_are_not_open_threads(self):
        thread = threads.add_thread(self.plot, self.char1, "Only")
        StoryThread.objects.create(plot=self.plot, number=9, title="Asked", status="requested")
        self.assertIn(self.note, self.close(thread))

    def test_only_someone_who_can_conclude_sees_it(self):
        thread = threads.add_thread(self.plot, self.char2, "Mine")
        output = self.close(thread, caller=self.char2)
        self.assertIn("Resolved", output)
        self.assertNotIn("last open thread", output)

    def test_ended_plots_are_not_nudged(self):
        thread = threads.add_thread(self.plot, self.char1, "Reopened late")
        PlotThread.objects.filter(pk=self.plot.pk).update(status="archived")
        output = self.close(thread)
        self.assertIn("Resolved", output)
        self.assertNotIn("last open thread", output)

    def test_concluding_an_arc_lists_its_active_plots(self):
        arc = PlotArc.create_arc("Winter", self.char1)
        sleeper = make_plot(self.char1, "Sleeper", days=100)
        done = make_plot(self.char1, "Finished")
        done.conclude()
        PlotThread.objects.update(arc=arc)
        with patch.object(self.char2, "msg") as message:
            output = self.call(CmdArc(), f"/conclude #{arc.arc_number}", caller=self.char1)
        message.assert_not_called()
        self.assertIn("still active:", output)
        self.assertIn(f"#{self.plot.plot_number} {self.plot.name}", output)
        self.assertRegex(output, rf"#{sleeper.plot_number} Sleeper \(quiet, no activity since ")
        self.assertNotIn("Finished", output)

    def test_concluding_an_arc_without_active_plots(self):
        arc = PlotArc.create_arc("Winter", self.char1)
        output = self.call(CmdArc(), f"/conclude #{arc.arc_number}", caller=self.char1)
        self.assertNotIn("still active", output)

    def test_request_conclude_without_jobs(self):
        expected = (
            "This game has no request queue. Contact staff to ask for plot "
            f"#{self.plot.plot_number} to be concluded or archived."
        )
        args = f"/request-conclude #{self.plot.plot_number}"
        installed = apps.is_installed
        with patch.object(
            commands.apps,
            "is_installed",
            side_effect=lambda name: name != "evennia_jobs" and installed(name),
        ):
            self.call(CmdPlot(), args, expected, caller=self.char2)
        with (
            patch.object(commands.apps, "is_installed", return_value=True),
            patch.dict("sys.modules", {"evennia_jobs": None, "evennia_jobs.models": None}),
        ):
            self.call(CmdPlot(), args, expected, caller=self.char2)

    def test_request_conclude_with_jobs(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("optional Jobs package is absent")
        output = self.call(
            CmdPlot(), f"/request-conclude #{self.plot.plot_number}", caller=self.char2
        )
        self.assertIn("Request submitted as job", output)


# ---------------------------------------------------------------------------
# Web
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=URLS)
class QuietWebTests(WebMixin, EvenniaTest):
    def setUp(self):
        super().setUp()
        self.active = make_plot(self.char1, "Awake")
        self.quiet = make_plot(self.char1, "Sleeper", days=100)
        self.hidden = make_plot(self.char1, "Hidden", days=100, privacy="private")
        tag = PlotTag.objects.create(name="Bells & Whistles", is_major=True)
        for plot in (self.active, self.quiet, self.hidden):
            plot.tags.add(tag)
        self.since = f"No activity since {timezone.localdate(self.quiet.last_activity_at):%Y-%m-%d}"

    def listed(self, query=""):
        from evennia_plots.views import PlotListView

        html = self.html(PlotListView, f"/plots/{query}")
        return [p.name for p in (self.active, self.quiet, self.hidden) if p.name in html], html

    def test_list_filters(self):
        for query, expected in (
            ("", ["Awake"]),
            ("?quiet=", ["Awake"]),
            ("?quiet=0", ["Awake"]),
            ("?quiet=1", ["Sleeper"]),
            ("?quiet=true", ["Sleeper"]),
            ("?tag=bells", ["Awake", "Sleeper"]),
            ("?tag=bells&quiet=1", ["Sleeper"]),
            ("?tag=other&quiet=1", []),
        ):
            with self.subTest(query):
                names, html = self.listed(query)
                self.assertEqual(names, expected)
                self.assertEqual(html.count(self.since), int("Sleeper" in expected))
                self.assertEqual("Clear</a>" in html, "tag=" in query or "Sleeper" in expected)

    def test_blank_tag_keeps_the_default(self):
        for query in ("?tag=", "?tag=%20"):
            self.assertEqual(self.listed(query)[0], ["Awake"])

    def test_checkbox_and_tag_links_keep_the_filter(self):
        _, html = self.listed()
        self.assertRegex(html, r'name="quiet" value="1" class="form-check-input">')
        self.assertIn('<label for="id_quiet_filter"', html)
        self.assertIn('href="?tag=Bells%20%26%20Whistles"', html)
        _, html = self.listed("?quiet=1")
        self.assertRegex(html, r'name="quiet" value="1" class="form-check-input" checked>')
        self.assertEqual(html.count('href="?tag=Bells%20%26%20Whistles&amp;quiet=1"'), 2)

    def test_second_page_keeps_the_filters(self):
        for number in range(25):
            plot = make_plot(self.char1, f"More {number}", days=90)
            plot.tags.add(PlotTag.objects.get())
        _, html = self.listed("?tag=bells+%26+whistles&quiet=1")
        self.assertIn('href="?tag=bells+%26+whistles&amp;quiet=1&page=2"', html)
        self.assertIn("Page 1 of 2 · 26 plots", html)
        for page in ("2", "99"):
            with self.subTest(page=page):
                names, html = self.listed(f"?tag=bells+%26+whistles&quiet=1&page={page}")
                self.assertEqual(names, ["Sleeper"])
                self.assertIn("Page 2 of 2 · 26 plots", html)
                self.assertIn('href="?tag=bells+%26+whistles&amp;quiet=1&page=1"', html)
        _, html = self.listed("?quiet=1")
        self.assertIn('href="?quiet=1&page=2"', html)

    def test_empty_states(self):
        PlotThread.objects.all().delete()
        for query, message in (
            ("", "No active plots."),
            ("?tag=x", "No active plots with that tag."),
            ("?quiet=1", "No quiet plots."),
            ("?tag=x&quiet=1", "No quiet plots with that tag."),
        ):
            with self.subTest(query):
                self.assertIn(message, self.listed(query)[1])

    @override_settings(PLOTS_QUIET_AFTER_DAYS=None)
    def test_none_restores_the_list(self):
        names, html = self.listed()
        self.assertEqual(names, ["Awake", "Sleeper"])
        self.assertNotIn("quiet", html.lower())
        self.assertIn("No quiet plots.", self.listed("?quiet=1")[1])

    def test_plot_page(self):
        from evennia_plots.views import PlotDetailView

        self.assertIn(self.since, self.html(PlotDetailView, pk=self.quiet.pk))
        self.assertNotIn("No activity since", self.html(PlotDetailView, pk=self.active.pk))

    def arc_page(self, query="", **kwargs):
        from evennia_plots.views import PlotArcDetailView

        arc = PlotArc.objects.first() or PlotArc.create_arc("Winter", self.char1)
        PlotThread.objects.filter(arc=None).update(arc=arc)
        response = self.web(PlotArcDetailView, f"/plots/arc/{arc.pk}/{query}", pk=arc.pk, **kwargs)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        return response.render().content.decode()

    def test_arc_page_counts_quiet_plots(self):
        html = self.arc_page()
        self.assertIn("<h2>Plots (1)</h2>", html)
        self.assertIn("Awake", html)
        self.assertNotIn("Sleeper", html)
        # The private plot is quiet too, and must not show in a player's count.
        self.assertIn('<p>and <a href="?quiet=1">1 quiet plot</a></p>', html)
        html = self.arc_page(user=self.account, puppet=self.char1)
        self.assertIn('<a href="?quiet=1">2 quiet plots</a>', html)

    def test_arc_page_lists_quiet_plots_on_request(self):
        html = self.arc_page("?quiet=1")
        self.assertIn("<h2>Quiet plots (1)</h2>", html)
        self.assertIn("Sleeper", html)
        self.assertIn(self.since, html)
        self.assertNotIn("Awake", html)
        self.assertNotIn("Hidden", html)
        self.assertIn("Back to the arc's other plots", html)

    def test_arc_page_with_only_quiet_plots(self):
        backdate(self.active, 100)
        html = self.arc_page()
        self.assertIn('<p><a href="?quiet=1">2 quiet plots</a></p>', html)
        self.assertNotIn("No plots in this arc yet.", html)

    def test_arc_page_with_no_quiet_plots(self):
        PlotThread.objects.update(last_activity_at=timezone.now())
        self.assertNotIn("quiet", self.arc_page().lower())
        self.assertIn("No quiet plots in this arc.", self.arc_page("?quiet=1"))

    @override_settings(PLOTS_QUIET_AFTER_DAYS=None)
    def test_none_restores_the_arc_page(self):
        html = self.arc_page()
        self.assertIn("<h2>Plots (2)</h2>", html)
        self.assertNotIn("quiet", html.lower())

    def test_list_query_count_does_not_grow(self):
        """Count what quiet adds to a list, against the same list with it turned off."""
        from evennia_plots.views import PlotListView

        def queries(days):
            with (
                override_settings(PLOTS_QUIET_AFTER_DAYS=days),
                CaptureQueriesContext(connection) as captured,
            ):
                self.html(PlotListView, "/plots/?tag=bells")
            return len(captured)

        def add_quiet_plot(name):
            plot = make_plot(self.char1, name, days=100)
            plot.tags.add(PlotTag.objects.get())
            if apps.is_installed("evennia_calendar"):
                PlotCalendarLink.objects.create(thread=plot, event_id=make_event(-90).pk)

        add_quiet_plot("One")
        self.html(PlotListView)  # Fill Django's and Evennia's caches.
        added = queries(60) - queries(None)
        for number in range(10):
            add_quiet_plot(f"More {number}")
        self.assertEqual(queries(60) - queries(None), added)
        self.assertGreater(added, 0)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def api_get(user, query="", pk=None):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from evennia_plots.api.views import PlotThreadViewSet

    request = APIRequestFactory().get(f"/api/v1/plots/{query}")
    force_authenticate(request, user=user)
    if pk is None:
        return PlotThreadViewSet.as_view({"get": "list"})(request)
    return PlotThreadViewSet.as_view({"get": "retrieve"})(request, pk=pk)


class QuietApiTests(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.active = make_plot(self.char1, "Awake")
        self.quiet = make_plot(self.char1, "Sleeper", days=100)
        self.hidden = make_plot(self.char1, "Hidden", days=100, privacy="private")
        self.proposed = PlotThread.create_thread("Proposed", self.char1)
        tag = PlotTag.objects.create(name="Bells")
        for plot in (self.active, self.quiet, self.proposed):
            plot.tags.add(tag)

    def names(self, query="", user=None):
        response = api_get(user or self.account2, query)
        self.assertEqual(response.status_code, 200)
        return {row["name"] for row in response.data["results"]}

    def test_player_lists(self):
        for query, expected in (
            ("", {"Awake"}),
            ("?status=active", {"Awake"}),
            ("?tag=bells", {"Awake", "Sleeper"}),
            ("?tag=bells&status=active", {"Awake"}),
            ("?tag=bells&quiet=false", {"Awake"}),
            ("?tag=bells&quiet=true", {"Sleeper"}),
            ("?status=active&quiet=true", {"Sleeper"}),
            ("?quiet=maybe", {"Awake"}),
        ):
            with self.subTest(query):
                self.assertEqual(self.names(query), expected)

    def test_quiet_parameter_values(self):
        for value, expected in (
            ("1", {"Sleeper"}),
            ("true", {"Sleeper"}),
            ("0", {"Awake"}),
            ("false", {"Awake"}),
        ):
            with self.subTest(value):
                self.assertEqual(self.names(f"?quiet={value}"), expected)

    def test_blank_tag_keeps_the_default(self):
        for query in ("?tag=", "?tag=%20"):
            self.assertEqual(self.names(query), {"Awake"})

    def test_staff_default_is_every_status_minus_quiet(self):
        self.assertEqual(self.names(user=self.account), {"Awake", "Proposed"})
        self.assertEqual(self.names("?quiet=1", self.account), {"Sleeper", "Hidden"})
        self.assertEqual(self.names("?status=proposed", self.account), {"Proposed"})

    def test_quiet_since(self):
        since = timezone.localdate(self.quiet.last_activity_at).isoformat()
        rows = api_get(self.account2, "?tag=bells").data["results"]
        self.assertEqual(
            {row["name"]: row["quiet_since"] for row in rows}, {"Awake": None, "Sleeper": since}
        )
        self.assertNotIn("last_activity_at", rows[0])
        response = api_get(self.account2, pk=self.quiet.pk)
        self.assertEqual((response.status_code, response.data["quiet_since"]), (200, since))
        self.assertIsNone(api_get(self.account2, pk=self.active.pk).data["quiet_since"])
        self.assertEqual(api_get(self.account2, pk=self.hidden.pk).status_code, 404)

    @override_settings(PLOTS_QUIET_AFTER_DAYS=None)
    def test_none_restores_the_lists(self):
        self.assertEqual(self.names(), {"Awake", "Sleeper"})
        self.assertEqual(self.names("?status=active"), {"Awake", "Sleeper"})
        self.assertEqual(self.names("?quiet=true"), set())
        self.assertEqual(self.names(user=self.account), {"Awake", "Sleeper", "Hidden", "Proposed"})


# ---------------------------------------------------------------------------
# Without partners
# ---------------------------------------------------------------------------


class _WithoutPartners(QuietAssertions):
    """Lists, a single plot, its date and the backfill, without Calendar or Lore."""

    def test_list_single_plot_and_date(self):
        make_plot(self.char1, "Awake")
        plot = make_plot(self.char1, "Sleeper", days=100)
        # Links outlive the package they point to, and have no date to use.
        PlotCalendarLink.objects.create(thread=plot, event_id=1)
        self.assertQuiet(plot, 100)
        since = f"no activity since {self.quiet_date(plot):%Y-%m-%d}"
        output = self.call(CmdPlot(), "/list quiet", caller=self.char2)
        self.assertIn(since, output)
        self.assertNotIn("Awake", output)
        self.assertNotIn("Sleeper", self.call(CmdPlot(), "", caller=self.char2))
        output = self.call(CmdPlot(), f"#{plot.plot_number}", caller=self.char2)
        self.assertIn(since, output)

    def test_backfill(self):
        module = import_module("evennia_plots.migrations.0011_backfill_plot_activity")
        plot = make_plot(self.char1, days=0)
        created = timezone.now() - timedelta(days=80)
        PlotThread.objects.filter(pk=plot.pk).update(created_at=created)
        module.backfill(apps, SimpleNamespace(connection=connection))
        plot.refresh_from_db()
        self.assertEqual(plot.last_activity_at, created)


class QuietWithoutPartnersTests(_WithoutPartners, EvenniaCommandTest):
    """CI runs this where Calendar and Lore aren't installed at all."""

    def setUp(self):
        super().setUp()
        for name in ("evennia_calendar", "evennia_lore"):
            if apps.is_installed(name):
                self.skipTest(f"{name} is installed")


@override_settings(PLOTS_CALENDAR_APP_LABEL="missing_calendar", PLOTS_LORE_APP_LABEL="missing_lore")
class QuietPartnersUnresolvedTests(_WithoutPartners, EvenniaCommandTest):
    """The same checks where the packages exist but can't be found by label."""
