# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The rendered scene page starts when the optional Plots package is absent."""

from importlib import import_module

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.utils.test_resources import EvenniaTest

from .models import Scene
from .views import SceneDetailView

urlpatterns = [
    path("", include(("evennia_scenes.urls", "evennia_scenes"))),
    path("", include("web.urls")),
]


@override_settings(ROOT_URLCONF=__name__)
class PlotBacklinkRenderTests(EvenniaTest):
    def test_absent_plots_renders_empty_links(self):
        if apps.is_installed("evennia_plots"):
            self.skipTest("this case verifies a physically absent Plots partner")
        with self.assertRaises(ModuleNotFoundError):
            import_module("evennia_plots")
        scene = Scene.objects.create(title="Scene without Plots", creator=self.char1)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = SceneDetailView.as_view()(request, pk=scene.pk)
        html = response.render().content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn(scene.title, html)
        self.assertEqual(response.context_data["linked_plots"], [])
