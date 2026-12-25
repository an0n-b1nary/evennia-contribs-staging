# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""DRF viewsets for the evennia_maps API. Requires [web] extra.

Self-contained: explicit pagination/auth/permission/filter classes.
Does not rely on the consumer's global REST_FRAMEWORK configuration.
"""

from django.db.models import Prefetch
from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet

from evennia_links.visibility import request_viewer
from evennia_maps.api.filters import PlaneFilter
from evennia_maps.api.pagination import MapsCursorPagination, TilePagination
from evennia_maps.api.serializers import PlaneSerializer, RoomTileSerializer
from evennia_maps.blending import blend_tiles
from evennia_maps.detail import build_detail
from evennia_maps.inside import empty_inside, interior_rooms, roll_up
from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.nesting import parents_for, plane_space, portal_direction
from evennia_maps.overlays import collect_overlays
from evennia_maps.permissions import (
    is_room_web_visible,
    is_staff_user,
    rooms_web_visible,
    visible_plane_ids,
    visible_planes,
)
from evennia_maps.terrain import terrain_style
from evennia_maps.views import (
    plane_tiles_queryset,
    tile_hangout_type,
    visible_tiles_for_plane,
)


def portals_by_room(room_ids, *, source_plane, staff, viewer=None):
    """
    room_id -> the portals out of that room, for the tile feed.

    A portal is an exit whose destination room is placed on another
    coordinate space: any other plane except a floor of the source plane's
    own stack. That covers a staff-built city (a standalone plane), a world
    stack and an anchored interior, in either direction. Portals are
    geometry-inferred, not an in-game concept: a tile's own exits are the
    only signal.

    Each portal carries the destination name, its visible exit names and direction. A room with exits to two rooms on one plane has two
    portals; two exits to the same room give one. Order is by destination
    name, then plane and room id, so it is the same on every request.

    Bulk exit, destination-tile and relationship queries avoid a per-room
    ``room.exits`` walk, since exits are ordinary ObjectDB rows —
    ``db_destination`` is Evennia's own exit marker. Visibility is applied
    per portal: archived planes are left out (PlaneViewSet hides them, so a
    link would 404), a plane the viewer can't see is left out, and for
    non-staff a destination room hidden from the web is left out — a portal
    naming a hidden interior would undo ``is_room_web_visible()`` by the
    back door. Both checks go through the batch helpers
    (``visible_plane_ids`` and ``rooms_web_visible``): with a ``.many``
    batch form their cost doesn't grow with the number of portals (the
    default rule is flat once Evennia's attribute cache is warm; a rule
    without ``.many`` is asked per room); room answers from the plane check
    are reused for the destinations. For non-staff, an exit without the
    default view lock is left out too, so a secret passage never shows as
    a "Go to" link.

    Args:
        room_ids (list[int]): Rooms on ``source_plane``.
        source_plane (MapPlane): The plane being drawn.
        staff (bool): Whether the viewer is staff.
        viewer: The web character, or None.

    Returns:
        dict: room_id -> list of portal dicts; rooms with none are absent.
    """
    if not room_ids:
        return {}
    from evennia.objects.models import ObjectDB

    from evennia_maps.direction import is_public_lock_storage

    rows = (
        ObjectDB.objects.filter(db_location_id__in=room_ids, db_destination__isnull=False)
        .order_by("pk")
        .values_list("db_location_id", "db_destination_id", "db_lock_storage", "db_key", "pk")
    )
    # A secret exit (no default view lock) is no portal for players: a named
    # "Go to" link would reveal it (D31). Staff still see it.
    exit_rows = [
        (source_id, dest_id, name, pk)
        for source_id, dest_id, lock_storage, name, pk in rows
        if staff or is_public_lock_storage(lock_storage)
    ]
    if not exit_rows:
        return {}
    dest_room_ids = {dest_id for _, dest_id, _, _ in exit_rows}
    source_space = plane_space(source_plane)
    # Another floor in this stack is not a portal; any other plane is.
    candidates = [
        tile
        for tile in RoomTile.objects.filter(room_id__in=dest_room_ids, plane__is_archived=False)
        .exclude(plane_id=source_plane.pk)
        .select_related("room", "plane", "plane__visibility_room")
        if plane_space(tile.plane) != source_space
    ]
    if not staff:
        known = {}
        visible = visible_plane_ids(
            {tile.plane_id: tile.plane for tile in candidates}.values(),
            viewer=viewer,
            known=known,
        )
        candidates = [tile for tile in candidates if tile.plane_id in visible]
        unknown = [tile.room for tile in candidates if tile.room_id not in known]
        known.update(rooms_web_visible(unknown, viewer))
        candidates = [tile for tile in candidates if known.get(tile.room_id, False)]
    portal_by_dest = {}
    destination_spaces = {}
    for tile in candidates:
        destination_spaces[tile.room_id] = plane_space(tile.plane)
        portal_by_dest[tile.room_id] = {
            "plane_id": tile.plane_id,
            "destination_name": tile.room_name or tile.room.key,
        }
    if not portal_by_dest:
        return {}
    parents = parents_for({source_space, *destination_spaces.values()})
    for dest_id, portal in portal_by_dest.items():
        portal["direction"] = portal_direction(source_space, destination_spaces[dest_id], parents)
    found = {}
    for source_room_id, dest_room_id, name, pk in exit_rows:
        portal = portal_by_dest.get(dest_room_id)
        if portal is not None:
            group = found.setdefault(source_room_id, {}).setdefault(
                dest_room_id, {**portal, "exit_names": []}
            )
            group["exit_names"].append((name, pk))
    result = {}
    for source_room_id, by_dest in found.items():
        ordered = sorted(
            by_dest.items(),
            key=lambda item: (
                item[1]["destination_name"].casefold(),
                item[1]["destination_name"],
                item[1]["plane_id"],
                item[0],
            ),
        )
        for _, portal in ordered:
            names = sorted(portal["exit_names"], key=lambda row: (row[0].casefold(), row[1]))
            portal["exit_names"] = list(dict.fromkeys(name for name, _ in names))
        result[source_room_id] = [portal for _, portal in ordered]
    return result


class PlaneViewSet(ReadOnlyModelViewSet):
    """
    Non-archived map planes, plus a nested tiles endpoint.

    Filtering:
        name=<partial>
        zstack=<exact>
    """

    serializer_class = PlaneSerializer
    filterset_class = PlaneFilter
    ordering_fields = ["name", "zstack", "elevation"]  # noqa: RUF012
    ordering = ["name"]  # noqa: RUF012

    authentication_classes = [SessionAuthentication]  # noqa: RUF012
    permission_classes = [IsAuthenticated]  # noqa: RUF012
    pagination_class = MapsCursorPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]  # noqa: RUF012

    def get_queryset(self):
        # PlaneSerializer.bounds walks each plane's visible tiles, so a list
        # page would otherwise cost one tile query per plane. Prefetching
        # the canonical tile queryset makes it one query for the whole page;
        # visible_tiles_for_plane() reads the cache when it is populated.
        return visible_planes(
            MapPlane.objects.filter(is_archived=False)
            .prefetch_related(Prefetch("tiles", queryset=plane_tiles_queryset()))
            .order_by("name"),
            viewer=request_viewer(self.request, staff=is_staff_user(self.request)),
            staff=is_staff_user(self.request),
        )

    @action(detail=True, methods=["get"], url_path="tiles")
    def tiles(self, request, pk=None):
        """
        Paginated, privacy-filtered tiles for this plane.

        Staff see every tile; non-staff never see a staff-only or secret
        room, via the same ``is_room_web_visible()`` predicate the SVG map
        uses — see evennia_maps.views.

        Overlays are collected in **one** signal send for the whole plane,
        never per tile. Each provider answers under its own privacy rule
        and a provider that raises simply contributes nothing; see
        evennia_maps/overlays.py.

        The same send covers the rooms inside nested planes behind the
        plane's ``in`` portals, those this viewer may see; their answers
        roll up onto the portal cell's ``inside`` field (see
        evennia_maps/inside.py). Interior rooms are never tiles here.
        """
        plane = self.get_object()
        staff = is_staff_user(request)
        viewer = request_viewer(request, staff=staff)
        tiles = visible_tiles_for_plane(plane, staff=staff, viewer=viewer)

        room_ids = [tile.room_id for tile in tiles]
        portals = portals_by_room(room_ids, source_plane=plane, staff=staff, viewer=viewer)
        targets, inside_ids = interior_rooms(
            portals, source_plane=plane, staff=staff, viewer=viewer
        )
        overlays = collect_overlays(
            [*room_ids, *(room_id for ids in inside_ids.values() for room_id in ids)],
            staff=staff,
            viewer=viewer,
        )
        inside = roll_up(targets, inside_ids, overlays)
        primary_region = overlays.get("primary_region", {})
        has_active_scene = overlays.get("has_active_scene", {})
        recent_scene_counts = overlays.get("recent_scene_count", {})
        recent_scenes_by_room = overlays.get("recent_scenes", {})
        has_lore = overlays.get("has_lore", {})
        upcoming_events_by_room = overlays.get("upcoming_events", {})
        present_by_room = overlays.get("present", {})
        rp_now = overlays.get("rp_now", {})
        # None when no provider answers the RP weight: the JS then sizes the
        # Recent activity layer by recent_scene_count instead.
        rp_seconds = overlays.get("recent_rp_seconds")
        styles = {terrain: terrain_style(terrain) for terrain in {tile.terrain for tile in tiles}}
        # Over every visible tile, before pagination: a page boundary must not
        # change the drawing.
        blends = blend_tiles(tiles)

        data = [
            {
                "x": tile.x,
                "y": tile.y,
                "room_id": tile.room_id,
                "room_name": tile.room_name or f"Room #{tile.room_id}",
                "terrain": tile.terrain,
                "terrain_label": styles[tile.terrain]["label"],
                "terrain_color": styles[tile.terrain]["color"],
                "sprite_url": styles[tile.terrain]["sprite"],
                "blend": blend,
                "portals": portals.get(tile.room_id, []),
                "hangout_type": tile_hangout_type(tile.room),
                "primary_region_id": (primary_region.get(tile.room_id) or {}).get("id"),
                "primary_region_name": (primary_region.get(tile.room_id) or {}).get("name", ""),
                "has_active_scene": bool(has_active_scene.get(tile.room_id, False)),
                "active_scenes": overlays.get("active_scenes", {}).get(tile.room_id, []),
                "recent_scene_count": recent_scene_counts.get(tile.room_id, 0),
                "has_lore": bool(has_lore.get(tile.room_id, False)),
                "recent_scenes": recent_scenes_by_room.get(tile.room_id, []),
                "upcoming_events": upcoming_events_by_room.get(tile.room_id, []),
                "present": present_by_room.get(tile.room_id, []),
                "rp_now": bool(rp_now.get(tile.room_id, False)),
                "recent_rp_seconds": (
                    None if rp_seconds is None else int(rp_seconds.get(tile.room_id, 0))
                ),
                "inside": inside.get(tile.room_id) or empty_inside(),
            }
            for tile, blend in zip(tiles, blends, strict=True)
        ]

        paginator = TilePagination()
        page = paginator.paginate_queryset(data, request)
        serializer = RoomTileSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @action(
        detail=True,
        methods=["get"],
        url_path=r"tiles/(?P<room_id>\d+)/detail",
        url_name="tile-detail",
    )
    def tile_detail(self, request, pk=None, room_id=None):
        """
        The room panel for one tile: everything tied to that room, for this
        viewer. See evennia_maps/detail.py for the payload and the sections
        seam.

        404s, never 403s, for a room that isn't placed on this plane or that
        the caller may not see: a different status would confirm that a
        hidden room exists.
        """
        plane = self.get_object()
        staff = is_staff_user(request)
        viewer = request_viewer(request, staff=staff)
        tile = (
            RoomTile.objects.filter(plane=plane, room_id=int(room_id))
            .select_related("room")
            .first()
        )
        if tile is None or not (staff or is_room_web_visible(tile.room, viewer)):
            raise Http404
        return Response(build_detail(tile, staff=staff, viewer=viewer))
