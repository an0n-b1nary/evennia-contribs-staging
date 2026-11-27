# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Visibility for two-ended story relationships."""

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
