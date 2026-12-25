# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Quiet plots: active plots that haven't moved in a while.

A plot is quiet when it is active, its last activity is older than
``PLOTS_QUIET_AFTER_DAYS``, and no linked calendar event is upcoming or took
place inside that period. Time while a downtime arc is current doesn't count.

Quiet is worked out on every read. Nothing is stored and nobody is told, so
any activity brings a plot back with nothing to undo.
"""

from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import router
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .models import (
    ArcCurrencyPeriod,
    PlotArc,
    PlotCalendarLink,
    PlotThread,
    StoryCalendarLink,
)

DEFAULT_DAYS = 60
MAX_DAYS = 36500


def valid_setting(value):
    """True if *value* is usable as PLOTS_QUIET_AFTER_DAYS."""
    return value is None or (type(value) is int and 1 <= value <= MAX_DAYS)


def quiet_after_days():
    """Return the quiet period in days, or None when quiet plots are off.

    An invalid setting also turns them off, so a typo never hides plots. The
    system check in ``checks.py`` reports it.
    """
    days = getattr(settings, "PLOTS_QUIET_AFTER_DAYS", DEFAULT_DAYS)
    return days if valid_setting(days) else None


def quiet_cutoff(*, using=None, now=None):
    """Return the moment before which a plot's last activity makes it quiet.

    The arc that is current applies to the whole game, so downtime moves this
    one date for every plot: it walks back from *now*, skipping downtime,
    until it has counted the full quiet period.
    """
    days = quiet_after_days()
    if days is None:
        return None
    using = using or router.db_for_read(ArcCurrencyPeriod)
    cursor = now or timezone.now()
    remaining = timedelta(days=days)
    downtime = ArcCurrencyPeriod.objects.using(using).filter(arc_type=PlotArc.ArcType.DOWNTIME)
    periods = [
        (start, end or cursor)
        for start, end in downtime.order_by().values_list("started_at", "ended_at")
    ]
    # Latest end first, so a period inside another one is skipped only once.
    for start, end in sorted(periods, key=lambda period: period[1], reverse=True):
        start, end = min(start, cursor), min(end, cursor)
        counted = cursor - end
        if counted >= remaining:
            break
        remaining -= counted
        cursor = start
    return cursor - remaining


def _event_model():
    """Return the calendar's event model, or None if its dates can't be read."""
    label = getattr(settings, "PLOTS_CALENDAR_APP_LABEL", "evennia_calendar")
    try:
        model = apps.get_model(label, "CalendarEvent")
        model._meta.get_field("scheduled_time")
        model._meta.get_field("is_cancelled")
    except (LookupError, FieldDoesNotExist):
        return None
    return model


def quiet_q(*, using=None, now=None):
    """Return a filter matching quiet plots, or None when quiet plots are off."""
    using = using or router.db_for_read(PlotThread)
    cutoff = quiet_cutoff(using=using, now=now)
    if cutoff is None:
        return None
    quiet = Q(status=PlotThread.Status.ACTIVE, last_activity_at__lt=cutoff)
    model = _event_model()
    if model is None:
        return quiet
    # The cutoff is always in the past, so this covers upcoming events too.
    event_db = router.db_for_read(model)
    events = model._default_manager.using(event_db).filter(
        is_cancelled=False, scheduled_time__gte=cutoff
    )
    events = events.order_by().values_list("pk", flat=True)
    if event_db != using:
        events = list(events)
    for links, plot_field in (
        (PlotCalendarLink, "thread_id"),
        (StoryCalendarLink, "story_thread__plot_id"),
    ):
        linked = links.objects.using(using).order_by()
        quiet &= ~Exists(linked.filter(**{plot_field: OuterRef("pk")}, event_id__in=events))
    return quiet


def only_quiet(plots):
    """Limit a PlotThread queryset to quiet plots."""
    quiet = quiet_q(using=plots.db)
    return plots.none() if quiet is None else plots.filter(quiet)


def exclude_quiet(plots):
    """Leave quiet plots out of a PlotThread queryset."""
    quiet = quiet_q(using=plots.db)
    return plots if quiet is None else plots.exclude(quiet)


def mark_quiet(plots):
    """Set ``quiet_since`` on each plot and return them as a list.

    ``quiet_since`` is the date of the last activity, or of the latest linked
    event if that is later, and None for a plot that isn't quiet. It is a plain
    date in the game's time zone, so every surface shows the same day. The
    number of queries doesn't depend on the number of plots.
    """
    plots = list(plots)
    for plot in plots:
        plot.quiet_since = None
    if not plots or quiet_after_days() is None:
        return plots
    using = plots[0]._state.db or router.db_for_read(PlotThread)
    rows = PlotThread.objects.using(using).filter(pk__in={plot.pk for plot in plots})
    since = dict(only_quiet(rows).order_by().values_list("pk", "last_activity_at"))
    for plot_id, date in _event_dates(since, using):
        since[plot_id] = max(since[plot_id], date)
    for plot in plots:
        if plot.pk in since:
            plot.quiet_since = timezone.localdate(since[plot.pk])
    return plots


def _event_dates(plot_ids, using):
    """Yield (plot id, date) for each uncancelled event linked to these plots."""
    model = _event_model()
    if model is None or not plot_ids:
        return
    links = []
    for link, plot_field in (
        (PlotCalendarLink, "thread_id"),
        (StoryCalendarLink, "story_thread__plot_id"),
    ):
        rows = link.objects.using(using).filter(**{f"{plot_field}__in": list(plot_ids)})
        links.extend(rows.order_by().values_list(plot_field, "event_id"))
    if not links:
        return
    events = model._default_manager.using(router.db_for_read(model))
    dates = dict(
        events.filter(pk__in={event_id for _, event_id in links}, is_cancelled=False)
        .order_by()
        .values_list("pk", "scheduled_time")
    )
    for plot_id, event_id in links:
        if event_id in dates:
            yield plot_id, dates[event_id]
