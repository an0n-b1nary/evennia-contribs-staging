# Changelog

## [Unreleased]

## [0.5.4] - 2026-12-24

- Add `review.unreviewed_flags()` and `review.unreviewed_count()`. `+economy/flags` says how many flags there are when it shows only the latest 50.

## [0.5.3] - 2026-12-21

- Add `+offer/decline <number>`: the recipient turns down an open, unexpired offer, which gets its own `declined` status, and its sender is told privately if connected, once the decline commits. An offer that expires while the decline waits on another write is refused. It works while frozen. `+offer/cancel` stays a quiet close for either party. New-offer lines name `+offer/decline`. Migration 0005 changes only the status field's choices; run `evennia migrate`.
- Add `+balance/log [<number>]`: your own latest purse movements, newest first (20, or 1 to 50). Labels come from each row's kind and structured fields, never its staff note; stall and shop sales name the listing, not the buyer. Fees have their own lines; item-only movements are left out.
- Partners: `exchange.decline_offer(recipient, offer_id)` is new. Code reading `Offer.status` should treat `cancelled`, `declined` and `expired`, and an `open` row past `expires`, as closed. Crafting 0.12.1 and earlier list a declined modifier service as open and refuse its `/cancel`. Crafting's next release (now under Unreleased) treats `declined` as closed.
- Partners: a ledger row's `kind` now labels it in the player's `+balance/log`, humanized (`workshop` reads "Workshop"). `note` stays staff-only, so choose a kind players may read.

## [0.5.2] - 2026-12-11

- Allow Building 0.7 in the optional shops extra.
- The Inbox `economy` preference is listed and accepted only while `RP_ECONOMY_REVEALED` is on, for staff too. Earlier choices are kept and apply again after the reveal. The `inbox` extra now requires Inbox 0.1.2.

## [0.5.1] - 2026-12-10

- Allow Building 0.6 in the optional shops extra.

## [0.5.0] - 2026-11-19

- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.
- **Breaking:** accept assets as amounts (`40 coins`, `3 grain`), carried names or dbrefs. Remove colon-prefixed forms; conflicting provider names refuse with named matches and a staff warning.
- Keep invalid offer, shop and listing numbers readable.
- Route weekly income and stipends to the optional Inbox (`inbox` extra, source `economy`) as character-only notices, one per income week and one per stipend.
- Capped weeks already told stay quiet. Zero-amount stipends and zero income that isn't caused by the cap are not shown in the Inbox.
- Nothing is shown or counted while the economy is hidden, even for staff. A reveal surfaces only the latest unseen week.
- Preserve payment and summary marker records across upgrades and backend switches; handled payments never replay. With Inbox disabled or absent the standalone first-puppet line is unchanged, except that it now reaches only sessions of roster-owner accounts.

## 0.4.2 — 2026-10-24

- Update the optional shop integration range and staff transfer instructions for
  Building 0.5, including explicit stock disposition before confirmation.

## 0.4.1 — 2026-10-24

- Update the optional shop integration range for Building 0.4.

## [0.4.0] - 2026-10-22

- Breaking: credit and debit notes follow ` # ` after the amount; comma-separated notes are refused. Guard Economy and Shop switches before parsing, retain unique prefixes, and list Shop help forms separately. Allow Resources 0.3 in the optional extra.

## 0.3.3 - 2026-10-19

- Add a staff guide page for evennia-guides, `economy-staff`: the weekly run and stipends, adjusting purses, audits and review flags, shops, closing stalls, and freezing and revealing.

## 0.3.2 - 2026-10-18

- Add a player guide page for evennia-guides, `economy`, hidden while `RP_ECONOMY_REVEALED` is off. It ships as package data.

## 0.3.1 - 2026-10-14

- Let optional asset providers acquire host ownership locks before exchange character locks, so atomic crafting services follow the same lock order as property transfer. Existing providers remain unchanged.

## 0.3.0 — 2026-10-13

- Add property-bound shops, explicit stock disposition on transfer, archive suspension and reconciliation.
- Add an off-by-default local basic-resource seller with premium prices and audited currency sinks.
- Keep shop ownership, storefront purchases and system purchases inside the shared guest boundary.

## 0.2.4 — 2026-10-12

- Refuse asset exchanges involving guests; reward eligibility follows the guest-safe shared playable-character policy.

## 0.2.3 — 2026-10-10

- Fixed: market directory discovery (`+market`, `+browse`) skips stalls in rooms
  the viewer can't `view`, so a stall no longer reveals an undiscovered room's
  name. Staff still see every open stall.

## 0.2.2 — 2026-10-09

- Added: market directory search includes an optional item's
  `get_market_keywords(viewer)` hook, allowing niche discovery without
  importing crafting or requiring it to be installed.

## 0.2.1 — 2026-10-09

- Fixed: `evennia_economy.typeclasses` imports `DefaultObject` from its module,
  not the flat API, which is still unset when a management command such as
  `evennia check` loads host typeclasses through the URLconf. 0.2.0 crashed
  those commands in any game whose object typeclass uses `EconomyObjectMixin`.

## 0.2.0 — 2026-10-09

- Added: market-room stalls, reserved item/resource listings, offline atomic
  purchases, browsing and global discovery. Claim, listing and sale fees share
  their feature transaction; returning stock is free.
- Added: current stall ownership raises the passive money cap, with runtime
  controls for slots, per-character limits, cap raises and quiet-stall weeks.
- Added: quiet-stall and same-account drop/get review flags. Quiet stalls retain
  stock until explicit closure; floor pickup is allowed without penalties.
- Added: a cooperative market-room roster mixin, login-activity hook, generic
  sandbox market stock, real partner seams and live offline-sale acceptance.
- Upgrades retain the original migration and existing round-trip review flags.

## 0.1.1 — 2026-10-09

- Fixed: accept evennia-links 0.8 alongside 0.7 so the contrib installs with
  the shared web character resolver and its consumers.

## 0.1.0 — 2026-10-09

- Added: integer purses, atomic journaled currency writes, independent passive
  income with ownership-raised caps, taper and once-only eligibility/reveal stipends.
- Added: same-room atomic exchanges of money, items and optional provider assets,
  unreserved offers, secret acceptance, expiry and same-account protection.
- Added: fee boundaries, freeze/reveal controls, login summaries, reconciliation,
  account accrual reports and cross-asset round-trip review flags.
- `give` stays available while hidden (carried items only) and for item-only
  gifts while frozen, without a trade fee or an open-offer slot.
- The reveal stipend is paid once, to characters eligible when a game that ran
  hidden is revealed; never-hidden games and later characters don't receive it.
- The scheduler no longer sweeps stipends every minute, retries only failed
  characters with backoff, and pays periods missed while frozen on unfreeze.
- Deleting a character journals its balance as burned; post-commit item hooks
  run independently; the income-cap notice is given once, not weekly.
- Eligibility and same-account membership come from `evennia_links.characters`
  (links 0.7).
