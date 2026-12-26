# evennia-social

`SOCIAL_IGNORE_MUTE_ALIAS` defaults to `True`, retaining `+mute` as an alias
for personal `+ignore`. Set it to `False` when installing Moderation's staff
`+mute` command, then reload the command sets. `+ignore` remains available.

Managed property integration uses Links' optional `LINKS_ROOM_TRAVEL` and
`LINKS_ROOM_VISIBILITY` providers. A three-way travel answer can explicitly
admit a character to a private, unvisited home or deny entry; `None` preserves
existing teleport rules. Home arrival and summon/join acceptance recheck
admission, so an occupant's consent never substitutes for the owner's grant.
Remote presence and empty hangout discovery respect managed-room visibility;
self, same-room and existing staff visibility remain intact. Individual
unfindable/scene privacy continues to apply. Social imports no property package.

> ⚠️ **Preview status.** This contrib is in the [evennia-contribs-staging](https://github.com/an0n-b1nary/evennia-contribs-staging) pre-upstream channel. APIs may change before the contrib is submitted to `evennia/evennia`.

The social quality-of-life command layer for [Evennia](https://www.evennia.com/)
games: character profiles, player/venue discovery, private messaging,
ignore/mute, consensual teleportation, OOC room chat, navigation
shortcuts, and room mood.

This is a **leaf** layer — it depends on [evennia-posing](../evennia_posing)
but nothing depends on it. Install it once you have the pose pipeline in
place.

---

## What's included

| Name | Purpose |
|---|---|
| `SocialCharacterMixin` | Character mixin: profile/page/ignore/summon/home state, ignore-filter `msg()` |
| `SocialRoomMixin` | Room mixin: `hangout_type`, `allow_teleport` |
| `HANGOUT_TYPES` | Tuple of valid `+hangouts` categories |
| `commands/finger.py` | `CmdFinger` — profile view/edit, bio (`EvEditor`), followed themes |
| `commands/discovery.py` | `CmdWhere`, `CmdHangouts` — player/venue discovery |
| `commands/presence.py` | `CmdUnfindable`, `CmdWho` — per-character presence and a `who` that honours unfindable |
| `watch.py` | Watch lists, watch hiding, and the one rule (`shows`) for every watch surface |
| `commands/watch.py` | `CmdWatch` — `+watch` connect/disconnect alerts |
| `integrations/maps.py` | Who's here on the live map (`present`), wired only when `evennia-maps` is installed |
| `commands/filtering.py` | `CmdIgnore` — character, full-player and exception entries |
| `commands/messaging.py` | `CmdPage` — private OOC messaging |
| `commands/teleportation.py` | `CmdSummon`, `CmdJoin` — consensual teleport requests |
| `commands/ooc.py` | `CmdOoc` — OOC room chat |
| `commands/navigation.py` | `CmdOocTeleport`, `CmdHome` — instant shortcuts |
| `commands/tel.py` | `CmdTel` — enhanced `@tel` with fuzzy matching and access tiers |
| `commands/roomconfig.py` | `CmdRoomConfig` — designate a room as a hangout |
| `commands/roulette.py` | `CmdRoulette` — scene-idea stub for games to extend |
| `search.py` | `find_room()`, `find_room_for_player()` — fuzzy room matching |
| `social.py` | `is_staff()`, `get_connected_characters()`, `find_character()` |

**No Django models.** State lives on Character, Room and Account attributes; no schema migration is needed.

---

## Installation

```
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/game_systems/evennia_social&egg=evennia_social"
```

This pulls in `evennia-posing` automatically (hard dependency).

Add to `INSTALLED_APPS` in `server/conf/settings.py`:

```python
INSTALLED_APPS += ["evennia_posing", "evennia_social"]
```

Run `evennia migrate` to create Social’s page delivery tables.

---

## Integration recipe

### 1. Mix the Character and Room typeclasses

Put the social mixins **before** the posing mixins so ignored content is
filtered before header/highlight processing runs:

```python
from evennia_posing import PosingCharacterMixin, PosingRoomMixin
from evennia_social import SocialCharacterMixin, SocialRoomMixin

class Character(SocialCharacterMixin, PosingCharacterMixin,
                 ObjectParent, DefaultCharacter):
    ...

class Room(SocialRoomMixin, PosingRoomMixin, ObjectParent, DefaultRoom):
    ...
```

Both mixins override hook methods (`at_post_move`, `at_post_puppet`, `msg()`
on Character) and call `super()` to chain — the order above is required for
`msg()`'s cooperative behavior (ignore-filter runs first, then
header/highlight). Order between the two Room mixins does not matter since
they touch disjoint state.

Account subscribers also need channel filtering. Compose `SocialAccountMixin`
before `DefaultAccount` and `DefaultGuest` (and any host class overriding
`channel_msg`), in both communication modes:

```python
from evennia_social import SocialAccountMixin

class Account(SocialAccountMixin, DefaultAccount):
    pass

class Guest(SocialAccountMixin, DefaultGuest):
    pass
```

It filters in `channel_msg`, preserving delivery to other subscribers.
`SocialCharacterMixin` also filters custom character subscribers whose host
supplies Evennia's channel receive hooks (stock characters lack those hooks).
IC channel hosts should set `is_ic = True` on their channel typeclass; RP
tracker's `ICChannel` already does. IC lines use the character's post level.
Ordinary OOC channel lines use the player-level boundary even for exceptions.
Ignored lines use a placeholder by default; `+ignore/channels hide` suppresses
them entirely. No channel contrib or channel typeclass change is required.
Private Places table talk combines ignore decisions from both the effective
NPC and its responsible player before Posing formats the line. Builder+ staff
override applies to the responsible player once. Murmur cues use the same
recipient policy and never reveal the private text.

### 2. Add the commands to your CharacterCmdSet

```python
from evennia_social.commands import (
    CmdFinger, CmdWhere, CmdHangouts, CmdIgnore, CmdPage,
    CmdSummon, CmdJoin, CmdOoc, CmdOocTeleport, CmdHome,
    CmdRoomConfig, CmdRoulette, CmdTel, CmdMood, CmdUnfindable, CmdWatch,
)

class CharacterCmdSet(CmdSet):
    def at_cmdset_creation(self):
        self.add(CmdFinger)
        self.add(CmdWhere)
        self.add(CmdHangouts)
        self.add(CmdIgnore)
        self.add(CmdPage)
        self.add(CmdSummon)
        self.add(CmdJoin)
        self.add(CmdOoc)
        self.add(CmdOocTeleport)
        self.add(CmdHome)
        self.add(CmdRoomConfig)
        self.add(CmdRoulette)
        self.add(CmdTel)   # replaces Evennia's stock @tel
        self.add(CmdMood)
        self.add(CmdWatch)
```

### 3. Register the settings this contrib reads

```python
# server/conf/settings.py

# Dbref of your OOC hub room. Required for +ooc and +home's fallback.
OOC_ROOM_DBREF = "#2"

# "visited" (default) restricts player @tel to rooms they've visited or
# control; "open" allows any public room.
TELEPORT_MODE = "visited"
```

`+finger` needs no settings — its fields are self-contained
`AttributeProperty` state.

### 4. Designating hangouts

`+hangouts` only lists rooms that have been designated as hangouts. Use
`+roomconfig` (included above) to do that in-game:

```
+roomconfig/hangout bar       - designate the current room as a bar
+roomconfig/unhangout     - remove the designation
+roomconfig                   - show the current room's settings
```

Permitted for the room's owner (`control` access) or Builder+ staff. The
valid types are `evennia_social.HANGOUT_TYPES`. You can equivalently set
`room.hangout_type = "bar"` from Python.

### 5. Room mood

A mood is one line of atmosphere shown under the room's description:

```
+mood                       - show the mood and who set it
+mood Rain hammers the shutters; the fire is low.
+mood/clear                 - remove it
```

Setting or clearing it is announced to the room. `SocialRoomMixin` renders it
in `look` as `[Mood] <text> (set by <name>)`.

Who can set it:

| Situation | Who |
|---|---|
| Always | The room's owner (`control` access) and Builder+ staff |
| A public scene is running in the room | Also any active participant (not observers) |
| A scene with any other privacy tier is running | Also its host, and no one else |

The scene rules need [evennia-scenes](../evennia_scenes); without it only
owners and staff can set a mood. If your scenes app has a different label, set
`SOCIAL_SCENES_APP_LABEL`. A privacy tier this contrib doesn't recognise is
treated as private. Closing a scene does not clear the mood.

From Python: `evennia_social.mood.set_mood(room, text, setter)`,
`clear_mood(room)`, and `can_set_mood(character, room)`.

### 6. Character seams this contrib provides

- `visited_rooms` — feeds `@tel`'s "visited" teleport mode.
- `home_room` — used by `+home`.
- `last_pager`, `pending_summon_requests` — reply/consent state for
  `page`/`+summon`/`+join`.
- `profile_*`, `followed_themes` — `+finger` state.
- `watch_list`, `watch_hide`, `watch_hide_next`, `watch_connection` — `+watch`
  state, read and written only through `evennia_social.watch`.
- `at_pre_puppet`, `at_post_puppet`, `at_pre_unpuppet` — drive `+watch`
  alerts. A host Character that overrides them must call `super()`.

### 7. Optional attributes this contrib *reads* but does not own

Both are read with a defensive default, so a game that never defines them
behaves sensibly and needs to do nothing here.

| Attribute | On | Default assumed | Effect if you define it |
|---|---|---|---|
| `room_type` | Room | `"ic"` | `+where`/`+hangouts`/`+summon`/`+join`/`+home` treat `"staff"` rooms as staff-only, and `+where/ic` / `+where/ooc` filter on `"ic"`/`"ooc"`. Owned by no contrib — `evennia-rptracker` and `evennia-scenes` read it too, so it stays a game-level Room attribute. |
| `combat_state` | Character | `"idle"` | `@tel` refuses to teleport a character whose `combat_state == "in_combat"`, with a clearer message than a generic failure. Purely a nicety: if your game blocks combat movement in `at_pre_move` (the usual place), the move is rejected anyway. |

---

## Presence: unfindable

Each character chooses whether it can be found from afar, with `+unfindable`:

| Setting | `+where`, venue counts, web maps | `who` |
|---|---|---|
| `findable` (default) | shown | shown |
| `unfindable` | hidden | hidden |

Being in the same room always reveals a character, and staff see through
unfindable, with an `(unfindable)` marker in `+where` and on the map.
Unfindable means unlisted: it is privacy from people who aren't there, not
invisibility. A `dark` value stored by an earlier version reads as `unfindable`.

Every presence surface asks `evennia_social.presence`, so they can't disagree.
In-game code calls `is_findable(character, viewer)` (location) or
`is_listed(character, viewer)` (online at all); web code with no in-game viewer
calls `is_publicly_findable(character)` / `is_publicly_listed(character)`.

Web code that knows the visitor's character passes it through
`web_viewer(viewer)` first: the same-room exception is for someone who is
there, so a character that isn't connected in game counts as the public. Code
that checks many characters at once calls `findable_among(characters, viewer)`,
which returns the findable characters' pks and asks the room visibility policy
(`LINKS_ROOM_VISIBILITY`) once per room rather than once per character. The
map's who's-here overlay and evennia-rptracker's map overlays use both.

`who` lives in the AccountCmdSet. To leave unfindable characters out of it, add this
contrib's `CmdWho` there; it replaces Evennia's command of the same key:

```python
from evennia_social.commands import CmdWho

class AccountCmdSet(default_cmds.AccountCmdSet):
    def at_cmdset_creation(self):
        super().at_cmdset_creation()
        self.add(CmdWho)
```

Add `CmdUnfindable` to the CharacterCmdSet with the other social commands.

### Who's here on the live map

With [`evennia-maps`](../evennia_maps/README.md) 0.7 or later installed, this
contrib answers the map's `collect_tile_overlays` seam with `present`: the
names of connected characters in each room. There's nothing to configure. When
both apps are installed, `ready()` connects the provider
(`integrations/maps.py`). Set `SOCIAL_MAPS_APP_LABEL` if your map app has a
different label.

The map follows the table above. Players see only findable characters, in
both the names and the "N here" count. Staff see everyone, with the
`(unfindable)` marker. From evennia-maps 0.9 the live map passes
the viewer, the character the visitor plays on the website, and the same-room
rule applies too: if that character is connected and standing in the room, the
names and count there include unfindable characters, as `look` would. A
character that isn't connected in-game doesn't count as being there, even if
your game leaves offline characters in rooms. Names appear only on the live
map, which requires a login, never on the public SVG map. The provider makes
one pass over live sessions per render, with no query per tile.

## Watch

`+watch <character>` watches a character, `+watch/remove <character>` stops,
and bare `+watch` lists the watched characters and which are online. Watchers
who are being played get a live `[Watch]` alert (message type `watch`) when a
watched character gains its first puppet session or loses its last. Further
sessions and account-only logins aren't transitions, and offline watchers get
nothing, then or later. Lists and settings are per-character Attributes. Lists
hold character ids and the names they had when added, never account names.

Every watch surface (the list's status and both alerts) asks
`watch.shows(character, watcher)`; the list's "online" also needs
`watch.is_online(character)`. A watched character shows as offline when:

| Rule | Source |
|---|---|
| `who` wouldn't list it to the watcher (`+unfindable`, with the same-room and staff see-through) | `presence.is_listed` |
| It hides from watchers (`+watch/hide on`, or a one-time `next`), staff watchers included | `watch.hidden` |
| Either side's account ignores the other, at any level | `ignore.ignore_level` in both directions |
| Either side is a guest | `evennia_links.guests.is_guest` |

Staff see through `+unfindable` in `+watch` as `presence.is_listed` decides
(not while quelled; `who` also counts an account-level Builder).
`+watch/hide` hides a player from staff watchers too.

`+watch/hide next` hides the following connection, from its first puppet to
its last unpuppet; later connections use the standing on/off setting.
`+watch/hide off` turns off the standing hide, cancels a pending `next` and
ends a one-time hide in progress immediately. Changing hide settings never
alerts anyone; a connection that becomes visible mid-way alerts normally when
it ends.

Lifecycle: `SocialCharacterMixin.at_post_puppet` of the first session starts a
connection (a later session, or a re-run while connected, does nothing), and
`at_pre_unpuppet` of the last session ends it, judged before Evennia stows the
character. `at_pre_puppet` of a first session drops a status a crash left
behind. Reload re-attaches puppets without hooks, so nothing fires. A
character already online when this release is loaded by reload has no
connection recorded: its extra sessions start none, an armed `next` waits for
its next connection, and its first disconnect sends no alert. At shutdown,
Evennia marks every account disconnected before unpuppeting, and Social ends
those connections silently. Hosts that override `at_pre_puppet`,
`at_post_puppet` or `at_pre_unpuppet` must call `super()`. A host that
unpuppets characters of an account that isn't marked connected (`is_connected`
False) gets no disconnect alert for them. A host `at_post_puppet` that
bypasses the chain, like evennia-npcs' NPCs, starts no watch connection and
sends no alerts. In `MULTISESSION_MODE` 0 or 2, Evennia's takeover of a
character from another session is a real disconnect followed by a connect.
Switching a character's last session to another character, or to an NPC,
likewise ends the connection, and with it any one-time hide.

In account communication mode, `who`'s account table and watch alert times
together can link a character to its account. Players opt out with
`+watch/hide` and `+unfindable`.

## The severed `+ooc` scene-log coupling

The source project's OOC room-chat command called its scene-logging system
directly. That's the same kind of game-specific coupling `evennia_posing`
solved with the `pose_recorded` signal — so `CmdOoc` in this contrib fires
that same signal (`pose_type="ooc"`) instead of calling `record_pose()`.
This preserves the documented behavior ("OOC messages do not affect pose
order") while still giving your game's `pose_recorded` glue listener (see
evennia-posing README step 4) a chance to log OOC chat if it wants to:

```python
@receiver(pose_recorded)
def on_pose_recorded(sender, character, pose_text, pose_type, location, **kwargs):
    from evennia_scenes.capture import capture_to_scene
    capture_to_scene(character, pose_text, log_type=pose_type)  # pose_type may be "ooc"
```

---

## Screen-reader support (optional)

Install the `[accessibility]` extra to get plain-list renderings of
`+where` and `+hangouts` for players with `screenreader_mode` enabled:

```
pip install -e "...&egg=evennia_social[accessibility]"
```

Requires [evennia-accessibility](../../utils/evennia_accessibility). Falls
back to the standard fixed-width table when not installed — this is a soft
dependency, not a hard requirement.

With its `+readmode`, the placeholder for an ignored player's pose or say waits in
order like the line it replaces, though its message type is `system`.

## Guide pages

The `guides/` directory holds player guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `social`,
`glossary-hangout`, and the staff page `social-staff`. They explain the system to players in general terms,
without exact numbers, and link only to pages this contrib or its required
dependencies ship. With evennia-guides installed they appear on its web guide;
without it they're ignored. To restate one for your game, add a page with the
same key to `GUIDES_DIRS`.

---

## Version history

See [CHANGELOG.md](CHANGELOG.md).

## Optional profile providers

`SOCIAL_PROFILE_PROVIDERS` is a list of dotted paths to `(viewer, target) -> dict`
callbacks. Returned label/value fields are appended to `+finger`; each provider
owns its visibility policy. Missing or failing providers are logged and skipped.
For gathering leans, install resources and add
`"evennia_rp_resources.profile.gathering_field"`. Leave the list empty when no
extra fields are needed; social acquires no new dependencies.


Room-owner rights in `+roomconfig` and `+mood` use
`evennia_links.rooms.can(character, room, "configure")`. Without a provider this
is the existing control-lock check. A configured provider can grant rights to
owners/residents/stewards without granting general Evennia control. Staff and
mood's scene-host/participant permissions remain independent. See Links' room
provider settings; Social never imports an ownership package.

### Host temporary mood permission

`SOCIAL_ROOM_MOOD_PERMISSION` accepts a callable or dotted path taking
`(character, room)`. Return True to grant, False to deny, or None to defer to
the existing staff, scene and Links configure checks. Exceptions and invalid
results deny. This permission only sets temporary mood text; it does not grant
room configuration. Building 0.3 supplies `evennia_building.access.steward_mood_permission`.

Room configuration display also renders an optional room method
`get_extra_room_details(viewer)`, returning `(label, value)` pairs. Cooperative
host mixins can show provenance here while keeping it out of ordinary look text.
Displaying metadata does not grant configuration permission.

## Disposable guests

Guests may page staff only, return to their own lounge with +ooc/+home, appear marked in connected listings, and stay out of permanent public presence.

Guest identity comes from `evennia_links.guests.is_guest`, using the actual
account typeclass and playable ownership rather than a hierarchical Guest
permission check. See the reference game for restricted command composition.
Guests can't use `+watch`, and guest characters can't be watched.


## Communication identity

See [Links' communication identity guide](../../base_systems/evennia_links/README.md#communication-identity)
for `EVENNIA_COMMS_IDENTITY`, display mixins and the startup check. Social's
commands read the mode; they do not need different cmdsets per mode.

- `"account"` (default): `who` keeps its account table and Social's `page`
  requires a character. Hosts can also mount Moderation's account paging.
- `"character"`: `who` lists each distinct puppet by display name, with
  character staff-run markers and a character count. Unpuppeted sessions
  are omitted, guest characters remain listed, and presence rules still
  apply. Developer/Admin `who` keeps Evennia's privileged session table;
  `doing` always uses the public table.
- In character mode, mount Social's `CmdPage` in the **account and guest
  account cmdsets** as well as the character cmdsets. Visitors without a
  puppet can page staff-owned characters only. A visitor's Msg sender is
  their account: staff can identify them, and public histories use
  `Newcomer`. Staff reply with `page <message>` through a private
  `last_pager_account` pointer, without resolving public account names.
  Staff replies without a puppet use the public label `Staff`, and the
  paged player can answer them the same way.

`+watch` lists and alerts show only character names, in both modes.

The reference game uses character mode; its focused seams also exercise
account mode.

## Personal boundaries

Both communication modes share these rules:

| Command | Effect |
|---|---|
| `+ignore <character>` | Hide this character's posts and block contact |
| `+ignore/full <character>` | Hide every character on that player's account |
| `+ignore/except <character>` | Show this character's posts, still block contact |
| `+ignore/channels hide\|show` | Omit ignored live channel lines or show placeholders |
| `+ignore/boards hide\|show` | Omit ignored board posts or show placeholders |
| `+ignore/remove <character>` | Remove only the entry made under this name |
| `+ignore/clear` | Remove all entries, including earlier unnamed full ignores |
| `+ignore` | Show only your named entries, labelled full or except |

A character entry overrides a covering full ignore. An exception without
any full ignore also blocks contact while showing posts. Changing hidden to
except (or back) updates that character's entry. Removing an entry may
leave a covering full ignore active. Add, except and remove replies never
depend on who owns another character. Character-mode lists show no account
names or unnamed alts; account-mode lists additionally show account names.

Posts include room poses, says and OOC, IC channel lines and crafting
events. Hidden poses, says and OOC become muted placeholders; hidden
crafting events are suppressed as before. Contact includes pages,
whispers, summon/join requests, direct combat and crafting service proposals.
An exception shows posts and Companion objects but still blocks contact.
A blocked page stays in the sender's history and is hidden from the
recipient's, so neither history reveals the ignore to the sender.
OOC channel lines from a player with any ignored character remain filtered,
including for exceptions. Staff senders always bypass filtering; staff readers
also see every board post and channel line.

`/full` can reveal alts by how it filters. Use it to enforce boundaries,
including when someone follows you onto alts; do not use it to discover who
plays whom. The list and replies show only names you explicitly added.

`evennia_social.ignore.ignore_level(viewer, character)` is the shared API:
`"none"`, `"posts"` (posts visible, contact blocked), or `"hidden"`.
`set_entry`, `remove_entry`, `clear` and `named_entry` own mutations and
named lookups; `blocks_channel` covers ordinary OOC delivery. Viewer may be
an account or a character. Full coverage uses playable ownership, including
offline characters; staff characters are exempt. Optional consumers must
gate imports on Social being installed.

`+ignore/boards hide|show` controls hidden authors on IC and OOC boards.
`hide` omits their posts; `show` is the default and uses a placeholder, never
the ignored content. This account-shared preference also works without a
selected character. Without Social, optional consumers leave posts visible.

`+ignore/channels hide|show` controls live lines on both IC and OOC channels.
The default `show` replaces ignored lines with
`[<channel>] An ignored player said something.` without their content or
sender names. `hide` suppresses them entirely. The preference is shared by
the account, including across characters and account-only sessions, and is
independent of the board preference. Other subscribers receive the original
line. Senderless system announcements pass through.

The Links `ignore_mode(viewer, sender, kind)` seam also serves channels:
`channels` checks OOC player boundaries; `ic_channels` checks character post
levels and exceptions. Both use the `channels` preference. Missing, invalid
or failing providers leave content visible, as for boards. Full ignores
also cover NPCs currently puppeted by an ignored account.

**History limitation:** Evennia 6's `channel/history` command and website
channel history read the shared channel log directly, bypassing subscriber
receive hooks. They can show ignored content under either preference. The
log stays complete for other readers and staff; this release filters live
delivery only. Ignore is a comfort filter, not a privacy boundary.

Data lives in `account.db.ignore_entries`, keyed by named character id,
with level, fallback name and owner ids. Existing `account.db.ignore_list`
entries retain full protection and appear as “N earlier full ignores, made
before names were recorded”. They cannot be removed by guessing a
character name; only `/clear` removes them. This is a lazy interpretation
of existing attributes, requiring no data or schema migration. Code that
previously read or wrote `ignore_list` directly must adopt the shared API
for named entries. Combat and Crafting do so when Social is installed.

## Staff-run character identity and communication policy

`SOCIAL_STAFF_RUN_MARKER = True` adds a public `(staff-run)` marker to
`+finger`, player-facing `who`, and `+where`. The default is off.
`evennia_social.identity.staff_run_marker(character)` supplies the same
display-only suffix for host website lists/profiles. It checks current
account roster permissions, including offline characters and quelling;
`SOCIAL_STAFF_PERMISSION` defaults to Builder. When NPCs is installed,
currently controlled NPCs also reflect their controller's account status.
It never identifies the account or links other alts.

Page delivery and explicit OOC chat consult Links' optional communication
restriction seam before persistence, room delivery or pose-recorded signals.
Existing guest pages remain staff-only. Moderation uses this seam to preserve
staff contact while stopping communication with other players.

## Shared temporary atmosphere and sensory prose

Mood uses Links' `decorate` policy, shared with temporary crafted room layers.
The existing `SOCIAL_ROOM_MOOD_PERMISSION` extension retains its grant/defer/deny
semantics; a temporary grant never permits installation or lasting configuration.
`+roomconfig/smell <text>` and `/sound <text>` set free owner-written sensory
prose (400 characters; empty clears), using `configure` permission. These work
without Crafting; its room sensory commands append fixture lines when installed.
Tuple-tagged `crafting_event` messages from hidden ordinary players are fully
suppressed, without a pose placeholder or header. Staff keep existing bypass
semantics. Item events never enter Social/Posing's ordinary pose processing.

## Personal notice ignores

When Links requests `kind="notices"`, Social uses its existing OOC contact
boundary (`blocks_channel`): hidden/full named and legacy full ignores, including
posts exceptions, suppress notice text and counts. Boards/channel placeholder
preferences do not change this boundary. Existing staff sender/viewer bypasses
apply. Social does not require the optional Inbox package.

### Offline page alerts

Social retains page history in Evennia's messages. When the optional Inbox is
installed, add this source to `LINKS_NOTICE_SOURCES`:

```python
"social-pages": "evennia_social.integrations.notices.SocialPageNoticeSource",
```

Install the `inbox` extra or install `evennia-notices` separately and follow its
setup. Offline alerts belong to the exact playable character. The account-wide
`social-pages` preference controls summary, immediate or off delivery. Alerts
contain a generic message and the `page/last` command. Reading or clearing an
alert leaves the page in Social history.

After an upgrade, Social can import eligible pages newer than a character's old
`last_page_seen` cutoff, or all eligible pages when the cutoff is unset. The old
history did not distinguish delivered live pages from offline pages, so a
historic live page can have an unread alert. Newly sent pages record that
distinction. Inbox collection runs on puppet, or staff can quietly transfer a
batch using `evennia transfer_social_page_notices --character '#42' --limit 100`.

While Inbox is unavailable or deliberately disabled, Social gives its aggregate
page reminder on puppet. Restoring Inbox can recover pending offline activity.
Previously acknowledged or attempted reminders do not replay. Disposable guests
receive connected reminders only.
