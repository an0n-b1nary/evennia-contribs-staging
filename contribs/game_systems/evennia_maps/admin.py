# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Django admin registration for evennia_maps."""

from django.contrib import admin
from django.db import transaction

from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.signals import tile_placed


@admin.register(MapPlane)
class MapPlaneAdmin(admin.ModelAdmin):
    list_display = [  # noqa: RUF012
        "name",
        "zstack",
        "elevation",
        "created_by_name",
        "created_at",
        "is_archived",
    ]
    raw_id_fields = ["visibility_room"]  # noqa: RUF012
    list_filter = ["zstack", "is_archived"]  # noqa: RUF012
    search_fields = ["name", "description"]  # noqa: RUF012
    readonly_fields = ["created_at", "archived_at"]  # noqa: RUF012


@admin.register(RoomTile)
class RoomTileAdmin(admin.ModelAdmin):
    list_display = ["room_name", "plane", "x", "y", "pinned", "terrain", "updated_at"]  # noqa: RUF012
    list_filter = ["plane", "pinned"]  # noqa: RUF012
    search_fields = ["room_name", "terrain"]  # noqa: RUF012
    readonly_fields = ["updated_at"]  # noqa: RUF012

    def save_model(self, request, obj, form, change):
        """Save the tile, then send tile_placed on commit like placement does.

        An admin edit is the one position write that bypasses placement.py,
        so without this its listeners would never hear about it. An edit that
        hands the tile to another room also refreshes the room that lost it.
        """
        super().save_model(request, obj, form, change)
        if change and form is not None and "room" in getattr(form, "changed_data", ()):
            # The tile moved to another room: the room that lost it had no
            # delete and gets no tile_removed, so refresh around it here.
            from evennia_maps.exit_commands import schedule_refresh

            old_room = form.initial.get("room")
            schedule_refresh({getattr(old_room, "pk", old_room)})

        def send_tile_placed():
            tile_placed.send_robust(sender=RoomTile, tile=obj, actor=None, created=not change)

        transaction.on_commit(send_tile_placed, robust=True)
