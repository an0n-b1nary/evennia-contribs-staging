# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The event list's filters on the web, in the API and in `+calendar`."""

import datetime
from html.parser import HTMLParser
from importlib import import_module
from unittest import skipIf, skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.http import QueryDict
from django.test import RequestFactory, override_settings
from django.urls import path
from django.utils import timezone
from evennia.server.inputfuncs import text as typed_text
from evennia.utils.ansi import strip_ansi
from evennia.utils.test_resources import EvenniaCommandTest
from evennia.utils.text2html import parse_html
from rest_framework.test import APIRequestFactory, force_authenticate

from evennia_calendar.api.views import CalendarEventViewSet
from evennia_calendar.commands import CmdCalendar
from evennia_calendar.list_filters import EVENT_FILTERS
from evennia_calendar.models import RSVP, CalendarEvent, EventCluster, EventTag
from evennia_calendar.tests import urlpatterns as calendar_urlpatterns
from evennia_calendar.views import CalendarListView

NEEDS_A_DATE = "Give a date, such as 2026-11-01."
urlpatterns = calendar_urlpatterns


class NoWeb:
    """A URLconf for a game without the calendar's pages."""

    urlpatterns = [path("", lambda request: None)]  # noqa: RUF012


class Page(HTMLParser):
    """The links on a page, by text or label, and what its filter form submits."""

    def __init__(self, source):
        super().__init__()
        self.links, self.form, self.onclicks = {}, {}, []
        self._link = self._select = None
        self._filters = False
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self._link = attrs
            self.onclicks.append(attrs.get("onclick"))
            if "aria-label" in attrs:
                self.links[attrs["aria-label"]] = attrs.get("href")
        elif tag == "form":
            self._filters = attrs.get("role") == "search"
        elif not self._filters:
            return
        elif tag == "select":
            self._select = attrs["name"]
        elif tag == "option" and "selected" in attrs:
            self.form[self._select] = attrs["value"]
        elif tag == "input" and (attrs.get("type") != "checkbox" or "checked" in attrs):
            self.form[attrs["name"]] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "a":
            self._link = None

    def handle_data(self, data):
        if self._link is not None and data.strip():
            self.links.setdefault(data.strip(), self._link.get("href"))


@override_settings(ROOT_URLCONF=__name__, SITE_URL="https://example.com")
class ListCase(EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.account.characters.add(self.char1)

    def event(self, title, *, days=5, host="Ana", creator=None, tags=(), when=None, **fields):
        event = CalendarEvent.objects.create(
            title=title,
            scheduled_time=when or self.now + datetime.timedelta(days=days),
            creator=creator,
            creator_name=host,
            **fields,
        )
        for tag in tags:
            event.tags.add(EventTag.objects.get_or_create(name=tag)[0])
        return event

    def attend(self, event, name, status=RSVP.Status.CONFIRMED, character=None):
        return RSVP.objects.create(
            event=event, character=character, character_name=name, status=status
        )

    def response(self, query="", user=None):
        request = RequestFactory().get(f"/calendar/list/?{query}")
        request.user = user or self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return CalendarListView.as_view()(request).render()

    def html(self, query="", user=None):
        return self.response(query, user).content.decode()

    def web(self, query="", user=None):
        response = self.response(query, user)
        errors = response.context_data["filter_errors"]
        titles = [event.title for event in response.context_data["events"]]
        if errors:
            self.assertEqual(titles, [])
            self.assertIn(errors[0]["message"], response.content.decode())
            return errors[0]["message"]
        return titles

    def api(self, query="", user=None):
        request = APIRequestFactory().get(f"/api/v1/events/?{query}")
        force_authenticate(request, user or self.account)
        response = CalendarEventViewSet.as_view({"get": "list"})(request)
        if response.status_code == 400:
            return str(next(iter(response.data.values()))[0])
        self.assertEqual(response.status_code, 200)
        return [event["title"] for event in response.data["results"]]

    def puppet(self):
        if not self.session.puppet:
            self.account.puppet_object(self.session, self.char1)

    def raw(self, args="", caller=None):
        """What the command sends, with its markup."""
        self.puppet()
        caller = caller or self.char1
        with patch.object(caller, "msg") as msg:
            self.run_command(args, caller)
        return self.sent(msg)

    def run_command(self, args, caller):
        command = CmdCalendar()
        command.caller, command.session = caller, self.session
        command.cmdstring, command.args = "+calendar", args
        if not command.at_pre_cmd():
            command.parse()
            command.func()

    @staticmethod
    def sent(msg):
        shown = [call.kwargs.get("text") or (call.args or ("",))[0] for call in msg.call_args_list]
        return "\n".join(text[0] if isinstance(text, tuple) else text for text in shown)

    def game(self, args="", caller=None):
        return strip_ansi(self.raw(args, caller))

    def type(self, line):
        with patch.object(self.char1, "msg") as msg:
            typed_text(self.session, line)
        return strip_ansi(self.sent(msg))


class TestEveryFilterEverywhere(ListCase):
    """One table of cases, run through the web, the API and the game."""

    def setUp(self):
        super().setUp()
        feast = self.event("Feast", tags=("Fire",), description="Bring a lantern.", days=1)
        self.attend(feast, "Cy")
        duel = self.event("Duel at dawn", host="Émile", tags=("Fireworks", "War"), days=2)
        self.attend(duel, "Bo")
        self.attend(duel, "Cy", RSVP.Status.WAITLISTED)
        self.event("100% luck", host="O'Neil", days=3)
        old = self.event("Old ball", tags=("fire",), days=-3)
        self.attend(old, "Bo")
        self.event("Ancient ball", host="Émile", days=-4)
        gone = self.event("Cancelled ball", tags=("Fire",), is_cancelled=True)
        self.attend(gone, "Cy")
        self.titles = ("Feast", "Duel at dawn", "100% luck", "Old ball", "Ancient ball")

    def in_game(self, args):
        shown = self.game(args)
        self.assertNotIn("Cancelled ball", shown)
        found = [title for title in self.titles if title in shown.split("\n", 1)[-1]]
        return found or shown

    def test_matches(self):
        for name, value, upcoming, past in (
            ("q", "LANTERN", ["Feast"], []),
            ("q", "ball", [], ["Old ball", "Ancient ball"]),
            ("q", "100%", ["100% luck"], []),
            ("q", ".*", [], []),
            ("by", "ana", ["Feast"], ["Old ball"]),
            ("by", "ÉMILE", ["Duel at dawn"], ["Ancient ball"]),
            ("by", "émile", ["Duel at dawn"], ["Ancient ball"]),
            ("by", "o'neil", ["100% luck"], []),
            ("by", "An", [], []),
            ("with", "cy", ["Feast"], []),
            ("with", "Bo", ["Duel at dawn"], ["Old ball"]),
            ("tag", "FIRE", ["Feast"], ["Old ball"]),
            ("tag", "war", ["Duel at dawn"], []),
            ("tag", "works", [], []),
        ):
            query = QueryDict(mutable=True)
            query[name] = value
            query = query.urlencode()
            with self.subTest(name=name, value=value):
                self.assertEqual(self.web(query), upcoming)
                self.assertEqual(self.web(f"{query}&past=1"), past)
                self.assertEqual(self.api(query), [*reversed(past), *upcoming])
                shown = f"{name}={value}"
                self.assertEqual(
                    self.in_game(f"/list {shown}"),
                    upcoming or f"No upcoming events match {shown}.",
                )
                self.assertEqual(
                    self.in_game(f"/past {shown}"), past or f"No past events match {shown}."
                )

    def test_search_uses_the_whole_text(self):
        self.event("Sum a=b", days=6)
        self.assertEqual(self.in_game("/search lantern"), ["Feast"])
        self.assertIn("Sum a=b", self.game("/search a=b"))
        self.assertIn("Sum a=b", self.game("/list q=a=b"))
        self.assertEqual(self.game("/search ball"), 'No upcoming events match "ball".')
        self.assertEqual(self.game("/search"), "Usage: +calendar/search <text>")

    def test_a_filter_without_a_switch_lists_upcoming_events(self):
        self.assertEqual(self.in_game(" by=Ana"), ["Feast"])

    def test_bad_values_never_show_the_list(self):
        for name, value, message in (
            ("by", "a" * 256, "That is too long."),
            ("q", "a\x00", "Use ordinary characters."),
            ("tag", "a\x07b", "Use ordinary characters."),
        ):
            query = QueryDict(mutable=True)
            query[name] = value
            with self.subTest(name=name):
                self.assertEqual(self.web(query.urlencode()), message)
                self.assertEqual(self.api(query.urlencode()), message)
                self.assertEqual(self.game(f"/list {name}={value}"), message)

    def test_unknown_names(self):
        self.assertEqual(self.web("host=Ana"), ["Feast", "Duel at dawn", "100% luck"])
        self.assertEqual(len(self.api("host=Ana")), 5)
        for args in ("/list host=Ana", "/list Ana", "/list after=2026-11-01", " 12"):
            with self.subTest(args=args):
                shown = self.game(args)
                self.assertIn("No such filter. This list takes: q=<text>, by=<name>, ", shown)
                self.assertNotIn("Feast", shown)

    def test_blank_values(self):
        self.assertEqual(self.web("by=&tag=&after="), ["Feast", "Duel at dawn", "100% luck"])
        self.assertEqual(len(self.api("by=&tag=&after=")), 5)
        for args in ("/list by", "/list by=", "/list by=  ", "/past by="):
            with self.subTest(args=args):
                self.assertEqual(self.game(args), "Give it a value, such as by=<name>.")

    def test_filters_combine(self):
        self.assertEqual(self.web("by=ana&tag=fire&with=cy"), ["Feast"])
        self.assertEqual(self.web("by=ana&with=bo"), [])
        self.assertEqual(self.api("by=ana&with=bo"), ["Old ball"])
        self.assertEqual(self.api("by=ana&after=2000-01-01&with=cy"), ["Feast"])


class TestPeople(ListCase):
    def setUp(self):
        super().setUp()
        self.char1.key = "Ana"
        self.event("Before", host="Ana", creator=self.char1, days=1)
        self.char1.key = "Bea"
        self.event("After", host="Bea", creator=self.char1, days=2)
        self.event("Namesake", host="Ana", days=3)

    def assertFinds(self, name, value, *titles):
        with self.subTest(name=name, value=value):
            self.assertEqual(self.web(f"{name}={value}"), list(titles))
            self.assertEqual(self.api(f"{name}={value}"), list(titles))
            shown = self.game(f"/list {name}={value}")
            for title in ("Before", "After", "Namesake"):
                self.assertEqual(title in shown, title in titles)

    def test_a_search_never_joins_an_old_name_to_a_new_one(self):
        self.assertFinds("by", "Ana", "Before", "Namesake")
        self.assertFinds("by", "Bea", "After")

    def test_me_finds_every_name(self):
        self.assertFinds("by", "me", "Before", "After")
        self.assertFinds("by", "ME", "Before", "After")

    def test_a_name_outlives_its_character(self):
        self.char1.delete()
        self.account.characters.add(self.char2)
        self.assertEqual(self.web("by=Bea"), ["After"])
        self.assertEqual(self.api("by=Ana"), ["Before", "Namesake"])

    def test_with_follows_the_same_rules(self):
        before, after, other = CalendarEvent.objects.order_by("scheduled_time")
        self.attend(before, "Ana", character=self.char1)
        self.attend(after, "Bea", character=self.char1)
        self.attend(other, "Bea", RSVP.Status.INVITED, character=self.char1)
        self.attend(other, "Di")
        self.assertFinds("with", "Ana", "Before")
        self.assertFinds("with", "Bea", "After")
        self.assertFinds("with", "me", "Before", "After")

    def test_a_cancelled_event_stays_hidden_from_its_own_people(self):
        event = self.event("Called off", creator=self.char1, is_cancelled=True)
        self.attend(event, "Bea", character=self.char1)
        for query in ("by=me", "with=me", "with=Bea"):
            with self.subTest(query=query):
                self.assertNotIn("Called off", self.web(query))
                self.assertNotIn("Called off", self.api(query))
                self.assertNotIn("Called off", self.game(f"/list {query}"))

    def test_me_without_a_character(self):
        message = "You need a character to use me."
        self.assertEqual(self.web("by=me", AnonymousUser()), message)
        self.assertEqual(self.web("with=me", self.account2), message)
        self.assertEqual(self.api("by=me", self.account2), message)
        self.puppet()
        self.assertEqual(self.game("/list by=me", caller=self.account), message)


class TestDates(ListCase):
    def setUp(self):
        super().setUp()
        day = datetime.datetime(2020, 11, 1, tzinfo=datetime.UTC)
        self.event("Eve", when=day - datetime.timedelta(minutes=1))
        self.event("Midnight", when=day)
        self.event("Late", when=day.replace(hour=23, minute=30))
        self.event("Next day", when=day + datetime.timedelta(days=1))
        self.event("Coming", days=3)

    def assertFinds(self, query, *titles):
        with self.subTest(query=query):
            self.assertEqual(self.web(query), list(titles))
            self.assertEqual(self.api(query), list(titles))

    def test_a_date_covers_its_whole_day(self):
        with timezone.override("America/Los_Angeles"):
            self.assertFinds("before=2020-11-01", "Eve", "Midnight", "Late")
            self.assertFinds("after=2020-11-01", "Midnight", "Late", "Next day", "Coming")
            self.assertFinds("after=2020-11-01&before=2020-11-01", "Midnight", "Late")

    def test_a_full_time_is_exact(self):
        self.assertFinds("before=2020-11-01T00:00:00Z", "Eve", "Midnight")
        self.assertFinds("before=2020-11-01T00:00:00", "Eve", "Midnight")
        self.assertFinds("before=2020-10-31T16:00-08:00", "Eve", "Midnight")
        self.assertFinds("after=2020-11-02T00:00%2B00:00", "Next day", "Coming")

    def test_dates_replace_the_upcoming_list(self):
        self.assertEqual(self.web(), ["Coming"])
        self.assertEqual(
            self.web("after=2020-01-01"), ["Eve", "Midnight", "Late", "Next day", "Coming"]
        )
        self.assertEqual(self.web("after=2020-11-02&past=1"), ["Next day"])
        self.assertEqual(self.web("after=&before="), ["Coming"])

    def test_bad_dates_show_nothing(self):
        for value in ("junk", "2020-13-01", "10/25/2006", "%25s", "0001-01-01T00:00%2B14:00"):
            for query in (f"after={value}", f"before={value}&past=1", f"after={value}&by=Ana"):
                with self.subTest(query=query):
                    self.assertEqual(self.web(query), NEEDS_A_DATE)
                    self.assertEqual(self.api(query), NEEDS_A_DATE)


class TestRowsAndOrder(ListCase):
    def test_an_event_that_matches_twice_is_one_row(self):
        event = self.event("Twice", tags=("Fire", "FIRE"))
        self.attend(event, "Cy")
        self.attend(event, "CY")
        response = self.response("with=cy&tag=fire")
        self.assertEqual([row.title for row in response.context_data["events"]], ["Twice"])
        self.assertEqual(response.context_data["paginator"].count, 1)
        self.assertEqual(self.api("with=cy&tag=fire"), ["Twice"])
        self.assertIn("(1 event)", self.game("/list tag=fire"))
        self.assertIn("(1 event)", self.game("/list with=cy"))

    def test_a_tie_is_settled_the_same_way_on_every_page(self):
        for when, query, args in ((5, "", ""), (-5, "past=1&", "/past")):
            CalendarEvent.objects.all().delete()
            moment = self.now + datetime.timedelta(days=when)
            made = [self.event(f"Tie {number:02}", when=moment) for number in range(25)]
            expected = [event.title for event in (made if when > 0 else reversed(made))]
            with self.subTest(query=query):
                pages = [self.web(f"{query}by=Ana&page={page}") for page in (1, 2)]
                self.assertEqual(pages[0] + pages[1], expected)
                shown = self.game(f"{args or '/list'} by=Ana")
                shown += self.type("n") + self.type("n")
                found = [line for line in shown.splitlines() if "Tie " in line]
                self.assertEqual([line.split("  ")[-1].strip() for line in found], expected)

    def test_every_order_ends_in_the_key(self):
        self.event("One")
        for query, last in (("", "pk"), ("after=2020-01-01", "pk"), ("past=1", "-pk")):
            rows = self.response(query).context_data["paginator"].object_list
            self.assertEqual(rows.query.order_by[-1], last)
        self.assertEqual(CalendarEventViewSet().get_queryset().query.order_by[-1], "pk")
        self.assertEqual(CalendarEventViewSet.pagination_class.ordering[-1], "pk")
        self.puppet()
        for args, last in (("", "pk"), ("/past", "-pk")):
            with patch("evennia_calendar.commands.page_list") as shown:
                self.game(args)
            self.assertEqual(shown.call_args.args[1]().query.order_by[-1], last)
            # The list opens in the client that asked for it.
            self.assertIs(shown.call_args.kwargs["session"], self.session)

    def test_the_api_pages_a_tie_without_gaps(self):
        moment = self.now + datetime.timedelta(days=5)
        made = [self.event(f"Tie {number:02}", when=moment).title for number in range(25)]
        request = APIRequestFactory().get("/api/v1/events/?by=Ana")
        force_authenticate(request, self.account)
        first = CalendarEventViewSet.as_view({"get": "list"})(request).data
        second = self.api(first["next"].partition("?")[2])
        self.assertEqual([event["title"] for event in first["results"]] + second, made)


class TestPage(ListCase):
    def setUp(self):
        super().setUp()
        for number in range(21):
            self.event(f"Ball {number}", tags=("Fire & Ice", "War"), emphasis="social")
        self.event("Ghost ball", host="", tags=("War",))
        self.event("Own ball", host="Me")

    def test_chips_remove_one_filter_and_go_back_to_page_one(self):
        query = "tag=war&tag=fire+%26+ice&by=Ana&emphasis=social&page=2"
        page = Page(self.html(query))
        chips = {
            label.removeprefix("Remove filter "): parse_qs(link.removeprefix("?"))
            for label, link in page.links.items()
            if label.startswith("Remove filter ")
        }
        tags, by, emphasis = ["war", "fire & ice"], ["Ana"], ["social"]
        self.assertEqual(
            chips,
            {
                "Host: Ana": {"tag": tags, "emphasis": emphasis},
                "Tag: fire & ice": {"by": by, "emphasis": emphasis},
                "Emphasis: Social": {"tag": tags, "by": by},
            },
        )
        self.assertEqual(page.links["Clear all filters"], "?")

    def test_the_old_filters_have_chips_and_still_combine(self):
        event = self.event("Staff ball", is_staff_event=True, days=-2, emphasis="combat")
        event.cluster = EventCluster.objects.create(title="Night")
        event.save()
        query = "staff=1&clustered=1&past=1&emphasis=combat"
        self.assertEqual(self.web(f"{query}&by=ana"), ["Staff ball"])
        self.assertEqual(self.web(f"{query}&by=bo"), [])
        html = self.html(query)
        for text in ("Staff events", "Clusters only", "Past events", "Emphasis: Combat"):
            self.assertIn(f'aria-label="Remove filter {text}"', html)

    def test_page_links_keep_the_filters(self):
        html = self.html("by=ana&tag=war")
        self.assertIn('href="?by=ana&amp;tag=war&page=2"', html)
        self.assertIn("21 events", html)

    def test_names_and_tags_add_their_filter(self):
        page = Page(self.html("q=ball&page=2"))
        self.assertEqual(page.links["Ana"], "?q=ball&by=Ana")
        self.assertEqual(page.links["Fire & Ice"], "?q=ball&tag=Fire+%26+Ice")

    def test_hosts_that_are_not_linked(self):
        html = self.html("q=ghost")
        self.assertIn("Unattributed", html)
        html = self.html("q=own")
        self.assertNotIn("Me", Page(html).links)
        self.assertRegex(html, r"Host</span>\s+Me\s+</td>")

    def test_submitting_the_form_keeps_every_filter(self):
        for query in (
            "q=ball&by=ana&with=cy&tag=Fire+%26+Ice&after=2020-01-01&before=2030-01-01",
            "after=2020-01-01T10:00&before=junk&tag=Nowhere&emphasis=social",
            "past=1&staff=1&clustered=1",
        ):
            with self.subTest(query=query):
                sent = {
                    name: [value] for name, value in Page(self.html(query)).form.items() if value
                }
                self.assertEqual(sent, parse_qs(query))
        # The box shows the tag as it is written.
        self.assertEqual(Page(self.html("tag=WAR")).form["tag"], "War")

    def test_empty_states(self):
        self.assertIn("No events found matching those filters.", self.html("by=nobody"))
        self.assertIn("No events found matching those filters.", self.html("past=1"))
        html = self.html("after=junk&by=ana")
        self.assertIn("From: Give a date, such as 2026-11-01.", html)
        # Straight or escaped, the page says why it is empty.
        self.assertIn("No events shown until that's fixed.", html)
        self.assertIn('aria-label="Remove filter From: junk"', html)
        self.assertNotIn("Ball ", html)
        CalendarEvent.objects.all().delete()
        html = self.html()
        self.assertIn("No upcoming events. Schedule one with New Event", html)
        self.assertNotIn("Clear all filters", html)
        # Logged out there is no New Event button to point at.
        html = self.html(user=AnonymousUser())
        self.assertIn("No upcoming events.", html)
        for absent in ("New Event", "+calendar/create"):
            self.assertNotIn(absent, html)

    def test_the_page_is_private(self):
        self.assertEqual(self.response()["Cache-Control"], "private, no-store")

    def test_values_are_escaped(self):
        self.event("<b>Bold</b>", host="<i>Ana</i>", tags=("<u>",))
        html = self.html("by=%3Ci%3EAna%3C/i%3E")
        self.assertIn("&lt;b&gt;Bold", html)
        for markup in ("<b>Bold", "<i>Ana", "<u>"):
            self.assertNotIn(markup, html)

    def test_only_the_calendars_own_backend_is_needed(self):
        from django_filters.rest_framework import DjangoFilterBackend

        self.assertEqual(CalendarEventViewSet.filter_backends, [DjangoFilterBackend])
        # Set on the class itself: Evennia's default is the same, a game's may not be.
        self.assertIn("filter_backends", vars(CalendarEventViewSet))


class TestCommand(ListCase):
    def test_a_bare_command_pages_every_upcoming_event(self):
        for number in range(35):
            self.event(f"Ball {number:02}.", days=1 + number)
        self.event("Long ago", days=-1)
        first = self.game()
        self.assertIn("== Upcoming Events == (35 events)", first)
        self.assertIn("Ball 09.", first)
        self.assertNotIn("Ball 10.", first)
        self.assertNotIn("on the web", first)
        self.assertIn("Ball 10.", self.type("n"))
        last = self.type("e")
        self.assertIn("Ball 34.", last)
        self.assertTrue(
            last.endswith("See this list on the web: https://example.com/calendar/list/"), last
        )
        self.assertIsNone(self.char1.ndb._more)
        self.assertEqual(self.game("/list").splitlines()[0], first.splitlines()[0])

    def test_a_second_list_replaces_the_first(self):
        for number in range(15):
            self.event(f"Ball {number:02}.", days=1 + number)
            self.event(f"Duel {number:02}.", days=1 + number, host="Bo")
        self.game("/list by=Ana")
        self.game("/list by=Bo")
        shown = self.type("n")
        self.assertIn("Duel 12.", shown)
        self.assertNotIn("Ball", shown)

    def test_past_events_come_latest_first(self):
        self.event("Older", days=-9)
        self.event("Newer", days=-2)
        shown = self.game("/past")
        self.assertIn("== Past Events (most recent first) == (2 events)", shown)
        self.assertLess(shown.index("Newer"), shown.index("Older"))
        self.assertTrue(shown.endswith("https://example.com/calendar/list/?past=1"), shown)

    def test_a_filtered_list_names_the_filter_and_its_page(self):
        self.event("Ball", tags=("Fire & Ice",), days=-1)
        shown = self.game("/past tag=fire & ice")
        self.assertIn("== Past Events (most recent first), tag=fire & ice == (1 event)", shown)
        address = shown.partition("on the web: ")[2]
        self.assertEqual(address, "https://example.com/calendar/list/?tag=fire+%26+ice&past=1")
        self.assertEqual(self.web(address.partition("?")[2]), ["Ball"])

    def test_a_long_value_is_cut_in_the_heading(self):
        self.assertEqual(
            self.game(f"/list by={'a' * 200}"), f"No upcoming events match by={'a' * 54}...."
        )

    def test_empty_lists(self):
        self.assertIn("No upcoming events. Use +calendar/create", self.game())
        self.assertEqual(self.game("/past"), "No past events found.")

    @override_settings(ROOT_URLCONF=NoWeb)
    def test_a_game_without_the_web_page_has_no_link(self):
        self.event("Ball")
        self.assertNotIn("web", self.game())

    def test_hosts_and_tags_run_their_filter(self):
        self.event("Ball", host="O'Neil", tags=("Fire",))
        self.event("Old ball", host="O'Neil", tags=("Fire",), days=-1)
        for args, command in (("", "+calendar/list"), ("/past", "+calendar/past")):
            shown = self.raw(args)
            self.assertIn(f"|lc{command} by=O'Neil|ltO'Neil|le", shown)
            self.assertIn(f"|lc{command} tag=Fire|ltFire|le", shown)
        event = CalendarEvent.objects.get(title="Ball")
        self.assertIn(f"|lc+calendar/view {event.pk}|lt#{event.pk}|le", self.raw())

    def test_hosts_that_are_not_linked(self):
        self.event("Ball", host="Me")
        self.event("Ghost ball", host="")
        shown = self.raw()
        self.assertIn("Host: Me.", shown)
        self.assertIn("Host: Unattributed.", shown)
        self.assertNotIn(" by=", shown)

    def test_names_and_titles_are_plain_text(self):
        for text in (
            "|lcwho|ltclick|le",
            "||lcwho||ltclick||le",
            "|lc",
            "|rred",
            "{{x",
            'a"b',
            "a;b",
        ):
            CalendarEvent.objects.all().delete()
            EventTag.objects.all().delete()
            event = self.event(text, host=text, tags=(text,))
            event.cluster = EventCluster.objects.create(title=text)
            event.save()
            for simple in (False, True):
                with (
                    self.subTest(text=text, simple=simple),
                    patch("evennia_links.game_paging.uses_screenreader", return_value=simple),
                ):
                    page = Page(parse_html(self.raw(f"/list q={text}")))
                    clicks = [click for click in page.onclicks if click]
                    allowed = ("+calendar/view ", "+calendar/list by=", "+calendar/list tag=")
                    self.assertTrue(clicks)
                    for click in clicks:
                        self.assertTrue(
                            click.startswith(
                                tuple(f'Evennia.msg("text",["{start}' for start in allowed)
                            ),
                            click,
                        )

    def test_a_screen_reader_gets_no_drawing(self):
        event = self.event(
            "Ball", tags=("Fire", "War"), emphasis="combat", is_staff_event=True, host="Ana"
        )
        event.cluster = EventCluster.objects.create(title="Night")
        event.save()
        visual = self.game()
        self.assertIn("-----", visual)
        self.assertIn("Combat, staff lottery, cluster: Night", visual)
        with patch("evennia_links.game_paging.uses_screenreader", return_value=True):
            shown = self.game("/list by=Ana")
        when = f"{event.scheduled_time:%Y-%m-%d %H:%M} UTC"
        self.assertEqual(
            shown.splitlines(),
            [
                "Upcoming Events, by=Ana: 1 event",
                f"#{event.pk}: Ball, {when}, Combat, staff lottery, cluster: Night",
                "Host: Ana. Tags: Fire, War.",
                "Use +calendar/view <id> for details and RSVP status.",
                "See this list on the web: https://example.com/calendar/list/?by=Ana",
            ],
        )

    def test_help_lists_the_filters(self):
        shown = CmdCalendar().get_help(self.char1, None)
        self.assertIn("+calendar/list <filter>=<value>", shown)
        self.assertIn("Filters: q=<text>, by=<name>, with=<name>, tag=<name>", shown)

    def test_switches(self):
        self.event("Ball", host="Ana")
        for args in ("/li by=Ana", "/sea ball", "/past", "/li"):
            self.assertNotIn("switch", self.game(args))
        self.assertIn("Unknown or ambiguous switch", self.game_refusal("/s ball"))

    def game_refusal(self, args):
        self.puppet()
        command = CmdCalendar()
        command.caller, command.session = self.char1, self.session
        command.cmdstring, command.args = "+calendar", args
        with patch.object(self.char1, "msg") as msg:
            self.assertTrue(command.at_pre_cmd())
        return self.sent(msg)


@skipIf(apps.is_installed("evennia_plots"), "evennia_plots is installed")
class TestWithoutPlots(ListCase):
    def test_the_plot_filter_is_not_offered(self):
        self.event("Ball")
        self.assertEqual(self.web("plot=12"), ["Ball"])
        self.assertEqual(self.api("plot=abc"), ["Ball"])
        self.assertNotIn("Plot", self.html())
        shown = self.game("/list plot=12")
        self.assertIn("No such filter.", shown)
        self.assertNotIn("plot", shown)
        self.assertNotIn("plot=", CmdCalendar().get_help(self.char1, None))
        self.assertNotIn("plot", EVENT_FILTERS.offered("web"))


@skipUnless(apps.is_installed("evennia_plots"), "requires evennia_plots")
class TestWithPlots(ListCase):
    def test_the_plot_filter_is_offered(self):
        self.assertIn('name="plot"', self.html())
        self.assertIn("plot=<number>", self.game("/list nope=1"))
        self.assertIn("plot=<number>", CmdCalendar().get_help(self.char1, None))
