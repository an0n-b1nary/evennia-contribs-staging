# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Character scope, canonical addresses, and independent enrollment generations."""

from unittest.mock import patch

from django.apps import apps
from django.test import override_settings
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_links.notices import NoticeContext
from evennia_links.topics import catalog, catalog_topics, make_topic, topic_command
from evennia_notices.commands import CmdFollow
from evennia_notices.models import Notice, TopicFollow
from evennia_notices.topics import change_follow, list_follows


def lore_topics(**kwargs):
    return {"lore": [make_topic("tag", " Summer "), make_topic("region", "Summer")]}


def plot_topics(**kwargs):
    return {"plots": [make_topic("tag", "SUMMER"), make_topic("tag", "Straße")]}


@override_settings(LINKS_NOTICE_SOURCES={"topics": "evennia_notices.topics.TopicsSource"})
class TopicFollowTests(EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.context = NoticeContext(self.account, self.char1)
        catalog_topics.connect(lore_topics)
        catalog_topics.connect(plot_topics)
        self.addCleanup(catalog_topics.disconnect, lore_topics)
        self.addCleanup(catalog_topics.disconnect, plot_topics)

    def test_normalized_catalog_and_separate_region(self):
        rows = catalog()
        self.assertEqual(len(rows), 3)
        self.assertIn(make_topic("tag", "STRASSE").key, rows)
        self.assertIn(make_topic("region", "SUMMER").key, rows)
        self.assertIsNone(topic_command(make_topic("tag", "unsafe|lc")))
        self.assertEqual(
            topic_command(make_topic("tag", "region/Summer")), "+follow tag/region/Summer"
        )

    def test_private_character_repeat_and_no_backfill(self):
        key = make_topic("tag", "SuMMer").key
        self.assertTrue(change_follow(self.context, key))
        enrollment = TopicFollow.objects.get()
        self.assertFalse(change_follow(self.context, key))
        self.assertEqual(list_follows(self.context), [key])
        self.assertEqual(TopicFollow.objects.get().generation, enrollment.generation)
        with self.assertRaises(ValueError):
            list_follows(NoticeContext(self.account))
        with self.assertRaises(ValueError):
            list_follows(NoticeContext(self.account2, self.char1))
        self.assertFalse(Notice.objects.exists())
        self.assertTrue(change_follow(self.context, key, stop=True))
        self.assertTrue(change_follow(self.context, key))
        self.assertNotEqual(TopicFollow.objects.get().generation, enrollment.generation)

    def test_commands_and_saved_key_without_provider(self):
        self.assertIn("Topic followed.", self.call(CmdFollow(), "region/Summer"))
        self.assertIn("Topic followed.", self.call(CmdFollow(), "Summer"))
        self.assertIn("switch", self.call(CmdFollow(), "/stop/list Summer"))
        catalog_topics.disconnect(lore_topics)
        catalog_topics.disconnect(plot_topics)
        self.assertIn("region/summer", self.call(CmdFollow(), "/list"))
        self.assertIn("Topic unfollowed.", self.call(CmdFollow(), "/stop region/summer"))
        self.assertIn("summer", self.call(CmdFollow(), "/list"))

    def test_no_provider_command_and_preference(self):
        if any(apps.is_installed(f"evennia_{name}") for name in ("calendar", "lore", "plots")):
            self.skipTest("Requires the minimal Inbox profile")
        catalog_topics.disconnect(lore_topics)
        catalog_topics.disconnect(plot_topics)
        self.assertFalse(catalog())
        self.assertEqual(self.call(CmdFollow(), "/list"), "No topic follows.")
        self.assertEqual(self.call(CmdFollow(), "Summer"), "No available topic has that name.")

    def test_following_saved_generation_stops_without_catalog(self):
        from evennia_notices.following import list_following, stop_following
        from evennia_notices.models import TopicFollow

        key = make_topic("tag", "Summer").key
        self.assertTrue(change_follow(self.context, key))
        [saved] = TopicFollow.objects.filter(character=self.char1)
        [row] = [
            row
            for row in list_following(self.context)["character"]
            if row["title"].casefold() == "summer"
        ]
        with (
            patch("evennia_notices.following_topics.catalog", side_effect=RuntimeError),
            patch("evennia_notices.following_topics.topic_address", side_effect=RuntimeError),
        ):
            self.assertTrue(stop_following(self.context, row["reference"]))
        self.assertFalse(TopicFollow.objects.filter(pk=saved.pk).exists())

        self.assertTrue(change_follow(self.context, key))
        [replacement] = TopicFollow.objects.filter(character=self.char1)
        self.assertNotEqual(saved.generation, replacement.generation)
        self.assertFalse(stop_following(self.context, row["reference"]))
        self.assertTrue(TopicFollow.objects.filter(pk=replacement.pk).exists())

    def test_following_roster_database_error_is_retryable(self):
        from django.db import DatabaseError

        from evennia_notices.following import list_following, stop_following

        key = make_topic("tag", "Summer").key
        self.assertTrue(change_follow(self.context, key))
        [saved] = TopicFollow.objects.filter(character=self.char1)
        [row] = [
            row
            for row in list_following(self.context)["character"]
            if row["title"].casefold() == "summer"
        ]
        roster = [self.char1]
        with patch(
            "evennia_notices.following._persisted_roster",
            side_effect=[roster, roster, DatabaseError("roster read failed")],
        ):
            self.assertIsNone(stop_following(self.context, row["reference"]))
        self.assertTrue(TopicFollow.objects.filter(pk=saved.pk).exists())
        self.assertTrue(stop_following(self.context, row["reference"]))
        self.assertFalse(TopicFollow.objects.filter(pk=saved.pk).exists())
