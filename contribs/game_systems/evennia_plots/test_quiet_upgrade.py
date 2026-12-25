# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Upgrade populated games to plot activity dates and arc currency periods."""

import sqlite3
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from django.apps import apps
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_plots.models import ArcCurrencyPeriod, PlotThread

OLD = [("evennia_plots", "0009_storythreadmute")]
backfill = import_module("evennia_plots.migrations.0011_backfill_plot_activity").backfill


class QuietBackfillTests(EvenniaTestMixin, TransactionTestCase):
    """Rows are written by the old models, then the real migrations run."""

    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.number = 700

    def ago(self, days):
        return self.now - timedelta(days=days)

    def upgrade(self, populate, conn=None):
        """Migrate back, run *populate(old, alias)*, then migrate forward."""
        conn = conn or connection
        executor = MigrationExecutor(conn)
        target = executor.loader.graph.leaf_nodes("evennia_plots")
        executor.migrate(OLD)
        try:
            state = executor.loader.project_state(OLD).apps
            self.alias = conn.alias
            self.old = lambda name: state.get_model("evennia_plots", name).objects.using(conn.alias)
            result = populate()
        finally:
            MigrationExecutor(conn).migrate(target)
        return result

    def plot(self, days=100):
        self.number += 1
        plot = self.old("PlotThread").create(
            plot_number=self.number, name=f"Plot {self.number}", status="active"
        )
        self.old("PlotThread").filter(pk=plot.pk).update(created_at=self.ago(days))
        return plot.pk

    def row(self, name, times, /, **fields):
        """Create an old row, then set its automatic timestamps."""
        row = self.old(name).create(**fields)
        self.old(name).filter(pk=row.pk).update(**times)
        return row

    def thread(self, plot_id, times, number=1, **fields):
        return self.row("StoryThread", times, plot_id=plot_id, number=number, title="T", **fields)

    def assertDates(self, expected):
        dates = PlotThread.objects.using(self.alias).in_bulk(expected)
        self.assertEqual(
            {pk: dates[pk].last_activity_at for pk in expected},
            {pk: self.ago(days) for pk, days in expected.items()},
        )

    def test_each_source_dates_its_plot(self):
        def populate():
            expected = {self.plot(): 100}

            updated = self.plot()
            for block, days in ((1, 50), (2, 40), (3, 45)):
                self.row(
                    "PlotUpdate",
                    {"created_at": self.ago(days)},
                    thread_id=updated,
                    content="x",
                    block_number=block,
                )
            expected[updated] = 40

            edited = self.plot()
            self.row(
                "PlotUpdate",
                {"created_at": self.ago(50), "edited_at": self.ago(20)},
                thread_id=edited,
                content="x",
                block_number=1,
            )
            expected[edited] = 20

            opened = self.plot()
            # A later detail edit moves updated_at, and isn't activity.
            self.thread(opened, {"created_at": self.ago(60), "updated_at": self.ago(2)})
            expected[opened] = 60

            resolved = self.plot()
            self.thread(resolved, {"created_at": self.ago(60), "resolved_at": self.ago(30)})
            expected[resolved] = 30

            for name, field in (
                ("ScenePlotLink", "scene_id"),
                ("PlotBoardLink", "post_id"),
                ("PlotCalendarLink", "event_id"),
            ):
                plot = self.plot()
                for subject, days in ((1, 35), (2, 25)):
                    self.row(
                        name,
                        {"created_at": self.ago(days)},
                        **{"thread_id": plot, field: subject},
                    )
                expected[plot] = 25
            for name, field in (
                ("StorySceneLink", "scene_id"),
                ("StoryBoardLink", "post_id"),
                ("StoryCalendarLink", "event_id"),
            ):
                plot = self.plot()
                story = self.thread(plot, {"created_at": self.ago(90)})
                self.row(
                    name,
                    {"created_at": self.ago(15)},
                    **{"story_thread_id": story.pk, field: 9},
                )
                expected[plot] = 15

            reopened = self.plot()
            story = self.thread(reopened, {"created_at": self.ago(80)})
            for kind, days in (("reopened", 33), ("carried", 5), ("concluded", 4)):
                self.old("PlotActivity").create(
                    plot_id=reopened,
                    thread_id=story.pk,
                    kind=kind,
                    actor_ids=[1],
                    occurred_at=self.ago(days),
                )
            expected[reopened] = 33
            return expected

        expected = self.upgrade(populate)
        self.assertDates(expected)
        # Running it again on unchanged data gives the same dates.
        backfill(apps, SimpleNamespace(connection=connection))
        self.assertDates(expected)

    def test_story_arc_period_starts_at_the_upgrade(self):
        self.assertEqual(self.arc_period("story").started_at.date(), timezone.now().date())

    def test_downtime_arc_period_starts_when_the_arc_was_created(self):
        self.assertEqual(self.arc_period("downtime").started_at, self.ago(30))

    def arc_period(self, arc_type):
        def populate():
            for number, current in ((1, False), (2, True)):
                self.row(
                    "PlotArc",
                    {"created_at": self.ago(30)},
                    arc_number=number,
                    name="Arc",
                    arc_type=arc_type,
                    is_current=current,
                )

        self.upgrade(populate)
        period = ArcCurrencyPeriod.objects.get()
        self.assertEqual(
            (period.arc.arc_number, period.arc_type, period.ended_at), (2, arc_type, None)
        )
        return period

    def test_no_current_arc_has_no_period(self):
        self.upgrade(lambda: self.old("PlotArc").create(arc_number=1, name="Arc"))
        self.assertFalse(ArcCurrencyPeriod.objects.exists())

    # -- Lore ---------------------------------------------------------------

    def lore_links(self):
        """Return a plot with a whole-plot link and one with a thread link."""
        from evennia_lore.models import LoreEntry, PlotLoreLink, StoryLoreLink

        entry = LoreEntry.objects.create(entry_number=1, title="Tide tables")
        whole, scoped = self.plot(), self.plot()
        link = PlotLoreLink.objects.create(thread_id=whole, entry=entry)
        PlotLoreLink.objects.filter(pk=link.pk).update(created_at=self.ago(12))
        link = StoryLoreLink.objects.create(plot_id=scoped, story_thread_id=1, entry=entry)
        StoryLoreLink.objects.filter(pk=link.pk).update(created_at=self.ago(11))
        return whole, scoped

    def skip_without_lore(self):
        if not apps.is_installed("evennia_lore"):
            self.skipTest("optional Lore package is absent")

    def test_lore_links_date_their_plots(self):
        self.skip_without_lore()
        whole, scoped = self.upgrade(self.lore_links)
        self.assertDates({whole: 12, scoped: 11})

    def test_absent_lore_is_skipped(self):
        self.skip_without_lore()
        with override_settings(PLOTS_LORE_APP_LABEL="missing_lore"):
            whole, scoped = self.upgrade(self.lore_links)
        self.assertDates({whole: 100, scoped: 100})

    def test_missing_lore_table_is_skipped(self):
        self.skip_without_lore()
        from evennia_lore.models import StoryLoreLink

        whole, scoped = self.upgrade(self.lore_links)
        with connection.schema_editor() as editor:
            editor.delete_model(StoryLoreLink)
        try:
            backfill(apps, SimpleNamespace(connection=connection))
        finally:
            with connection.schema_editor() as editor:
                editor.create_model(StoryLoreLink)
        self.assertDates({whole: 12, scoped: 100})

    # -- Another database ---------------------------------------------------

    def test_non_default_alias_is_dated_from_its_own_rows(self):
        if connection.vendor != "sqlite":
            self.skipTest("file-backed SQLite is required for the cloned database")
        untouched = PlotThread.create_thread("Default database", self.char1)
        before = PlotThread.objects.get(pk=untouched.pk).last_activity_at
        alias = "plot_quiet_upgrade"
        with TemporaryDirectory() as scratch:
            file = Path(scratch) / "alternate.db3"
            with sqlite3.connect(file) as copy:
                connection.connection.backup(copy)
            alternate = connection.copy(alias=alias)
            alternate.settings_dict["NAME"] = str(file)
            alternate.ensure_connection()
            connections.databases[alias] = alternate.settings_dict
            connections[alias] = alternate
            try:

                def populate():
                    plot = self.plot()
                    self.row(
                        "PlotUpdate",
                        {"created_at": self.ago(8)},
                        thread_id=plot,
                        content="x",
                        block_number=1,
                    )
                    return plot

                plot = self.upgrade(populate, alternate)
                self.assertDates({plot: 8})
                self.assertEqual(PlotThread.objects.get(pk=untouched.pk).last_activity_at, before)
            finally:
                alternate.close()
                del connections[alias]
                del connections.databases[alias]
