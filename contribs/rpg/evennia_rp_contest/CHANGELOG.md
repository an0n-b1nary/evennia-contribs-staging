# Changelog — evennia-rp-contest

## [Unreleased]

## [0.3.2] - 2026-12-25

- Mark public room lines with their actor, opponent and controllers, and a voided attempt's
  line with the character who made it and the player portraying them, for read mode. An
  opposed result is both characters' action. Message options are unchanged.

## [0.3.1] - 2026-12-24

- Use PostgreSQL key-share-compatible identity reservations while an opposed check holds its accepted resources and writes scene-linked records.

- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.
- **Breaking:** resolve tags by unique names across configured kinds; remove kind-prefixed selection and offer full names for ambiguous prefixes.

## [0.3.0] - 2026-12-17

- Add private `+contest` invitations and one-roll opposed resolution, including a neutral draw, no rewards or inbox delivery, a three-hour expiry, privacy/Ignore checks, and optional NPC, scene, tracker and chargen integration.
- Allow one pending invitation from a subject to the same character at a time, and find `+contest` targets only among characters the sender can see.
- Add the opposed invitation migration and typed shared-ledger snapshots while preserving ordinary and bound test records.

## 0.2.0

### Breaking

- Move challenge management and history from `+test` to `+challenge`; register
  `CmdChallenge` alongside `CmdTest` (or use `ContestCmdSet`).
- Create with `/new difficulty=prompt`; edit prompt, difficulty and suggestion
  separately with `/edit`, `/difficulty` and `/suggest`. Mark `/once` separately.
- Use `/void #challenge.attempt # reason` with the history record ID.
- Test comments follow ` # `; tilde comments and the old `+test` switches are
  refused. Unnumbered tests are free checks using the default difficulty;
  answering a challenge requires `#n=`.
- `parse_challenge` now parses `difficulty=prompt`; construct `ChallengeRequest`
  directly for service-level requests with a suggestion.

## 0.1.5 — 2026-10-20

- Add the staff-only `contest-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## [0.1.4] - 2026-10-12

- Add a host-bound API to freeze rating/modifier sources, validate allowed
  approaches, resolve attempts inside the host transaction and validate
  binding/void status. Private audit records use existing migration history;
  the bridge has no combat dependency or post-commit mechanical signals.
- Bound attempts remain compatible with room history and never reveal ratings
  through the ordinary public-rating setting; staff review keeps the audit.
- Bound snapshots and durable attempts refuse guests, preserving disposable
  trial checks without shared participation or persistent audit writes.

## 0.1.3 — 2026-10-12

- Guest practice checks have no persistent audit record, challenge attempt or result signals. Guests cannot create or manage shared challenges.

## [0.1.2] - 2026-10-10

### Added

- A player guide page for evennia-guides, `tests` (`+test` and room
  challenges) and the `defaults-with-override` principle, in `guides/` and the
  package data. It describes the system in general terms, without exact numbers,
  and links only to pages this contrib or its required dependencies ship.
  Without evennia-guides it's ignored.

### Documentation

- Clarified preview pinning, the contrib-native origin and independence from
  chargen and combat; linked the reference integration and adoption notes.

## [0.1.1] - 2026-10-10

- Preserve an optional subject's `get_rp_actor_name()` in test audit records,
  public narration and scene logs, so NPC checks name their responsible player.
  Ordinary characters continue using their key; no NPC dependency is added.

## [0.1.0] - 2026-10-05

- Player-led `+test`, optional domain/element tags and suggestions, room
  challenges, retries, `/once`, setter/staff edits and retained void records.
- Private ratings, staff-only resolution audits, safe room narration and
  optional scenes/session integrations with idle expiry.
- Contrib-native implementation using the shared RP kernel; no chargen dependency.
