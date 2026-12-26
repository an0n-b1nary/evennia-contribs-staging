# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The admin index: every model has a place, and each viewer sees only their own.

The groups are the ``ADMIN_*`` tables in ``web/website/staff_dashboard.py``. Pages
are reached by URL, so these tests use the admin site the settings install.
"""

import re
from collections import Counter
from importlib import import_module
from unittest import mock

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser, Permission
from django.test import RequestFactory, override_settings
from django.urls import include, path, resolve
from evennia.utils.test_resources import EvenniaTest
from typeclasses.characters import Character
from typeclasses.rooms import Room
from web.admin.site import SandboxAdminSite
from web.website import staff_dashboard

urlpatterns = [path("", include("web.urls"))]

HISTORY = "History and audit"
DASHBOARD_LINK = '<a href="/staff/">Staff dashboard</a>'


def listed_labels():
    """Every label in the three tables, in table order."""
    grouped = [label for _name, labels in staff_dashboard.ADMIN_GROUPS for label in labels]
    return [*grouped, *staff_dashboard.ADMIN_HISTORY, *staff_dashboard.ADMIN_OTHER]


def registered_labels():
    return {model._meta.label for model in admin.site._registry}


def admin_url(label):
    return f"/admin/{label.lower().replace('.', '/')}/"


@override_settings(ROOT_URLCONF=__name__)
class AdminIndexTestCase(EvenniaTest):
    """The test account starts as a superuser who can open the admin."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.become(superuser=True)

    def become(self, *, django_staff=True, superuser=False, builder=False, may=()):
        """Set the account's flags, and its model permissions to the codenames in *may*."""
        for permission in self.account.permissions.all():
            self.account.permissions.remove(permission)
        if builder:
            self.account.permissions.add("Builder")
        self.account.is_staff = django_staff
        self.account.is_superuser = superuser
        self.account.locks.cache_lock_bypass(self.account)
        permissions = Permission.objects.filter(codename__in=may)
        self.assertEqual(len(permissions), len(may))
        self.account.user_permissions.set(permissions)
        # Django caches these on the account, which Evennia keeps in memory.
        for cache in ("_perm_cache", "_user_perm_cache", "_group_perm_cache"):
            self.account.__dict__.pop(cache, None)

    def page(self, url="/admin/", user=None):
        request = RequestFactory().get(url, HTTP_ACCEPT="text/html")
        request.user = user or self.account
        request.resolver_match = match = resolve(url)
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = match.func(request, *match.args, **match.kwargs)
        self.assertEqual(response.status_code, 200)
        response.render()
        return response.content.decode()

    def groups(self, html):
        """The rendered groups in order: ``{name: [link to each model]}``."""
        groups = {}
        for section in re.split(r'<(?:div|details) class="app-', html)[1:]:
            name = re.search(r"<caption[^>]*>(.*?)</caption>", section)[1]
            self.assertNotIn(name, groups)
            groups[name] = re.findall(r'<th scope="row"[^>]*>\s*<a href="([^"]+)"', section)
        if "Other" in groups:
            groups["Other"].sort()  # no table sets its order
        return groups

    def expected_groups(self):
        """What the tables say a viewer of every model should see."""
        registered = registered_labels()
        tables = [*staff_dashboard.ADMIN_GROUPS, (HISTORY, staff_dashboard.ADMIN_HISTORY)]
        expected = {
            name: [admin_url(label) for label in labels if label in registered]
            for name, labels in tables
        }
        placed = {url for urls in expected.values() for url in urls}
        expected["Other"] = sorted({admin_url(label) for label in registered} - placed)
        return {name: urls for name, urls in expected.items() if urls}


class AdminTableTests(AdminIndexTestCase):
    def test_every_registered_model_has_a_place(self):
        # A renamed web/admin/apps.py would quietly bring back Evennia's own site.
        self.assertIsInstance(admin.site._wrapped, SandboxAdminSite)
        self.assertEqual(
            sorted(registered_labels() - set(listed_labels())),
            [],
            "Add each of these models to ADMIN_GROUPS, ADMIN_HISTORY or ADMIN_OTHER in "
            "web/website/staff_dashboard.py.",
        )

    def test_every_listed_model_is_registered(self):
        self.assertEqual(sorted(set(listed_labels()) - registered_labels()), [])

    def test_no_model_is_listed_twice(self):
        repeated = [label for label, count in Counter(listed_labels()).items() if count > 1]
        self.assertEqual(repeated, [])

    def test_task_groups_follow_the_dashboard(self):
        dashboard = [name for name, _entries in staff_dashboard.QUEUE_GROUPS]
        names = [name for name, _labels in staff_dashboard.ADMIN_GROUPS]
        self.assertEqual(names, [*dashboard, "Accounts and game system"])


class AdminIndexTests(AdminIndexTestCase):
    def test_superuser_index_lists_every_model_under_its_group(self):
        expected = self.expected_groups()
        for url in ("/admin/", "/admin/django/"):
            with self.subTest(url=url):
                groups = self.groups(self.page(url))
                self.assertEqual(list(groups), list(expected))
                self.assertEqual(groups, expected)

    def test_limited_staff_see_only_what_they_may_view(self):
        self.become(may=("view_post", "view_postversion", "change_board"))
        html = self.page()
        self.assertEqual(
            self.groups(html),
            {
                "Story and events": ["/admin/evennia_boards/board/", "/admin/evennia_boards/post/"],
                HISTORY: ["/admin/evennia_boards/postversion/"],
            },
        )
        self.assertNotIn('class="addlink"', html)
        self.assertEqual(html.count('class="changelink"'), 1)
        self.assertEqual(html.count('class="viewlink"'), 2)

    def test_staff_without_model_permissions_see_the_empty_message(self):
        self.become()
        html = self.page()
        self.assertIn("have permission to view or edit anything.", html)
        self.assertEqual(self.groups(html), {})
        self.assertNotIn("<details", html)

    def test_unlisted_model_appears_in_other(self):
        tables = tuple(
            (name, tuple(label for label in labels if label != "evennia_maps.RoomTile"))
            for name, labels in staff_dashboard.ADMIN_GROUPS
        )
        self.assertNotEqual(tables, staff_dashboard.ADMIN_GROUPS)
        with mock.patch.object(staff_dashboard, "ADMIN_GROUPS", tables):
            groups = self.groups(self.page())
            self.assertEqual(groups, self.expected_groups())
        self.assertIn("/admin/evennia_maps/roomtile/", groups["Other"])
        self.assertEqual(list(groups)[-1], "Other")
        self.assertNotIn("/admin/evennia_maps/roomtile/", groups["World and places"])

    def test_uninstalled_contrib_is_skipped(self):
        expected = {
            name: [url for url in urls if not url.startswith("/admin/evennia_plots/")]
            for name, urls in self.expected_groups().items()
        }
        with mock.patch.dict(admin.site._registry):
            for model in list(admin.site._registry):
                if model._meta.app_label == "evennia_plots":
                    del admin.site._registry[model]
            html = self.page()
        self.assertNotIn("/admin/evennia_plots/", html)
        self.assertEqual(self.groups(html), expected)
        self.assertIn("/admin/evennia_plots/", self.page())

    @override_settings(DJANGO_ADMIN_APP_EXCLUDE=["evennia_regions"])
    def test_excluded_app_stays_hidden(self):
        self.assertIn("/admin/evennia_regions/region/", self.expected_groups()["World and places"])
        self.assertNotIn("/admin/evennia_regions/", self.page())

    def test_grouping_twice_gives_the_same_list(self):
        request = RequestFactory().get("/admin/")
        request.user = self.account
        first = admin.site.get_app_list(request)
        self.assertEqual(admin.site.get_app_list(request), first)
        [boards] = admin.site.get_app_list(request, "evennia_boards")
        self.assertEqual(boards["app_label"], "evennia_boards")
        listed = {model["model"]._meta.label for model in boards["models"]}
        expected = {label for label in registered_labels() if label.startswith("evennia_boards.")}
        self.assertEqual(listed, expected)

    def test_row_ids_are_unique_and_described(self):
        for url in ("/admin/", "/admin/evennia_boards/", "/admin/evennia_boards/board/"):
            with self.subTest(url=url):
                html = self.page(url)
                ids = re.findall(r'\sid="([^"]+)"', html)
                self.assertEqual([i for i, count in Counter(ids).items() if count > 1], [])
                described = set(re.findall(r'aria-describedby="(admin-model-[^"]+)"', html))
                self.assertTrue(described)
                self.assertLessEqual(described, set(ids))


class AdminPageTests(AdminIndexTestCase):
    def test_app_page_lists_only_its_own_models(self):
        html = self.page("/admin/evennia_boards/")
        [(name, urls)] = self.groups(html).items()
        self.assertIn(f"<h1>{name} administration</h1>", html)
        self.assertNotIn(name, self.expected_groups())
        boards = [label for label in registered_labels() if label.startswith("evennia_boards.")]
        self.assertCountEqual(urls, map(admin_url, boards))

    def test_history_is_collapsible_only_on_the_index(self):
        section = '<details class="app-history-and-audit module"'
        index = self.page()
        self.assertIn(f"{section}>", index)
        self.assertIn(f"<summary>{HISTORY}</summary>", index)
        changelist = self.page("/admin/evennia_boards/postversion/")
        self.assertNotIn(section, changelist)
        sidebar_section = '<div class="app-history-and-audit module">'
        self.assertIn(sidebar_section, changelist)
        history = changelist.partition(sidebar_section)[2].partition("</div>")[0]
        self.assertIn(f"<caption>{HISTORY}</caption>", history)
        self.assertIn('class="model-postversion current-model"', history)
        self.assertEqual(changelist.count("current-model"), 1)
        self.assertNotIn("current-app", changelist)

    def test_changelist_and_change_form_still_render(self):
        from evennia_boards.models import Board

        board = Board.objects.create(name="Notices")
        changelist = self.page("/admin/evennia_boards/board/")
        self.assertIn(f'href="/admin/evennia_boards/board/{board.pk}/change/', changelist)
        form = self.page(f"/admin/evennia_boards/board/{board.pk}/change/")
        self.assertIn('value="Notices"', form)
        for html in (changelist, form):
            self.assertEqual(self.groups(html), self.expected_groups())

    def test_header_link_needs_dashboard_access(self):
        cases = (
            ("is_staff alone", {}, False),
            ("is_staff and Builder", {"builder": True}, True),
            ("superuser", {"superuser": True}, True),
        )
        for name, flags, shown in cases:
            self.become(may=("view_board",), **flags)
            for url in ("/admin/", "/admin/evennia_boards/board/"):
                with self.subTest(viewer=name, url=url):
                    header = self.page(url).partition('id="user-tools"')[2]
                    header = header.partition("</header>")[0]
                    self.assertIn("Welcome,", header)
                    self.assertEqual(DASHBOARD_LINK in header, shown)

    def test_login_page_renders(self):
        self.become(django_staff=False)
        for name, user in (("anonymous", AnonymousUser()), ("not staff", self.account)):
            with self.subTest(viewer=name):
                html = self.page("/admin/login/", user=user)
                self.assertIn('id="login-form"', html)
                self.assertNotIn('id="user-tools"', html)
                self.assertNotIn(DASHBOARD_LINK, html)
        self.assertIn("not authorized to access this page", html)
