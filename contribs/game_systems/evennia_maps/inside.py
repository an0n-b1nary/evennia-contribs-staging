# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Activity inside a portal cell: what goes on in the places its doors lead into.

A tile whose room has an ``in`` portal (an exit into a nested plane, see
evennia_maps.nesting) carries an ``inside`` object in the live map's tile
feed: how many people are inside, whether a live scene or roleplay is
happening there now, and its live scenes and upcoming events, per interior
and for the whole cell. It is built in two steps around the one overlay
send the tile feed already makes:

1. ``interior_rooms()`` finds, for each cell, the coordinate spaces its
   ``in`` portals lead into and the rooms of every floor of those spaces
   that this viewer may see. Plane and room visibility go through the
   batch helpers (``permissions.visible_plane_ids`` and
   ``rooms_web_visible``), so a hidden floor or room never reaches the
   overlay providers at all.
2. The tile feed sends ``collect_tile_overlays`` once for its own rooms and
   all those interior rooms together; ``roll_up()`` then folds the
   interior rooms' answers into each cell's ``inside`` object.

Rules:

- Only ``in`` portals, one level deep: the target plane and the other
  floors of its stack. Portals out of an interior are never followed, and
  ``out`` or ``neutral`` portals add nothing.
- Maps decides how each overlay key rolls up (``ROLLED_UP_KEYS``):
  ``present`` becomes a count, never names; ``has_active_scene`` and
  ``rp_now`` are ORed and mark a room active (``active_present_count``
  counts the people in active rooms); ``active_scenes`` and
  ``upcoming_events`` are merged and deduped by ``id``. Every other key
  (recent activity, lore, region, hangout, anything unknown) stays with
  its own room.
- Several doors into one interior count it once. An interior is named
  ``via`` the destination of the first ``in`` portal on the cell that
  reaches it (the "Go to" label), never by its plane's name.
- Merged lists keep provider order: rooms are walked by space, floor
  elevation, then -y, x and room id, each room's list appended as the
  provider gave it, first occurrence of an ``id`` winning.
"""

from django.db.models import Q

from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.nesting import plane_space
from evennia_maps.permissions import rooms_web_visible, visible_plane_ids

ROLLED_UP_KEYS = ("present", "has_active_scene", "active_scenes", "rp_now", "upcoming_events")
"""The overlay keys that roll up onto a portal cell. Every other key stays with its room."""


def _empty_totals():
    return {
        "present_count": 0,
        "active_present_count": 0,
        "has_active_scene": False,
        "rp_now": False,
        "active_scenes": [],
        "upcoming_events": [],
    }


def empty_inside():
    """A fresh ``inside`` value for a cell with no ``in`` portal."""
    return {**_empty_totals(), "interiors": []}


def interior_rooms(portals, *, source_plane, staff, viewer=None):
    """
    The interiors each cell's ``in`` portals lead into, and their visible rooms.

    Maps' own queries are fixed whatever the number of portals or rooms:
    target planes, the floors of their spaces and those floors' tiles. The
    visibility checks (none for staff) go through the batch helpers: one
    call each with a ``.many`` batch form; under the default rule, per-room
    flag reads that are free once Evennia's attribute cache is warm; and
    one call per room for a rule without ``.many``.

    Args:
        portals (dict): ``portals_by_room()``'s answer for the plane drawn.
        source_plane (MapPlane): The plane being drawn.
        staff (bool): Whether the viewer is staff.
        viewer: The web character, or None.

    Returns:
        tuple: ``(targets_by_room, room_ids_by_space)``.
        ``targets_by_room`` maps a source room id to its distinct interiors
        in portal order, as ``(space_key, plane_id, via)`` tuples.
        ``room_ids_by_space`` maps each space key to the ids of its rooms on
        the floors this viewer may see, in roll-up order.
    """
    wanted = {}
    for room_id, found in portals.items():
        for portal in found:
            if portal.get("direction") == "in":
                wanted.setdefault(room_id, []).append(
                    (portal["plane_id"], portal["destination_name"])
                )
    if not wanted:
        return {}, {}
    target_ids = {plane_id for entries in wanted.values() for plane_id, _ in entries}
    targets = MapPlane.objects.filter(pk__in=target_ids, is_archived=False).only("id", "zstack")
    space_by_target = {plane.pk: plane_space(plane) for plane in targets}
    source_space = plane_space(source_plane)

    targets_by_room = {}
    for room_id, entries in wanted.items():
        seen = set()
        for plane_id, via in entries:
            space = space_by_target.get(plane_id)
            # A floor of the drawn plane's own stack is never a portal; kept
            # as a guard so a cell can never count its own space.
            if space is None or space == source_space or space in seen:
                continue
            seen.add(space)
            targets_by_room.setdefault(room_id, []).append((space, plane_id, via))
    spaces = {space for found in targets_by_room.values() for space, _, _ in found}
    if not spaces:
        return {}, {}

    stacks = {space.removeprefix("stack:") for space in spaces if space.startswith("stack:")}
    standalone = {
        int(space.removeprefix("plane:")) for space in spaces if space.startswith("plane:")
    }
    floors = list(
        MapPlane.objects.filter(
            Q(zstack__in=stacks) | Q(pk__in=standalone, zstack=""), is_archived=False
        ).select_related("visibility_room")
    )
    known = {}
    visible = visible_plane_ids(floors, viewer=viewer, staff=staff, known=known)
    floor_by_id = {floor.pk: floor for floor in floors if floor.pk in visible}
    if not floor_by_id:
        return targets_by_room, {}
    tiles = list(RoomTile.objects.filter(plane_id__in=floor_by_id).select_related("room"))
    if not staff:
        unknown = [tile.room for tile in tiles if tile.room_id not in known]
        if unknown:
            known.update(rooms_web_visible(unknown, viewer))
        tiles = [tile for tile in tiles if known.get(tile.room_id, False)]

    def order(tile):
        floor = floor_by_id[tile.plane_id]
        return (plane_space(floor), floor.elevation, -tile.y, tile.x, tile.room_id)

    room_ids_by_space = {}
    for tile in sorted(tiles, key=order):
        room_ids_by_space.setdefault(plane_space(floor_by_id[tile.plane_id]), []).append(
            tile.room_id
        )
    return targets_by_room, room_ids_by_space


def _room_value(overlays, key, room_id):
    by_room = overlays.get(key)
    return by_room.get(room_id) if isinstance(by_room, dict) else None


def _room_list(overlays, key, room_id):
    # A provider bug must not break the feed: a non-list counts as nothing.
    value = _room_value(overlays, key, room_id)
    return value if isinstance(value, list) else []


def _merge(into, items, seen):
    for item in items:
        if isinstance(item, dict) and item.get("id") not in seen:
            seen.add(item.get("id"))
            into.append(item)


def _space_totals(room_ids, overlays):
    totals = _empty_totals()
    seen = {"active_scenes": set(), "upcoming_events": set()}
    for room_id in room_ids:
        people = len(_room_list(overlays, "present", room_id))
        scene = bool(_room_value(overlays, "has_active_scene", room_id))
        rp_now = bool(_room_value(overlays, "rp_now", room_id))
        totals["present_count"] += people
        if scene or rp_now:
            totals["active_present_count"] += people
        totals["has_active_scene"] = totals["has_active_scene"] or scene
        totals["rp_now"] = totals["rp_now"] or rp_now
        for key in ("active_scenes", "upcoming_events"):
            _merge(totals[key], _room_list(overlays, key, room_id), seen[key])
    return totals


def roll_up(targets_by_room, room_ids_by_space, overlays):
    """
    Fold the interior rooms' overlay answers into each cell's ``inside``.

    Args:
        targets_by_room (dict): From ``interior_rooms()``.
        room_ids_by_space (dict): From ``interior_rooms()``.
        overlays (dict): ``collect_overlays()``'s answer, covering the
            interior rooms.

    Returns:
        dict: source room id -> ``inside`` dict (see ``empty_inside()``).
        Cells with no interior are absent.
    """
    by_space = {}
    result = {}
    for room_id, targets in targets_by_room.items():
        cell = empty_inside()
        seen_spaces = set()
        seen = {"active_scenes": set(), "upcoming_events": set()}
        for space, plane_id, via in targets:
            if space in seen_spaces:
                continue
            seen_spaces.add(space)
            if space not in by_space:
                by_space[space] = _space_totals(room_ids_by_space.get(space, []), overlays)
            totals = by_space[space]
            cell["interiors"].append(
                {
                    "plane_id": plane_id,
                    "via": via,
                    **totals,
                    "active_scenes": list(totals["active_scenes"]),
                    "upcoming_events": list(totals["upcoming_events"]),
                }
            )
            cell["present_count"] += totals["present_count"]
            cell["active_present_count"] += totals["active_present_count"]
            cell["has_active_scene"] = cell["has_active_scene"] or totals["has_active_scene"]
            cell["rp_now"] = cell["rp_now"] or totals["rp_now"]
            for key in ("active_scenes", "upcoming_events"):
                _merge(cell[key], totals[key], seen[key])
        result[room_id] = cell
    return result
