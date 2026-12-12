# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The optional Maps boundary of Building property promotion."""

from importlib.util import find_spec

from django.apps import apps
from django.conf import settings
from evennia.utils.utils import class_from_module

from evennia_links.transactions import atomic_objects

GENERATED_DIRECTION_CATEGORY = "building_generated_direction"
MANAGED_INWARD = "in"
"""The fallback trigger Building keeps only on a room's sole interior entrance."""


def _maps_nesting():
    """Return True when the installed Maps offers the nesting and direction APIs."""
    return apps.is_installed("evennia_maps") and find_spec("evennia_maps.nesting") is not None


def direction_names(kind):
    """Return every trigger that means ``in`` or ``out`` in this game.

    Args:
        kind (str): ``"in"`` or ``"out"``.

    Returns:
        frozenset: The literal trigger, plus its Maps direction group's synonyms
            when Maps is installed. Without Maps, ``o`` belongs to ``out``, as
            Building's own departure aliases treat it.
    """
    names = {kind}
    if _maps_nesting():
        from evennia_maps.direction import lookup

        group = lookup(kind)
        if group is not None:
            names.update(group.names)
    elif kind == "out":
        names.add("o")
    return frozenset(names)


def maps_owns_inward(exit):
    """Return True when Maps would suppress a stored generated ``in`` on this exit.

    This mirrors Maps' own rule: a Maps exit whose endpoints lie in different
    mapped spaces, while ``in`` keeps its default direction.
    """
    if not _maps_nesting():
        return False
    from evennia_maps.direction import default_boundary_aliases
    from evennia_maps.nesting import positions_by_room
    from evennia_maps.typeclasses import MapsExitMixin

    if not isinstance(exit, MapsExitMixin) or MANAGED_INWARD not in default_boundary_aliases():
        return False
    source, target = exit.db_location_id, exit.db_destination_id
    spaces = positions_by_room({source, target}, include_archived=True)
    return bool(spaces.get(source) and spaces.get(target) and spaces[source] != spaces[target])


def property_boundary(anchor, entry, entrance_name):
    """Create the named doors and return the retained attachment intent, if any.

    The entrance carries no generated ``in``: reconcile_inward adds it once the
    room's set of interiors is known.
    """
    from .services import _exit

    spaces = None
    outbound = ("out", "o")
    if _maps_nesting():
        from evennia_maps.direction import default_boundary_aliases
        from evennia_maps.nesting import retained_space
        from evennia_maps.typeclasses import MapsExitMixin

        spaces = retained_space(anchor.pk, entry.pk)
        if spaces:
            exit_class = (
                getattr(settings, "BASE_EXIT_TYPECLASS", "evennia.objects.objects.DefaultExit")
                or settings.BASE_OBJECT_TYPECLASS
            )
            if isinstance(exit_class, str):
                exit_class = class_from_module(exit_class, settings.TYPECLASS_PATHS)
            if issubclass(exit_class, MapsExitMixin):
                defaults = default_boundary_aliases()
                outbound = tuple(alias for alias in outbound if alias not in defaults)
    entrance = _exit(anchor, entry, entrance_name)
    departure = _exit(
        entry,
        anchor,
        outward=True,
        aliases=("outside",),
        generated_aliases=outbound,
    )
    intent = (anchor.pk, entry.pk, spaces) if spaces else None
    return entrance, departure, intent


def attach_properties(properties):
    """Initialize all finalized Maps relationships before listeners see a Property."""
    initialized = [(property, intent) for property, intent in properties if intent is not None]
    if not initialized:
        return
    from evennia_maps.nesting import attach_retained_spaces

    from .models import Property

    attach_retained_spaces(intent for _, intent in initialized)
    ids = [property.pk for property, _ in initialized]
    Property.objects.filter(pk__in=ids).update(nesting_initialized=True)
    for property, _ in initialized:
        property.nesting_initialized = True


def refresh_property_anchors(anchor_ids):
    """Refresh cached sibling commands when an archived doorway leaves or rejoins."""
    if apps.is_installed("evennia_maps") and find_spec("evennia_maps.exit_commands") is not None:
        from evennia_maps.exit_commands import schedule_refresh

        schedule_refresh(anchor_ids, expand=False)


def reconcile_inward(anchor_ids):
    """Keep the generated ``in`` only on each room's sole live interior entrance.

    Call this after any change to the set of live interiors anchored in a room.
    The entrance keeps the managed ``in`` only when it is the room's single
    live Building interior, no other exit there answers ``in``, it declares no
    ``in`` of its own, and Maps would not suppress the stored token. Every
    other entrance of a property anchored in the room, archived ones
    included, loses it.

    Precondition: every room passed is already serialized by the caller (room
    row locked before any property lock), inside the caller's atomic_objects
    transaction. This function acquires no locks.

    Args:
        anchor_ids (iterable of int): Rooms whose interiors may have changed.

    Returns:
        list: The entrances whose managed ``in`` was added or removed.
    """
    from .doors import claims
    from .models import Property

    ids = sorted({pk for pk in anchor_ids if pk})
    if not ids:
        return []
    changed = []
    for room_id in ids:
        rows = list(
            Property.objects.filter(anchor_id=room_id)
            .exclude(entrance=None)
            .select_related("entrance")
            .order_by("pk")
        )
        live = [
            row for row in rows if row.state == "live" and row.entrance.db_location_id == room_id
        ]
        sole = live[0].entrance if len(live) == 1 else None
        if sole is not None and (
            any(MANAGED_INWARD in triggers for triggers in claims(room_id).values())
            or maps_owns_inward(sole)
        ):
            sole = None
        for row in rows:
            exit = row.entrance
            wanted = sole is not None and exit.pk == sole.pk
            if exit.aliases.has(MANAGED_INWARD, category=GENERATED_DIRECTION_CATEGORY) == wanted:
                continue
            if wanted:
                exit.aliases.add(MANAGED_INWARD, category=GENERATED_DIRECTION_CATEGORY)
            else:
                exit.aliases.remove(MANAGED_INWARD, category=GENERATED_DIRECTION_CATEGORY)
            changed.append(exit)
    for exit in changed:
        # Invalidate rather than rebuild: the next lookup rebuilds from the alias
        # cache, which atomic_objects restores if this transaction rolls back.
        if exit.cmdset.has_cmdset("ExitCmdSet", must_be_default=True):
            exit.cmdset.remove_default()
    refresh_property_anchors(ids)
    return changed


UPGRADE_MIGRATION = ("evennia_building", "0007_single_inward_trigger")


def reconcile_after_upgrade(sender, *, plan=None, using="default", **kwargs):
    """Re-evaluate every property room with the live rules once 0007 has run.

    Migration 0007 is frozen and Maps-free, so it sees only a literal ``in``.
    This post_migrate receiver applies what only live code can read: a game's
    Maps direction synonyms and Maps ownership. It runs only in the migrate
    run that applies 0007, so later migrations never rewrite aliases.
    """
    if not any(
        not backward and (migration.app_label, migration.name) == UPGRADE_MIGRATION
        for migration, backward in plan or ()
    ):
        return
    _reconcile_all()


@atomic_objects
def _reconcile_all():
    from .attachments import lock_rooms
    from .models import Property

    rooms = sorted(set(Property.objects.exclude(anchor=None).values_list("anchor_id", flat=True)))
    lock_rooms(rooms)
    return reconcile_inward(rooms)
