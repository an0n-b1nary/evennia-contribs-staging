# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
DRF viewsets for evennia_calendar. Requires [web] extra.

Endpoints::

    /api/v1/events/            CalendarEventViewSet (list + detail)

All endpoints require authentication (SessionAuthentication + IsAuthenticated).
Privacy filtering: cancelled events are excluded.
"""

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.viewsets import ReadOnlyModelViewSet

from evennia_calendar.api.filters import CalendarEventFilter
from evennia_calendar.api.pagination import CalendarCursorPagination
from evennia_calendar.api.serializers import CalendarEventSerializer
from evennia_calendar.models import CalendarEvent


class CalendarEventViewSet(ReadOnlyModelViewSet):
    """
    Non-cancelled calendar events.

    Filtering (all given filters must match):
        q=<text>           title or description
        by=<name>|me       host
        with=<name>|me     someone with a confirmed RSVP
        tag=<name>
        after=YYYY-MM-DD   from the start of that day (UTC)
        before=YYYY-MM-DD  to the end of that day (UTC)
        plot=<number>      with evennia-plots installed
        emphasis=combat|skill|social|freeform
        is_staff_event=true|false

    `after` and `before` also take a full ISO date and time, such as
    2026-11-01T20:00Z. A value that can't be used is a 400.
    """

    serializer_class = CalendarEventSerializer
    filter_backends = [DjangoFilterBackend]  # noqa: RUF012
    filterset_class = CalendarEventFilter
    pagination_class = CalendarCursorPagination
    ordering_fields = ["scheduled_time", "created_at"]  # noqa: RUF012
    ordering = ["scheduled_time"]  # noqa: RUF012

    def get_queryset(self):
        return CalendarEvent.objects.filter(is_cancelled=False).order_by("scheduled_time", "pk")
