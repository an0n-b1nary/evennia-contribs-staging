# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Legacy lore links survive the optional story-edge migration."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from evennia.utils.test_resources import EvenniaTestMixin


class PlotLoreLinkUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def test_upgrade_keeps_legacy_link_ids_and_authorship(self):
        executor = MigrationExecutor(connection)
        target = executor.loader.graph.leaf_nodes("evennia_lore")
        prior = executor.loader.graph.node_map[target[0]].parents
        old_target = [node.key for node in prior if node.key[0] == "evennia_lore"]
        executor.migrate(old_target)
        try:
            historical = executor.loader.project_state(old_target).apps
            entry = historical.get_model("evennia_lore", "LoreEntry").objects.create(
                title="Existing lore",
                entry_number=943,
                author_id=self.char1.pk,
            )
            links = historical.get_model("evennia_lore", "PlotLoreLink").objects
            link = links.create(entry=entry, thread_id=543, created_by_id=self.char1.pk)
            old = links.filter(pk=link.pk).values().get()
        finally:
            MigrationExecutor(connection).migrate(target)

        from .models import PlotLoreLink, StoryLoreLink

        self.assertEqual(PlotLoreLink.objects.filter(pk=link.pk).values().get(), old)
        self.assertFalse(StoryLoreLink.objects.exists())
