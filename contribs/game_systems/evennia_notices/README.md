# evennia-notices

A separately installable personal inbox for Evennia 6.0. Requires Links 0.8.17;
Social and all source contribs are optional. Add `evennia_notices` to
`INSTALLED_APPS`, register `CmdNotices` and `CmdFollowing` in the account cmdset, and include
`evennia_notices.urls` under the `evennia_notices` namespace.

Sources register through `LINKS_NOTICE_SOURCES` and own current visibility,
rendering and action resolution. Calendar supplies the first production source adapter; register it as described
in Calendar's README.
See the packaged [guide](guides/notices.md) for player commands and preferences.

The `+following` command and **My Notices → Following** page show account-wide
Board subscriptions and subscriptions for only the selected playable character.
Use `+following/stop <reference>` or the page's Stop button to remove one saved
subscription. Plot-owner rows end when ownership ends. Board and Plot providers
register this page integration only when this package is installed.

## Host and source integration

Install `evennia-notices` and `evennia-links>=0.8.19`, register the app, command
and URLs, then call `ensure_notice_maintenance()` on server startup. Run
`evennia maintain_notices` to invoke the same idempotent maintenance manually.
`NOTICES_ENABLED`, `NOTICES_RETENTION_DAYS` and `NOTICES_ROUTINE_LIMIT` configure
the service. Call `validate_configuration()` after schema readiness; a cap
cannot be lower than retained distinct source groups.

Register `{source_slug: dotted_source_object}` in `LINKS_NOTICE_SOURCES`. A source
supplies `label`, batched `evaluate(events, context)` returning one `Evaluation`
per event ID, and `render(eligible_events, context)` returning plain text and
command/route instructions. Batches are scoped by source **and recipient**;
account and character transitions may legitimately share an event ID. Sources
own current permissions, action status, deadlines and safe viewer-relative names.
Only `lottery_selection` and `waitlist_offer` are outstanding action kinds.
Sources may supply `prepare(context)` to recover their pending work before a
login/puppet summary; the authorized actual context is passed once per source,
and failures are isolated. Do not scan or import another character's work.
Sources may also supply `available(context)` to withdraw their preference while
their system is hidden. It receives the authorized `NoticeContext` (character
may be None) and is called live on every `+notices/settings`, `+notices/set` and
web preferences request, so keep it cheap and never base a reveal gate on the
viewer's staff status. Only `True` offers the source; any other return hides it,
and a hook that raises hides it with a warning. A hidden source is absent from
the settings list and the web form, and setting it is refused exactly like an
unknown source. Stored choices are kept and apply again once it is available.
Routing, summaries and `prepare` are unaffected. Sources without the hook are
always offered.

Call `evennia_links.notices.notify(recipient, source=slug, event=event,
context=context, fallback=fallback)`. Use stable transition event IDs; replacement
keys identify slots separately. Payloads are bounded JSON primitives, never
trusted HTML or authorization. Optional route reversal safely falls back to
command instructions. Unknown/malformed data is an error; backend uncertainty
returns retry without invoking fallback. Inbox absence/clean disable invokes
only the supplied pending-store fallback, or the default safe connected renderer.
Offline default delivery returns `fallback_pending`, never a false acknowledgement.

Backlog `transfer` imports never emit immediate hints; login summaries stay
short even when many old must-act decisions are imported. New source events
use `notify` and retain their configured immediate behavior.

For a pending-store adapter, lock its source row and call `transfer` with
a stable transfer ID **inside the same database transaction**. Mark the source's
durable route receipt inbox-owned only after retained/duplicate/suppressed, and
roll back on retry. Preserve source history and reminder receipts. Old delivery
queries must exclude inbox-owned and previously fallback-delivered events.
Source receipts must survive inbox disable or physical removal: the removed
inbox cannot prove an old event was already consumed. Re-enabling must not replay
it. Socket hints are at most one attempt; the durable inbox survives hint failure.

Calendar, Lore, Moderation, Boards, and Social pages can route through this
Inbox with source-owned transfer receipts. Boards alerts belong to the
subscribing account. The `social-pages` source alerts the exact character that
received an offline page. Payout queues retain their own delivery.
The reference game's `+sandbox/notices` is an explicit self opt-in to labelled
synthetic examples; confirm/decline commands simulate an offer for that player.

## Routine activity windows

A source can opt routine events into fixed five-minute windows through `routine_group_key(event)`. Preserve distinct event identities and omit a replacement key. Each event keeps its own visibility and acknowledgement, and only the first retained event can trigger a connected hint. Apply migration 0002 when upgrading.

## Topic follows

Add `"topics": "evennia_notices.topics.TopicsSource"` to
`LINKS_NOTICE_SOURCES` and add `evennia_notices.commands.CmdFollow` to the
character cmdset. Run migrations before enabling the source. Player subscriptions
are attached to the character and private. `+follow <name>` uses the shared
case-insensitive tag catalog. Use `+follow region/<name>` for directly linked
Lore and `+follow tag/<name>` to address tags that begin with a namespace.
`+follow/list` and `+follow/stop <name>` also handle saved follows when their
provider is unavailable.

The catalog uses major Lore and Plots tags and canonical Calendar tags. A match
can apply to the tagged item or a directly linked Scene or Board post on a
tagged Plot or event. The account preference defaults to summary. Immediate
delivery uses the existing fixed five-minute window. Where both Topics and
Plots qualify, a viewer receives only the winning route. Immediate wins over
summary, and Plots wins ties. Story-thread follows are managed by Plots.

For a directly linked Board post, a Board subscription and a Topic follow on the
same account produce one alert for that post. Immediate delivery wins over
summary, and the Board source wins a tie. The account still receives a Topic
alert when it has no Board subscription. Reading the post resolves that post's
alert activity for the reading account, whether read in game, on the website,
by board catch-up, or as an ignored-post placeholder. A multi-post Board alert
remains until every covered post is read or hidden. Clearing the Inbox entry
does not change the reader's Board marks, receipts or unread count.

Before subscribing, players can see that a topic exists through the command
acceptance or a matching profile theme. The subscription creates no historical
activity. Absence of a provider hides its current notices and does not erase
saved subscription keys. To disable new Topic writes, set
`NOTICES_TOPICS_ENABLED = False`. Existing native Plots delivery stays under
its own source configuration. Use ordinary model methods and the participating
relationship managers for writes that should emit Topics activity. Bulk and raw
SQL writes do not emit it.

Managed Plot/Topics history requires compatible Inbox and Plots readers. If
rolling both binaries back simultaneously, restore the matching pre-upgrade
backup or use compatible maintained reader code to preserve managed history.

A future tag rename or merge operation needs to coordinate normalized keys
across participating providers and deduplicate colliding character
enrollments and evidence in one transaction. Preserve the original item and
occurrence claims so the rename or merge cannot replay historical activity.
