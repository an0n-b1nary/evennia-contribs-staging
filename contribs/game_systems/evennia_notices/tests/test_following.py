# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Focused Following projection, reference and rendered form coverage."""

import copy
import re
from importlib import import_module
from types import SimpleNamespace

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
    _persisted_roster,
    account_authorized,
    character_authorized,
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

    def test_provider_failure_is_partial_and_stop_retries(self):
        from unittest.mock import patch

        from django.db import connections, transaction
        from django.middleware.csrf import CsrfViewMiddleware

        from evennia_notices.commands import CmdFollowing
        from evennia_notices.following import (
            _ACCOUNT_ONLY_PROVIDERS,
            _PROVIDERS,
            PARTIAL_RESULTS_MESSAGE,
            FollowingCandidate,
            collect_following,
            register_provider,
        )

        state = {"failed": False, "removed": False}
        flaky_slug = "test-flaky"
        healthy_slug = "test-healthy"

        def remove_flaky(_context):
            state["removed"] = True
            return True

        flaky_row = FollowingCandidate(
            flaky_slug,
            "account",
            "Test source",
            "Flaky provider row",
            self.account.pk,
            (71,),
            remove_flaky,
        )
        healthy_row = FollowingCandidate(
            healthy_slug,
            "account",
            "Test source",
            "Healthy provider row",
            self.account.pk,
            (72,),
            lambda _context: True,
        )

        def flaky_provider(sender, provider=None, **kwargs):
            if provider not in (None, flaky_slug):
                return {}
            if state["failed"]:
                with transaction.atomic(using=using), connections[using].cursor() as cursor:
                    cursor.execute("SELECT * FROM missing_following_provider_table")
            return {flaky_slug: [] if state["removed"] else [flaky_row]}

        def healthy_provider(sender, provider=None, **kwargs):
            if provider not in (None, healthy_slug):
                return {}
            return {healthy_slug: [healthy_row]}

        flaky_uid = "evennia_notices.tests.following_flaky"
        healthy_uid = "evennia_notices.tests.following_healthy"
        using = self.account._state.db
        register_provider(flaky_slug, flaky_provider, flaky_uid)
        register_provider(healthy_slug, healthy_provider, healthy_uid)
        self.addCleanup(collect_following.disconnect, dispatch_uid=flaky_uid)
        self.addCleanup(collect_following.disconnect, dispatch_uid=healthy_uid)
        self.addCleanup(_PROVIDERS.discard, flaky_slug)
        self.addCleanup(_PROVIDERS.discard, healthy_slug)
        self.addCleanup(_ACCOUNT_ONLY_PROVIDERS.discard, flaky_slug)
        self.addCleanup(_ACCOUNT_ONLY_PROVIDERS.discard, healthy_slug)

        context = NoticeContext(self.account, self.char1)
        initial = list_following(context)
        flaky_token = next(
            row["reference"] for row in initial["account"] if row["title"] == "Flaky provider row"
        )
        state["failed"] = True
        partial = list_following(context)
        self.assertTrue(partial["partial"])
        self.assertIn("Healthy provider row", [row["title"] for row in partial["account"]])

        factory = RequestFactory()
        get = factory.get("/notices/following/")
        get.user = self.account
        get.session = import_module(settings.SESSION_ENGINE).SessionStore()
        get.session["puppet"] = self.char1.pk
        page = views.following(get).render()
        self.assertContains(page, PARTIAL_RESULTS_MESSAGE)
        self.assertContains(page, "Healthy provider row")
        self.assertNotContains(page, "No character subscriptions.")

        command = CmdFollowing()
        command.caller = self.account
        command.session = None
        command.args = ""
        command.switches = []
        with patch.object(command, "msg") as output:
            command.func()
        self.assertIn(PARTIAL_RESULTS_MESSAGE, output.call_args.args[0])
        self.assertIn("Healthy provider row", output.call_args.args[0])

        character_command = CmdFollowing()
        character_command.caller = self.char1
        character_command.session = SimpleNamespace(
            get_account=lambda: self.account, get_puppet=lambda: self.char1
        )
        character_command.args = ""
        character_command.switches = []
        with patch.object(character_command, "msg") as output:
            character_command.func()
        self.assertIn("Healthy provider row", output.call_args.args[0])
        self.assertIn("Character subscriptions", output.call_args.args[0])
        self.assertNotIn("No subscriptions here.", output.call_args.args[0])

        response = CsrfViewMiddleware(lambda _request: page).process_response(get, page)
        csrf = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', response.content.decode())
        self.assertIsNotNone(csrf)
        post = factory.post(
            "/notices/following/stop/",
            {"reference": flaky_token, "csrfmiddlewaretoken": csrf.group(1)},
        )
        post.user = self.account
        post.session = get.session
        post.COOKIES[settings.CSRF_COOKIE_NAME] = response.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(views.stop_following(post).status_code, 503)

        command = CmdFollowing()
        command.caller = self.account
        command.session = None
        command.args = flaky_token
        command.switches = ["stop"]
        with patch.object(command, "msg") as output:
            command.func()
        self.assertIn("could not be stopped", output.call_args.args[0])

        state["failed"] = False
        self.assertEqual(views.stop_following(post).status_code, 302)
        self.assertEqual(views.stop_following(post).status_code, 404)

    def test_session_account_alias_mismatch_rejects_listing_and_action(self):

        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")
        from evennia_boards.models import Board, Subscription

        board = Board.objects.create(name="Alias-bound board")
        Subscription.objects.create(account=self.account, board=board)
        valid = NoticeContext(self.account, self.char1)
        token = next(
            row["reference"]
            for row in list_following(valid)["account"]
            if row["title"] == board.name
        )
        wrong_alias = copy.copy(self.account)
        wrong_alias._state = copy.copy(self.account._state)
        wrong_alias._state.db = "replica"
        session = SimpleNamespace(
            get_account=lambda: wrong_alias,
            get_puppet=lambda: self.char1,
        )
        rebound = NoticeContext(self.account, self.char1, session)
        self.assertFalse(account_authorized(rebound))
        self.assertFalse(character_authorized(rebound))
        self.assertEqual(
            list_following(rebound), {"account": [], "character": [], "partial": False}
        )
        self.assertFalse(stop_following(rebound, token))

    def test_roster_discards_truthy_non_object_with_matching_pk(self):
        from unittest.mock import patch

        using = self.account._state.db
        fake = SimpleNamespace(pk=self.char1.pk, _state=SimpleNamespace(db=using))
        with patch(
            "evennia_notices.following.playable_accounts",
            return_value=iter([(self.account.pk, [fake])]),
        ):
            self.assertEqual(_persisted_roster(self.account, using), [])

    def test_malformed_provider_rows_do_not_hide_valid_account_rows(self):
        from unittest.mock import patch

        from evennia_notices.following import _PROVIDERS

        provider = "test-source"
        malformed = FollowingCandidate(
            provider, "account", "Topic tag", None, self.account.pk, (1, "anchor", 2)
        )
        wrong_scope = FollowingCandidate(
            provider, "unbounded", "Topic tag", "invalid scope", self.account.pk, (2,)
        )
        huge_identity = FollowingCandidate(
            provider,
            "account",
            "Topic tag",
            "Oversized identity",
            self.account.pk,
            (10**5000,),
        )
        good = FollowingCandidate(
            provider,
            "account",
            "Topic tag",
            "Valid row",
            self.account.pk,
            (3, "anchor", 4),
            lambda _context: True,
        )
        context = NoticeContext(self.account)
        with (
            patch("evennia_notices.following._PROVIDERS", _PROVIDERS | {provider}),
            patch(
                "evennia_notices.following.collect_dicts",
                return_value={
                    provider: [malformed, wrong_scope, huge_identity, good],
                    "bad-provider": [good],
                },
            ),
        ):
            rows = list_following(context)
            self.assertEqual([row["title"] for row in rows["account"]], ["Valid row"])
            self.assertTrue(stop_following(context, rows["account"][0]["reference"]))

    def test_board_stop_is_independent_of_character_roster_failure(self):
        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")
        from unittest.mock import patch

        from django.db import connections

        from evennia_boards.models import Board, Subscription

        board = Board.objects.create(name="Account-only Board")
        subscription = Subscription.objects.create(account=self.account, board=board)
        context = NoticeContext(self.account, self.char1)
        row = next(row for row in list_following(context)["account"] if row["title"] == board.name)
        using = self.account._state.db

        def broken_roster(_accounts):
            with connections[using].cursor() as cursor:
                cursor.execute("SELECT * FROM missing_following_roster_table")

        with patch(
            "evennia_notices.following.playable_accounts", side_effect=broken_roster
        ) as roster_read:
            rows = list_following(context)
            self.assertIn(board.name, [item["title"] for item in rows["account"]])
            roster_read.assert_called_once()

        with patch(
            "evennia_notices.following.playable_accounts", side_effect=broken_roster
        ) as roster_read:
            self.assertTrue(stop_following(context, row["reference"]))
            roster_read.assert_not_called()
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_malformed_selection_is_account_only(self):
        using = self.account._state.db
        self.assertEqual(_character_for(self.account, self.char1.pk, using), self.char1)
        self.assertEqual(_character_for(self.account, str(self.char1.pk), using), self.char1)
        for invalid in (True, False, float(self.char1.pk), "1.0", "-1", "²", "9" * 5000, None):
            self.assertIsNone(_character_for(self.account, invalid, using))

    def test_bad_selection_keeps_account_page_and_guest_is_controlled(self):
        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")
        from unittest.mock import patch

        from evennia_boards.models import Board, Subscription

        board = Board.objects.create(name="Selection-safe account board")
        Subscription.objects.create(account=self.account, board=board)
        for invalid in ("²", "9" * 5000):
            request = RequestFactory().get("/notices/following/")
            request.user = self.account
            request.session = import_module(settings.SESSION_ENGINE).SessionStore()
            request.session["puppet"] = invalid
            response = views.following(request).render()
            self.assertContains(response, "Selection-safe account board")
            self.assertIsNone(response.context_data["selected_character"])
            self.assertNotContains(response, "following-character-heading")
            self.assertEqual(request.session["puppet"], invalid)

        request = RequestFactory().get("/notices/following/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        with patch("evennia_notices.following.is_guest", return_value=True):
            response = views.following(request)
        self.assertEqual(response.status_code, 404)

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
        from unittest.mock import patch

        from django.db.models.signals import post_delete

        from evennia_boards.models import Board, Subscription
        from evennia_notices.commands import CmdFollowing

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

        def fail_after_delete(sender, instance, **kwargs):
            if instance.pk == subscription.pk:
                raise RuntimeError("fail after source delete")

        post_delete.connect(
            fail_after_delete,
            sender=Subscription,
            weak=False,
            dispatch_uid="notices.following.rollback-test",
        )
        try:
            failed = views.stop_following(post)
            self.assertEqual(failed.status_code, 503)
            self.assertTrue(Subscription.objects.filter(pk=subscription.pk).exists())

            command = CmdFollowing()
            command.caller = self.account
            command.session = None
            command.switches = ["stop"]
            command.args = row["reference"]
            with patch.object(command, "msg") as output:
                command.func()
            self.assertIn("could not be stopped", output.call_args.args[0])
            self.assertTrue(Subscription.objects.filter(pk=subscription.pk).exists())
        finally:
            post_delete.disconnect(
                sender=Subscription,
                dispatch_uid="notices.following.rollback-test",
            )

        stopped = views.stop_following(post)
        self.assertEqual(stopped.status_code, 302)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())
        self.assertFalse(stop_following(context, row["reference"]))

    def test_native_board_unsubscribe_uses_subscription_write_router(self):
        if not apps.is_installed("evennia_boards"):
            self.skipTest("optional Boards provider is absent")
        from evennia_boards.models import Board, Subscription
        from evennia_boards.subscriptions import unsubscribe

        board = Board.objects.create(name="Native router board")
        subscription = Subscription.objects.create(account=self.account, board=board)
        self.assertFalse(unsubscribe(None, board))
        self.assertTrue(Subscription.objects.filter(pk=subscription.pk).exists())
        read_account = copy.copy(self.account)
        read_account._state = copy.copy(self.account._state)
        read_account._state.db = "replica"
        self.assertTrue(unsubscribe(read_account, board))
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())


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
        follows.change_follow(plot, self.char1)
        follows.change_follow(plot, self.char1, thread)
        context = NoticeContext(self.account, self.char1)
        rows = list_following(context)["character"]
        explicit = next(row for row in rows if row["kind"] == "Story thread")
        self.assertTrue(any(row["kind"] == "Plot" for row in rows))
        self.assertTrue(any(row["kind"] == "Plot owner role" for row in rows))
        self.assertTrue(stop_following(context, explicit["reference"]))
        self.assertTrue(
            PlotFollow.objects.filter(
                character=self.char1, plot=plot, story_thread__isnull=True
            ).exists()
        )
        self.assertFalse(
            PlotFollow.objects.filter(character=self.char1, story_thread=thread).exists()
        )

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
