# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The event list's filters, shared by the web page, the API and `+calendar`."""

from evennia_calendar.models import RSVP, CalendarEvent
from evennia_links.list_filters import DateBound, ListFilters, Person, Tag, Text

EVENT_FILTERS = ListFilters(
    CalendarEvent,
    Text("q", "Search", fields=("title", "description")),
    Person("by", "Host", stored="creator_name", character="creator"),
    Person(
        "with",
        "Attending",
        stored="rsvps__character_name",
        character="rsvps__character",
        where={"rsvps__status": RSVP.Status.CONFIRMED},
    ),
    Tag("tag", "Tag"),
    DateBound("after", "From", field="scheduled_time"),
    DateBound("before", "Until", field="scheduled_time", end=True),
)
