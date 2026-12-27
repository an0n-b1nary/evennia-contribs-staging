# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""`plot=<number>` for the lists of other contribs.

Connected from PlotsConfig.ready() through evennia_links' `collect_list_filters`
signal, so the list's contrib never imports this one. Only the calendar's event
list has it so far.

A plot the viewer can't see gives the same empty result as one that doesn't
exist. So does a link made to a thread the viewer can't see.
"""

import re

from django.db.models import Q

from evennia_links.list_filters import GAME, Filter, FilterError
from evennia_plots.activity import Kind
from evennia_plots.permissions import on_roster

_NUMBER = re.compile(r"#?([0-9]+)")
_LARGEST = 2_147_483_647


class PlotFilter(Filter):
    """Records of one kind that are linked to a plot, by the number players see."""

    def __init__(self, kind):
        super().__init__("plot", "Plot", hint="<number>")
        self.kind = kind

    def condition(self, raw, context):
        from evennia_plots.linked_subjects import linked_subject_ids
        from evennia_plots.models import PlotThread

        match = _NUMBER.fullmatch(raw)
        if match is None:
            raise FilterError("Give a plot number, such as 12.")
        number = int(match[1])
        plot = PlotThread.objects.filter(plot_number=number).first() if number <= _LARGEST else None
        character = context.character
        if context.surface != GAME:
            character = on_roster(character, context.account)
        return Q(pk__in=linked_subject_ids(plot, self.kind, character, staff=context.staff))

    def shown(self, raw):
        match = _NUMBER.fullmatch(raw)
        return f"#{int(match[1])}" if match else raw


EVENTS = PlotFilter(Kind.EVENT)


def provide_for_events(sender, **kwargs):
    """Give the calendar's event list its `plot` filter."""
    return {EVENTS.name: EVENTS}
