# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The staff dashboard: who sees it, which lines it shows, and that its numbers are true.

Each count belongs to a contrib and is tested there. What only this game can show
is that every line's route, command and count exist together, that a line agrees
with the page it links to, and that one bad line costs nothing else.
"""

import re
from datetime import timedelta
from importlib import import_module
from unittest import mock

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path, resolve, reverse
from django.utils import timezone
from evennia.utils.test_resources import EvenniaCommandTestMixin, EvenniaTest
from typeclasses.characters import Character
from typeclasses.rooms import Room
from web.website import staff_dashboard
from web.website.views.staff import StaffDashboardView

from evennia_links.collect import resolve_dotted

urlpatterns = [path("", include("web.urls"))]


def broken_count():
    """Fail in the database, and leave the enclosing transaction needing a rollback."""
    with transaction.atomic(savepoint=False), connection.cursor() as cursor:
        cursor.execute("SELECT nope FROM nowhere")


@override_settings(ROOT_URLCONF=__name__)
class StaffDashboardTestCase(EvenniaCommandTestMixin, EvenniaTest):
    """The test account starts with no permissions and no playable character."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.become(staff=False)

    def become(self, *, staff, django_staff=False, superuser=False):
        for permission in self.account.permissions.all():
            self.account.permissions.remove(permission)
        if staff:
            self.account.permissions.add("Builder")
        self.account.is_staff = django_staff
        self.account.is_superuser = superuser
        self.account.locks.cache_lock_bypass(self.account)

    def request(self, url="/staff/", user=None):
        request = RequestFactory().get(url, HTTP_ACCEPT="text/html")
        request.user = user or self.account
        request.resolver_match = resolve(url)
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def respond(self, user=None):
        return StaffDashboardView.as_view()(self.request(user=user))

    def html(self):
        """The page's own section, without the site menu."""
        response = self.respond()
        response.render()
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        return page[page.index('id="staff-dashboard-heading"') :].partition("</section>")[0]

    def group(self, label):
        """One rendered group, from its heading to the next."""
        _before, found, after = self.html().partition(f">{label}</h2>")
        self.assertTrue(found, f"no {label} group")
        return after.partition("<h2")[0]

    def build(self):
        return staff_dashboard.build_dashboard(self.request())

    def counts(self):
        return {
            row["label"]: row["count"] for group in self.build()["groups"] for row in group["rows"]
        }

    def replace_entry(self, label, **changes):
        """Patch the table so that one line differs from the shipped one."""
        groups = tuple(
            (
                group,
                tuple(
                    entry._replace(**changes) if entry.label == label else entry
                    for entry in entries
                ),
            )
            for group, entries in staff_dashboard.QUEUE_GROUPS
        )
        self.assertNotEqual(groups, staff_dashboard.QUEUE_GROUPS)
        return mock.patch.object(staff_dashboard, "QUEUE_GROUPS", groups)

    def job(self, title="A ticket", assignee=None):
        from evennia_jobs.models import Job

        job = Job.create_job("request", self.char2, title, "Details")
        if assignee:
            job.assignee = assignee
            job.save()
        return job

    def flag(self, title="Look at this"):
        from evennia_economy.models import ReviewFlag

        return ReviewFlag.objects.create(title=title, description="Unusual")


class StaffDashboardAccessTests(StaffDashboardTestCase):
    def test_anonymous_is_sent_to_login(self):
        response = self.respond(AnonymousUser())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(f"{settings.LOGIN_URL}?next="))

    def test_ordinary_player_is_refused(self):
        with self.assertRaises(PermissionDenied):
            self.respond()

    def test_builder_sees_queues_without_the_admin_link(self):
        self.become(staff=True)
        html = self.html()
        self.assertIn("Requests and review queues", html)
        self.assertNotIn("Administration", html)
        self.assertNotIn("Django admin", html)

    def test_django_staff_without_builder_is_refused(self):
        self.become(staff=False, django_staff=True)
        with self.assertRaises(PermissionDenied):
            self.respond()

    def test_builder_with_django_staff_sees_the_admin_link(self):
        self.become(staff=True, django_staff=True)
        self.assertIn(f'<a href="{reverse("admin:index")}">Django admin</a>', self.html())

    @override_settings(RP_CHARGEN_REQUIRE_APPROVAL=True)
    def test_superuser_sees_every_queue(self):
        self.account.characters.add(self.char1)
        self.become(staff=False, superuser=True)
        html = self.html()
        for group, entries in staff_dashboard.QUEUE_GROUPS:
            self.assertIn(f">{group}</h2>", html)
            for entry in entries:
                self.assertIn(entry.label, html)
        self.assertNotIn("Django admin", html)
        self.become(staff=False, django_staff=True, superuser=True)
        self.assertIn("Django admin", self.html())

    def test_response_is_not_cached(self):
        self.become(staff=True)
        self.assertEqual(self.respond()["Cache-Control"], "private, no-store")


class StaffDashboardStateTests(StaffDashboardTestCase):
    def setUp(self):
        super().setUp()
        self.become(staff=True)

    def test_group_with_every_queue_empty_says_so(self):
        group = self.group("Economy and making")
        self.assertIn("Nothing is waiting in the queues listed here.", group)
        self.assertEqual(group.count("None waiting"), 2)
        self.assertIn("<code>+economy/flags</code>", group)

    def test_group_with_something_waiting_shows_the_number(self):
        self.flag()
        self.flag()
        group = self.group("Economy and making")
        self.assertIn("2 waiting", group)
        self.assertEqual(group.count("None waiting"), 1)
        self.assertNotIn("Nothing is waiting", group)

    def test_group_with_no_lines_is_absent(self):
        with self.replace_entry("Lore submissions and affirmation requests", route="no-such-route"):
            html = self.html()
        self.assertNotIn("Story and events", html)
        self.assertIn("World and places", html)

    def test_no_groups_at_all_says_so(self):
        with mock.patch.object(staff_dashboard, "QUEUE_GROUPS", ()):
            self.assertIn("No staff queues are available.", self.html())

    def test_jobs_line_says_it_includes_other_queues(self):
        group = self.group("Requests and review queues")
        self.assertIn("Includes tickets from other queues", group)
        self.assertIn(f'href="{reverse("job-all")}" aria-label="Open the queue: Open jobs"', group)

    def test_unmounted_route_drops_only_its_line(self):
        self.job()
        before = self.counts()
        label = "Building submissions"
        with (
            self.replace_entry(label, route="no-such-route"),
            mock.patch("evennia_building.services.pending_submission_count") as count,
            self.assertNoLogs("evennia", "WARNING"),
        ):
            after = self.counts()
            self.assertNotIn(label, self.html())
        count.assert_not_called()
        self.assertEqual(before.pop(label), 0)
        self.assertEqual(after, before)

    def test_absent_contrib_drops_its_line_without_an_error_log(self):
        before = self.counts()
        with (
            self.replace_entry("NPC permission requests", count="evennia_absent.services.count"),
            self.assertNoLogs("evennia", "WARNING"),
        ):
            after = self.counts()
        del before["NPC permission requests"]
        self.assertEqual(after, before)

    def test_failing_count_is_logged_and_hidden(self):
        self.job()
        before = self.counts()
        with (
            mock.patch("evennia_jobs.queues.open_count", side_effect=RuntimeError("broken")),
            self.assertLogs("evennia", "ERROR") as logs,
        ):
            after = self.counts()
        self.assertIn("evennia_jobs.queues.open_count failed", logs.output[0])
        self.assertEqual(before.pop("Open jobs"), 1)
        self.assertEqual(after, before)
        self.assertEqual(after["Unassigned jobs"], 1)

    def test_database_error_does_not_spoil_later_counts(self):
        self.job()
        before = self.counts()
        with (
            mock.patch("evennia_moderation.admissions.pending_count", broken_count),
            self.assertLogs("evennia", "ERROR") as logs,
        ):
            after = self.counts()
        self.assertEqual(len(logs.output), 1)
        del before["Admissions applications"]
        self.assertEqual(after, before)
        self.assertEqual(after["Open jobs"], 1)

    def test_wrong_count_path_is_logged_and_hidden(self):
        with (
            self.replace_entry("Economy review flags", count="evennia_economy.review.no_such"),
            self.assertLogs("evennia", "ERROR"),
        ):
            self.assertNotIn("Economy review flags", self.counts())

    def test_chargen_line_is_absent_and_silent_without_approval(self):
        from evennia_rp_chargen.models import CharacterBuild

        CharacterBuild.objects.update_or_create(
            character_id=self.char2.pk,
            defaults={"character_name": "Char2", "status": CharacterBuild.Status.FINALIZED},
        )
        with self.assertNoLogs("evennia", "WARNING"):
            self.assertNotIn("Characters and conflict", self.html())
        with override_settings(RP_CHARGEN_REQUIRE_APPROVAL=True):
            group = self.group("Characters and conflict")
            self.assertIn("1 waiting", group)
            self.assertIn("<code>+chargen/list finalized</code>", group)


class StaffDashboardTableTests(StaffDashboardTestCase):
    def entries(self):
        return [entry for _label, entries in staff_dashboard.QUEUE_GROUPS for entry in entries]

    def test_every_route_and_count_resolves(self):
        for entry in self.entries():
            with self.subTest(entry=entry.label):
                self.assertNotEqual(bool(entry.route), bool(entry.command))
                if entry.route:
                    self.assertTrue(reverse(entry.route))
                self.assertTrue(apps.is_installed(entry.count.partition(".")[0]))
                self.assertTrue(callable(resolve_dotted(entry.count)))
        for label, route, _gate in staff_dashboard.ADMIN_LINKS:
            with self.subTest(entry=label):
                self.assertTrue(reverse(route))

    def test_every_command_and_switch_exists(self):
        from commands.default_cmdsets import AccountCmdSet, CharacterCmdSet

        commands = {}
        for cmdset_class in (AccountCmdSet, CharacterCmdSet):
            cmdset = cmdset_class()
            cmdset.at_cmdset_creation()
            commands.update({command.key: command for command in cmdset.commands})
        for entry in self.entries():
            if not entry.command:
                continue
            with self.subTest(command=entry.command):
                key, _slash, switch = entry.command.split()[0].partition("/")
                self.assertIn(key, commands)
                if switch:
                    self.assertIn(switch, commands[key].switch_options)

    def test_the_sheet_command_lists_the_waiting_sheet(self):
        """`+chargen finalized` would look up a character by that name instead."""
        from evennia_rp_chargen.commands import CmdChargen
        from evennia_rp_chargen.models import CharacterBuild

        CharacterBuild.objects.update_or_create(
            character_id=self.char2.pk,
            defaults={"character_name": "Waiting", "status": CharacterBuild.Status.FINALIZED},
        )
        entry = next(entry for entry in self.entries() if "chargen" in entry.count)
        args = entry.command.removeprefix(CmdChargen.key)
        self.become(staff=True)
        self.assertIn("Waiting", self.call(CmdChargen(), args, caller=self.char1))


class StaffDashboardAgreementTests(StaffDashboardTestCase):
    def setUp(self):
        super().setUp()
        self.become(staff=True)

    def application(self, **kwargs):
        from evennia_moderation.models import Application

        return Application.objects.create(
            job=self.job("An application"), account_name="Applicant", **kwargs
        )

    def linked_page(self, label):
        """Render the page a line links to, as staff playing a staff character."""
        url = next(
            row["url"]
            for group in self.build()["groups"]
            for row in group["rows"]
            if row["label"] == label
        )
        request = self.request(url)
        match = request.resolver_match
        response = match.func(request, *match.args, **match.kwargs)
        if hasattr(response, "render"):
            response.render()
        return response.content.decode()

    def test_each_linked_page_lists_what_its_line_counts(self):
        from evennia_building.models import BuildProject, BuildSubmission
        from evennia_lore.models import LoreEntry

        self.account.characters.add(self.char1)
        for name in ("First", "Second"):
            self.job(f"{name} ticket")
            LoreEntry.create_entry(
                title=f"{name} entry", author=self.char2, body="Text"
            ).request_affirmation(requested_by=self.char2)
            project = BuildProject.objects.create(
                name=f"{name} build", owner=self.char2, state="submitted"
            )
            BuildSubmission.objects.create(
                project=project, revision=1, snapshot={}, fingerprint=name
            )
        self.job("Closed ticket").close()
        counts = self.counts()
        # Affirmation requests file tickets too, so there are more than two of those.
        for label, noun, rows in (
            ("Open jobs", "ticket", r'href="/jobs/(\d+)/"'),
            ("Lore submissions and affirmation requests", "entry", r'href="/lore/(\d+)/"'),
            ("Building submissions", "build", r'href="/building/submissions/(\d+)/"'),
        ):
            with self.subTest(label=label):
                html = self.linked_page(label)
                self.assertGreaterEqual(counts[label], 2)
                self.assertEqual(counts[label], len(set(re.findall(rows, html))))
                self.assertIn(f"First {noun}", html)
                self.assertIn(f"Second {noun}", html)
                self.assertNotIn(f"Closed {noun}", html)

    def test_assigned_means_the_character_being_played(self):
        self.account.characters.add(self.char1)
        self.account.characters.add(self.char2)
        self.job("Mine", assignee=self.char1)
        self.job("My other character's", assignee=self.char2)
        self.job("Also my other character's", assignee=self.char2)
        self.assertEqual(self.counts()["Jobs assigned to you"], 1)
        with mock.patch.object(self.account, "get_all_puppets", return_value=[self.char2]):
            self.assertEqual(self.counts()["Jobs assigned to you"], 2)

    def test_no_character_drops_the_assigned_line(self):
        self.job("Someone's", assignee=self.char1)
        with self.assertNoLogs("evennia", "WARNING"):
            counts = self.counts()
        self.assertNotIn("Jobs assigned to you", counts)
        self.assertEqual(counts["Open jobs"], 1)

    def test_loading_twice_writes_nothing(self):
        """Reading the account's characters re-saves that list, as on every page, so skip it."""
        waiting = self.application(expires_at=timezone.now() + timedelta(days=1))
        expired = self.application(expires_at=timezone.now() - timedelta(days=1))
        request = self.request()
        with (
            mock.patch.object(staff_dashboard, "web_character", return_value=self.char1),
            CaptureQueriesContext(connection) as queries,
        ):
            for _ in range(2):
                dashboard = staff_dashboard.build_dashboard(request)
        rows = {row["label"]: row["count"] for g in dashboard["groups"] for row in g["rows"]}
        self.assertEqual(rows["Admissions applications"], 1)
        self.assertIn("Jobs assigned to you", rows)
        verbs = {query["sql"].split()[0] for query in queries}
        self.assertLessEqual(verbs, {"SELECT", "SAVEPOINT", "RELEASE"})
        for application in (waiting, expired):
            application.refresh_from_db()
            self.assertEqual(application.status, "pending")

    def test_query_count_does_not_grow_with_rows(self):
        def measure():
            with (
                mock.patch.object(staff_dashboard, "web_character", return_value=self.char1),
                CaptureQueriesContext(connection) as queries,
            ):
                self.build()
            return len(queries)

        self.job()
        self.flag()
        measure()
        one = measure()
        for _ in range(4):
            self.job()
            self.flag()
        self.assertEqual(measure(), one)
