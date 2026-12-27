# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Declared list filters, read by a web list, an API and a game command.

The list here holds rooms: `by` is a room's name, `with` someone in it.
"""

import datetime
import importlib.util
import sys
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.db.models import Q
from django.http import QueryDict
from django.template import engines
from django.test import RequestFactory, override_settings
from django.urls import include, path
from django.utils import timezone
from django.views.generic import ListView
from evennia.objects.models import ObjectDB
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaTest
from rest_framework.exceptions import ValidationError as BadRequest

from evennia_links.api_filters import ListFilterSet
from evennia_links.game_filters import filter_help, query_url, read_query, text_query
from evennia_links.list_filters import (
    API,
    GAME,
    WEB,
    DateBound,
    Filter,
    FilterContext,
    FilterError,
    Flag,
    ListFilters,
    Person,
    Tag,
    Text,
    collect_list_filters,
)
from evennia_links.web_filters import FilteredListMixin
from evennia_links.web_paging import PagedListMixin

ROOMS = ListFilters(
    ObjectDB,
    Text("q", "Search", fields=("db_key",), web_fields=("db_lock_storage",)),
    Person("by", "Name", stored="db_key", character="db_home"),
    Person(
        "with",
        "Inside",
        stored="locations_set__db_key",
        character="locations_set__pk",
        where={"locations_set__db_lock_storage": "seen"},
    ),
    Tag("tag", "Tag", fields=("db_tags__db_key", "db_tags__db_data")),
    DateBound("after", "From", field="db_date_created"),
    DateBound("before", "Until", field="db_date_created", end=True),
    Flag("open", "Open", where=Q(db_lock_storage="open")),
    Flag(
        "here",
        "Here",
        where=lambda context: Q(pk=context.character.db_location_id),
        surfaces=(GAME,),
    ),
)

FORM = """{% for field in filter_fields %}<input type="{{ field.input_type }}"
 name="{{ field.name }}" value="{{ field.value }}"{% if field.checked %} checked{% endif %}>
{% endfor %}{% include "evennia_links/_filter_chips.html" %}"""

urlpatterns = [
    path(
        "rooms/",
        include(([path("", lambda request: None, name="list")], "rooms"), namespace="rooms"),
    )
]


class RoomList(FilteredListMixin, PagedListMixin, ListView):
    list_filters = ROOMS
    paginate_by = 2
    page_noun = "rooms"
    template_name = "evennia_links/_filter_chips.html"

    def get_queryset(self):
        return self.filter_list(ObjectDB.objects.filter(db_key__startswith="Hall").order_by("pk"))

    def other_filters(self):
        return [("old", "Old")] if self.request.GET.get("old") else []


class RoomFilter(ListFilterSet):
    list_filters = ROOMS


class PartnerFilter(Filter):
    def condition(self, raw, context):
        if raw == "crash":
            raise RuntimeError("partner")
        if raw == "bad":
            raise FilterError("Give a good value.")
        return Q(db_key=raw)

    def shown(self, raw):
        if raw == "Hall C":
            raise RuntimeError("partner")
        return raw.upper()


class Form(HTMLParser):
    """What a browser submits, and the links on the page."""

    def __init__(self, source):
        super().__init__()
        self.values, self.links = {}, []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and (attrs["type"] != "checkbox" or "checked" in attrs):
            self.values[attrs["name"]] = attrs["value"]
        if tag == "a":
            self.links.append(attrs)


class FilterCase(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.rooms = {}
        for name, locks in (("Hall A", "open"), ("Hall B", "x"), ("Hall É.*", "open")):
            room = create_object("evennia.objects.objects.DefaultRoom", key=name)
            ObjectDB.objects.filter(pk=room.pk).update(db_lock_storage=locks)
            self.rooms[name] = room
        self.halls = ObjectDB.objects.filter(db_key__startswith="Hall").order_by("pk")

    def view(self, query="", user=None):
        view = RoomList()
        request = RequestFactory().get(f"/rooms/?{query}")
        request.user = user or AnonymousUser()
        view.setup(request)
        view.object_list = view.get_queryset()
        return view

    def html(self, query="", user=None):
        view = self.view(query, user)
        return engines["django"].from_string(FORM).render(view.get_context_data(), view.request)

    def web(self, query, user=None):
        view = self.view(query, user)
        if view.reading.errors:
            self.assertEqual(list(view.object_list), [])
            return next(iter(view.reading.errors.values()))
        return [room.db_key for room in view.object_list]

    def api(self, query, user=None):
        request = RequestFactory().get(f"/rooms/?{query}")
        request.user = user or AnonymousUser()
        filters = RoomFilter(QueryDict(query), self.halls, request=request)
        if not filters.is_valid():
            return next(iter(filters.errors.values()))[0]
        return [room.db_key for room in filters.qs]

    def game(self, args, caller=None):
        try:
            query = read_query(ROOMS, caller or self.char1, args)
        except FilterError as error:
            return error.message
        return [room.db_key for room in self.halls.filter(query.condition())]


class TestKinds(FilterCase):
    def assertFinds(self, name, value, *names, surfaces=(WEB, API, GAME)):
        query = QueryDict(mutable=True)
        query[name] = value
        with self.subTest(name=name, value=value):
            if WEB in surfaces:
                self.assertEqual(self.web(query.urlencode()), list(names))
            if API in surfaces:
                self.assertEqual(self.api(query.urlencode()), list(names))
            if GAME in surfaces:
                self.assertEqual(self.game(f"{name}={value}"), list(names))

    def assertRefused(self, name, value, message, surfaces=(WEB, API, GAME)):
        query = QueryDict(mutable=True)
        query[name] = value
        with self.subTest(name=name, value=value):
            for surface in surfaces:
                shown = {
                    WEB: lambda: self.web(query.urlencode()),
                    API: lambda: self.api(query.urlencode()),
                    GAME: lambda: self.game(f"{name}={value}"),
                }[surface]()
                self.assertEqual(shown, message)

    def test_text(self):
        self.assertFinds("q", "hall b", "Hall B")
        self.assertFinds("q", "é", "Hall É.*")
        self.assertFinds("q", ".*", "Hall É.*")
        self.assertFinds("q", "100%")
        self.assertFinds("q", "nothing")

    def test_a_web_field_is_not_searched_in_the_game(self):
        self.assertFinds("q", "open", "Hall A", "Hall É.*", surfaces=(WEB, API))
        self.assertFinds("q", "open", surfaces=(GAME,))

    def test_a_name_is_whole_and_ignores_case(self):
        self.assertFinds("by", "HALL A", "Hall A")
        self.assertFinds("by", "hall é.*", "Hall É.*")
        self.assertFinds("by", "Hall")
        self.assertFinds("by", " Hall A ", "Hall A")

    def test_me_is_the_viewers_character(self):
        ObjectDB.objects.filter(pk=self.rooms["Hall B"].pk).update(db_home=self.char1)
        self.account.characters.add(self.char1)
        for me in ("me", "ME"):
            self.assertEqual(self.web(f"by={me}", self.account), ["Hall B"])
            self.assertEqual(self.api(f"by={me}", self.account), ["Hall B"])
            self.assertEqual(self.game(f"by={me}"), ["Hall B"])

    def test_me_without_a_character(self):
        message = "You need a character to use me."
        self.assertRefused("by", "me", message, surfaces=(WEB, API))
        self.assertEqual(self.game("by=me", caller=self.account), message)

    def test_one_related_row_matches_everything(self):
        hall = self.rooms["Hall A"]
        for key, locks in (("Cy", "seen"), ("CY", "seen"), ("Di", "x")):
            thing = create_object("evennia.objects.objects.DefaultObject", key=key, location=hall)
            ObjectDB.objects.filter(pk=thing.pk).update(db_lock_storage=locks)
        self.assertFinds("with", "cy", "Hall A")
        self.assertFinds("with", "di")

    def test_a_tag_is_whole_and_may_have_aliases(self):
        self.rooms["Hall A"].tags.add("war", data="battle")
        self.rooms["Hall A"].tags.add("fire", category="x", data="war")
        self.rooms["Hall B"].tags.add("warfare")
        self.assertFinds("tag", "WAR", "Hall A")
        self.assertFinds("tag", "Battle", "Hall A")

    def test_dates_are_whole_days_in_utc(self):
        times = {
            "Hall A": datetime.datetime(2026, 11, 1, 0, 0, tzinfo=datetime.UTC),
            "Hall B": datetime.datetime(2026, 11, 1, 23, 59, 59, 999999, datetime.UTC),
            "Hall É.*": datetime.datetime(2026, 11, 2, 0, 0, tzinfo=datetime.UTC),
        }
        for name, moment in times.items():
            ObjectDB.objects.filter(pk=self.rooms[name].pk).update(db_date_created=moment)
        both = (WEB, API)
        with timezone.override("America/Los_Angeles"):
            for name, value, found in (
                ("after", "2026-11-01", ("Hall A", "Hall B", "Hall É.*")),
                ("after", "2026-11-02", ("Hall É.*",)),
                ("before", "2026-11-01", ("Hall A", "Hall B")),
                ("before", "2026-10-31", ()),
                ("before", "2026-11-01T00:00", ("Hall A",)),
                ("before", "2026-11-01 00:00:00", ("Hall A",)),
                ("before", "2026-10-31T16:00-08:00", ("Hall A",)),
                ("after", "2026-11-02T00:00Z", ("Hall É.*",)),
                ("before", "9999-12-31", ("Hall A", "Hall B", "Hall É.*")),
            ):
                self.assertFinds(name, value, *found, surfaces=both)

    def test_bad_dates(self):
        for value in (
            *("junk", "10/25/2006", "2026-13-01", "2026-11-01T25:00", "%s", "tomorrow"),
            *("0001-01-01T00:00+14:00", "9999-12-31T23:00-14:00"),
        ):
            message = "Give a date, such as 2026-11-01."
            self.assertRefused("after", value, message, surfaces=(WEB, API))

    def test_flags(self):
        for value in ("1", "true", "YES", "on"):
            self.assertFinds("open", value, "Hall A", "Hall É.*")
        for value in ("0", "false", "off", "NO"):
            self.assertFinds("open", value, "Hall A", "Hall B", "Hall É.*", surfaces=(API,))
            self.assertEqual(self.view(f"open={value}").reading.active, ())
        self.assertRefused("open", "maybe", "Use 1 to turn this on.")
        self.assertEqual(self.game("open"), ["Hall A", "Hall É.*"])
        for args in ("open=", "open=no"):
            self.assertEqual(self.game(args), "Type it on its own, such as open.")

    def test_a_flag_can_ask_who_is_looking(self):
        self.char1.db_location = self.rooms["Hall B"]
        self.char1.save()
        self.assertEqual(self.game("here"), ["Hall B"])

    def test_values_no_filter_takes(self):
        for name in ("q", "by", "tag"):
            self.assertRefused(name, "a\x00b", "Use ordinary characters.")
            self.assertRefused(name, "a" * 256, "That is too long.")
            self.assertFinds(name, "a" * 255)

    def test_two_filters_over_one_relation_do_not_multiply_rows(self):
        for key in ("Cy", "CY"):
            thing = create_object(
                "evennia.objects.objects.DefaultObject", key=key, location=self.rooms["Hall A"]
            )
            ObjectDB.objects.filter(pk=thing.pk).update(db_lock_storage="seen")
        for tag in ("fire", "FIRE"):
            self.rooms["Hall A"].tags.add(tag, category=tag)
        view = self.view("with=cy&tag=fire")
        self.assertEqual(view.object_list.count(), 1)
        self.assertEqual(self.api("with=cy&tag=fire"), ["Hall A"])


class TestDeclaration(FilterCase):
    def test_each_surface_is_offered_its_own(self):
        web = ["q", "by", "with", "tag", "after", "before", "open"]
        self.assertEqual(list(ROOMS.offered(WEB)), web)
        self.assertEqual(list(ROOMS.offered(API)), web)
        self.assertEqual(list(ROOMS.offered(GAME)), ["q", "by", "with", "tag", "open", "here"])

    def test_the_viewer_is_only_asked_for_when_needed(self):
        ask = mock.Mock(return_value=self.char1)
        context = FilterContext(ObjectDB, WEB, character=ask, staff=ask, account=ask)
        ROOMS.read(QueryDict("by=Ana&tag=x&open=1"), context)
        ask.assert_not_called()
        ROOMS.read(QueryDict("by=me"), context)
        ROOMS.read(QueryDict("by=me"), context)
        ask.assert_called_once_with()

    def test_the_game_works_without_the_web_packages(self):
        folder = Path(__file__).parent
        blocked = dict.fromkeys(("django_filters", "rest_framework"))

        def load(name):
            spec = importlib.util.spec_from_file_location(
                f"evennia_links.fresh_{name}", folder / f"{name}.py"
            )
            module = importlib.util.module_from_spec(spec)
            with mock.patch.dict(sys.modules, {**blocked, spec.name: module}):
                spec.loader.exec_module(module)

        for name in ("game_text", "list_filters", "web_filters", "game_filters"):
            with self.subTest(name=name):
                load(name)
        with self.assertRaises(ImportError):
            load("api_filters")


class TestWeb(FilterCase):
    def test_unknown_and_blank_parameters_are_ignored(self):
        for query in ("", "nope=1", "tag=", "by=&q=+&after=&open=", "here=1"):
            with self.subTest(query=query):
                self.assertEqual(self.web(query), ["Hall A", "Hall B", "Hall É.*"])
                self.assertEqual(self.api(query), ["Hall A", "Hall B", "Hall É.*"])

    def test_filters_combine(self):
        self.assertEqual(self.web("q=hall&open=1&by=hall+a"), ["Hall A"])
        self.assertEqual(self.api("q=hall&open=1&by=hall+a"), ["Hall A"])

    def test_the_last_of_a_repeated_parameter_counts(self):
        self.assertEqual(self.web("by=Hall+A&by=Hall+B"), ["Hall B"])
        self.assertEqual(self.api("by=Hall+A&by=Hall+B"), ["Hall B"])

    def test_one_bad_value_shows_nothing(self):
        view = self.view("by=Hall+A&after=junk")
        self.assertEqual(list(view.object_list), [])
        self.assertEqual(list(view.reading.errors), ["after"])
        self.assertEqual(
            [item.text for item in view.reading.active], ["Name: Hall A", "From: junk"]
        )

    def test_removing_a_chip_keeps_the_rest(self):
        html = self.html("by=x&by=a+%26+b&open=1&old=1&page=2&other=3")
        links = {link.get("aria-label"): link["href"] for link in Form(html).links}
        self.assertEqual(
            links,
            {
                "Remove filter Name: a & b": "?open=1&old=1&other=3",
                "Remove filter Open": "?by=x&by=a+%26+b&old=1&other=3",
                "Remove filter Old": "?by=x&by=a+%26+b&open=1&other=3",
                None: "?",
            },
        )

    def test_values_are_escaped(self):
        html = self.html("by=%3Cscript%3E&after=%22%3E%3Cscript%3E")
        self.assertNotIn("<script>", html)
        self.assertIn("Name: &lt;script&gt;", html)

    def test_no_filters_show_no_chips(self):
        html = self.html()
        self.assertNotIn("Clear all filters", html)
        self.assertNotIn("alert", html)

    def test_a_bad_value_says_why(self):
        html = self.html("after=junk")
        self.assertIn('role="alert">From: Give a date, such as 2026-11-01.</div>', html)

    def test_submitting_the_form_keeps_every_filter(self):
        for query in (
            {"q": "a", "by": "É", "tag": "t", "after": "2026-11-01", "open": "1"},
            {"after": "2026-11-01T10:00Z", "before": "junk", "open": "maybe"},
            {"before": "2026-11-31"},
        ):
            with self.subTest(query=query):
                params = QueryDict(mutable=True)
                params.update(query)
                sent = {
                    name: value
                    for name, value in Form(self.html(params.urlencode())).values.items()
                    if value
                }
                self.assertEqual(sent, {**query, **({"open": "1"} if "open" in query else {})})

    def test_the_box_shows_the_value(self):
        fields = {
            field["name"]: field["input_type"]
            for field in self.view("after=2026-11-01T10:00&open=1").get_context_data()[
                "filter_fields"
            ]
        }
        self.assertEqual(fields["after"], "text")
        self.assertEqual(fields["before"], "date")
        self.assertEqual(fields["open"], "checkbox")
        self.assertEqual(fields["by"], "text")

    def test_the_page_is_private(self):
        request = RequestFactory().get("/rooms/")
        request.user = AnonymousUser()
        response = RoomList.as_view()(request)
        self.assertEqual(response["Cache-Control"], "private, no-store")


class TestApi(FilterCase):
    def test_a_bad_value_is_a_400(self):
        from django_filters.rest_framework import DjangoFilterBackend

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        view = mock.Mock(filterset_class=RoomFilter)
        for query in ("after=%25s", "by=me", "q=%00"):
            request.query_params = QueryDict(query)
            with self.subTest(query=query), self.assertRaises(BadRequest) as refused:
                DjangoFilterBackend().filter_queryset(request, self.halls, view)
            self.assertEqual(refused.exception.status_code, 400)

    def test_without_a_request(self):
        self.assertEqual(RoomFilter(QueryDict("by=Hall A"), self.halls).qs.count(), 1)
        self.assertFalse(RoomFilter(QueryDict("by=me"), self.halls).is_valid())


class TestGame(FilterCase):
    def test_nothing_typed_filters_nothing(self):
        for args in ("", "  ", None):
            query = read_query(ROOMS, self.char1, args)
            self.assertEqual((query.condition(), query.params, query.text), (Q(), {}, ""))

    def test_an_unknown_name_lists_the_filters(self):
        offered = "q=<text>, by=<name>, with=<name>, tag=<name>, open, here"
        self.assertEqual(filter_help(ROOMS), offered)
        for args in ("Ana", "nope=Ana", "after=2026-11-01", "=Ana"):
            with self.subTest(args=args):
                self.assertEqual(self.game(args), f"No such filter. This list takes: {offered}")

    def test_a_filter_needs_a_value(self):
        for args in ("by", "by=", "by=   "):
            with self.subTest(args=args):
                self.assertEqual(self.game(args), "Give it a value, such as by=<name>.")

    def test_a_query_names_itself(self):
        query = read_query(ROOMS, self.char1, " By = Hall A ")
        self.assertEqual((query.params, query.text), ({"by": "Hall A"}, "by=Hall A"))
        query = read_query(ROOMS, self.char1, "open")
        self.assertEqual((query.params, query.text), ({"open": "1"}, "open"))

    def test_the_condition_is_worked_out_again_each_time(self):
        for query in (
            read_query(ROOMS, self.char1, "q=hall"),
            text_query(ROOMS, self.char1, "hall"),
        ):
            with mock.patch.object(Text, "condition", side_effect=[Q(pk=1), Q(pk=2)]):
                self.assertEqual([query.condition(), query.condition()], [Q(pk=1), Q(pk=2)])

    def test_only_the_first_equals_sign_counts(self):
        self.assertEqual(read_query(ROOMS, self.char1, "q=a=b").params, {"q": "a=b"})
        query = text_query(ROOMS, self.char1, " a=b ")
        self.assertEqual((query.params, query.text), ({"q": "a=b"}, '"a=b"'))

    def test_a_search(self):
        found = self.halls.filter(text_query(ROOMS, self.char1, "HALL b").condition())
        self.assertEqual([room.db_key for room in found], ["Hall B"])
        self.assertEqual(text_query(ROOMS, self.char1, "  ").text, "")

    @override_settings(ROOT_URLCONF=__name__, SITE_URL="https://example.com/")
    def test_the_web_address(self):
        self.assertEqual(query_url("rooms:list", {}), "https://example.com/rooms/")
        self.assertEqual(
            query_url("rooms:list", {"by": "a & www.b", "past": "1"}),
            "https://example.com/rooms/?by=a+%26+www%2Eb&past=1",
        )
        with override_settings(SITE_URL=""):
            self.assertEqual(query_url("rooms:list", {"q": "a"}), "/rooms/?q=a")

    @override_settings(ROOT_URLCONF=__name__)
    def test_no_web_page_no_address(self):
        self.assertEqual(query_url("nowhere:list", {"q": "a"}), "")


class TestPartner(FilterCase):
    def setUp(self):
        super().setUp()
        self.provided = {
            "plan": PartnerFilter("plan", "Plan"),
            "by": PartnerFilter("by", "Theirs"),
        }

    def connect(self, receiver=None):
        receiver = receiver or (lambda sender, **kwargs: self.provided)
        collect_list_filters.connect(receiver, sender=ObjectDB, weak=False)
        self.addCleanup(collect_list_filters.disconnect, receiver, sender=ObjectDB)

    def test_it_is_offered_only_while_connected(self):
        self.assertNotIn("plan", ROOMS.offered(WEB))
        self.assertEqual(self.web("plan=Hall+B"), ["Hall A", "Hall B", "Hall É.*"])
        self.assertIn("No such filter.", self.game("plan=Hall B"))
        self.connect()
        self.assertEqual(list(ROOMS.offered(WEB))[-1], "plan")
        self.assertEqual(self.web("plan=Hall+B"), ["Hall B"])
        self.assertEqual(self.api("plan=Hall+B"), ["Hall B"])
        self.assertEqual(self.game("plan=Hall B"), ["Hall B"])
        self.assertIn("plan=<name>", filter_help(ROOMS))
        self.assertIn("Plan: HALL B", self.html("plan=Hall+B"))

    def test_the_lists_own_filter_wins(self):
        self.connect()
        self.assertEqual(ROOMS.offered(WEB)["by"].label, "Name")

    def test_a_refusal(self):
        self.connect()
        for shown in (self.web("plan=bad"), self.api("plan=bad"), self.game("plan=bad")):
            self.assertEqual(shown, "Give a good value.")

    def test_a_failure_is_a_refusal(self):
        self.connect()
        for surface, query in ((self.web, "plan=crash"), (self.api, "plan=crash")):
            with self.assertLogs("evennia", "ERROR"):
                self.assertEqual(surface(query), "This filter isn't working right now.")
        with self.assertLogs("evennia", "ERROR"):
            self.assertEqual(self.game("plan=crash"), "This filter isn't working right now.")
        with self.assertLogs("evennia", "ERROR"):
            self.assertEqual(self.web("plan=Hall+C"), [])

    def test_a_receiver_that_raises_offers_nothing(self):
        def broken(sender, **kwargs):
            raise RuntimeError("partner")

        self.connect(broken)
        with self.assertLogs("evennia", "ERROR"):
            self.assertNotIn("plan", ROOMS.offered(WEB))

    def test_the_lists_own_failure_is_not_hidden(self):
        filters = ListFilters(ObjectDB, PartnerFilter("plan", "Plan"))
        context = FilterContext(ObjectDB, WEB)
        with self.assertRaises(RuntimeError):
            filters.read(QueryDict("plan=crash"), context)
