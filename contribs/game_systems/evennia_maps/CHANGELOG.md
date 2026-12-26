# Changelog — evennia-maps

All notable changes to `evennia-maps` will be documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.16.1] - 2026-12-25

- Page links on the map list come from the shared `evennia_links/_pagination.html`, and `evennia_maps/_pagination.html` is gone. They keep every other query parameter, show the total ("Page 2 of 5 · 93 planes"), and a wrong or out-of-range page number shows the first or last page instead of a 404. The web pages need `evennia_links` in `INSTALLED_APPS`.
- The map list shows 20 rows on a page instead of 25. `LINKS_WEB_PAGE_SIZE` changes it.

## [0.16.0] - 2026-12-24

### Added

- `MAPS_TERRAIN_BLEND` lists the terrains that blend, lowest first. They meet along a
  drawn edge instead of a straight line, on the static and the live map, with no extra
  art: one set of edge shapes applies to each terrain's sprite or colour. A terrain that
  isn't listed keeps crisp square edges. Unset, both maps look as before. See "Blending
  terrain edges" in the README.
- Edges are worked out from the rooms the viewer may see. A hidden room's neighbours are
  drawn exactly as if its cell were empty.
- The tile feed carries `blend` on every tile: null when blending is off, otherwise the
  pieces to draw at each corner of the cell. `build_svg_context()` returns the same data
  per tile, and the terrain layers as `art`.

### Changed

- With blending on, the live map draws terrain as one layer beneath the cells, and each
  cell is a transparent outline that keeps the border, hover, tooltip, live-scene border
  and click. A host that overrides `plane_live_map.html` needs its new
  `data-blend-shapes` attribute to get blended edges. A host that themes
  `--evennia-maps-portal-fill` should use an opaque colour, or terrain shows through.

## [0.15.0] - 2026-12-12

### Added

- The live map shows activity inside on portal cells: "2 here · 5 inside" (or "5
  inside") in the tooltip and room list, "Live scene inside, via …", "RP happening now
  inside, via …" and "Event soon inside, via …", named after the door's destination
  room; the Active now glow lights for a live scene or RP now inside, stronger with the
  people in the active rooms; and the room panel has an "Inside, via …" section per
  interior with its scenes, events and a link to its map, rebuilt on each refresh while
  the panel is open. The highlighted border stays for a live scene in the cell's own
  room only.
- The tile feed carries `inside` on every tile: activity in the places a cell's `in`
  portals lead into (the nested plane and the other floors of its stack, one level
  deep). It counts the people there (`present_count`, and `active_present_count` for
  those in rooms with a live scene or RP now), says whether a live scene or roleplay is
  happening now, and merges live scenes and upcoming events, per interior (`interiors`,
  each named `via` the door's destination room) and for the whole cell. Names are never
  rolled up, and the interior plane's name is never sent. Only rooms and floors the
  viewer may see count; one overlay send covers the plane's rooms and the rooms inside.
- `permissions.rooms_web_visible(rooms, viewer)` and
  `permissions.visible_plane_ids(planes, viewer=..., staff=...)`: the room and plane
  visibility checks for many rooms or planes at once, with the same answers as
  `is_room_web_visible` and `is_plane_visible`. With a `.many` batch form the cost is a
  fixed number of calls; the default rule reads attributes through Evennia's cache
  (free when warm), and a rule without `.many` is asked room by room.
- `MAPS_ROOM_VISIBILITY` may offer a batch form as its `.many` attribute,
  `many(rooms, viewer) -> {room.pk: True | False | None}` (the contract Evennia Links'
  `room_visibility_many` uses). `None` hides that room.

### Changed

- The tile feed checks portal destinations' planes and rooms in batch. A
  `MAPS_ROOM_VISIBILITY` callable with a `.many` attribute (such as evennia-building's
  `room_visibility`) is now asked in batch for portal destinations and the rooms inside
  portal cells; a batch that raises, leaves out a room (a defaultdict's default
  doesn't count as an answer), answers anything but `True`,
  `False` or `None`, or returns something other than a mapping hides every room in it
  (logged). A callable without `.many` is asked room by room: for portal
  destinations no more often than before, but every room inside a portal cell's
  interiors is one call per tile-feed request, so a rule that costs a query per room
  should offer `.many` to keep the feed's cost flat.
- The Activity key's Active now line now reads "a glow marks a live scene or roleplay
  happening now, in the room or inside a place its door leads into; it is stronger when
  more people are there."
- `collect_tile_overlays` from the live map's tile feed also lists the visible rooms
  inside nested planes behind the plane's `in` portals. Providers need no change.

## [0.14.0] - 2026-12-11

### Added

- The tile feed carries `rp_now` (roleplay happening now) and `recent_rp_seconds`
  (seconds of roleplay over 90 days, or `null` when no provider answers the RP
  weight), collected from `evennia-rptracker` through `collect_tile_overlays`.
- An **Active now** layer, on by default: one glow per cell with a live scene or
  roleplay happening now, stronger the more people are there. It has its own pane
  above the tiles, scales with zoom and sits outside the cell's edge. Tooltips and
  the room list say "RP happening now".
- An activity key, stacked above the terrain key, that says, as text, what each
  activity layer that is on measures. On a narrow or short screen, or on any
  screen where, open, they would reach the layer control (a map with many floors
  or terrains), both keys start closed, so they stay clear of it.
- The live map refreshes its tiles every minute while the tab is visible and once
  when it regains focus or becomes visible, updating tooltips, badges, overlays and
  the room list in place. The open room panel, the map position and keyboard focus
  stay put; nothing is fetched while the tab is hidden. Tiles are fetched 500 to a
  page.
- The `--evennia-maps-now` colour property, cyan (`#00e5ff`) by default so the
  glow never hides the amber live-scene border inside it. A 1px casing in
  `--evennia-maps-canvas` runs just outside the glow so it shows on light terrain.

### Changed

- The "Activity heatmap" layer is now **Recent activity**, off by default. It is
  sized by hours of roleplay when the feed carries `recent_rp_seconds`, otherwise by
  scenes logged, and its tooltip says which over the last 90 days.
- The "Scene now" badge is now "Live scene".

### Removed

- The live-scene tile's box-shadow glow and its `--evennia-maps-active-glow`
  property. A live scene keeps its border; the glow is the Active now layer's.

## [0.13.0] - 2026-12-10

- Add parent coordinate spaces for planes and aligned stacks, staff nesting controls, and structural in/out tags and portals.

## [0.12.0] - 2026-11-27

### Breaking

- The tile feed's `portals` list replaces `portal_plane_id`, with no compatibility field:
  one `{plane_id, destination_name}` per destination room on another coordinate space.
  `api.views.portal_target_planes_by_room()` is replaced by `portals_by_room()`.
- `direction.get_offsets()` returns layout directions only; the full table, `in`/`out`/`o`
  included, is `direction.get_directions()`.
- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.

### Added

- **Exit tags** (#183). The new opt-in `MapsExitMixin` gives each exit a tag, first match
  wins: a declared direction, a direction inferred from the map (neighbouring cells, only
  when exactly one exit fits and only for exits everyone can see), the shortest alias up to
  `MAPS_EXIT_TAG_MAX_LENGTH`, or none. An exit into a staff or secret room never takes a
  direction from the map. `MAPS_ROOM_VISIBILITY` is never consulted, so rooms only a game's
  hook hides (private homes, say) still do. The tag's direction names are added to the exit's
  triggers, so `<N> Salt Flats` answers `n` and `north`. Built commands are rebuilt when
  tiles or sibling exits change, and before matching when an exit was relinked or relocked.
  A map tag never moves or places a room.
- `MapsRoomMixin.get_display_exits()` lists `MapsExitMixin` exits with their tags in compass
  order (N NE E SE S SW W NW UP DOWN IN OUT), then the rest alphabetically.
- `in`, `out` and `o` as no-offset directions: they tag and trigger exits, never layout.
- Settings `MAPS_EXIT_TAG_FORMAT` and `MAPS_EXIT_TAG_MAX_LENGTH`.
- `+map/exits [<room>]` (staff): each exit's tag, tag source and triggers.
- `+map/check` reports, for games using `MapsExitMixin`: declared directions that disagree
  with the map, triggers shared by two or more exits in one room, and exit names that begin
  with a tag.
- `tile_removed` signal, sent after commit for every deleted `RoomTile` (unplace, reflow,
  plane and room cascades, the admin). Admin tile edits now send `tile_placed`.
- Portal cells open the room panel with one "Go to <destination>" link per portal; the
  tooltip names the room and its portals and keeps the room's terrain, region and badges.
  A live scene on a portal room turns its border to the active colour. Players get no portal
  for an exit without the default view lock; staff still do.
- Lore pins sit in a cell's top-right corner and hangout markers in its top-left, so they
  no longer cover each other or the portal arrow.

### Fixed

- A portal room's active scenes and upcoming events can be reached from the live map by
  mouse and keyboard (#225).
- A room chosen from the room list is centred once its panel has opened (#226).
- An unanchored standalone plane (a staff-built city) and a world stack now portal to any
  other world stack, so overworld → city → interior and back works by clicking. Floors of
  one stack still never count as portals.

## [0.11.0] - 2026-10-21

### Breaking

- Replace `+map/reflow/apply <#room>` with `+map/reflow <#room>=<token>`,
  using the token printed by `+map/reflow <#room>`. Tokens expire after 15 minutes
  and bind the staff character, origin, preview and relevant current tile state.
  Changed layouts require a fresh preview; confirmation remains atomic.
- Refuse stacked and unknown switches rather than ignoring extra switches.

## [0.10.4] - 2026-10-21

- Redirect anonymous live-map requests to the same plane's static SVG map after
  checking visibility. Authenticated accounts can use the live map without a
  selected character.

## 0.10.3 — 2026-10-20

- Add the staff-only `maps-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## 0.10.2 — 2026-10-18

- Guide pages: `map` explains that private places, such as homes and drafts, show only to characters allowed to see them, and planes or floors with nothing visible are left out entirely.

## 0.10.1 ? 2026-10-11

- Hide private floors without visible tiles, including names, details, API and pagination.

## [0.10.0] - 2026-10-10

- Added read-only cross-plane transplant previews, collision and adjacency
  reports, elevation translation, stale-plan checks and atomic application.
- Added privacy anchors on map planes and uniquely stacked private previews.
  Auto-created floors inherit their anchor. Deleting the anchor removes its
  map planes; existing unanchored planes retain their behavior.
- Added optional viewer-aware room visibility across commands, SVG/live pages,
  floor navigation, portal markers, API lists/details/tiles and bounds.
  Legacy room-only callbacks remain supported. Web previews use the selected
  character, including while disconnected in-game.
- Room-panel details use the same selected-character visibility rule as tiles,
  including private previews, and pass that viewer to partner providers.
- Portal markers now recognize separate interior stacks as well as standalone
  planes, while excluding ordinary floor transitions within a stack.

## [0.9.0] - 2026-10-10

- **Added:** a room panel on the live map, replacing the tile popup. Clicking a
  tile, or its button in the room list, opens it beside the map, or as a bottom
  sheet on a narrow screen. It shows the room's description excerpt, terrain,
  region, who's here, live scenes, recent logs and upcoming events, then any
  sections partner contribs add. It closes with its button or Escape, and focus
  returns to the room-list button that opened it.
- **Added:** the `planes/<id>/tiles/<room_id>/detail/` route (`api-plane-tile-detail`,
  `MAPS_TILE_DETAIL_URL_NAME`) and the `collect_tile_detail` seam. Partners return
  whole sections (title, order, summary, items); the map drops any section without
  a title, any item without a label and any URL that isn't site-relative, keeps 25
  items per section, and sets every string as text. The route 404s for a room
  that isn't on the plane or is hidden from the caller. Without the route the
  panel shows what the tile feed carries.
- **Added:** the live map's tile feed and room panel pass `viewer`, the web
  character from `evennia_links.characters.web_character()`, to
  `collect_tile_overlays` providers. Requires evennia-links 0.8.
- **Changed:** a game that overrides `plane_live_map.html` needs the new
  `<aside id="evennia-maps-panel">` block for the panel; without it a tile opens
  a plain popup naming the room.
- The `map` guide page describes the panel.
- **Fixed:** room-panel links reject backslashes and ASCII controls, which
  browsers can otherwise normalize into an external destination.

## [0.8.1] - 2026-10-10

- **Added:** a player guide page for evennia-guides, `map` (the in-game and web
  maps, the live map's notes, and what the map leaves out), in `guides/` and the
  package data. It describes the system in general terms, without exact numbers,
  and links only to pages this contrib or its required dependencies ship.
  Without evennia-guides it's ignored.

## [0.8.0] - 2026-10-10

- **Added:** every colour in the stylesheet is a shared `--evennia-color-*` theme
  token with its previous colour as the fallback, so a host stylesheet that
  sets the tokens on `:root` rethemes this contrib's pages along with the
  others. Nothing changes until a host sets one. The token list is in
  evennia-accessibility's README.
- **Added:** the map's own palette (canvas, tiles, edges, hover, active scene,
  portals, badges, the terrain key and overlay markers) is `--evennia-maps-*`
  properties, and the live map's script reads the same properties for the
  cells Leaflet draws, so the canvas can be rethemed too. See the README.

## [0.7.0] - 2026-10-10

- **Added:** a `present` overlay key, `[name, ...]` per room, provided by
  evennia-social 0.5 or later. The live map shows "N here" in the tile
  tooltip and room list, and "Here now: …" in the popup; the tile API
  always carries `present` (`[]` when no provider answers). It is live-map
  only: the tile API requires a login, while the SVG map can be served to
  logged-out visitors and never shows who is where. The provider applies
  its own presence rule; the map shows what it's given.

## [0.6.0] - 2026-10-09

- **Added:** `MAPS_TERRAINS`, `{key: {"label", "color", "sprite"}}`, and
  `evennia_maps.terrain.terrain_style()` / `terrain_legend()`. Before, every tile
  without a sprite was the same grey whatever its terrain; now it takes its
  terrain's colour. `MAPS_TERRAIN_TILESET` still works as the sprite fallback.
  Colours must be hex values.
- **Added:** a terrain key on both maps; on the live map, a hover highlight that
  keeps the terrain's hue, a tooltip (room, terrain, region, activity badges), and
  a **Room list** of every visible room, grouped by region, whose buttons open the
  tile's popup, for keyboard and screen-reader users.
- **Added:** `terrain_label`, `terrain_color` and `primary_region_name` on the tile
  API (additive; empty strings when unset). The static map's tile titles and room
  list name each room's terrain.
- **Tests:** isolate unconfigured off-map room types and unmounted partner
  links from host settings; CI exercises real partner startup, map rendering,
  and API seams with calendar present and absent.
- **Docs:** explain the game-level browsable API override required when
  Evennia's own API is disabled.

## [0.5.1] - 2026-10-02

- Stack labelled table rows below 640px while retaining table semantics and desktop columns.

## [0.5.0] — 2026-10-02

- **Added:** privacy-filtered `active_scenes` overlay records and tile payloads,
  linking live scenes from both Leaflet popups and the static map room list.
  Missing scene providers or routes degrade to empty overlays or plain text.

## [0.4.0] — 2026-10-02

- **Changed:** static map room names link to the optional region room detail
  page when that route is mounted.

- **Changed:** live-map popups use the same optional room-detail link for their
  room heading.

- **Changed:** web templates now load the namespaced stylesheet through a shared
  page-local include; scroll and accessibility rules remain self-contained.

- **Changed:** HTTP staff checks use the shared ``evennia_links`` predicate;
  calendar lottery events are not treated as private map data.

## [0.3.1] — 2026-09-06 — live map: tiles were all drawn on top of each other

- **Fixed:** the Leaflet map placed every tile at its raw grid coordinate while
  drawing it `TILE_PX` (32) pixels wide. Under `L.CRS.Simple` one map unit is one
  pixel at zoom 0, so neighbouring tiles sat *one pixel* apart inside 32-pixel
  icons and a whole plane collapsed into a single tile's footprint. `fitBounds`
  capped zoom at 2, so no amount of zooming pulled them apart. A nine-tile plane
  spanning a 3×4 grid rendered into 12×16 px.

  The static SVG was never affected because `views.build_svg_context` multiplies
  by `TILE_SIZE`; only the Leaflet path skipped the conversion.

- **Changed:** tiles are now geometry in map units rather than fixed-size marker
  icons — `L.imageOverlay` over the cell's bounds where the terrain has a sprite,
  `L.rectangle` where it does not. A marker's `iconSize` is in *screen* pixels and
  cannot scale with zoom, so multiplying the coordinates alone would have fixed
  zoom 0 and broken every other zoom level. Cells now scale correctly throughout.

  Cell geometry is one shared definition (`cellBounds`): a tile at `(x, y)` owns
  the square from `(x·32, y·32)` to `((x+1)·32, (y+1)·32)`. `boundsFor` was
  extended to the far edge of the last row and column, which the old corner-to-
  corner box clipped out of the fitted view.

- **Changed:** overlay pins (heatmap, lore, hangouts) and the portal glyph now sit
  at the *centre* of their cell rather than its corner, and stay fixed-size on
  purpose — a pin that scaled with zoom would be unreadable zoomed out. A portal
  is now a cell plus a non-interactive glyph on top, so clicks and the tooltip
  belong to the cell.

- **Changed:** `.evennia-maps-tile-icon` is gone, replaced by `.evennia-maps-tile`
  (on the `<img>` of an image overlay) and `.evennia-maps-tile-blank` /
  `.evennia-maps-portal-cell` (SVG paths, whose stroke and fill come from path
  options). A game that restyled the old class needs to move those rules.

  Note the tile geometry is client-side only, so no Python test covers it; this
  needs the browser pass tracked in issue #7.

---

## [0.3.0] — 2026-08-23 — off-map room types

- **Added:** `MAPS_UNMAPPABLE_ROOM_TYPES`, a tuple of `room_type` values the
  exit-creation listener must never auto-place. Default `()`, so an existing install
  behaves exactly as before. A game with rooms outside the physical world — an OOC
  lounge, a chargen suite — can now say so, and digging a directional exit into one
  places nothing instead of quietly annexing it onto the grid.

  Deliberately *not* implemented as a visibility rule. `MAPS_ROOM_VISIBILITY` hides a
  tile that exists; the row still holds its cell under the `(plane, x, y)` unique
  constraint, `layout.plan()` still routes around it, and `+map/check` still reports
  it. Hiding leaves an invisible occupied hole in the grid, so the guard belongs on
  the write path.

  Enforced on the listener only. That is the one placement a builder never asked for
  — the tile is a side effect of `dig`. `+map/place` on such a room is a decision and
  is left alone; `/check` reports the result rather than the contrib overruling the
  game's own staff.

- **Added:** `+map/check` reports tiles sitting on a room type declared off-map. The
  listener guard can only refuse placements made *after* the setting is in place; a
  tile placed by hand, placed before the declaration, or on a room re-typed afterwards
  is invisible to it and can only be found by looking.

---

## [0.2.1] — 2026-08-15 — overlay tests against real providers

- **Changed:** the overlay tests now run with *exactly* the providers they connect,
  detaching whatever the host game wired up for the duration. They previously asserted
  on the shape of the whole merged dict, which was only ever true in a maps-only
  install: a real partner contrib answers every collect, with empty dicts when it has
  no data, so four cases went red the moment `evennia-scenes`, `-lore`, `-regions` and
  `-calendar` shipped their providers. A maps suite that breaks when the seam is used
  is testing the wrong thing.

- **Added:** `test_query_count_is_flat_with_the_real_providers_installed` — the existing
  guard proves the *map* asks once per render, using a fake provider. This one proves
  the answer stays flat with whatever partners the game actually installed, which is
  where an N+1 would really come from.

- **Docs:** the README now names a worked example. `example_game/` in this repo installs
  this contrib alongside `evennia-regions`, `-scenes`, `-lore` and `-calendar`, seeds a
  six-room plane from one hand-placed origin tile, and proves all six overlay keys come
  back from one collect (`world/sandbox/tests.py::TestMapOverlaySeam`). That test cannot
  live here: this contrib's own suite has no partner contribs to install.

- **Docs:** README "Overlays" now says outright that an outbound overlay link needs the
  partner's **website URLconf mounted**, not merely its app installed.
  `overlay_url_templates()` reverses each role and silently drops the ones that do not
  resolve, so a game that installs `evennia-scenes` but never mounts
  `evennia_scenes.urls` gets tile popups listing recent logs as unlinked text, with no
  error anywhere to explain it.

- **Docs:** `MIGRATION_NOTES.md` records two divergences it had left implicit — the
  commands module's location, and the deliberate duplication of `is_room_web_visible()`
  between this contrib and `evennia-regions` — and drops a stale note calling
  `collect_tile_overlays` unconnected, which stopped being true in 0.2.0.

- **Docs, corrected:** `MIGRATION_NOTES.md` claimed the source game's plane list and
  detail views served archived planes and only its API filtered them. They did not — its
  `AbstractArchived` default manager excludes archived rows, the same as
  `evennia_links`', and its `PlaneListView` docstring says so. The real divergence is
  narrower: this contrib writes `.filter(is_archived=False)` out explicitly instead of
  trusting a manager the host game is free to replace. Rewritten to say that instead.

---

## [0.2.0] — 2026-08-15 — web surface

Adds the whole web half of the contrib. No schema change; `evennia-maps` 0.1.x installs
upgrade by running `pip install -e "evennia_maps[web]"` and mounting the two URL includes.

- **Website views** (`views.py`, `urls.py`, `templates/evennia_maps/`): `PlaneListView`
  (`/map/`), `PlaneMapView` (`/map/<pk>/`, inline-SVG grid, no JavaScript) and
  `PlaneLiveMapView` (`/map/<pk>/live/`, Leaflet). `build_svg_context()` and
  `filter_visible_tiles()` are public so a game or partner contrib can render a mini-map
  of a tile subset without restating the privacy filter or the layout math.
- **REST API** (`api/`): `PlaneViewSet` with a nested `tiles` action. Self-contained
  authentication/permission/pagination/filter classes — no dependency on the consumer's
  global `REST_FRAMEWORK` config. `PlaneSerializer.bounds` is computed from the *visible*
  tile set, so a bounding box never leaks the extent of rooms the caller cannot see.
  `TilePagination` is page-number rather than cursor: tile visibility is filtered in
  Python (Evennia Attributes, not columns), and cursor pagination cannot slice a list.
- **`collect_tile_overlays` is now live.** Sent once per map render — never per tile —
  with `room_ids` and `staff`, and merged through `evennia_links.collect_dicts()`. Partner
  contribs contribute `primary_region`, `has_active_scene`, `recent_scene_count`,
  `recent_scenes`, `has_lore` and `upcoming_events` from their own `ready()`, each under
  its own privacy rule, with no import in either direction and nothing to configure. A
  provider that raises degrades its own overlay to absent. See README "Overlays".
- **`hangout_type`** is read locally, duck-typed like `terrain_tags` — the one overlay
  with no table and no privacy rule behind it.
- **Portal markers**: `portal_target_planes_by_room()` infers portal-ness from exit
  geometry in two bulk queries (a room with an exit onto a different standalone plane),
  and checks the destination room's own visibility so a marker cannot name a hidden
  interior by the back door.
- **`permissions.is_staff_user()` / `is_room_web_visible()`** + `MAPS_ROOM_VISIBILITY`,
  mirrored from `evennia_regions`'s hardened version. Fails closed: a
  configured-but-unusable override hides every room rather than reverting to the default.
  `read_room_attr()` reads both an `AttributeProperty` and a plain Evennia Attribute, so
  a game that writes `room.db.room_type` is not silently published.
- **Outbound links are seams, not assumptions**: `MAPS_OVERLAY_URL_NAMES` (merged over
  the defaults) and `MAPS_TILES_URL_NAME`. A route that does not reverse renders as plain
  text rather than a broken link, and the live page explains itself instead of showing an
  empty canvas when the API is not mounted.
- **Static assets** under `static/evennia_maps/` (`evennia_maps.css`, `evennia_maps.js`).
  Leaflet 1.9.4 from a CDN with an SRI hash; nothing vendored.
- **New settings**: `MAPS_TERRAIN_TILESET`, `MAPS_ROOM_VISIBILITY`,
  `MAPS_OVERLAY_URL_NAMES`, `MAPS_TILES_URL_NAME`. New `[web]` extra
  (`djangorestframework`, `django-filter`).
- **Fixed**: the `{# ... #}` documentation comments in `_empty_state.html` and
  `_pagination.html` spanned lines. Django's comment regex is not `DOTALL`, so those were
  never comments — the usage example inside each one was a live `{% include %}` of the
  partial itself, which recursed until the stack blew. Now `{% comment %}` blocks. Same
  fix landed in `evennia-jobs`, `evennia-lore`, `evennia-regions`, `evennia-xp` and
  `evennia-accessibility`, which shipped copies of the same partials.
- 123 new tests, including a query-count guard asserting the overlay pass stays flat in
  tile count, and a render suite that renders the templates for real — a lazy
  `TemplateResponse` hides a `NoReverseMatch` from any test that only reads
  `context_data`, which is exactly how the two bugs above stayed invisible.

---

## [0.1.0] — 2026-08-02 — core extraction (no web)

- `MapPlane(AbstractArchived)` model: a 2D coordinate space. Planes sharing a non-blank
  `zstack` are vertically stacked layers at different `elevation`s (`evennia_maps_one_plane_per_elevation`
  constraint); a blank `zstack` marks a standalone/interior plane.
- `RoomTile` model: places a room at `(x, y)` on a plane. One tile per room, one room per
  cell (`unique_together`), plus a `pinned` flag and a denormalized `terrain` snapshot.
- `direction.resolve()`: canonical direction vocabulary (n/s/e/w/ne/nw/se/sw/u/d, both
  abbreviation and full name), settings-overridable via `MAPS_DIRECTION_OFFSETS`.
- `terrain.resolve_terrain()`: resolves a room's `terrain_tags` to a single base terrain
  key via ordered `MAPS_TERRAIN_PRECEDENCE`.
- `placement` module: the single tile-write path (`place_tile`, `place_relative`,
  `move_tile`, `unplace_tile`, `set_pin`, `apply_plan`). Every write either succeeds or
  returns a `Conflict` — never silently overwrites a held cell.
- `layout` module: read-only BFS reflow engine. `walk()` proposes positions and reports
  conflicts; `plan()` runs a fixed-point pass on top to compute the maximal set of moves
  safe to write together, accounting for pinned tiles and cascading blocks.
- `CmdMap` (`+map`): view (all players) + place/move/unplace/pin/unpin/reflow/check
  (staff, gated on `MAPS_STAFF_LOCK`, default `"cmd:perm(Builder)"`).
- Exit-creation listener (`SIGNAL_OBJECT_POST_CREATE`): auto-places a newly-created exit's
  destination when its source room is already mapped. Wrapped in a broad try/except — a
  mapping failure must never break `dig`.
- `MapsRoomMixin`: optional Room mixin providing `terrain_tags`, `set_terrain()`,
  `has_terrain()`. Fires `terrain_changed`, refreshing a placed tile's terrain snapshot.
- Signals: `tile_placed`, `tile_conflicted`, `terrain_changed` (all live), plus
  `collect_tile_overlays` (declared, unconnected — the web tile-overlay seam is a later
  phase of this extraction).
- Zero model-level dependency on any other contrib. `evennia-regions` is a separate,
  purely semantic room grouping with no geometry; the two are only ever joined at the
  web layer, in a later phase.
- No web/API surface yet — see README "Roadmap".
