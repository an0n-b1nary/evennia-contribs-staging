# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Upgrade real plot follow Attributes without creating delivery work."""

from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_plots.commands import CmdPlot
from evennia_plots.models import PlotFollow, PlotNoticeReceipt, PlotThread


class PlotFollowUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    @override_settings(PLOTS_STAFF_LOCK="cmd:attr(plot_auditor) AND dbref(1) OR perm(Builder)")
    def test_follow_legacy_attribute_migration_and_live_command(self):
        old_target = [("evennia_plots", "0004_plotnoticereceipt")]
        executor = MigrationExecutor(connection)
        target = executor.loader.graph.leaf_nodes("evennia_plots")
        executor.migrate(old_target)
        try:
            old = executor.loader.project_state(old_target).apps
            Plot = old.get_model("evennia_plots", "PlotThread")
            Owner = old.get_model("evennia_plots", "PlotOwner")
            Receipt = old.get_model("evennia_plots", "PlotNoticeReceipt")
            public = Plot.objects.create(plot_number=400, name="Public plot", status="active")
            private = Plot.objects.create(plot_number=401, name="Private plot", privacy="private")
            denied = Plot.objects.create(plot_number=402, name="Denied plot", privacy="private")
            Owner.objects.create(plot=private, character_id=self.char2.pk)
            Owner.objects.create(plot=public, character_id=self.char1.pk)
            prior = Receipt.objects.create(
                plot=public,
                actor_id=self.char1.pk,
                character_id=self.char2.pk,
                kind="grant",
                event_key="historic-grant",
                state="standalone_offline",
            )
            self.char1.db.plot_follows = {
                401: {"detail": "Staff detail", "public": False},
                400: {"detail": "Owned and explicit", "public": True},
                403: {"detail": "Missing plot"},
            }
            self.char2.db.plot_follows = {
                400: {"detail": "Shared plot detail", "name": "Stale cached name", "public": True},
                401: {"detail": "Owner detail", "public": False},
                402: {"detail": "Never import"},
                403: "malformed entry",
                "400": {"detail": "Wrong key type"},
            }
        finally:
            MigrationExecutor(connection).migrate(target)

        PlotThread.objects.filter(pk=denied.pk).update(privacy="public")
        self.assertEqual(
            set(PlotFollow.objects.values_list("character_id", "plot_id", "detail")),
            {
                (self.char1.pk, public.pk, "Owned and explicit"),
                (self.char1.pk, private.pk, "Staff detail"),
                (self.char2.pk, public.pk, "Shared plot detail"),
                (self.char2.pk, private.pk, "Owner detail"),
            },
        )
        self.assertEqual(
            list(PlotNoticeReceipt.objects.values_list("pk", "event_key", "state")),
            [(prior.pk, "historic-grant", "standalone_offline")],
        )
        with patch.object(self.char2, "msg") as message:
            command = CmdPlot()
            command.caller = self.char2
            command._do_mine()
            output = message.call_args.args[0]
            self.assertIn("Shared plot detail", output)
            self.assertIn("Owner detail", output)
            self.assertNotIn("Staff detail", output)
            command._do_unfollow("#400")
        self.assertFalse(
            PlotFollow.objects.filter(character=self.char2, plot_id=public.pk).exists()
        )
        self.assertIn(400, self.char2.db.plot_follows)

    def test_non_default_alias_supplies_staff_identity_and_lock_attributes(self):
        import sqlite3
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from django.db import connections
        from evennia.utils.dbserialize import to_pickle

        if connection.vendor != "sqlite":
            self.skipTest("file-backed SQLite is required for the cloned legacy fixture")
        self.char1.db.plot_auditor = True
        alias = "plot_follow_upgrade"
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
                # Divergent default privileges must not decide either alias row.
                self.char1.permissions.clear()
                self.account.permissions.clear()
                self.char1.db.plot_auditor = False
                self.char2.permissions.add("Builder")
                self.account2.permissions.add("Builder")
                self.char2.db.plot_auditor = True
                old_target = [("evennia_plots", "0004_plotnoticereceipt")]
                executor = MigrationExecutor(alternate)
                target = executor.loader.graph.leaf_nodes("evennia_plots")
                executor.migrate(old_target)
                old = executor.loader.project_state(old_target).apps
                Plot = old.get_model("evennia_plots", "PlotThread")
                Attribute = old.get_model("typeclasses", "Attribute")
                Objects = old.get_model("objects", "ObjectDB")
                plot = Plot.objects.using(alias).create(
                    plot_number=9050,
                    name="Alias private",
                    privacy="private",
                )
                for pk in (self.char1.pk, self.char2.pk):
                    attribute = Attribute.objects.using(alias).create(
                        db_key="plot_follows",
                        db_model="objectdb",
                        db_value=to_pickle({9050: {"detail": "from the alternate database"}}),
                    )
                    Objects.objects.using(alias).get(pk=pk).db_attributes.add(attribute)
                with override_settings(PLOTS_STAFF_LOCK="cmd:perm(Builder) AND attr(plot_auditor)"):
                    MigrationExecutor(alternate).migrate(target)
                self.assertEqual(
                    list(
                        PlotFollow.objects.using(alias)
                        .filter(plot_id=plot.pk)
                        .values_list(
                            "character_id",
                            "detail",
                        )
                    ),
                    [(self.char1.pk, "from the alternate database")],
                )
                self.assertFalse(PlotFollow.objects.exists())
            finally:
                alternate.close()
                del connections[alias]
                del connections.databases[alias]
