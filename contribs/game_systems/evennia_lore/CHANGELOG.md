# Changelog — evennia-lore

All notable changes to `evennia-lore` will be documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.10.12] - 2026-12-26

- **Fixed:** only an entry's author and staff can open its history and diff pages or use `+lore/history` and `+lore/diff`. Anyone could read a restricted or draft entry's text there on the web, and any player could read a restricted entry's text with `+lore/diff`. The lore page shows its version count to the author and staff only.

## [0.10.11] - 2026-12-26

- The tag and theme filters on `/lore/`, the API's `?tag=` and `+hint <topic>` match a whole tag name in any case, so "Ruin" no longer finds "Ruins of Old". A theme lean does too: a partial theme name typed on `/lore/lean/` no longer matches.
- `+lore/acquired` and `/lore/mine/` leave out archived entries. Unarchiving an entry brings it back.
- `+hint` and the shipped session context provider use the room's primary region and skip archived regions, as the map does.
- `+lore/plot` says when you can see a plot but can't link to it. A private plot reads the same as a missing one, there and in `+investigate/plot`.

## [0.10.10] - 2026-12-25

- **Breaking:** `+lore <page>` is gone. `+lore` opens a list that shows ten entries at a time: `n`, `p`, `t`, `e` and `q` turn its pages or close it, and it closes by itself on the last page. `LINKS_GAME_PAGE_SIZE` changes the size. `+lore <anything>` now says how to browse, read and search instead of ignoring the argument.
- `+lore` in screen-reader mode leaves out the rules and ends each page with a plain "Page 2 of 5." line that names the commands.
- Page links on `/lore/` and `/lore/mine/` come from the shared `evennia_links/_pagination.html`, and `evennia_lore/_pagination.html` is gone. They keep every other query parameter, show the total ("Page 2 of 5 · 93 entries"), and a wrong or out-of-range page number shows the first or last page instead of a 404. The web pages need `evennia_links` in `INSTALLED_APPS`.

## [0.10.9] - 2026-12-24

- Add `evennia_lore.queues`: `submissions()`, `affirmation_requests()`, `review_submissions()` and `review_count()`. `/lore/queue/` and `+lore/queue` list from them, and the count matches the page.

## [0.10.8] - 2026-12-23

- Lore inspiration pays only a linked scene's seated participants (role participant), not observers who walked into the room. The RP-tracker partner source is unchanged.

## [0.10.7] - 2026-12-11

- Provide published Lore topics using major tags and direct active region links.

## 0.10.6 — 2026-11-26

- Link entries to eligible story threads with Plots 0.8.3 and filter plot relationships by the receiving character's access.

## 0.10.5 — 2026-11-25

### Fixed
- Retry standalone notices when delivery stops before any session write. A
  started write with an unknown outcome remains held to prevent replay.
- Continue delivery to other eligible sessions when one session fails.

## 0.10.4 — 2026-11-15

### Added
- Optional shared Inbox adapter for character-owned affirmation, decline and
  unsealing events, with immutable historical snapshots, live access/ignore
  checks, quiet backlog transfer and dismissible alerts.
- Additive migration 0006 retains source history and durable routing/uncertainty
  receipts. Unknown legacy provenance is preserved held without disclosure.
- Bounded `transfer_lore_notices` management command, optional `inbox` extra,
  reference-game opt-in examples and populated upgrade/removal verification.

### Changed
- Requires Links 0.8.15; optional Inbox 0.1.1. Standalone routing remains available
  when Inbox is absent, disabled or unconfigured, without consumed-event replay.
- Guest ordinary alerts and source-only advisories retain no new queue records.
- Serializes source decisions and stale unsealing; repeated unchanged decisions
  reuse identity, while genuine later transitions remain separate events.

### Fixed
- Preserve editor buffers and their save context across reloads and restarts.
- Reject unknown, ambiguous and stacked switches before command lookups or
  changes, including stock command replacements.

## 0.10.3 — 2026-10-25

### Fixed
- Save investigation leans as persistent character Attributes shared by commands,
  the web form and passive selection. Leans and clearing them survive cache
  eviction and restarts; bare `+investigate` on a new character shows no lean.

## 0.10.2 — 2026-10-23

### Changed
- Accept Crafting 0.12 in the optional crafting dependency range. Tome crafting
  uses the unchanged crafting service API.

## 0.10.1 — 2026-10-22

### Documentation
- Distinguish whole-plot lore links from questions managed with `+thread`.

## 0.10.0 — 2026-10-22

- **Breaking:** `+tome/desc <description>` takes a bare value; the former leading
  `=` form is rejected without changing the draft.
- Update Crafting examples and optional dependency support for Crafting 0.11.

## [0.9.0] - 2026-10-22

### Breaking

- Submit with `/submit <title>`, then set `/kind <id>=<kind>` and
  `/scene <id>=<scene#>` separately. Scene and plot links use `/scene` and
  `/plot`; staff major tags use `/major <id>=<tag>`.
- Share with `+share <id>=<character>`. Recognition facets use
  `+lorecraft/recognise #entry[/<niche>]=<feature text>`.
- Select book pages with `read <item>=<page>`. Positional page suffixes and
  stacked or unknown switches are refused before any action or draft change.
- Authors can configure their own unpublished entries. Other players still
  cannot resolve them, and sharing still requires published, held lore.

- Require Links 0.8.12 for explicit page selection without positional fallback.
  No stored lore, tome, citation or recognition data needs migration.

## [0.8.5] - 2026-10-21

- Rename the staff web queue to Lore Review and show its publication-approval
  section only when `LORE_REQUIRE_APPROVAL` is enabled. Affirmation requests
  remain available in both modes; older submissions are preserved.

## 0.8.4 — 2026-10-20

- Add the staff-only `lore-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## [0.8.3] - 2026-10-18

- Guide pages: `lore` now lists its main commands and covers how characters learn lore (sessions, `+investigate` leans, sharing, `+forget`), restricted entries and `+hint`, reading books and tomes that cite lore, edit history, and the XP lore earns.
- README: a Guide pages section.

## [0.8.2] - 2026-10-17

- Permit Crafting 0.10 (Patterns) in the optional crafting extra. Lore's
  crafting integration is unchanged.

## [0.8.1] - 2026-10-16

- Permit Crafting 0.9 in the optional crafting extra. The successful-page-read
  integration remains compatible with physical letter seals.

## [0.8.0] - 2026-10-15

- Add page-specific and book-wide citations with the `read` acquisition source,
  and paid recognition features visible only to holders or staff. Crafters must
  hold published lore; restricted citations are recorded for review.
- Add fixed staff LoreTomes and persistent authoring drafts without requiring
  crafting. Successful reads grant knowledge; previews, contents, custom
  redaction, failed reads and inspection never grant knowledge or XP.
- Limit object lore tagging to staff or controllers, preserve shipped history
  with an additive migration, and exercise real host and absent-partner seams.
- Journal revision citations and citation-preserving editions remain a separate
  bridge; these features do not yet extend to owner-written journals or copies.
- Reject citations on blank journals before spending, and preserve journal and
  edition OOC text attribution through the shared read command.
- Let authors remove stale draft citations and recognition after changing pages
  or losing lore holdings; clear empty facets without discarding the draft.

## [0.7.2] - 2026-10-11

- **Changed:** player-facing wording says "plot" where it said "plot thread",
  following evennia-plots 0.7, where a thread is now a question inside a plot:
  `+lore/link/plot` and `+investigate/plot` help and messages, the web lean
  form's "Plot (number or name)" choice, and the sealed-lore reminder. Nothing
  else changes.

## [0.7.1] - 2026-10-11

- **Fixed:** a plot lean (`+investigate/plot`, or "Plot thread" on the web lean
  form) never matched anything, so lore linked to that plot never got the lean's
  extra weight. The match filtered on a field plots doesn't have, and the error
  was swallowed. It now matches by plot number (`3` or `#3`, which is what
  `+investigate/plot` stores) or by part of the plot's name. Without evennia-plots
  installed it still matches nothing.

## [0.7.0] - 2026-10-10

- **Added:** a `lore` section in evennia-maps' room panel (0.9+), for the room's
  primary region and the viewer's character. Entries it knows are linked; public
  entries it doesn't know are listed locked, with `LORE_MAP_LOCKED_NOTE` beside
  them; restricted entries it doesn't know are counted, never titled. Staff see
  every entry, restricted ones noted. `LORE_MAP_ENTRY_URL_NAME` names the entry
  route. Three queries per click.

## [0.6.0] - 2026-10-10

- **Added:** every colour in the stylesheet is a shared `--evennia-color-*` theme
  token with its previous colour as the fallback, so a host stylesheet that
  sets the tokens on `:root` rethemes this contrib's pages along with the
  others. Nothing changes until a host sets one. The token list is in
  evennia-accessibility's README.

## [0.5.0] - 2026-10-10

- **Added:** every authoring form names the character it writes as ("Posting as
  **Name**") above its submit button, and the button is described by that text for
  screen readers, so a player with several characters can't post as the wrong
  one unnoticed. Authoring views put `acting_character` in the template context;
  the label is `evennia_accessibility/_acting_as.html`. Requires
  evennia-accessibility 0.3.1 for the `[web]` extra.
- A character picked on the website (Evennia's own puppet link) now applies to
  every page and write here when the game installs evennia-links 0.8.1's
  `WebCharacterMiddleware`. No change is needed in this package.
- **Added:** two layers per entry. `body` is the IC content and may be false; the
  new `accuracy` (accurate, inaccurate, partly, open) and `ooc_notes` are the OOC
  layer and are never false. Inaccurate and partly accurate entries need notes.
- **Added:** kinds (`LORE_KINDS`, default Fact, Rumor, Legend; `LORE_ACCURATE_KINDS`,
  `LORE_DEFAULT_KIND`). A Fact is always accurate; a new Rumor or Legend starts open.
- **Added:** affirmation, separate from publication: authors request it, staff affirm
  or decline with a note. Declines show only to the author and staff. Affirmation
  pins a digest, so any later edit reads "edited since affirmation".
  `LORE_STAFF_REVIEW_HOOK` files requests as tickets.
- **Added:** staff-only sealed notes (accuracy stays open), unsealed by hand with
  `+lore/unseal`; holders are told now or at next login (`LoreNotice`), and
  `lore_unsealed` fires. Concluding a plot thread with sealed linked lore reminds
  whoever concluded it (evennia-plots 0.4.0's `concluded_by`).
- **Added:** commands `+lore/kind`, `/ooc`, `/accuracy`, `/affirm`, `/decline`,
  `/seal`, `/unseal`, `/submit/<kind>`; two-part web detail page, kind and
  affirmation filters, affirmation requests in the queue, API fields; guide pages
  `lore` and `ic-may-mislead`.
- **Migrations:** 0003 adds the fields and `LoreNotice`; 0004 marks entries staff
  approved through `LORE_REQUIRE_APPROVAL` as affirmed.
- **Fixed:** filtering the API for `affirmation=none` includes declines hidden
  from the caller, so comparing listings cannot reveal another author's decline.
- **Fixed:** staff can read restricted entries and their sealed notes with
  `+lore/read` without acquiring them first, matching the website and API.
- **Fixed:** the new-entry web form selects `LORE_DEFAULT_KIND` instead of always
  choosing the first configured kind.

## [0.4.1] - 2026-10-09

- **Fixed:** the website now resolves the acting character from the account's
  playable characters through `evennia_links.characters.web_character`, so a
  visitor who is not connected in-game still acts as their character. Before, only
  a live puppet counted: `/lore/mine/` rendered empty, access to restricted
  entries was judged as if nobody were asking, and submissions were denied, unless
  the account was also in the game. Requires evennia-links 0.8.

## [0.4.0] - 2026-10-07

- **Added:** a shipped `LORE_SESSION_CONTEXT_PROVIDER`,
  `evennia_lore.integrations.session_context.get_session_context`. It gives the
  passive trickle the session's room, the room's primary region (evennia-regions)
  and the plot threads linked to any scene the session overlapped
  (evennia-rptracker's scene links, then evennia-plots' `ScenePlotLink`). Each
  partner is found through its `LORE_*_APP_LABEL` and is optional; an absent one
  drops only its part of the context, and a failing one is logged without losing
  the rest. The setting still defaults to `None`, so existing games keep
  tag-only weighting until they opt in. Ported from the source project's
  provider, which every game wiring the trickle had to rewrite.

## [0.3.1] - 2026-10-02

- Stack labelled table rows below 640px while retaining table semantics and desktop columns.

## [0.3.0] — 2026-10-02

- **Changed:** scene-link commands accept public scene numbers from evennia-scenes 0.4.0; stored soft references remain database keys.

- **Changed:** web templates use the self-contained namespaced stylesheet and
  table, metadata, and empty-state conventions.

- **Changed:** privacy and status metadata are staff-only in the web templates;
  HTTP staff checks use the shared ``evennia_links`` predicate.

## [0.2.0] — 2026-08-15 — map tile overlay

- **Added:** `integrations/maps.py` — the `has_lore` map tile overlay. With
  `evennia-maps` installed, `LoreConfig.ready()` connects the provider to its
  `collect_tile_overlays` signal and mapped rooms whose primary region has readable
  lore gain a pin. Two queries for the whole grid; nothing to configure; nothing
  imported when the map is absent. New `LORE_MAPS_APP_LABEL` setting (default
  `"evennia_maps"`).

  Lore attaches to *regions* and the map draws *rooms*, so the provider resolves the
  room→region step itself through the existing `LORE_REGIONS_APP_LABEL` gate; with
  regions absent the overlay is empty rather than broken. The pin uses the passive
  pool's own eligibility — PUBLISHED + PUBLIC + not archived — for staff and visitors
  alike: it names no entry, it is drawn on a public page, and widening it for staff
  would only make the map disagree with the compendium. Lore attached to an archived
  region does not light a tile, matching the region page's own 404.

- **Fixed:** the documentation comments at the top of `_empty_state.html` and
  `_pagination.html` spanned multiple lines. Django's template tag regex is not
  `DOTALL`, so a multi-line `{# ... #}` is not a comment — its text renders into the
  page, and the usage example inside each partial was a live `{% include %}` of the
  partial itself, recursing until the stack blew. Both are now `{% comment %}` blocks.
  Surfaced while building `evennia-maps`' web surface, whose tests render templates
  rather than only inspecting view context.

- **Fixed:** `lore_list.html` built its empty-state message as
  `message="No lore entries found{% if ... %} matching your filters{% endif %}."`.
  A tag nested inside a quoted argument does not parse, so the page 500'd whenever
  the entry list was empty. Split into an `{% if %}`/`{% else %}` around two
  `{% include %}` calls.

- **Fixed:** `lore_detail.html` reversed its region, scene and plot links with a bare
  `{% url %}`. evennia_regions, evennia_scenes and evennia_plots are soft dependencies —
  a game can install the model side, so the links populate, without mounting the
  partner's `urls.py`, or can mount it under different route names. Any of those turned
  the whole detail page into a `NoReverseMatch` 500. Now resolved with
  `{% url ... as var %}`, which assigns an empty string instead of raising; the partner's
  name renders as plain text when its route is absent.

- **Fixed:** `lore_list.html` tried to accumulate the active filters into a query string
  with nested `{% with %}` blocks, so that paging could preserve them. That cannot work —
  a `{% with %}` assignment dies at its own `{% endwith %}` — and the value was never
  passed to the pagination partial either. Every page-2 link silently dropped the filter
  and showed page 2 of the unfiltered list. `LoreListView` now supplies a urlencoded
  `extra_params` (the request's query string minus `page`), which the template passes on.

- **Fixed:** the usage examples inside `_pagination.html` and `_empty_state.html` named
  `website/partials/...` paths that do not exist in this contrib, and `_pagination.html`
  documented `extra_params` as needing a trailing `&` that the partial itself adds.

- **Added:** `TestLoreListRenders` and friends — every lore page (list, detail,
  compendium, approval queue, create/edit form, lean form, history, diff) is now
  rendered for real via `response.render()`, with the test module doubling as a test
  URLconf. The partner-link seam is tested from both sides, against a second URLconf
  that mounts stub region/scene/plot routes.

---

## [0.1.3] — 2026-07-05 — fix app-label defaults and gate hardening

- `LORE_SCENES_APP_LABEL` default changed from `"scenes"` → `"evennia_scenes"`.
- `LORE_PLOTS_APP_LABEL` default changed from `"plots"` → `"evennia_plots"`.
- `LORE_REGIONS_APP_LABEL` default changed from `"regions"` → `"evennia_regions"`.
  (`LORE_RPTRACKER_APP_LABEL` was already `"evennia_rptracker"` — no change.)
- `LoreConfig.ready()` membership gate replaced with the robust
  `apps.is_installed(label) or any(cfg.label == label …)` pattern via an
  inline `_app_present()` helper; eliminates false negatives for AppConfig-path
  installs.
- Same gate hardening applied to the rptracker membership check in
  `integrations/xp.py` (`collect_lore_inspiration`).
- Updated all `_get_model(…)` third-arg defaults in `commands.py`, and all
  `getattr(settings, …)` defaults in `views.py`, `selection.py`, and
  `integrations/xp.py` to match.

---

## [0.1.2] — 2026-07-05 — add LoreInspirationCredit and XP integration module

- `LoreInspirationCredit` model: per-`(LoreSceneLink, character_id)` XP eligibility
  row. Used as `source_ref_id` for `XPLog(LORE_INSPIRATION, ...)` so the batch is
  idempotent across re-runs. Migration `0002_loreinspirationcredit`.
- `evennia_lore/integrations/xp.py` — new module with two collectors:
  - `collect_lore_authored(window_end)` — 1 XP per published `LoreEntry` authored
    within the window; skips already-awarded entries via `XPLog` pre-fetch.
  - `collect_lore_inspiration(window_end)` — 0.5 XP per `(LoreSceneLink, participant)`
    pair; participant discovery unions `SceneParticipant` rows (gated on
    `LORE_SCENES_APP_LABEL`) and `RPSessionPartner` rows (gated on
    `LORE_RPTRACKER_APP_LABEL`); falls back gracefully when either app is absent.
- Register in `settings.py`:
  ```python
  XP_COLLECTORS += [
      ("lore_authored",    "evennia_lore.integrations.xp.collect_lore_authored"),
      ("lore_inspiration", "evennia_lore.integrations.xp.collect_lore_inspiration"),
  ]
  ```

## [0.1.1] — consume EditingMixin from evennia-links

- `EditingMixin` removed from `evennia_lore/editing.py` (file deleted). The mixin
  is now imported from `evennia-links>=0.3`. No behaviour change; the mixin API is
  identical.
- **Upgrade path:** if you imported `EditingMixin` from `evennia_lore.editing`,
  change to `from evennia_links import EditingMixin`. Add `evennia-links>=0.3` to
  your `INSTALLED_APPS` entry (it was already a transitive dep of `evennia-lore`).

## [0.1.0] — 2026-06-27 — initial extraction

- `LoreTag` model: major/minor tags with `is_major` flag for thematic grouping.
- `LoreEntry(AbstractArchived)` model: full status lifecycle (DRAFT → SUBMITTED →
  PUBLISHED / REJECTED), PUBLIC/RESTRICTED privacy, moderation (flag/review), version
  history snapshots via `LoreVersion`. `LoreEntry.create_entry()` atomically assigns
  `entry_number` with retry hardening (mirrors `Job.create_job` from evennia-jobs).
- `LoreVersion(AbstractVersion)`: append-only edit snapshots; rollback support.
- 4 bridge models (owned by evennia-lore; integer soft-references on the partner side):
  - `LoreAcquisition` — per-character compendium row; `session_id` soft-ref (rptracker).
  - `PlotLoreLink` — `thread_id` soft-ref (plots).
  - `LoreSceneLink` — `scene_id` soft-ref (scenes).
  - `LoreRegionLink` — `region_id` soft-ref (regions); replaces former `LoreEntry.regions` M2M.
- 4 signals: `lore_entry_created`, `lore_entry_published`, `lore_entry_edited`, `lore_acquired`.
- `select_passive_lore()` trickle engine: weighted-random acquisition at session end; lean
  multiplier; weekly ceiling; degrades gracefully when no context provider is configured.
- `LORE_SESSION_CONTEXT_PROVIDER` seam: cross-domain context (room/region/thread IDs)
  supplied by a settings-configured callable; engine degrades to tag-only when absent.
- Configurable staff lock via `LORE_STAFF_LOCK` (default `"cmd:perm(Builder)"`); consistent
  across commands, web views, and API.
- 5 commands: `CmdLore` (+lore), `CmdInvestigate` (+investigate/+inv), `CmdShare` (+share),
  `CmdHint` (+hint), `CmdForget` (+forget). EvEditor integration for multi-line submission.
- Optional `evennia-accessibility` integration for screen-reader-friendly output.
- `EditingMixin`: generic EvEditor + difflib version-editing mixin (candidate for future
  hoisting into evennia-links once the plots contrib ships its copy).
- Website surface (`[web]` extra): `LoreListView`, `LoreDetailView`, `LoreCompendiumView`,
  `LoreApprovalQueueView`, `LoreCreateView`, `LoreEditView`, `LoreVersionHistoryView`,
  `LoreVersionDiffView`, `LoreLeanView`, `LoreApproveView`, `LoreRejectView` + accessible
  forms and Bootstrap 4 templates.
- DRF API (`[web]` extra): `LoreEntryViewSet`, `LoreTagViewSet` — self-contained (explicit
  auth/pagination/filter classes; RESTRICTED body hidden via acquisition ownership check).
- Connect soft-ref cleanup hooks registered in `LoreConfig.ready()` for all 3 partner apps
  (scenes, plots, regions), gated on each label being present in `INSTALLED_APPS`.
- rptracker listener registered in `LoreConfig.ready()` only when rptracker is present.
