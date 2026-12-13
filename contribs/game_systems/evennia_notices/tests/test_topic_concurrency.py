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
        self.original_path = location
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

    def test_on_commit_writer_enters_a_new_unit(self):
        from django.db import transaction

        from evennia_links.topics import producer_unit
        from evennia_lore.models import LoreEntry

        second = LoreEntry.create_entry("Deferred writer", self.author)
        with producer_unit("default"):
            self.entry.tags.add(self.major)
            transaction.on_commit(lambda: second.tags.add(self.major))
        self.assertEqual(TopicOutbox.objects.count(), 2)
        self.assertEqual(TopicItemReceipt.objects.count(), 2)

    def test_colocated_and_split_aliases_do_not_route_to_overlapping_primary_ids(self):
        from django.db import router
        from evennia.accounts.models import AccountDB
        from evennia.objects.models import ObjectDB

        from evennia_lore.models import LoreEntry, LoreTag

        using = "topic_writers"
        path = Path(self.original_path).with_name("alias.sqlite3")
        original = connections["default"]
        with sqlite3.connect(path) as db:
            original.connection.backup(db)
        config = {**original.settings_dict, "NAME": str(path)}
        alternate = DatabaseWrapper(config, using)
        alternate.ensure_connection()
        connections.databases[using] = config
        connections[using] = alternate

        def restore_alias():
            alternate.close()
            del connections[using]
            del connections.databases[using]
            for cls in (AccountDB, ObjectDB):
                for instance in cls.get_all_cached_instances():
                    if instance._state.db == using:
                        instance.flush_from_cache(force=True)

        self.addCleanup(restore_alias)

        class Split:
            def db_for_write(self, model, **hints):
                return using if model._meta.app_label == "evennia_lore" else "default"

            db_for_read = db_for_write

        class Colocated:
            def db_for_write(self, model, **hints):
                return using

            db_for_read = db_for_write

        entry = LoreEntry.objects.using(using).get(pk=self.entry.pk)
        tag = LoreTag.objects.using(using).get(pk=self.major.pk)
        with patch.object(router, "routers", [Split()]):
            entry.tags.add(tag)
            self.assertTrue(entry.tags.filter(pk=tag.pk).exists())
            self.assertFalse(TopicOutbox.objects.using(using).exists())
            entry.tags.remove(tag)
        with patch.object(router, "routers", [Colocated()]):
            account = AccountDB.objects.using(using).get(pk=self.account.pk)
            character = ObjectDB.objects.using(using).get(pk=self.character.pk)
            entry.tags.add(tag)
            self.assertEqual(TopicItemReceipt.objects.using(using).count(), 1)
            from evennia_notices.services import project

            self.assertIn("Writer race", project(NoticeContext(account, character))[0].text)
        self.assertFalse(TopicOutbox.objects.using("default").exists())
        self.assertFalse(self.entry.tags.filter(pk=self.major.pk).exists())

    def test_linked_partner_alias_cannot_render_a_recycled_subject_id(self):
        if not apps.is_installed("evennia_calendar") or not apps.is_installed("evennia_scenes"):
            self.skipTest("Requires Calendar and Scenes producers")
        from django.db import router
        from django.utils import timezone
        from evennia.accounts.models import AccountDB
        from evennia.objects.models import ObjectDB

        from evennia_calendar.models import CalendarEvent, EventTag, SceneCalendarLink
        from evennia_links.notices import NoticeContext
        from evennia_links.topics import make_topic
        from evennia_notices.services import project
        from evennia_notices.topics import change_follow, drain
        from evennia_scenes.models import Scene, SceneParticipant

        scene = Scene.objects.create(title="Native database subject", creator=self.author)
        alias = "topic_calendar_scene_edge"
        path = Path(self.original_path).with_name("topic-calendar-scene-edge.sqlite3")
        original = connections["default"]
        with sqlite3.connect(path) as database:
            original.connection.backup(database)
        config = {**original.settings_dict, "NAME": str(path)}
        alternate = DatabaseWrapper(config, alias)
        alternate.ensure_connection()
        connections.databases[alias] = config
        connections[alias] = alternate

        def restore_alias():
            alternate.close()
            del connections[alias]
            del connections.databases[alias]
            for cls in (AccountDB, ObjectDB):
                for instance in cls.get_all_cached_instances():
                    if instance._state.db == alias:
                        instance.flush_from_cache(force=True)

        self.addCleanup(restore_alias)

        alternate_scene = Scene.objects.using(alias).get(pk=scene.pk)
        alternate_scene.title = "Copied alias decoy"
        alternate_scene.save(using=alias, update_fields=["title"])

        class SplitCalendarScene:
            def db_for_read(self, model, **hints):
                return "default" if model._meta.app_label == "evennia_scenes" else alias

            db_for_write = db_for_read

        class Colocated:
            def db_for_read(self, model, **hints):
                return alias

            db_for_write = db_for_read

        class SplitParticipant:
            def db_for_read(self, model, **hints):
                return "default" if model is SceneParticipant else alias

            db_for_write = db_for_read

        account = AccountDB.objects.using(alias).get(pk=self.account.pk)
        character = ObjectDB.objects.using(alias).get(pk=self.character.pk)
        author = ObjectDB.objects.using(alias).get(pk=self.author.pk)
        context = NoticeContext(account, character)
        tag = EventTag.objects.using(alias).create(name="Alias calendar topic")
        key = make_topic("tag", tag.name).key

        with patch.object(router, "routers", [SplitCalendarScene()]):
            change_follow(context, key)
            event = CalendarEvent.create_event(author, "Alias event", timezone.now())
            event.tags.add(tag)
            SceneCalendarLink.create_link(event, scene.pk, linked_by=author)
            drain(character)
            texts = [notice.text for notice in project(context, source="topics")]
            self.assertTrue(any("Alias event" in text for text in texts))
            self.assertFalse(any("Copied alias decoy" in text for text in texts))
            self.assertFalse(any("Native database subject" in text for text in texts))

        with patch.object(router, "routers", [Colocated()]):
            colocated_scene = Scene.objects.using(alias).create(
                title="Co-located linked subject", creator=author
            )
            SceneCalendarLink.create_link(event, colocated_scene.pk, linked_by=author)
            drain(character)
            texts = [notice.text for notice in project(context, source="topics")]
            self.assertTrue(any("Co-located linked subject" in text for text in texts))

            alternate_scene.privacy = Scene.Privacy.VIEW_PRIVATE
            alternate_scene.save(using=alias, update_fields=["privacy"])
            SceneParticipant.objects.using(alias).create(
                scene_id=alternate_scene.pk, character_id=character.pk, is_invited=True
            )
            private_event = CalendarEvent.create_event(
                author, "Private link parent", timezone.now()
            )
            private_event.tags.add(tag)
            SceneCalendarLink.create_link(private_event, alternate_scene.pk, linked_by=author)
            drain(character)
            texts = [notice.text for notice in project(context, source="topics")]
            self.assertTrue(any("Copied alias decoy" in text for text in texts))

        SceneParticipant.objects.using("default").create(
            scene_id=scene.pk, character_id=character.pk, is_invited=True
        )
        with patch.object(router, "routers", [SplitParticipant()]):
            texts = [notice.text for notice in project(context, source="topics")]
            self.assertFalse(any("Copied alias decoy" in text for text in texts))
