# Changelog — evennia-scenes

## [Unreleased]

## [0.8.12] - 2026-12-25

- Page links on the scene archive, live list, scene log and edit history come from the shared `evennia_links/_pagination.html`. They are numbered, keep every other query parameter, show the total ("Page 2 of 5 · 93 entries"), and a wrong or out-of-range page number shows the first or last page instead of a 404. The web pages need `evennia_links` in `INSTALLED_APPS`.
- `LINKS_WEB_PAGE_SIZE` changes how many scenes and saved versions a page shows (20). Scene logs stay at 25 entries, and a live scene still opens on its latest page and refreshes itself.

## [0.8.11] - 2026-12-24

- Log private Place table talk with a durable Place-name label. Guard capture with the accepted scene run revision so delayed lines cannot append to a resumed run.

## [0.8.10] - 2026-12-23

- Added `+scene/uninvite <character>`. The scene's creator or staff can withdraw an invite in the room's running pose-private or view-private scene, even from someone who has left the room, and can also remove a participant who was never invited. The creator and staff can't be uninvited, and a public scene refuses it. An unknown name, or someone already uninvited, is told "isn't invited"; repeating it is harmless. An online target is told. Nothing is written to the scene log.

- Uninviting makes the character an observer again. Their earlier poses, pose count and the log are kept, but they aren't listed as a participant and lose the credit that follows from it: Lore inspiration for the scene, Plots participation for scenes linked later, and Crafting teaching's shared scene. In a view-private scene they lose read access on every game and web surface at their next request. The scene's creator isn't told about them posing afterwards.

- Participants listed in a private scene without an invite, including rows kept by migration 0004, are invited on their next IC action, which counts as seated. `+scene/uninvite` can remove them first.

- Fix a race where a seat that rests on an invite could be taken after the invite was withdrawn. Arrival, `+scene/join` and IC actions now take such a seat only while the invite holds, and `/join` announces a rejoin only if the seat was kept.
- `+scene/invite` writes the seat and the invite in one save, and the privacy switch re-checks each participant on the locked row before inviting it. A concurrent `+scene/uninvite` can no longer leave an invited observer who can still read a view-private scene. Every invite write, with Topics enabled or not, now takes the row's lock before deciding.

- Removed the dormant `/publish` handler; `+scene/publish` is refused like any unknown switch.

- Added `SceneParticipant.objects.invite()`, `revoke()` and `seat_for_action()`, `seat(..., by_invite=)` and `Scene.has_standing_seat()`. `seat()` no longer takes `invite=`; use `invite()`. No migration.

## [0.8.9] - 2026-12-23

- Entering a scene's room records you as an observer, in every scene. A seat (role participant) comes from an IC action (pose, say, emit, dice, combat) in a public scene, `+scene/join`, `+scene/invite` or opening the scene; the creator and invited characters arrive seated. Participant lists and counts show participants only: `+scene`, `+scene/info`, the website's scene page, scene list and live list, and the API's `participant_count`. The `+log` recent list shows only scenes you took part in.

- OOC never takes a seat in any scene: it is logged, but it doesn't register or promote a participant, count as a pose or move a scene from open to active.

- Fix pose-private and view-private scenes not stopping uninvited characters from posing. An uninvited character's IC action still shows and is logged, but it gives no seat or pose count and doesn't start the scene. They are warned each time, and the scene's creator is told once, wherever they are, when they are online (`SceneParticipant.runner_notified_at`). The notice is recorded only when the creator has a live session, not just a cached session id, and a notice that fails to send is retried on the next action. An uninvited arrival is told the scene is invite-only. Staff hold a seat without an invite.

- Switching a running scene to pose-private or view-private invites the scene's participants (including any who used `+scene/leave`; the creator needs no invite) and tells the runner who was invited. Observers stay observers.

- `+scene/join` treats an unknown privacy tier as invite-only.

- An IC entry with no author (`LogEntry.create_entry(author=None, ...)`) no longer starts a scene: only a seated character's IC action does.

- Added `Scene.has_seat`, `SceneParticipant.objects.seat()`/`arrive()`/`seated()`, `LogEntry.IC_LOG_TYPES`, `create_entry(..., seated=)` with the transient `entry.seat_refused`, `capture_to_scene(..., seated=)` (which now returns the entry) and `permissions.is_scene_staff`.

- Migrations 0003 (`runner_notified_at`) and 0004 recount every participant's pose count from its non-deleted IC entries and make rows with none observers, unless invited or the scene's creator. The 0.8.9 recount counts each character's IC entries. Entries don't record whether they counted as activity, so emits logged with `capture_room_event`/`counts_as_activity=False` before 0.8.9 count toward their author's poses.

## [0.8.8] - 2026-12-21

- Fix `+scene` in a room with no running scene listing view-private and archived scenes to anyone there. It now lists the newest scenes you can read, still filling the list from older ones.

- In-game scene readers (`+scene/info`, `+scene/desc <number>`, `+log`, the `+log` recent list, `+log/edit`, `/history`, `/diff`) use the website's visibility rule: unknown privacy tiers fail closed, archived scenes are missing for players, and an entry in a scene you can't read is reported as not found. Staff can still open an archived scene in game by number or entry id; lists never show archived scenes.

- A scene's creator can read it unless it is archived, in the game, on the website and through partners that ask `can_view_scene` (Topics, Plots). Added `permissions.visible_scenes`, the queryset form of the rule, and `can_view_scene(..., staff_sees_archived=)`.

- The website's log-entry edit page refuses an author who can no longer read the scene.

- The `+log/edit` and `+scene/desc` editors check access again when a reload restores them and before each save. An author who lost access meanwhile, for example because the scene became view-private, sees nothing new and can't save. Requires evennia-links 0.8.20.

- `+scene/desc <number>` edits the numbered scene even in a room with a running one, instead of the running scene.

- Fix `+log <number>=<page>`, which refused every page, including the one `+log` suggests.

- Preserve editor buffers and their save context across reloads and restarts.

- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.

## [0.8.7] - 2026-12-16

- Make persisted scene closure and archive saves atomic with their post-save receivers, so consent hooks cannot race a resume.

## [0.8.6] - 2026-12-11

- Recheck directly linked scenes for topic follows using existing Scene visibility.

## 0.8.5 — 2026-11-26

- Show eligible story-scoped plot backlinks for the selected playable character when Plots 0.8.3 is installed.

## 0.8.4 — 2026-10-20

- Add the staff-only `scenes-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## [0.8.3] - 2026-10-18

- Guide pages: `scenes` notes that room events can be logged without counting as poses, and what a scene's web page links to.

## [0.8.2] - 2026-10-16

- Add explicit non-activity entry capture with preserved authorship, ordering
  and signals, without starting scenes, creating/rejoining participants or
  incrementing pose counts. Ordinary player-authored emits retain their behavior.
- Add `capture_room_event` for environmental output attributed to a character
  who may be elsewhere, using the event room's newest open/active scene.

## [0.8.1] - 2026-10-10

- **Added:** a player guide page for evennia-guides, `scenes` (opening a scene,
  privacy tiers and logs), in `guides/` and the package data. It describes the
  system in general terms, without exact numbers, and links only to pages this
  contrib or its required dependencies ship. Without evennia-guides it's
  ignored.

## [0.8.0] - 2026-10-10

- **Added:** every colour in the stylesheet is a shared `--evennia-color-*` theme
  token with its previous colour as the fallback, so a host stylesheet that
  sets the tokens on `:root` rethemes this contrib's pages along with the
  others. Nothing changes until a host sets one. The token list is in
  evennia-accessibility's README.

## [0.7.0] - 2026-10-10

- **Added:** every authoring form names the character it writes as ("Posting as
  **Name**") above its submit button, and the button is described by that text for
  screen readers, so a player with several characters can't post as the wrong
  one unnoticed. Authoring views put `acting_character` in the template context;
  the label is `evennia_accessibility/_acting_as.html`. Requires
  evennia-accessibility 0.3.1 for the `[web]` extra.
- A character picked on the website (Evennia's own puppet link) now applies to
  every page and write here when the game installs evennia-links 0.8.1's
  `WebCharacterMiddleware`. No change is needed in this package.

## [0.6.1] - 2026-10-09

- **Fixed:** the website now resolves the acting character from the account's
  playable characters through `evennia_links.characters.web_character`, so a
  visitor who is not connected in-game still acts as their character. Before, only
  a live puppet counted: pages and writes that need a character treated the
  visitor as having none ("A puppeted character is required") unless the account
  was also in the game. Requires evennia-links 0.8.

## [0.6.0] - 2026-10-07

- **Added:** `?created_after=` and `?created_before=` on `/api/v1/scenes/`.
  Inclusive bounds on `created_at`; each takes an ISO 8601 datetime (with or
  without an offset; naive values are read in the server timezone) or a bare
  date, meaning midnight. They combine with `?status=` and with the archive
  default. An unparseable bound is a 400 naming the parameter, never a silently
  dropped filter. Ported from the source project's REST API filters.

## [0.5.2] - 2026-10-02

- **Fixed:** command helpers import the public accessibility export so the installed
  partner's screen-reader preference is honored; the absent-partner fallback remains.

## [0.5.1] - 2026-10-02

- Stack labelled table rows below 640px while retaining table semantics and desktop columns.

## [0.5.0] — 2026-10-02

- **Added:** privacy-checked live scene reading, a separate happening-now list,
  last-page defaults, and ten-second polling with a manual refresh fallback.
- **Fixed:** API detail/log routes can read live web-readable scenes while the
  default list remains the archive; OOC pagination preserves its filter.
- **Added:** live scene links in map overlays and in-game visibility notices.

## [0.4.0] — 2026-10-02

- **Added:** immutable public scene numbers, migration backfill, command lookup,
  API output, and permission-aware links to related rooms, lore, plots, events,
  and participants.
- **Fixed:** scene archive dates now fall back to creation dates correctly.

- **Changed:** web templates use the self-contained namespaced stylesheet and
  table, metadata, and empty-state conventions.

- **Changed:** HTTP staff checks use the shared ``evennia_links`` predicate.

## [0.3.0] — 2026-08-15 — map tile overlays

### Added
- `integrations/maps.py` — the `has_active_scene`, `recent_scene_count` and
  `recent_scenes` map tile overlays. With `evennia-maps` installed,
  `ScenesConfig.ready()` connects the provider to its `collect_tile_overlays`
  signal: live scenes highlight their tile, closed scenes drive an activity
  heatmap, and the three newest public logs link out of the tile popup. Four
  queries for the whole grid; nothing to configure; nothing imported when the
  map is absent. New `SCENES_MAPS_APP_LABEL` setting (default `"evennia_maps"`).

  Each overlay applies `WEB_READABLE_PRIVACY` itself. That is the reason the seam
  is a signal at all: `Scene.room_id` is a bare pk with no privacy dimension, so a
  map reading it directly would pin every view-private scene for every anonymous
  visitor. `recent_scenes` stays public-tier even for staff — it renders as links
  to log pages, which leak by URL — while `recent_scene_count` widens for staff,
  who need the heatmap to show where play actually happens.
- `recent_public_scene_ids_by_room()` is public in that module: any surface needing
  "the newest readable logs for these rooms" should ask for it rather than
  re-deriving the privacy rule.
- `TestWebPagesRender` — every scene page (archive, scene detail, log-entry edit
  form, edit history, diff) is now rendered for real via `response.render()`.

### Changed
- The old `TestSceneTemplatesLoad` only called `get_template()` on each file, on
  the stated reasoning that a contrib cannot full-render in isolation because the
  templates extend the host's `website/base.html` and reverse the host-wired
  `evennia_scenes:` namespace. That reasoning was wrong: Evennia ships both
  `website/base.html` and its own urlpatterns, so a test module can mount this
  contrib's routes itself and splat Evennia's in after them. Compiling a template
  resolves no `{% extends %}` or `{% include %}` target and reverses no URL, so
  the old check could not have caught the `NoReverseMatch` and missing-partial
  faults that shipped in sibling contribs. Replaced with real renders.

---

## [0.2.0] — 2026-08-01

### Added
- `Scene.WEB_READABLE_PRIVACY` and `Scene.is_web_readable(privacy)` — the
  canonical answer to "may a web visitor read this scene's log?", declared
  next to the `Privacy` enum. Games adding their own web surface should ask
  these rather than re-deriving the tier set.

### Fixed
- **Privacy could fail open on an added tier.** `SceneListView` and the DRF
  `SceneViewSet` filtered `privacy__in [PUBLIC, POSE_PRIVATE]`, while
  `_can_view_scene()` — which gates `SceneDetailView`, `LogEntryHistoryView`
  and `LogEntryDiffView` — tested `!= VIEW_PRIVATE`. Those agree only while
  exactly three tiers exist. A game adding a fourth tier got it hidden from
  the listing and the API but *served* by the detail page and the edit-history
  drill-downs. All consumers now ask `is_web_readable()`, which is a
  membership test, so an unclassified tier is private everywhere.
  No behaviour change for the three shipped tiers; no migration.

## [0.1.0] — 2026-06-14

Initial extraction from source MUSH project.

### Added
- `Scene` model with full status lifecycle (open → active → closed) and three
  privacy tiers (public, pose-private, view-private).
- `SceneParticipant` through-model tracking per-character joins, leaves, pose
  counts, invite flags, and observer/participant roles.
- `LogEntry` model for capturing poses, emits, says, OOC comments, dice rolls,
  combat actions, and system messages within a scene.
- `LogEntryVersion` append-only edit-history table (via `AbstractVersion` from
  `evennia-links>=0.3`).
- `capture_to_scene(character, content, log_type)` — public hook for pose
  recording; call from your character typeclass.
- `register_room_entry(room, character)` — public hook for auto-registering
  arriving characters as participants; call from `Room.at_object_receive`.
- `CmdScene` (`+scene`) with switches: `/open`, `/close`, `/resume`, `/title`,
  `/desc` (EvEditor), `/privacy`, `/invite`, `/join`, `/leave`, `/info`.
- `CmdLog` (`+log`) with switches: `/edit`, `/history`, `/rollback`, `/diff`,
  `/ic`, `/ooc`. `CmdLog` inherits `EditingMixin` from `evennia-links>=0.3`.
- Django signals: `scene_opened`, `scene_started`, `scene_closed`,
  `log_entry_created`.
- Web views: `SceneListView`, `SceneDetailView`, `LogEntryEditView`,
  `LogEntryHistoryView`, `LogEntryDiffView` (requires `[web]` extra).
- DRF API: `SceneViewSet` (read-only) with nested `/log/` action (requires
  `[web]` extra).
- 5 Bootstrap-compatible HTML templates extending `website/base.html`.
- `render_scene_ref(scene_id)` display helper for cross-system soft-references.
- `SCENES_STAFF_LOCK` settings seam (default `cmd:perm(Builder)`).

### Dependencies
- `evennia>=6.0`
- `evennia-links>=0.3` (provides `AbstractArchived`, `AbstractVersion`,
  `EditingMixin`)
