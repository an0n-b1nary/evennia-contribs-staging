# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Permission helpers for evennia_maps commands, web views, and API.

HTTP staff checks use the shared ``evennia_links.is_staff_user`` policy;
``MAPS_STAFF_LOCK`` remains the lock for map commands and authoring policy.

Settings:
    MAPS_STAFF_LOCK — lock string for place/move/unplace/pin/reflow/check/exits
        operations (default "cmd:perm(Builder)").
    MAPS_ROOM_VISIBILITY — dotted path to a callable(room[, viewer]) -> bool for
        games whose room-hiding rules differ from the default. Without an
        override, a room is web-visible unless it is flagged ``room_type
        == "staff"`` or ``allow_teleport == "secret"``. Exit tags never
        consult it: only those two flags keep an exit's direction off the map
        (see ``direction.destination_hidden``).

        The callable may offer a batch form as its ``many`` attribute, as
        Evennia Links' ``room_visibility_many`` does: ``many(rooms, viewer)``
        is called once and must return a dict (a Mapping) mapping every room's pk to
        exactly ``True``, ``False`` or ``None``. ``None`` hides that room
        (as ``bool(None)`` does in the single form). Any other value (``1``
        or ``0`` included), a missing pk or an exception hides every room in
        the batch, and is logged. Maps asks in batch wherever it needs many
        answers at once: portal destinations and the rooms inside a portal
        cell's interiors (``rooms_web_visible``, ``visible_plane_ids``).

``is_room_web_visible`` is a privacy predicate, so every uncertain answer
resolves to "hidden". See its docstring for why. ``rooms_web_visible`` and
``visible_plane_ids`` give the same answers for many rooms and planes at
once; tests compare them against the single forms over every room and
plane.

**This is a deliberate ten-line duplicate of
``evennia_regions.permissions.is_room_web_visible``.** A map tile and a
region's member-room list expose the same fact (this room exists, and it is
called *that*), so the two must not drift; but evennia_maps and
evennia_regions otherwise share no models, no imports, and no install
ordering, and a dependency edge between them purely to dedupe this
predicate would be a worse trade than keeping the two copies in step. A
game that installs both and overrides one rule should set both
``MAPS_ROOM_VISIBILITY`` and ``REGIONS_ROOM_VISIBILITY`` to the same path.
"""

import logging
from collections.abc import Mapping

from django.conf import settings

from evennia_links import is_staff_user as is_staff_user
from evennia_links import resolve_dotted
from evennia_links.visibility import call_room_visibility

_log = logging.getLogger("evennia")


def _staff_lock_expr():
    lock = getattr(settings, "MAPS_STAFF_LOCK", "cmd:perm(Builder)")
    return lock[4:] if lock.startswith("cmd:") else lock


def is_staff(character) -> bool:
    """Return True if *character* has maps staff permission level."""
    try:
        return bool(character.locks.check_lockstring(character, _staff_lock_expr()))
    except Exception:
        return False


def room_attr_values(room, name):
    """Return every value the game might have stored for a room attribute.

    Games store room state two ways: as a typeclass attribute (an
    ``AttributeProperty`` descriptor, or a plain class default) or as an
    ordinary Evennia Attribute (``room.db.room_type = "staff"``). ``getattr``
    sees only the first — it never consults the AttributeHandler — which is
    why a game whose own Room typeclass declares these as AttributeProperty
    can read them with ``getattr`` alone, and why a game that instead writes
    ``room.db.room_type`` would have had every such room published.

    Both sources are returned rather than picking a winner, because a plain
    class attribute can shadow an Attribute that disagrees with it and a
    privacy predicate has no basis for preferring the permissive one. The
    privacy caller lets the hidden answer win; the cosmetic caller
    (hangout markers) takes the first value present.
    """
    values = []
    direct = getattr(room, name, None)
    if direct is not None:
        values.append(direct)
    handler = getattr(room, "attributes", None)
    if handler is not None:
        stored = handler.get(name, default=None)
        if stored is not None:
            values.append(stored)
    return values


def read_room_attr(room, name, default=None):
    """First value stored for *name* on *room*, or *default*.

    The cosmetic counterpart to the privacy read above — used for
    ``hangout_type``, which carries no privacy dimension. Failing soft (a
    missing marker) is the right degradation for a decoration.
    """
    try:
        values = room_attr_values(room, name)
    except Exception:
        return default
    return values[0] if values else default


def _default_room_visible(room) -> bool:
    try:
        room_types = room_attr_values(room, "room_type")
        teleport_settings = room_attr_values(room, "allow_teleport")
    except Exception:
        _log.exception(
            "evennia_maps: could not read visibility flags for room %r; treating as hidden",
            getattr(room, "pk", room),
        )
        return False
    return "staff" not in room_types and "secret" not in teleport_settings


def is_room_web_visible(room, viewer=None) -> bool:
    """Return True if *room* may be named or located on a public web page.

    When MAPS_ROOM_VISIBILITY names a ``callable(room[, viewer]) -> bool``, that
    callable is the whole answer. Otherwise a room is visible unless it is
    flagged ``room_type == "staff"`` or ``allow_teleport == "secret"``.

    **Fails closed.** A configured-but-unusable override returns False (room
    hidden) rather than falling back to the default rule. The fallback looks
    tidier, but it is a silent privacy leak: a game only sets this setting
    because its hiding rules are *stricter* than the default, so quietly
    reverting to the default on a typo publishes exactly the rooms the
    operator was trying to withhold. A map that suddenly renders empty is
    loud, logged, and diagnosable; one that plots secret rooms is none of
    those.

    Catches Exception rather than ImportError alone: resolving the path
    imports the target module, which runs the game's own top-level code and
    can fail any way that code can fail — and calling the override runs game
    code too.
    """
    override_path = getattr(settings, "MAPS_ROOM_VISIBILITY", None)
    if not override_path:
        return _default_room_visible(room)

    try:
        override = resolve_dotted(override_path)
    except Exception:
        _log.exception(
            "evennia_maps: MAPS_ROOM_VISIBILITY=%r failed to import; hiding all rooms",
            override_path,
        )
        return False
    if override is None:
        _log.error(
            "evennia_maps: MAPS_ROOM_VISIBILITY=%r resolved to None; hiding all rooms",
            override_path,
        )
        return False

    try:
        return call_room_visibility(override, room, viewer)
    except Exception:
        _log.exception(
            "evennia_maps: MAPS_ROOM_VISIBILITY=%r raised for room %r; treating as hidden",
            override_path,
            getattr(room, "pk", room),
        )
        return False


def _room_visibility_override():
    """The MAPS_ROOM_VISIBILITY callable: (path, callable) or (path, None).

    ``(None, None)`` when the setting is unset. A path that fails to import
    or resolves to None is logged and returned as ``(path, None)``, which
    callers treat as "hide every room", as ``is_room_web_visible`` does.
    """
    override_path = getattr(settings, "MAPS_ROOM_VISIBILITY", None)
    if not override_path:
        return None, None
    try:
        override = resolve_dotted(override_path)
    except Exception:
        _log.exception(
            "evennia_maps: MAPS_ROOM_VISIBILITY=%r failed to import; hiding all rooms",
            override_path,
        )
        return override_path, None
    if override is None:
        _log.error(
            "evennia_maps: MAPS_ROOM_VISIBILITY=%r resolved to None; hiding all rooms",
            override_path,
        )
    return override_path, override


def rooms_web_visible(rooms, viewer=None) -> dict:
    """``is_room_web_visible()`` for many rooms: ``{room.pk: bool}``.

    Each room gets the same answer the single form gives it.

    - Without ``MAPS_ROOM_VISIBILITY``, each room's ``room_type`` and
      ``allow_teleport`` flags are read per room through Evennia's
      attribute cache. That costs no queries when the cache is warm, and
      about two queries per never-seen room after a restart.
    - With an override that has a ``many`` attribute, ``many(rooms,
      viewer)`` is called once for all the rooms. It must map every
      room's pk to exactly True, False or None; None hides that room.
      Anything else, a pk the mapping doesn't hold (a defaultdict's default
      doesn't count) or an exception hides every room in the batch and is
      logged (fails closed, as the single form does).
    - With an override that has no ``many``, each room is asked through
      the single form, so it costs whatever the game's callable costs per
      room.

    Args:
        rooms (iterable): Room objects; None entries are skipped.
        viewer: The web character, or None.

    Returns:
        dict: room pk -> bool.
    """
    rooms = {room.pk: room for room in rooms if room is not None}
    if not rooms:
        return {}
    override_path, override = _room_visibility_override()
    if not override_path:
        return {pk: _default_room_visible(room) for pk, room in rooms.items()}
    if override is None:
        return dict.fromkeys(rooms, False)
    many = getattr(override, "many", None)
    if many is None:
        return {pk: is_room_web_visible(room, viewer) for pk, room in rooms.items()}
    try:
        answers = many(list(rooms.values()), viewer)
        # A list would be indexed by pk: each room could get another's answer.
        if not isinstance(answers, Mapping):
            raise TypeError("the batch form must return a dict keyed by room pk")
        # Only keys the batch actually holds count: indexing a defaultdict (or
        # any mapping with a default) would invent an answer for a room it
        # left out.
        answers = dict(answers)
        missing = [pk for pk in rooms if pk not in answers]
        if missing:
            raise KeyError(f"the batch form left out rooms {missing}")
        result = {pk: answers[pk] for pk in rooms}
        if any(value is not None and type(value) is not bool for value in result.values()):
            raise ValueError("the batch form must answer True, False or None per room")
    except Exception:
        _log.exception(
            "evennia_maps: MAPS_ROOM_VISIBILITY=%r batch form failed; hiding every room in the batch",
            override_path,
        )
        return dict.fromkeys(rooms, False)
    return {pk: bool(value) for pk, value in result.items()}


def is_plane_visible(plane, *, viewer=None, staff=False):
    """Guard plane metadata as well as tiles. Unanchored planes stay public.

    Deleting a privacy anchor cascades to its planes rather than publishing
    an orphaned private plane. Staff retain the existing maps web override.
    """
    if plane.is_archived:
        return False
    if staff or plane.visibility_room_id is None:
        return True
    if not is_room_web_visible(plane.visibility_room, viewer):
        return False
    # An anchor grants access to the stack, not to every floor's metadata.
    # A bedroom-only floor must reveal neither its name nor its existence.
    return any(
        is_room_web_visible(tile.room, viewer) for tile in plane.tiles.select_related("room")
    )


def visible_plane_ids(planes, *, viewer=None, staff=False, known=None) -> set:
    """``is_plane_visible()`` for many planes, in a fixed number of Maps queries.

    Same answer per plane as the single form: an archived plane is out; for
    staff, or an unanchored plane, it is in; otherwise it is in when its
    anchor room is visible to *viewer* and any of its own rooms is.

    Anchored planes cost one tiles query in all, plus one anchor query for
    planes whose ``visibility_room`` isn't already loaded. Room answers:

    - without ``MAPS_ROOM_VISIBILITY``, or with an override offering a
      ``many`` batch form: one ``rooms_web_visible`` call for every anchor
      and tile room (under the default rule its per-room flag reads are
      free once Evennia's attribute cache is warm; see
      ``rooms_web_visible``);
    - with an override that has only the single form: the anchor, then the
      plane's rooms one by one until the first visible one, as
      ``is_plane_visible`` does, so a game with only the single form never
      pays more policy calls than it did plane by plane.

    Args:
        planes (iterable): MapPlane rows.
        viewer: The web character, or None.
        staff (bool): Whether the viewer is staff.
        known (dict, optional): ``{room_pk: bool}`` room answers for this
            viewer. Read before asking and filled in place with every
            answer computed here, so a caller can reuse them.

    Returns:
        set: pks of the planes *viewer* may see.
    """
    visible = set()
    anchored = {}
    for plane in planes:
        if plane.is_archived:
            continue
        if staff or plane.visibility_room_id is None:
            visible.add(plane.pk)
        else:
            anchored[plane.pk] = plane
    if not anchored:
        return visible
    from evennia.objects.models import ObjectDB

    from evennia_maps.models import RoomTile

    known = {} if known is None else known
    anchors = {}
    for plane in anchored.values():
        # portals_by_room loads anchors with its tiles; ask only for the rest.
        loaded = type(plane)._meta.get_field("visibility_room").is_cached(plane)
        if loaded and plane.visibility_room is not None:
            anchors[plane.visibility_room_id] = plane.visibility_room
    missing = {plane.visibility_room_id for plane in anchored.values()} - anchors.keys()
    if missing:
        anchors.update((room.pk, room) for room in ObjectDB.objects.filter(pk__in=missing))
    rooms_by_plane = {pk: [] for pk in anchored}
    tiles = RoomTile.objects.filter(plane_id__in=anchored).select_related("room").order_by("pk")
    for tile in tiles:
        if tile.room is not None:
            rooms_by_plane[tile.plane_id].append(tile.room)

    override_path, override = _room_visibility_override()
    room_by_room = override is not None and getattr(override, "many", None) is None
    if not room_by_room:
        rooms = [*anchors.values(), *(room for rooms in rooms_by_plane.values() for room in rooms)]
        unknown = [room for room in rooms if room.pk not in known]
        if override_path and override is None:
            known.update(dict.fromkeys((room.pk for room in unknown), False))
        else:
            known.update(rooms_web_visible(unknown, viewer))

    def answer(room):
        if room.pk not in known:
            known[room.pk] = is_room_web_visible(room, viewer)
        return known[room.pk]

    for pk, plane in anchored.items():
        anchor = anchors.get(plane.visibility_room_id)
        # An anchor grants access to the stack, not to every floor's metadata.
        if anchor is not None and answer(anchor) and any(map(answer, rooms_by_plane[pk])):
            visible.add(pk)
    return visible


def visible_planes(queryset, *, viewer=None, staff=False):
    """A queryset suitable for list pagination, details, and API filtering."""
    if staff:
        return queryset
    from django.db.models import Q

    private = queryset.filter(visibility_room__isnull=False).select_related("visibility_room")
    allowed = [plane.pk for plane in private if is_plane_visible(plane, viewer=viewer)]
    return queryset.filter(Q(visibility_room__isnull=True) | Q(pk__in=allowed))


def filter_visible_tiles(tiles, *, staff, viewer=None):
    """Drop staff-only/secret-room tiles from *tiles* unless *staff*."""
    tiles = list(tiles)
    if staff:
        return tiles
    return [
        tile
        for tile in tiles
        if is_room_web_visible(tile.room, viewer) and is_plane_visible(tile.plane, viewer=viewer)
    ]
