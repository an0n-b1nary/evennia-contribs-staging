# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Story so far: one short text per plot that says where its story stands.

``+plot/story``, the in-game editor and the web form all save through
``save_story``, so its rules can't drift apart. Who may edit:

- Owners and staff, until the plot is archived.
- Invited characters and active participants, while the plot is active and its
  contribution policy is ``open``.

Anyone who can view the plot can read the story. Every changed save keeps the
old text as a ``PlotStoryVersion``. The newest version number doubles as the
token an editor or form holds from when it was opened, so a save can tell that
someone else changed the story since.
"""

from typing import NamedTuple

from django.db.models import Max
from django.db.models.functions import Coalesce
from django.utils.text import normalize_newlines

from evennia_plots import signals as plot_signals
from evennia_plots.models import PlotStoryVersion, PlotThread, with_plot_writer
from evennia_plots.permissions import is_plot_staff

STORY_MAX = 2000


class StoryError(Exception):
    """A save that was refused, with a plain-text reason for the player."""


class StoryChanged(StoryError):
    """The story changed after the text being saved was opened.

    Attributes:
        text: The story as it is now.
        version: The version number to pass as ``seen`` once merged.
    """

    def __init__(self, text, version):
        super().__init__("The story changed while you were writing, so nothing was saved.")
        self.text = text
        self.version = version


class Saved(NamedTuple):
    """The outcome of ``save_story``, with the story as it now stands."""

    changed: bool
    text: str
    version: int


def read_story(plot):
    """Return the plot's story and its version number.

    One query, so the two can't come from either side of someone else's save.

    Args:
        plot: The PlotThread to read.

    Returns:
        tuple: The text and the version number, 0 for a story never written.
    """
    return (
        PlotThread.objects.using(plot._state.db)
        .filter(pk=plot.pk)
        .values_list("story_so_far", Coalesce(Max("story_versions__version_number"), 0))
        .get()
    )


def refusal(plot, actor, *, staff=None):
    """Say why *actor* may not edit the plot's story.

    Args:
        plot: The PlotThread.
        actor: The acting character, or None.
        staff: Whether the actor counts as staff; worked out from the character
            when None. The web passes the account's own standing.

    Returns:
        str: The reason, or an empty string when they may edit it.
    """
    if staff is None:
        staff = is_plot_staff(actor)
    number = plot.plot_number
    if actor is None or not (staff or plot.can_view(actor)):
        return f"No plot #{number} found."
    if plot.status == plot.Status.ARCHIVED:
        return f"Plot #{number} is archived, so its Story so far is locked."
    if staff or plot.is_owner(actor):
        return ""
    editors = "the owners"
    if plot.status == plot.Status.ACTIVE and (
        plot.contribution_policy == plot.ContributionPolicy.OPEN
    ):
        if plot.is_participant(actor):
            return ""
        editors = "the owners, invited characters and participants"
    reason = f"Only {editors} of plot #{number} (or staff) can edit its Story so far."
    if plot.can_update(actor):
        reason += f" You can suggest a change in an OOC note: +plot/note #{number}=<text>."
    return reason


def save_story(plot, actor, text, *, seen=None, staff=None):
    """Replace the plot's story, or clear it with an empty text.

    Line endings and surrounding space don't count as a change, and a save that
    changes nothing writes nothing.

    Args:
        plot: The PlotThread. Its story, last activity and staff log are updated
            in place.
        actor: The character saving.
        text: The new story.
        seen: The version number the text was written against. The save is
            refused if the story has moved on. None replaces whatever is there.
        staff: As for ``refusal``.

    Returns:
        Saved: Whether anything changed, and the story now.

    Raises:
        StoryChanged: The story changed since *seen*.
        StoryError: The text is too long, or the actor may not save it.
    """
    from evennia_plots.activity import Kind, occurrence, stage
    from evennia_plots.threads import _note_staff

    text = normalize_newlines(text or "").strip()
    if len(text) > STORY_MAX:
        raise StoryError(
            f"Story so far can be at most {STORY_MAX:,} characters; this is {len(text):,}. "
            "Nothing was saved."
        )

    def write(current):
        # Checked on the locked row: an editor can stay open for hours.
        if reason := refusal(current, actor, staff=staff):
            raise StoryError(reason)
        old, version = read_story(current)
        # Before the stale check, so sending the same save twice is harmless.
        if text == normalize_newlines(old).strip():
            return current, Saved(False, old, version)
        if seen is not None and seen != version:
            raise StoryChanged(old, version)
        kept = PlotStoryVersion.create_version(parent=current, content=old, editor=actor)
        current.story_so_far = text
        current.save(update_fields=["story_so_far"])
        current.record_activity()
        _note_staff(current, actor, "edited Story so far", staff=staff)
        stage(occurrence(Kind.STORY, current, actor))
        plot_signals.plot_thread_edited.send(sender=PlotThread, thread=current, editor=actor)
        return current, Saved(True, text, kept.version_number)

    try:
        current, saved = with_plot_writer(plot.pk, write)
    except PlotThread.DoesNotExist as exc:
        raise StoryError("That plot no longer exists.") from exc
    plot.story_so_far = saved.text
    plot.last_activity_at = current.last_activity_at
    plot.staff_log = current.staff_log
    return saved
