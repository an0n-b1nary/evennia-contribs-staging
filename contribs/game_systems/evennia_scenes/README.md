# evennia-scenes

Scene logging system for [Evennia](https://www.evennia.com/) games.

Provides a full RP scene lifecycle (`+scene`/`+log`), automatic capture hooks,
a Bootstrap-compatible web log browser, and a DRF REST API.

---

## Requirements

- `evennia>=6.0`
- `evennia-links>=0.8.22` (provides `AbstractArchived`, `AbstractVersion`,
  `EditingMixin` and the web page links)

Optional:
- `evennia-accessibility>=0.1` + `djangorestframework>=3.14` for web/API (`[web]` extra)

---

## Quick start

### 1. Install

```
pip install evennia-scenes[web]
```

### 2. Add to `INSTALLED_APPS`

```python
INSTALLED_APPS += [
    "evennia_links",  # must precede evennia_scenes
    "evennia_scenes",
]
```

### 3. Migrate

```
evennia migrate
```

### 4. Add commands to your CharacterCmdSet

```python
from evennia_scenes.commands import CmdScene, CmdLog


class CharacterCmdSet(CmdSet):
    def at_cmdset_creation(self):
        ...
        self.add(CmdScene)
        self.add(CmdLog)
```

### 5. Wire capture hooks in your typeclasses

```python
# In your Character typeclass (e.g. typeclasses/characters.py):
from evennia_scenes.capture import capture_to_scene


class Character(DefaultCharacter):
    def at_say(self, speech, msg_self=None, msg_location=None, **kwargs):
        super().at_say(speech, msg_self=msg_self, msg_location=msg_location, **kwargs)
        capture_to_scene(self, speech, log_type="say")


# In your Room typeclass:
from evennia_scenes.capture import register_room_entry


class Room(DefaultRoom):
    def at_object_receive(self, moved_obj, source_location, **kwargs):
        super().at_object_receive(moved_obj, source_location, **kwargs)
        if moved_obj.has_account:  # player character arriving
            register_room_entry(self, moved_obj)
```

### 6. Wire URLs (optional — requires `[web]` extra)

```python
# In your game's urls.py:
from django.urls import include, path

urlpatterns += [
    path("", include(("evennia_scenes.urls", "evennia_scenes"))),
    path("api/v1/", include("evennia_scenes.api.urls")),
]
```

---

## Integration contract

### `active_scene_id` convention

`evennia_scenes` stores the active scene's integer pk in
`room.active_scene_id` — an Evennia Attribute on the room object, accessed
via `room.active_scene_id`. It is set to `None` when no scene is active.
This integration value is deliberately the database PK, because bridge models
and room hooks use it only as an internal reference.

Cross-domain consumers (e.g., an RP-tracker contrib that links sessions to
scenes) should read this attribute and store it as an integer soft-reference
(`scene_id = models.IntegerField(null=True)`) rather than as a `ForeignKey`.
This avoids a hard dependency on `evennia_scenes` being installed.

### Capture hooks

Four functions in `evennia_scenes.capture` form the public hook API:

- **`capture_to_scene(character, content, log_type, *, seated=False)`** — call
  from your character's pose/say/emit recording point. No-op if the room has
  no active scene; otherwise returns the `LogEntry`. An IC entry (pose, emit,
  say, dice, combat) by a character with a seat
  (`SceneParticipant.objects.seat_for_action`, see "Uninvites and
  invite-checked seats") seats them,
  counts the pose and starts the scene. In a private scene an actor without a
  seat is logged but stays an observer, is warned each time, and the scene's
  creator is told once (when online; recorded in
  `SceneParticipant.runner_notified_at`). OOC is logged and never seats or
  counts. Pass `seated=True` only when your code has already checked the actor
  may act here (the NPC contrib does).

- **`register_room_entry(room, character)`** — call from your room's
  `at_object_receive`. Records arriving player characters as scene
  **observers**; the creator and invited characters arrive seated, and a row
  that holds a seat keeps it. In a private scene an arrival without a seat is
  told they're observing. **Cannot be auto-wired**: Evennia ships no
  room-receive signal; you must call this manually.

- **`capture_room_event(room, author, content)`** — capture attributed item or
  environmental output in the room's newest open/active scene, even when its
  author is elsewhere. Returns the `emit` entry, or `None` without an eligible
  scene. It preserves scene privacy, does not start an open scene, and does not
  register/rejoin participants or increment pose counts. Individual viewers'
  ignore/mute preferences do not change the shared log.

- **`capture_table_talk(character, room, content, *, place_name,
  scene_context, npc_policy=None)`** — capture the full line to the accepted
  open Scene run, with a stored Place-name label. `scene_context` is the
  `(scene_id, run_revision)` snapshot taken when the line was accepted. The
  room pointer and Scene row are rechecked under the capture reservation; a
  delayed line cannot enter a closed or resumed run. Table talk is an IC log
  type, so ordinary Scene seating and pose-count rules apply. NPC callers may
  provide a server-side policy callback after checking the controller against
  the same Scene. Web, API and in-game readers continue to use each Scene's
  existing permissions.

`LogEntry.create_entry(..., counts_as_activity=False)` exposes the same opt-out
for integrations that already resolved their scene. Ordering, authorship and
`log_entry_created` signals remain intact. The default is `True`, so ordinary
player-authored emits and existing capture hooks retain their activity behavior.
The original capture APIs require no migration. Table-talk labels and run
revisions were added in 0.8.11 with a generated additive migration.

### Observers and seats (0.8.9)

A `SceneParticipant` row with role `observer` is presence only; role
`participant` is a seat. `SceneParticipant.objects.seat()` and `invite()` are
the only writers that give a seat and `arrive()` records presence; participant lists and counts
use `scene.participants.seated()`. `LogEntry.create_entry(..., seated=False)`
decides the seat itself and marks the returned entry's transient
`seat_refused` when an IC entry was logged without one; it sends no messages.
`LogEntry.IC_LOG_TYPES` names the types that can seat and count.

Migration 0004 recounts every row's `pose_count` from its non-deleted IC
entries (not OOC, web OOC or system) and makes a row with none an observer
unless it is invited or the scene's creator. The 0.8.9 recount counts each
character's IC entries. Entries don't record whether they counted as activity,
so emits logged with `capture_room_event`/`counts_as_activity=False` before
0.8.9 count toward their author's poses.

### Uninvites and invite-checked seats (0.8.10)

`SceneParticipant.objects.revoke(scene, character)` withdraws an invite, or a
seat taken without one, by demoting the row to observer in one guarded save
(`is_invited` and `role` together, through `Model.save`, so the Topics guard
sees it). Pose count, join time, activity and the log are kept, and
`runner_notified_at` is stamped if it was empty. It returns the row, with a
transient `had_invite`, or None when there is nothing to withdraw (no row, an
observer without an invite, the creator or scene staff); repeating it writes
nothing. `+scene/uninvite` is its command.

`SceneParticipant.objects.invite(scene, character, activate=False,
seated_only=False)` grants an invite and a seat in one guarded save (`role`
and `is_invited` together), so a concurrent revoke lands wholly before or after
it. `+scene/invite` uses it. The privacy switch passes `seated_only=True`,
which invites a row only if it is still a participant when locked, so a row
uninvited after the switch picked it stays an observer.

`Scene.has_standing_seat(character, seated=)` is the part of `has_seat` that
needs no invite: vouched, public, creator or staff. A seat that rests on an
invite is taken only while the invite holds: `seat(..., by_invite=True)`
decides on the locked row, re-checks `is_invited` in the flip and creates a
missing row as an observer; `arrive()` and `+scene/join` use it, so `/join`
announces a rejoin only if the seat was kept.
`SceneParticipant.objects.seat_for_action()` is the seat decision for an IC
action (`create_entry` calls it). When the actor has no standing seat, it
decides on the locked row.

Every write that grants, rests on or withdraws an invite (`invite`, a
by-invite `seat`, `seat_for_action` and `revoke`) enters the Topics producer
unit first, then takes the row's writer with a no-op UPDATE and reads the row.
This is the same order every Topics writer uses, and it serialises these writes
with Topics disabled too.

A participant row without an invite in a pose-private or view-private scene
(a privacy change that skipped the switch's invites, a row kept by migration
0004, or an admin edit) is invited by that character's next IC action, which
counts as seated; in a view-private scene that also lets them read it.
`+scene/uninvite` can remove such a row first. Only an IC action repairs a
leftover row. Until then, `+scene/join` refuses it and the arrival line says
you're observing. A revoked or leftover row gets a seat back otherwise only
through `+scene/invite` or a standing seat: the scene turning public, or a
vouched `seated=True` portrayal by the NPC contrib.

### Why no bridges ship in this contrib

`evennia_scenes` deliberately owns zero cross-domain foreign keys. If you
want to link scenes to XP awards, calendar events, or RP sessions, create
bridge models in your own `world/links/` app. Capture hooks and the
`active_scene_id` integer attribute provide the integration surfaces.

---

## Recommended companion: evennia-posing

The character-side capture hook above (`capture_to_scene` on every
pose/say/emit) is satisfied out of the box by
[evennia-posing](../evennia_posing): its `pose_recorded` signal fires on
every pose/emit/say/semipose, and a single ordered game-side listener can
call `capture_to_scene(character, pose_text, log_type=pose_type)` — the
pass-through also covers `pose_type="ooc"` from evennia-social's `+ooc`,
which maps onto `LogEntry.LogType.OOC`. Reference wiring in this repo:
`example_game/world/sandbox/glue.py` and `example_game/world/sandbox/apps.py`.
The room-side `register_room_entry` hook still cannot auto-wire (Evennia
ships no room-receive signal) and stays in the game's
`Room.at_object_receive`. Documentation cross-reference only — no
dependency is added.

---

## Settings

| Setting | Default | Description |
|---|---|---|
| `SCENES_STAFF_LOCK` | `"cmd:perm(Builder)"` | Lock expression for staff operations in `+scene` and `+log`; also grants a seat in pose-private and view-private scenes without an invite. |
| `SCENES_REGIONS_APP_LABEL` | `"evennia_regions"` | Optional regions app providing room visibility and detail pages. |
| `SCENES_LORE_APP_LABEL` | `"evennia_lore"` | Optional lore app used for published scene-linked entries. |
| `SCENES_PLOTS_APP_LABEL` | `"evennia_plots"` | Optional plots app used for public and invite-only scene-linked threads. |
| `SCENES_CALENDAR_APP_LABEL` | `"evennia_calendar"` | Optional calendar app used for non-cancelled scene-linked events. |
| `SITE_URL` | `""` | Optional absolute base URL for web links in MXP telnet clients (e.g. `"https://mygame.com"`). |

---

## Privacy tiers

| Tier | Web visibility | Who gets a seat |
|---|---|---|
| `public` | Everyone | Anyone in the room who poses or uses `+scene/join` |
| `pose-private` | Everyone | Invited characters (`+scene/invite`, withdrawn with `+scene/uninvite`), the creator and staff |
| `view-private` | Invited characters, the scene's creator and staff | Invited characters, the creator and staff |

Private tiers are soft: an uninvited character's poses still show in the room
and are logged, but they stay an observer (no seat, no pose count, the scene
doesn't start), are warned each time and the creator is told once. Switching a
running scene to a private tier invites the scene's participants (including
any who used `+scene/leave`); the creator needs no invite. An unknown tier counts as invite-only.
`+scene/uninvite <character>` makes someone an observer again: their poses stay
in the log, and in a view-private scene they can no longer read it.

`public` and `pose-private` scenes are readable while running and after closing.
`/scenes/` stays a finished-scene archive; `/scenes/live/` lists public scenes
happening now. Live details open at the last log page and poll every ten seconds.
Explicit numbered pages stay put. `?page=latest` follows the tail; without
JavaScript, use **Refresh latest entries**. OOC remains hidden unless
`?include_ooc=1`, including during polling and pagination.

Every poll checks the same scene privacy predicate as the initial request.
Private scenes stay readable only by invited characters, their creator and
staff; archived scenes return 404; and unknown privacy tiers fail closed.
Public scenes can be spectated anonymously;
posing still requires the existing in-game permissions. No separate publish
step is needed. The authenticated REST API defaults its list to closed scenes,
accepts `?status=open` / `?status=active`, and serves live detail/log routes
without a status parameter. `?created_after=` and `?created_before=` narrow the
list by creation time: inclusive, ISO 8601 date or datetime (a bare date means
midnight), combinable with `?status=`; an unparseable value is a 400. Its existing public-only privacy policy is unchanged.

If you add your own web surface (a map overlay, a search index, a digest
email), decide visibility with the model's own rule rather than rewriting the
tier list:

```python
Scene.objects.filter(privacy__in=Scene.WEB_READABLE_PRIVACY)  # querysets
Scene.is_web_readable(scene.privacy)  # single scene
```

Those answer for an anonymous visitor. For a particular viewer, who may be
invited, the scene's creator or staff, use the per-viewer forms of the same
rule:

```python
from evennia_scenes.permissions import can_view_scene, visible_scenes

can_view_scene(scene, character_id, staff=is_staff)  # one scene, one viewer
visible_scenes(character_id, staff=is_staff)  # queryset that viewer may read
```

Both treat archived scenes as unreadable. `visible_scenes` returns a queryset
you can chain `.filter()` and ordering onto.

Stated as membership rather than "not view-private" on purpose: if you
subclass or extend the tiers, a tier you have not classified stays private
until you add it to `WEB_READABLE_PRIVACY`, instead of being published by
default.

---

## Commands

### Public scene numbers

Every scene receives an immutable public `scene_number`. Player-facing
commands use that number; URLs and cross-contrib integer soft references keep
using the database PK internally. Existing rows are numbered in PK order when
the migration runs, and later scenes continue the sequence. This is a
pre-upstream API change: do not treat a previously remembered command number
as a database PK.

### `+scene`

| Switch | Description |
|---|---|
| (none) | Show current room's active scene, or list recent scenes you can read |
| `/open [<title>]` | Open a new scene in this room |
| `/close` | Pause the active scene |
| `/resume [<scene_number>]` | Resume a closed scene |
| `/title <text>` | Set or change the scene title |
| `/desc` | Edit the scene description (EvEditor) |
| `/privacy <public\|pose-private\|view-private>` | Set scene privacy tier |
| `/invite <character>` | Invite a character (gives them a seat) |
| `/uninvite <character>` | Withdraw an invite, or a seat taken without one (creator or staff) |
| `/join` | Take a seat in the active scene |
| `/leave` | Leave the active scene |
| `/info [<scene_number>]` | View detailed scene info |

### `+log`

| Invocation | Description |
|---|---|
| `+log` | List recent scenes you took part in (not ones you only watched) and can read |
| `+log <scene_number>` | View a scene's log entries |
| `+log <scene_number>=<page>` | View a specific page |
| `+log/edit <entry_id>` | Edit a log entry (your own, or staff) |
| `+log/history <entry_id>` | View edit history |
| `+log/rollback <entry_id>=<ver>` | Rollback to a version (staff only) |
| `+log/diff <entry_id>=<ver>` | View diff against a version |
| `+log/ic <scene_number>` | Show only IC entries (pose/emit/say) |
| `+log/ooc <scene_number>` | Show only OOC entries |

### In-game readers

`+scene`'s recent list, `+scene/info`, `+scene/desc <number>`, `+log` (every
form, including its recent list), `+log/edit`, `/history` and `/diff` use the
same visibility rule as the website (`permissions.can_view_scene`). Lists never
include archived scenes, even for staff. Staff can still open an archived scene
in game by number or entry id; for players it reads as missing. An entry id in
a scene you can't read gets the same "not found" message as one that doesn't
exist. Bare `+scene` still shows the room's running scene to anyone in the
room, since its title is announced there.

`+scene/desc <number>` edits that scene even while another runs in the room;
without a number it edits the running scene. The `+log/edit` and `+scene/desc`
editors survive reloads, so they check access again when a reload restores them
and before each save. An author who lost access meanwhile, for example because
the scene became view-private, sees nothing new and can't save.

---

## Map tile overlays (optional partner: evennia-maps)

Install `evennia-maps` alongside this contrib and the map lights up with where play is
happening. `ScenesConfig.ready()` connects `evennia_scenes.integrations.maps.provide` to the
map's `collect_tile_overlays` signal — no settings, no wiring. Set `SCENES_MAPS_APP_LABEL`
if your game registers the maps app under a different label.

| Overlay key | Value | Visibility |
|---|---|---|
| `has_active_scene` | `{room_id: True}` for open/active scenes | Web-readable tiers only, unless staff |
| `active_scenes` | `{room_id: [{"id", "title"}, …]}` for live scene links | Web-readable tiers only, unless staff |
| `recent_scene_count` | `{room_id: int}`, closed scenes in the last 90 days | Web-readable tiers only, unless staff |
| `recent_scenes` | `{room_id: [{"id", "title"}, …]}`, 3 newest closed | Web-readable tiers **always**, staff included |

This has to be a provider rather than something the map reads for itself: `Scene.room_id` is
a bare pk with no privacy dimension, and a map pinning tiles from it directly would announce
every view-private scene to every anonymous visitor. Only this contrib knows
`WEB_READABLE_PRIVACY`.

`recent_scene_count` and `recent_scenes` are deliberately out of step for staff. The heatmap
is only useful to staff if it shows where play actually happens, while the log list renders
as links — a staff-only entry there would leak by URL to anyone the link reaches. So a staff
tile can read "5 recent scenes" and list fewer public logs beneath it.

## Theming

Every colour in this contrib's stylesheet is a shared `--evennia-color-*`
token with its usual colour as the fallback, so the pages look the same
until your game sets one. Set them on `:root` in your own stylesheet to
retheme these pages along with the other contribs'. The token list and an
example are in [evennia-accessibility's README](../../utils/evennia_accessibility/README.md#theme-tokens).

## Guide pages

The staff-only [`scenes-staff`](guides/scenes-staff.md) page covers staff tasks, command permissions, safe changes, privacy and review queues. It stays readable by guide staff before player systems are revealed.

The `guides/` directory holds player and staff guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `scenes`. They explain
the system to players in general terms, without exact numbers, and link only to
pages this contrib or its required dependencies ship. With evennia-guides
installed they appear on its web guide; without it they're ignored. To restate
one for your game, add a page with the same key to `GUIDES_DIRS`.

## License

BSD-3-Clause. See `LICENSE`.

## Plot backlinks

With Plots 0.8.3, a scene page includes story-scoped plot relationships when the selected playable character can read the scope. Public scopes can be shown to anonymous readers. Older Plots continues to supply whole-plot relationships.
