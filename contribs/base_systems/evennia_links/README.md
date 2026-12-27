# evennia-links

> ⚠️ **Preview status.** This contrib is in the [evennia-contribs-staging](https://github.com/an0n-b1nary/evennia-contribs-staging) pre-upstream channel. APIs may change before the contrib is submitted to `evennia/evennia`.

Abstract base models and helpers for cross-system bridge ("link") models in
[Evennia](https://www.evennia.com/) games.

This package is the **shared hub** that domain contribs depend on. It ships
no tables of its own — only abstract Django models, small runtime helpers, and
a shared version-tracked text-editing mixin. The concrete bridge models that
connect your game's domain apps together live in your own game code (or in
downstream domain contribs like `evennia-scenes`, `evennia-plots`, etc.).

---

## What's included

| Name | Module | Purpose |
|---|---|---|
| `AbstractLink` | `links.py` | Minimal base: `created_at` + `create_link()` |
| `AbstractAuthoredLink` | `links.py` | Adds `created_by` / `created_by_name` audit block |
| `AbstractVersion` | `versioning.py` | Append-only version history for any text field |
| `AbstractArchived` + `ArchivedManager` | `archiving.py` | Soft-archive with default-manager filtering |
| `EditingMixin` | `editing.py` | EvEditor + difflib mixin for version-tracked text editing; pairs with `AbstractVersion` |
| `Page`, `split_pages`, `page_at`, `contents` | `pagination.py` | Authored IC pages with stable numbering and plain-text contents |
| `PagedListMixin`, `paging_context`, `_pagination.html` | `web_paging.py` | Numbered pages and accessible page links for web lists |
| `page_list` | `game_paging.py` | Numbered pages for long lists in the game |
| `ListFilters`, `Text`, `Person`, `Tag`, `DateBound`, `Flag` | `list_filters.py` | Filters a list declares once for the web, its API and the game |
| `FilteredListMixin`, `_filter_chips.html` | `web_filters.py` | Declared filters on a web list, each with a link that removes it |
| `ListFilterSet` | `api_filters.py` | Declared filters in a list API (needs django-filter) |
| `read_query`, `text_query`, `filter_help`, `query_url` | `game_filters.py` | Declared filters in a list command |
| `plain`, `command_link`, `web_link` | `game_text.py` | Plain text and links in game output |
| `connect_on_ready` | `listeners.py` | Import-order-safe signal-registration helper |
| `connect_soft_ref_cleanup` | `softref.py` | Cascade compensation for integer soft-reference fields |
| `ignore_mode`, `ignore_mode_requested` | `ignoring.py` | Optional fail-open presentation filtering for comfort preferences |
| `ignore_policy_changing` | `ignoring.py` | Pre-change hook for transactional policy bookkeeping |
| `collect_dicts` | `collect.py` | Send a *collector* signal and merge every receiver's dict answer |
| `marked`, `current` | `room_lines.py` | Marks beside a room line for the `msg()` hooks that receive it |
| `resolve_dotted` | `collect.py` | Import an object from a `"pkg.mod.attr"` settings path |
| `TestRunner` | `testing.py` | Evennia test runner that stops each test's leftover tasks, timers and thread work slowing the run |
| `snapshot_timers`, `stop_new_timers` | `testing.py` | Stop the reactor timers a test class starts in class-level setup |

**Not yet included (deferred to a future release):** `NotificationDispatcher`.

### Optional presentation filtering

Contribs may use `evennia_links.ignoring.ignore_mode(viewer, sender, kind)` to
ask optional providers whether content should be shown normally, shown as a
placeholder, or hidden. Providers return `None`, `"placeholder"`, or `"hide"`.
Hide wins when providers compose. An absent provider, provider exception, or
invalid result returns `None`, so a comfort filter cannot blank content when
its provider is unavailable. This is not an authorization boundary.

Consumers that must preserve unread state across a policy change can listen to
`ignore_policy_changing`. Call `notify_ignore_policy_changing(viewer, kind)`
inside the locked policy transaction immediately before an effective change.
It uses normal signal dispatch: receiver failures propagate and should roll
back the policy mutation with its bookkeeping. `kind=None` identifies ignore
entry/clear changes; a string identifies a per-kind preference change. No
provider is required for either signal.

---

## Installation

```
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/base_systems/evennia_links&egg=evennia_links"
```

Add to `INSTALLED_APPS` in your `server/conf/settings.py`:

```python
INSTALLED_APPS += ["evennia_links"]
```

No migrations to run — this contrib ships only abstract models and a command mixin.

---

## Usage

### AbstractLink and AbstractAuthoredLink

Use `AbstractLink` when a bridge is created automatically (e.g. by a signal
listener). Use `AbstractAuthoredLink` when a player or staff member creates
the link and you want to audit who did it.

```python
from django.db import models
from evennia_links import AbstractLink, AbstractAuthoredLink

# System-created bridge (no human author):
class SessionSceneLink(AbstractLink):
    session = models.ForeignKey("rptracker.Session", on_delete=models.CASCADE,
                                related_name="scene_links")
    scene = models.ForeignKey("scenes.Scene", on_delete=models.CASCADE,
                              related_name="session_links")
    link_fields = ("session", "scene")

    class Meta(AbstractLink.Meta):
        unique_together = [("session", "scene")]

# Player-created bridge (records who linked it):
class ScenePlotLink(AbstractAuthoredLink):
    scene = models.ForeignKey("scenes.Scene", on_delete=models.CASCADE,
                              related_name="plot_links")
    thread = models.ForeignKey("plots.PlotThread", on_delete=models.CASCADE,
                               related_name="scene_links")
    link_fields = ("scene", "thread")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("scene", "thread")]
```

The `create_link()` classmethod is idempotent — it wraps `get_or_create`:

```python
# Returns (link_instance, created_bool):
link, created = ScenePlotLink.create_link(scene, thread, linked_by=character)
link, created = SessionSceneLink.create_link(session, scene)
```

Subclasses can override `create_link()` to add side-effects (fire a signal,
compute a derived field) while still calling `super()` for the get_or_create:

```python
@classmethod
def create_link(cls, scene, thread, linked_by=None):
    from myapp.signals import scene_linked_to_thread
    link, created = super().create_link(scene, thread, linked_by=linked_by)
    if created:
        scene_linked_to_thread.send(sender=cls, scene=scene, thread=thread)
    return link, created
```

### AbstractVersion

```python
from evennia_links import AbstractVersion

class PostVersion(AbstractVersion):
    parent = models.ForeignKey("boards.Post", on_delete=models.CASCADE,
                               related_name="versions")

    class Meta(AbstractVersion.Meta):
        unique_together = [("parent", "version_number")]

# Snapshot before editing (pass OLD content):
PostVersion.create_version(post, old_content, editor=character)

# Roll back (creates a new version whose content is the old version's content):
PostVersion.rollback_to(post, version_number=3, editor=character)
```

### AbstractArchived

```python
from evennia_links import AbstractArchived

class Scene(AbstractArchived):
    title = models.CharField(max_length=200)
    # ...

# Default queryset excludes archived:
Scene.objects.all()           # only active scenes

# Include archived:
Scene.objects.include_archived().all()
Scene.all_objects.all()       # secondary manager, same result

# Archive / restore:
scene.archive(editor=character)
scene.unarchive()
```

### EditingMixin

Mix into `MuxCommand` subclasses to add EvEditor-based version-tracked editing
of any model text field. The version model class is supplied at call-time, so
`EditingMixin` works with any `AbstractVersion` subclass.

```python
from evennia_links import AbstractVersion, EditingMixin
from evennia.commands.default.muxcommand import MuxCommand

class PostVersion(AbstractVersion):
    parent = models.ForeignKey("boards.Post", on_delete=models.CASCADE,
                               related_name="versions")
    class Meta(AbstractVersion.Meta):
        unique_together = [("parent", "version_number")]

class CmdPost(EditingMixin, MuxCommand):
    key = "+post"

    def func(self):
        sw = self.switches
        post = ...  # fetch the post
        version_cls = PostVersion

        if "edit" in sw:
            self.start_edit(post, field_name="content", version_model_class=version_cls)
        elif "history" in sw:
            self.view_versions(post, version_cls)
        elif "rollback" in sw:
            self.do_rollback(post, version_cls, version_number=int(self.args))
        elif "diff" in sw:
            self.view_diff(post, version_cls, version_number=int(self.args))
        elif "new" in sw:
            self.start_new_edit(callback=my_create_callback)
```

Editor buffers and their context survive reloads and restarts. Creation callbacks
must be importable module-level functions; lambdas, closures and bound methods
are not supported. Pass optional metadata with
`start_new_edit(my_create_callback, context={"title": title})`; the callback can
read it from `caller.attributes.get("links_editing_context")["create_context"]`.
Use plain values such as strings and IDs in that metadata. The editor removes
its context on quit, including save-and-quit.

A persistent editor outlives the command that opened it, so access granted when it
opened may be gone by the time it is restored or saved. Pass
`start_edit(post, ..., access_check=can_edit_post)`, where `can_edit_post(caller, post)`
is a module-level function returning True or False. The editor asks it again
whenever it loads the record, including when a reload restores it, and before every
save. A refusal shows nothing new, saves nothing and tells the caller to close the
editor with `:q`. Check access before calling `start_edit` too, so the caller gets a
specific refusal.

`EditingMixin` is imported lazily — bringing in `evennia_links` does **not**
import `EvEditor` until `EditingMixin` is first accessed, so model-only consumers
pay no extra import cost.

### connect_on_ready

```python
# In your AppConfig.ready():
from evennia_links import connect_on_ready

class MyAppConfig(AppConfig):
    def ready(self):
        from myapp.signals import thing_happened
        from myapp.listeners import on_thing_happened
        connect_on_ready(thing_happened, on_thing_happened)
```

Django deduplicates repeated `signal.connect()` calls for the same receiver,
so calling `connect_on_ready` multiple times (e.g. in tests) is safe.

### connect_soft_ref_cleanup

Cross-domain bridge models that link to **optional** partner apps should store
the foreign pk as a plain integer (`PositiveBigIntegerField`) rather than a
real Django `ForeignKey`. This avoids a DB dependency on the optional app —
the bridge table exists regardless of whether the partner is installed, and
the partner can be added or removed without migration conflicts.

The downside: Django's `CASCADE` rule no longer fires when the foreign entity
is hard-deleted. `connect_soft_ref_cleanup` restores that semantics at the
Python level by registering a `post_delete` receiver.

```python
from evennia_links import connect_soft_ref_cleanup

# In AppConfig.ready(), gate on the partner app being installed:
class MyTrackerConfig(AppConfig):
    def ready(self):
        from django.conf import settings
        from django.apps import apps

        label = getattr(settings, "MYAPP_SCENES_APP_LABEL", "scenes")
        if label in {a.split(".")[-1] for a in settings.INSTALLED_APPS}:
            from myapp.models import SessionSceneLink
            SceneModel = apps.get_model(label, "Scene")
            connect_soft_ref_cleanup(SceneModel, SessionSceneLink, "scene_id")
```

**Semantics:**
- Fires on **hard delete only.** Soft-archived records keep their link rows —
  the historical link survives the archive.
- Idempotent: registering with the same arguments multiple times is safe
  (Django deduplicates by `dispatch_uid`).

See the [Soft-dependency pattern](#soft-dependency-pattern) section below for
the companion pattern of gating the bridge's listener and migration.

### collect_dicts

Where `connect_on_ready` is for **notification** signals (fire and forget),
`collect_dicts` is for **collector** signals: one app asks a question and
merges the answers from however many apps happen to be installed.

This is what lets a feature aggregate data it does not own. The asking app
never imports the answering apps, so each side installs, uninstalls, and
ships independently — the answers simply stop arriving when a provider is
not present.

```python
# The asking app — owns the signal and the question:
from django.dispatch import Signal
collect_tile_overlays = Signal()   # kwargs: room_ids, staff

from evennia_links import collect_dicts
overlays = collect_dicts(
    collect_tile_overlays, sender=MapPlane, room_ids=room_ids, staff=staff
)
# -> {"has_active_scene": {12: True}, "upcoming_events": {12: [...]}, ...}

# A providing app — connects itself in its own gated AppConfig.ready():
def provide(sender, room_ids, staff, **kwargs):
    qs = Scene.objects.filter(room_id__in=room_ids)
    if not staff:                      # each provider keeps its OWN privacy rule
        qs = qs.filter(privacy__in=Scene.WEB_READABLE_PRIVACY)
    return {"has_active_scene": {s.room_id: True for s in qs}}
```

**Contract for providers:**

- Return a dict, or `None`/`{}` to contribute nothing.
- **Write disjoint top-level keys.** Receiver order is not guaranteed and must
  not matter; two providers claiming one key is a bug in the providers.
- A provider that raises, or returns a non-dict, is logged and skipped — it
  degrades its own contribution to absent and never breaks the asking request.
- **Keep each provider to one bulk query.** The signal is sent once per
  request, not once per item; a provider that queries per item reintroduces
  the N+1 the seam exists to avoid.

Privacy is the reason providers exist at all: only the owning app knows which
of its records a given viewer may see, so the filter must live on its side of
the seam rather than being re-encoded by the asking app.

### resolve_dotted

Imports the object at a dotted `"pkg.mod.attr"` path — the standard shape for
an optional hook configured in `settings.py`. Returns `None` for a `None`/empty
path; raises `ImportError` for a bad or dotless path, `AttributeError` if the
module has no such attribute.

```python
from evennia_links import resolve_dotted

hook = resolve_dotted(getattr(settings, "MYAPP_DISPLAY_HOOK", None))
if hook:
    line = hook(obj.pk)
```

Callers that treat the hook as *optional* should wrap the call and log-and-skip
on failure, so a game's misconfigured setting degrades that one feature instead
of crashing the command reading it.

### Web staff predicate

``is_staff_user(request)`` is the shared request-level staff decision for
contrib web views and APIs. It first checks the optional
``EVENNIA_WEB_STAFF_PREDICATE`` dotted callable; when unset it evaluates
``EVENNIA_WEB_STAFF_LOCK`` (default ``"cmd:perm(Builder)"``) through Evennia's
lock handler. A broken predicate or lock fails closed, and Django's
``user.is_staff`` flag is intentionally ignored. Existing per-contrib
``*_STAFF_LOCK`` settings continue to govern in-game commands and authoring;
games migrating HTTP staff checks should set the one web-wide setting instead.

---

## Authored pages

`pagination.reading_target(actor, name, value=None, table=False, positional_page=True)` shares local
book/page command resolution. It searches carried and current-room objects,
preserves exact item names ending in numbers, and accepts an explicit page via
`value`. Set `positional_page=False` to require equals page selection and
keep the entire target as the item name. The host's search method supplies identity matching; the resolved
reader still checks access. The module imports no engine or Django code.

Helpers in `evennia_links.pagination` import without Django or Evennia
initialization. `Page(text, title="")` is immutable; `split_pages(text)` splits
only standalone `---PAGE---` lines, preserving paragraphs and retaining empty
pages for the caller to validate. `page_at(pages, number)` selects a strictly
one-based integer page and raises `ValueError` outside the range.
`contents(pages)` renders numbered titles with plain `Page N` fallbacks.

These helpers do not store progress, check access, apply content limits or wrap
text to a client's terminal width. Consumers own those policies, so staff tomes
and crafted books can share the same numbering.

## Paging lists

Every web list with numbered pages in these contribs gets its page links from
here. The Notices inbox uses a cursor instead. (For the pages of an in-game book,
see "Authored pages" above.)

```python
from django.views.generic import ListView
from evennia_links.web_paging import SITE_PAGE_SIZE, PagedListMixin

class TicketList(PagedListMixin, ListView):
    paginate_by = SITE_PAGE_SIZE   # or a fixed number
    page_noun = "tickets"
```

```django
{% include "evennia_links/_pagination.html" %}
```

- Page links keep every other query parameter, encoded, including repeated ones.
- A malformed page number shows the first page. One that is out of range shows
  the last. Neither is a 404. `?page=last` works as it does in Django.
- The count reads "Page 2 of 5 · 93 tickets". A list that fits on one page shows
  no links and no count.

A view with its own `Paginator` adds
`paging_context(request, page_obj, "entries")` to its context instead. Pass
`drop=("poll",)` for parameters that must not end up in a page link.

The partial needs `evennia_links` in `INSTALLED_APPS`, so that Django finds the
template.

### In the game

```python
from evennia_links.game_paging import page_list

page_list(
    caller,
    entries.order_by("-created_at", "-pk"),
    render,                       # render(rows, plain) -> text for one page
    title="Lore Compendium",
    noun=("entry", "entries"),
    empty="The lore compendium is empty.",
    footer="",                    # optional, ends the last page
    session=self.session,
)
```

- Pages have a fixed number of rows, whatever the reader's screen height. Each
  is loaded when it is asked for, so give a queryset an ordering that never ties.
- Instead of the entries, you can pass a function that returns them. It is called
  for each page, so a reader who loses access to an entry doesn't see it on the
  next one.
- While the list is open, `n`, `p`, `t`, `e` and `q` go to the next, previous,
  first and last page and quit. The whole words work too, so `quit` on its own
  closes only the list. Enter also shows the next page. Any other command closes
  the list and runs.
- The list closes by itself on the last page. A list that fits on one page never
  opens the pager. Showing another list closes the one that was open.
- With `evennia-accessibility` installed and screen-reader mode on, `plain` is
  True and each page ends with a line such as "Page 2 of 5." and the commands.

### Page sizes

| Setting | Default | Changes |
|---|---|---|
| `LINKS_WEB_PAGE_SIZE` | `20` | Rows on a page of a web list |
| `LINKS_GAME_PAGE_SIZE` | `10` | Rows on a page of an in-game list |

They change only the defaults. Lists with a size of their own keep it: scene logs
show 25 entries on a page and XP history 50.

## Filtering lists

A list declares its filters once, and its web page, API and game command all read
that declaration. The calendar's event list is the first to use it.

```python
from evennia_links.list_filters import DateBound, Flag, ListFilters, Person, Tag, Text

TICKET_FILTERS = ListFilters(
    Ticket,
    Text("q", "Search", fields=("title", "body")),
    Person("by", "From", stored="author_name", character="author"),
    Tag("tag", "Tag"),
    DateBound("after", "Opened from", field="created_at"),
    DateBound("before", "Opened until", field="created_at", end=True),
    Flag("open", "Open", where=Q(closed_at=None)),
)
```

| Kind | Matches |
|---|---|
| `Text` | Text anywhere in one of `fields`. `web_fields` are left out in the game, for text too heavy to search there. |
| `Person` | The whole name stored on the record. `me` means the viewer's character, under any name. |
| `Tag` | A whole tag name. List an alias field in `fields` too. |
| `DateBound` | A UTC date, counted as the whole day, or a full ISO date and time. Web and API unless `surfaces` says otherwise. |
| `Flag` | Yes or no: `?open=1` on the web, `open` in the game. |

Text, names and tags ignore case. For anything else, subclass `Filter` and write
`condition(raw, context)`. Build the condition with `context.matching(...)`, which
keeps one row for each record whatever the filter joins.

- A blank value on the web or in the API leaves the filter off, as a form sends
  one for every empty box. In the game it is an error.
- A value the filter can't use raises `FilterError`. The web page shows no rows
  and says why, the API answers 400 and the game shows the message.
- A name the list doesn't offer is ignored on the web and in the API. The game
  answers with the filters the list has.
- Filter what the viewer may see first. Filters only narrow a list.

### On the web

```python
from evennia_links.web_filters import FilteredListMixin

class TicketList(FilteredListMixin, PagedListMixin, ListView):
    list_filters = TICKET_FILTERS

    def get_queryset(self):
        return self.filter_list(Ticket.objects.order_by("-created_at", "-pk"))
```

```django
{% for field in filter_fields %}
<label for="id_{{ field.name }}">{{ field.label }}</label>
<input type="{{ field.input_type }}" id="id_{{ field.name }}" name="{{ field.name }}"
       value="{{ field.value }}"{% if field.checked %} checked{% endif %}>
{% endfor %}
...
{% include "evennia_links/_filter_chips.html" %}
```

### In an API

```python
from evennia_links.api_filters import ListFilterSet

class TicketFilter(ListFilterSet):
    list_filters = TICKET_FILTERS
```

Set it as the viewset's `filterset_class`, with `DjangoFilterBackend` in its
`filter_backends`. Other filters can be declared beside it as usual. Only this
module needs django-filter.

### In a command

```python
from evennia_links.game_filters import query_url, read_query
from evennia_links.game_text import plain, web_link
from evennia_links.list_filters import FilterError

try:
    query = read_query(TICKET_FILTERS, self.caller, self.args)
except FilterError as error:
    self.caller.msg(error.message)
    return

def tickets():
    return Ticket.objects.filter(query.condition()).order_by("-created_at", "-pk")

title = f"Tickets, {plain(query.text)}" if query.text else "Tickets"
url = query_url("tickets:list", query.params)
footer = f"See this list on the web: {web_link(url, 'open it')}" if url else ""
```

Then give the `tickets` function itself to `page_list`, not its result.
`query.condition()` checks again what the reader may see, for each page.
`text_query` reads the whole argument as a search, for `+tickets/search <text>`.
Show names and titles through `plain`, and use `command_link` to make one run its
filter.

### Filters from a partner

An installed contrib can add a filter to another contrib's list. `evennia-plots`
adds `plot=` to the calendar's events this way. Connect in `AppConfig.ready()`,
with the list's model as `sender`:

```python
from evennia_links.list_filters import collect_list_filters

PROJECT = ProjectFilter("project", "Project", hint="<number>")

def provide(sender, **kwargs):
    return {PROJECT.name: PROJECT}

collect_list_filters.connect(provide, sender=Ticket, dispatch_uid="projects.tickets")
```

- Return filters built at import, and look things up in `condition`.
- `context.character` is who asks, or None. On the web it may be a character the
  account doesn't own, so a filter over private records applies its own rule.
  `context.account` is the web user. `context.staff` is True for web staff and
  always False in the game, where the filter checks its own staff lock.
- Refuse a malformed value with `FilterError`. For something missing, or hidden
  from this viewer, return a condition that matches nothing: `Q(pk__in=[])`. The
  two must look the same.
- `shown(raw)` may use only what was typed, never the name of what it found.
- A filter that raises anything else is logged and refused. The list never
  falls back to showing everything.

## Bridge-ownership convention

When two contribs need to be linked, the bridge model belongs to the
**consuming / reactive contrib** — the one whose listener creates the row, or
whose feature consumes it.

**One-directional dependency rule:** bridges depend on the domain apps they
link; domain apps never import from the bridge layer. The arrow is always:

```
bridge model → domain app A
bridge model → domain app B
domain app A  ✗→ domain app B  (no direct dependency)
```

This means adding a new bridge never forces changes to the domain apps on
either end — only to the game code that wires them together.

### Soft-dependency pattern

When a bridge between two optional contribs should only exist if both are
installed, gate the bridge's registration in `AppConfig.ready()`:

```python
# myapp/apps.py
class MyAppConfig(AppConfig):
    def ready(self):
        from django.conf import settings
        if "evennia_scenes" in settings.INSTALLED_APPS:
            from myapp import bridges_scenes  # registers SceneLink + listener
        if "evennia_plots" in settings.INSTALLED_APPS:
            from myapp import bridges_plots   # registers PlotLink
```

Keep the bridge model itself in a separate module (`bridges_scenes.py`) so it
is only imported — and therefore only migrated — when the partner contrib is
present.

---

## Version history

See [CHANGELOG.md](CHANGELOG.md).

## Registered runtime controls and ownership caps

`evennia_links.runtime.register(name, default, validator=callable)` registers a
host setting as runtime-tunable, normally from `AppConfig.ready()`. `get(name)`
reads a ServerConfig override before the host setting and default. `set(name,
value, by=actor)` and `reset(name, by=actor)` validate, log the actor and send
`runtime_setting_changed` after commit; there is no process-local value cache.
Only registered names can be edited through `evennia_links.commands.CmdRuntime`
(`+runtime NAME=<JSON value>`, `+runtime/reset NAME`). Its staff lock defaults to
Builder and can be set with `LINKS_RUNTIME_STAFF_LOCK`.

`cap_contributions` in the same module is a robust collector signal. Providers
receive `character` and return disjoint provider keys, for example
`{"workshop": {"resources": 12, "money": 50}}`. `cap_raise(character, kind)` sums
nonnegative integer raises for that cap. Missing or broken providers contribute
nothing. The cap owner adds this raise to its base; providers never import it.

## Playable characters and period batches

`evennia_links.characters` is the one definition of "a player's characters"
for packages that pay or restrict players. `playable_characters(predicate=None)`
yields every character on any account's playable list once (offline ones
included), filtered by an optional `(character) -> bool` such as a host's
eligibility rule; `is_playable(character, predicate=None)` checks one character
without a sweep. `account_ids(character)` and `same_account(a, b)` back
same-account rules. Characters on no account (NPCs, props) belong to nobody.
The stored list is read directly, so sweeps don't load every account.

`web_character(user, roster_only=False)` is the character a web request acts
as. A website visitor need not be connected in-game, so a live puppet is a
preference rather than a requirement: a live puppet on the account's playable
list wins, then any other live puppet (a staffer playing an NPC) unless
`roster_only`, then the account's last puppet if it is on the list, then the
first character on the list. Anonymous users and accounts with nothing to play
resolve to `None`. Web contribs use it for their `get_character_id(user)`;
pass `roster_only=True` where the identity pays or records the character.
`web_roster(user)` is the list it chooses from.

### The website's chosen character

Evennia's website already lets an account pick a character: the account menu's
character links (`character-puppet`) store the choice in the Django session as
`"puppet"`. Web contribs resolve their character from `request.user` alone, so
on their own they can't see that choice, and the menu could name one character
while a post went out as another. Install the middleware so the choice reaches
`web_character`:

```python
# server/conf/settings.py
MIDDLEWARE += ["evennia_links.web.WebCharacterMiddleware"]  # after session + auth
TEMPLATES[0]["OPTIONS"]["context_processors"] += [
    "evennia_links.web.web_character_context",
]
```

A chosen character wins over live and last puppets for as long as it stays on
the account's playable list. Otherwise the order above applies. The choice
lasts for one request and only applies to the account that made it. The
context processor gives every template `web_character`, the character the
contribs' pages act as (use it in your menu rather than Evennia's `puppet`,
which is empty until a character is picked), and `web_roster`. Without the
middleware, nothing changes.

### Period batches

`evennia_links.periodic` serves weekly (or staff-shortened) batch scripts.
`period_key(seconds)` labels the most recently completed Monday-anchored
period (ISO weeks for the weekly default). `advance(state, period, run,
paused=False)` queues each new period once and calls `run(period, ids)`, which
pays everyone when `ids` is None and returns the ids that failed. Only those
retry, with exponential backoff (5 minutes doubling to 6 hours, 12 attempts);
a paused queue runs its periods oldest first once unpaused. Persist the
returned dict on the script. Batches must be idempotent per period.


## Room rights and ownership

Import `can` and `owner_of` from `evennia_links.rooms`. Supported actions are
`describe`, `configure`, `lock`, `admit`, `install`, and `transfer`. Unknown
actions deny. With no provider, `can` uses `room.access(actor, "control")` and
`owner_of` returns `None`: control access is not an ownership record.

Configure `LINKS_ROOM_PERMISSION = "my_game.rooms.can"` for an authoritative
`(actor, room, action) -> bool` callable, and `LINKS_ROOM_OWNER =
"my_game.rooms.owner_of"` for `(room) -> saved ObjectDB or None`. Import errors,
non-callables and provider failures deny rights or return no owner; they never
fall back to control. Staff overrides remain with the consuming command or
service, under that system's staff policy. No ownership package is imported.

`evennia_links.visibility.call_room_visibility(provider, room, viewer=None)`
supports `(room)`, `(room, viewer)` and keyword-only `viewer` callbacks. It binds
the signature before invoking once. Privacy callers must catch errors and hide
the room, including a `TypeError` raised inside a correctly bound callback.

`visibility.request_viewer(request)` resolves the selected preview character
once on the request, so map bounds or region lists do not repeat account
lookups per room. Set `staff=True` when a caller has already established a
staff bypass; it returns `None` without resolving a character. It grants no
rights on its own.

### Managed travel and remote visibility

`evennia_links.travel.travel_permission(actor, room)` consults
`LINKS_ROOM_TRAVEL`; `room_visibility(room, viewer=None)` consults
`LINKS_ROOM_VISIBILITY`. Providers return `True` or `False` for a managed room,
or `None` to retain the caller's existing rules. Missing settings return
`None`; configured provider errors or invalid results return `False`.
Social checks these seams during room search, home travel, summon/join
acceptance and remote discovery. Physical entry and floor-plan visibility
remain separate policies. The providers do not import an ownership package.

`evennia_links.transactions.atomic_objects` decorates transactional services
that mutate Evennia objects. On failure it rolls back SQL and restores cached
object fields, Attributes, tags, aliases, locks and contents, including existing
references to deleted objects. Required database listeners must run within the
decorated service; schedule cache notifications after commit. It does not undo
external effects or mutations made after the decorated service returns.

## Communication identity

`evennia_links.identity.comms_identity()` reads `EVENNIA_COMMS_IDENTITY`:

| Value | Player-facing communication |
|---|---|
| `"account"` (default) | Evennia's account names and account-addressed communication. |
| `"character"` | Characters identify players; accounts without a character speak as "Newcomer". |

Use `comms_identity()` rather than reading the setting in commands. Unknown
values raise `ImproperlyConfigured`. This setting governs OOC communication
and listings, not ownership: posts, scenes, jobs and other records retain
their character authors in both modes.

`identity.is_visitor(actor, session=None)` (also exported from
`evennia_links.guests`) is true for disposable guests in either mode. In
character mode it also recognizes a non-staff account without a puppet.
Pass the originating session in multisession games: an account can be playing
in one session and visiting character select in another. Without a session,
any active puppet makes the account a non-visitor; consumers must separately
refuse an ambiguous sender with multiple puppets. Staff means a superuser or
an account with `Builder` permission. Characters themselves are non-visitors,
except guest characters. `is_guest` still means disposable; use it for guest
deletion, confinement and reward exclusions, not for visitor communication.

Visitors may send to the welcome channel and page staff, and are omitted from
remote player listings. A visitor's existing channel subscriptions can remain;
the restriction concerns sending. A guest puppeting a character speaks under
that character's generated name. The account label is only the fallback for
an account acting without a character.

For character-mode account privacy, put `CharacterCommsAccountMixin` **first**
on both account and guest typeclasses, before `ModerationAccountMixin`,
`GuestAccountMixin` and the Evennia base class:

```python
from evennia.accounts.accounts import DefaultAccount, DefaultGuest
from evennia_links.guests import GuestAccountMixin
from evennia_links.identity import CharacterCommsAccountMixin

class Account(CharacterCommsAccountMixin, DefaultAccount):
    pass

class Guest(CharacterCommsAccountMixin, GuestAccountMixin, DefaultGuest):
    pass
```

The mixin returns `"Newcomer"` to strangers and anonymous viewers, including
when `looker=None`. Staff, the account itself and its owned characters see
the cooperative original display name, including the guest suffix.

For ordinary channels in character mode, compose the channel mixins in this
order:

```python
from evennia.comms.comms import DefaultChannel
from evennia_links.communication import CharacterCommsChannelMixin, CommunicationChannelMixin

class Channel(CharacterCommsChannelMixin, CommunicationChannelMixin, DefaultChannel):
    pass
```

`CharacterCommsChannelMixin.msg()` resolves account senders through
`identity.sending_character(sender, session=None)`. With a session, only that
session's puppet can speak; without one, the account must have exactly one
distinct puppet. Staff without a puppet must also choose a character.
Visitors may send only to the unique channel tagged `welcome` in category
`comms`, resolved by `guests.welcome_channel()`. Missing or duplicate tags
refuse visitor sends. Guests with a puppet use their character's name;
accounts without a character use the account display mixin's neutral label.
Subscriptions and listening remain per account. System messages, authorized
staff emits and relay bots (IRC, RSS, Grapevine, Discord) pass through without
selecting a puppet.

Live messages use each receiver's view of the speaker, so staff still identify
visitor accounts. Logs use `get_display_name(None)` instead of account keys:
`channel/history` and Evennia's web channel page read those same public names.
The mixin replaces stock `at_post_msg` logging; put any additional post-send
hooks before it and call `super()`. IC channels keep RP tracker's own
character resolution and eligibility policy.

Hosts using RP tracker can replace stock `CmdChannel` with
`evennia_rptracker.channel_commands.CmdICChannel` to pass the originating
session and list characters with `/who`. Without RP tracker, channel delivery,
visitor restrictions and public history still work. Install
`evennia_links.commands.CmdSessionChannel` to pass the originating session
for multisession disambiguation; it retains stock channel listings.
Stock `/who` lists accounts through their display names; use a character-aware
command to list puppets. See [RP tracker's channel integration](../../game_systems/evennia_rptracker/README.md#communication-identity).

Mode-specific mixins, commands and cmdsets declare a class attribute
`comms_identity = "character"` or `"account"`. Unmarked classes are shared
between modes. `identity.check_comms_identity()` resolves the configured
account, guest and channel typeclasses and instantiates `CMDSET_ACCOUNT`,
`CMDSET_CHARACTER`, `GUEST_ACCOUNT_CMDSET` and `GUEST_CHARACTER_CMDSET` (the
guest cmdsets are optional). It checks their commands and base-class markers
and reports all mode mismatches in one `ImproperlyConfigured` exception.
Character mode also requires the account display mixin on both account
typeclasses and `CharacterCommsChannelMixin` on the channel typeclass. A marker
alone does not supply channel identity. This prevents switching
the setting while leaving account-specific components installed.

The check is registered as Django system check `evennia_links.E001`, covering
`migrate` and `evennia test`. Evennia's server launcher does not run Django
checks, so hosts must also call it from their existing startup hook:

```python
# server/conf/at_server_startstop.py
def at_server_start():
    from evennia_links.identity import check_comms_identity
    check_comms_identity()
```

Imports of typeclasses and cmdsets happen when the check runs, after the app
registry is ready; `AppConfig.ready()` only registers the check.

The reference game demonstrates the complete character-mode composition,
including Social listings, named ignore boundaries and visitor pages, plus
Moderation's staff account contact.
Account-mode cmdsets retain Moderation's `CmdAccountPage`. Character-mode
composition replaces it with Social's character `page` at both account and
character level and a staff-only `apage`; ordinary channels must use
`CharacterCommsChannelMixin`. Switch the setting and composition together.

## Disposable guests

Added disposable guest identification, movement and inventory boundaries, seeded arrival and restricted account lifecycle. Shared playable-character and web-character helpers exclude guests.

Guest identity comes from `evennia_links.guests.is_guest`, using the actual
account typeclass and playable ownership rather than a hierarchical Guest
permission check. See the reference game for restricted command composition.

The host mixes `GuestCharacterMixin` **before** its other character mixins and
`GuestAccountMixin` before `DefaultGuest`. Tag every allowed room `wing` in
category `guest`, and exactly one room `start` in that category. Tag the one
welcoming channel `welcome` in category `comms`. `welcome_channel()` refuses
missing or ambiguous tags. Re-tag existing guest channels when adopting this
release. No room IDs are hardcoded.
Set `GUEST_CHARACTER_CMDSET` and `GUEST_ACCOUNT_CMDSET` to restricted host
cmdsets. The reference sets use Replace with priorities 100/90, disable object
and channel cmdsets, and explicitly select commands. New commands are denied
until deliberately added. Keep guest channels out of XP collection.

Movement is checked even with `move_hooks=False`. Creation fails closed when
the guest wing is absent or ambiguous. No new migrations are needed. Never use
these guards as a substitute for restricting guest commands: mutation services
and other players' transfers need their own policy too.

Because Evennia's `no_objs` also hides exits, the character mixin explicitly
supplies local stock exit traversal commands when the guest's merged cmdset sets
`no_objs` (and not `no_exits`). Other object commands remain unavailable.
Custom exit command classes require an explicit host policy.

Override `GuestAccountMixin.guest_welcome` to name the host's guest commands;
the default mentions none.

`GuestAccountMixin.create_character()` gives each guest character a readable
adjective-and-animal name such as "Wandering Heron", independent of the
unchanged `GuestN` account username. The `(guest)` display marker remains.
Names are checked case-insensitively across character typeclasses. After five
collisions the final candidate receives an unused numeric suffix (starting
at 2). Deleting the guest and its character at logout frees the name.

To replace the word lists in `evennia_links.guest_names`, set
`EVENNIA_GUEST_NAME_GENERATOR` to a zero-argument callable, or its dotted
import path, returning a nonempty string. Collision checks and numbering
also apply to custom generators. Invalid configuration raises
`ImproperlyConfigured`.


## Optional communication restrictions

`evennia_links.communication` provides `denial(actor, kind, target=None)`
and `require_communication(...)` (raises Django `PermissionDenied`). Its
`communication_requested` signal sends `actor`, `kind` and `target`; receivers
return a denial string or `None`. Any denial wins, and receiver errors fail
closed. Without a provider the seam leaves existing behavior unchanged.

`CommunicationCharacterMixin` guards stock say/whisper and direct `at_say`;
put it before DefaultCharacter and before any mixin that records speech.
`CommunicationChannelMixin` checks every sender before delivery or logging;
put it before DefaultChannel. Unattributed system messages remain available.
RPTracker's updated ICChannel already includes the channel mixin.

Moderation supplies account policy through this seam without introducing a
hard dependency from communication contribs to Moderation. New delivery routes
should check the seam before storing or sending content. Kinds currently used
are `page`, `channel`, `board`, `room`, and explicit `ooc`.

## Temporary room atmosphere and lifecycle consumers

`rooms.can(actor, room, "decorate")` is the shared temporary-atmosphere policy.
It preserves Social's `SOCIAL_ROOM_MOOD_PERMISSION` extension, then permits
owners/staff, public-scene active participants, or private-scene hosts. It
grants no installation or lasting configuration rights. Scenes is optional.
`rooms.is_live(room)` calls optional `LINKS_ROOM_LIVE(room)` and fails closed
for broken providers; the default is true. `rooms.lock_state(room)` calls
`LINKS_ROOM_LOCK(room)` inside a consumer's transaction before object locks.
The host must lock the same rows as ownership/lifecycle mutations; exceptions
abort the mutation. `owner_of(room, include_inactive=True)` is optional recovery
lookup and requires a provider accepting that keyword. Ordinary owner lookup
continues to call one positional argument. These seams have no Building import.
`owned_room_ids(character)` optionally calls `LINKS_OWNED_ROOMS(character)` for
bulk cap lookup. It returns None without a provider and an empty list on provider
errors; returned values must be saved positive integer room ids.

## Room line marks

A receiver's `msg()` override sometimes needs to know more about a room line than
its type: that it's a combat line, whose action it is and whom it's aimed at. The
sender wraps the send, and the receiver reads the marks:

```python
from evennia_links import room_lines

with room_lines.marked(kind="combat", by=[attacker], about=[defender]):
    room.msg_contents((text, {"type": "rp_combat"}))

room_lines.current().about  # inside msg(): a frozenset of object ids
```

`by` and `about` take objects or ids. Nested blocks merge. Pass a fresh `object()` as
`event` when one line goes to each session separately, so a reader can tell the copies
are one line. The marks aren't in the text, options or kwargs, so clients never see
them, and without a reader they do nothing. evennia-accessibility's `+readmode` is the
first reader.

## Test runner

Evennia 6.0's `EvenniaTestMixin` leaves one scheduled login task behind per
test, and that task's session keeps the test's accounts, rooms and objects in
memory. Its lock warnings also queue on the reactor's thread pool, which never
runs in tests. Every test's `flush_cache()` then garbage-collects a larger heap,
so a long serial run slows down with each test. Point your test settings at the
links runner to remove each test's tasks when it ends and drop the queued
writes:

```python
TEST_RUNNER = "evennia_links.testing.TestRunner"
```

Timed scripts a test starts keep their reactor timers after the test's rows
roll back, as do direct `reactor.callLater` calls, and each timer holds what it
references. The runner cancels the timers a test scheduled when the test ends,
stopping a timed script's looping call rather than just cancelling it. A test
cleanup that stops a looping call or cancels a `callLater` handle it made
itself should guard it with `if loop.running` or `if call.active()`, because
the runner may have got there first.

Timers that class-level setup starts, such as a timed script created in
`setUpTestData`, outlive every test in the class, so the runner leaves them
alone. A test class can sweep them itself with the same helpers, as a class
cleanup, which also runs if the class's setup fails:

```python
from evennia_links.testing import snapshot_timers, stop_new_timers


class SeededTests(EvenniaTest):
    @classmethod
    def setUpTestData(cls):
        cls.addClassCleanup(stop_new_timers, snapshot_timers())
        super().setUpTestData()
        ...  # create the class's shared world
```

It behaves like Evennia's own runner otherwise, and also supports
`evennia test --parallel` when Python spawns its workers rather than forking
them. Tasks and timers that existed before a test started are left alone; only
tests built on `EvenniaTestMixin` are covered.

## Guide pages

The staff-only [`links-staff`](guides/links-staff.md) page covers staff tasks, command permissions, safe changes, privacy and review queues. It stays readable by guide staff before player systems are revealed.

With [evennia-guides](../../utils/evennia_guides/README.md) installed, pages in `guides/` appear in its web guide; otherwise they are ignored. Hosts may replace a page with the same key in `GUIDES_DIRS`.

### Command input validation

Put `evennia_links.command_syntax.StrictSwitchMixin` before an Evennia command
base, including stock command replacements, and declare `switch_options`.
Unknown, ambiguous and stacked switches stop before parsing and lookups. Exact
matches and unique prefixes are case-insensitive. Use an empty tuple for a
command with no switches. `whole_number(value)` raises a readable `ValueError`
for invalid numeric input; catch it at the command boundary as a refusal.

## Optional personal notices

`evennia_links.notices` is model-free and safe before app readiness. Register
source adapters in `LINKS_NOTICE_SOURCES` and call `notify` with a stable
`NoticeEvent` and explicit `NoticeContext`. If the separately installed
`evennia-notices` app is unavailable, a source-owned fallback preserves its
pending work; the default sends only safely evaluated connected messages and
returns `fallback_pending` offline. Backend uncertainty never fans out to
fallback. See the Notices README for the atomic transfer and source receipt
protocol. Calendar supplies a production adapter; other production source queues
remain unchanged until their respective adapters are installed.

A source may define `available(context)` to say whether an inbox offers its
preferences to that authorized context (character may be None).
`source_available(source, context)` applies it and `available_sources(context)`
returns the admitted registry entries in order. A missing hook or
`available = None` means always available; only `True` admits; any other return
hides the source; a raising hook hides it and logs one generic warning. Any other
non-callable `available` is rejected when the registry resolves. The hook is
called live, never cached, so a runtime reveal toggle applies immediately.
