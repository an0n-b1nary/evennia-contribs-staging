# evennia-maps

> ⚠️ **Preview status.** This contrib is in the [evennia-contribs-staging](https://github.com/an0n-b1nary/evennia-contribs-staging) pre-upstream channel. APIs may change before submission to `evennia/evennia`.

A 2D coordinate map of your game's rooms, auto-grown from canonical exits, for
[Evennia](https://www.evennia.com/) games. A `MapPlane` is a coordinate space (an overworld
surface, an underground layer, a standalone city interior); a `RoomTile` places one room at
`(x, y)` on one plane. As builders `dig`/`@tunnel` in a canonical direction (n/s/e/w/ne/nw/se/sw,
u/d), the destination room is placed automatically relative to its mapped source — the map grows
with the game, with no separate mapping step.

`+map` is the manual layer on top of that: bootstrapping a room onto a fresh plane, fixing a
placement conflict, pinning a landmark room so auto-placement/reflow never moves it, and
reconciling drift (`+map/check`, `+map/reflow`).

`+map/reflow <#room>` previews moves without writing and prints a confirmation
token. Apply that preview with `+map/reflow <#room>=<token>`. The token expires
after 15 minutes and belongs to the staff character and origin that requested it.
Changes to the previewed layout require a fresh preview. Pinned and blocked tiles
stay put; allowed moves apply together in one transaction.

---

## What's included

| Component | Purpose |
|---|---|
| `MapPlane`, `RoomTile` | Core models |
| `direction`, `terrain`, `blending`, `placement`, `layout` | Geometry: canonical direction vocabulary and exit tags, terrain resolution, blended terrain edges, the single tile-write path, and a read-only BFS reflow engine |
| `CmdMap` | `+map` command (view for all players; place/move/unplace/pin/unpin/reflow/exits/check for staff) |
| Exit-creation listener | Auto-places a newly-dug exit's destination when its source room is already mapped |
| `MapsRoomMixin` | Optional Room mixin providing `terrain_tags`/`set_terrain()`/`has_terrain()`, keeping a placed tile's terrain snapshot in sync, and listing `MapsExitMixin` exits with their tags in compass order |
| `MapsExitMixin` | Optional Exit mixin: a tag beside the exit's name (`<N> Salt Flats`) and the direction names it answers to (`n`, `north`), declared or taken from the map |
| `tile_placed`, `tile_removed` | Signals sent when a tile is placed or moved, and after commit for every deleted tile, whatever deleted it |
| Website views | `/map/` plane list, `/map/<pk>/` static SVG grid, `/map/<pk>/live/` interactive Leaflet map |
| REST API | `PlaneViewSet` (`planes/`, `planes/<id>/tiles/`, `planes/<id>/tiles/<room_id>/detail/`) — the tile feed and room panel the live map reads |
| `collect_tile_overlays` | The signal seam other contribs light map overlays through, with no import in either direction |
| `collect_tile_detail` | The seam other contribs add sections to the live map's room panel through |

---

## Installation

```
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/game_systems/evennia_maps&egg=evennia_maps"
```

Add to `INSTALLED_APPS` in `server/conf/settings.py`:

```python
INSTALLED_APPS += ["evennia_links", "evennia_maps"]
```

**Run migrations:**

```
evennia migrate evennia_maps
```

---

## Add the command to your CharacterCmdSet

```python
from evennia_maps.commands import CmdMap


class CharacterCmdSet(CmdSet):
    def at_cmdset_creation(self):
        self.add(CmdMap)
```

---

## Add the room mixin (optional, recommended)

Without it the map still works — placement, auto-placement, and reflow are all independent of
terrain — but `RoomTile.terrain` never gets a value, since nothing calls `set_terrain()` to
notify the map:

```python
from evennia_maps.typeclasses import MapsRoomMixin


class Room(MapsRoomMixin, ObjectParent, DefaultRoom): ...
```

If you also use `evennia_posing`/`evennia_social`'s room mixins, ordering relative to them
doesn't matter — `MapsRoomMixin` doesn't override `msg()` or any hook they touch. It does
override `get_display_exits()`, which posing, social and building don't; it changes the list
only when the room has `MapsExitMixin` exits.

---

## Add the exit mixin (optional)

`MapsExitMixin` gives exits **tags**: the room's exit list shows `<N> Salt Flats`, and the
exit answers `n` and `north` as well as `salt flats`. Put it ahead of your other exit mixins
and `DefaultExit`:

```python
from evennia_maps.typeclasses import MapsExitMixin


class Exit(MapsExitMixin, ObjectParent, DefaultExit): ...
```

It overrides `create_exit_cmdset()`, `at_cmdset_get()`, `at_init()`, `at_rename()`,
`at_post_move()`, `at_object_post_creation()` and `delete()`, always calling `super()`. Its
position relative to other exit mixins is free: `delete()` refreshes siblings only after
`DefaultObject.delete()` returns True, so an `at_object_delete()` veto anywhere in the MRO
refreshes nothing. Keep it ahead of `DefaultExit`. `get_display_name()` is untouched: the
tag is not part of the name. Use it together with `MapsRoomMixin`, which draws the tagged
list; without the exit mixin a room keeps Evennia's stock list, since a tag that didn't work
as a command would be a lie.

---

## Settings

| Setting | Default | Description |
|---|---|---|
| `MAPS_STAFF_LOCK` | `"cmd:perm(Builder)"` | Staff lock for place/move/unplace/pin/reflow/exits/check |
| `MAPS_DIRECTION_OFFSETS` | `{}` | Merged over `direction.DEFAULT_DIRECTION_OFFSETS` — add or override individual directions without redeclaring the whole table. Entries of kind `"in"` or `"out"` add synonyms to IN/OUT and never reach layout |
| `MAPS_EXIT_TAG_FORMAT` | `"\|y<{tag}>\|n {name}"` | How an exit list shows a tagged exit (`MapsExitMixin`): `{tag}` is the label, `{name}` the exit's display name. An exit named only by its direction shows the tag alone |
| `MAPS_EXIT_TAG_MAX_LENGTH` | `6` | The longest alias shown as a tag when an exit has no direction (`<LADDER>`) |
| `MAPS_TERRAIN_PRECEDENCE` | `[]` | Ordered list of terrain tag names; the first one present on a room's `terrain_tags` wins as `RoomTile.terrain` |
| `MAPS_TERRAINS` | `{}` | `{terrain_key: {"label", "color", "sprite"}}`, each field optional: how a terrain looks on the web map. See [Terrain display](#terrain-display) |
| `MAPS_TERRAIN_BLEND` | unset | Ordered list of terrain keys that blend where they meet, lowest first. Unset or empty, every cell is a square. See [Blending terrain edges](#blending-terrain-edges) |
| `MAPS_TERRAIN_TILESET` | `{}` | `{terrain_key: sprite_url}`, the older sprite-only table; used when `MAPS_TERRAINS` gives a terrain no sprite |
| `MAPS_UNMAPPABLE_ROOM_TYPES` | `()` | `room_type` values the auto-placer must never map — an OOC lounge, a chargen suite. Digging a directional exit into one places nothing; `+map/place` still honours an explicit request, and `/check` reports the result. **Not a privacy setting** — see below |
| `MAPS_ROOM_VISIBILITY` | unset | Dotted path to a `callable(room[, viewer]) -> bool` replacing the default room-hiding rule. It may offer a batch form as its `.many` attribute: `many(rooms, viewer)` must return a dict mapping every room's pk to exactly `True`, `False` or `None` (`None` hides that room); any other value (`1`/`0` included), a pk the mapping doesn't hold (a defaultdict's default is not an answer) or an exception hides every room in the batch (logged). **Fails closed** — see below |
| `MAPS_OVERLAY_URL_NAMES` | see below | Route names the map links out to, merged over the defaults |
| `MAPS_TILES_URL_NAME` | `"api-plane-tiles"` | Route name of the tile feed. Set to `""` to turn the live map off |
| `MAPS_TILE_DETAIL_URL_NAME` | `"api-plane-tile-detail"` | Route name of the room panel's detail route. Set to `""` and the panel shows only what the tile feed carries |

---

## Canonical directions

Only exits whose key or an alias matches a canonical direction participate in layout —
free-form/flavor exits ("a rickety ladder") are ignored entirely, which is what makes an
auto-growing grid possible without banning creative exits. Both the abbreviation and full name
are registered for every direction (`n`/`north`, `u`/`up`, ...), since `dig north=New Room`
creates the full name with no alias.

`in`, `out` and `o` are directions with no offset: they give an exit a tag and its synonyms
but never move or place a room. `direction.get_offsets()` and `resolve()` return layout
directions only. Whether a cell is a portal is still decided by geometry alone (see below).

### Exit tags

With `MapsExitMixin`, every exit gets a tag, first match wins:

1. **Declared:** its key or an alias is a direction name. `Salt Flats;n` is `<N>`.
2. **Map:** its two rooms are one cell apart on one plane, one aligned floor apart, or
   directly linked by a parent-space relationship. An inferred direction must be unique in
   the room. Only exits everyone can see (the default view lock) that don't lead into a staff
   or secret room (`room_type == "staff"` or `allow_teleport == "secret"`) take a direction this
   way, so a tag never reveals a secret passage or points at a room hidden from every player.
   `MAPS_ROOM_VISIBILITY` is never consulted here, so a room only a game's hook hides, such as
   a private home, still gets map tags. An exit left out this way still counts, so it can't hand
   its direction to a sibling.
3. **Alias:** its shortest alias, up to `MAPS_EXIT_TAG_MAX_LENGTH` characters: `<LADDER>`.
4. No tag.

Tags list in compass order — N NE E SE S SW W NW UP DOWN IN OUT — then the rest
alphabetically. Every tag works as a command: a declared or map tag adds its direction's names
(`n` and `north`, `o` and `out`) to the exit's triggers. Declaring either form makes both work.

```
dig Salt Flats = Salt Flats;n;flats, Hot Springs;s
```

gives `Exits: <N> Salt Flats and <S> Hot Springs` in the room you dug from; `salt flats`,
`flats`, `n` and `north` all take you there. The tag is shown beside the name and is not part
of it: the exit is still called "Salt Flats", and the tag never reaches its key or aliases.

**A map tag never moves a room.** Layout, the auto-placer, `+map/reflow` and the placement
checks read declared directions only. Exit commands follow the map: placing, moving or
removing a tile rebuilds the commands of the exits around it, after commit.

`+map/exits [<room>]` (staff) lists a room's exits with their tags, where each tag came from
and the names that work. `+map/check` also reports declared directions that disagree with the
map, triggers two exits in one room share, and exit names that begin with a tag.

Vertical exits (`u`/`d`) move within the source plane's *zstack* — a label shared by planes that
represent aligned vertical layers (e.g. an `"overworld"` zstack with `elevation` -1/0/+1 for
underground/surface/sky). A blank `zstack` marks a standalone plane (a city interior reached
through a portal); vertical exits from a standalone plane don't participate in layout.

### Portals

An exit whose destination room is placed on a **separate coordinate space** — any other plane,
except a floor of the source plane's own stack — makes its room's cell a portal. Portals link
both ways: a staff-built city, a world stack and an interior all portal to each other, and an
interior's way out portals back. Floors of one stack are never portals; `u`/`d` reach them.

The tile feed carries a `portals` list per tile, one record per destination room ordered
by room name. Each record includes `plane_id`, `destination_name`, `direction` and
the visible `exit_names`. Each portal is filtered for the
viewer on its own: an archived plane, a plane the viewer can't see, or a hidden destination
room drops only that entry, and for players so does an exit without the default view lock.
The tooltip names the room and portals, with directions where available
("Consulate Hall · Consulate Lobby (in)"). A directional marker requires agreement across
all visible portals. The room panel has one **Go to** link per destination and shows the
visible door names when they differ from the room name.

**Activity inside.** A portal cell also carries what is going on in the places its `in`
portals lead into (exits into a plane nested under this one, see
[Coordinate-space nesting](#coordinate-space-nesting)): the people there, as a count, live
scenes, roleplay happening now and upcoming events. It covers the target plane and the
other floors of its stack, one level deep; portals out of an interior are never followed,
and `out` or `neutral` portals add nothing. Every room inside passes the same visibility
rules as a tile: a floor or room the viewer can't see adds nothing, not even to a count,
and is never asked about. See [Activity inside a portal](#activity-inside-a-portal).

---

## Programmatic API

```python
from evennia_maps import placement, layout
from evennia_maps.models import MapPlane, RoomTile

plane = MapPlane.objects.create(name="Overworld")
tile = placement.place_tile(room, plane, 0, 0, actor=character)

# Reflow: BFS from an already-placed room, moving everything reachable
# via canonical exits to its geometrically-correct position.
result = layout.plan(room)  # dry run — no writes
placement.apply_plan(result, actor=character)  # writes exactly what plan() promised
```

`place_tile`/`move_tile`/`place_relative` all return either the written `RoomTile` or a
`placement.Conflict` (never raise on a held cell) — check `isinstance(result, placement.Conflict)`
before treating the return value as a tile.

---

## Web surface

Install the extra, then mount the routes:

```
pip install -e "evennia_maps[web]"
```

```python
# web/urls.py
urlpatterns += [
    path("map/", include(("evennia_maps.urls", "evennia_maps"))),
    path("api/v1/", include("evennia_maps.api.urls")),
]
```

Include the website routes **namespaced** as above — the templates reverse their own
routes through the `evennia_maps` namespace. Include the API router **without** a
namespace, or point `MAPS_TILES_URL_NAME` at whatever name you give it: the live map
page finds its tile feed by reversing that name, and renders an explanatory notice
rather than an empty canvas when it does not resolve.

| Route | Name | What it is |
|---|---|---|
| `/map/` | `evennia_maps:plane-list` | Paginated list of non-archived planes |
| `/map/<pk>/` | `evennia_maps:plane-detail` | Static inline-SVG grid; works with JavaScript off |
| `/map/<pk>/live/` | `evennia_maps:plane-live-map` | Leaflet map with elevation and overlay controls |
| `/api/v1/planes/` | `api-plane-list` | Plane list, with a visible-tile bounding box |
| `/api/v1/planes/<id>/tiles/` | `api-plane-tiles` | Paginated tile feed |
| `/api/v1/planes/<id>/tiles/<room_id>/detail/` | `api-plane-tile-detail` | One room's panel, for the requesting viewer. See [The room panel](#the-room-panel) |

The API viewsets carry their own authentication, permission, pagination and filter
classes, so they do not depend on your project's global `REST_FRAMEWORK` settings.
Tiles require an authenticated account; the SVG page does not. Anonymous visitors
to a live-map URL are redirected to that plane's static SVG map, after the same
plane visibility checks. Any authenticated account can open the live map without
selecting a character; room visibility still follows the existing viewer rules.

**Leaflet is loaded from a CDN** (unpkg, 1.9.4, with an SRI hash) by
`plane_live_map.html`. Nothing is vendored into this package. If your site runs
without third-party CDN access, override that template and serve Leaflet yourself —
the static SVG map has no JavaScript dependency at all.

### Terrain display

`MAPS_TERRAINS` sets how each resolved terrain key looks:

```python
MAPS_TERRAINS = {
    "salt_pan": {"label": "Salt pan", "color": "#ece7dc", "sprite": "/static/terrain/salt_pan.svg"},
    "scrub": {"label": "Dry scrub", "color": "#8a7a4a"},  # colour only: a tinted swatch
}
```

- **sprite** draws over the cell, at any size; the map scales it. It falls back to
  `MAPS_TERRAIN_TILESET`, then to a swatch.
- **color** fills a cell with no sprite and colours its legend chip. Only hex
  values (`#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`) are used; anything else falls back
  to the default swatch, since the value reaches SVG attributes.
- **label** names the terrain in tooltips and legends. It defaults to the key in
  sentence case (`salt_pan` → "Salt pan"). Keys are data; labels can change freely.

Both maps show a terrain key for the terrains present on the plane. The live map adds
a hover highlight that keeps the terrain's hue, a tooltip with the room, terrain,
region and activity badges ("N here", "Live scene", "RP happening now", "Event soon",
"Lore here", hangout type),
and a **Room list** button beneath the map. The list shows every visible room grouped
by region, each a button that opens the room's panel, which is the keyboard and
screen-reader route to everything the map shows.

### Blending terrain edges

By default each cell is a square of its terrain. List the terrains that should blend,
and they meet along a drawn edge instead, on both maps:

```python
MAPS_TERRAIN_BLEND = ["water", "scrub", "forest"]
```

- **The order is the drawing order**, lowest first: where two meet, the later one
  draws over the earlier one. It is not `MAPS_TERRAIN_PRECEDENCE`, which decides the
  one terrain a room with several tags shows.
- **A terrain you leave out keeps crisp square edges**, and its neighbours don't spill
  onto it. That suits enclosed places such as a hall. A room with no terrain is always
  crisp.
- **You need no extra art.** One set of edge shapes ships with the contrib and applies
  to each terrain's sprite, or to its colour if it has none.
- **Neighbours go by grid position**, diagonals included, on the same plane. Exits
  don't matter, and floors never blend into each other.
- **A hidden room counts as an empty cell.** Edges are worked out from the rooms this
  viewer may see, and terrain runs straight to the border beside an empty, hidden or
  crisp cell.

A good sprite for blending is square and opaque, repeats without a seam, and has no
border drawn into it. Every cell shows the whole sprite in the same place; only its
edges change.

A portal cell on the live map looks the same either way, and its terrain still shapes
its neighbours' edges.

**In the tile feed**, every tile has a `blend` field:

| Value | Meaning |
|---|---|
| `null` | blending is off |
| `{"rank": null, "corners": []}` | a crisp square |
| `{"rank": 1, "corners": [[[1, 24]], [[0, 24], [0, 28], [1, 29]], …]}` | blends (here, a lower terrain lies to the east) |

`rank` is the terrain's place in the setting, from 0. `corners` covers the cell's
corners clockwise from the north-west. Each lists the pieces to draw around that corner
point as `[rank, shape index]`, lowest first; a rank can appear more than once. Shapes
come from `blending.edge_shapes()`. Each is an SVG path fragment for a block one cell
wide, centred on the corner point:

- **0 to 15** cover a whole block, when all four cells around the point blend. The index
  adds up the corners covered: north-west 1, north-east 2, south-east 4, south-west 8.
- **16 to 31** cover one cell's quarter, when any of the four doesn't. The index is
  `16 + 4 × corner + 2 × next + previous`, corners counted from 0 clockwise from the
  north-west. `next` is 1 if the border with the next corner clockwise is a drawn edge,
  and `previous` likewise.

Take a rank's sprite or colour from any tile with that rank, portal cells included. The
data covers the whole plane before it is split into pages, so a client that draws one
page alone may meet a rank whose tile is on another page.

If you override `plane_live_map.html`, copy its `data-blend-shapes` attribute too.
Without it the live map draws square cells.

### Activity layers and refresh

The live map's layer control lists four overlays:

- **Active now** (on by default) puts one glow around each cell where something is
  happening now: a live scene (`has_active_scene`) or roleplay happening now
  (`rp_now`, from `evennia-rptracker`), in the cell's own room or, for a portal cell,
  in a visible room inside a place its `in` doors lead into (`inside`, see
  [Activity inside a portal](#activity-inside-a-portal)). The glow is stronger the
  more people are in the active rooms: the `present` count the viewer is shown if
  the cell's own room is active, plus `inside.active_present_count`. Presence alone,
  here or inside, never lights a cell. It is the same glow whichever started it, and
  the tooltip says which ("Live scene", "RP happening now", "RP happening now
  inside, via Consulate Lobby"). The highlighted border stays for a live scene in
  the cell's own room only. It is drawn in a Leaflet pane of its own above the
  tiles, never takes the pointer, scales its width with zoom, and sits just outside
  the cell, so a live scene's border stays visible inside it. A thin dark casing
  just outside the glow keeps it visible on light terrain.
- **Recent activity** (off) is a circle per cell sized by the hours of roleplay there
  in the last 90 days (`recent_rp_seconds`), or, when the feed has no RP weight, by
  the scenes logged there in that time (`recent_scene_count`).
- **Lore pins** and **Hangouts** (off).

A portal cell's tooltip and room-list entry count people inside next to those here
("2 here · 5 inside", or "5 inside"), and add "Live scene inside, via …", "RP
happening now inside, via …" and "Event soon inside, via …", naming each interior
after its door's destination room. Its panel has one "Inside, via …" section per
interior with anything going on: a summary, live scene and event links, and "Map
inside, via …", a link to that interior's live map. Nobody inside is ever named.

An activity key, stacked above the terrain key, says what each activity layer that
is on measures, as text. On a narrow or short screen, or on any screen where, open,
they would reach the layer control (a map with many floors or terrains), both keys
start closed, so they stay clear of it.

The live map fetches the tiles of the floor on show again every minute while its tab
is visible, and once when the tab regains focus or becomes visible. Nothing is
fetched while the tab is hidden. A refresh updates tooltips, badges, overlays and the
room list in place: the open room panel, the map position and the keyboard focus stay
where they are. An open panel's "Inside, via …" sections are rebuilt from the new
tile, with the focus kept on the same link while it is still there. A failed refresh keeps the last data and tries again next time. The
map asks for 500 tiles a page (the API's maximum), so a refresh is one request for a
plane of up to 500 tiles; larger planes take one request per 500 tiles.

### Activity inside a portal

Every tile in the feed has an `inside` object, at its empty value when the cell has no
`in` portal:

```json
"inside": {
  "present_count": 5,
  "active_present_count": 2,
  "has_active_scene": true,
  "rp_now": false,
  "active_scenes": [{"id": 5, "title": "..."}],
  "upcoming_events": [{"id": 9, "title": "..."}],
  "interiors": [
    {"plane_id": 7, "via": "Taproom", "present_count": 5, "active_present_count": 2,
     "has_active_scene": true, "rp_now": false, "active_scenes": [...], "upcoming_events": [...]}
  ]
}
```

- `interiors` has one entry per nested coordinate space the cell's `in` portals reach,
  in portal order. An interior is named after the room its door leads into: `via` is
  the `destination_name` of the first `in` portal on the cell that reaches it (the
  "Go to" label). `plane_id` is that portal's plane, for a link to its map. The
  interior plane's own name is never sent. An interior with nothing going on is still
  listed, at zero.
- The cell-level fields sum over the cell's distinct interiors: two doors into one
  tavern count it once. Booleans are ORed, lists merged.
- Maps decides how each overlay key rolls up; providers just answer per room:

  | Overlay key | Rolls up as |
  |---|---|
  | `present` | `present_count` (names are never copied) and `active_present_count` (people in rooms with a live scene or RP now) |
  | `has_active_scene` | `has_active_scene` (OR); marks the room active |
  | `active_scenes` | merged, deduped by `id` |
  | `rp_now` | `rp_now` (OR); marks the room active |
  | `upcoming_events` | merged, deduped by `id` |
  | `recent_rp_seconds`, `recent_scene_count`, `recent_scenes`, `has_lore`, `primary_region`, `hangout_type`, anything else | not rolled up |

- Merged lists are not sorted: rooms are walked by floor elevation, then north to south,
  west to east, and each room's list is appended in the provider's order (soonest first,
  for the calendar); the first occurrence of an `id` wins. So an event in a room walked
  later comes after one in a room walked earlier, even if it is sooner.
- The cell's own fields (`present`, `has_active_scene`, `rp_now`, ...) stay its own
  room's. `inside` is kept out of `portals`, so activity changing inside never redraws
  the cell's shape.

The feed's single `collect_tile_overlays` send covers the plane's rooms and every visible
room inside. With a `.many` batch form, plane and room visibility for rooms inside are
asked in batch, so the feed's cost is flat in the number of portal cells and rooms inside.
The default rule reads each room's flags through Evennia's attribute cache: flat once the
cache is warm, about two queries per never-seen room after a restart. A rule without
`.many` is asked room by room (see [Privacy](#privacy)).

### Browsable API with Evennia's API disabled

With `REST_API_ENABLED = False`, mounting this router still serves JSON, but
Evennia's global `rest_framework/api.html` theme tries to reverse the absent
`api:openapi` and `api:redoc` routes when a browser requests HTML. Add a
game-level override at **`web/templates/rest_framework/api.html`**:

```django
{% extends "rest_framework/base.html" %}
{% block userlinks %}
  {{ block.super }}
  {% url 'api:openapi' as openapi_url %}
  {% url 'api:redoc' as redoc_url %}
  {% if openapi_url %}<li><a href="{{ openapi_url }}">Schema</a></li>{% endif %}
  {% if redoc_url %}<li><a href="{{ redoc_url }}">Documentation</a></li>{% endif %}
{% endblock %}
```

Extend DRF's `base.html` directly; extending `rest_framework/api.html` inherits
the unconditional Evennia links again. The `as` form makes each reverse
optional, so this override also works when Evennia's API is enabled later.
The game template directory must precede app templates in your Django template
loader configuration (the standard Evennia game scaffold already does this).
Restart the web server and check an authenticated HTML request to the router
root and resource list; successful JSON responses alone do not verify this.

### Privacy

A map tile exposes an individual room's identity **and its position**, so tiles for
rooms flagged `room_type == "staff"` or `allow_teleport == "secret"` are dropped for
non-staff visitors, on the SVG page and the API alike. Tile *counts* are staff-only for
the same reason — a count tells a player exactly how many rooms they are not being
shown. `MAPS_ROOM_VISIBILITY` replaces the rule wholesale; a configured-but-unusable
value **hides every room** rather than falling back to the default, because a game only
overrides this when its rules are *stricter*, and silently reverting on a typo would
publish exactly what the operator was trying to withhold.

Where Maps needs many answers at once (portal destinations and the rooms inside portal
cells), it asks in batch:
`permissions.rooms_web_visible(rooms, viewer)` and
`permissions.visible_plane_ids(planes, viewer=..., staff=...)` give exactly the answers
`is_room_web_visible` and `is_plane_visible` give one by one. Their cost depends on the
rule:

- Without `MAPS_ROOM_VISIBILITY`, each room's `room_type`/`allow_teleport` flags are read
  per room through Evennia's attribute cache. That costs no queries when the cache is
  warm, and about two queries per never-seen room after a restart.
- A `MAPS_ROOM_VISIBILITY` callable with a `.many` batch form is called once per batch
  (see the Settings table for its contract). A batch that fails hides every room in it.
- A callable without `.many` is asked room by room, and a plane's rooms only until the
  first visible one. For portal destinations, that is no more often than before. But
  every room inside a portal cell's interiors is then one call per tile-feed request
  (every minute, per viewer), so a rule that costs a query per room should offer
  `.many` to keep the feed's cost flat.

### Off-map room types

`MAPS_UNMAPPABLE_ROOM_TYPES` and `MAPS_ROOM_VISIBILITY` sound similar and do
opposite things. Visibility **hides a tile that exists**; this setting **stops the
tile existing**. For a room that is not part of the physical world at all — an OOC
lounge, a chargen suite — hiding is the wrong tool: the row still holds its cell
under the `(plane, x, y)` unique constraint, `layout.plan()` still routes around
it, and `+map/check` still reports it, leaving an invisible occupied hole in the
grid.

It is enforced on exactly one path, the exit-creation listener, because that is
the one placement nobody asked for — the tile is a side effect of `dig`. A builder
who types `+map/place` on such a room meant it, so the command is left alone and
`+map/check` reports the tile instead. Block the accident, report the decision.

This is game cosmology, not privacy, which is why it is configuration and defaults
to empty while the `"staff"` / `"secret"` privacy flags stay hardcoded and
fail-closed.

If you also run `evennia-regions`, point `MAPS_ROOM_VISIBILITY` and
`REGIONS_ROOM_VISIBILITY` at the same callable. The two contribs deliberately keep
their own copy of this predicate rather than depending on each other, and a room hidden
on one surface but named on the other is not hidden.

---

## Overlays: how other contribs light up the map

`evennia_maps` knows where rooms are. It knows nothing about scenes, lore, events or
regions — and must not, because most of what those would put on a map carries a privacy
rule only the owning domain can apply correctly. A scene's room id is a bare pk with no
privacy dimension; pin a marker from it and a view-private scene announces itself to
every visitor.

So the map **asks** instead. Once per render — never per tile — it sends
`collect_tile_overlays` with the room ids being drawn and whether the caller is staff.
Each installed partner answers for the rooms it has data about, under its own privacy
rule, and the answers are merged. There is nothing to configure: install a partner and
its overlay appears, uninstall it and the overlay is simply absent.

The calendar's ``is_staff_event`` flag is a public lottery RSVP mode, not a
privacy tier. Calendar overlays therefore return those events to both player
and staff renders; providers continue to own their domain-specific privacy
rules.

| Overlay key | Provided by | Rendered as |
|---|---|---|
| `primary_region` | `evennia-regions` | Tile label and link to the region page |
| `has_active_scene` | `evennia-scenes` | Highlighted tile border, "Live scene", and the Active now glow |
| `active_scenes` | `evennia-scenes` | Live log links in the room panel and static map |
| `recent_scene_count` | `evennia-scenes` | Recent activity layer, when no `recent_rp_seconds` is answered |
| `recent_scenes` | `evennia-scenes` | Log links in the room panel |
| `has_lore` | `evennia-lore` | Lore pin layer |
| `upcoming_events` | `evennia-calendar` | Event links in the room panel |
| `present` | `evennia-social` | "N here" in the tooltip, names in the room panel, and the Active now glow's strength; on a portal cell, "N inside" for the rooms inside, counted, never named (live map only) |
| `rp_now` | `evennia-rptracker` | "RP happening now" and the Active now glow (live map only) |
| `recent_rp_seconds` | `evennia-rptracker` | Recent activity layer, in hours of roleplay |
| `hangout_type` | *(read locally)* | Hangout marker layer |

The live map also sends `viewer`: the character the visitor is playing on the
website (`evennia_links.characters.web_character`), or `None`. The SVG map never
sends one. Providers that don't need it ignore it through `**kwargs`.

`present` lists the connected characters in a room. The provider has already applied
its presence rule (players see only characters who are findable, or who are in the
same room as the viewer's connected character; staff see everyone with a marker), so
the map shows what it's given. It appears only on the live map, whose tile API
requires a login. The SVG map can be served to logged-out visitors, so it never shows
who is where.

`rp_now` marks rooms where roleplay is happening now. Like `present` it is about who
is somewhere now, so it reaches only the live map. `recent_rp_seconds` is answered for
the whole feed or not at all: a provider that answers it (even with no rooms) owns the
Recent activity weight, and every tile carries a number. When no provider answers it,
the tile feed sends `null` and the map falls back to `recent_scene_count`.

`hangout_type` is the exception: a bare room attribute with no table and no privacy
rule, read duck-typed exactly as `terrain_tags` is. It happens to be an
`evennia-social` room attribute, but this contrib neither depends on nor checks for
that contrib.

### Writing a provider

```python
# yourcontrib/integrations/maps.py
def provide(sender, room_ids, staff, **kwargs):
    """One bulk query per overlay. Never per tile."""
    return {"has_lore": {rid: True for rid in _rooms_with_lore(room_ids, staff=staff)}}
```

```python
# yourcontrib/apps.py ready()
maps_label = getattr(settings, "YOURS_MAPS_APP_LABEL", "evennia_maps")
if apps.is_installed(maps_label):
    from evennia_maps.signals import collect_tile_overlays
    from yourcontrib.integrations import maps as maps_overlays

    collect_tile_overlays.connect(
        maps_overlays.provide, dispatch_uid="yourcontrib.tile_overlays"
    )
```

Keep the `evennia_maps` import **inside** the gated branch, so a game without the map
never imports it. Three rules for providers:

1. **One bulk query per overlay, flat in tile count.** A 500-room plane renders in one
   request; a provider that looks something up per tile turns that into 500.
2. **Write disjoint keys.** Receiver order is not guaranteed, so two providers claiming
   the same key is a bug in the providers, not something the map arbitrates.
3. **Apply your own privacy rule** using the `staff` flag. The map will not second-guess
   you, and cannot.

A provider that raises is logged and skipped — its overlay goes absent and the map
still renders. Outbound links are reversed from `MAPS_OVERLAY_URL_NAMES` (defaults:
`evennia_regions:room-detail`, `evennia_regions:region-detail`,
`evennia_scenes:scene-detail`,
`evennia_calendar:calendar-event-detail`); a name that does not resolve renders as
plain text instead of a broken link.

**Installing a partner is not the same as mounting it.** The overlay data arrives as
soon as the partner app is in `INSTALLED_APPS` — the *link* out of the tile popup needs
that partner's website URLconf mounted too, because `overlay_url_templates()` reverses
each role and silently drops the ones that do not resolve. Install `evennia-scenes`
without mounting `evennia_scenes.urls` and recent logs render as unlinked text, with no
error anywhere to explain it. If you want the links, mount the pages.

---

## The room panel

Clicking a tile on the live map, or its button in the room list, opens a panel for that
room: beside the map on a wide screen, a bottom sheet on a narrow one. It closes with
its button or Escape, and focus goes back to the room-list button that opened it.

A portal cell opens the same panel, scenes and events included, with one **Go to
<destination>** link per portal. The links come from the tile feed's `portals` list, already
filtered for the viewer, and open the destination plane's live map.

The tile feed stays small, enough for tooltips and pins. The panel asks the detail
route about **one room**, which is where content that depends on who is looking can
live. The route 404s for a room that isn't on the plane or that the caller may not see,
using the same visibility rule as the tiles.

The panel has two sources:

- **Overlays, for one room.** The route collects `collect_tile_overlays` for the one
  room, with the viewer, and shows the room's description excerpt, terrain, region,
  who's here, live scenes, recent logs and upcoming events, each linked where the
  partner's pages are mounted.
- **Sections, from `collect_tile_detail`.** A partner returns whole blocks the map
  renders without knowing what they mean, so a new partner adds one without a maps
  release.

```python
# yourcontrib/integrations/maps.py
def provide_detail(sender, room_id, room, staff, viewer=None, **kwargs):
    return {
        "yours": {
            "title": "Notices",                # required
            "order": 70,                       # lower sorts first; default 100
            "summary": "Two notices here.",    # optional line under the title
            "items": [                         # optional
                {"label": "Gate closed", "url": "/notices/4/", "note": "until dusk"},
                {"label": "Sealed order", "locked": True},
            ],
        }
    }
```

Connect it the same way as an overlay provider, and look the signal up with `getattr`
so your contrib still loads beside an evennia-maps older than 0.9:

```python
from evennia_maps import signals as maps_signals

collect_tile_detail = getattr(maps_signals, "collect_tile_detail", None)
if collect_tile_detail is not None:
    collect_tile_detail.connect(maps_detail.provide_detail, dispatch_uid="yourcontrib.tile_detail")
```

The map validates sections rather than trusting them:

- a section without a title, or an item without a label, is dropped;
- a URL that isn't a site-relative path (`/...`) is dropped;
- each section keeps at most 25 items;
- every string is set as text, never as markup.

As with overlays, a provider that raises is logged and skipped, and its privacy rule
is its own. One collect costs the same however big the plane is.

Shipped sections, in display order:

| Section | Provided by | Shows |
|---|---|---|
| `lore` (40) | `evennia-lore` | Entries tied to the room's region; the ones the viewer's character knows are linked, public ones it doesn't are listed locked, restricted ones it doesn't are only counted |
| `plots` (50) | `evennia-plots` | Plot threads with a scene in this room, under scenes' and plots' privacy rules |
| `resources` (60) | `evennia-rp-resources` | What gathering in this terrain can turn up, once resources are revealed |

Without the detail route (`MAPS_TILE_DETAIL_URL_NAME = ""`), or if the request fails,
the panel shows what the tile feed already carries and no sections. A game template
from before the panel, with no `<aside id="evennia-maps-panel">`, gets a plain popup
naming the room.

---

## A worked example

`example_game/` in this repo is the reference wiring, and the only place the whole seam
can be shown working: it installs this contrib together with `evennia-regions`,
`-scenes`, `-lore`, `-calendar`, `-social`, `-rptracker` and `-building`, so all seven
overlay providers are present at once.

| What | Where |
|---|---|
| Settings, staff lock, terrain precedence — and **no overlay settings at all** | `server/conf/settings.py` |
| The four website includes and the two DRF routers | `web/website/urls.py`, `web/urls.py` |
| `MapsRoomMixin` on the game's Room typeclass | `typeclasses/rooms.py` |
| `MapsExitMixin` on the game's Exit typeclass, ahead of Building's | `typeclasses/exits.py` |
| A seeded plane: one hand-placed origin tile, five more derived by `layout.plan()` | `world/sandbox/management/commands/seed_sandbox.py` |
| Proof that one collect returns all eleven overlay keys, from seven different contribs | `world/sandbox/tests.py::TestMapOverlaySeam` |
| The room panel for a seeded room, with lore, plots and resources sections from real partners | `world/sandbox/test_map_panel.py` |

That last one cannot live in this contrib's own suite, which has no partner contribs to
install — its overlay tests connect fakes instead, and deliberately detach whatever the
host game connected so they keep testing the map rather than the ecosystem.

## Theming

Every colour in this contrib's stylesheet is a shared `--evennia-color-*`
token with its usual colour as the fallback, so the pages look the same
until your game sets one. Set them on `:root` in your own stylesheet to
retheme these pages along with the other contribs'. The token list and an
example are in [evennia-accessibility's README](../../utils/evennia_accessibility/README.md#theme-tokens).

The map has its own palette as well, as `--evennia-maps-*` properties with
these defaults. Leaflet draws some live-map cells itself, with colours set from
script rather than CSS, so the script reads `tile`, `edge`, `hover`, `active`,
`portal` and `portal-fill` from the same properties when the map loads.

| Property | Default | Used for |
|---|---|---|
| `--evennia-maps-canvas` | `#1b1b1b` | the live map's background, hangout marker text, the dark casing outside the Active now glow |
| `--evennia-maps-tile` | `#3a3a3a` | a cell whose terrain has neither art nor a colour |
| `--evennia-maps-edge` | `rgba(255, 255, 255, 0.25)` | cell edges, the terrain and activity keys' borders |
| `--evennia-maps-frame` | `rgba(255, 255, 255, 0.15)` | the border around either map |
| `--evennia-maps-hover` | `#ffffff` | the edge of the cell under the pointer and, with blending on, the light wash over it |
| `--evennia-maps-active` | `#ffce54` | the edge of a cell with a scene running, portal cells included |
| `--evennia-maps-now` | `#00e5ff` | the Active now glow around a cell; keep its hue apart from `--evennia-maps-active` so a live scene's border still shows inside the glow (the Hangouts pin is a near-cyan too, but a lettered circle in the corner) |
| `--evennia-maps-portal` | `#b39ddb` | a portal cell's edge and arrow |
| `--evennia-maps-portal-fill` | `#2b2536` | a portal cell's fill (script only); use an opaque colour |
| `--evennia-maps-swatch-edge` | `rgba(255, 255, 255, 0.35)` | legend swatch borders |
| `--evennia-maps-badge-bg` | `#2d2d2d` | tooltip badges |
| `--evennia-maps-panel-bg` | `rgba(27, 27, 27, 0.9)` | the terrain and activity key panels |
| `--evennia-maps-panel-text` | `#f0f0f0` | text on badges and the keys |
| `--evennia-maps-error` | `rgba(255, 128, 128, 0.4)` | the load-error banner's border |
| `--evennia-maps-heat` | `#ff7043` | the Recent activity layer |
| `--evennia-maps-lore` | `#ffd54f` | lore pins (a cell's top-right corner) |
| `--evennia-maps-hangout` | `#80cbc4` | hangout markers (a cell's top-left corner) |

Terrain colours come from `MAPS_TERRAINS`, not from these.

## Guide pages

The staff-only [`maps-staff`](guides/maps-staff.md) page covers staff tasks, command permissions, safe changes, privacy and review queues. It stays readable by guide staff before player systems are revealed.

The `guides/` directory holds player and staff guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `map`. They explain the
system to players in general terms, without exact numbers, and link only to
pages this contrib or its required dependencies ship. With evennia-guides
installed they appear on its web guide; without it they're ignored. To restate
one for your game, add a page with the same key to `GUIDES_DIRS`.

---

## Version history

See [CHANGELOG.md](CHANGELOG.md).


## Private previews and cross-plane transplants

`MAPS_ROOM_VISIBILITY` also accepts `(room, viewer) -> bool` (including a
keyword-only `viewer`); the original `(room) -> bool` form remains supported.
The viewer is the selected character on web requests, the caller in-game,
and `None` for anonymous/public rendering. Errors hide the room. Staff keep
the existing command/web staff override; the callback need not implement it.
If regions is installed, set `REGIONS_ROOM_VISIBILITY` to the same callback.

A callback whose rule costs a query per room should also offer the batch form
`callback.many = many(rooms, viewer) -> {room.pk: True | False | None}`, the
contract Evennia Links' `room_visibility_many` uses (evennia-building's
`room_visibility` already has one). Maps then answers portal destinations and the
rooms inside portal cells in a fixed number of calls, however many there are: up
to two batches for portal destinations and up to two for the rooms inside, per
tile-feed request. The batch form must give the same answers the single form gives;
`None` hides the room, and any other non-boolean value, a pk the mapping doesn't
hold (a defaultdict's default is not an answer) or an exception hides every room
in the batch (logged). Regions ignores `.many`.

`MapPlane.visibility_room` optionally anchors **plane access** to a room's
visibility. This guards names, direct URLs, empty planes, floor lists, portal
markers and API metadata before tiles are filtered. Existing planes with no
anchor keep their existing behavior. Deleting an anchor cascades to its planes
and map tiles, so an orphaned draft cannot become public accidentally; other
rooms are not deleted. Access to a plane never implies permission to edit it.

```python
from evennia_maps.placement import create_private_stack

# First set entry_room's privacy flags/ACL in your project's service.
plane = create_private_stack(entry_room, "A private draft", actor=proposer)
```

Each stack has a unique label and supports vertical layout. Floors created by
`resolve_stacked_plane` or auto-placement inherit the privacy anchor. Room
visibility still applies separately, so private floor rooms also need your
project's flags/ACL. After approval, the project service changes those rules
deliberately. Portals don't depend on the anchor: an exit onto any other
plane except a floor of the same stack is a portal, anchored or not.

```python
from evennia_maps.transplant import plan_transplant, apply_transplant

preview = plan_transplant(
    frontier_rooms, entry_room=entry, anchor_room=anchor, direction_name="north"
)
# preview.moves: room, target plane (possibly PendingPlane), x, y
# preview.conflicts: blockers; preview.adjacency: unconnected room pairs
if not preview.conflicts:
    apply_transplant(preview, actor=reviewer)
```

The planner is read-only, including missing destination floors. It translates
only the explicit room set, preserves relative coordinates/elevations, checks
internal compass geometry, and reports pins, collisions, occupied attachment
directions and archived planes. A standalone target cannot accept multiple
floors. Adjacency includes configured compass/vertical neighbors, excludes
already connected pairs and the intended entry/anchor connection, and warns
without blocking. Source and target coordinate spaces must differ.

Application re-plans under a transaction and rejects changed source tiles,
anchor coordinates, target occupancy/floors, pins or relevant exits. Every
selected tile moves or none does; tile primary keys survive. Destination floor
creation rolls back with the move, and tile notifications run after commit
(and disappear on an outer rollback). Catch `ValidationError` for conflicts
or stale previews and `IntegrityError` for concurrent cell claims, then request
a fresh preview. Database row locks serialize cooperating writers where
supported. Signals do not promise durable external delivery.

These are trusted service helpers: callers must authorize their actor, choose
and freeze the submitted room set, and handle project review. They create no
attaching exits, rooms, ownership or Jobs decisions. Construction commands and
project lifecycle belong to the consuming building package.

The plan is a full geometry report for trusted callers. A player-facing build
check must redact hidden neighbor identities before rendering it. The sandbox
report is Builder-only.

### Coordinate-space nesting

An aligned stack or standalone plane may have one immediate parent space and
one canonical anchor room on that parent. Use `+map/nest <plane>=<anchor room>`
and `+map/unnest <plane>`. Stacks share the relationship across all floors.
The anchor should have a door to any floor of the child. Other doors directly
between the same spaces classify the same way, including doors back to a
different room on the parent. `+map/check` reports broken anchors and mismatched
declarations. The separate `visibility_room` continues to control map access.

The relationship supplies `in` or `out` for directly linked portal destinations.
Other cross-space portals are `neutral`. A single eligible exit may infer an
in/out tag and command without storing an alias.
