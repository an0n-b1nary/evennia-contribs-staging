# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Focused Following projection, reference and rendered form coverage."""

import re
from importlib import import_module

from django.apps import apps
from django.conf import settings
from django.middleware.csrf import CsrfViewMiddleware
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.utils.test_resources import EvenniaTest
from evennia.web.urls import urlpatterns as evennia_patterns

from evennia_links.notices import NoticeContext
from evennia_notices import views
from evennia_notices.following import (
    FollowingCandidate,
    _character_for,
    list_following,
    reference,
    stop_following,
)

urlpatterns = [path("notices/", include("evennia_notices.urls")), *evennia_patterns]


@override_settings(ROOT_URLCONF=__name__)
class FollowingTests(EvenniaTest):
    """Keep action identity, scope and real template behavior covered."""

    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)

    def test_reference_is_opaque_and_account_scope_survives_character_switch(self):
        candidate = FollowingCandidate(
            "boards",
            "account",
            "Board",
            "Town board",
            self.account.pk,
            (21, "2026-12-13T10:00:00+00:00", 7),
            lambda _context: True,
        )
        first = reference(candidate, NoticeContext(self.account, self.char1))
        switched = reference(candidate, NoticeContext(self.account))
        other = reference(candidate, NoticeContext(self.account2))
        self.assertEqual(first, switched)
        self.assertNotEqual(first, other)
        self.assertRegex(first, r"^boards\.[A-Za-z0-9_-]{32}$")
        self.assertNotIn(str(candidate.identity[0]), first)
        self.assertNotIn(candidate.title, first)

    def test_source_writer_failure_is_retryable(self):
        from unittest.mock import patch

        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")

        def fail(_context):
            raise RuntimeError("source write failed")

        context = NoticeContext(self.account)
        candidate = FollowingCandidate(
            "boards",
            "account",
            "Board",
            "Retry board",
            self.account.pk,
            (42, "2026-12-13T10:00:00+00:00", 7),
            fail,
        )
        with patch("evennia_notices.following._candidates", return_value=[candidate]):
            self.assertIsNone(stop_following(context, reference(candidate, context)))

    def test_malformed_selection_is_account_only(self):
        using = self.account._state.db
        self.assertEqual(_character_for(self.account, self.char1.pk, using), self.char1)
        self.assertEqual(_character_for(self.account, str(self.char1.pk), using), self.char1)
        for invalid in (True, False, float(self.char1.pk), "1.0", "-1", None):
            self.assertIsNone(_character_for(self.account, invalid, using))

    def test_revoked_character_loses_old_action_but_keeps_account_rows(self):
        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")
        from evennia.typeclasses.attributes import Attribute
        from evennia.utils.dbserialize import to_pickle

        from evennia_boards.models import Board, Subscription
        from evennia_notices.following import from_web
        from evennia_notices.models import TopicFollow

        self.account.characters.add(self.char2)
        board = Board.objects.create(name="Still account-wide")
        Subscription.objects.create(account=self.account, board=board)
        topic = TopicFollow.objects.create(character=self.char1, namespace="tag", name="old-key")
        request = RequestFactory().get("/notices/following/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request.session["puppet"] = self.char1.pk
        old_context, _roster = from_web(request)
        old_row = next(
            row
            for row in list_following(old_context)["character"]
            if row["title"].casefold() == "old-key"
        )

        cached = self.account.attributes.get("_playable_characters", return_obj=True)
        Attribute.objects.filter(pk=cached.pk).update(db_value=to_pickle([self.char2]))
        fresh_context, roster = from_web(request)
        self.assertIsNone(fresh_context.character)
        self.assertEqual([item.pk for item in roster], [self.char2.pk])
        self.assertIn(
            "Still account-wide", [row["title"] for row in list_following(fresh_context)["account"]]
        )
        self.assertFalse(list_following(fresh_context)["character"])
        rendered = views.following(request).render()
        self.assertContains(rendered, "Still account-wide")
        self.assertNotContains(rendered, "old-key")
        self.assertFalse(stop_following(fresh_context, old_row["reference"]))
        self.assertTrue(TopicFollow.objects.filter(pk=topic.pk).exists())

    def test_board_row_renders_and_csrf_post_stops_exact_subscription(self):
        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")
        from evennia_boards.models import Board, Subscription

        board = Board.objects.create(name="Following test board")
        subscription = Subscription.objects.create(account=self.account, board=board)
        context = NoticeContext(self.account, self.char1)
        rows = list_following(context)
        [row] = [item for item in rows["account"] if item["title"] == board.name]
        self.assertIn("reference", row)

        factory = RequestFactory()
        request = factory.get("/notices/following/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request.session["puppet"] = self.char1.pk
        response = views.following(request).render()
        self.assertContains(response, "Following test board")
        self.assertContains(response, "Stop following Board: Following test board")

        middleware = CsrfViewMiddleware(lambda _request: response)
        response = middleware.process_response(request, response)
        csrf = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', response.content.decode())
        self.assertIsNotNone(csrf)
        post = factory.post(
            "/notices/following/stop/",
            {"reference": row["reference"], "csrfmiddlewaretoken": csrf.group(1)},
        )
        post.user = self.account
        post.session = request.session
        post.COOKIES[settings.CSRF_COOKIE_NAME] = response.cookies[settings.CSRF_COOKIE_NAME].value
        stopped = views.stop_following(post)
        self.assertEqual(stopped.status_code, 302)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())
        self.assertFalse(stop_following(context, row["reference"]))


class FollowingPartialTests(EvenniaTest):
    """Real partial installations exercise the optional provider boundaries."""

    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)

    def test_plots_without_boards(self):
        from importlib.util import find_spec

        if find_spec("evennia_plots") is None or find_spec("evennia_boards") is not None:
            self.skipTest("Requires installed Plots and physically absent Boards")
        from evennia_plots import follows, threads
        from evennia_plots.models import PlotFollow, PlotThread

        plot = PlotThread.create_thread("Following profile plot", self.char1)
        plot.activate()
        thread = threads.add_thread(plot, self.char1, "Following profile thread")
        follows.change_follow(plot, self.char1, thread)
        context = NoticeContext(self.account, self.char1)
        rows = list_following(context)["character"]
        explicit = next(row for row in rows if row["kind"] == "Story thread")
        self.assertTrue(any(row["kind"] == "Plot owner role" for row in rows))
        self.assertTrue(stop_following(context, explicit["reference"]))
        self.assertFalse(PlotFollow.objects.filter(character=self.char1).exists())

    def test_boards_without_plots(self):
        from importlib.util import find_spec

        if find_spec("evennia_boards") is None or find_spec("evennia_plots") is not None:
            self.skipTest("Requires installed Boards and physically absent Plots")
        from evennia_boards.models import Board, Subscription

        board = Board.objects.create(name="Following profile board")
        subscription = Subscription.objects.create(account=self.account, board=board)
        rows = list_following(NoticeContext(self.account))["account"]
        row = next(row for row in rows if row["title"] == board.name)
        self.assertTrue(stop_following(NoticeContext(self.account), row["reference"]))
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())
