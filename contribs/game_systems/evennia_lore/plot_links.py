# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Optional Plots relationship compatibility and live scope checks."""

from importlib import import_module

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction

from .models import LoreEntry, PlotLoreLink, StoryLoreLink


def _plot_app():
    return getattr(settings, "LORE_PLOTS_APP_LABEL", "evennia_plots")


def _capability(name):
    try:
        module = apps.get_app_config(_plot_app()).name
        return getattr(import_module(f"{module}.linked_subjects"), name, None)
    except (ImportError, LookupError):
        return None


def story_model():
    try:
        return apps.get_model(_plot_app(), "StoryThread")
    except LookupError:
        return None


def plot_model():
    try:
        return apps.get_model(_plot_app(), "PlotThread")
    except LookupError:
        return None


def visible_plot(number, character):
    """The plot with this number if *character* may view it. Missing and hidden both give None."""
    Plots = plot_model()
    if Plots is None:
        return None
    try:
        plot = Plots.objects.filter(plot_number=int(number)).first()
    except ValueError:  # "²".isdigit() is True, and int() caps the digit count
        return None
    return plot if plot is not None and plot.can_view(character) else None


def visible_story(plot, number, character):
    """The plot's thread with this number if *character* may view it, else None."""
    Stories, check = story_model(), _capability("can_view_scope")
    if Stories is None or check is None:
        return None
    try:
        scope = Stories.objects.filter(plot=plot, number=int(number)).first()
    except ValueError:
        return None
    return scope if scope is not None and check(plot, scope, character) else None


def writable_story_model():
    return story_model() if _capability("create_lore_link") else None


class ScopedLinkUnavailable(PermissionDenied):
    """The configured Plots partner lacks the scoped writer."""


def create_link(entry, plot, actor, story_thread=None):
    from .commands import _can_edit_entry

    writer = _capability("create_lore_link")
    if story_thread is not None and writer is None:
        raise ScopedLinkUnavailable("Story thread linking is unavailable.")

    def create(current, scope):
        live = LoreEntry.objects.select_for_update().filter(pk=entry.pk).first()
        can_link = getattr(current, "can_link", None)
        if (
            live is None
            or not _can_edit_entry(live, actor)
            or not callable(can_link)
            or not can_link(actor)
        ):
            raise PermissionDenied("No accessible lore entry or plot found.")
        if scope is not None:
            if scope.plot_id != current.pk:
                raise PermissionDenied("No such thread.")
            return StoryLoreLink.create_link(
                scope.pk,
                live,
                linked_by=actor,
                plot_id=current.pk,
            )
        return PlotLoreLink.create_link(current.pk, live, linked_by=actor)

    if writer is not None:
        return writer(plot, story_thread, actor, create)
    with transaction.atomic():
        return create(plot, None)


def visible_story_links(rows, character):
    """Resolve both endpoint IDs before recognizing a scoped Lore edge."""
    Stories = story_model()
    check = _capability("can_view_scope")
    if Stories is None or check is None:
        return []
    rows = list(rows)
    scopes = Stories.objects.select_related("plot").in_bulk({row.story_thread_id for row in rows})
    return [
        (row, scope)
        for row in rows
        if (scope := scopes.get(row.story_thread_id)) is not None
        and scope.plot_id == row.plot_id
        and check(scope.plot, scope, character)
    ]


def visible_parents(entry, character):
    Plots = plot_model()
    if Plots is None:
        return []
    parents = {
        plot.pk: plot
        for plot in Plots.objects.filter(pk__in=entry.plot_links.values("thread_id"))
        if plot.can_view(character)
    }
    for _, scope in visible_story_links(entry.story_links.all(), character):
        parents.setdefault(scope.plot_id, scope.plot)
    return list(parents.values())


def scoped_entry_ids(plot_ids, character, *, thread_ids=None):
    candidates = StoryLoreLink.objects.filter(plot_id__in=plot_ids)
    if thread_ids is not None:
        candidates = candidates.filter(story_thread_id__in=thread_ids)
    return {row.entry_id for row, _ in visible_story_links(candidates, character)}


def sealed_linked_entries(plot, recipient, entry_ids=None):
    """Refresh scoped advisories as the exact conclusion recipient."""
    from .commands import is_staff

    scoped = scoped_entry_ids((plot.pk,), recipient) if recipient is not None else set()
    common = LoreEntry.objects.exclude(sealed_notes="")
    if entry_ids is not None:
        common = common.filter(pk__in=entry_ids)
    legacy = {entry.pk: entry for entry in common.filter(plot_links__thread_id=plot.pk)}
    for entry in common.filter(pk__in=scoped, status=LoreEntry.Status.PUBLISHED):
        if not entry.is_archived and (entry.is_accessible_to(recipient) or is_staff(recipient)):
            legacy.setdefault(entry.pk, entry)
    return sorted(legacy.values(), key=lambda entry: entry.entry_number)
