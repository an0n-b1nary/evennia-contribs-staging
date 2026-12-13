# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reference-game composition for private map previews, before projects exist."""

from django.apps import apps

from evennia_maps.permissions import room_attr_values


def _host_rule(room, viewer=None):
    """The game's own rule, for rooms Building doesn't manage."""
    room_types = room_attr_values(room, "room_type")
    teleport_rules = room_attr_values(room, "allow_teleport")
    if "staff" in room_types:
        return False
    if "secret" in teleport_rules and "ooc" in room_types:
        return bool(viewer and room.access(viewer, "control"))
    return "secret" not in teleport_rules


def room_visible(room, viewer=None):
    managed = None
    if apps.is_installed("evennia_building"):
        from evennia_building.visibility import room_visibility

        managed = room_visibility(room, viewer)
    if managed is not None:
        return managed
    return _host_rule(room, viewer)


def room_visible_many(rooms, viewer=None):
    """``room_visible`` for many rooms at once: ``{room.pk: bool}``.

    Building's batch form answers its managed rooms in a fixed number of
    queries; every room it leaves to the host (``None``) gets the host rule.
    Maps finds this as ``room_visible.many`` (Regions ignores it).
    """
    rooms = [room for room in rooms if room is not None]
    managed = {}
    if apps.is_installed("evennia_building"):
        from evennia_building.visibility import room_visibility_many

        managed = room_visibility_many(rooms, viewer)
    answers = {}
    for room in rooms:
        answer = managed.get(room.pk)
        answers[room.pk] = answer if answer is not None else _host_rule(room, viewer)
    return answers


room_visible.many = room_visible_many


def last_played(character):
    """Existing host puppet/unpuppet timestamp; another alt's login is irrelevant."""
    return character.attributes.get("sandbox_last_seen") if character else None
