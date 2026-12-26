# Changelog

## [Unreleased]

## [0.7.4] - 2026-12-26

- Show derived proposal categories in Building commands, web pages and staff review. Linked Jobs requests now save the category while preserving exact legacy-schema bindings and frozen Building snapshots.

## [0.7.3] - 2026-12-25

- Add a resident's separate Places-management grant, with independent in-game and property-form grant/revoke actions. Changing fixture-install rights preserves the Places grant.

## [0.7.2] - 2026-12-24

- Add `services.pending_submissions()` and `services.pending_submission_count()`, shared by `/building/` and `+buildadmin`. The page now lists only each submitted project's latest revision, oldest first, as the command already did.

## [0.7.1] - 2026-12-13

### Added

- `visibility.room_visibility_many(rooms, viewer)`, also offered as
  `room_visibility.many` for Evennia Links' batch room visibility. It gives the same
  answers as `room_visibility` room by room in a fixed number of queries, so a map
  overlay asking about many rooms no longer costs three or more queries per room.
  `access.managed_access_many` is the batch form of `managed_access`; both share one
  copy of the rules.

## [0.7.0] - 2026-12-11

### Breaking

- Entrances that share a room no longer answer `in`. Building keeps its fallback `in` only on a room's sole live interior entrance, where Maps does not infer one: approving a second interior removes it, archiving one of two restores it, and restoring a property re-evaluates the room instead of reinstating the archived alias.
- A room has at most one exit answering `in` and one answering `out`. Door aliases, approvals, frontier connections and restores refuse a second; submission also refuses drafts that already hold one. With Maps installed, a game's `in`/`out` direction synonyms count as those triggers; without Maps, `o` counts as `out`.
- Restore now also refuses an archived entrance whose aliases clash with another exit, not only its name. Property and frontier restore compare the commands each exit actually exposes, so a Maps exit's `in` clashes with a stock `enter` when `enter` is an `in` synonym, and a returning frontier exit can't take a command a live or another returning exit already answers.
- Migration 0007 removes the generated `in` from shared, claimed and archived entrances and drops it from stored archives, routes, agreements, consents and submissions, re-binding their fingerprints and linked Jobs answers, even while Jobs is disabled. A stored `in` is dropped only where the exit still carried the generated tag, so staff edits made while a property was archived still block its restore. The migrate run that applies 0007 then re-evaluates every property room with the live rules, including Maps direction synonyms. Stored exit records no longer include the managed `in`.

### Other

- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.
- Known limit: a room with one Maps-nested interior and one unmapped interior stores no fallback `in`, but Maps may still infer `IN` for the mapped one (#343).

## [0.6.0] - 2026-12-10

- Attach retained property interiors to their placed parent space when supported Maps is installed. Upgrade existing boundaries while preserving names, history and fallback aliases.

## 0.5.0 — 2026-10-24

### Breaking

- Move all staff operations to `+buildadmin` and refuse the old `+build` staff
  forms. Review outcomes, environment and manual geometry approval, restoration
  and passage application use actor-bound confirmations of current records.
  Revisions, expected owners and stewardship guards are no longer typed.
- Transfers, property archival, coordinated frontier retirement, stewardship and
  replacement passage use persistent private drafts, one field per command,
  followed by an exact-state preview and confirmation. Draft changes, new
  affected apartments, changed access grants and shop stock invalidate tokens.
  Shop transfers require an explicit stock choice; passage still needs both
  current owners to agree separately. Reasons follow ` # ` and retain literal
  punctuation.
- Register the staff companion in the reference game, update the packaged staff
  guide and remove the final command syntax exceptions.

## 0.4.0 — 2026-10-24

### Breaking

- Split player commands into `+build`, `+collab`, `+property`, `+consent`,
  `+passage` and `+frontier`; refuse old player forms. Draft and live-room
  edits use the character's current room. Staff forms remain for the next wave.
  Switches match case-insensitively by unique player prefix and are refused
  once, without naming staff actions.
- Replace typed guards and agreement wording with actor-bound, expiring previews
  and confirmation tokens. Use separate terrain/region commands and persistent
  room plans instead of structured command-line fields.
- Preserve literal punctuation, including equals signs, in room descriptions.
- Generated doors use destination names with direction aliases. Entrances gain
  `in`; departures follow anchor names with `out`, `o`, `outside`. Custom names
  remain fixed. Review warns about geometry and automatic rename clashes.
- Migrate existing generated defaults and stored exit references, fingerprints,
  archive data and linked Jobs bindings. Automatic renames preserve agreed
  passage and restoration through stable exit identity.

## 0.3.4 — 2026-10-20

- Add the staff-only `building-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## 0.3.3 - 2026-10-18

- Rewrote the player guide in the guide format as two pages, both hidden while
  `BUILDING_REVEALED` is off: `building` (drafting, review, your home and
  apartments) and `building-frontier` (public places, collaborators, mixed
  settlements and stewards).
- `+build` help lists `+build/new frontier=<name>`, and the README's version
  line matches the package.

## 0.3.2 - 2026-10-14

- Expose room lifecycle and transaction locks for fixture consumers; allow explicitly requested inactive-owner lookup without awarding archived furnishing credit.

## 0.3.1 — 2026-10-13

- Expose an atomic property-transfer partner signal and explicit shop stock choice in commands and web forms.
  Only a trailing `;return` or `;transfer` selects stock; other semicolons stay in the transfer reason.
- Correct shop reconciliation guidance to use individual property identities.

## 0.3.0 — 2026-10-12

- Add public frontier and atomic mixed settlements with independently owned interiors.
- Add accepted collaborators, lead-only management and exact contributor/recipient agreements.
- Freeze explicit grid connections; validate mapped geometry or require manual staff certification.
- Add public stewardship, temporary mood permission, inactivity flags without automatic action,
  coordinated retirement, replacement connections and connectivity-preserving restore.
- Add selected-character web/command controls, public growth map/API/overlay and reference seams.
- Preserve 0.2 migrations, ordinary pending snapshots and apartment passage inside mixed homes.

## 0.2.0 — 2026-10-11

- Add exact-candidate attachment consent, independent one-level apartments and
  durable agreed passage for apartment owners, residents and accepted entry guests.
- Protect passage through parent locks, room overrides and transfers without
  granting parent editing, installation, remote presence or floor-plan rights.
- Add staff archive/restore preserving geometry, belongings and audit history;
  refuse child stranding and require both current owners for replacement passage.
- Add character-specific, deduplicated quiet-property review flags with a
  configurable 35-day threshold and reveal grace; never reclaim automatically.
- Add command/web/admin surfaces, generic apartment seeds and partner seams.

## 0.1.0 — 2026-10-11

- Add private interior drafts, frozen review snapshots, Jobs/native review and
  atomic promotion with individual ownership and audit history.
- Add residents, accepted invitations, private room overrides, locks, staff
  transfer and contents-preserving confirmed discard.
- Add reveal controls, optional partner adapters, command/web/API surfaces and
  a seeded reference game. Apartments and archive/restore remain future work.
