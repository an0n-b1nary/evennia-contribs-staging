# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Sessions recorded before 0.4.0 survive the findability migration unrecorded."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from evennia.utils.test_resources import EvenniaTestMixin

_APP = "evennia_rptracker"
_BEFORE = [(_APP, "0003_copresencenotice")]


class FindabilityUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def _leaf(self, executor):
        return executor.loader.graph.leaf_nodes(_APP)

    def test_populated_upgrade_leaves_findability_unrecorded(self):
        executor = MigrationExecutor(connection)
        target = self._leaf(executor)
        executor.migrate(_BEFORE)
        try:
            historical = executor.loader.project_state(_BEFORE).apps
            sessions = historical.get_model(_APP, "RPSession").objects
            partners = historical.get_model(_APP, "RPSessionPartner").objects
            session = sessions.create(
                character_id=self.char1.pk,
                character_name="Existing",
                room_id=self.room1.pk,
                room_name="Room",
                status="completed",
                pose_count=12,
            )
            partner = partners.create(
                session=session, partner_id=self.char2.pk, partner_name="Partner", pose_count=4
            )
            old_session = sessions.filter(pk=session.pk).values().get()
            old_partner = partners.filter(pk=partner.pk).values().get()
        finally:
            MigrationExecutor(connection).migrate(target)

        from .models import RPSession, RPSessionPartner

        new_session = RPSession.objects.filter(pk=session.pk).values().get()
        new_partner = RPSessionPartner.objects.filter(pk=partner.pk).values().get()
        self.assertIsNone(new_session.pop("findable"))
        self.assertIsNone(new_partner.pop("findable"))
        self.assertEqual(new_session, old_session)
        self.assertEqual(new_partner, old_partner)

        # Migrating to the leaf again has nothing to do.
        executor = MigrationExecutor(connection)
        self.assertEqual(executor.migration_plan(target), [])

        # Back to 0003 and forward again keeps the rows.
        executor.migrate(_BEFORE)
        try:
            historical = MigrationExecutor(connection).loader.project_state(_BEFORE).apps
            reverted = historical.get_model(_APP, "RPSession").objects.filter(pk=session.pk)
            self.assertEqual(reverted.values().get(), old_session)
        finally:
            MigrationExecutor(connection).migrate(target)
        self.assertIsNone(RPSession.objects.get(pk=session.pk).findable)
        self.assertEqual(RPSessionPartner.objects.get(pk=partner.pk).pose_count, 4)
