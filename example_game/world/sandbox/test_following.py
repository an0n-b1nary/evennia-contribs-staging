# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The reference game uses the same live source rows in command and web."""

import re
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.middleware.csrf import CsrfViewMiddleware
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_links.notices import NoticeContext
from evennia_notices import views
from evennia_notices.commands import CmdFollowing
from evennia_notices.following import list_following

urlpatterns = [path("", include("web.urls"))]


@override_settings(ROOT_URLCONF=__name__)
class FollowingSeams(EvenniaCommandTest):
    """Real account, plot, thread and Topics rows render and stop in both surfaces."""

    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.session.puppet = self.char1

    def command(self, args="", switch=None):
        command = CmdFollowing()
        command.caller = self.char1
        command.session = self.session
        command.args = args
        command.switches = [switch] if switch else []
        with patch.object(command, "msg") as output:
            command.func()
        return output.call_args.args[0]

    def test_older_notices_command_module_without_following(self):
        from commands.default_cmdsets import AccountCmdSet

        real_import = import_module
        legacy = SimpleNamespace(CmdNotices=real_import("evennia_notices.commands").CmdNotices)

        def load(name):
            if name == "evennia_notices.commands":
                return legacy
            return real_import(name)

        with patch("commands.default_cmdsets.import_module", side_effect=load):
            commands = AccountCmdSet()
        self.assertIsNotNone(commands.get("+notices"))
        self.assertIsNone(commands.get("+following"))

    def test_rendered_and_command_overview_and_stop(self):
        from commands.default_cmdsets import AccountCmdSet

        from evennia_boards.models import Board, Subscription
        from evennia_notices.models import TopicFollow
        from evennia_plots import follows, threads
        from evennia_plots.models import PlotFollow, PlotThread

        self.assertEqual(sum(cmd.key == "+following" for cmd in AccountCmdSet().commands), 1)
        board = Board.objects.create(name="Public bulletin")
        subscription = Subscription.objects.create(account=self.account, board=board)
        plot = PlotThread.create_thread("Open investigation", self.char1)
        plot.activate()
        thread = threads.add_thread(plot, self.char1, "The missing bell")
        follows.change_follow(plot, self.char1)
        follows.change_follow(plot, self.char1, thread)
        tag = TopicFollow.objects.create(character=self.char1, namespace="tag", name="climate")
        region = TopicFollow.objects.create(character=self.char1, namespace="region", name="harbor")

        context = NoticeContext(self.account, self.char1, self.session)
        rows = list_following(context)
        expected = {
            ("account", "Board", "Public bulletin"),
            ("character", "Plot", f"Plot #{plot.plot_number}: {plot.name}"),
            (
                "character",
                "Story thread",
                f"Plot #{plot.plot_number}: {plot.name} — thread #{thread.number}: {thread.title}",
            ),
            ("character", "Topic tag", "climate"),
            ("character", "Lore region", "region/harbor"),
            ("character", "Plot owner role", f"Plot #{plot.plot_number}: {plot.name}"),
        }
        actual = {
            (scope, row["kind"], row["title"])
            for scope in ("account", "character")
            for row in rows[scope]
        }
        self.assertEqual(actual, expected)
        self.assertEqual(len([row for row in rows["character"] if row.get("reference")]), 4)

        request = RequestFactory().get("/notices/following/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        request.session["puppet"] = self.char1.pk
        response = views.following(request).render()
        for _scope, _kind, title in expected:
            self.assertContains(response, title)
        self.assertContains(response, "Automatic while you own this plot.")
        self.assertContains(response, 'aria-label="Stop following Story thread:')
        command_text = self.command()
        for _scope, _kind, title in expected:
            self.assertIn(title, command_text)
        plot_row = next(row for row in rows["character"] if row["kind"] == "Plot")
        self.assertIn("Follow stopped.", self.command(plot_row["reference"], "stop"))
        self.assertFalse(
            PlotFollow.objects.filter(
                character=self.char1, plot=plot, story_thread__isnull=True
            ).exists()
        )
        self.assertTrue(
            PlotFollow.objects.filter(character=self.char1, story_thread=thread).exists()
        )
        self.assertTrue(plot.owners.filter(character=self.char1).exists())

        csrf_response = CsrfViewMiddleware(lambda _request: response).process_response(
            request, response
        )
        csrf = re.search(
            r'name="csrfmiddlewaretoken" value="([^"]+)"', csrf_response.content.decode()
        )
        self.assertIsNotNone(csrf)
        topic_row = next(row for row in rows["character"] if row["kind"] == "Topic tag")
        post = RequestFactory().post(
            "/notices/following/stop/",
            {"reference": topic_row["reference"], "csrfmiddlewaretoken": csrf.group(1)},
        )
        post.user = self.account
        post.session = request.session
        post.COOKIES[settings.CSRF_COOKIE_NAME] = csrf_response.cookies[
            settings.CSRF_COOKIE_NAME
        ].value
        stopped = views.stop_following(post)
        self.assertEqual(stopped.status_code, 302)
        self.assertFalse(TopicFollow.objects.filter(pk=tag.pk).exists())
        self.assertTrue(TopicFollow.objects.filter(pk=region.pk).exists())
        self.assertTrue(Subscription.objects.filter(pk=subscription.pk).exists())
