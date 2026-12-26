# Changelog — evennia-regions

All notable changes to `evennia-regions` will be documented here.

## [Unreleased]

## [0.5.5] - 2026-12-25

- Page links on the region list come from the shared `evennia_links/_pagination.html`, and `evennia_regions/_pagination.html` is gone. They keep every other query parameter, show the total ("Page 2 of 5 · 93 regions"), and a wrong or out-of-range page number shows the first or last page instead of a 404. The web pages need `evennia_links` in `INSTALLED_APPS`.
- The region list shows 20 rows on a page instead of 25. `LINKS_WEB_PAGE_SIZE` changes it.

- Preserve editor buffers and their save context across reloads and restarts.

- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.

## [0.5.4] - 2026-12-11

- Coordinate region archive and restore in the optional Lore topic ingress.

## 0.5.3 — 2026-10-20

- Add the staff-only `regions-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## 0.5.2 — 2026-10-18

- Guide pages: `regions` covers extra room details other systems add, and private rooms and map links hidden from viewers who can't see them.

## 0.5.1 — 2026-10-12

- Render optional cooperative `get_extra_room_details(viewer)` metadata on visible
  room pages, allowing host-composed provenance without a Building dependency.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.5.0] - 2026-10-10

- Added optional viewer-aware room visibility to member lists and room detail.
  Web requests pass their selected character; legacy callbacks remain valid
  and errors still hide rooms. Room map links honor map-plane privacy when
  the maps partner is installed.

## [0.4.1] - 2026-10-10

- **Added:** a player guide page for evennia-guides, `regions` (regions, primary
  regions and hidden rooms) and the `glossary-region` term, in `guides/` and the
  package data. It describes the system in general terms, without exact numbers,
  and links only to pages this contrib or its required dependencies ship.
  Without evennia-guides it's ignored.

## [0.4.0] - 2026-10-10

- **Added:** every colour in the stylesheet is a shared `--evennia-color-*` theme
  token with its previous colour as the fallback, so a host stylesheet that
  sets the tokens on `:root` rethemes this contrib's pages along with the
  others. Nothing changes until a host sets one. The token list is in
  evennia-accessibility's README.
- **Docs:** explain the game-level browsable API override required when
  Evennia's own API is disabled.

## [0.3.1] - 2026-10-02

- Stack labelled table rows below 640px while retaining table semantics and desktop columns.

## [0.3.0] — 2026-10-02

- **Added:** a permission-aware room detail page with optional map and lore
  destinations; region room links now navigate to it.
- **Changed:** only non-primary memberships receive a `Secondary` badge.

- **Changed:** web templates use the self-contained namespaced stylesheet and
  table, metadata, and empty-state conventions.

- **Changed:** HTTP staff checks are shared with the other web surfaces and the
  room attribute helper is now public as ``room_attr_values``.

## [0.2.1] — 2026-08-15 — docs

Documentation only; no code, schema or behaviour change.

- **Docs:** README's map-overlay section now separates the two halves of the integration.
  The region *label* appears as soon as the app is installed; the *link* additionally
  needs `evennia_regions.urls` mounted, because `evennia-maps` reverses
  `evennia_regions:region-detail` and silently drops the role when it does not resolve.
  The failure mode is unlinked tile labels and no error — worth stating outright.

- **Docs:** both READMEs now point at `example_game/` in this repo as the reference
  wiring: this contrib installed beside `evennia-maps`, `-scenes`, `-lore` and
  `-calendar`, with `world/sandbox/tests.py::TestMapOverlaySeam` proving all four
  providers answer a single `collect_tile_overlays`. No contrib's own suite can show
  that, because none of them installs the other three.

- **Docs:** `MIGRATION_NOTES.md` records the commands module's location as an explicit
  divergence (`evennia_regions.commands` here, `commands/regions.py` in the source game),
  and the `is_room_web_visible()` duplication note is updated now that `evennia-maps`
  actually ships the matching seam rather than being expected to.

---

## [0.2.0] — 2026-08-15 — map tile overlay

- **Added:** `integrations/maps.py` — the `primary_region` map tile overlay. With
  `evennia-maps` installed, `RegionsConfig.ready()` connects the provider to its
  `collect_tile_overlays` signal and every mapped room gains a region label linking to
  its region page. One query for the whole grid; nothing to configure; nothing imported
  when the map is absent. New `REGIONS_MAPS_APP_LABEL` setting (default `"evennia_maps"`)
  for games registering the maps app under another label.

  This is the first time regions reaches *out* to another contrib rather than being read
  by one, so `RegionsConfig` gains a `ready()` — the docstring saying it had nothing to
  wire up is no longer true.

- **Changed:** the overlay answer follows `RegionMembership.primary_for()` but **skips
  archived regions**, falling through to the room's next visible membership. `Region`'s
  default manager excludes archived rows, so `RegionDetailView` 404s on one — and a
  filter on `RegionMembership` does not apply that manager to the joined table, which is
  how the source game's map came to link tiles at pages that no longer resolve.

- **Fixed:** the documentation comments at the top of `_empty_state.html` and
  `_pagination.html` spanned multiple lines. Django's template tag regex is not
  `DOTALL`, so a multi-line `{# ... #}` is not a comment — its text renders into the
  page, and the usage example inside each partial was a live `{% include %}` of the
  partial itself, recursing until the stack blew. Both are now `{% comment %}` blocks.
  Surfaced while building `evennia-maps`' web surface, whose tests render templates
  rather than only inspecting view context.

- **Added:** `TestWebPagesRender` — both region pages are now rendered for real via
  `response.render()`. The existing view tests stop at `response.context_data`, which
  compiles no template: a `ListView` returns a lazy `TemplateResponse`, so a missing
  partial or an unreversable URL surfaces only on render. The privacy rules — member
  counts withheld from non-staff, hidden rooms absent from the member list — are now
  asserted against the rendered HTML as well as the context.

- **Fixed:** `_pagination.html` documented `extra_params` as needing a trailing
  `&` that the partial itself adds.

---

## [0.1.1] — 2026-08-02 — room-visibility hardening, unique memberships

Review pass on the initial extraction. Both fixes are behaviour changes to the
privacy path; neither affects the models' public API.

- **`is_room_web_visible()` now reads room flags from a plain Evennia Attribute
  as well as a typeclass attribute.** It previously used `getattr` alone, which
  never consults the AttributeHandler — so a game that set
  `room.db.room_type = "staff"` (the ordinary idiom) had every such room
  published on the region page. Both sources are consulted and the *hidden*
  answer wins, so a permissive class default cannot shadow an Attribute that
  hides the room.
- **`REGIONS_ROOM_VISIBILITY` now fails closed.** A path that cannot be
  imported, resolves to `None`, or raises when called hides every room and logs
  the failure, instead of silently reverting to the looser built-in rule. It
  also catches `Exception` rather than `ImportError` alone — a valid module with
  a mistyped attribute name previously raised `AttributeError` straight out of
  the region detail view (HTTP 500), and a hook module that raised at import did
  the same.
- **`RegionMembership` gained `unique_together = [("region", "room")]`**
  (migration `0002`). Nothing previously stopped a room joining the same region
  twice, which made `member_count()` double-count it and left
  `create_link()`'s `get_or_create` open to a race.
- README: corrected the `REGIONS_ROOM_VISIBILITY` example, which was named and
  written as an *is-hidden* predicate while the setting expects **True = visible**
  — copying it would have inverted a game's room privacy. Also corrected the
  programmatic membership example to `create_link(..., linked_by=...)`.

---

## [0.1.0] — 2026-08-02 — initial extraction

- `Region(AbstractArchived)` model: named geographic area, soft-archivable.
  `Region.create_region()` atomically creates and fires `region_created`.
- `RegionMembership(AbstractAuthoredLink)` model: many-to-many bridge from
  Room (ObjectDB) to Region, with an `is_primary` flag enforced by a partial
  unique constraint (`evennia_regions_one_primary_per_room`) — at most one
  primary membership per room. `RegionMembership.primary_for(room_id)`
  resolves the single deterministic region for a room, falling back to the
  earliest membership when none is flagged primary.
- `region_created` signal: fires on `Region.create_region()`; ships with
  zero receivers.
- `CmdRegion` (`+region`): list/`/view`/`/here` for all players;
  `/create`, `/edit`, `/add-room`, `/remove-room`, `/here-add`, `/primary`
  gated on `REGIONS_STAFF_LOCK` (default `"cmd:perm(Builder)"`).
- Website surface (`[web]` extra): `RegionListView`, `RegionDetailView`.
  Member-room lists filtered through `REGIONS_ROOM_VISIBILITY` for
  non-staff visitors; member counts are staff-only.
- DRF API (`[web]` extra): `RegionViewSet` — self-contained (explicit
  auth/pagination/filter classes). `member_count` is `null` for non-staff.
- Zero model-level dependency on any other contrib. `evennia-lore>=0.1.3`
  gates a `connect_soft_ref_cleanup` on `LORE_REGIONS_APP_LABEL` (default
  `"evennia_regions"`) that goes live automatically once this contrib is
  installed — no configuration needed on the regions side.
