# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Watch: live alerts when watched characters connect and disconnect.

A character *connects* when it gains its first puppet session and
*disconnects* when it loses its last. Further sessions, and an account
logging in without a character, are not transitions. Alerts go only to
watchers that are being played at that moment; nothing is stored for later.

State, all per-character Attributes (category None), read and written only
here:

- ``watch_list``: ``{character pk: name when added}``, whom this character
  watches. The stored name lists and removes a deleted character.
- ``watch_hide``: ``True`` or absent. The standing setting.
- ``watch_hide_next``: ``"armed"`` or absent. A one-time hide waiting for
  the next connection.
- ``watch_connection``: ``"connected"``, ``"connected_hidden"`` (this
  connection runs under a one-time hide) or absent (offline, or the
  connection never started through Social).

The three hide values are separate lifecycles: ``+watch/hide next`` during a
one-time hidden connection arms the following connection too. ``hide_off``
cancels all three. Changing a hide setting never sends an alert.

The one rule: every surface that reveals a watched character to a watcher
(the ``+watch`` list's status and both alerts) asks ``shows(character,
watcher)``. It is ``who``'s rule (``presence.is_listed``, so
``+unfindable`` with the same-room and staff see-through), minus watch
hiding (from everyone, staff included), ignore at any level in either
direction, and guests. Hidden, unfindable, ignored and guest all read as
offline.

Lifecycle, driven by ``SocialCharacterMixin``: ``connection_started`` from
``at_post_puppet`` of the first session (a later session, or a re-run while
a connection status is stored, does nothing), ``connection_ending`` from
``at_pre_unpuppet`` of the last session (judged before Evennia stows the
character), and ``forget_stale_connection`` from ``at_pre_puppet`` of a
first session (drops a status left by a crash). Reload re-attaches puppets
without hooks, so nothing fires. Shutdown marks every account disconnected
before unpuppeting, so an end whose account isn't connected is silent.
"""

import logging
from collections.abc import Mapping

from evennia.accounts.models import AccountDB
from evennia.objects.models import ObjectDB

logger = logging.getLogger("evennia")

LIST = "watch_list"
HIDE = "watch_hide"
NEXT = "watch_hide_next"
CONNECTION = "watch_connection"
CONNECTED = "connected"
CONNECTED_HIDDEN = "connected_hidden"
ARMED = "armed"


def _is_guest(obj):
    from evennia_links.guests import is_guest

    return is_guest(obj)


# -- Watch list -----------------------------------------------------------


def _stored(watcher):
    return dict(watcher.attributes.get(LIST, default=None) or {})


def entries(watcher):
    """
    The watch list, in the order entries were added.

    Returns:
        list: ``(pk, character or None, stored name)``; None for a deleted
        character.
    """
    stored = _stored(watcher)
    if not stored:
        return []
    live = {obj.pk: obj for obj in ObjectDB.objects.filter(pk__in=list(stored))}
    return [(pk, live.get(pk), name) for pk, name in stored.items()]


def add(watcher, target):
    """
    Watch ``target``.

    Returns:
        bool: False when already watching.

    Raises:
        ValueError: for the watcher itself.
    """
    if target == watcher:
        raise ValueError("You can't watch yourself.")
    stored = _stored(watcher)
    if target.pk in stored:
        return False
    stored[target.pk] = target.key
    watcher.attributes.add(LIST, stored)
    return True


def remove(watcher, name):
    """
    Stop watching every entry whose current or stored name is ``name``.

    Matching is case-insensitive and never searches the game, so it can't
    reveal whether a character exists.

    Returns:
        list: The removed entries' names.
    """
    wanted = name.strip().casefold()
    removed = []
    stored = _stored(watcher)
    for pk, obj, stored_name in entries(watcher):
        names = {stored_name.casefold()}
        if obj is not None:
            names.add(obj.key.casefold())
        if wanted in names:
            removed.append(obj.key if obj is not None else stored_name)
            stored.pop(pk, None)
    if removed:
        if stored:
            watcher.attributes.add(LIST, stored)
        else:
            watcher.attributes.remove(LIST)
    return removed


# -- Hiding ---------------------------------------------------------------


def standing_hidden(character):
    return character.attributes.get(HIDE, default=None) is True


def next_armed(character):
    return character.attributes.get(NEXT, default=None) == ARMED


def connection_hidden(character):
    return character.attributes.get(CONNECTION, default=None) == CONNECTED_HIDDEN


def hidden(character):
    """Whether watchers see ``character`` as offline whatever else applies."""
    return standing_hidden(character) or connection_hidden(character)


def set_standing(character):
    """Turn the standing hide on. Returns whether it changed. Sends no alert."""
    if standing_hidden(character):
        return False
    character.attributes.add(HIDE, True)
    return True


def arm_next(character):
    """Hide the next connection. Returns False when already armed. Sends no alert."""
    if next_armed(character):
        return False
    character.attributes.add(NEXT, ARMED)
    return True


def hide_off(character):
    """
    Cancel every hide: the standing setting, an armed next connection and a
    one-time hide in progress (that connection becomes visible at once).

    Returns whether anything changed. Sends no alert; the connection stays
    started, so its last unpuppet alerts as usual.
    """
    changed = False
    for key in (HIDE, NEXT):
        if character.attributes.has(key):
            character.attributes.remove(key)
            changed = True
    if connection_hidden(character):
        character.attributes.add(CONNECTION, CONNECTED)
        changed = True
    return changed


# -- The rule -------------------------------------------------------------


def is_online(character):
    """Puppeted by at least one session; an account-only login doesn't count."""
    return character is not None and bool(character.sessions.count())


def _eligible(character):
    """The watcher-independent half of ``shows``."""
    return not hidden(character) and not _is_guest(character)


def _shows_to(character, watcher):
    """The per-watcher half of ``shows``."""
    from evennia_social import presence
    from evennia_social.ignore import NONE, ignore_level

    if not presence.is_listed(character, watcher):
        return False
    if ignore_level(watcher, character) != NONE or ignore_level(character, watcher) != NONE:
        return False
    return not _is_guest(watcher)


def shows(character, watcher):
    """Whether ``watcher`` may see ``character``'s connections through watch."""
    if character is None or watcher is None or character == watcher:
        return False
    return _eligible(character) and _shows_to(character, watcher)


# -- Lifecycle --------------------------------------------------------------


def _watchers_online(character):
    """Played characters watching ``character``, by pk. One query."""
    from evennia.utils.dbserialize import from_pickle

    from evennia_social.social import get_connected_characters

    online = {}
    for obj in get_connected_characters():
        online.setdefault(obj.pk, obj)
    online.pop(character.pk, None)
    if not online:
        return []
    rows = ObjectDB.objects.filter(
        pk__in=list(online),
        db_attributes__db_key=LIST,
        db_attributes__db_category__isnull=True,
    ).values_list("pk", "db_attributes__db_value")
    watchers = []
    for pk, raw in sorted(rows, key=lambda row: row[0]):
        # One malformed list must not silence every other watcher.
        try:
            value = from_pickle(raw)
            if isinstance(value, Mapping) and character.pk in value:
                watchers.append(online[pk])
        except Exception:
            logger.exception("Watch could not read one watcher's list")
    return watchers


def _alert(character, event):
    if not _eligible(character):
        return
    for watcher in _watchers_online(character):
        try:
            if _shows_to(character, watcher):
                watcher.msg(
                    text=(
                        f"|w[Watch]|n {character.get_display_name(watcher)} has {event}.",
                        {"type": "watch"},
                    )
                )
        except Exception:
            logger.exception("Watch alert to one watcher failed")


def _shutting_down(character):
    """Evennia marks every account disconnected before unpuppeting at shutdown."""
    account = character.account
    if account is None:
        return True
    connected = (
        AccountDB.objects.filter(pk=account.pk).values_list("db_is_connected", flat=True).first()
    )
    return connected is False


def forget_stale_connection(character):
    """Before a first session: drop a status a crash left behind, silently."""
    try:
        if character.attributes.has(CONNECTION):
            character.attributes.remove(CONNECTION)
    except Exception:
        logger.exception("Watch could not clear a stale connection")


def connection_started(character):
    """After a puppet: start the connection and alert, once per connection.

    Only the first puppet session starts one. Evennia adds the session before
    this hook runs, so a first puppet sees exactly one. A later session never
    starts a connection, even with no status recorded, as for a character that
    was already online when this release was loaded by reload.
    """
    try:
        if character.sessions.count() != 1 or character.attributes.has(CONNECTION):
            return
        if next_armed(character):
            character.attributes.add(CONNECTION, CONNECTED_HIDDEN)
            character.attributes.remove(NEXT)
        else:
            character.attributes.add(CONNECTION, CONNECTED)
        _alert(character, "connected")
    except Exception:
        logger.exception("Watch connect handling failed")


def connection_ending(character):
    """Before the last session leaves: alert (unless shutting down), then end."""
    try:
        if not character.attributes.has(CONNECTION):
            return
        try:
            if not _shutting_down(character):
                _alert(character, "disconnected")
        finally:
            character.attributes.remove(CONNECTION)
    except Exception:
        logger.exception("Watch disconnect handling failed")
