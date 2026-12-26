# Changelog

## 0.1.8 — 2026-12-25

- Keep a topic alert that is waiting to be sent about a post on an archived
  board, and send it once the board is restored. Archiving needs evennia-boards
  0.8.0.

## 0.1.7 — 2026-12-18

- Add per-account canonical Board post claims, retained read/grant history and
  late-link Boards-versus-Topics arbitration for linked posts.
- Resolve Board-topic alerts from the shared Board read state, and preserve
  account-specific Topic group hint occupancy across a fixed activity window.
- Conservatively backfill only Board receipts and Topic paths with exact
  retained source evidence; do not create retrospective alerts.

## 0.1.6 — 2026-12-13

- Summarize login and puppet activity with unread counts by source and a separate outstanding-decision count.

## 0.1.5 — 2026-12-13

- Add the Following overview, exact source-owned stop actions, and reference-game web and command surfaces.


## 0.1.4 — 2026-12-11

- Add private character topic follows, durable topic delivery, and Plot overlap arbitration.
- Preserve managed Topics/Plots history when rolling back both packages by
  restoring the matching pre-upgrade database backup or using compatible
  maintained reader code. See the Notices Topic follows rollout notes.


## 0.1.3 — 2026-11-26

- Support opt-in five-minute routine activity windows with independently evaluated events and one live hint per window.

## 0.1.2 — 2026-11-26

- `+notices/settings` and the web preferences page omit sources whose optional
  `available(context)` hook does not admit the viewer; `+notices/set` and web
  POSTs refuse them with the same reply as an unknown source. Stored choices are
  kept and apply again once the source is available. Requires Links 0.8.17.
- `PreferenceForm` now requires a keyword-only `context`.
- `set_preference` raises `UnknownPreference`, a `ValueError` subclass with the
  unchanged message, when it refuses an unknown or unavailable source or an
  unknown mode.

## 0.1.1 — 2026-11-09

- Call optional authorized source preparation hooks before login/puppet summaries,
  isolating each source failure. Existing sources without a hook stay supported.
- Backlog transfers remain quiet, including must-act notices; newly created
  immediate notices retain their one hint attempt.
- Calendar can import its pending notices before the first summary, independently
  of signal receiver registration order.

## 0.1.0 — 2026-11-08

- Add an optional durable inbox with source-owned privacy and action evaluation,
  content-free replay receipts, preferences, aggregation, history and web/command surfaces.
