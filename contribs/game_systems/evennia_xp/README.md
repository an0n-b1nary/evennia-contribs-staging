# evennia-xp

Registry-driven weekly XP batch engine for [Evennia](https://www.evennia.com) games.

Ships the **engine** — ledger models, award service, batch runner, `+xp`
command — not the game-specific sources. You write the collectors that read
your game's data and yield `Award` objects; `evennia-xp` handles idempotency,
aggregation, scheduling, and the web/API surface.

---

## Features

- **`XPLog` / `CharacterXP`** — integer-keyed ledger + aggregate models (no
  `ObjectDB` FK).
- **`record_xp()`** — idempotent single write path with F()-expression
  `CharacterXP` aggregation and `xp_awarded` signal.
- **Registry-driven batch** — `XP_COLLECTORS`, `XP_ANTIGAMING_SWEEPS`,
  `XP_POST_BATCH_HOOKS` settings; `XP_MULTIPLIER_RESOLVER` for arc/DOWNTIME
  scaling.
- **`XPBatchScript`** — Evennia Script that runs the batch every Monday at
  00:00 UTC; idempotent across server restarts.
- **`CmdXp`** — `+xp`, `+xp/log`, `+xp/sources`, and for staff
  `+xp <character>`, `+xp/log <character>=<number>` and
  `+xp/grant <character>=<amount> # <reason>`, with
  `XP_STAFF_LOCK` and optional `evennia-accessibility` screen-reader support.
- **Weekly XP summary** — a routine alert in the optional Inbox, or a one-time
  summary at first puppet through `XPSummaryCharacterMixin`.
- **Projected XP** — `+xp` and (with evennia-rptracker) `+activity` show what
  the collectors would pay a character so far, before the batch runs.
- **Web + API** (`[web]` extra) — `XPSummaryView` (own balance + history),
  `XPCharacterView` (the same for one character, staff only)
  and `XPLogViewSet` (DRF read-only self-only).
- **`run_xp_batch`** management command for backfills and debugging.

---

## Quick start

### 1. Install

```bash
pip install evennia-xp              # core only
pip install "evennia-xp[web]"       # + web/API surface
```

Install `evennia-links>=0.8.22` first, then `evennia-xp`. The XP web pages take
their page links from `evennia_links`, so add it to `INSTALLED_APPS` to use them.
The rest of XP doesn't need it there.

### 2. Add to `INSTALLED_APPS`

```python
INSTALLED_APPS += [
    "evennia_xp",
    # If using [web]:
    # "evennia_accessibility",
    # "evennia_links",
]
```

### 3. Migrate

```bash
evennia migrate evennia_xp
```

### 4. Register the Script

In your game's `at_server_start()`:

```python
from evennia_xp.scripts import ensure_xp_batch_script_running
ensure_xp_batch_script_running()
```

### 5. Add the command

```python
# In your CharacterCmdSet
from evennia_xp.commands import CmdXp
self.add(CmdXp)
```

### 6. Write a collector and register it

```python
# myapp/xp_collectors.py
from decimal import Decimal
from evennia_xp.batch import Award
from evennia_xp.models import XPLog

def collect_my_sessions(window_end):
    from datetime import timedelta
    from myapp.models import MySession

    window_start = window_end - timedelta(days=7)
    sessions = MySession.objects.filter(
        ended_at__gt=window_start,
        ended_at__lte=window_end,
        xp_awarded=False,
    )
    for session in sessions:
        yield Award(
            character_id=session.character_id,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=session.pk,
            multiplier=Decimal("1.0"),
            reason="RP session",
        )
```

```python
# settings.py
XP_COLLECTORS = [
    ("rp_session", "myapp.xp_collectors.collect_my_sessions"),
]
```

That's it — the batch will call your collector every Monday and write XPLog
rows via `record_xp()`.

---

## Settings reference

| Setting | Default | Description |
|---|---|---|
| `XP_COLLECTORS` | `[]` | List of `(key, "dotted.path")` pairs. Each function signature: `fn(window_end) → Iterable[Award]`. |
| `XP_ANTIGAMING_SWEEPS` | `[]` | List of dotted paths. Each: `sweep(window_end)`. Called before collectors. |
| `XP_POST_BATCH_HOOKS` | `[]` | List of dotted paths. Each: `hook(window_end, awards, week_label)`. Called after writes. |
| `XP_MULTIPLIER_RESOLVER` | `None` | Dotted path to `fn(source, *, thread, room, character) → Decimal`. Returns 1.0 when unset. |
| `XP_STAFF_LOCK` | `"cmd:perm(Builder)"` | Evennia lock expression for `+xp/grant` and for viewing another character with `+xp` and `+xp/log`; HTTP staff checks use `EVENNIA_WEB_STAFF_LOCK`. |

---

## The `Award` namedtuple

```python
from evennia_xp.batch import Award

Award(
    character_id=int,       # ObjectDB pk of the recipient
    amount=Decimal,         # XP to award (base × multiplier, already applied)
    source_type=str,        # XPLog.SourceType value, e.g. "rp_session"
    source_ref_id=int,      # PK of the upstream row (for idempotency)
    multiplier=Decimal,     # Multiplier applied (for audit in XPLog)
    reason=str,             # Human-readable note stored in XPLog.reason
)
```

Idempotency: `record_xp()` uses `(source_type, source_ref_id)` as a unique
key for all non-MANUAL_GRANT awards. Re-running the batch for the same week
is a safe no-op.

---

## The multiplier resolver seam

If your game has arc-based XP scaling, register a resolver:

```python
# settings.py
XP_MULTIPLIER_RESOLVER = "myapp.xp_gating.resolve_xp_multiplier"
```

```python
# myapp/xp_gating.py
from decimal import Decimal

def resolve_xp_multiplier(source, *, thread=None, room=None, character=None):
    arc = get_current_arc()   # your game's arc lookup
    if arc and arc.is_downtime:
        return Decimal("0.5")
    return Decimal("1.0")
```

The resolver is called by `evennia_xp.gating.resolve_xp_multiplier()`, which
degrades to 1.0 if the setting is unset or the resolver raises.

---

## XP spending

Use the spend service rather than updating balances directly:

```python
from evennia_xp.spending import InsufficientXP, spend_xp, refund_xp

spend_xp(character.pk, 3, ref_key="ability.purchase.123", category="ability", reason="Expertise")
refund_xp(character.pk, ref_key="ability.purchase.123", by=staff_character)
```

`spend_xp` writes an `XPSpend` row and conditionally debits the balance in one
transaction, including on SQLite. Missing or insufficient balances raise
`InsufficientXP`. Amounts must be positive with at most two decimal places.
References are globally unique: matching retries return the original row;
conflicting character, amount or category raises `ValueError`. A refunded
reference cannot be spent again. `refund_xp` returns the refunded amount, or
zero for a missing or already refunded reference. Neither service changes
`total_earned` or writes earn-only `XPLog` rows.

`xp_spent` and `xp_refunded` fire after the outer transaction commits, with
`character_id` and `spend` (`XPSpend`). Wrap a purchase and its other database
writes in `transaction.atomic()` to roll everything back together.

`+spend` and `+upgrade` remain consumer commands; `evennia-rp-chargen[xp]`
provides them and the `EvenniaXPLedger` adapter.

---

## Weekly XP summary

A paid week has a breakdown of the character's awards grouped by source.

```
XP awarded for week 2026-W18: 3.50 XP total
  • Cutscene (+1.00)
  • RP Session (+2.50)
Use +xp to view your balance and history.
```

Add the mixin to your Character typeclass:

```python
from evennia_xp.typeclasses import XPSummaryCharacterMixin

class Character(XPSummaryCharacterMixin, ObjectParent, DefaultCharacter):
    ...
```

It calls `super().at_post_puppet()` first, so it composes with other mixins in
any order. If you'd rather keep your own hook, call
`evennia_xp.summary.notify_xp_summary(self)` from `at_post_puppet` instead.

Install and enable Inbox and Links to offer XP alerts in `+notices` and on the
website. Add this entry to `LINKS_NOTICE_SOURCES` alongside your other sources.

```python
LINKS_NOTICE_SOURCES["xp"] = "evennia_xp.integrations.notices.XPNoticeSource"
```

XP defaults to routine summary delivery. Players can choose immediate delivery
or turn XP alerts off in Inbox preferences. Reading or clearing an alert leaves
its underlying awards and balance available via `+xp`. Additional credit for
the same week updates the breakdown without creating another alert.

With Inbox absent, disabled, or deliberately unconfigured for XP, the hook
shows the latest eligible payout to that character on its next eligible
puppet. A quiet week has no summary. With `evennia-accessibility` installed
and `screenreader_mode` on, the standalone message uses plain text. XP needs
Evennia and evennia-links; Inbox is optional. The `[web]` extra enables the
separate XP balance and history page and API.

---

## Projected XP

Before the batch runs, a player can see what they have earned since the last one.
`+xp` adds a block whenever `XP_COLLECTORS` is non-empty:

```
  Projected (not yet awarded):
    RP Session           1.50
    Lore Authored        0.00
    Total                1.50 XP
```

To show the same in evennia-rptracker's `+activity`, set its hook:

```python
# settings.py
RPTRACKER_XP_PROJECTION = "evennia_xp.projection.activity_lines"
```

Both come from `evennia_xp.projection.project_for_character(character_id,
window_end=None)`. It runs every registered collector with `window_end` = now,
keeps one character's awards, and drops any that an `XPLog` row already records
(the batch's own `(source_type, source_ref_id)` key). It returns
`XPProjection(by_source, total)`. It writes no XP and runs no anti-gaming sweeps,
so a session a sweep would later flag can still appear. Collectors that
`get_or_create` eligibility rows (the shipped lore and plots ones do) create them
here too. Those rows are idempotent, so the batch still pays once.

Each call runs every collector over the whole roster, then filters to one
character. That's fine for one player's command, but don't loop it over all
characters. Collector keys that aren't `XPLog` source types are labelled by
title-casing the key (`tavern_tales` → "Tavern Tales").

---

## Web / API (requires `[web]` extra)

Add the URL patterns to your game's URL config (no namespace: the pages link to
`xp-summary` and `xp-character` by bare name):

```python
# urls.py
from django.urls import include, path
urlpatterns += [
    path("xp/", include("evennia_xp.urls")),          # website
    path("api/v1/", include("evennia_xp.api.urls")),  # DRF
]
```

- `GET /xp/` — `XPSummaryView` — balance card + by-source breakdown + paginated history of awards and spends. Requires login; the account's playable roster supplies the read-only character identity, with an explanatory empty state when none is linked. Staff also get a search by character name.
- `GET /xp/character/<id>/` — `XPCharacterView` — the same page for one character, by object id. Staff only (`evennia_links.is_staff_user`, set by `EVENNIA_WEB_STAFF_LOCK`). It still opens for a deleted character with XP history; any other unknown id is a 404.
- `GET /api/v1/xp-log/` — `XPLogViewSet` — returns only the requesting character's rows.

---

## Management command

```bash
evennia run_xp_batch                        # last completed week
evennia run_xp_batch --week=2026-W18        # specific week
evennia run_xp_batch --dry-run              # compute, don't write
evennia run_xp_batch --source=rp_session    # one collector only
```

---

## Signals

```python
from evennia_xp.signals import xp_awarded, xp_batch_completed

# xp_awarded — fired per XPLog row written
# kwargs: character_id (int), xplog (XPLog), source_type (str)

# xp_batch_completed — fired after run_weekly_batch completes
# kwargs: summary (BatchSummary), week (str)
```

## Theming

Every colour in this contrib's stylesheet is a shared `--evennia-color-*`
token with its usual colour as the fallback, so the pages look the same
until your game sets one. Set them on `:root` in your own stylesheet to
retheme these pages along with the other contribs'. The token list and an
example are in [evennia-accessibility's README](../../utils/evennia_accessibility/README.md#theme-tokens).

## Guide pages

The staff-only [`xp-staff`](guides/xp-staff.md) page covers staff tasks, command permissions, safe changes, privacy and review queues. It stays readable by guide staff before player systems are revealed.

The `guides/` directory holds player and staff guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `xp`. They explain the
system to players in general terms, without exact numbers, and link only to
pages this contrib or its required dependencies ship. With evennia-guides
installed they appear on its web guide; without it they're ignored. To restate
one for your game, add a page with the same key to `GUIDES_DIRS`.
