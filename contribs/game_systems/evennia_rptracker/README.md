# evennia-rptracker

> ⚠️ **Preview status.** This contrib is in the [evennia-contribs-staging](https://github.com/an0n-b1nary/evennia-contribs-staging) pre-upstream channel. APIs may change before the contrib is submitted to `evennia/evennia`.

Passive RP session detection and tracking for [Evennia](https://www.evennia.com/) games.
Detects when characters are engaged in RP (posing in the same IC room) without
requiring players to start or stop anything manually. Sessions accumulate and are
available for downstream reward systems (XP, lore, etc.).

---

## What's included

| Name | Purpose |
|---|---|
| `RPSession` | A detected stretch of RP activity (status: pending/active/completed/flagged) |
| `RPSessionPartner` | Through-model recording active partners per session |
| `RPSessionSceneLink` | Integer soft-ref bridge: session ↔ scene (no FK to scenes app) |
| `tracker.py` | In-memory state machine, lifecycle hooks, idle-check Script |
| `antigaming.py` | `sweep_rp_sessions()` — pose-spam + manual-end-abuse detection |
| `commands.py` | `CmdActivity` (+activity) + `CmdRPTrackerStaff` (+rptracker) |
| `bridges_scenes.py` | Soft-dep listener: creates `RPSessionSceneLink` rows when scenes are active |
| `integrations/maps.py` | Soft-dep map overlays: `rp_now` and `recent_rp_seconds` for evennia-maps |
| `findability.py` | The one bridge to evennia-social's presence rules |

---

## Installation

This contrib depends on [evennia-links](../../base_systems/evennia_links) `>= 0.7`
(it provides `AbstractLink`, the base of `RPSessionSceneLink`, plus the
soft-reference cleanup helper). Install both:

```
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/base_systems/evennia_links&egg=evennia_links"
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/game_systems/evennia_rptracker&egg=evennia_rptracker"
```

Add both to `INSTALLED_APPS` in `server/conf/settings.py`:

```python
INSTALLED_APPS += ["evennia_links", "evennia_rptracker"]
```

**Run migrations:**

```
evennia migrate
```

---

## Integration recipe

### 1. Feed activity from your pose hook

In your `Character` typeclass, call `record_rp_activity` whenever the
character poses, says, or emits something in-game:

```python
from evennia_rptracker import record_rp_activity

class Character(DefaultCharacter):
    def record_pose(self, pose_text, pose_type="pose"):
        self.last_pose_time = time.time()  # required — see Character seams below
        # ... your existing pose logic ...
        record_rp_activity(self, self.location)
```

### 2. Wire server lifecycle hooks

In `server/conf/at_server_startstop.py`:

```python
def at_server_start():
    from evennia_rptracker import recover_orphaned_sessions, ensure_idle_check_running
    recover_orphaned_sessions()
    ensure_idle_check_running()

def at_server_stop():
    from evennia_rptracker import flush_all_sessions
    flush_all_sessions()
```

### 3. Wire the disconnect hook

In your `Character` typeclass:

```python
def at_post_unpuppet(self, account, session=None, **kwargs):
    from evennia_rptracker import end_session, end_character_channel_sessions
    end_session(self.id, manual=False)
    end_character_channel_sessions(self.id)
    super().at_post_unpuppet(account, session=session, **kwargs)
```

### 4. Add commands to your CharacterCmdSet

```python
from evennia_rptracker.commands import CmdActivity, CmdRPTrackerStaff

class CharacterCmdSet(CmdSet):
    def at_cmdset_creation(self):
        self.add(CmdActivity)
        self.add(CmdRPTrackerStaff)
```

### 5. Character and room seams

Your character typeclass must expose:

- `character.last_pose_time` — float unix timestamp, set on each pose and
  cleared on disconnect. Used to determine which characters are "actively
  posing" (within `RPTRACKER_PARTNER_ACTIVE_WINDOW` seconds).

Your room typeclass may expose:

- `room.room_type` — string. Only rooms with `room_type == "ic"` are tracked.
  Rooms without this attribute are treated as `"ic"`. Set `room_type = "ooc"`
  on OOC or staff rooms to exclude them.
- `room.active_scene_id` — int or None. Used by the optional scene bridge
  (see Scene bridge below). Not needed if scenes are not installed.

NPC exclusion: characters tagged `"npc"` in category `"npc_system"` are
automatically excluded from tracking and partner detection.

---

## Recommended companion: evennia-posing

The `last_pose_time` seam documented above (set on each pose, cleared on
disconnect) is satisfied out of the box by
[evennia-posing](../evennia_posing)'s `PosingCharacterMixin`. Its
`record_pose()` fires a `pose_recorded` signal on every pose/emit/say, and
a single ordered game-side listener can call `record_rp_activity()` from
it — no `at_say`/pose-command overrides needed. Reference wiring in this
repo: `example_game/world/sandbox/glue.py` (listener) and
`example_game/world/sandbox/apps.py` (signal connect). This is a
documentation cross-reference only — evennia-rptracker gains no dependency
on evennia-posing.

---

## Settings reference

Add any of these to `server/conf/settings.py`. All have sensible defaults.

| Setting | Default | Description |
|---|---|---|
| `RPTRACKER_SESSION_IDLE_TIMEOUT` | `3600` | Seconds of inactivity before a session closes |
| `RPTRACKER_PARTNER_ACTIVE_WINDOW` | `3600` | Seconds a partner's last pose counts as "active" |
| `RPTRACKER_SESSION_ACTIVATION_POSES` | `2` | Poses needed to activate a pending session |
| `RPTRACKER_POSE_FLUSH_THRESHOLD` | `5` | Flush pose_count to DB every N poses |
| `RPTRACKER_IDLE_CHECK_INTERVAL` | `300` | Seconds between idle-check Script runs |
| `RPTRACKER_MANUAL_END_ABUSE_COUNT` | `3` | Manual ends per day before auto-flag |
| `RPTRACKER_POSE_SPAM_MIN_COUNT` | `20` | Pose count threshold for spam detection |
| `RPTRACKER_POSE_SPAM_MAX_SECONDS` | `600` | Total duration threshold (10 min) |
| `RPTRACKER_STAFF_LOCK` | `"cmd:perm(Builder)"` | Lock string for `CmdRPTrackerStaff` |
| `RPTRACKER_XP_PROJECTION` | `None` | Dotted path: `(char_pk, window_end) → list[str] \| None`. evennia-xp ships `evennia_xp.projection.activity_lines` |
| `RPTRACKER_SCENE_DISPLAY` | `None` | Dotted path: `(scene_id) → str` |
| `RPTRACKER_FLAG_REVIEW_HOOK` | `None` | Dotted path: `(title, description) → None`. evennia-jobs ships `evennia_jobs.integrations.staff_review.file_review_job` |
| `RPTRACKER_SCENES_APP_LABEL` | `"evennia_scenes"` | App label for the optional scenes partner |
| `RPTRACKER_MAPS_APP_LABEL` | `"evennia_maps"` | App label for the optional maps partner |
| `RPTRACKER_ACTIVE_NOW_WINDOW` | `900` | Seconds since a pose for "RP happening now" on the map. Read on each map request |

---

## XP integration

With evennia-xp installed, register this contrib's collector and post-batch hook
(see `evennia_rptracker/integrations/xp.py`):

```python
XP_COLLECTORS += [("rp_session", "evennia_rptracker.integrations.xp.collect_rp_sessions")]
XP_POST_BATCH_HOOKS += ["evennia_rptracker.integrations.xp.flip_session_flags"]
```

Eligibility is `RPSession.is_xp_eligible()` (COMPLETED + ≥30 min + ≥1 partner +
not yet awarded). With another XP system, write your own collector around it.

Call `sweep_rp_sessions(window_end)` **before** your XP collectors so flagged
sessions are excluded:

```python
from evennia_rptracker import sweep_rp_sessions
from myapp.collectors import collect_rp_xp

def run_weekly_batch(window_end):
    sweep_rp_sessions(window_end)  # flag suspicious sessions first
    for award in collect_rp_xp(window_end):
        ...
```

Wire `RPTRACKER_FLAG_REVIEW_HOOK` to route auto-flag notifications to your
staff queue. With evennia-jobs, use its shipped reporter (each flag becomes a
staff-only `+discuss` ticket); otherwise any `(title, description)` callable works:

```python
RPTRACKER_FLAG_REVIEW_HOOK = "evennia_jobs.integrations.staff_review.file_review_job"
```

To show projected XP at the bottom of `+activity`, with evennia-xp:

```python
RPTRACKER_XP_PROJECTION = "evennia_xp.projection.activity_lines"
```

---

## Scene bridge (optional)

When a scenes contrib is installed, `RPSessionSceneLink` rows are created
automatically for each session↔scene overlap. This requires:

1. A scenes app installed under the label set by `RPTRACKER_SCENES_APP_LABEL`
   (default `"evennia_scenes"`). The app must have a `Scene` model. If the
   label is installed without one, the bridge is skipped with a warning.
2. Your room typeclass setting `room.active_scene_id` when a scene is active.

`RPSessionSceneLink.scene_id` is a plain integer soft reference to the scene's
primary key (no FK), so the bridge table has no DB dependency on the scenes
app and install order doesn't matter. The model is resolved at startup with
`apps.get_model(label, "Scene")`. When a Scene is hard-deleted, orphaned links
are removed by evennia-links' `connect_soft_ref_cleanup` hook, registered in
`ready()`.

`record_rp_activity(character, room, scene_id=...)` accepts the Scene ID
already confirmed by an accepted table-talk capture. Passing an integer links
that activity to that Scene even if the room's pointer changes afterward;
passing `None` explicitly records no Scene link. Omitting `scene_id` preserves
the older behavior of reading `room.active_scene_id`. This context-aware
keyword is available from RP Tracker 0.4.1.

`+activity/detail` lists a session's scenes by their public `scene_number`, the
number players use with `+scene` and `+log`, falling back to the stored key if
the scenes app has no such field. Set `RPTRACKER_SCENE_DISPLAY` to render them
your own way:

```python
RPTRACKER_SCENE_DISPLAY = "myscenes.display.render_scene_ref"
# callable: (scene_id: int) -> str, where scene_id is the scene's primary key
```

---

## Map overlays (optional)

With evennia-maps installed, the tracker answers two of the live map's tile
overlays through `collect_tile_overlays`. It connects in `ready()` only when the
app named by `RPTRACKER_MAPS_APP_LABEL` is installed, and imports neither
evennia-maps nor evennia-social otherwise. Both overlays carry markers and
numbers only, never who is posing.

| Key | Value | Feeds |
|---|---|---|
| `rp_now` | `{room_id: True}` | The map's **Active now** glow and the "RP happening now" badge |
| `recent_rp_seconds` | `{room_id: seconds}` over the last 90 days | The map's **Recent activity** layer |

**RP happening now.** A room has roleplay happening now when at least two
characters there have posed in it within `RPTRACKER_ACTIVE_NOW_WINDOW` seconds
(default 900), each in an activated session for that room. An open session
alone isn't enough. A pending session never counts, because it has no row for
the privacy rules below to check, so a room lights once both characters'
sessions have activated: about two poses each with the other posing too. The
value comes from the tracker's in-memory state, so the map's tile API must run
in the Evennia Server process, as Evennia's own web server does. A web server in
another process sees no live state, and `rp_now` stays empty.

**Recent activity.** The seconds of roleplay in each room over the last 90
days, with overlapping sessions counted once (the union of their intervals). A
session runs from activation to its last pose (`last_activity_at`), not to the
idle timeout that closed it.

**What players see.** For players (non-staff):

- `rp_now` counts only characters findable to the viewer under evennia-social's
  presence rules (`presence.findable_among`, with the viewer passed through
  `presence.web_viewer`, so the same-room exception applies only to a viewer
  connected in game).
- Neither key counts a flagged session, or a session linked to a scene that
  isn't web-readable (`Scene.WEB_READABLE_PRIVACY`, read from the scene's
  current privacy, so changing a scene's privacy later changes which sessions
  count). Archived scenes count as not web-readable. A deleted scene's links go
  with it, so its sessions count as unlinked. Without the scenes app every
  remaining link counts as not web-readable.
- `recent_rp_seconds` counts a session only if its owner was findable at every
  pose and at least one partner was findable every time they were seen.

**Recording findability.** While a session runs, every pose samples whether the
owner and each active partner can be found by the public (evennia-social's
`findable_among`, one room check per pose) and stores the result on
`RPSession.findable` and `RPSessionPartner.findable`. The flags are sticky: one
unfindable moment makes them False for good, and a False is written at once
rather than with the next batched flush. Sessions recorded before 0.4.0, or
while evennia-social was absent, have `None` and never count for players.

**Without evennia-social**, or with one older than 0.12.0, findability is
unknown, so players get an empty `rp_now` and no `recent_rp_seconds` at all; the
map then sizes Recent activity by scene counts. Room tracking itself carries on.
An older Social logs one warning per process. Install the `social` extra
(`evennia-rptracker[social]`) for the presence rules. The app label is fixed at
`evennia_social`.

**Staff** see every room with two recent posers and every activated room
session, flagged, private-scene and unrecorded ones included.

**Cost.** `recent_rp_seconds` is one query. `rp_now` reads in-memory state and
makes no query unless a requested room has a recent poser; then it makes two,
plus evennia-social's room visibility check, asked about all those rooms at once.
With a room policy that has a batch form, as evennia-building's does, that check
costs the same however many rooms are active. Both keys are flat in tile count. The SVG map and the room panel run the provider too (the
panel for one room), though neither shows these keys.

---

## IC channels and activity reports (0.2)

Create an opt-in channel with `evennia_rptracker.typeclasses.ICChannel`. Normal
channel commands and history work; messages display the sending character.
Replace `CmdChannel` in the account cmdset with
`evennia_rptracker.channel_commands.CmdICChannel`. It searches across channel
typeclasses (the stock Evennia 6 command searches only the configured base
typeclass) and passes the caller's session to resolve its puppet.
An account must have one active puppet, or a custom caller must supply the session
to resolve its puppet. System messages and staff emits never count as RP.

Channel sessions are independent of room sessions. Each speaker needs two messages
and a recent eligible speaker from another account. Shared playable account
memberships cannot supply partners. Subscribing or listening supplies no activity.
The eligibility hook is applied to speakers and recent partners; its failures deny
eligibility. Set `RPTRACKER_CHANNEL_ELIGIBLE` to a callable or dotted path taking a
character to add your game's approval policy.

| Setting | Default |
|---|---|
| `RPTRACKER_CHANNEL_SESSION_IDLE_TIMEOUT` | `1800` seconds |
| `RPTRACKER_CHANNEL_PARTNER_ACTIVE_WINDOW` | `1800` seconds |
| `RPTRACKER_CHANNEL_ACTIVATION_MESSAGES` | `2` |
| `RPTRACKER_CHANNEL_ELIGIBLE` | `None` |
| `RPTRACKER_REGIONS_APP_LABEL` | `"evennia_regions"` |

Channel XP eligibility requires 30 minutes from activation to the last qualifying
message. Idle waits never extend it. Leaving, disconnecting, deleting the channel,
or shutdown closes sessions. Recovery uses the last persisted activity; batched
writes can lose the final unflushed messages after a crash. Source and channel-name
snapshots survive channel deletion. Room signals, scene bridges, pose timers,
chargen locks and contest hooks remain specific to room activity.

Register the channel XP collector alongside the room collector:

```python
XP_COLLECTORS += [
    ("rp_channel_session", "evennia_rptracker.integrations.xp.collect_rp_channel_sessions"),
]
XP_POST_BATCH_HOOKS += ["evennia_rptracker.integrations.xp.flip_channel_session_flags"]
```

The host XP multiplier resolver receives `rp_channel_session` with `room=None`.
Awards retain this distinct ledger source; post-batch flags require a matching
committed ledger row. Channel XP is optional and requires evennia-xp.

Add `CmdRPActivityReport` to the character cmdset for staff `+report/activity [days]`
(default seven days, range 1–90). It reports activated active/completed sessions,
distinct characters, known account snapshots and participant-minutes, clipped to
the rolling UTC window. Flagged sessions are shown separately and excluded from
totals. Regions use current canonical primary memberships; unassigned rooms form
their own bucket. Without the regions package, the report groups by room. Global
channels always have separate buckets. A deleted room's sessions form a
`<name> (deleted)` bucket of their own, and a deleted character still counts as
a participant under its recorded name. Legacy unknown accounts are reported as
unknown. Reading a report writes nothing. Scene/lore counts and effort scoring
are outside this report.

Players can use `+activity/endchannel <channel name>` to end one channel session;
the normal `+activity/end` continues to end their room session.

### Communication identity

Ordinary OOC channels can also speak as characters through Links'
[`EVENNIA_COMMS_IDENTITY` integration](../../base_systems/evennia_links/README.md#communication-identity).
Put `CharacterCommsChannelMixin` before `CommunicationChannelMixin` and
`DefaultChannel` on the host's ordinary channel typeclass. IC channels retain
their own character attribution and RP eligibility in either mode.
`sending_character` now lives in `evennia_links.identity` and remains exported
from `evennia_rptracker.typeclasses`.

`CmdICChannel` reads the mode without changing cmdsets. In character mode,
`channel/who` lists distinct online puppets by display name, shows muted
subscriptions, and counts visitor sessions as newcomers. Guest puppets and
relay bots remain named. When Social is installed, its presence policy hides
unlisted characters as Social's `who` does, judged from the caller's puppet:
staff, the character itself and people in its room still see it. Boot and ban
notices use public display names for the target and moderator. A moderator
without a character is named "staff", which applies to any holder of the
channel's `control` lock. Account mode retains Evennia's subscriber list and
moderation messages.

Visitors may send only to the channel tagged `welcome` in category `comms`.
Their other subscriptions and listening remain intact. Character-mode logs
contain public character names or `Newcomer`, so normal history and the web
channel page share the same identities. Archive old account-named logs when
switching an existing game to character mode.

## Guide pages

The `guides/` directory holds player guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `rp-sessions`,
`rp-never-a-quota` (a principle), and the staff page `rptracker-staff`. They explain the system to players in general
terms, without exact numbers, and link only to pages this contrib or its
required dependencies ship. With evennia-guides installed they appear on its
web guide; without it they're ignored. To restate one for your game, add a page
with the same key to `GUIDES_DIRS`.

## Version history

See [CHANGELOG.md](CHANGELOG.md).

## Disposable guests

Exclude guests from room and channel tracking, partner detection and activity reports, including in a misconfigured IC room.

Guest identity comes from `evennia_links.guests.is_guest`, using the actual
account typeclass and playable ownership rather than a hierarchical Guest
permission check. See the reference game for restricted command composition.


## Advisory alt co-presence

The anti-gaming sweep also calls `review_alt_copresence(window_end)`. After
`RPTRACKER_ALT_COPRESENCE_COUNT` overlapping exchanges within
`RPTRACKER_ALT_COPRESENCE_DAYS` (defaults 3 and 7), it sends an advisory through
the existing `RPTRACKER_FLAG_REVIEW_HOOK`. Activated, completed sessions in
the same room or channel are compared using recorded account snapshots.
Overlapping multi-alt exchanges count once per venue. Each account gets at
most one advisory per window: while a notice from the last
`RPTRACKER_ALT_COPRESENCE_DAYS` exists, further exchanges (including a session
that joins an exchange already reported) are not reported again. Durable
notice records make reruns idempotent.

This rule never calls `session.flag()`, changes a session or withholds XP.
Staff decide whether a conversation is needed. The existing pose-spam and
manual-end-abuse rules retain their existing behavior. IC channels also
consult Links' optional communication restrictions before delivery/logging.
