# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""DRF serializers for the evennia_maps API. Requires [web] extra."""

from rest_framework import serializers

from evennia_links.visibility import request_viewer
from evennia_maps.models import MapPlane
from evennia_maps.permissions import is_staff_user
from evennia_maps.views import visible_tiles_for_plane


class PlaneSerializer(serializers.ModelSerializer):
    bounds = serializers.SerializerMethodField()

    class Meta:
        model = MapPlane
        fields = ["id", "name", "zstack", "elevation", "bounds"]  # noqa: RUF012

    def get_bounds(self, obj):
        # Bounds are computed from the *visible* tile set, not every tile —
        # a bounding box that hugs staff-only rooms would leak their extent
        # to a player who can never see them. None when nothing is visible,
        # so the frontend can fall back to a default viewport.
        request = self.context.get("request")
        tiles = visible_tiles_for_plane(
            obj,
            staff=is_staff_user(request),
            viewer=request_viewer(request, staff=is_staff_user(request)),
        )
        if not tiles:
            return None
        xs = [tile.x for tile in tiles]
        ys = [tile.y for tile in tiles]
        return {"min_x": min(xs), "max_x": max(xs), "min_y": min(ys), "max_y": max(ys)}


class MapPopupLinkSerializer(serializers.Serializer):
    """
    One clickable entry in a map tile's popup list.

    The title is resolved server-side, including its fallback, by whichever
    contrib owns the linked object — so the map frontend never has to know
    how a scene or a calendar event names itself.
    """

    id = serializers.IntegerField()
    title = serializers.CharField()


class PortalSerializer(serializers.Serializer):
    """
    One portal out of a tile's room: where it leads, for the "Go to" link.

    Named for the destination room, not its plane. Already filtered for the
    viewer by api.views.portals_by_room().
    """

    plane_id = serializers.IntegerField()
    destination_name = serializers.CharField()
    direction = serializers.ChoiceField(choices=("in", "out", "neutral"))
    exit_names = serializers.ListField(child=serializers.CharField())


class InteriorSerializer(serializers.Serializer):
    """
    Activity in one nested plane (all floors of its stack) behind a cell's
    ``in`` portals: counts and links only, never who. Named ``via`` the
    destination room of the first door on the cell that leads there — the
    plane's own name is never sent. Built by evennia_maps.inside.roll_up().
    """

    plane_id = serializers.IntegerField()
    via = serializers.CharField()
    present_count = serializers.IntegerField()
    active_present_count = serializers.IntegerField()
    has_active_scene = serializers.BooleanField()
    rp_now = serializers.BooleanField()
    active_scenes = MapPopupLinkSerializer(many=True)
    upcoming_events = MapPopupLinkSerializer(many=True)


class InsideSerializer(serializers.Serializer):
    """
    A portal cell's activity inside: the sum over its distinct interiors
    (counts add, flags OR, lists merged by id), plus each interior. At its
    empty value (zeros, False, empty lists) for a cell with no ``in``
    portal.
    """

    present_count = serializers.IntegerField()
    active_present_count = serializers.IntegerField()
    has_active_scene = serializers.BooleanField()
    rp_now = serializers.BooleanField()
    active_scenes = MapPopupLinkSerializer(many=True)
    upcoming_events = MapPopupLinkSerializer(many=True)
    interiors = InteriorSerializer(many=True)


class RoomTileSerializer(serializers.Serializer):
    """
    Serializes the plain dicts built by ``PlaneViewSet.tiles()``, not
    ``RoomTile`` instances directly — the payload blends denormalized tile
    fields with values collected from partner contribs and from exit
    geometry at the view layer.

    Every overlay field is present in the response whether or not any
    contrib provides it, at its empty value. A frontend keyed off the
    presence of a field would otherwise have to care which contribs the
    game installed.
    """

    x = serializers.IntegerField()
    y = serializers.IntegerField()
    room_id = serializers.IntegerField()
    room_name = serializers.CharField()
    terrain = serializers.CharField()
    # Display data from MAPS_TERRAINS (terrain.terrain_style): "" when unset.
    terrain_label = serializers.CharField(allow_blank=True)
    terrain_color = serializers.CharField(allow_blank=True)
    sprite_url = serializers.CharField()
    # Terrain edges (blending.blend_tiles). null: blending is off.
    # {"rank": null, "corners": []}: a crisp square. Otherwise the terrain's
    # rank and, per corner from the north-west clockwise, the [rank, shape
    # index] pieces drawn there. Plain JSON: nested serializers are slow here.
    blend = serializers.JSONField(allow_null=True)
    # Geometry-inferred portals: one per destination room placed on another
    # coordinate space (any other plane except a floor of this stack). There
    # is no in-game portal concept — this is a rendering-layer
    # interpretation of the exits. Empty for an ordinary tile.
    portals = PortalSerializer(many=True)
    # Read locally: a bare room attribute with no privacy rule.
    hangout_type = serializers.CharField(allow_null=True)
    # Collected through collect_tile_overlays — each one queried by the
    # contrib that owns it, under that contrib's own privacy rule. See
    # evennia_maps/overlays.py.
    primary_region_id = serializers.IntegerField(allow_null=True)
    primary_region_name = serializers.CharField(allow_blank=True)
    has_active_scene = serializers.BooleanField()
    active_scenes = MapPopupLinkSerializer(many=True)
    recent_scene_count = serializers.IntegerField()
    has_lore = serializers.BooleanField()
    recent_scenes = MapPopupLinkSerializer(many=True)
    upcoming_events = MapPopupLinkSerializer(many=True)
    # Names of connected characters here (evennia_social), already filtered
    # by presence: findable ones for players, everyone (marked) for staff.
    present = serializers.ListField(child=serializers.CharField())
    # Roleplay happening here now (evennia_rptracker), filtered for the
    # viewer; a marker only, never who.
    rp_now = serializers.BooleanField()
    # Seconds of roleplay here in the last 90 days (evennia_rptracker). Null
    # when no provider answers the RP weight: the map then falls back to
    # recent_scene_count. 0 when a provider answers and the room has none.
    recent_rp_seconds = serializers.IntegerField(allow_null=True)
    # Activity in nested planes behind this cell's `in` portals, counts only;
    # see evennia_maps/inside.py. The own-room fields above stay own-room only.
    inside = InsideSerializer()
