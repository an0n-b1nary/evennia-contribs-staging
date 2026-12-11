# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reconcile Building 0006 with an optional Maps 0003 historical registry."""

from django.core.exceptions import ValidationError
from django.db import connections, router, transaction

GENERATED_DIRECTION_CATEGORY = "building_generated_direction"


def categorize_boundary_aliases(apps, schema_editor):
    """Mark legacy reserved aliases by changing only their exit memberships."""
    using = schema_editor.connection.alias
    properties = apps.get_model("evennia_building", "Property").objects.using(using)
    objects = apps.get_model("objects", "ObjectDB").objects.using(using)
    tags = apps.get_model("typeclasses", "Tag").objects.using(using)
    for field, tokens in (("entrance_id", ("in",)), ("departure_id", ("out", "o"))):
        ids = properties.exclude(**{field: None}).values_list(field, flat=True)
        for exit_obj in objects.filter(pk__in=ids).prefetch_related("db_tags"):
            aliases = {
                (tag.db_key, tag.db_category): tag
                for tag in exit_obj.db_tags.all()
                if tag.db_tagtype == "alias" and tag.db_key in tokens
            }
            for token in tokens:
                if (token, GENERATED_DIRECTION_CATEGORY) in aliases:
                    continue
                original = aliases.get((token, None))
                if original is None:
                    continue
                marked, _ = tags.get_or_create(
                    db_key=token,
                    db_tagtype="alias",
                    db_category=GENERATED_DIRECTION_CATEGORY,
                    db_model="objectdb",
                )
                exit_obj.db_tags.add(marked)
                exit_obj.db_tags.remove(original)


def _historical_models(apps, using):
    requirements = (
        (
            "evennia_building",
            "Property",
            ("id", "anchor", "entrance", "state", "archive_data", "nesting_initialized"),
        ),
        ("evennia_building", "RoomOwnership", ("property", "room")),
        ("evennia_maps", "MapPlane", ("id", "zstack", "is_archived")),
        ("evennia_maps", "RoomTile", ("room", "plane")),
        ("evennia_maps", "SpaceGraphLock", ("id",)),
        (
            "evennia_maps",
            "SpaceNesting",
            ("id", "child", "parent", "anchor_room_id", "parent_retired"),
        ),
    )
    connection = connections[using]
    models = []
    with connection.cursor() as cursor:
        tables = set(connection.introspection.table_names(cursor))
        for app, name, fields in requirements:
            try:
                model = apps.get_model(app, name)
            except LookupError:
                return None
            if (
                model._meta.db_table not in tables
                or not router.allow_migrate_model(using, model)
                or not set(fields) <= {field.name for field in model._meta.concrete_fields}
            ):
                return None
            columns = {
                item.name
                for item in connection.introspection.get_table_description(
                    cursor, model._meta.db_table
                )
            }
            if not {model._meta.get_field(field).column for field in fields} <= columns:
                return None
            models.append(model)
    return models


def initialize_nesting(apps, using):
    """Initialize eligible pending properties against the historical Maps schema."""
    if apps is None or (models := _historical_models(apps, using)) is None:
        return
    from evennia_maps.nesting import acquire_graph, positions_by_room, validate_edge

    Property, Ownership, _, Tile, Lock, Nesting = models
    objects = apps.get_model("objects", "ObjectDB").objects.using(using)
    relationships = Nesting.objects.using(using)
    pending = (
        Property.objects.using(using)
        .filter(nesting_initialized=False, state__in=("live", "archived"))
        .exclude(anchor_id=None)
        .exclude(entrance_id=None)
        .order_by("pk")
    )
    with transaction.atomic(using=using):
        sqlite = connections[using].vendor == "sqlite"
        if sqlite:
            acquire_graph(using=using, lock_model=Lock)
        receipts = list(
            pending.select_for_update().values(
                "pk", "anchor_id", "entrance_id", "state", "archive_data"
            )
        )
        if not receipts:
            return
        if not sqlite:
            acquire_graph(using=using, lock_model=Lock)
        exits = {
            pk: (source, target)
            for pk, source, target in objects.filter(
                pk__in={row["entrance_id"] for row in receipts}
            ).values_list("pk", "db_location_id", "db_destination_id")
        }
        owner_pairs = set(
            Ownership.objects.using(using)
            .filter(property_id__in=[row["pk"] for row in receipts])
            .values_list("property_id", "room_id")
        )
        room_ids = {row["anchor_id"] for row in receipts}
        room_ids.update(target for _, target in exits.values() if target is not None)
        spaces = positions_by_room(room_ids, tile_model=Tile, using=using)
        existing = {
            child: (parent, retired)
            for child, parent, retired in relationships.values_list(
                "child", "parent", "parent_retired"
            )
        }
        parents = {
            child: parent for child, (parent, retired) in existing.items() if parent and not retired
        }
        initialized = []
        for receipt in receipts:
            anchor, entrance = receipt["anchor_id"], receipt["entrance_id"]
            source, entry = exits.get(entrance, (None, None))
            if entry is None or (receipt["pk"], entry) not in owner_pairs:
                continue
            if receipt["state"] == "archived":
                archive = receipt["archive_data"] or {}
                original = archive.get("entrance") or {}
                if (
                    source is not None
                    or archive.get("anchor") != anchor
                    or (original.get("id"), original.get("source"), original.get("target"))
                    != (entrance, anchor, entry)
                ):
                    continue
            elif source != anchor:
                continue
            child, parent = spaces.get(entry), spaces.get(anchor)
            if not child or not parent or child == parent:
                continue
            if child not in existing:
                try:
                    validate_edge(child, parent, parents)
                except ValidationError:
                    continue
                relationships.create(child=child, parent=parent, anchor_room_id=anchor)
                parents[child] = parent
                existing[child] = (parent, False)
            initialized.append(receipt["pk"])
        Property.objects.using(using).filter(pk__in=initialized).update(nesting_initialized=True)


def run_backfill(apps, schema_editor):
    """Attempt reconciliation in the Building 0006 data operation."""
    initialize_nesting(apps, schema_editor.connection.alias)


def complete_nesting(sender, *, apps=None, using="default", **kwargs):
    """Retry after migrate when both historical schemas are available."""
    initialize_nesting(apps, using)
