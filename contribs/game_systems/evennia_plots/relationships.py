# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Visibility for two-ended story relationships."""

import re

from .follows import can_view_scope
from .models import StoryThread, ThreadLink


def can_view_sequel(link, character):
    return (
        link.is_accepted
        and link.link_type == ThreadLink.LinkType.SEQUEL
        and link.from_thread.can_view(character)
        and link.to_thread.can_view(character)
    )


def visible_sequels(plot, character):
    links = plot.outgoing_links.filter(
        link_type=ThreadLink.LinkType.SEQUEL, is_accepted=True
    ).select_related("to_thread", "from_thread")
    return [link.to_thread for link in links if can_view_sequel(link, character)]


def visible_carry(thread, character):
    if thread.status != StoryThread.Status.CARRIED or not thread.carried_to_id:
        return None
    destination = thread.carried_to
    if can_view_scope(thread.plot, thread, character) and can_view_scope(
        destination.plot, destination, character
    ):
        return destination
    return None


_CARRY_AUDIT = re.compile(r"#([0-9]+)\.([0-9]+) → (#[0-9]+\.[0-9]+)")


def visible_staff_log(plot, character, *, limit):
    """Project legacy carry text against its current, authorized endpoints."""
    entries = []
    for entry in (plot.staff_log or [])[-limit:]:
        if entry["action"] != "carried thread":
            entries.append(entry)
            continue
        detail = ""
        match = _CARRY_AUDIT.fullmatch(entry.get("detail") or "")
        if match and match[1] == str(plot.plot_number):
            source_ref = f"#{match[1]}.{match[2]}"
            source = (
                plot.story_threads.filter(number=match[2])
                .select_related("carried_to__plot")
                .first()
            )
            if source is None or can_view_scope(plot, source, character):
                detail = source_ref
            if source is not None:
                destination = visible_carry(source, character)
                if destination is not None and destination.ref == match[3]:
                    detail = f"{source_ref} → {destination.ref}"
        entries.append({**entry, "detail": detail})
    return entries
