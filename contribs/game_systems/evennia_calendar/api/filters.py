# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""django-filter FilterSet for the evennia_calendar REST API. Requires [web] extra."""

import django_filters

from evennia_calendar.list_filters import EVENT_FILTERS
from evennia_calendar.models import CalendarEvent
from evennia_links.api_filters import ListFilterSet


class CalendarEventFilter(ListFilterSet):
    list_filters = EVENT_FILTERS

    emphasis = django_filters.CharFilter(field_name="emphasis", lookup_expr="exact")
    is_staff_event = django_filters.BooleanFilter(field_name="is_staff_event")

    class Meta:
        model = CalendarEvent
        fields = ["emphasis", "is_staff_event"]  # noqa: RUF012
