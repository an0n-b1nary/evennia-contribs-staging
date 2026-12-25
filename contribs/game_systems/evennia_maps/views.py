# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Website views for evennia_maps. Requires [web] extra.

Read-only views for browsing map planes and the rooms placed on them.

**Privacy.** A map tile exposes an individual room's identity *and its
position*, so tiles for staff-only or secret rooms are dropped for
non-staff visitors via ``permissions.is_room_web_visible()``. Tile
*counts* that would include hidden tiles are staff-only for the same
reason: publishing one tells a visitor exactly how many rooms they are
not being shown. If you also run evennia_regions, point both
``MAPS_ROOM_VISIBILITY`` and ``REGIONS_ROOM_VISIBILITY`` at the same
callable — a room hidden on one surface but named on the other is not
hidden at all.

**The map is a view, not a store.** Everything on a tile beyond its own
coordinates and terrain is aggregated at render time from whichever
partner contribs are installed, through the ``collect_tile_overlays``
seam — see overlays.py. Install none of them and the map still renders;
it just has nothing to say about any tile beyond where it is.

Views:
    PlaneListView    — /map/            paginated list of non-archived planes
    PlaneMapView     — /map/<pk>/       SVG grid of one plane's tiles
    PlaneLiveMapView — /map/<pk>/live/  Leaflet shell; tiles come from the API

``build_svg_context()`` / ``filter_visible_tiles()`` are public on purpose:
a game (or a partner contrib) rendering a mini-map of some subset of tiles
should reuse them rather than restate the privacy filter and the layout
math.

**Query cost.** The per-tile overlay lookups are one bulk pass for the
whole grid, not one per tile — a 500-room plane would otherwise cost
thousands of queries per request. The room *attribute* reads behind
``is_room_web_visible()`` are deliberately left per-room: they resolve
through Evennia's idmapper/AttributeHandler cache, which the webserver
shares with the game process, so they cost a handful of queries per room
only on a cold cache and one for the whole grid once warm. Batching those
would mean reaching into Evennia's Attribute storage directly — the
coupling ``MapsRoomMixin.set_terrain()`` exists to avoid — to fix a cost
that self-heals. The live map's tile feed checks portal destinations and
the rooms inside portal cells in batch (``permissions.rooms_web_visible``):
without ``MAPS_ROOM_VISIBILITY``, interior rooms' ``room_type``/
``allow_teleport`` flags are read per room through Evennia's attribute
cache, which costs no queries when the cache is warm and about two queries
per never-seen room after a restart. The SVG map shows no portals and no
activity inside, so its cost is unchanged.
"""

import json

from django.conf import settings
from django.db.models import Count
from django.http import HttpResponseRedirect
from django.urls import NoReverseMatch, reverse
from django.views.generic import DetailView, ListView

from evennia_links.visibility import request_viewer
from evennia_links.web_paging import SITE_PAGE_SIZE, PagedListMixin
from evennia_maps.blending import blend_order, blend_tiles, edge_shapes, svg_art
from evennia_maps.models import MapPlane, RoomTile
from evennia_maps.overlays import collect_overlays, overlay_url_templates
from evennia_maps.permissions import (
    filter_visible_tiles,
    is_plane_visible,
    is_staff_user,
    read_room_attr,
    visible_planes,
)
from evennia_maps.terrain import terrain_legend, terrain_style

TILE_SIZE = 32

DEFAULT_TILES_URL_NAME = "api-plane-tiles"
"""Route name for the DRF tiles action, reversed with a placeholder pk.

The Leaflet page fetches its tiles from the API rather than being handed
server-rendered data, so the privacy branching lives in exactly one place.
Override with ``MAPS_TILES_URL_NAME`` if you mount the API router under a
namespace; set it to ``""`` to turn the live map off. When it does not
resolve, the live page says so instead of rendering an empty canvas.
"""

DEFAULT_TILE_DETAIL_URL_NAME = "api-plane-tile-detail"
"""Route name for the room-panel action. Override with
``MAPS_TILE_DETAIL_URL_NAME`` alongside ``MAPS_TILES_URL_NAME``."""


def plane_tiles_queryset():
    """
    The canonical tile queryset for a plane, in render order.

    ``-y, x`` so the legend below the grid reads in the same order the grid
    renders: north row first, then west to east.

    Exposed so a caller serializing *many* planes at once (the API's
    ``PlaneViewSet`` list route) can hand the same queryset to
    ``prefetch_related()`` and have ``visible_tiles_for_plane()`` pick the
    cache up, instead of paying one tile query per plane.
    """
    return RoomTile.objects.select_related("room", "plane", "plane__visibility_room").order_by(
        "-y", "x"
    )


def visible_tiles_for_plane(plane, *, staff, viewer=None):
    """RoomTile list for *plane*, privacy-filtered unless *staff*."""
    if not is_plane_visible(plane, staff=staff, viewer=viewer):
        return []
    cache = getattr(plane, "_prefetched_objects_cache", None) or {}
    if "tiles" in cache:
        tiles = cache["tiles"]
    else:
        tiles = plane.tiles.select_related("room", "plane", "plane__visibility_room").order_by(
            "-y", "x"
        )
    return filter_visible_tiles(tiles, staff=staff, viewer=viewer)


def tile_hangout_type(room):
    """
    The room's hangout type, or None.

    Duck-typed exactly as ``terrain_tags`` is: ``hangout_type`` is an
    ``evennia_social.SocialRoomMixin`` attribute, and evennia_maps neither
    depends on nor checks for that contrib. It is the one overlay with no
    table and no privacy rule behind it, which is why it is read here
    rather than collected from its owner like the other five.
    """
    return read_room_attr(room, "hangout_type", default=None)


def tile_sprite(terrain):
    """Sprite URL for a resolved terrain key, or an empty string for the fallback swatch."""
    return terrain_style(terrain)["sprite"]


def tiles_url_template():
    """The tiles endpoint reversed with a placeholder pk, or "" if unmounted."""
    name = getattr(settings, "MAPS_TILES_URL_NAME", DEFAULT_TILES_URL_NAME)
    if not name:
        return ""
    try:
        return reverse(name, args=[0])
    except NoReverseMatch:
        return ""


def tile_detail_url_template():
    """
    The room-panel endpoint reversed with placeholder plane and room pks,
    ``/.../planes/0/tiles/0/detail/``, or "" if unmounted.

    The JS fills the plane first, then the room: each replaces the first
    ``/0/`` left in the string. Without the route the live map still draws
    and its tiles simply don't open a panel.
    """
    name = getattr(settings, "MAPS_TILE_DETAIL_URL_NAME", DEFAULT_TILE_DETAIL_URL_NAME)
    if not name:
        return ""
    try:
        return reverse(name, kwargs={"pk": 0, "room_id": 0})
    except NoReverseMatch:
        return ""


def _url_for(template, obj_id):
    """Substitute a real pk into a URL reversed with a ``0`` placeholder."""
    return template.replace("/0/", f"/{obj_id}/") if template else ""


def _build_tile_context(tile, overlays, urls, blend):
    """Render a RoomTile into the dict the SVG partial iterates over."""
    room = tile.room
    region = overlays.get("primary_region", {}).get(tile.room_id)
    recent_scenes = overlays.get("recent_scenes", {}).get(tile.room_id) or []
    # The SVG legend links one recent log per tile; the Leaflet popup lists
    # the whole set. Both come from the same single overlay query.
    latest_scene = recent_scenes[0] if recent_scenes else None
    style = terrain_style(tile.terrain)
    return {
        "x": tile.x,
        "y": tile.y,
        "room_id": tile.room_id,
        "room_name": tile.room_name or (room.key if room else f"Room #{tile.room_id}"),
        "room_url": _url_for(urls.get("room", ""), tile.room_id),
        "terrain": tile.terrain,
        "terrain_label": style["label"],
        "color": style["color"],
        "sprite": style["sprite"],
        "blend": blend,
        "region": region,
        "region_url": _url_for(urls.get("region", ""), region["id"]) if region else "",
        "active_scenes": [
            {**scene, "url": _url_for(urls.get("scene", ""), scene["id"])}
            for scene in overlays.get("active_scenes", {}).get(tile.room_id, [])
        ],
        "latest_scene": latest_scene,
        "latest_scene_url": (
            _url_for(urls.get("scene", ""), latest_scene["id"]) if latest_scene else ""
        ),
    }


def build_svg_context(tiles, *, staff=False, tile_size=TILE_SIZE, padding=1):
    """
    Shared layout math for the SVG grid: bounding box + per-tile context.

    One overlay pass for the whole grid regardless of tile count — see the
    module docstring on query cost.

    Terrain edges are worked out from *tiles* alone, so a tile left out of a
    mini-map counts as an empty cell. ``art`` holds the terrain layers to draw
    beneath the cells (``blending.svg_art()``), or None when blending is off and
    each cell draws its own terrain.

    Returns None if *tiles* is empty, so the caller can show an empty state
    rather than a blank ``<svg>``.
    """
    if not tiles:
        return None
    room_ids = [tile.room_id for tile in tiles]
    overlays = collect_overlays(room_ids, staff=staff)
    urls = overlay_url_templates()
    rendered = [
        _build_tile_context(tile, overlays, urls, blend)
        for tile, blend in zip(tiles, blend_tiles(tiles), strict=True)
    ]
    xs = [t["x"] for t in rendered]
    ys = [t["y"] for t in rendered]
    min_x, max_x = min(xs) - padding, max(xs) + padding
    min_y, max_y = min(ys) - padding, max(ys) + padding
    for t in rendered:
        # SVG y grows downward; flip so north (+y) renders up.
        t["svg_x"] = (t["x"] - min_x) * tile_size
        t["svg_y"] = (max_y - t["y"]) * tile_size
    return {
        "tiles": rendered,
        "art": svg_art(rendered, tile_size) if blend_order() else None,
        "terrains": terrain_legend(t["terrain"] for t in rendered),
        "tile_size": tile_size,
        "svg_width": (max_x - min_x + 1) * tile_size,
        "svg_height": (max_y - min_y + 1) * tile_size,
    }


class PlaneListView(PagedListMixin, ListView):
    """Paginated list of all non-archived map planes."""

    model = MapPlane
    template_name = "evennia_maps/plane_list.html"
    context_object_name = "planes"
    paginate_by = SITE_PAGE_SIZE
    page_noun = "planes"

    def get_queryset(self):
        queryset = visible_planes(
            MapPlane.objects.filter(is_archived=False).order_by("name"),
            viewer=request_viewer(self.request, staff=is_staff_user(self.request)),
            staff=is_staff_user(self.request),
        )
        if is_staff_user(self.request):
            # Annotated rather than counted per row in the template, which
            # would be one query per plane.
            queryset = queryset.annotate(tile_count=Count("tiles"))
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Map"
        # Staff-only: a raw plane.tiles.count() includes tiles the privacy
        # filter hides, so publishing it would tell a player exactly how
        # many secret/staff rooms a plane holds — the existence fact the
        # filter is there to withhold. Staff see every tile anyway, so for
        # them the count is both accurate and free.
        context["show_tile_counts"] = is_staff_user(self.request)
        return context


class PlaneMapView(DetailView):
    """SVG grid of one plane's placed rooms, privacy-filtered."""

    model = MapPlane
    template_name = "evennia_maps/plane_map.html"
    context_object_name = "plane"

    def get_queryset(self):
        return visible_planes(
            MapPlane.objects.filter(is_archived=False),
            viewer=request_viewer(self.request, staff=is_staff_user(self.request)),
            staff=is_staff_user(self.request),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = self.object.name
        staff = is_staff_user(self.request)
        tiles = visible_tiles_for_plane(
            self.object,
            staff=staff,
            viewer=request_viewer(self.request, staff=is_staff_user(self.request)),
        )
        context["svg"] = build_svg_context(tiles, staff=staff)
        context["tile_count"] = len(tiles)
        # No link to a live map the game has not mounted the API for.
        context["has_live_map"] = bool(tiles_url_template())
        return context


class PlaneLiveMapView(DetailView):
    """
    Leaflet dynamic map for one plane.

    Renders an empty container; the JS pulls tiles from the API
    client-side, so the staff-vs-player branching applies there rather than
    here — this view supplies only the sibling-elevation list for the layer
    control and the outbound link templates.
    """

    model = MapPlane
    template_name = "evennia_maps/plane_live_map.html"
    context_object_name = "plane"

    def get(self, request, *args, **kwargs):
        # Resolve visibility first: a redirect must not disclose a hidden plane.
        self.object = self.get_object()
        if not request.user.is_authenticated:
            return HttpResponseRedirect(
                reverse("evennia_maps:plane-detail", kwargs={"pk": self.object.pk})
            )
        return self.render_to_response(self.get_context_data(object=self.object))

    def get_queryset(self):
        return visible_planes(
            MapPlane.objects.filter(is_archived=False),
            viewer=request_viewer(self.request, staff=is_staff_user(self.request)),
            staff=is_staff_user(self.request),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        plane = self.object
        context["page_title"] = f"{plane.name} (live)"
        if plane.zstack:
            siblings = MapPlane.objects.filter(zstack=plane.zstack, is_archived=False).order_by(
                "-elevation"
            )
        else:
            siblings = [plane]
        context["layers"] = [
            {
                "id": sibling.pk,
                "name": sibling.name,
                "elevation": sibling.elevation,
                "is_current": sibling.pk == plane.pk,
            }
            for sibling in siblings
            if is_plane_visible(
                sibling,
                viewer=request_viewer(self.request, staff=is_staff_user(self.request)),
                staff=is_staff_user(self.request),
            )
        ]
        context["tiles_url_template"] = tiles_url_template()
        context["tile_detail_url_template"] = tile_detail_url_template()
        # The edge shapes the script draws terrain with; "" when blending is off.
        context["blend_shapes"] = json.dumps(edge_shapes(TILE_SIZE)) if blend_order() else ""
        # Outbound links for tooltips and the room list. An absent role renders no link at all —
        # the partner contrib that owns that page is not installed.
        urls = overlay_url_templates()
        context["room_url_template"] = urls.get("room", "")
        context["region_url_template"] = urls.get("region", "")
        context["scene_url_template"] = urls.get("scene", "")
        context["event_url_template"] = urls.get("event", "")
        return context
