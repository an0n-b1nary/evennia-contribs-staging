# Changelog

All notable changes to `evennia-calendar` will be documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.6.6] - 2026-12-26

- The event list takes the same filters on the web, in the API and in game: `q=`, `by=`, `with=` and `tag=`, and `after=` and `before=` on the web and in the API. `by=me` and `with=me` find your own events. With evennia-plots 0.8.12 there is also `plot=`.
- Add `+calendar/list <filter>=<value>` and `+calendar/search <text>`. `+calendar/past` takes the same filters.
- **Changed:** `+calendar` and `+calendar/past` show every event, a page at a time, instead of the first 30. Hosts and tags are clickable, and the list ends with a link to its web page.
- **Changed:** `+calendar <filter>=<value>` works like `+calendar/list`. Text after a bare `+calendar` used to be ignored. `/s` is no longer short for `/staff`, now that there is `/search`.
- The web list shows each filter in use with a link that removes it, and has a Host column. Tag links keep the other filters. Giving a date lists past and upcoming events.
- **Changed:** `before=<date>` in the API includes that whole day. `after` and `before` take ISO dates only, not forms such as `10/25/2006`.
- **Fixed:** the API applies its filters in a game that sets its own `REST_FRAMEWORK`. Events at the same time keep their order from page to page.
- The "View event" action on a notice sends `+calendar/view <id>`.
- Names and titles in the in-game list are shown as plain text.
- Requires evennia-links 0.8.24.

## [0.6.5] - 2026-12-25

### Fixed
- Host invitations and waitlist offers now close at the event confirmation
  deadline, and the web invite action and form show that closed state. If the
  event is rescheduled during the request, the new time decides.

## [0.6.4] - 2026-12-25

- **Fixed:** page 2 of the event list keeps the past, staff and clusters-only filters, and a tag with `&` or a space.
- The event list's page links come from the shared `evennia_links/_pagination.html`. They show the total ("Page 2 of 5 · 93 events"), and a wrong or out-of-range page number shows the first or last page instead of a 404. The web pages need `evennia_links` in `INSTALLED_APPS`.
- The event list shows 20 rows on a page instead of 25. `LINKS_WEB_PAGE_SIZE` changes it.

## [0.6.3] - 2026-12-11

- Provide canonical Calendar tag topics and direct scene and Board post links.

## 0.6.2 — 2026-11-25

### Fixed

- Retry standalone Calendar notices when all sessions become ineligible or
  preparation fails before transport. A send with an unknown outcome remains
  held, and one failing session no longer blocks other eligible sessions (#286).

## 0.6.1 — 2026-11-09

### Added
- Optional shared Inbox adapter for RSVP transitions and reminders. Lottery
  selections and sought waitlist offers remain outstanding after reading until
  resolved or expired; ordinary invitations remain dismissible.
- Additive migration 0005 records source event identity, lifecycle generations,
  durable routing receipts and bounded pending-transfer progress. Source history
  and the one-reminder-per-RSVP receipt are preserved.
- `evennia transfer_calendar_notices` imports one bounded page, reporting held
  legacy records with unknown sender or ambiguous generation. These records
  retain their source text but never disclose it through fallback or the Inbox.

### Changed
- Requires Links 0.8.15. The optional `inbox` extra requires Inbox 0.1.1 for
  source preparation before the first login/puppet summary.
- Standalone delivery keeps its pending queue, with live lifecycle and ignore
  checks. Socket delivery follows a committed one-attempt claim; uncertain
  attempts remain recorded and do not automatically replay.

### Fixed
- Preserve editor buffers and their save context across reloads and restarts.
- Reject unknown, ambiguous and stacked switches before command lookups or
  changes, including stock command replacements.

## 0.6.0 — 2026-10-22

### Breaking
- Register `CmdCluster` for cluster management and player ranked preferences.
  Use its bare view, `/new`, `/add`, `/remove`, `/lock`, `/rank`, `/mine` and
  `/withdraw`; the former Calendar and RSVP cluster forms are refused.
- Priority token commands are now `+rsvp/tokens` and `/redeem`. All three
  commands reject stacked, unknown and ambiguous switches before parsing.

### Changed
- A generated metadata-only migration updates the cluster field help text.

### Added
- `+calendar/mine` lists upcoming hosted events and current RSVPs, including
  waitlist position and lottery status. Released RSVPs, past and cancelled
  events are excluded. Pending ranked applications remain in `+cluster/mine`
  until seating creates an event RSVP.

## 0.5.3 — 2026-10-20

- Add the staff-only `calendar-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## [0.5.2] - 2026-10-19

- **Fixed:** players are now told about their RSVPs. Being drawn in a lottery
  or seated by a cluster draw, moving up from the waitlist, being invited or
  offered a place by a host, and the reminder before an event the player is
  confirmed for each send a notice: at once if they're connected, otherwise at
  their next puppet. Before, the scheduler fired its signals with no receiver,
  so a drawn player could lose the place without knowing they'd had one, and
  host invites and pings reached only connected players. A waiting notice is
  dropped if the place has gone or the event was cancelled or has started, and
  each RSVP gets one reminder however often the sweep runs.
- **Added:** `evennia_calendar.notices` and the `CalendarNotice` model, in
  additive migration 0003. No wiring is needed.
- **Fixed:** the README's signal table gives the kwargs `lottery_drawn`,
  `cluster_drawn` and `cluster_seat_assigned` actually send.

## [0.5.1] - 2026-10-10

- **Added:** a player guide page for evennia-guides, `calendar` (scheduling, the
  three RSVP modes, lotteries, priority tokens and event groups), in `guides/`
  and the package data. It describes the system in general terms, without exact
  numbers, and links only to pages this contrib or its required dependencies
  ship. Without evennia-guides it's ignored.

## [0.5.0] - 2026-10-10

- **Added:** every colour in the stylesheet is a shared `--evennia-color-*` theme
  token with its previous colour as the fallback, so a host stylesheet that
  sets the tokens on `:root` rethemes this contrib's pages along with the
  others. Nothing changes until a host sets one. The token list is in
  evennia-accessibility's README.
- **Changed:** past and outside-month day cells share the translucent
  `surface-alt` grey, and past days use the body text colour rather than a
  separate dark grey. The difference is slight; past days still differ from
  future ones by background, and outside-month cells by having no date.

## [0.4.0] - 2026-10-10

- **Added:** every authoring form names the character it writes as ("Posting as
  **Name**") above its submit button, and the button is described by that text for
  screen readers, so a player with several characters can't post as the wrong
  one unnoticed. Authoring views put `acting_character` in the template context;
  the label is `evennia_accessibility/_acting_as.html`. Requires
  evennia-accessibility 0.3.1 for the `[web]` extra.
- A character picked on the website (Evennia's own puppet link) now applies to
  every page and write here when the game installs evennia-links 0.8.1's
  `WebCharacterMiddleware`. No change is needed in this package.
- **Fixed:** the cluster page's ranked-choice RSVP kept its own
  first-live-puppet lookup, missed by 0.3.3. A visitor not connected in-game saw
  "Log in with an active character to RSVP" instead of their preferences and
  could not RSVP from the website. It now uses the same resolver as every other
  page.

## [0.3.3] - 2026-10-09

- **Fixed:** the website now resolves the acting character from the account's
  playable characters through `evennia_links.characters.web_character`, so a
  visitor who is not connected in-game still acts as their character. Before, only
  a live puppet counted: pages and writes that need a character treated the
  visitor as having none ("A puppeted character is required") unless the account
  was also in the game. Requires evennia-links 0.8.

## [0.3.2] - 2026-10-02

- **Fixed:** command helpers import the public accessibility export so the installed
  partner's screen-reader preference is honored; the absent-partner fallback remains.

## [0.3.1] - 2026-10-02

- Stack labelled table rows below 640px while retaining table semantics and desktop columns.
- Default to a chronological list of the selected month on narrow screens, with explicit grid/list controls that work without JavaScript.

## [0.3.0] — 2026-10-02

- **Changed:** month cells label past, today, and future days, show event start
  times, and preserve full event titles for assistive and hover users.
- **Changed:** standalone event pages explain the in-game RSVP path while
  clustered events retain their ranked web RSVP route.

- **Changed:** web templates use the self-contained namespaced stylesheet and
  table, metadata, and empty-state conventions.

- **Changed:** map overlays show public lottery events to both player and staff
  viewers; ``is_staff_event`` is not a visibility flag. HTTP staff checks use
  the shared ``evennia_links`` predicate.

## [0.2.0] — 2026-08-15 — map tile overlay

### Added
- `integrations/maps.py` — the `upcoming_events` map tile overlay. With
  `evennia-maps` installed, `CalendarConfig.ready()` connects the provider to its
  `collect_tile_overlays` signal and mapped rooms list their upcoming events,
  soonest first, in the tile popup. Two queries for the whole grid; nothing to
  configure; nothing imported when the map is absent. New
  `CALENDAR_MAPS_APP_LABEL` setting (default `"evennia_maps"`).

  An event has no room of its own — it reaches the map only through a linked
  `Scene`, so the provider resolves the scenes app through the existing
  `CALENDAR_SCENES_APP_LABEL` gate and the overlay is empty without it.
  The map overlay returns the same events to player and staff renders;
  `is_staff_event` selects public lottery RSVP mode rather than visibility.
- `TestWebPagesRender` — all twelve pages (month grid, list, event detail,
  cluster detail with its ranked-choice form, event create/edit/cancel/invite,
  tag management and creation, cluster create/edit/membership, exclusions) are
  now rendered for real via `response.render()`, with the test module doubling
  as a test URLconf.

### Changed
- The old `TestTemplateCompile` asserted only that each of the twelve templates
  loads. Compiling a template resolves no `{% extends %}` or `{% include %}`
  target and reverses no URL, so it could not have caught the `NoReverseMatch`
  and unparseable-argument faults that shipped in sibling contribs — a page can
  be a guaranteed 500 with every template compiling cleanly. Replaced with real
  renders. No product bugs found; every page rendered first time.

---

## [0.1.2] — 2026-07-05 — fix app-label defaults and gate hardening

- `CALENDAR_SCENES_APP_LABEL` default changed from `"scenes"` → `"evennia_scenes"` to
  match `evennia_scenes`'s real Django app-label. Out-of-the-box contrib-to-contrib
  installs now resolve the cleanup hook correctly without overriding the setting.
- `CalendarConfig.ready()` membership gate replaced with the robust
  `apps.is_installed(label) or any(cfg.label == label …)` pattern (same as
  `evennia_boards`); eliminates false negatives when apps register via a
  dotted-path `AppConfig` subclass.

---

## [0.1.1] — 2026-07-05 — add SceneCalendarLink bridge model

- `SceneCalendarLink(AbstractAuthoredLink)` model: links a `CalendarEvent` to a
  Scene via an integer soft-reference (`scene_id`). Owned by evennia_calendar per
  the bridge-ownership convention. Uniqueness: one link per `(event, scene_id)`.
- `CalendarConfig.ready()` now registers a `connect_soft_ref_cleanup()` hook to
  cascade-delete orphaned `SceneCalendarLink` rows when a Scene is hard-deleted
  (gated on `CALENDAR_SCENES_APP_LABEL` being present in `INSTALLED_APPS`; default
  label: `"evennia_scenes"`).
- `SceneCalendarLinkAdmin` registered in `admin.py`.
- Migration `0002_scenecalendarlink`.
- **evennia-links** is now a runtime dependency (was a dev/test-only dep prior to
  this release). Add `evennia-links` to your `INSTALLED_APPS`.

## [0.1.0] — 2026-06-25 — initial extraction

Initial extraction and packaging from a source MUSH project.

### Added

- `CalendarEvent` model with three RSVP modes: open, capped, and staff lottery
- `EventCluster` model for grouped ranked-choice RSVP across parallel events
- `ClusterRSVP` + `ClusterRSVPPreference` through-model for ranked preferences
- `RSVP` model with status machine: confirmed / waitlisted / invited / lottery-entered / lottery-selected / released
- `PriorityToken` model with `EVENT` and `CLUSTER_RANK1` scopes
- `EventTag` staff-managed thematic tag list
- `EventExclusion` mutual-exclusion pair for standalone events
- `CalendarMaintenanceScript` — Evennia DefaultScript running every 10 min:
  - Lottery draw 72 h before event (`run_lottery`, `run_cluster_lottery`)
  - Confirmation expiry at 24 h deadline (`expire_unconfirmed`)
  - Post-event token issuance (`issue_post_event_tokens`)
  - 24 h reminders (`event_starting_soon` signal)
- `ensure_calendar_script_running()` — idempotent server-start hook
- `CmdCalendar` (+calendar / +cal): creation, viewing, editing, cancellation, cap, tags, exclusions, cluster management
- `CmdRsvp` (+rsvp): RSVP, cancel, confirm, list, waitlist, invite, ping, token management, cluster ranked-choice RSVP
- 10 Django signals covering the full event/RSVP lifecycle
- Web views: `CalendarMonthView`, `CalendarListView`, `CalendarEventDetailView`, `ClusterDetailView` (GET + POST)
- Web authoring views: create/edit/cancel/invite/tag/exclusion/cluster views
- 12 Bootstrap 4 templates (all URL-namespaced as `evennia_calendar:*`)
- REST API: `CalendarEventViewSet` (read-only) with `after`/`before`/`emphasis`/`is_staff_event` filters
- `permissions.py` and `authoring.py` for web permission gates
- `forms.py` with 9 forms (Bootstrap 4 + ARIA base classes)
- Anti-favoritism guard: `is_staff_event` blocks pre-inviting in both commands and web views
- Accessibility shim: optional `evennia-accessibility` integration for screenreader-friendly command output
- `CALENDAR_STAFF_LOCK` settings seam for configurable staff permission level
- `SITE_URL`-gated web link helper for in-game MXP `|lu` links
- BSD-3-Clause license
