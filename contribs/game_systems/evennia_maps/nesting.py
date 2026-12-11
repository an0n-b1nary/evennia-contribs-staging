# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The immediate parent of each standalone plane or aligned stack."""

from django.core.exceptions import ValidationError
from django.db import connections, transaction
from django.db.models import F

from evennia_maps.models import MapPlane, RoomTile, SpaceGraphLock, SpaceNesting

GENERATED_DIRECTION_CATEGORY = "building_generated_direction"


def space_key(plane_id, zstack):
    """Encode a standalone plane ID or exact aligned-stack label."""
    return f"stack:{zstack}" if zstack else f"plane:{plane_id}"


def plane_space(plane):
    """Return a plane's coordinate-space key, shared by its aligned floors."""
    return space_key(plane.pk, plane.zstack)


def positions_by_room(room_ids, *, tile_model=RoomTile, using="default", include_archived=False):
    """Find the active coordinate spaces occupied by the given rooms."""
    rows = (
        tile_model.objects.using(using)
        .filter(room_id__in=room_ids)
        .values_list("room_id", "plane_id", "plane__zstack", "plane__is_archived")
    )
    return {
        room: space_key(plane, stack)
        for room, plane, stack, archived in rows
        if include_archived or not archived
    }


def parents_for(spaces):
    """Read active immediate edges between the supplied coordinate spaces."""
    keys = {key for key in spaces if key is not None}
    return (
        dict(
            SpaceNesting.objects.filter(
                child__in=keys, parent__isnull=False, parent_retired=False
            ).values_list("child", "parent")
        )
        if len(keys) > 1
        else {}
    )


def portal_direction(source, destination, parents):
    """Classify a passage between spaces as inward, outward, or neutral."""
    if source is None or destination is None or source == destination:
        return "neutral"
    if parents.get(destination) == source:
        return "in"
    if parents.get(source) == destination:
        return "out"
    return "neutral"


def acquire_graph(*, using="default", lock_model=SpaceGraphLock):
    """Take the shared lock inside an open transaction, before any graph read."""
    locks = lock_model.objects.using(using)
    if connections[using].vendor == "sqlite":
        if not locks.filter(pk=1).update(id=F("id")):
            # A migrated database has this row. Django flush can remove it.
            locks.get_or_create(pk=1)
    else:
        locks.get_or_create(pk=1)
        locks.select_for_update().get(pk=1)


def validate_edge(child, parent, parents):
    """Reject an edge that would close a cycle or enter a corrupt parent chain."""
    seen = {child}
    while parent is not None:
        if parent in seen:
            raise ValidationError("That nesting would create a cycle.")
        seen.add(parent)
        parent = parents.get(parent)


def _space_planes(key, using):
    kind, value = key.split(":", 1)
    lookup = {"zstack": value} if kind == "stack" else {"pk": value, "zstack": ""}
    return MapPlane.all_objects.using(using).filter(**lookup)


def refresh_spaces(spaces, *, using="default"):
    """Schedule rebuilt exit commands around every floor of each space."""
    from evennia_maps import exit_commands

    if not exit_commands.MIXIN_IN_USE:
        return
    ids = set()
    for key in spaces:
        ids.update(
            RoomTile.objects.using(using)
            .filter(plane__in=_space_planes(key, using))
            .values_list("room_id", flat=True)
        )
    exit_commands.schedule_refresh(ids, using=using)


def retire_space(key, *, using):
    """Retire the last floor's space under the graph lock."""
    if _space_planes(key, using).exists():
        return
    rows = SpaceNesting.objects.using(using)
    rows.filter(child=key).delete()
    inbound = rows.filter(parent=key, parent_retired=False)
    children = list(inbound.values_list("child", flat=True))
    inbound.update(parent_retired=True)
    refresh_spaces(children, using=using)


def _active_parents(rows):
    return dict(
        rows.filter(parent__isnull=False, parent_retired=False).values_list("child", "parent")
    )


def set_nesting(plane, anchor=None):
    """Set, replace, or explicitly clear a space's parent from a staff command."""
    from evennia.objects.objects import DefaultRoom

    if anchor is not None and not isinstance(anchor, DefaultRoom):
        raise ValidationError("The anchor must be a mapped room.")
    using = plane._state.db or "default"
    rows = SpaceNesting.objects.using(using)
    with transaction.atomic(using=using):
        acquire_graph(using=using)
        current = MapPlane.objects.using(using).filter(pk=plane.pk, is_archived=False).first()
        if current is None:
            raise ValidationError("The child plane is missing or archived.")
        child = plane_space(current)
        old = rows.filter(child=child).first()
        if anchor is None:
            parent, anchor_id = None, None
        else:
            anchor_id = anchor.pk
            parent = positions_by_room([anchor_id], using=using).get(anchor_id)
            if parent is None:
                raise ValidationError("The anchor must be a room on a non-archived plane.")
            validate_edge(child, parent, _active_parents(rows))
        if old and (old.parent, old.anchor_room_id, old.parent_retired) == (
            parent,
            anchor_id,
            False,
        ):
            return False
        rows.update_or_create(
            child=child,
            defaults={"parent": parent, "anchor_room_id": anchor_id, "parent_retired": False},
        )
        if parent or (old and old.parent and not old.parent_retired):
            refresh_spaces({child}, using=using)
    return True


def retained_space(anchor_id, entry_id):
    """Return the expected child and parent of a retained property, if mapped."""
    room_ids = {anchor_id, entry_id}
    spaces = positions_by_room(room_ids)
    child, parent = spaces.get(entry_id), spaces.get(anchor_id)
    if child and parent:
        return (child, parent) if child != parent else None
    placed = positions_by_room(room_ids, include_archived=True)
    if len(placed) == 2 and placed[anchor_id] != placed[entry_id]:
        raise ValidationError("A retained property's child and parent planes must be active.")
    return None


def attach_retained_spaces(intents):
    """Attach finalized (anchor id, entry id, expected spaces) promotion intents."""
    intents = list(intents)
    if not intents:
        return
    with transaction.atomic():
        acquire_graph()
        endpoints = positions_by_room(
            {room for anchor, entry, _ in intents for room in (anchor, entry)}
        )
        rows = SpaceNesting.objects.all()
        parents = _active_parents(rows)
        changed = set()
        for anchor, entry, expected in intents:
            child, parent = endpoints.get(entry), endpoints.get(anchor)
            if (child, parent) != expected:
                raise ValidationError(
                    "The retained property's map placement changed. Request a fresh preview."
                )
            validate_edge(child, parent, parents)
            old = rows.filter(child=child).first()
            if old:
                if (old.parent, old.anchor_room_id, old.parent_retired) != (parent, anchor, False):
                    raise ValidationError(
                        "The retained space already has a different nesting configuration."
                    )
                continue
            rows.create(child=child, parent=parent, anchor_room_id=anchor)
            parents[child] = parent
            changed.add(child)
        refresh_spaces(changed)


def plane_deleted(sender, instance, using, **kwargs):
    """Retire a coordinate space when its final plane is deleted."""
    # The collector has already deleted the plane's rows in this transaction.
    acquire_graph(using=using)
    retire_space(plane_space(instance), using=using)
