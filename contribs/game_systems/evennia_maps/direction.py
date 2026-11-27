# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Canonical direction vocabulary for the map's auto-layout and exit tags.

Only exits whose key or aliases match a canonical *layout* direction
participate in layout (auto-placement, +map/reflow, derive-on-render).
Free-form/flavor exits are ignored by layout entirely — this is the minimum
discipline that makes an auto-growing tile grid possible without banning
creative exits.

The table also carries ``in``, ``out`` and ``o``: directions with no offset.
They give an exit a tag and its synonym triggers but never reach layout —
get_offsets() and resolve() return layout kinds only, so layout.py,
placement.py and transplant.py never see them.

The table is settings-overridable: a game may add or replace entries via
settings.MAPS_DIRECTION_OFFSETS, merged over the module default.
"""

import contextlib
from dataclasses import dataclass

from django.conf import settings

LAYOUT_KINDS = frozenset({"planar", "vertical"})
"""Kinds that move rooms on the grid; the only ones get_offsets() returns."""

NO_OFFSET_KINDS = frozenset({"in", "out"})
"""Kinds that tag and trigger an exit but never affect layout."""

# key: (dx, dy, d_elevation, kind)  kind in LAYOUT_KINDS | NO_OFFSET_KINDS
#
# Both the abbreviation and the full name are registered for every direction.
# Evennia's @tunnel makes the full name the exit key and the abbreviation an
# alias ("north" + "n"), but a plain `dig north=New Room` creates the full
# name with no alias at all — so registering abbreviations only would leave
# the single most common build path invisible to the map.
#
# in/out have no offset. They are declared-only: an exit named or aliased
# in/out/o is tagged IN or OUT and gets the synonym triggers, but the
# direction is never inferred from the map and never moves or places a room.
# Whether a cell is a portal is still decided purely by geometry (the
# destination tile lies on another coordinate space).
DEFAULT_DIRECTION_OFFSETS = {
    "n": (0, 1, 0, "planar"),
    "north": (0, 1, 0, "planar"),
    "s": (0, -1, 0, "planar"),
    "south": (0, -1, 0, "planar"),
    "e": (1, 0, 0, "planar"),
    "east": (1, 0, 0, "planar"),
    "w": (-1, 0, 0, "planar"),
    "west": (-1, 0, 0, "planar"),
    "ne": (1, 1, 0, "planar"),
    "northeast": (1, 1, 0, "planar"),
    "nw": (-1, 1, 0, "planar"),
    "northwest": (-1, 1, 0, "planar"),
    "se": (1, -1, 0, "planar"),
    "southeast": (1, -1, 0, "planar"),
    "sw": (-1, -1, 0, "planar"),
    "southwest": (-1, -1, 0, "planar"),
    "u": (0, 0, 1, "vertical"),
    "up": (0, 0, 1, "vertical"),
    "d": (0, 0, -1, "vertical"),
    "down": (0, 0, -1, "vertical"),
    "in": (0, 0, 0, "in"),
    "out": (0, 0, 0, "out"),
    "o": (0, 0, 0, "out"),
}

DIRECTION_LABELS = {
    (0, 1, 0, "planar"): "N",
    (1, 1, 0, "planar"): "NE",
    (1, 0, 0, "planar"): "E",
    (1, -1, 0, "planar"): "SE",
    (0, -1, 0, "planar"): "S",
    (-1, -1, 0, "planar"): "SW",
    (-1, 0, 0, "planar"): "W",
    (-1, 1, 0, "planar"): "NW",
    (0, 0, 1, "vertical"): "UP",
    (0, 0, -1, "vertical"): "DOWN",
    (0, 0, 0, "in"): "IN",
    (0, 0, 0, "out"): "OUT",
}
"""Tag label per direction value. Insertion order is the compass order exits list in."""

COMPASS_ORDER = tuple(DIRECTION_LABELS.values())
"""N NE E SE S SW W NW UP DOWN IN OUT."""


@dataclass(frozen=True)
class Direction:
    """One direction group: every table name that shares a value.

    Attributes:
        label: Tag label, such as ``"N"`` or ``"OUT"``.
        names: The group's names (its synonyms), shortest first.
        offset: ``(dx, dy, d_elevation)``; ``(0, 0, 0)`` for in/out.
        kind: ``"planar"``, ``"vertical"``, ``"in"``, ``"out"`` or a
            game-defined kind from MAPS_DIRECTION_OFFSETS.
    """

    label: str
    names: tuple
    offset: tuple
    kind: str

    @property
    def is_layout(self):
        """bool: True when this direction moves rooms on the grid."""
        return self.kind in LAYOUT_KINDS

    @property
    def value(self):
        """tuple: The table value, ``(dx, dy, d_elevation, kind)``."""
        return (*self.offset, self.kind)


def get_directions():
    """
    Return the full effective direction table, every kind included.

    Merges settings.MAPS_DIRECTION_OFFSETS (if any) over
    DEFAULT_DIRECTION_OFFSETS. Keys are lower-cased names; values are
    ``(dx, dy, d_elevation, kind)`` tuples.

    Returns:
        dict: name -> value, including no-offset kinds such as in/out.
    """
    table = {}
    merged = dict(DEFAULT_DIRECTION_OFFSETS)
    merged.update(getattr(settings, "MAPS_DIRECTION_OFFSETS", {}) or {})
    for name, value in merged.items():
        table[str(name).strip().lower()] = tuple(value)
    return table


def get_offsets():
    """
    Return the effective layout direction-offset registry.

    Merges settings.MAPS_DIRECTION_OFFSETS (if any) over
    DEFAULT_DIRECTION_OFFSETS, so a game can add or override individual
    directions without redeclaring the whole table, then keeps only the
    layout kinds (LAYOUT_KINDS). in/out and any other no-offset kind are
    left out, so nothing that lays out rooms ever sees them.

    Returns:
        dict: name -> (dx, dy, d_elevation, kind) for layout kinds only.
    """
    return {name: value for name, value in get_directions().items() if value[3] in LAYOUT_KINDS}


def directions():
    """
    Return the direction groups of the effective table.

    Names sharing one value are synonyms of one group (``n``/``north``,
    ``o``/``out``). A group's label comes from DIRECTION_LABELS, or is its
    longest name upper-cased for a game-defined value.

    Returns:
        list[Direction]: The 12 canonical groups in compass order (those the
            table still has), then any other groups ordered by label.
    """
    groups = {}
    for name, value in get_directions().items():
        groups.setdefault(value, []).append(name)
    result = []
    for value, names in groups.items():
        names = tuple(sorted(names, key=lambda n: (len(n), n)))
        label = DIRECTION_LABELS.get(value) or names[-1].upper()
        result.append(Direction(label=label, names=names, offset=value[:3], kind=value[3]))

    def order(group):
        if group.value in DIRECTION_LABELS:
            return (0, COMPASS_ORDER.index(group.label), "")
        return (1, 0, group.label)

    return sorted(result, key=order)


def lookup(name):
    """
    Return the direction group a name belongs to, of any kind.

    Args:
        name (str): A direction name, matched case-insensitively after
            stripping whitespace.

    Returns:
        Direction or None: The group, or None if the name is no direction.
    """
    if not name:
        return None
    wanted = str(name).strip().lower()
    for group in directions():
        if wanted in group.names:
            return group
    return None


def declared_from_names(names):
    """
    Return the direction a list of exit names declares.

    The first name matching a layout direction wins; failing that, the first
    matching a no-offset direction (in/out). Layout wins so the declared
    direction always agrees with what resolve() lays out.

    Args:
        names (iterable of str): An exit's key, then its aliases.

    Returns:
        Direction or None: The declared group, or None.
    """
    groups = directions()
    index = {}
    for group in groups:
        for name in group.names:
            index.setdefault(name, group)
    found = [index.get(str(n).strip().lower()) for n in names if n]
    found = [group for group in found if group is not None]
    for group in found:
        if group.is_layout:
            return group
    return found[0] if found else None


def declared(exit_obj):
    """
    Return the direction an exit declares by its key or one of its aliases.

    Args:
        exit_obj: An Evennia Exit (or Exit-like) object with .key and
            .aliases.all().

    Returns:
        Direction or None: The declared group (in/out included), or None.
    """
    names = [exit_obj.key]
    with contextlib.suppress(AttributeError):
        names.extend(exit_obj.aliases.all())
    return declared_from_names(names)


def resolve(exit_obj):
    """
    Resolve an Evennia Exit object to a canonical direction offset.

    Matches the exit's db_key and aliases, case-insensitively, against the
    effective direction-offset registry.

    Args:
        exit_obj: An Evennia Exit (or Exit-like) object with .key and
            .aliases.all().

    Returns:
        tuple: (dx, dy, d_elevation, kind) if the exit matches a canonical
            layout direction, else None (free-form and in/out exits are
            ignored by layout).
    """
    offsets = get_offsets()

    candidates = [exit_obj.key]
    with contextlib.suppress(AttributeError):
        candidates.extend(exit_obj.aliases.all())

    for candidate in candidates:
        if not candidate:
            continue
        offset = offsets.get(candidate.strip().lower())
        if offset is not None:
            return offset
    return None
