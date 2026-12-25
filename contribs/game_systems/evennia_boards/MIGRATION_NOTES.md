# Migration Notes — evennia-boards

This document records intentional divergences between `evennia_boards` and the
source game installation it was extracted from. Games porting from the source
should read this alongside CHANGELOG.md.

## Board Inbox arbitration (0.6.6)

`0006_subscriptionposthandling` adds exact post-identity markers to each
subscription generation. The markers record that a linked Topics alert won, a
Boards alert was already retained, or the post was read/hidden. They do not
change board read marks or subscription notification timestamps. Marker cleanup
waits until the old timestamp reader and every frozen standalone range have
moved past the post. Deleting and recreating a subscription starts a new
generation with no inherited markers.

## Read state (0.6.4) — in-game reading and one account read state (2026-12-17)

`0004_read_state` renames `PostReadSuppression` to `PostReadReceipt` (the table
is renamed, not recreated, so every row is kept) and adds a `reason` column.
Every existing row is backfilled as `ignored`, which is what all 0.6.3 rows
meant. Its related names become `read_receipts` and `board_post_read_receipts`.
The same migration creates `BoardReadMark(account, board, post_number)`.

`0005_copy_web_read_marks` copies each account's `boards_web_read` Attribute
(`{str(board_id): post_number}`) into `BoardReadMark` rows. Malformed entries,
non-positive or boolean numbers and unknown boards are skipped. Replaying it
only ever raises a mark. The Attribute is kept as rollback data; nothing reads
it after this release.

Existing posts are not marked read for their authors; only posts created after
the upgrade get the author's `opened` receipt.

Reversing `0005` deletes every `opened` receipt, including own-post receipts,
so the table again holds only ignore rows before `0004`'s reverse drops the
`reason` column. Reversing `0004` drops `BoardReadMark` (marks raised after the
upgrade are lost; the retained Attribute holds the pre-upgrade marks) and
renames the table back.

The standalone login message and `board_unread_notified.unread_count` now count
only posts that are new since the checkpoint and still unread. Reading leaves
login checkpoints and standalone claims alone. With Notices installed, the
shared read transition resolves only covered Inbox activity for that account.
The golden schema snapshot was regenerated from the synthetic builder after
this migration.

## 0.6.0 — optional ignore presentation and unread receipts (2026-11-06)

Additive migration `0002_postreadsuppression` creates the sparse
`PostReadSuppression(account, post)` table. Its unique account/post rows preserve
unread exclusions when a reader changes Social ignore policy; they never filter
presentation. Existing board posts, web high-water Attributes, and subscription
notification timestamps are unchanged. Existing ignore state cannot be
reconstructed until a post is first evaluated under the new code or a policy
changes, so installs should deploy this migration before relying on historical
unread suppression.

`+ignore/boards show` is the default and shows placeholders, never ignored
content; `hide` omits filtered posts. Both apply equally to IC and OOC boards.
Login alert checkpoints (`Subscription.last_notified_at`) remain separate from
actual web read markers (`boards_web_read`); ignore changes do not advance
either marker. The golden schema snapshot was regenerated from the synthetic
builder after this migration.

## PostCalendarLink lives in the contrib (not world/links/)

The source game stores `PostCalendarLink` in a dedicated cross-domain bridge
app (`world/links/`) to keep board and calendar apps fully isolated at the model
layer. `evennia_boards` bundles `PostCalendarLink` directly in this package so
the contrib ships as a self-contained unit.

**Impact:** If you run both `evennia_boards` and a game-side bridge version of
`PostCalendarLink`, you will have two tables storing the same data. Pick one:
- Use the contrib model and drop your game-side one (migrate data if needed).
- Keep your game-side model and do not register `PostCalendarLink` cleanup from
  `BoardsConfig.ready()` (set `BOARDS_CALENDAR_APP_LABEL` to an app label that
  is not in `INSTALLED_APPS`).

## `Subscription.account` related_name

Source: `board_subscriptions`
Contrib: `evennia_board_subscriptions`

Renamed to avoid reverse-accessor clashes when both the source app and
`evennia_boards` are installed in the same project during testing.

## `PostVersion` base class

Source: `world/utils/versioning.AbstractVersion` (in-repo copy)
Contrib: `evennia_links.AbstractVersion` (hard dependency)

Both classes are API-identical. The contrib moves the dependency to
`evennia-links` so it can ship independently.

## `Post.AbstractArchived` base class

Same situation as `PostVersion` — source uses in-repo copy, contrib delegates
to `evennia_links.AbstractArchived`.

## Login notification wiring

Source: wired in `world/boards/apps.py::BoardsConfig.ready()`, which imports
`world.boards.listeners`.

Contrib: wired in `evennia_boards.apps.BoardsConfig.ready()`. The signal handler
deduplicates via `dispatch_uid="evennia_boards.notify_board_subscriptions"`. If
you run the source game **and** evennia_boards simultaneously (for testing),
both listeners fire — each sends its own notification message. Remove the
source listener before deploying the contrib in production.

## XP collector / sweep registry keys

Source uses `"world.boards.xp_integration.*"` dotted paths in `XP_COLLECTORS`
and `XP_ANTIGAMING_SWEEPS`. Swap these for the contrib paths:

```python
# settings.py
XP_COLLECTORS += [("cutscene", "evennia_boards.integrations.xp.collect_cutscene_posts")]
XP_ANTIGAMING_SWEEPS += ["evennia_boards.integrations.xp.sweep_cutscene_spam"]
```

## `_find_burst` is now internal

In the source game `_find_burst` was accessible from `world.xp.antigaming`.
It is now a private helper inside `evennia_boards.integrations.xp`. There is
no public API for it; do not import it from outside the module.


## Subscription alert state (0.6.1)

Apply migration `0003_activity_notice_state` on standalone and Inbox hosts.
Existing subscription timestamps, web read markers and post suppression rows
are preserved. Discovery starts with the legacy timestamp, then tracks Post
insertion IDs to keep activity accounted for through backend changes and hard
deletes. A new subscription snapshots its Inbox start using the same board lock
as `Post.create_post`. For serial imports, use newly allocated primary keys.
Use the public creator for concurrent writes and immediate discovery.

Pre-upgrade authorless posts may be genuine system posts or posts whose author
was deleted. Their provenance remains ambiguous for Inbox. The public creator
records system provenance on new authorless posts. A standalone delivery claim
stores only its subscription generations, ranges and attempt state. A claim
with no started writes can retry, including through quiet Inbox transfer. An
uncertain socket outcome is fenced to avoid replay.

## Archived boards (0.8.0)

Migration `0008_board_archive` only adds the archive columns to `Board`, with
every existing board in use. Restore archived boards before reversing it:
without the columns they all come back into every list, some sharing a number.
Reverse it before going back to an older release, which can't add boards while
the columns are there.
