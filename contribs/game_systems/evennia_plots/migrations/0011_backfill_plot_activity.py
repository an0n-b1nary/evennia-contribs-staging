# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Date each plot's last activity, and open a period for the current arc."""

from django.apps import apps as installed_apps
from django.conf import settings
from django.db import connections, migrations
from django.db.models import Max
from django.utils import timezone

BATCH = 500

# Every timestamp that says a plot moved: (model, plot id lookup, timestamps).
# StoryThread.updated_at is left out because it also moves for other edits.
SOURCES = (
    ("PlotUpdate", "thread_id", ("created_at", "edited_at")),
    ("StoryThread", "plot_id", ("created_at", "resolved_at")),
    ("ScenePlotLink", "thread_id", ("created_at",)),
    ("PlotBoardLink", "thread_id", ("created_at",)),
    ("PlotCalendarLink", "thread_id", ("created_at",)),
    ("StorySceneLink", "story_thread__plot_id", ("created_at",)),
    ("StoryBoardLink", "story_thread__plot_id", ("created_at",)),
    ("StoryCalendarLink", "story_thread__plot_id", ("created_at",)),
)

# PlotActivity only has rows that someone was notified about, so it can add
# dates the sources above have lost but can't replace them.
ACTIVITY_KINDS = (
    "ic",
    "ooc",
    "opened",
    "accepted",
    "reopened",
    "resolved",
    "dropped",
    "scene",
    "post",
    "event",
    "lore",
)


def _lore_rows(alias):
    """Yield lore link querysets, skipping any whose table isn't on this database.

    Lore is optional, so this can't depend on its migrations. A table that
    doesn't exist yet holds no links to miss.
    """
    label = getattr(settings, "PLOTS_LORE_APP_LABEL", "evennia_lore")
    tables = set(connections[alias].introspection.table_names())
    for name, plot_field in (("PlotLoreLink", "thread_id"), ("StoryLoreLink", "plot_id")):
        try:
            model = installed_apps.get_model(label, name)
        except LookupError:
            continue
        if model._meta.db_table in tables:
            yield model.objects.using(alias), plot_field, ("created_at",)


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias

    def rows(name):
        return apps.get_model("evennia_plots", name).objects.using(alias)

    sources = [(rows(name), plot_field, times) for name, plot_field, times in SOURCES]
    sources.append(
        (rows("PlotActivity").filter(kind__in=ACTIVITY_KINDS), "plot_id", ("occurred_at",))
    )
    sources.extend(_lore_rows(alias))

    latest = {}
    for queryset, plot_field, times in sources:
        # order_by() clears the links' default ordering, which would break grouping.
        for time in times:
            found = queryset.order_by().values(plot_field).annotate(latest=Max(time))
            for plot_id, value in found.values_list(plot_field, "latest"):
                if value is not None and (plot_id not in latest or value > latest[plot_id]):
                    latest[plot_id] = value

    # Existing rows hold the migration's own time from the column default.
    batch = []
    for plot in rows("PlotThread").only("pk", "created_at").iterator(chunk_size=BATCH):
        plot.last_activity_at = max(plot.created_at, latest.get(plot.pk, plot.created_at))
        batch.append(plot)
        if len(batch) == BATCH:
            rows("PlotThread").bulk_update(batch, ["last_activity_at"])
            batch = []
    if batch:
        rows("PlotThread").bulk_update(batch, ["last_activity_at"])

    periods = rows("ArcCurrencyPeriod")
    arc = rows("PlotArc").filter(is_current=True).first()
    if arc is not None and not periods.filter(ended_at__isnull=True).exists():
        # When the arc became current was never recorded. A downtime arc is
        # counted from its creation, so the break never makes a plot quiet.
        downtime = arc.arc_type == "downtime"
        periods.create(
            arc_id=arc.pk,
            arc_type=arc.arc_type,
            started_at=arc.created_at if downtime else timezone.now(),
        )


class Migration(migrations.Migration):
    dependencies = [  # noqa: RUF012
        ("evennia_plots", "0010_plotthread_last_activity_at_arccurrencyperiod"),
    ]

    operations = [  # noqa: RUF012
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
