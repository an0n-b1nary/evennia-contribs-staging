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

Exit tags (room_exit_tags / exit_tag) label an exit for the room's exit
list. First match wins:

1. declared: the exit's key or an alias is a direction name;
2. map: the exit's two rooms are neighbours on the map (one cell apart on
   one plane, or the same x/y one floor apart in one stack), the exit has
   the default view lock, its destination is not a staff or secret room,
   and no other exit in the room fits or declares that direction;
3. alias: the exit's shortest alias, upper-cased, if it is no longer than
   MAPS_EXIT_TAG_MAX_LENGTH;
4. no tag.

A map tag never moves or places a room: layout reads declared directions
only, through resolve().
"""

import contextlib
from collections import Counter
from contextvars import ContextVar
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
# In and out can be declared or inferred from an immediate nesting edge.
# They have no layout offset.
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


def default_boundary_aliases():
    """Return reserved Building aliases that still have their default directions."""
    effective = get_directions()
    return {
        name for name in ("in", "out", "o") if effective[name] == DEFAULT_DIRECTION_OFFSETS[name]
    }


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


def _name_index(groups):
    index = {}
    for group in groups:
        for name in group.names:
            index.setdefault(name, group)
    return index


def _alias_pairs(exit_obj, positions=None):
    from evennia_maps.nesting import GENERATED_DIRECTION_CATEGORY
    from evennia_maps.typeclasses import MapsExitMixin

    try:
        pairs = exit_obj.aliases.all(return_key_and_category=True)
    except AttributeError:
        return []
    if not isinstance(exit_obj, MapsExitMixin) or not any(
        category == GENERATED_DIRECTION_CATEGORY for _, category in pairs
    ):
        return pairs
    generated = default_boundary_aliases()
    if not any(
        category == GENERATED_DIRECTION_CATEGORY and alias in generated for alias, category in pairs
    ):
        return pairs
    source, destination = exit_obj.db_location_id, exit_obj.db_destination_id
    if positions is None:
        positions = tile_positions({source, destination})
    source_key, dest_key = (
        _position_space(positions.get(source), include_archived=True),
        _position_space(positions.get(destination), include_archived=True),
    )
    if not source_key or not dest_key or source_key == dest_key:
        return pairs
    return [
        (alias, category)
        for alias, category in pairs
        if category != GENERATED_DIRECTION_CATEGORY or alias not in generated
    ]


def _exit_names(exit_obj, positions=None):
    return [exit_obj.key, *(alias for alias, _ in _alias_pairs(exit_obj, positions))]


def _declared_from(names, index):
    found = [index.get(str(name).strip().lower()) for name in names if name]
    found = [group for group in found if group is not None]
    for group in found:
        if group.is_layout:
            return group
    return found[0] if found else None


def declared_portal_kinds(exit_obj, positions):
    """Return all explicitly declared in/out kinds, including secondary groups."""
    index = _name_index(directions())
    return {
        group.kind
        for name in _exit_names(exit_obj, positions)
        if (group := index.get(str(name).strip().lower())) and group.kind in NO_OFFSET_KINDS
    }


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
    return _declared_from(names, _name_index(directions()))


def declared(exit_obj):
    """
    Return the direction an exit declares by its key or one of its aliases.

    Args:
        exit_obj: An Evennia Exit (or Exit-like) object with .key and
            .aliases.all().

    Returns:
        Direction or None: The declared group (in/out included), or None.
    """
    return declared_from_names(_exit_names(exit_obj))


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


# ---------------------------------------------------------------------------
# Exit tags
# ---------------------------------------------------------------------------

DEFAULT_EXIT_TAG_FORMAT = "|y<{tag}>|n {name}"
"""MAPS_EXIT_TAG_FORMAT default: the tag in yellow, then the exit's name."""

DEFAULT_EXIT_TAG_MAX_LENGTH = 6
"""MAPS_EXIT_TAG_MAX_LENGTH default: the longest alias shown as a tag."""

SOURCE_DECLARED = "declared"
SOURCE_MAP = "map"
SOURCE_ALIAS = "alias"

_PUBLIC_VIEW_LOCKS = frozenset({"view:all()", "view:true()"})
_PUBLIC_SEARCH_LOCKS = frozenset({"", "search:all()", "search:true()"})
_PLURAL_KEY_CATEGORY = "plural_key"

_TAG_MEMO = ContextVar("evennia_maps_tag_memo", default=None)


@dataclass(frozen=True)
class ExitTag:
    """The tag an exit lists with.

    Attributes:
        label: The text in the brackets, such as ``"N"`` or ``"LADDER"``.
        source: ``"declared"``, ``"map"`` or ``"alias"``.
        direction: The direction group for a declared or map tag; None for
            an alias tag.
    """

    label: str
    source: str
    direction: Direction | None = None

    @property
    def triggers(self):
        """tuple: Direction names the tag adds as triggers (synonyms included)."""
        return self.direction.names if self.direction is not None else ()


def tag_format():
    """Return MAPS_EXIT_TAG_FORMAT, a str.format template with {tag} and {name}."""
    return getattr(settings, "MAPS_EXIT_TAG_FORMAT", None) or DEFAULT_EXIT_TAG_FORMAT


def tag_max_length():
    """Return MAPS_EXIT_TAG_MAX_LENGTH, the longest alias shown as a tag."""
    value = getattr(settings, "MAPS_EXIT_TAG_MAX_LENGTH", None)
    return DEFAULT_EXIT_TAG_MAX_LENGTH if value is None else int(value)


def _lock(exit_obj, access_type):
    return "".join(exit_obj.locks.get(access_type).split()).lower()


def is_public_exit(exit_obj):
    """
    Return True if an exit has the default view lock, so everyone sees it.

    Only such an exit may take a direction from the map: a hidden passage
    must not answer ``north`` for a player who was never shown it. A
    missing view lock is not public (Evennia hides an object with no view
    lock from everyone but superusers); a missing search lock is.

    Args:
        exit_obj: An Evennia exit.

    Returns:
        bool: True for ``view:all()`` / ``view:true()`` with an empty,
            ``search:all()`` or ``search:true()`` search lock, whitespace
            and case ignored.
    """
    try:
        return (
            _lock(exit_obj, "view") in _PUBLIC_VIEW_LOCKS
            and _lock(exit_obj, "search") in _PUBLIC_SEARCH_LOCKS
        )
    except AttributeError:
        return False


def is_public_lock_storage(lock_storage):
    """
    is_public_exit() for a raw ``db_lock_storage`` string, without loading the exit.

    Args:
        lock_storage (str): An object's stored lockstring, such as
            ``"view:all();traverse:all()"``.

    Returns:
        bool: The same answer is_public_exit() gives for that lockstring.
    """
    locks = {}
    for part in (lock_storage or "").split(";"):
        access_type, sep, _ = part.partition(":")
        if sep:
            locks[access_type.strip()] = "".join(part.split()).lower()
    return (
        locks.get("view", "") in _PUBLIC_VIEW_LOCKS
        and locks.get("search", "") in _PUBLIC_SEARCH_LOCKS
    )


def destination_hidden(exit_obj):
    """
    Return True if an exit leads to a room hidden from every player.

    A map tag on such an exit would tell players where a staff or secret
    room lies (D31). "Hidden" here is the map's built-in rule only
    (``room_type == "staff"`` or ``allow_teleport == "secret"``), never a
    game's ``MAPS_ROOM_VISIBILITY`` override: those rules can hide rooms per
    viewer (Building's private floor plans), and a home's own doors should
    still take their directions from the map (D34). Static and with no
    viewer, so triggers stay the same for everyone; once a room's
    attributes are cached it costs no queries. Fails closed: a check that
    raises hides.

    Args:
        exit_obj: An Evennia exit with a destination.

    Returns:
        bool: True when the destination is missing or is a staff or secret
            room.
    """
    from evennia_maps.permissions import _default_room_visible

    try:
        destination = exit_obj.destination
        return destination is None or not _default_room_visible(destination)
    except Exception:
        return True


@contextlib.contextmanager
def tag_memo(seed=None):
    """
    Memoise room_exit_tags() per room for the duration of the block.

    Used where many rooms' tags are computed in one go (a refresh after a
    move) or one room's tags are needed twice (a look that also heals
    stale triggers). Nested blocks share the outer memo.

    Args:
        seed (dict, optional): ``{room_id: tags}`` already computed.

    Yields:
        dict: The memo, room_id -> tags.
    """
    memo = _TAG_MEMO.get()
    if memo is not None:
        memo.update(seed or {})
        yield memo
        return
    memo = dict(seed or {})
    token = _TAG_MEMO.set(memo)
    try:
        yield memo
    finally:
        _TAG_MEMO.reset(token)


def room_exits(room):
    """
    Return every exit in a room: exit typeclasses and anything with a destination.

    Args:
        room: An Evennia room.

    Returns:
        list: Exits, each once, exits without a destination included.
    """
    found = {}
    for exit_obj in (*room.contents_get(content_type="exit"), *room.exits):
        found.setdefault(exit_obj.id, exit_obj)
    return list(found.values())


def tile_positions(room_ids, *, include_archived_flag=False):
    """
    Return the map position of each placed room, in one query.

    Args:
        room_ids (iterable of int): Room ids; None entries are ignored.
        include_archived_flag: Append the plane archive flag to each position.

    Returns:
        dict: room_id -> (plane_id, x, y, zstack, elevation) for placed rooms.
    """
    from evennia_maps.models import RoomTile

    ids = {room_id for room_id in room_ids if room_id is not None}
    if not ids:
        return {}
    rows = RoomTile.objects.filter(room_id__in=ids).values_list(
        "room_id", "plane_id", "x", "y", "plane__zstack", "plane__elevation", "plane__is_archived"
    )
    return {
        room: (plane, x, y, stack or "", level, archived)
        if include_archived_flag
        else (plane, x, y, stack or "", level)
        for room, plane, x, y, stack, level, archived in rows
    }


def _position_space(position, *, include_archived=False):
    from evennia_maps.nesting import space_key

    if position is None or (len(position) > 5 and position[5] and not include_archived):
        return None
    return space_key(position[0], position[3])


def position_parents(positions):
    """Load the graph edges linking the active coordinate spaces in positions."""
    from evennia_maps.nesting import parents_for

    return parents_for(_position_space(position) for position in positions.values())


def structural_direction(source, destination, positions, parents):
    """Classify an exit by its direct relationship between placed rooms."""
    from evennia_maps.nesting import portal_direction

    return portal_direction(
        _position_space(positions.get(source)),
        _position_space(positions.get(destination)),
        parents,
    )


def _fit(exit_obj, room_id, positions, by_value):
    destination_id = exit_obj.db_destination_id
    if destination_id is None:
        return None
    source = positions.get(room_id)
    target = positions.get(destination_id)
    if source is None or target is None:
        return None
    if source[0] == target[0]:
        dx, dy = target[1] - source[1], target[2] - source[2]
        if max(abs(dx), abs(dy)) == 1:
            return by_value.get((dx, dy, 0, "planar"))
        return None
    # A standalone plane (blank zstack) has no floors, as in
    # placement.resolve_stacked_plane().
    if source[3] and source[3] == target[3] and source[1:3] == target[1:3]:
        d_elevation = target[4] - source[4]
        if d_elevation in (1, -1):
            return by_value.get((0, 0, d_elevation, "vertical"))
    return None


def tag_aliases(exit_obj, positions=None):
    """
    Return an exit's aliases that are short enough to be its tag.

    Plural-key aliases (Evennia's generated plurals) are left out.

    Args:
        exit_obj: An Evennia exit.

    Returns:
        list[str]: Aliases of at most MAPS_EXIT_TAG_MAX_LENGTH characters,
            shortest first, ties alphabetical.
    """
    limit = tag_max_length()
    pairs = _alias_pairs(exit_obj, positions)
    names = {
        str(alias).strip()
        for alias, category in pairs
        if category != _PLURAL_KEY_CATEGORY and str(alias).strip()
    }
    return sorted((n for n in names if len(n) <= limit), key=lambda n: (len(n), n.casefold(), n))


def _alias_tag(exit_obj, positions=None):
    aliases = tag_aliases(exit_obj, positions)
    if not aliases:
        return None
    return ExitTag(label=aliases[0].upper(), source=SOURCE_ALIAS)


def room_exit_tags(room, *, exits=None, positions=None, parents=None):
    """
    Return the tag of every exit in a room.

    The tags depend on the room's exits as a set (a direction is inferred
    only when exactly one exit fits it, D10), so they are computed per room.
    Costs one RoomTile query, or none inside tag_memo() once the room is
    memoised or when ``positions`` is passed.

    Args:
        room: An Evennia room.
        exits (list, optional): The room's exits; defaults to room_exits().
            Passing a list bypasses the memo.
        positions (dict, optional): tile_positions() output covering the
            room and its exits' destinations.

    Returns:
        dict: exit id -> ExitTag or None, for every exit considered.
    """
    memo = _TAG_MEMO.get()
    use_memo = memo is not None and exits is None
    if use_memo and room.id in memo:
        return memo[room.id]

    exits = room_exits(room) if exits is None else list(exits)
    if positions is None:
        positions = tile_positions(
            {room.id, *(e.db_destination_id for e in exits)}, include_archived_flag=True
        )
    groups = directions()
    index = _name_index(groups)
    by_value = {}
    for group in groups:
        by_value.setdefault(group.value, group)

    if parents is None:
        parents = position_parents(positions)
    names = {e.id: _exit_names(e, positions) for e in exits}
    declared_by_id = {e.id: _declared_from(names[e.id], index) for e in exits}
    by_kind = {kind: by_value.get((0, 0, 0, kind)) for kind in NO_OFFSET_KINDS}
    structural = {
        e.id: by_kind.get(structural_direction(room.id, e.db_destination_id, positions, parents))
        for e in exits
    }
    structural_counts = Counter(structural.values())
    trigger_claims = Counter()
    for exit_id, values in names.items():
        owned = {str(name).strip().lower() for name in values if name}
        if group := declared_by_id[exit_id]:
            owned.update(group.names)
        trigger_claims.update(owned)
    fit_by_id = {
        e.id: None if declared_by_id[e.id] else _fit(e, room.id, positions, by_value) for e in exits
    }
    # Every exit claims at most one direction: the one it declares, else
    # the one the map gives it. Hidden exits count too (D10, D24).
    claims = Counter(declared_by_id[e.id] or fit_by_id[e.id] for e in exits)
    claims.pop(None, None)

    tags = {}
    for exit_obj in exits:
        group = declared_by_id[exit_obj.id]
        if group is not None:
            tags[exit_obj.id] = ExitTag(group.label, SOURCE_DECLARED, group)
            continue
        group = fit_by_id[exit_obj.id]
        inferred = structural[exit_obj.id]
        if (
            inferred is not None
            and structural_counts[inferred] == 1
            and not any(trigger_claims[name] for name in inferred.names)
        ):
            group = inferred
        # A secret exit, or one into a hidden room, still claims its direction
        # above (D10, D24, D31); it just never shows or answers to it.
        if (
            group is not None
            and (group is inferred or claims[group] == 1)
            and is_public_exit(exit_obj)
            and not destination_hidden(exit_obj)
        ):
            tags[exit_obj.id] = ExitTag(group.label, SOURCE_MAP, group)
            continue
        tags[exit_obj.id] = _alias_tag(exit_obj, positions)

    if use_memo:
        memo[room.id] = tags
    return tags


def exit_tag(exit_obj):
    """
    Return one exit's tag.

    Args:
        exit_obj: An Evennia exit.

    Returns:
        ExitTag or None: Computed with the exit's room (room_exit_tags());
            an exit with no location can only have a declared or alias tag.
    """
    room = exit_obj.location
    if room is not None:
        tags = room_exit_tags(room)
        if exit_obj.id in tags:
            return tags[exit_obj.id]
    group = declared(exit_obj)
    if group is not None:
        return ExitTag(group.label, SOURCE_DECLARED, group)
    return _alias_tag(exit_obj)


def exit_triggers(exit_obj, tag):
    """
    Return the aliases an exit's command answers to, besides its key.

    Args:
        exit_obj: An Evennia exit.
        tag (ExitTag or None): The exit's tag.

    Returns:
        list[str]: The stored aliases, then the tag's direction names
            (synonyms and any inferred direction), lower-cased, each once,
            without the key.
    """
    key = (exit_obj.db_key or "").strip().lower()
    aliases = [alias for alias, _ in _alias_pairs(exit_obj)]
    triggers = []
    for name in (*aliases, *(tag.triggers if tag is not None else ())):
        name = str(name).strip().lower()
        if name and name != key and name not in triggers:
            triggers.append(name)
    return triggers


def format_tagged_name(name, tag, *, key):
    """
    Return an exit's display name with its tag.

    Args:
        name (str): The exit's display name.
        tag (ExitTag or None): The exit's tag.
        key (str): The exit's key. An exit keyed by a name of its own
            direction (``north``) shows as the tag alone (``<N>``).

    Returns:
        str: The name formatted with MAPS_EXIT_TAG_FORMAT, or unchanged
            when there is no tag.
    """
    if tag is None:
        return name
    fmt = tag_format()
    if tag.direction is not None and (key or "").strip().casefold() in tag.direction.names:
        return fmt.format(tag=tag.label, name="").strip()
    return fmt.format(tag=tag.label, name=name)


def tag_prefixes(exit_obj):
    """
    Return every tag as it would print, for spotting names that begin with one.

    Args:
        exit_obj: An Evennia exit; its short aliases add their tags.

    Returns:
        list[str]: ANSI-free formatted tags such as ``"<N>"``, each once.
    """
    from evennia.utils.ansi import strip_ansi

    fmt = tag_format()
    labels = [group.label for group in directions()]
    labels.extend(alias.upper() for alias in tag_aliases(exit_obj))
    prefixes = []
    for label in labels:
        prefix = strip_ansi(fmt.format(tag=label, name="")).strip()
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes
