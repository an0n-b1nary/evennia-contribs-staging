# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Private explicit subscriptions and their live access boundaries."""

from django.core.exceptions import PermissionDenied
from evennia.objects.models import ObjectDB

from evennia_plots.models import (
    PlotFollow,
    PlotOwner,
    StoryThread,
    StoryThreadInterest,
    with_plot_writer,
)
from evennia_plots.threads import can_view_thread

MAX_PLOT_FOLLOWS = 20


def can_view_scope(plot, story_thread, character):
    return plot.can_view(character) and (
        story_thread is None
        or (story_thread.plot_id == plot.pk and can_view_thread(story_thread, character))
    )


def reconcile(plot, *, character=None):
    """Prune denied subscriptions while holding the parent writer."""
    rows = plot.follows.select_related("character", "story_thread__plot")
    if character is not None:
        rows = rows.filter(character=character)
    stale = [row.pk for row in rows if not can_view_scope(plot, row.story_thread, row.character)]
    if stale:
        PlotFollow.objects.filter(pk__in=stale).delete()


def subscriptions(character, plot=None, *, prune=True, using=None):
    """Read exact-character subscriptions; optionally prune denied legacy rows."""
    from django.db import router

    rows = (
        PlotFollow.objects.using(using).filter(character=character)
        if using
        else PlotFollow.objects.filter(character=character)
    )
    if plot is not None:
        rows = rows.filter(plot=plot)
    visible = []
    denied = set()
    for row in rows.select_related("plot", "story_thread__plot").order_by(
        "plot__plot_number", "story_thread__number"
    ):
        if using and router.db_for_read(PlotOwner, instance=row.plot) != using:
            denied.add(row.plot_id)
            continue
        if can_view_scope(row.plot, row.story_thread, character):
            visible.append(row)
        else:
            denied.add(row.plot_id)
    if prune:
        for plot_id in sorted(denied):
            with_plot_writer(
                plot_id, lambda current: reconcile(current, character=character), using=using
            )
    return visible


def interests(character):
    return [
        role
        for role in StoryThreadInterest.objects.filter(character=character)
        .select_related("thread__plot")
        .order_by("thread__plot__plot_number", "thread__number")
        if can_view_scope(role.thread.plot, role.thread, character)
    ]


def change_follow(plot, character, story_thread=None, *, follow=True, detail=""):
    """Serialize explicit whole-plot capacity per character across plot writers."""

    def write(current):
        scope = None
        if story_thread is not None:
            scope = StoryThread.objects.filter(pk=story_thread.pk, plot=current).first()
            if scope is None:
                raise PermissionDenied("No such thread.")
        if not can_view_scope(current, scope, character):
            raise PermissionDenied("No such plot or thread.")

        ObjectDB.objects.select_for_update().get(pk=character.pk)
        rows = PlotFollow.objects.filter(character_id=character.pk)
        existing = rows.filter(plot=current, story_thread=scope).first()
        if not follow:
            if scope is None and current.is_owner(character):
                return "owner"
            if existing is None:
                return "missing"
            existing.delete()
            return "removed"
        if existing is not None:
            if detail and existing.detail != detail:
                existing.detail = detail
                existing.save(update_fields=["detail", "updated_at"])
            return "following"
        if scope is None and rows.filter(story_thread__isnull=True).count() >= MAX_PLOT_FOLLOWS:
            return "limit"
        rows.create(character=character, plot=current, story_thread=scope, detail=detail)
        return "following"

    return with_plot_writer(plot.pk, write)


def stop_exact(context, identity):
    """Remove one captured enrollment after a fresh locked scope check."""
    from django.db import DEFAULT_DB_ALIAS, router
    from evennia.objects.models import ObjectDB

    from evennia_notices.following import character_authorized
    from evennia_plots.models import PlotThread

    account, character = context.account, context.character
    using = account._state.db or DEFAULT_DB_ALIAS
    if (
        not character_authorized(context)
        or character._state.db != using
        or router.db_for_read(ObjectDB) != using
        or router.db_for_read(PlotFollow, instance=character) != using
        or router.db_for_write(PlotFollow, instance=character) != using
        or router.db_for_write(ObjectDB, instance=character) != using
        or router.db_for_write(PlotThread) != using
    ):
        return False
    row_id, created, plot_id, thread_id = identity

    def write(plot):
        if (
            not character_authorized(context, strict=True)
            or router.db_for_read(PlotOwner, instance=plot) != using
        ):
            return False
        char = ObjectDB.objects.using(using).select_for_update().filter(pk=character.pk).first()
        if char is None:
            return False
        if not character_authorized(context, strict=True):
            return False
        thread = None
        if thread_id is not None:
            thread = StoryThread.objects.using(using).filter(pk=thread_id, plot=plot).first()
            if thread is None:
                return False
            thread.plot = plot
        if not can_view_scope(plot, thread, char):
            return False
        row = (
            PlotFollow.objects.using(using)
            .select_for_update()
            .filter(
                pk=row_id,
                character_id=char.pk,
                plot_id=plot.pk,
                story_thread_id=thread_id,
                created_at=created,
            )
            .first()
        )
        if row is None:
            return False
        row.delete(using=using)
        return True

    try:
        return with_plot_writer(plot_id, write, using=using)
    except PlotThread.DoesNotExist:
        return False
