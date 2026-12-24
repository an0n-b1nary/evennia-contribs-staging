# Migration Notes — evennia-scenes

This document records divergences between `evennia_scenes` (the extracted
contrib) and the source game's `world.scenes` app.

## Upgrading from `world.scenes` to `evennia_scenes`

If you have an existing `world.scenes` app that predates this contrib, create
a data migration to copy rows to the new tables, update any `ForeignKey`
references in your game that pointed to `world.scenes` models, then remove
the old app.

---

## Observers and seats (added in v0.8.9)

`0003_sceneparticipant_runner_notified_at` adds the field that records when a
scene's creator was told a character posed without an invite.
`0004_recount_participation` recounts every row's `pose_count` from its
non-deleted IC entries (OOC, web OOC and system excluded) and turns a row with
none into an observer unless it is invited or belongs to the scene's creator.
Rows whose character was deleted are matched to authorless entries by name.
Entries don't record whether they counted as activity, so room events logged
with `counts_as_activity=False` before 0.8.9 count toward their author. The
reverse is a no-op: earlier counts can't be restored.

## Public scene numbers (added in v0.4.0)

`Scene.scene_number` is the immutable, player-facing identifier used by
`+scene` and `+log`. Migration `0002_scene_scene_number` numbers existing rows
in primary-key order; later scenes continue at the next available number.
Database primary keys remain the internal identifiers for URLs, room
`active_scene_id` attributes, and cross-contrib soft-reference fields.

## Map tile overlays (added in v0.3.0)

`integrations/maps.py` is the source game's `world/scenes/maps_integration.py`, carried
over essentially unchanged: the receiver is renamed `provide_tile_overlays` → `provide`
to match the seam `evennia-maps` documents, and `recent_public_scene_ids_by_room()`
stays public because the source game's SVG map imported it directly. In the contrib the
map gets it through the `recent_scenes` overlay instead and imports nothing from here.

The provider is connected from `ScenesConfig.ready()` behind a `SCENES_MAPS_APP_LABEL`
gate. The source game had no gate — both domains were always present — so the import of
`evennia_maps.signals` sitting *inside* the branch is new, and load-bearing: a game
without the map must never import it.

## Divergences from source `world.scenes`

### Abstract base imports

| Source (`world.scenes`) | Contrib (`evennia_scenes`) |
|---|---|
| `from world.utils.mixins import AbstractArchived, AbstractVersion` | `from evennia_links import AbstractArchived, AbstractVersion` |

### `ForeignKey` related_names

Renamed with an `evennia_` prefix to avoid Django E304 reverse-accessor clashes
when the source game's `world.scenes` app is installed alongside this contrib.

| Field | Source `related_name` | Contrib `related_name` |
|---|---|---|
| `Scene.room` | `"scenes"` | `"evennia_scenes"` |
| `Scene.creator` | `"created_scenes"` | `"evennia_created_scenes"` |
| `SceneParticipant.character` | `"scene_participations"` | `"evennia_scene_participations"` |

Update any queryset traversals in your game code that used these reverse names.

### `EditingMixin` source

`CmdLog` inherits `EditingMixin` from `evennia_links` rather than from a local
`world.scenes.commands` copy. The mixin API is identical; no call-site changes
are needed.

### Player-character check in `_resume`

| Source | Contrib |
|---|---|
| `hasattr(obj, "last_pose_time")` | `obj.has_account` |

The source used a game-specific attribute as a player-character sentinel.
`has_account` is the standard Evennia idiom for this check and avoids a
hard dependency on the game's character typeclass.

### Bridges removed: zero cross-domain FK

`evennia_scenes` ships **no** bridge models that reference other contrib
domains (e.g., `RPSession`, `XPLog`, `CalendarEvent`). If your game had
tables linking scenes to those systems, recreate them in your own
`world/links/` app (or the appropriate consuming contrib). The
`active_scene_id` integer-Attribute convention on rooms is this contrib's
only cross-system surface: consumers store it as an integer soft-reference,
never as a direct FK.

### No `publish` step

The source `world.scenes` had a separate publish command/field to make scenes
visible on the web. `evennia_scenes` removes this: closed PUBLIC and
POSE_PRIVATE scenes appear in the web log automatically. STAFF can still hide
a scene by setting it to VIEW_PRIVATE before closing. The `+scene/publish`
switch redirects users to the privacy model with an explanatory message.

### `register_room_entry` cannot be auto-wired

Evennia ships no room-receive signal (`at_object_receive` is a typeclass hook).
`ScenesConfig.ready()` therefore does **not** attempt to auto-wire this hook.
Your game must call `register_room_entry(room, character)` manually from
`Room.at_object_receive` (or equivalent). See `capture.py` module docstring.

### API date filters (0.6.0)

The source REST API used a `django_filters.FilterSet` (`SceneFilter`) with
`created_after`, `created_before` and `privacy`. The contrib's viewset filters
by hand (`?status=`) and does not depend on `django-filter`, so the two date
bounds are parsed in `SceneViewSet._time_bound` instead, keeping the
dependency list unchanged. Behavioural notes:

- Bounds are inclusive (`gte` / `lte`), as `DateTimeFilter` was.
- A bare date reads as midnight, as `DateTimeFilter` read one.
- An unparseable value is a 400 naming the parameter (`DateTimeFilter` also
  rejected it); a silently ignored bound would return a wider result than asked.
- `privacy` is not ported: the API only ever exposes `WEB_READABLE_PRIVACY`
  tiers, so the filter could only narrow within those two.
- The source's `LogEntryFilter` (`scene`, `log_type`) is already covered: the
  log route is per-scene and filters `?log_type=` by hand.
