# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Selected tests against the disposable game's persistent mixed-version schema."""

import json
import os
import sys
import unittest
from importlib import import_module, metadata
from pathlib import Path
from unittest.mock import Mock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.utils.create import create_account, create_object

urlpatterns = [
    path("", include(("evennia_scenes.urls", "evennia_scenes"))),
    path("lore/", include("evennia_lore.urls")),
    path("plots/", include("evennia_plots.urls")),
    path("", include("web.urls")),
]
FIXTURE = Path("plot-follow-mixed-fixture.json")


class PlotFollowMixedReaderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(override_settings(ROOT_URLCONF=__name__))
        partner = os.environ["ECS_PLOT_MIXED_PARTNER"]
        version = os.environ["ECS_PLOT_MIXED_VERSION"]
        package = f"evennia_{partner}"
        module = import_module(package)
        self.assertEqual(metadata.version(f"evennia-{partner}"), version)
        self.assertEqual(module.__version__, version)
        self.assertTrue(apps.is_installed(package))
        path = Path(module.__file__).resolve()
        self.assertEqual(
            path.is_relative_to(Path(sys.prefix)), not self._testMethodName.startswith("test_seed_")
        )

    def character(self, key):
        return create_object("evennia.DefaultCharacter", key=key, nohome=True)

    def plot(self, name, actor, **kwargs):
        from evennia_plots.models import PlotThread

        plot = PlotThread.create_thread(name, actor, **kwargs)
        plot.activate()
        return plot

    def endpoints(self, actor):
        from evennia_plots import threads

        public = self.plot("Profile public legacy parent", actor)
        hidden = self.plot("Profile restricted scope parent", actor)
        scope = threads.add_thread(hidden, actor, "Profile restricted question")
        scope.status = "declined"
        scope.save(update_fields=["status"])
        return public, hidden, scope

    def rendered(self, view, pk):
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = view.as_view()(request, pk=pk)
        self.assertEqual(response.status_code, 200)
        return response.render().content.decode()

    def test_seed_scenes(self):
        from evennia_plots.models import ScenePlotLink, StorySceneLink
        from evennia_scenes.models import Scene

        actor = self.character("Profile scene author")
        public, hidden, scope = self.endpoints(actor)
        scene = Scene.objects.create(title="Profile source scene", creator=actor)
        self.assertTrue(ScenePlotLink.create_link(scene, public, actor)[1])
        self.assertTrue(ScenePlotLink.create_link(scene, hidden, actor, story_thread=scope)[1])
        self.assertTrue(
            StorySceneLink.objects.filter(story_thread=scope, scene_id=scene.pk).exists()
        )
        FIXTURE.write_text(
            json.dumps({"scene": scene.pk, "public": public.pk, "hidden": hidden.pk})
        )

    def test_base_scenes_omits_restricted_backlink(self):
        from evennia_scenes.models import Scene
        from evennia_scenes.views import SceneDetailView

        fixture = json.loads(FIXTURE.read_text())
        scene = Scene.objects.get(pk=fixture["scene"])
        html = self.rendered(SceneDetailView, scene.pk)
        self.assertIn("Profile public legacy parent", html)
        self.assertNotIn("Profile restricted scope parent", html)

    def test_seed_lore(self):
        from evennia_lore.models import LoreEntry, StoryLoreLink
        from evennia_lore.plot_links import create_link

        actor = self.character("Profile lore author")
        public, hidden, scope = self.endpoints(actor)
        entry = LoreEntry.objects.create(
            entry_number=41, title="Profile source lore", author=actor, status="published"
        )
        self.assertTrue(create_link(entry, public, actor)[1])
        self.assertTrue(create_link(entry, hidden, actor, scope)[1])
        self.assertTrue(
            StoryLoreLink.objects.filter(entry=entry, story_thread_id=scope.pk).exists()
        )
        FIXTURE.write_text(
            json.dumps({"entry": entry.pk, "public": public.pk, "hidden": hidden.pk})
        )

    def test_base_lore_omits_restricted_backlink_and_weight(self):
        from evennia_lore.models import LoreEntry
        from evennia_lore.selection import _lean_matches
        from evennia_lore.views import LoreDetailView
        from evennia_plots.models import PlotThread

        fixture = json.loads(FIXTURE.read_text())
        entry = LoreEntry.objects.get(pk=fixture["entry"])
        html = self.rendered(LoreDetailView, entry.pk)
        self.assertIn("Profile public legacy parent", html)
        self.assertNotIn("Profile restricted scope parent", html)
        for key, expected in (("public", True), ("hidden", False)):
            plot = PlotThread.objects.get(pk=fixture[key])
            self.assertEqual(_lean_matches(entry, "plot", plot.plot_number), expected)

    def test_base_plots_with_new_scenes_and_lore(self):
        from evennia_lore.models import LoreEntry, PlotLoreLink
        from evennia_lore.plot_links import create_link
        from evennia_plots import threads
        from evennia_plots.models import ScenePlotLink
        from evennia_scenes.models import Scene
        from evennia_scenes.views import SceneDetailView

        actor = self.character("Profile legacy plot owner")
        plot = self.plot("Profile plot on the older release", actor)
        story = threads.add_thread(plot, actor, "Profile older plot story")
        scene = Scene.objects.create(title="Profile current scene", creator=actor)
        self.assertTrue(ScenePlotLink.create_link(scene, plot, actor)[1])
        self.assertIn(plot.name, self.rendered(SceneDetailView, scene.pk))
        entry = LoreEntry.objects.create(
            entry_number=42, title="Profile current lore", author=actor
        )
        self.assertTrue(create_link(entry, plot, actor)[1])
        self.assertTrue(PlotLoreLink.objects.filter(entry=entry, thread_id=plot.pk).exists())
        with self.assertRaisesRegex(PermissionDenied, "unavailable"):
            create_link(entry, plot, actor, story)

    def test_base_inbox_routes_legacy_plots_and_holds_follows(self):
        from evennia_notices.models import DeliveryReceipt
        from evennia_plots import threads
        from evennia_plots.models import PlotNoticeReceipt, PlotUpdate

        owner = self.character("Profile inbox owner")
        account = create_account("Profile Inbox owner", "", "twenty-giant-falcons-72")
        account.characters.add(owner)
        plot = self.plot("Profile older Inbox test", owner, contribution_policy="request")
        requester = self.character("Profile inbox requester")
        request = threads.add_thread(plot, requester, "Profile older transaction request")
        prior = PlotNoticeReceipt.objects.get(thread=request, kind="request")
        self.assertEqual(prior.state, "inbox")
        self.assertTrue(
            DeliveryReceipt.objects.filter(source="plots", event_id=prior.event_key).exists()
        )
        session = Mock(logged_in=True)
        session.get_account.return_value = account
        session.get_puppet.return_value = owner
        with patch("evennia.server.sessionhandler.SESSIONS.get_sessions", return_value=[session]):
            PlotUpdate.create_update(plot, owner, "Profile routine follow activity")
        row = PlotNoticeReceipt.objects.get(plot=plot, kind="follow")
        self.assertEqual(row.state, "pending")
        self.assertFalse(
            DeliveryReceipt.objects.filter(source="plots", event_id=row.event_key).exists()
        )
        session.msg.assert_not_called()
