# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Upgrade real plot follow Attributes without creating delivery work."""

from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase, override_settings
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_plots.commands import CmdPlot
from evennia_plots.models import PlotFollow, PlotNoticeReceipt, PlotThread, StoryThreadMute


class PlotFollowUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def test_0008_story_writer_keeps_native_audience_until_mutes_migrate(self):
        from evennia_plots import follows, threads
        from evennia_plots.models import PlotOwner, StoryThread

        # Current code needs every other Plots migration, so remove only the
        # mute storage and its record instead of migrating back.
        recorder = MigrationRecorder(connection)
        mutes = ("evennia_plots", "0009_storythreadmute")
        with connection.schema_editor() as editor:
            editor.delete_model(StoryThreadMute)
        recorder.record_unapplied(*mutes)
        connection._plots_mute_schema_checked = {}
        migrated = False

        def migrate_mutes():
            with connection.schema_editor() as editor:
                editor.create_model(StoryThreadMute)
            recorder.record_applied(*mutes)
            connection._plots_mute_schema_checked = {}

        plot_id = None
        try:
            plot = PlotThread.objects.create(
                plot_number=914,
                name="Pre-mute migration",
                status="active",
                privacy="public",
                contribution_policy="request",
            )
            plot_id = plot.pk
            PlotOwner.objects.create(plot=plot, character=self.char1)
            PlotFollow.objects.create(character=self.char2, plot=plot, detail="whole plot")
            self.account2.characters.add(self.char2)

            current_plot = PlotThread.objects.get(pk=plot.pk)
            with patch("evennia_plots.notices._safe_route"):
                story = threads.add_thread(current_plot, self.char1, "Story before migration")
                pending = threads.add_thread(current_plot, self.char2, "Request before migration")
            pending_id = pending.pk
            threads.withdraw(pending, self.char2)
            self.assertFalse(StoryThread.objects.filter(pk=pending_id).exists())
            follows.change_follow(current_plot, self.char2, story)
            receipt = PlotNoticeReceipt.objects.get(
                character=self.char2, thread=story, activity__kind="opened"
            )
            original = receipt.pk, receipt.event_key, receipt.state
            self.assertFalse(follows.mute_storage_ready("default", instance=self.char2))
            self.assertEqual(
                follows.change_mute(current_plot, self.char2, story.number), "unavailable"
            )

            migrate_mutes()
            migrated = True
            self.assertFalse(StoryThreadMute.objects.exists())
            receipt.refresh_from_db()
            self.assertEqual((receipt.pk, receipt.event_key, receipt.state), original)

            command = CmdPlot()
            command.caller = self.char2
            with patch.object(self.char2, "msg"):
                command._do_mute(story.ref, mute=True)
            self.assertTrue(
                StoryThreadMute.objects.filter(character=self.char2, thread_id=story.pk).exists()
            )
        finally:
            if not migrated:
                migrate_mutes()
            if plot_id is not None:
                PlotThread.objects.filter(pk=plot_id).delete()

    def test_skipped_mute_migration_allows_legacy_thread_deletion(self):
        from django.db import router

        from evennia_plots import threads
        from evennia_plots.models import StoryThread, _story_thread_mute_schema_ready

        old_target = [("evennia_plots", "0008_alter_plotnoticereceipt_state_topiclinkwitness")]
        executor = MigrationExecutor(connection)
        target = executor.loader.graph.leaf_nodes()
        connection._plots_mute_schema_checked = {}
        executor.migrate(old_target)
        plot_id = None

        def exclude_mute_storage(using, model):
            if model._meta.label_lower == "evennia_plots.storythreadmute":
                return False
            return original_allow_migrate(using, model)

        original_allow_migrate = router.allow_migrate_model
        try:
            with patch.object(router, "allow_migrate_model", side_effect=exclude_mute_storage):
                MigrationExecutor(connection).migrate(target)
                connection._plots_mute_schema_checked = {}

                plot = PlotThread.create_thread(
                    "Router-skipped mute storage",
                    self.char1,
                    contribution_policy=PlotThread.ContributionPolicy.REQUEST,
                )
                plot.activate()
                plot_id = plot.pk
                with patch("evennia_plots.notices._safe_route"):
                    pending = threads.add_thread(plot, self.char2, "Legacy request")
                pending_id = pending.pk
                pending_ref = pending.ref
                self.assertIn(
                    ("evennia_plots", "0009_storythreadmute"),
                    MigrationRecorder(connection).applied_migrations(),
                )
                self.assertNotIn(
                    StoryThreadMute._meta.db_table,
                    connection.introspection.table_names(),
                )
                self.assertFalse(router.allow_migrate_model("default", StoryThreadMute))
                self.assertEqual(threads.withdraw(pending, self.char2), pending_ref)
                self.assertFalse(StoryThread.objects.filter(pk=pending_id).exists())

                with (
                    patch.object(router, "allow_migrate_model", return_value=True),
                    self.assertRaisesRegex(
                        RuntimeError, "mute migration is applied but mute storage is missing"
                    ),
                ):
                    _story_thread_mute_schema_ready("default")
        finally:
            with patch.object(router, "allow_migrate_model", side_effect=exclude_mute_storage):
                MigrationExecutor(connection).migrate(old_target)
            MigrationExecutor(connection).migrate(target)
            connection._plots_mute_schema_checked = {}
            if plot_id is not None:
                PlotThread.objects.filter(pk=plot_id).delete()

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

    def test_mute_command_and_identity_stay_on_the_character_source_alias(self):
        import sqlite3
        from copy import copy as copy_state
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.db import connections, router
        from evennia.accounts.models import AccountDB
        from evennia.objects.models import ObjectDB

        from evennia_links.notices import NoticeContext
        from evennia_notices import following as notice_following
        from evennia_plots import follows, threads
        from evennia_plots.models import StoryThread

        if connection.vendor != "sqlite":
            self.skipTest("file-backed SQLite is required for the cloned alias fixture")
        default_account_state = copy_state(self.account2._state)
        default_character_state = copy_state(self.char2._state)
        self.account2.characters.add(self.char2)
        plot = PlotThread.create_thread("Mute alias source", self.char1)
        plot.activate()
        story = threads.add_thread(plot, self.char1, "Alias mute target")
        second_story = threads.add_thread(plot, self.char1, "Second parent-route mute")
        follows.change_follow(plot, self.char2)
        self.assertEqual(follows.change_mute(plot, self.char2, story.number), "muted")
        PlotThread.objects.filter(pk=plot.pk).update(privacy=PlotThread.Privacy.PRIVATE)
        plot.refresh_from_db()

        alias = "plot_mute_source"
        with TemporaryDirectory() as scratch:
            file = Path(scratch) / "alternate.db3"
            with sqlite3.connect(file) as snapshot:
                connection.connection.backup(snapshot)
            alternate = connection.copy(alias=alias)
            alternate.settings_dict["NAME"] = str(file)
            alternate.ensure_connection()
            connections.databases[alias] = alternate.settings_dict
            connections[alias] = alternate
            alias_character = None
            try:
                ObjectDB.objects.using(alias).filter(pk=self.char2.pk).update(
                    db_key="Alternate Builder"
                )
                alias_plot = PlotThread.objects.using(alias).get(pk=plot.pk)
                alias_story = StoryThread.objects.using(alias).get(pk=story.pk)
                alias_second_story = StoryThread.objects.using(alias).get(pk=second_story.pk)
                # ObjectDB's shared cache is keyed by PK, not database alias.
                # Remove the default instance so this query creates a real alias row.
                ObjectDB.flush_cached_instance(self.char2, force=True)
                alias_character = ObjectDB.objects.using(alias).get(pk=self.char2.pk)
                self.assertIsNot(alias_character, self.char2)
                self.assertEqual(alias_plot._state.db, alias)
                self.assertEqual(alias_story._state.db, alias)
                self.assertEqual(alias_character._state.db, alias)
                self.assertEqual(alias_character.key, "Alternate Builder")
                self.assertEqual(default_character_state.db, "default")

                read_route, write_route = router.db_for_read, router.db_for_write

                def source_route(original, model, **hints):
                    instance = hints.get("instance")
                    source = getattr(getattr(instance, "_state", None), "db", None)
                    if source in ("default", alias):
                        return source
                    return original(model, **hints)

                with (
                    patch.object(
                        router,
                        "db_for_read",
                        side_effect=lambda model, **hints: source_route(read_route, model, **hints),
                    ),
                    patch.object(
                        router,
                        "db_for_write",
                        side_effect=lambda model, **hints: source_route(
                            write_route, model, **hints
                        ),
                    ),
                    override_settings(PLOTS_STAFF_LOCK="cmd:attr(key,Alternate Builder)"),
                ):
                    self.assertEqual(
                        follows.change_mute(
                            alias_plot, alias_character, alias_story.number, mute=False
                        ),
                        "unmuted",
                    )
                    command = CmdPlot()
                    command.caller = alias_character
                    command.rhs = None
                    with patch.object(alias_character, "msg") as message:
                        command._do_mute(alias_story.ref, mute=True)
                    self.assertIn("Saved a mute", message.call_args.args[0])

                    from evennia_plots.models import PlotFollow

                    follow_row = PlotFollow.objects.using("default").get(
                        character_id=self.char2.pk, plot_id=plot.pk, story_thread__isnull=True
                    )
                    identity = (
                        follow_row.pk,
                        follow_row.created_at.isoformat(),
                        plot.pk,
                        None,
                    )
                    ObjectDB.flush_cached_instance(alias_character, force=True)
                    ObjectDB.flush_cached_instance(self.char2, force=True)
                    ObjectDB.cache_instance(self.char2)
                    AccountDB.flush_cached_instance(self.account2, force=True)
                    self.account2._state = copy_state(default_account_state)
                    AccountDB.cache_instance(self.account2)
                    original_roster = notice_following._persisted_roster
                    warmed_character = None
                    warm_count = 0

                    default_context = NoticeContext(self.account2, self.char2)
                    self.assertTrue(
                        notice_following.character_authorized(default_context, strict=True)
                    )

                    def warm_alternate_after_strict_roster(account, using, *, strict=False):
                        nonlocal warmed_character, warm_count
                        roster = original_roster(account, using, strict=strict)
                        if strict and warmed_character is None:
                            warm_count += 1
                            ObjectDB.flush_cached_instance(self.char2, force=True)
                            ObjectDB.flush_cached_instance(alias_character, force=True)
                            warmed_character = ObjectDB.objects.using(alias).get(pk=self.char2.pk)
                            self.assertIsNot(warmed_character, self.char2)
                            self.assertEqual(warmed_character._state.db, alias)
                            self.assertEqual(warmed_character.key, "Alternate Builder")
                        return roster

                    with patch.object(
                        notice_following,
                        "_persisted_roster",
                        side_effect=warm_alternate_after_strict_roster,
                    ):
                        self.assertFalse(follows.stop_exact(default_context, identity))
                    self.assertEqual(warm_count, 1)
                    self.assertTrue(
                        PlotFollow.objects.using("default").filter(pk=follow_row.pk).exists()
                    )
                    self.assertTrue(
                        StoryThreadMute.objects.using("default")
                        .filter(character_id=self.char2.pk, thread_id=story.pk)
                        .exists()
                    )
                    self.assertEqual(warmed_character._state.db, alias)
                    self.assertEqual(warmed_character.key, "Alternate Builder")
                    ObjectDB.flush_cached_instance(warmed_character, force=True)
                    self.char2._state = copy_state(default_character_state)
                    ObjectDB.cache_instance(self.char2)

                    self.assertEqual(
                        follows.change_mute(
                            alias_plot, alias_character, alias_second_story.number, mute=True
                        ),
                        "muted",
                    )
                    self.assertEqual(follows.reconcile_mutes(plot, using="default"), 1)
                    self.assertEqual(
                        follows.change_mute(plot, self.char2, story.number), "not_found"
                    )
                    self.assertFalse(StoryThreadMute.objects.exists())
                    self.assertTrue(StoryThreadMute.objects.using(alias).exists())
                    self.assertEqual(alias_character._state.db, alias)
                    self.assertEqual(alias_character.key, "Alternate Builder")
                    PlotFollow.objects.using(alias).filter(
                        character_id=self.char2.pk, plot_id=alias_plot.pk
                    ).update(detail="Alternate source follow")
                    PlotFollow.objects.using("default").filter(
                        character_id=self.char2.pk, plot_id=plot.pk
                    ).update(detail="Default source follow")
                    private_command = CmdPlot()
                    private_command.caller = alias_character
                    private_command.rhs = None
                    with patch.object(alias_character, "msg") as message:
                        private_command._do_mine()
                    alias_mine = message.call_args.args[0]
                    self.assertIn("Alternate source follow", alias_mine)
                    self.assertNotIn("Default source follow", alias_mine)
                    self.assertIn("Alias mute target — active", alias_mine)
                    with (
                        patch.object(router, "db_for_read", return_value="default"),
                        patch.object(router, "db_for_write", return_value="default"),
                    ):
                        StoryThread.objects.using(alias).filter(pk=alias_story.pk).delete()
                    self.assertFalse(
                        StoryThreadMute.objects.using(alias)
                        .filter(thread_id=alias_story.pk)
                        .exists()
                    )
                    self.assertTrue(
                        StoryThreadMute.objects.using(alias)
                        .filter(thread_id=alias_second_story.pk)
                        .exists()
                    )
                    self.assertEqual(
                        follows.change_follow(alias_plot, alias_character, follow=False),
                        "removed",
                    )
                    self.assertFalse(
                        PlotFollow.objects.using(alias)
                        .filter(character_id=self.char2.pk, plot_id=alias_plot.pk)
                        .exists()
                    )
                    self.assertFalse(StoryThreadMute.objects.using(alias).exists())
                    self.assertTrue(
                        PlotFollow.objects.using("default")
                        .filter(character_id=self.char2.pk, plot_id=plot.pk)
                        .exists()
                    )
                    self.assertEqual(self.char2._state.db, "default")

                    PlotThread.objects.using("default").filter(pk=plot.pk).update(
                        privacy=PlotThread.Privacy.PUBLIC
                    )
                    plot.refresh_from_db()
                    default_command = CmdPlot()
                    default_command.caller = self.char2
                    default_command.rhs = None
                    with patch.object(self.char2, "msg") as message:
                        default_command._do_mine()
                    default_mine = message.call_args.args[0]
                    self.assertIn("Default source follow", default_mine)
                    self.assertNotIn("Alternate source follow", default_mine)
                    self.assertEqual(alias_character._state.db, alias)
                    self.assertEqual(alias_character.key, "Alternate Builder")

                    from evennia_plots.activity import _audiences
                    from evennia_plots.models import PlotActivity

                    public = PlotThread.create_thread("Mute audience alias", self.char1)
                    public.activate()
                    public_story = threads.add_thread(public, self.char1, "Alias audience")
                    follows.change_follow(public, self.char2)
                    follows.change_mute(public, self.char2, public_story.number)
                    activity = PlotActivity(
                        kind=PlotActivity.Kind.RESOLVED,
                        plot=public,
                        thread=public_story,
                        actor_ids=[self.char1.pk],
                    )
                    [(_, recipients)] = list(_audiences([activity], {}, "default"))
                    self.assertNotIn(self.char2.pk, {row.pk for row in recipients})
                    self.assertEqual(alias_character._state.db, alias)
            finally:
                if alias_character is not None:
                    ObjectDB.flush_cached_instance(alias_character, force=True)
                self.char2._state = copy_state(default_character_state)
                ObjectDB.cache_instance(self.char2)
                AccountDB.flush_cached_instance(self.account2, force=True)
                self.account2._state = copy_state(default_account_state)
                AccountDB.cache_instance(self.account2)
                alternate.close()
                del connections[alias]
                del connections.databases[alias]

    def test_populated_inbox_and_pending_transaction_identity_survive_upgrade(self):
        from dataclasses import asdict

        from django.apps import apps

        if not apps.is_installed("evennia_notices"):
            self.skipTest("optional Inbox partner is absent")
        from evennia_links.notices import NoticeContext
        from evennia_notices.models import DeliveryReceipt, Notice, NoticeEvent, Recipient
        from evennia_notices.services import _fingerprint
        from evennia_plots import notices
        from evennia_plots.integrations.notices import event_for

        self.account.characters.add(self.char1)
        old_target = [("evennia_plots", "0004_plotnoticereceipt")]
        executor = MigrationExecutor(connection)
        target = executor.loader.graph.leaf_nodes("evennia_plots")
        executor.migrate(old_target)
        try:
            old = executor.loader.project_state(old_target).apps
            Plot = old.get_model("evennia_plots", "PlotThread")
            Owner = old.get_model("evennia_plots", "PlotOwner")
            Thread = old.get_model("evennia_plots", "StoryThread")
            SceneLink = old.get_model("evennia_plots", "ScenePlotLink")
            OldReceipt = old.get_model("evennia_plots", "PlotNoticeReceipt")
            plot = Plot.objects.create(plot_number=963, name="Existing plot", status="active")
            owner = Owner.objects.create(plot=plot, character_id=self.char1.pk)
            thread = Thread.objects.create(
                plot=plot,
                number=1,
                title="Pending before upgrade",
                status="requested",
                created_by_id=self.char2.pk,
            )
            scene_link = SceneLink.objects.create(thread=plot, scene_id=76)
            source = OldReceipt.objects.create(
                plot=plot,
                thread=thread,
                owner=owner,
                kind="request",
                actor_id=self.char2.pk,
                character_id=self.char1.pk,
                event_key=f"plot-request-{thread.pk}-{owner.pk}",
            )
            # The old Inbox acknowledged this event while the source missed
            # its final state write. Upgrade must preserve both identities.
            event = event_for(
                PlotNoticeReceipt(
                    plot_id=plot.pk,
                    thread_id=thread.pk,
                    owner_id=owner.pk,
                    kind="request",
                    actor_id=self.char2.pk,
                    character_id=self.char1.pk,
                    occurred_at=source.occurred_at,
                )
            )
            recipient = Recipient.objects.create(character=self.char1)
            envelope = Notice.objects.create(recipient=recipient, source="plots")
            constituent = NoticeEvent.objects.create(notice=envelope, **asdict(event))
            delivery = DeliveryReceipt.objects.create(
                recipient=recipient,
                source="plots",
                event_id=event.event_id,
                stored_event=constituent,
                fingerprint=_fingerprint(event),
                disposition="retained",
            )
        finally:
            MigrationExecutor(connection).migrate(target)

        from evennia_plots.models import PlotActivity, ScenePlotLink

        row = PlotNoticeReceipt.objects.get(pk=source.pk)
        self.assertEqual(row.event_key, delivery.event_id)
        self.assertEqual(row.state, PlotNoticeReceipt.State.PENDING)
        self.assertEqual(ScenePlotLink.objects.get(pk=scene_link.pk).scene_id, 76)
        self.assertFalse(PlotActivity.objects.exists())
        with override_settings(
            LINKS_NOTICE_SOURCES={"plots": "evennia_plots.integrations.notices.PlotNoticeSource"},
            NOTICES_ENABLED=True,
        ):
            notices.prepare(NoticeContext(self.account, self.char1))
        row.refresh_from_db()
        delivery.refresh_from_db()
        self.assertEqual(row.state, PlotNoticeReceipt.State.INBOX)
        self.assertEqual(delivery.fingerprint, _fingerprint(event))
        self.assertEqual(delivery.transfer_id, row.event_key)
        self.assertEqual(delivery.stored_event_id, constituent.pk)
        self.assertEqual(DeliveryReceipt.objects.count(), 1)
