# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""`plot=<number>` on the calendar's event list: what it finds, and for whom."""

import re
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_plots.models import (
    PlotCalendarLink,
    PlotThread,
    StoryCalendarLink,
    StoryThread,
)
from evennia_plots.permissions import is_plot_staff
from evennia_plots.views import PlotDetailView

if apps.is_installed("evennia_calendar"):
    from evennia_calendar.test_list_filters import ListCase
else:
    ListCase = EvenniaCommandTest


@skipUnless(apps.is_installed("evennia_calendar"), "requires evennia_calendar")
class PlotCase(ListCase):
    """char1 and account are staff. char2 and account2 are an ordinary player."""

    def setUp(self):
        super().setUp()
        self.account2.characters.add(self.char2)
        self.assertFalse(is_plot_staff(self.char2))
        self.first = self.event("Feast", days=1)
        self.second = self.event("Duel", days=2)
        self.event("Unlinked", days=3)

    def plot(self, number, *events, owner=None, privacy="public"):
        plot = PlotThread.create_thread(name=f"Plan {number}", creator=owner, privacy=privacy)
        PlotThread.objects.filter(pk=plot.pk).update(plot_number=number)
        plot.refresh_from_db()
        for event in events:
            PlotCalendarLink.create_link(plot, event)
        return plot

    def finds(self, value, user, character):
        """The one answer the web, the API and the game give this viewer."""
        query = f"plot={value}"
        web, api = self.web(query, user), self.api(query, user)
        self.assertEqual(web, api)
        shown = self.game(f"/list {query}", caller=character)
        titles = [title for title in ("Feast", "Duel", "Unlinked") if title in shown]
        self.assertEqual(titles, web)
        return web

    def link(self, plot, event, status, asked_by=None):
        thread = StoryThread.objects.create(
            plot=plot,
            number=StoryThread.objects.filter(plot=plot).count() + 1,
            title="Who rang it?",
            status=status,
            created_by=asked_by,
        )
        StoryCalendarLink.objects.create(story_thread=thread, event_id=event.pk)
        return thread


class TestPlotFilter(PlotCase):
    def test_it_takes_the_number_players_see(self):
        plot = self.plot(9012, self.first)
        self.assertNotEqual(plot.pk, plot.plot_number)
        for value in ("9012", "%239012", "009012"):
            with self.subTest(value=value):
                self.assertEqual(self.web(f"plot={value}", self.account2), ["Feast"])
                self.assertEqual(self.api(f"plot={value}", self.account2), ["Feast"])
        self.assertIn("Feast", self.game("/list plot=#9012", caller=self.char2))
        self.assertEqual(self.finds("9012", self.account2, self.char2), ["Feast"])
        self.assertEqual(self.finds(plot.pk, self.account2, self.char2), [])

    def test_a_malformed_number_is_refused(self):
        self.plot(12, self.first)
        message = "Give a plot number, such as 12."
        for value in ("abc", "-1", "12.3", "²", "1 2", "#", "##12", "Plan 12"):
            query = f"plot={value.replace('#', '%23').replace(' ', '+')}"
            with self.subTest(value=value):
                self.assertEqual(self.web(query, self.account2), message)
                self.assertEqual(self.api(query, self.account2), message)
                self.assertEqual(self.game(f"/list plot={value}", caller=self.char2), message)

    def test_a_number_no_plot_has_finds_nothing(self):
        for value in ("77", "0", "2147483647", "2147483648", "9" * 200):
            with self.subTest(value=value):
                self.assertEqual(self.finds(value, self.account2, self.char2), [])

    def test_it_combines_and_names_the_number_only(self):
        plot = self.plot(12, self.first, self.second)
        self.attend(self.first, "Cy")
        self.assertEqual(self.web("plot=12&with=cy", self.account2), ["Feast"])
        html = self.html("plot=%23012", self.account2)
        self.assertIn('aria-label="Remove filter Plot: #12"', html)
        self.assertNotIn(plot.name, html)
        shown = self.game("/list plot=12", caller=self.char2)
        self.assertIn("Upcoming Events, plot=#12 == (2 events)", shown)
        self.assertNotIn(plot.name, shown)

    def test_a_cancelled_event_stays_hidden(self):
        self.plot(12, self.first, self.second)
        self.first.cancel()
        self.assertEqual(self.finds("12", self.account, self.char1), ["Duel"])


class TestPrivatePlots(PlotCase):
    def test_a_hidden_plot_looks_like_a_missing_one(self):
        hidden = self.plot(4111, self.first, owner=self.char1, privacy="private")
        self.assertEqual(hidden.calendar_links.count(), 1)

        def page(number, user):
            html = self.html(f"plot={number}", user)
            html = re.sub(r'(csrfmiddlewaretoken" value=)"\w+"', r"\1", html)
            return html.replace(str(number), "N")

        for user in (self.account2, AnonymousUser()):
            self.assertEqual(page(4111, user), page(4222, user))
        self.assertIn("No events found matching those filters.", page(4111, self.account2))
        self.assertEqual(self.api("plot=4111", self.account2), [])
        self.assertEqual(self.api("plot=4222", self.account2), [])
        shown = [self.raw(f"/list plot={number}", caller=self.char2) for number in (4111, 4222)]
        self.assertEqual(shown[0].replace("4111", "N"), shown[1].replace("4222", "N"))

    def test_an_owner_finds_their_own(self):
        self.plot(12, self.first, owner=self.char2, privacy="private")
        self.assertEqual(self.finds("12", self.account2, self.char2), ["Feast"])

    def test_staff_find_all_of_them(self):
        self.plot(12, self.first, owner=self.char2, privacy="private")
        self.assertEqual(self.finds("12", self.account, self.char1), ["Feast"])
        self.account.characters.remove(self.char1)
        with patch.object(self.account, "get_all_puppets", return_value=[]):
            self.assertEqual(self.web("plot=12"), ["Feast"])
            self.assertEqual(self.api("plot=12"), ["Feast"])

    def test_a_character_off_the_roster_does_not_open_its_plots_on_the_web(self):
        self.plot(12, self.first, owner=self.char2, privacy="private")
        self.event("Own", creator=self.char2, host="Char2", days=4)
        self.account2.characters.remove(self.char2)
        with patch.object(self.account2, "get_all_puppets", return_value=[self.char2]):
            self.assertEqual(self.web("plot=12", self.account2), [])
            self.assertEqual(self.api("plot=12", self.account2), [])
            self.assertEqual(self.web("by=me", self.account2), ["Own"])
            self.assertEqual(self.api("by=me", self.account2), ["Own"])
        self.assertIn("Feast", self.game("/list plot=12", caller=self.char2))


class TestThreadLinks(PlotCase):
    def test_an_open_thread_counts_for_everyone(self):
        self.link(self.plot(12), self.first, StoryThread.Status.OPEN)
        self.assertEqual(self.finds("12", self.account2, self.char2), ["Feast"])

    def test_a_held_thread_counts_only_for_those_who_see_it(self):
        plot = self.plot(12)
        for event, status in (
            (self.first, StoryThread.Status.REQUESTED),
            (self.second, StoryThread.Status.DECLINED),
        ):
            self.link(plot, event, status, asked_by=self.char2)
        both = ["Feast", "Duel"]
        self.assertEqual(self.finds("12", self.account2, self.char2), both)
        self.assertEqual(self.finds("12", self.account, self.char1), both)
        self.assertEqual(self.web("plot=12", AnonymousUser()), [])
        StoryThread.objects.update(created_by=None)
        self.assertEqual(self.finds("12", self.account2, self.char2), [])
        plot.owners.create(character=self.char2)
        self.assertEqual(self.finds("12", self.account2, self.char2), both)

    @override_settings(ROOT_URLCONF="evennia_plots.tests")
    def test_the_plot_page_follows_the_same_roster_rule(self):
        plot = self.plot(12)
        self.link(plot, self.first, StoryThread.Status.REQUESTED, asked_by=self.char2)

        def shown():
            request = RequestFactory().get("/")
            request.user, request.session = self.account2, {}
            with patch.object(self.account2, "get_all_puppets", return_value=[self.char2]):
                response = PlotDetailView.as_view()(request, pk=plot.pk)
            return [link.event.title for link in response.context_data["event_links"]]

        self.assertEqual(shown(), ["Feast"])
        self.account2.characters.remove(self.char2)
        self.assertEqual(shown(), [])

    def test_a_whole_plot_link_counts_beside_a_held_one(self):
        plot = self.plot(12, self.first)
        self.link(plot, self.first, StoryThread.Status.REQUESTED)
        self.assertEqual(self.finds("12", self.account2, self.char2), ["Feast"])


@override_settings(LINKS_GAME_PAGE_SIZE=1)
class TestAccessLostWhileReading(PlotCase):
    """Each page of an open list checks again what the reader may see."""

    def setUp(self):
        super().setUp()
        self.puppet()
        for subject in (self.account, self.char1):
            subject.permissions.clear()
        self.account.is_superuser = False
        self.account.save()
        self.assertFalse(is_plot_staff(self.char1))

    def opens(self):
        shown = self.game("/list plot=12")
        self.assertIn("(2 events)", shown)
        self.assertIn("Feast", shown)
        self.assertNotIn("Duel", shown)

    def test_the_plot_is_made_private(self):
        plot = self.plot(12, self.first, self.second)
        self.opens()
        PlotThread.objects.filter(pk=plot.pk).update(privacy="private")
        self.assertEqual(self.type("n"), "No upcoming events match plot=#12.")
        self.assertEqual(self.web("plot=12"), [])
        self.assertIsNone(self.char1.ndb._more)

    def test_a_thread_is_declined(self):
        plot = self.plot(12, self.first)
        thread = self.link(plot, self.second, StoryThread.Status.OPEN, asked_by=self.char2)
        self.opens()
        StoryThread.objects.filter(pk=thread.pk).update(status=StoryThread.Status.DECLINED)
        shown = self.type("n")
        self.assertIn("(1 event)", shown)
        self.assertNotIn("Duel", shown)
        self.assertEqual(self.web("plot=12"), ["Feast"])


@skipUnless(apps.is_installed("evennia_calendar"), "requires evennia_calendar")
class TestReceiver(EvenniaCommandTest):
    def test_only_the_event_list_has_it(self):
        from evennia_links.collect import collect_dicts
        from evennia_links.list_filters import collect_list_filters

        event = apps.get_model("evennia_calendar", "CalendarEvent")
        with self.assertNumQueries(0):
            self.assertEqual(list(collect_dicts(collect_list_filters, sender=event)), ["plot"])
            self.assertEqual(collect_dicts(collect_list_filters, sender=PlotThread), {})
