# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Real topic writers on independent physical SQLite connections."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.apps import apps
from django.db import connections
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import TransactionTestCase, override_settings
from evennia.utils.create import create_account, create_object

from evennia_links.notices import NoticeContext
from evennia_links.topics import make_topic
from evennia_notices.models import DeliveryReceipt, TopicIngress, TopicItemReceipt, TopicOutbox
from evennia_notices.topics import change_follow, drain

from .test_topic_routing import REGISTRY


@override_settings(LINKS_NOTICE_SOURCES=REGISTRY)
class TopicConcurrencyTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        if not apps.is_installed("evennia_lore"):
            self.skipTest("Requires the installed Lore producer")
        original = connections["default"]
        if original.vendor != "sqlite":
            self.skipTest("Requires SQLite for this writer reservation profile")
        from evennia_lore.models import LoreEntry, LoreTag

        original.ensure_connection()
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(self.restore, original, original.settings_dict.copy())
        location = Path(scratch.name) / "topics.sqlite3"
        with sqlite3.connect(location) as db:
            original.connection.backup(db)
        config = {**original.settings_dict, "NAME": str(location), "OPTIONS": {"timeout": 10}}
        connections.databases["default"] = config
        connections["default"] = DatabaseWrapper(config, "default")
        TopicIngress.objects.get_or_create(pk=1)
        self.account = create_account("Topic race reader", "", "synthetic-topic-race")
        self.character = create_object("evennia.DefaultCharacter", key="Reader", nohome=True)
        self.author = create_object("evennia.DefaultCharacter", key="Author", nohome=True)
        self.account.characters.add(self.character)
        self.major = LoreTag.objects.create(name="Race topic", is_major=True)
        self.minor = LoreTag.objects.create(name="RACE TOPIC", is_major=False)
        self.entry = LoreEntry.create_entry("Writer race", self.author)
        change_follow(
            NoticeContext(self.account, self.character), make_topic("tag", self.major.name).key
        )

    def tearDown(self):
        self.doCleanups()
        super().tearDown()

    def restore(self, original, config):
        connections.close_all()
        connections.databases["default"] = config
        connections["default"] = original

    def parallel(self, first, second):
        entered = Barrier(2)

        def run(operation):
            try:
                entered.wait(timeout=10)
                operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, (first, second)))

    def test_promotion_and_reverse_relation_share_ingress(self):
        from evennia_lore.models import LoreEntry, LoreTag

        def promote():
            tag = LoreTag.objects.get(pk=self.minor.pk)
            tag.is_major = True
            tag.save(update_fields=["is_major"])

        def link():
            entry = LoreEntry.objects.get(pk=self.entry.pk)
            LoreTag.objects.get(pk=self.minor.pk).entries.add(entry)

        self.parallel(promote, link)
        self.assertEqual(TopicOutbox.objects.count(), 1)
        self.assertEqual(TopicItemReceipt.objects.count(), 1)

    def test_concurrent_routes_and_replays_share_one_receipt(self):
        with patch("evennia_notices.topics._dispatch"):
            self.entry.tags.add(self.major)
        self.parallel(drain, drain)
        self.assertEqual(DeliveryReceipt.objects.filter(source="topics").count(), 1)
        self.assertEqual(TopicItemReceipt.objects.count(), 1)
        self.assertFalse(TopicOutbox.objects.filter(settled_at__isnull=True).exists())
