# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Rebuild MapsExitMixin exits' traversal commands when their tags change.

An exit's triggers include the direction the map gives it, and that depends
on where its rooms are and on the other exits in its room. So a cached exit
command goes stale when a tile is placed, moved or removed, or when a
sibling exit appears, disappears or is renamed. The listeners and the mixin
hooks call schedule_refresh(); this module does the work.

Scope of a tile change (D5): every exit in the moved room and in every room
with an exit to or from it (an exit B -> C's inferred tag depends on
whether B -> A also fits). A sibling change refreshes only that room.

Refreshes run after commit (a rolled-back write refreshes nothing) and on
the reactor thread, where Evennia's command handler reads the cmdsets.
Stock exits are never touched.
"""

import logging
import threading

from django.db import transaction
from django.db.models import Q

logger = logging.getLogger("evennia")

MIXIN_IN_USE = False
"""Set by MapsExitMixin.__init_subclass__ once any mixin exit class exists.

Until then no built mixin command can exist, so a tile write or delete in a
game without the mixin skips every refresh query.
"""


def affected_room_ids(room_ids):
    """
    Return the rooms whose exit tags a tile change in ``room_ids`` can alter.

    Args:
        room_ids (iterable of int): Rooms whose tile changed.

    Returns:
        set[int]: Those rooms plus every room with an exit to or from one of
            them, found in one query.
    """
    from evennia.objects.models import ObjectDB

    ids = {room_id for room_id in room_ids if room_id is not None}
    if not ids:
        return set()
    rows = ObjectDB.objects.filter(
        Q(db_destination_id__in=ids) | Q(db_location_id__in=ids, db_destination__isnull=False)
    ).values_list("db_location_id", "db_destination_id")
    affected = set(ids)
    for location_id, destination_id in rows:
        affected.update(i for i in (location_id, destination_id) if i is not None)
    return affected


def refresh_exit_commands(room_ids, *, skip_exit_ids=()):
    """
    Rebuild the built traversal command of every MapsExitMixin exit in some rooms.

    An exit whose command was never built (or was dropped by at_init) is
    left alone: its lazy build will compute fresh triggers. A failure on one
    exit is logged and doesn't stop the others.

    Args:
        room_ids (iterable of int): Rooms to refresh.
        skip_exit_ids (iterable of int): Exits to leave alone.

    Returns:
        int: How many exits were rebuilt.
    """
    from evennia.objects.models import ObjectDB

    from evennia_maps import direction
    from evennia_maps.typeclasses import MapsExitMixin

    ids = {room_id for room_id in room_ids if room_id is not None}
    if not ids:
        return 0
    skip = set(skip_exit_ids)
    rebuilt = 0
    with direction.tag_memo():
        for room in ObjectDB.objects.filter(id__in=ids):
            for exit_obj in direction.room_exits(room):
                if exit_obj.id in skip or not isinstance(exit_obj, MapsExitMixin):
                    continue
                if exit_obj.ndb.maps_exit_triggers is None:
                    continue
                try:
                    exit_obj.at_cmdset_get(force_init=True, maps_refresh=True)
                    rebuilt += 1
                except Exception:
                    logger.exception(
                        "evennia_maps.exit_commands: failed to rebuild exit #%s", exit_obj.id
                    )
    return rebuilt


def _call_in_reactor_thread(func):
    """Run func now on the main thread, or hand it to the reactor from another one.

    Evennia's run_in_main_thread caches its thread check at import, so it
    can't be used from a web thread reliably; this checks every call.
    """
    if threading.current_thread() is threading.main_thread():
        func()
        return
    from twisted.internet import reactor

    reactor.callFromThread(func)


def schedule_refresh(room_ids, *, skip_exit_ids=(), expand=True, using=None):
    """
    Refresh exit commands in some rooms once the current transaction commits.

    Args:
        room_ids (iterable of int): Rooms that changed.
        skip_exit_ids (iterable of int): Exits to leave alone (the caller
            rebuilds its own).
        expand (bool): Also refresh every room with an exit to or from one
            of ``room_ids`` (a tile change). False for a change to one
            room's exit set.
    """
    if not MIXIN_IN_USE:
        return
    ids = frozenset(room_id for room_id in room_ids if room_id is not None)
    if not ids:
        return
    skip = frozenset(skip_exit_ids)

    def run_refresh():
        # A closure, not functools.partial: on_commit(robust=True) logs the
        # callback's __qualname__ when it raises.
        try:
            targets = affected_room_ids(ids) if expand else set(ids)

            def rebuild():
                refresh_exit_commands(targets, skip_exit_ids=skip)

            _call_in_reactor_thread(rebuild)
        except Exception:
            logger.exception("evennia_maps.exit_commands: exit refresh failed for rooms %s", ids)

    transaction.on_commit(run_refresh, using=using, robust=True)
