# Changelog — evennia-rp-chargen

All notable changes to `evennia-rp-chargen` will be documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.6.3] - 2026-12-25

- Allow XP 0.7 in the optional `xp` extra; its award and spending services are unchanged.

## [0.6.2] - 2026-12-24

- Add `services.awaiting_review_count()`: how many finalized sheets await staff, or `None` when approval isn't required. `+chargen/list` says how many sheets match when it shows only the first 50.
- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.
- Keep invalid Signature Power and Accuracy values readable.
- Keep tag names unique across kinds at runtime: `+chargen/tag` and the admin
  refuse a tag whose key, name or alias another tag already uses, as the
  ruleset already does for its own tags.

## [0.6.1] - 2026-12-16

- Lock both distinct finalized subjects after a successful opposed contest, with rollback-safe cache handling and commit-time lock messages.

## 0.6.0

### Breaking

- Signature Moves use persistent single-field drafts instead of command-line objects. Finishing validates the complete definition and rejects stale revisions. Combat build locks cover pips, Abilities and equipped Signatures; corrections require explicit combat relock.

## [0.5.0] - 2026-10-22

### Breaking

- Ability addresses use `ability/tag` in commands, displays and prompts; colon and equals-tag forms are refused. Staff grants use `character=ability/tag` at base level; `/level character=level` changes the most recently granted copy for that staff character until another grant or server reload. Revoke and refund are separate switches using `character=ability/tag`. Raw unknown, ambiguous and stacked switches are refused. Signature Move drafts remain part of the upcoming combat changes.

## [0.4.4] - 2026-10-22

- Allow XP 0.6 in the optional `xp` extra; its award and spending services remain compatible with the revised grant command syntax.

## 0.4.3 — 2026-10-20

- Add the staff-only `chargen-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## [0.4.2] - 2026-10-18

### Documentation

- A new player guide page, `signature-moves`: designing moves, the library and
  equipped loadout, and when equipped moves lock. It's hidden while
  `RP_CHARGEN_MOVES_REVEALED` is off. `character-sheet` now says a new ability
  is equipped straight away when the loadout has room, and links the new page.

## 0.4.1 — 2026-10-12

- Optional disposable guest trials support finalized checks without approval inside tagged trial rooms, and +stats/reset for repeated builds. Ordinary approval policy is unchanged.
- Trial resets clear ratings, abilities and purchase history; guest deletion also removes purchase history. Trials spend their resettable starting allowance only.

## [0.4.0] - 2026-10-10

### Added

- Free revisioned SignatureMove libraries with separate equipped loadouts,
  stable keys, author/edit/equip/archive commands and optional host validation.
- Independent move reveal control, scene locks and equipped Signature change
  guards for fight-long combat snapshots. Migration 0004 preserves existing
  sheet/catalog history; authoring unequipped moves stays available in combat.

## [0.3.2] - 2026-10-10

### Fixed

- The `xp` extra accepts evennia-xp up to 0.5 (`>=0.2,<0.6`). It still capped
  at `<0.3`, so `pip install evennia-rp-chargen[xp]` couldn't resolve against
  current evennia-xp. The ledger calls it makes (`spend_xp`, `refund_xp`,
  `CharacterXP.current_balance`) are unchanged since 0.2.

## [0.3.1] - 2026-10-10

- **Added:** a player guide page for evennia-guides, `character-sheet`
  (drafting, pips, abilities and flaws, and build locks), in `guides/` and the
  package data. It describes the system in general terms, without exact numbers,
  and links only to pages this contrib or its required dependencies ship.
  Without evennia-guides it's ignored.

## [0.3.0] - 2026-10-08

### Added

- Change guards (`evennia_rp_chargen.guards`). Every service that changes a
  build sends `build_change_requested` with a `BuildChange` after its own
  rules pass and before anything is written or paid. Covered: ratings and
  pips (including staff `/setstat`), equip and unequip, acquire and upgrade,
  taking and removing flaws, and staff grants and revokes. A receiver returns
  a message to refuse. Staff changes are asked too, with no override. A guard
  that raises or answers with anything else refuses the change (fail closed).
  Auto-equip skips quietly when a guard refuses the equip. Clearing pips from
  every stat asks about each stat first, so a refusal clears none of them.
- `locks.frozen(character)`: whether a lock freezes any scope on a non-draft
  sheet, for partner state that must freeze with the build.
- `locks.locked_message()`: the lock refusal, shared by chargen and partners.

### Changed

- `services.staff_set_stat` takes an optional `by`, which `+chargen/setstat`
  passes, so guards can see who made the change.

## [0.2.1] - 2026-10-08

### Changed

- `RP_CHARGEN_PIP_NOUN` now defaults to `"pips"` instead of `"edge"`, and the
  command help says "`+` pips" rather than "edge". Set
  `RP_CHARGEN_PIP_NOUN = "edge"` to keep the old wording. The API, stored
  sheets and ruleset keys are unchanged.

### Documentation

- New README section, "Renaming things for your game": every player-facing
  noun setting with its default, the catalog-name route, and the command
  rename recipe (with its own help docstring).
- Updated the preview version and documented the pilot origin, dependency
  boundaries and pose/session lock lifecycle.

## [0.2.0] - 2026-10-07

- Added the optional `EvenniaXPLedger` adapter (`[xp]` extra): allowance
  pays first, then earned XP, with full database rollback on failure.
- Upgrade writes reject stale levels and roll back their debits.
- Added live `budget_cost_overrides` per template tag (migration `0003`),
  resolved by equip, auto-equip, loadout totals and `+abilities/info`.
  Rebalances keep existing loadouts equipped, flag over-budget sheets and
  block new equips until the budget permits them. Flaws cost zero.

## [0.1.0] - 2026-10-02

### Added

- **Sheets.**
  - `CharacterBuild` tracks the life cycle: draft, finalized, and approved
    when approval is required.
  - `StatHandler` stores rung keys and pip counts in one Attribute, never
    scores.
- **Allocation.** `FreeAllocation`, `PointBuyAllocation` and
  `ArrayAllocation`, chosen by `RP_CHARGEN_ALLOCATION`.
  - Changes that break the allocation are refused.
  - Finalizing waits until nothing is left to do.
- **Pip policy.** An edge budget and per-stat caps; weakness is free, capped,
  and never buys edge.
- **Services.**
  - Every sheet change goes through `services`, which applies policy and
    raises a player-readable `ChargenError`.
  - Staff can approve, reopen, and set ratings directly.
- **Build locks.**
  - Triggers: pose (`note_ic_action`), resolved checks, and manual
    `+lock`/`+unlock`.
  - Release on RP session end (with evennia-rptracker installed) or after an
    idle TTL.
  - Manual changes are announced to the room.
- **`ChargenSubject` and `subject_adapter`** expose playable sheets to
  evennia-rp-rules checks.
- **Commands:** `+sheet`, `+stats`, `+pips`, `+lock`, `+unlock`, and staff
  `+chargen`.
- **System checks** E001 (allocation) and E002 (pip settings).
- **Ability catalog.**
  - `AbilityDefinition` stores abilities and flaws with their effects as
    data. A template (`tag_kind`) is acquired once per tag.
  - `CharacterAbility` holds a character's copies, each with a level and
    whether it's equipped.
  - `AbilityTransaction` is the audit trail of every acquisition, upgrade,
    grant, revoke and refund.
- **Tag vocabulary.** `TagDefinition` and `DBVocabulary`: the ruleset's tags,
  overlaid by rows that staff add, rename or archive.
- **Spending.**
  - `acquire` and `upgrade` pay from the starting allowance first, then
    through the `RP_CHARGEN_XP_LEDGER` seam (`NullLedger` by default).
  - Everything happens in one transaction, and the allowance can't be
    overspent concurrently.
- **Loadout.** A budget (`RP_CHARGEN_LOADOUT_BUDGET`), frozen by the build
  lock; new abilities are equipped automatically when they fit.
- **Flaws.** Free and self-service, always in effect, refund nothing;
  staff-only flaws can't be shed.
- **Staff tools.** Grant (at any level), revoke with an exact refund, set a
  sheet's allowance, and add tags.
- **Checks.** `ChargenSubject` turns equipped abilities and flaws into
  modifiers.
- **Seeding.** `rp_chargen_seed` seeds tags from the ruleset and abilities
  from `RP_CHARGEN_CATALOG_SEED`, idempotently, with `--update` to refresh.
- **Commands** `+abilities`, `+spend`, `+upgrade`, plus `+chargen/grant`,
  `/revoke`, `/allowance` and `/tag`.
