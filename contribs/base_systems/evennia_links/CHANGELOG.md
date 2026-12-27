# Changelog — evennia-links

## [Unreleased]

## [0.8.24] - 2026-12-26

- Add `list_filters`: a list declares its filters once (text, person, tag, date range,
  yes or no) and its web page, API and game command read the same declaration.
  `web_filters.FilteredListMixin` and `evennia_links/_filter_chips.html` show the filters
  in use and remove one at a time, `api_filters.ListFilterSet` answers a bad value with a
  400, and `game_filters` reads `+command/list <filter>=<value>`. A bad value never shows
  the whole list.
- Add the `collect_list_filters` signal. An installed partner adds a filter of its own to
  another contrib's list.
- Add `game_text`: names and titles as plain text, and links that type a command or open
  a web page.
- `game_paging.page_list` takes a `footer`, shown at the end of the last page, and a function
  in place of the items, called for each page.

## [0.8.23] - 2026-12-26

- Add `room_lines`, marks a sender puts beside a room line (its kind, whose action it is,
  whom it is about) for a receiver's `msg()` hook. They never reach a player's client.

## [0.8.22] - 2026-12-25

- Add shared page links for web lists: `web_paging.PagedListMixin`, `paging_context`
  and the `evennia_links/_pagination.html` partial. Links keep every other query
  parameter, a page number that is wrong or out of range shows the first or last page,
  and the count reads "Page 2 of 5 · 93 posts". `LINKS_WEB_PAGE_SIZE` sets the default
  page size (20). A game that uses the partial needs `evennia_links` in `INSTALLED_APPS`.
- Add `game_paging.page_list` for long lists in the game: a fixed number of rows on a
  page (`LINKS_GAME_PAGE_SIZE`, 10), the total in the heading, and a pager that closes
  by itself on the last page. Screen-reader mode gets a plain "Page 2 of 5" line that
  names the commands. Its letters work where those of Evennia 6.0.0's own pager are
  refused with "More than one match".

## [0.8.21] - 2026-12-24

- Add the `manage_places` room action and scalar `active_scene_reference` / `scene_run_revision` helpers for room-local Places and captured scene context.

## [0.8.20] - 2026-12-22

- `EditingMixin.start_edit` takes an optional `access_check`, a module-level
  `check(caller, instance)` function. The editor asks it again when it loads the
  record, including when a reload restores a persistent editor, and before every
  save. A refusal shows nothing new and saves nothing.

## [0.8.19] - 2026-12-12

- Add the optional topic catalog and transactional producer capability.

## [0.8.18] - 2026-12-13

- Add `travel.room_visibility_many(rooms, viewer)`, `room_visibility` for many rooms
  at once. A `LINKS_ROOM_VISIBILITY` policy may offer a batch form as its `many`
  attribute, called once for all the rooms; without one each room is asked in turn.
  A batch that raises, leaves out a room or gives an answer other than True, False or
  None denies every room.

## 0.8.17 — 2026-11-26

- Notice sources may define an optional `available(context)` hook. `source_available` and
  `available_sources` apply it live: a missing hook or `available = None` means available,
  only `True` admits, any other return hides the source, and a raising hook hides it with
  one generic warning. The registry rejects any other non-callable `available`.

## 0.8.16 — 2026-11-24

- `TestRunner` cancels, at the end of each Evennia test, the reactor timers it scheduled
  and stops the looping calls of timed scripts it started, so finished tests' scripts no
  longer stay scheduled. `snapshot_timers` and `stop_new_timers` in `evennia_links.testing`
  apply the same sweep to timers a test class starts in its class-level setup.

## 0.8.15 — 2026-11-08

- Add the model-free optional notices routing/source contract and strict notice ignore evaluation.

## 0.8.14 — 2026-11-06

- Add optional, fail-open presentation filtering and a transaction-aware
  pre-change signal for durable ignore-policy bookkeeping.

- Add `CmdSessionChannel` for session-aware sends without RP tracker, keeping
  visitor restrictions local to the originating session. Document the complete
  reference-game communication composition.

- Add `CharacterCommsChannelMixin` for character-attributed ordinary channels,
  visitor sends restricted to Welcome, relay bots passed through, and public
  display names in logs shared by command history and web pages. Share `identity.sending_character` without
  requiring RP tracker.
- **Breaking:** Guest login now resolves the unique `welcome` tag in category `comms`;
  hosts must re-tag channels formerly tagged `chat` in category `guest`.
- Add the account-default communication identity setting, per-session visitor
  policy, neutral account display mixin and deferred startup/system checks.
- Give disposable guest characters generated adjective-and-animal names,
  with collision retries, numeric fallback and a configurable generator.
- Preserve editor buffers and their save context across reloads and restarts.

## 0.8.13 — 2026-10-25

- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.
- Add shared strict switch validation and readable whole-number parsing for contrib commands.
- Restore the host lock-function cache after stock-command tests temporarily
  replace settings, so mixed command suites retain contrib locks.

## 0.8.12 — 2026-10-22

- Add `positional_page=False` to `pagination.reading_target` so commands can
  require equals page values while preserving whole numeric item names.
  Existing callers retain their current behavior until they opt in.

## 0.8.11 — 2026-10-20

- Add the staff-only `links-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## 0.8.10 - 2026-10-19

- `TestRunner` stops the reactor's never-started thread pool, so the lock
  warnings each Evennia test logs are dropped instead of queueing forever.

## 0.8.9 - 2026-10-18

- Add `evennia_links.testing.TestRunner`, which removes the tasks each Evennia
  test schedules when it ends. Evennia 6.0's test mixin leaves a login task per
  test that keeps the test's objects alive, slowing long serial runs.

## 0.8.8 - 2026-10-15

- Share local book/page target resolution between independent readable providers,
  preserving exact numeric names and rejecting malformed page selections.

## 0.8.7 - 2026-10-15

- Add dependency-free authored-page helpers: immutable `Page`, explicit page
  breaks, one-based selection and a plain-text table of contents.

## 0.8.6 - 2026-10-14

- Shared temporary decorate permission, optional room lifecycle/ownership locks, and inactive-owner lookup for fixture recovery.

## 0.8.5 — 2026-10-13

- Shared, optional communication restriction signal with fail-closed evaluation,
  plus cooperative character speech and channel delivery mixins.

## 0.8.4 — 2026-10-12

- Added disposable guest identification, movement and inventory boundaries, seeded arrival and restricted account lifecycle. Shared playable-character and web-character helpers exclude guests.
- Supply stock exit traversal to restricted guests without enabling other local object commands.
- Offline guest identity reads only guest accounts' rosters, so playable-character sweeps stay a single pass. `playable_accounts()` accepts an optional account queryset.
- The guest welcome is the overridable `GuestAccountMixin.guest_welcome`; exits are supplied only when the guest's cmdset sets `no_objs`, avoiding duplicate exit commands.

## 0.8.3 ? 2026-10-11

- Add three-way travel/visibility providers and rollback-safe Evennia object transactions.

## [0.8.2] - 2026-10-10

- Added `evennia_links.rooms.can(actor, room, action)` and `owner_of(room)`.
  Configured providers are authoritative and fail closed; without providers,
  rights use control access and ownership is unknown.
- Added signature-aware dispatch for legacy and viewer-aware room visibility
  callbacks. A callback is invoked once; exceptions never trigger a retry.

## [0.8.1] - 2026-10-10

- Added: `evennia_links.web.WebCharacterMiddleware`. Evennia's website already
  lets an account pick a character (the `character-puppet` link, stored in the
  session as `"puppet"`), but contribs resolve their character from
  `request.user` alone and ignored it, so the menu could name one character
  while a post went out as another. The middleware passes the choice to
  `web_character` for one request; a chosen character on the account's playable
  list now wins over live and last puppets. Without the middleware nothing
  changes.
- Added: `evennia_links.web.web_character_context`, a context processor giving
  templates `web_character` and `web_roster`, and
  `evennia_links.characters.web_roster(user)`.

## [0.8.0] - 2026-10-09

- Added: `evennia_links.characters.web_character(user, roster_only=False)`, the
  character a web request acts as. A live puppet is preferred but not required:
  live roster puppet, then any live puppet (unless `roster_only`), then the last
  puppet if it is on the roster, then roster order. Replaces seven per-contrib
  copies, six of which saw no character for a visitor not connected in-game.

## [0.7.0] - 2026-10-09

- Added: `evennia_links.characters`, the shared playable-character membership
  (`account_ids`, `same_account`, `playable_characters`, `is_playable`), so every
  package that pays or restricts players agrees on who counts.
- Added: `evennia_links.periodic`, Monday-anchored period labels and a retrying
  queue for idempotent period batches: only failed characters retry, with
  backoff, and periods missed while paused run once unpaused.

## [0.6.0] - 2026-10-09

- Added: Registered runtime controls, staff `+runtime` and the cap-contribution collector.

## [0.5.1] - 2026-10-02

- Validate complete web staff lock strings before evaluation, and deny access
  when staff policy settings cannot be read. Malformed multi-lock strings must
  not grant staff access through Evennia's partial lock parsing.
- Add the shared ``is_staff_user(request)`` web predicate with an optional
  ``EVENNIA_WEB_STAFF_PREDICATE`` hook and fail-closed
  ``EVENNIA_WEB_STAFF_LOCK`` fallback. This replaces nine drifting HTTP
  permission mirrors while leaving per-contrib command locks unchanged.
- Test-only fix: the probe tables are now created by a `post_migrate` receiver during
  test-database setup instead of by the first `ProbeTablesTest` to run. Importing this
  contrib's test module registers probe models holding CASCADE FKs to `ObjectDB`, so every
  later `ObjectDB` hard-delete in a combined run queries those tables — which made
  `evennia test evennia_maps evennia_links` fail an unrelated maps test with
  `no such table: evennia_links_plainlinkprobe` while the reverse label order passed.
  No packaged code changed.

## 0.4.0 — collector-signal helper

- `collect_dicts(signal, **kwargs)`: `send_robust()` a collector signal and merge every
  receiver's dict response into one. Lets an "asking" app (e.g. `evennia-maps`) read data
  owned by several "answering" apps without importing any of them — each provider connects
  itself in its own gated `ready()`. A raising or non-dict receiver is logged and skipped
  rather than taking the request down. Lifted from the source game's `world.utils.collect`.
- `resolve_dotted(path)`: import and return the object at a dotted `"pkg.mod.attr"` path;
  None/empty input returns None, a bad *or dotless* path raises `ImportError`, and a missing
  attribute raises `AttributeError`. Deduplicates a helper that had been hand-rolled three times
  (`evennia_rptracker.commands`, `evennia_xp.batch`, `evennia_xp.gating`) — migrated
  `evennia_rptracker` to it, since it already depends on `evennia-links`. Left `evennia_xp`'s
  copies alone: it deliberately declares no `evennia-links` dependency, and adding one to
  dedupe a 10-line helper is a bad trade.

## 0.3.0 — shared editing framework

- `EditingMixin`: EvEditor + difflib mixin for version-tracked text editing of model
  text fields. Mix into `MuxCommand` subclasses that need `/edit`, `/history`,
  `/rollback`, and `/diff` switches. Pairs with `AbstractVersion` — the version model
  class is passed at call-time, so the mixin is not coupled to any particular domain.
  Hoisted from `evennia-lore` (where it shipped as a local copy flagged for future
  extraction). `evennia-lore>=0.1.1` now imports it from here.
- Lazy export: importing `evennia_links` does not import `EvEditor` until `EditingMixin`
  is first accessed — model-only consumers pay no extra import cost.

## 0.2.0 — soft-ref cleanup helper

- `connect_soft_ref_cleanup(target_model, bridge_model, field_name)`: registers
  a `post_delete` receiver that deletes bridge rows whose integer
  soft-reference field held the deleted pk. Compensates for the missing DB
  cascade when a bridge uses a `PositiveBigIntegerField` instead of a FK to
  an optional partner app. Hard-delete only; soft-archived records keep their
  links.

## 0.1.0 — initial extraction

- `AbstractLink`: minimal two-entity bridge base with `created_at` and generic
  idempotent `create_link()` classmethod driven by `link_fields`.
- `AbstractAuthoredLink(AbstractLink)`: adds `created_by` / `created_by_name`
  audit block for human-created bridges.
- `AbstractVersion`: append-only version-history base with `create_version()`
  and `rollback_to()` classmethods.
- `AbstractArchived` + `ArchivedManager` + `ArchivedQuerySet`: soft-archive
  mixin with default-manager filtering.
- `connect_on_ready`: import-order-safe signal-registration helper for
  `AppConfig.ready()`.

**Deferred to a future release:** `NotificationDispatcher` (multi-backend
notification delivery — in-game, email, Discord). Not yet implemented in the
source game; will be extracted once it exists.
