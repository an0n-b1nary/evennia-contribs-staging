# evennia-plots

> ⚠️ **Preview status.** This contrib is in the [evennia-contribs-staging](https://github.com/an0n-b1nary/evennia-contribs-staging) pre-upstream channel. APIs may change before submission to `evennia/evennia`.

Narrative plot management for [Evennia](https://www.evennia.com/) games. Players
open and conclude plots (`+plot`), linking them to scenes, calendar events, and
board posts, and run them together through **threads**: the open questions,
problems and leads inside a plot. Owners can mark threads whose answer they
already hold, and seal that answer until it is revealed. Each plot has a short
**Story so far** that its players can keep up together. Concluded plots award a
0–5 XP bonus based on engagement; threads never affect XP. Staff curate story
arcs (`+arc`) with per-source XP multipliers, log hook decisions (`+hook`), and
control a single globally-current arc that gates XP rates across the game.

> **Names.** Players say *plot* and *thread*. In code a plot is still
> `PlotThread` and a thread is `StoryThread`; the code names are planned to
> change in a declared breaking 1.0.

---

## What's included

When `evennia-notices` is installed, Plots contributes explicit plot and story
thread subscriptions, plus automatic owner roles, to its optional Following
overview. This integration is optional and does not change native `+plot/mine`
or `+plot/unfollow` behavior.

| Component | Purpose |
|---|---|
| `PlotThread` (a plot), `PlotArc`, `PlotTag` | Core domain models |
| `PlotOwner` | Who runs a plot (never affects XP) |
| `StoryThread`, `StoryThreadInterest`, `StoryThreadAnswerVersion` | Threads, leads and interest, sealed-answer history |
| `ArcCurrencyPeriod` | When each arc was the current arc |
| `quiet.py` | Which plots are quiet, and since when |
| `StoryThreadMute` | Private per-character mute for inherited activity on one exact thread |
| `threads.py` | Every thread and owner rule, shared by `+plot` and the web |
| `story.py`, `PlotStoryVersion` | Story so far: its rules and its history |
| `PlotParticipant`, `PlotUpdate`, `PlotUpdateVersion` | Journaling + version history |
| `ThreadLink` | Sequel/related links between plots |
| `ScenePlotLink`, `PlotCalendarLink`, `PlotBoardLink` | Bridge models (integer soft-refs) |
| `PlotBonusCredit` | Idempotent XP-award eligibility rows |
| `+thread` | Questions, leads, requests and sealed answers inside plots |
| `+plot` | Plot lifecycle, owners, threads, Story so far, linking, journaling |
| `+arc` (staff) | Arc management + per-source XP multiplier overrides |
| `+hook` (staff) | Anti-favoritism audit log |
| `gating.py` | `resolve_xp_multiplier()` — arc-aware XP rate resolver |
| `collectors.py` (`[xp]`) | Plot-bonus + arc-bonus XP collectors |
| `antigaming.py` (`[xp]`) | Flag <24h-old plot conclusions before XP award |
| Website surface (`[web]`) | ~27 views, accessible forms, 22 templates |
| DRF API (`[web]`) | `PlotThreadViewSet` with privacy gating, owners and threads |

---

## Dependencies

| Dep | Kind | Reason |
|---|---|---|
| `evennia>=6.0` | required | framework |
| `evennia-links>=0.8.22` | required | `AbstractVersion`, `AbstractAuthoredLink`, `connect_soft_ref_cleanup`, `connect_on_ready`, shared web staff policy, page links |
| `evennia-accessibility>=0.1` | `[web]` | accessible forms/templates |
| `djangorestframework>=3.14` | `[web]` | REST API |
| `django-filter>=23` | `[web]` | `PlotThreadFilter` |
| `evennia-xp>=0.1` | `[xp]` | XP batch collectors + anti-gaming sweep |

---

## Installation

**Core** (models + commands + XP gating, no web or XP batch deps):

```
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/game_systems/evennia_plots&egg=evennia_plots"
```

**With web + API surface:**

```
pip install -e "...evennia_plots[web]"
```

**With XP batch integration:**

```
pip install -e "...evennia_plots[xp]"
```

Add to `INSTALLED_APPS` in `server/conf/settings.py`:

```python
INSTALLED_APPS += ["evennia_links", "evennia_plots"]
# For the [web] extra, also add:
INSTALLED_APPS += ["evennia_accessibility"]
```

**Run migrations:**

```
evennia migrate evennia_plots
```

---

## Add commands to your CharacterCmdSet

```python
from evennia_plots.commands import CmdPlot, CmdThread, CmdArc, CmdHook

class CharacterCmdSet(CmdSet):
    def at_cmdset_creation(self):
        self.add(CmdPlot)
        self.add(CmdThread)

class StaffCmdSet(CmdSet):
    def at_cmdset_creation(self):
        self.add(CmdArc)
        self.add(CmdHook)
```

---

## XP integration

Register the seams in your settings when `evennia-xp` (`[xp]`) is installed:

```python
# Multiplier: arc-aware — called for every XP award in the batch.
XP_MULTIPLIER_RESOLVER = "evennia_plots.integrations.gating.resolve_xp_multiplier"

# Collectors: called each week to emit plot-bonus and arc-bonus awards.
XP_COLLECTORS = [
    ("thread_bonus", "evennia_plots.integrations.xp.collect_thread_bonuses"),
    ("arc_bonus",    "evennia_plots.integrations.xp.collect_arc_bonuses"),
]

# Anti-gaming: called before the batch to zero out suspicious plots.
XP_ANTIGAMING_SWEEPS = [
    "evennia_plots.integrations.antigaming.sweep",
]
```

These settings are no-ops unless `evennia-xp` is installed.

---

## Settings reference

| Setting | Default | Purpose |
|---|---|---|
| `PLOTS_STAFF_LOCK` | `"cmd:perm(Builder)"` | Lock expression that grants staff access to `+arc`, `+hook`, and staff-only `+plot` switches. The `cmd:` prefix is stripped before evaluation. |
| `PLOTS_SCENES_APP_LABEL` | `"evennia_scenes"` | Django app label for the scenes app; used by `apps.py` to register soft-ref cleanup for `ScenePlotLink.scene_id`. |
| `PLOTS_CALENDAR_APP_LABEL` | `"evennia_calendar"` | Same, for `PlotCalendarLink.event_id`. |
| `PLOTS_BOARDS_APP_LABEL` | `"evennia_boards"` | Same, for `PlotBoardLink.post_id`. |
| `PLOTS_MAPS_APP_LABEL` | `"evennia_maps"` | When that app is installed (evennia-maps 0.9+), adds a "Plots here" section to the live map's room panel. See below. |
| `PLOTS_QUIET_AFTER_DAYS` | `60` | Days without activity before an active plot goes quiet: a whole number from 1 to 36500, or `None` to turn quiet plots off. Any other value also turns them off and raises system check `evennia_plots.W001`. See [Quiet plots](#quiet-plots). |
| `PLOTS_JOIN_CURRENT_ARC` | `False` | A plot activated with no arc joins the current arc, if that is an active story arc. See [Arcs and their plots](#arcs-and-their-plots). |
| `PLOTS_ARC_END_CONCLUDES_PLOTS` | `False` | Concluding an arc concludes its active plots and archives its proposed ones. `+arc/conclude` asks first. |
| `SITE_URL` | `""` | When set, `+plot` output includes a clickable web URL link to the plot's detail page. |

When Boards is installed, linked-post titles on the plot detail page use the
same optional ignore projection as board pages. Hidden links are omitted;
placeholders contain no post title or author. Plots keeps Boards and Social
optional, and its detail page is private/no-store for each reader.

---

## Personal notices

Install the optional Inbox and add this entry to the host's source registry.

```python
LINKS_NOTICE_SOURCES["plots"] = "evennia_plots.integrations.notices.PlotNoticeSource"
```

Current owners receive new thread requests. The requesting character receives
the explicit acceptance or decline, and a new owner receives the ownership
grant. These routine notices belong to the exact playable character. Players
can choose immediate, login summary (the default), or off for Plots in Inbox
preferences. Clearing a notice leaves the underlying plot and thread alone.
Plot permissions and ignore settings apply to notice text and counts. Private
plot notices use generic wording and an in-game command.

Without Inbox, with `NOTICES_ENABLED = False`, or with no `plots` binding,
eligible connected characters receive the in-game notice. New offline activity
in that mode stays silent. Inbox reactivation transfers only pending eligible
work, without immediate hints. A configured binding that fails to load leaves
work pending. Guests and non-roster puppets receive eligible connected alerts
without history. Run migrations for the source receipt table when upgrading.
Existing plots, requests and decisions keep their history without generating
new notices.

## Privacy model

`PlotThread.privacy` controls who can view and link:

| Privacy | Viewable by | Linkable by |
|---|---|---|
| `PUBLIC` | Anyone | Anyone (plot must be ACTIVE) |
| `INVITE_ONLY` | Anyone | Owners, invited characters or staff |
| `PRIVATE` | Owners + staff | Owners + staff |

The web `PlotDetailView` excludes PRIVATE plots from its queryset entirely
(404 for unauthenticated or non-staff visitors), and so do the owner, thread and
story pages. The API `PlotThreadViewSet` hides PRIVATE plots and non-ACTIVE plots
from non-staff users.

The "No activity since" date on a quiet plot can come from an OOC note, a pending
thread request or a link its viewer can't see. Only the day is shown, never the
time or the source.

---

## Owners

`PlotOwner` rows say who runs a plot. The creator is the first owner, and
`+plot/owner <#N>=<character>` (or the web's *Manage Owners* page) adds more.
Owners edit the plot, manage invitations, conclude it, and manage its threads.
A plot keeps at least one owner unless staff remove the last. Ownership is
separate from `PlotParticipant`, which decides who receives the conclusion
bonus, so adding an owner never hands out XP. `plot.is_owner(character)` and
`plot.can_manage(character)` (owner or staff) are the checks partner contribs
should use; `creator` remains as history.

When staff take an owner's action on a plot they don't own (adding or removing
owners, resolving a held thread, revealing an answer, and so on) it is recorded
in the plot's `staff_log`, which owners and staff can read and which is never
trimmed.

---

## Threads

A `StoryThread` is an open question, problem or lead inside one plot,
referenced as `#<plot>.<thread>` (`#12.3`). All the rules live in
`evennia_plots.threads`, which both `+plot` and the web views call.

**Who may add threads** is the plot's `contribution_policy`, which also decides
who may edit [Story so far](#story-so-far):

| Setting | Adds directly | May request |
|---|---|---|
| `open` (default) | Owners, staff, anyone passing `can_link` | — |
| `request` | Owners and staff | Anyone passing `can_link`; owners accept or decline |
| `owners` | Owners and staff | — |

Owners can seed threads while a plot is still proposed. Every thread title is
visible to anyone who can see the plot; pending and declined requests are shown
only to owners, staff and the requester.

**Lifecycle:** `requested → open | declined` (a requester may withdraw, which
deletes the request); `open → resolved | dropped`, and back with reopen;
concluding or archiving the plot turns open threads into `loose_end` and
declines pending requests, without blocking. A loose end can be **carried**
into a declared sequel (`+plot/sequel`) by someone who manages both plots,
becoming a new open thread there.

**Leads and interest** are social signals. Any number of characters may lead.
A lead, or the thread's creator, may resolve a thread that isn't held.

### Held threads and sealed answers

Owners mark a thread **held** when they already know its answer. A plot with an
open held thread is *Owner-led* (computed, never stored). Owners may write the
answer down as a **sealed answer**: readable only by owners and staff, with
every earlier wording kept in `StoryThreadAnswerVersion`. Sealing marks the
thread held, and a held thread with an answer can't be released until the
answer is cleared (a database constraint backs this).

The answer is revealed only by choice: resolve or drop the thread, then use
`+thread/reveal`. Once revealed, anyone who can see the plot
can read it and its history. A sealed answer is never shown in `+plot <#N>`,
on the plot page, in the API (revealed or not), on the map, or to a carried
thread's new owners: carrying copies it only when every owner of the sequel
also owns the source plot.

Threads have no effect on XP, in either direction.

---

## Story so far

`PlotThread.story_so_far` says where a plot stands, in at most 2,000 characters.
Longer text is refused, never cut. Anyone who can view the plot can read it, first
in `+plot #N` and on the plot page.

| `contribution_policy` | Who may edit it |
|---|---|
| `open` (default) | Owners and staff; also invited characters and active participants, while the plot is active |
| `request`, `owners` | Owners and staff |

Nobody can edit it once the plot is archived. `+plot/story #N=<text>` replaces it,
and `+plot/story #N` opens the in-game editor. The plot page links to a web form.
Saving an empty editor or form clears it.

Each changed save keeps the old text in `PlotStoryVersion`, logs staff who don't own
the plot, counts as activity, and tells the plot's followers. Saving the same text
again does nothing. Owners, invited characters, active participants and staff can read
the history on the web. A private plot has no web pages, so its history is only in the
database.

If the story changed since someone opened the editor or form, their save is refused.
They keep their text, see the current story, and can merge the two and save again.

Always write it through `evennia_plots.story`, which applies all of this:

```python
from evennia_plots.story import read_story, save_story

text, version = read_story(plot)
save_story(plot, character, new_text, seen=version)  # raises StoryError or StoryChanged
```

Without `seen`, the save replaces whatever is there.

---

## Quiet plots

An active plot that hasn't moved for `PLOTS_QUIET_AFTER_DAYS` days is *quiet*. It
leaves the lists people scan, and nothing else about it changes: owners can still
post, link and conclude, and its bonus is the same. Nobody is notified. Quiet is
worked out on each read and never stored, so any activity brings the plot back.

**What counts as activity** (`PlotThread.last_activity_at`):

- activating the plot;
- posting or editing an IC update or OOC note;
- changing Story so far;
- linking a scene, board post, calendar event or lore entry to the plot or one of
  its threads;
- adding, requesting, accepting, resolving, dropping or reopening a thread, or
  carrying one in.

The date of a linked event also counts, unless the event was cancelled. An
upcoming event keeps a plot listed, and so does one that took place within the
quiet period. Follows, mutes, interest, leads and views don't count.

**Downtime doesn't count.** Time while a Downtime arc is the current arc is left
out of the quiet period, so taking the break never makes a plot quiet. A plot that
was already quiet stays quiet. `ArcCurrencyPeriod` holds these dates and is written
by `PlotArc.save()`, so change `is_current` and `arc_type` through `save()`, not a
queryset `update()`.

| Where | Quiet plots |
|---|---|
| `+plot`, `+plot/list active`, the web plot list, the API's default list and `status=active` | Left out |
| `+plot/list quiet`, "Quiet plots only" on the web (`?quiet=1`), `quiet=true` in the API | Only these |
| Tag filters | Included and marked |
| `+plot #N`, the plot page, the API's detail page, links from other contribs, "Plots here" on the map | Shown as always, with the date the plot last moved on the first three |
| The web arc page | Counted, with a link that lists them |
| `+arc #N` (staff) | Listed and marked |

To leave quiet plots out of a list of your own, use
`evennia_plots.quiet.exclude_quiet(queryset)`. `mark_quiet(plots)` sets
`quiet_since` on each plot to a date, or `None` when it isn't quiet. Code that
moves a plot in a new way should call `plot.record_activity()` inside
`with_plot_writer`.

---

## On the map

With evennia-maps 0.9+ and evennia-scenes installed, clicking a room on the live map
lists the plots that have had a scene there, in a "Plots here" section of its
room panel. Plots record no places of their own, so a plot reaches a room only
through a `ScenePlotLink` to a scene held there. Both privacy rules apply:

- **Scenes:** players count only scenes the web may show, so a view-private scene
  never reveals that a plot passed through a room.
- **Plots:** private plots are left out for players, as on the plot pages. Staff
  see them, noted "private" and unlinked, because the plot page doesn't serve them.

Active and concluded plots are listed, newest first, up to ten; proposed and archived
ones are not. Each notes its arc when it has one.

---

## Plot conclusion bonus XP (0–5 points)

When a plot is concluded, `_compute_bonus_xp()` tallies three checklist rules:

| Rule | Points | Condition |
|---|---|---|
| Advance notice | +3 | A `PlotCalendarLink` with `advance_notice_met=True` (event was scheduled ≥7 days ahead) |
| Multi-scene | +1 | At least 2 `ScenePlotLink` entries |
| IC post | +1 | At least one `PlotBoardLink` with `is_ic_post=True` |

The result is stored in `bonus_xp_computed`. The anti-gaming sweep zeroes it for
plots concluded within 24 h of creation. The collector applies the active arc's
multiplier before emitting the award. Threads and owners play no part. The XP
source key stays `thread_bonus` (it is stored in XP logs); its label is "Plot
Bonus".

---

## Arcs and their plots

By default an arc is a folder: staff link plots to it, and concluding it leaves
them running. Two settings, both off, tie plots to their arc more closely.

- `PLOTS_JOIN_CURRENT_ARC`: a plot activated with no arc joins the current arc,
  if that is an active story arc. It never joins a downtime arc, replaces an arc
  staff chose, or moves plots that are already active. Staff move a plot with
  `+arc/unlink` and `+arc/link`; owners can't.
- `PLOTS_ARC_END_CONCLUDES_PLOTS`: concluding an arc, downtime arcs included,
  concludes its active plots and archives its proposed ones. `+arc/conclude`
  lists them first and goes ahead only on a yes. A plot that can't be ended is
  listed and doesn't stop the rest. So is a plot that changes status after the
  yes, such as a proposed one its owner has just activated; it's left as it is.
  Each ended plot's `staff_log` records the arc.
  Archiving an arc never touches its plots.

`PlotArc.ends_on` is an optional planned end date, set with `+arc/ends` or the
web arc form. It shows on the arc and its plots while the arc is active. It's
information only: nothing ends on that date and nobody is reminded.

Changing a plot's or an arc's status in the Django admin triggers neither setting.

In code, `plot.activate()` joins the arc and `arc.conclude(concluded_by=...)` ends
its plots **without asking**. `conclude()` returns an `ArcOutcome` whose
`concluded`, `archived`, `failed` and `changed` list the plots. Each plot commits
separately, so call it outside a transaction. Pass `confirmed=arc.plots_to_end()` to raise
`ArcPlotsChanged`, and change nothing, if the plots have changed since that call.

---

## Arc XP multipliers

`PlotArc` stores a per-source multiplier for each of the five XP sources:

| Source key | Default (STORY) | Default (DOWNTIME) |
|---|---|---|
| `rp_session` | 1.0× | 0.0× |
| `cutscene` | 1.0× | 0.0× |
| `lore` | 1.0× | 0.0× |
| `thread_bonus` | 1.0× | 0.0× |
| `rp_channel_session` | 1.0× | 0.0× |

Staff can override any source via `+arc/xp #N/rp_session=2.5`. A DOWNTIME
arc with all multipliers at 0× effectively pauses XP for the game while allowing
players to continue playing. At most one arc can be `is_current=True` at a time
(enforced by a partial unique constraint).

---

## Signals

All 12 signals are exported directly from `evennia_plots`:

```python
from evennia_plots import (
    plot_thread_created, plot_thread_activated, plot_thread_concluded,
    plot_thread_archived, scene_linked_to_thread, post_linked_to_thread,
    event_linked_to_thread, thread_link_accepted, plot_update_created,
    plot_thread_edited, arc_type_changed, arc_currency_changed,
)
```

---

## Programmatic API

```python
from evennia_plots.models import PlotThread, PlotArc, ScenePlotLink
from evennia_plots.integrations.gating import resolve_xp_multiplier

# Create a thread
thread = PlotThread.create_thread(name="The Dragon Crisis", creator=character)

# Activate and conclude
thread.activate()
bonus = thread.conclude()  # returns int 0–5

# Link a scene (accepts any object with .pk)
ScenePlotLink.create_link(scene=scene_obj, thread=thread, linked_by=character)

# Look up the arc-adjusted multiplier for any XP source
mult = resolve_xp_multiplier("rp_session", thread=thread)
```

## Upgrading to 0.9.0

- **Apply the Plots migrations before starting this version.** It can't read plots
  without them.
- `thread_policy` is now `contribution_policy`, on the model and in the API, and
  `ThreadPolicy` is `ContributionPolicy`. Rename it in your own code; the values
  are the same and there is no alias.
- `+plot/contribute` replaces `+plot/threads`.
- **The contribution setting now covers Story so far too.** On an open plot, which is
  the default, invited characters and participants can edit it.

## Upgrading to 0.8.10

Apply the Plots migrations before starting this version; it can't read arcs
without them. Both new settings are off, so nothing else changes. Turning them on
doesn't touch existing plots.

## Upgrading to 0.8.8

- **Apply the Plots migrations before starting this version.** It can't read plots
  without them.
- **Stalled plots leave the default lists at once.** Migration `0011` dates each
  plot from its updates, threads and links. Active plots with nothing recorded, and
  no linked event, in the last 60 days are quiet from the start. Set
  `PLOTS_QUIET_AFTER_DAYS = None` to keep them listed.
- **Staff's `+plot/list` with no status now shows active plots only**, as `+plot`
  does, whatever the setting. Use `+plot/list proposed`, `concluded`, `archived` or
  `quiet` for the rest.
- If a downtime arc is current when you upgrade, its break is counted from the day
  the arc was created. Earlier downtime was never recorded.

## Upgrading to 0.8.0

Register `CmdThread` beside `CmdPlot`. `+thread #N.T` views a question inside a
plot; `/new #N=title` creates one and its single switches manage it. Resolving
or dropping always leaves a sealed answer sealed; use `/reveal` afterwards.
The former nested plot switches are refused. Plot updates use `/note` for OOC
blocks and `/revise #N/block` to open the editor. `/major`, `/unowner`, `/scene`,
`/post`, `/event` and `/accept` are single switches. `/list [status]` lists
plots by status, or quiet ones, and `/tags [tag]` lists tags or filters plots by a tag.

Arc updates use `/note` and `/revise` too. Set one XP override with
`+arc/xp #N/source=value`, clear it with `=default`, and list with `+arc/xp #N`.
Manual awards take `+arc/award #N=amount # reason`. Hooks take
`+hook #N=character`. All commands refuse stacked, unknown or ambiguous
switches and accept unique prefixes.
No migrations or changes to plot/thread IDs are needed.

## Upgrading to 0.7.0

- **Migrations.** `0002` adds owners, threads and the thread policy; `0003`
  makes every existing plot's creator its first owner. Run `evennia migrate`.
  Nothing existing is renamed, and plot numbers and primary keys are unchanged,
  so partner soft-references stay valid.
- **The old `+thread` plot alias is gone.** Since 0.8, `+thread` manages the
  questions inside a plot; use `+plot` to view the containing plot.
- **Owners replace the creator in permission checks.** Anything that checked
  `creator_id` to decide who manages a plot should call `plot.is_owner()` or
  `plot.can_manage()`.
- **Player-facing wording** says "plot" where it said "plot thread", in
  commands, pages and guides. Code names are unchanged until 1.0.

## Upgrading to 0.3.0

The empty top-level `collectors`, `antigaming`, and `gating` modules deprecated
in 0.2.0 are removed. Update any old dotted settings paths before upgrading:

| Removed path | Supported path |
|---|---|
| `evennia_plots.collectors.collect_thread_bonuses` | `evennia_plots.integrations.xp.collect_thread_bonuses` |
| `evennia_plots.collectors.collect_arc_bonuses` | `evennia_plots.integrations.xp.collect_arc_bonuses` |
| `evennia_plots.antigaming.sweep` | `evennia_plots.integrations.antigaming.sweep` |
| `evennia_plots.gating.resolve_xp_multiplier` | `evennia_plots.integrations.gating.resolve_xp_multiplier` |

The installation examples above already use these supported paths.

Thread bonus collection uses `evennia_xp.gating.resolve_xp_multiplier`, so a
host may compose its own XP policy with the plots resolver. Delegate to the
plots resolver to preserve per-arc scaling. Existing arc pauses still suppress
thread bonuses before collection.

## Theming

Every colour in this contrib's stylesheet is a shared `--evennia-color-*`
token with its usual colour as the fallback, so the pages look the same
until your game sets one. Set them on `:root` in your own stylesheet to
retheme these pages along with the other contribs'. The token list and an
example are in [evennia-accessibility's README](../../utils/evennia_accessibility/README.md#theme-tokens).

## Guide pages

The staff-only [`plots-staff`](guides/plots-staff.md) page covers staff tasks, command permissions, safe changes, privacy and review queues. It stays readable by guide staff before player systems are revealed.

The `guides/` directory holds player and staff guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `plots`,
`glossary-arc`, `glossary-thread`, `glossary-held`. They explain the system to players in general terms, without
exact numbers, and link only to pages this contrib or its required dependencies
ship. With evennia-guides installed they appear on its web guide; without it
they're ignored. To restate one for your game, add a page with the same key to
`GUIDES_DIRS`.

## Plot follows and story links

Characters can follow a whole plot with `+plot/follow #N[=<detail>]` or one story thread with `+plot/follow #N.M`. Use `+plot/mine` to see your explicit follows, saved thread mutes, ownership, leads and interests. Plot owners receive plot-wide activity automatically. Follow details, mute states and lists are private to the character.

Use `+plot/mute #N.M` or `+plot/unmute #N.M` to manage a private mute for inherited routine activity on one visible thread when you own the parent plot or explicitly follow that whole plot. An explicit follow of the exact thread remains effective and overrides its saved mute. Removing that exact follow restores the mute while parent eligibility and thread visibility remain. Losing thread access or both parent-follow routes clears the saved mute. `+plot/mine` identifies active mutes and saved mutes overridden by exact thread follows. Mutes affect future audience selection at staging time. They do not move queued notices, change history, or replay activity after unmuting. Plot-wide activity, sibling threads, direct request and decision notices, and independent Topics keep their existing routing.

The additive Plots migration `0009_storythreadmute` creates an empty preference table. Apply all Plots migrations before starting the new code. Scenes, board posts and calendar events can also link to `#N.M`.

Install the optional `evennia-plots[inbox]` extra and register the Plots source to group routine activity for each recipient and plot in fixed five-minute windows. The Plots preference controls hints and new alerts. A host with Inbox absent or cleanly disabled uses connected-only delivery. Story-scoped partner display requires Scenes 0.8.5 or Lore 0.10.6 where applicable.
