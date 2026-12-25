# evennia-boards

> ⚠️ **Preview status.** This contrib is in the [evennia-contribs-staging](https://github.com/an0n-b1nary/evennia-contribs-staging) pre-upstream channel. APIs may change before submission to `evennia/evennia`.

Classic MUSH bulletin board system for [Evennia](https://www.evennia.com/) games.
Players read and post to named boards in-game (`+bb`/`+board`) and optionally via
a web interface. Login notifications alert accounts to unread posts on subscribed
boards. IC boards integrate with [evennia-xp](../evennia_xp/) for cutscene XP awards.

---

## What's included

When `evennia-notices` is installed, Boards contributes account subscriptions
to its optional `+following` and website overview. Boards remain usable without
Notices; the existing `+bb/unsubscribe` command is still available.

| Component | Purpose |
|---|---|
| `Board`, `Post`, `Subscription` models | Core board storage |
| `BoardReadMark`, `PostReadReceipt` models | One account-wide read state for game and website |
| `PostVersion(AbstractVersion)` | Append-only edit history |
| `PostCalendarLink` | Optional soft-ref bridge to calendar events |
| `CmdBoard` (`+bb` / `+board`) | Full in-game BBS command, with unread counts, `+bb/new` and `+bb/catchup`, and staff switches to create, change, archive and restore boards |
| `services.py` | Create, edit, reorder, archive and restore boards; used by the command, the website and the admin |
| Login listener | Auto-notifies subscribed accounts of unread posts on login |
| `post_created`, `board_unread_notified` signals | Hookable events |
| Website surface (`[web]`) | 12 views (board list, board, new board, edit board, archive board, restore board, archived boards, post, mark read, new post, reply, edit post), accessible forms, Bootstrap 4 templates |
| DRF API (`[web]`) | Read-only `BoardViewSet` + `PostViewSet` with cursor pagination |
| `integrations/xp.py` (`[xp]`) | Cutscene XP collector + anti-gaming sweep |

---

## Dependencies

**Hard:** `evennia>=6.0`, `evennia-links>=0.8.14` (provides `AbstractArchived`, `AbstractVersion`, `AbstractAuthoredLink`, `connect_soft_ref_cleanup`, the shared web staff predicate, and optional ignore signals)

**Optional `[web]`:** `evennia-accessibility>=0.3.1`, `djangorestframework>=3.14`, `django-filter>=23`

**Optional `[xp]`:** `evennia-xp>=0.1`

---

## Installation

**Core** (models + commands, no web or XP deps):

```
pip install -e "git+https://github.com/an0n-b1nary/evennia-contribs-staging.git#subdirectory=contribs/game_systems/evennia_boards&egg=evennia_boards"
```

**With web UI and API:**

```
pip install -e "git+...&egg=evennia_boards[web]"
```

**With XP integration:**

```
pip install -e "git+...&egg=evennia_boards[xp]"
```

---

## Quickstart

### 1. Add to INSTALLED_APPS

`evennia_boards` must appear **after** `evennia_links` and **before** your game-specific apps:

```python
INSTALLED_APPS = [
    # ...evennia core apps...
    "evennia_links",
    "evennia_boards",
    # ...your apps...
]
```

### 2. Run migrations

```
evennia migrate
```

### 3. Add the command

In `commands/default_cmdsets.py`:

```python
from evennia_boards.commands import CmdBoard

class CharacterCmdSet(CmdSet):
    def at_cmdset_creation(self):
        super().at_cmdset_creation()
        self.add(CmdBoard)
```

Account-level read and subscription commands also work from AccountCmdSet.

### 4. Create your first board

In game, as staff (`BOARDS_STAFF_LOCK`), with or without a character:

```
+bb/create General=Talk about anything
```

That makes an OOC board at the end of the list. Change it with:

| Command | Does |
|---|---|
| `+bb/name <board>=<name>` | Renames a board |
| `+bb/desc <board>=<description>` | Changes the description, or clears it when left empty |
| `+bb/type <board>=<ic or ooc>` | Changes the type; see below |
| `+bb/order <board>=<position>` | Moves the board to that number in `+bb` and renumbers the others |
| `+bb/readonly <board>=<on or off>` | Sets whether only staff can post |
| `+bb/archive <board>` | Hides a board and closes it to posts, after you confirm |
| `+bb/restore [<board>]` | Lists archived boards, or brings one back, last in the list |

With the web UI, **New board** on `/boards/` and **Edit board** on a board's
page do the same, for anyone your web staff policy (`evennia_links.is_staff_user`)
accepts. The Django admin works too, except that it sets the type only when
adding a board.

Names are unique without regard to case. A name can't be only digits or contain
`/`, `=`, `|` or unprintable characters, because `+bb` couldn't look it up.

Changing a board's type also affects its recent posts, because the weekly XP
batch reads the type when it runs. If the board has posts from the past 7 days,
the change first shows how many and asks you to confirm it.

#### Archiving

Archiving takes a board out of use without deleting it. It leaves `+bb`,
`/boards/`, the numbering, unread counts, notices and the API's lists, and nobody
can post, reply or edit there. Links to it and its posts still open, marked
archived. Its name stays taken, and its IC posts still earn XP. Restoring it
brings back its posts, subscriptions and read state. On the website, use
**Archive board** on a board's page and **Archived boards** on `/boards/`.
Deleting a board also deletes its posts, and is only possible in the Django
admin.

In code, `Board.objects` leaves out archived boards and `Board.all_objects` has
every board. `Post.create_post` raises `evennia_boards.models.BoardArchived`, a
`PermissionDenied`, on an archived one. Use `archive_board` and `restore_board`
from `evennia_boards.services`, which keep the numbers right. The API's `order`
means nothing for an archived board.

To create boards from code, such as a game's setup script, use the same service:

```python
from evennia_boards.services import create_board

create_board("Cutscenes", "In-character writing", board_type="ic")
```

### 5. Optional: web UI

Add to your game's `urls.py`:

```python
from django.urls import path, include

urlpatterns = [
    # ...
    path("", include(("evennia_boards.urls", "evennia_boards"))),
    path("api/boards/", include("evennia_boards.api.urls")),
]
```

The routes are `/boards/` (board list), `/boards/<board>/` (a board's posts),
`/boards/<board>/posts/<post>/` (one post), `/boards/<board>/mark-read/` (POST
only), the new post, reply and edit forms, and staff's `/boards/new/`,
`/boards/archived/`, `/boards/<board>/edit/`, `/boards/<board>/archive/` and
`/boards/<board>/restore/` (POST only).

---

## Settings reference

| Setting | Default | Purpose |
|---|---|---|
| `BOARDS_STAFF_LOCK` | `"cmd:perm(Builder)"` | Lock expression for in-game staff-only board actions |
| `BOARDS_CALENDAR_APP_LABEL` | `None` | App label to enable `PostCalendarLink` soft-ref cascade cleanup |
| `BOARDS_ANTIGAMING_REPORTER` | `None` | Dotted path to `callable(title, description)` for staff ticket creation on XP flag |

---

## XP integration

Requires `evennia-xp` and registration in settings:

```python
XP_COLLECTORS += [
    ("cutscene", "evennia_boards.integrations.xp.collect_cutscene_posts"),
]
XP_ANTIGAMING_SWEEPS += [
    "evennia_boards.integrations.xp.sweep_cutscene_spam",
]
```

Posts on IC-type boards earn 1 XP each (scaled by the active arc multiplier).
The sweep flags authors who post ≥ 3 IC posts within any 24-hour window. Flagged
posts are excluded from awards until staff review and clear the flag.

To forward flags to a staff ticket system, use evennia-jobs' shipped reporter (each
flag becomes a staff-only `+discuss` ticket):

```python
BOARDS_ANTIGAMING_REPORTER = "evennia_jobs.integrations.staff_review.file_review_job"
```

Any other callable taking `(title: str, description: str)` works too.

---

## Calendar soft-ref cleanup

When `BOARDS_CALENDAR_APP_LABEL` is set and that app is in `INSTALLED_APPS`,
`BoardsConfig.ready()` registers a cascade cleanup hook so that deleting a
calendar event also deletes all `PostCalendarLink` rows pointing to it:

```python
BOARDS_CALENDAR_APP_LABEL = "evennia_calendar"  # the app_label of your calendar model
```

---

## Subscription alerts

With Boards and Links installed, accounts see one login message with unread
counts for their subscribed boards. It counts posts that are new since the
message's checkpoint and still unread under the shared read state (see
[Read state](#read-state)): a post read in game or on the website is not counted,
and when nothing is left no message is sent. Reading never moves the checkpoint.
The login signal is wired automatically. A subscription belongs to the account
across characters and sessions.

To use the shared Inbox, install `evennia-notices>=0.1.8`, migrate, and add
Boards to the host's `LINKS_NOTICE_SOURCES`:

```python
LINKS_NOTICE_SOURCES["boards"] = "evennia_boards.integrations.notices.BoardNoticeSource"
```

The default is a quiet Inbox alert and a short login summary. Players can choose
immediate or off in Notices preferences. A newly eligible post renews the board's
alert. Posts by the account's own characters do not create or renew an alert.
Each alert shows the public board name and a link or `+bb` navigation. Reading a
post, catching up a board, or seeing an ignored-post placeholder resolves only
that post's part of the alert; the alert remains until every covered post is
read or hidden. Clearing the alert leaves board read marks, receipts and unread
counts alone. Board posts that also qualify through a followed Plot or Calendar
topic produce one account alert: immediate delivery wins over summary, and
Boards wins ties. A topic follow still works without a Board subscription. The
strict Links notice policy uses the Social provider when installed.

Existing subscriptions import their eligible outstanding activity quietly, using
their last-notified timestamp. A null timestamp considers all active posts.
New subscriptions start Inbox activity with posts added after subscribing.
Pre-upgrade posts without a live author have ambiguous provenance and remain
available through Boards history and its standalone presentation. Use
`Post.create_post(author=None, ...)` to record genuine system provenance.

Disabling, uninstalling, or leaving Inbox unconfigured uses the standalone
login message for future activity. Acknowledged ranges stay consumed through
those changes. A backend or configuration failure leaves work available for an
Inbox retry. A connected disposable guest uses ephemeral session delivery.


---

## Board types

| Type | Value | XP-eligible |
|---|---|---|
| OOC | `"ooc"` | No |
| IC (cutscene) | `"ic"` | Yes (with `[xp]` integration) |

---

## Signals

```python
from evennia_boards.signals import post_created, board_unread_notified

# post_created(sender=Post, post=Post, board=Board)
post_created.connect(my_handler)

# Standalone delivery: one signal per board in an attempted login message.
# sender=Subscription, account=AccountDB, board=Board, unread_count=int
# unread_count counts posts new since the checkpoint that are still unread.
board_unread_notified.connect(my_handler)
```

## Theming

Every colour in this contrib's stylesheet is a shared `--evennia-color-*`
token with its usual colour as the fallback, so the pages look the same
until your game sets one. Set them on `:root` in your own stylesheet to
retheme these pages along with the other contribs'. The token list and an
example are in [evennia-accessibility's README](../../utils/evennia_accessibility/README.md#theme-tokens).

## Guide pages

The staff-only [`boards-staff`](guides/boards-staff.md) page covers staff tasks, command permissions, safe changes, privacy and review queues. It stays readable by guide staff before player systems are revealed.

The `guides/` directory holds player and staff guide pages for
[evennia-guides](../../utils/evennia_guides/README.md): `boards`. They explain
the system to players in general terms, without exact numbers, and link only to
pages this contrib or its required dependencies ship. With evennia-guides
installed they appear on its web guide; without it they're ignored. To restate
one for your game, add a page with the same key to `GUIDES_DIRS`.

---

## License

BSD 3-Clause. See [LICENSE](LICENSE).


### Read state

Game commands and the website share one account-wide read state:

- `BoardReadMark(account, board, post_number)` is a high-water mark: every post
  at or below it counts as read. Only `+bb/catchup` and the website's Mark board
  read raise it, to the newest active post; page views never change it. Marks
  recorded by full website board views before 0.6.5 are kept.
- `PostReadReceipt(account, post, reason)` records single posts read above the
  mark at read time: `opened` for a post read with `+bb/new`,
  `+bb <board>/<post>` or the website's post page, and `ignored` for a post hidden or shown as a placeholder
  under the ignore policy. `ignored` wins: an ignore write upgrades an `opened`
  row and an `opened` write never changes an existing row. Rows already at or
  below a later-raised mark stay and are harmless.
- A new post is recorded as read for the account that wrote it: the puppeting
  account in game, the logged-in account on the website, otherwise the
  character's `db.account`. A staff member puppeting someone else's character
  marks it read for the staff account, and a shared character only for the
  account that posted. `Post.create_post(..., author_account=...)` names the
  account explicitly; this is not retroactive for posts that predate it.
- `evennia_boards.presentation.unread_posts` (and `unread_post_count`) is the one
  unread predicate: an active post is unread when it is visible under the
  reader's current policy, above the mark and has no receipt. `+bb`, `+bb/new`,
  the website board index, board page, post page and Mark board read button, and
  the standalone login message all use it. `unread_on_board` applies it to one
  board in `+bb <board>` order.
- Website unread counts use the logged-in account, so they match in-game reading
  whether or not the player is connected.
- Listing a board's titles with `+bb <board>` marks nothing read, apart from
  shown placeholders. Reading a post doesn't mark the replies listed under it.
- The website board page lists titles and marks nothing read apart from shown
  placeholders. The post page marks that post read, as `+bb <board>/<post>`
  does, and links to the next unread post on the board. Mark board read (a POST
  form, shown while the board has unread posts) does what `+bb/catchup <board>`
  does. Anonymous visitors can read both pages and create no read state.
- Subscription discovery excludes `ignored` receipts and exact per-generation
  posts already handled by a winning Inbox source or resolved as read/hidden.
  When Notices is installed, changing the shared read state resolves only the
  matching post's Inbox activity for that account. Clearing an Inbox alert
  still leaves board marks, receipts and unread counts alone.

The read state is separate from subscription `last_notified_at`, which is only
the login alert checkpoint.

### Optional ignore filtering

When `evennia-social` is installed, Boards uses its shared ignore service for
both IC and OOC posts. The account preference `+ignore/boards show` (the
default) displays `[A post by an ignored player.]`; `+ignore/boards hide`
omits those posts. `show` never reveals ignored title, author, or content.
Replies by other authors remain visible, with `[reply to a hidden post]` in
place of a filtered parent reference. Staff senders and readers bypass the
filter. Without Social, all posts remain visible.

Sparse `PostReadReceipt` rows with reason `ignored` keep hidden posts and
displayed placeholders out of later unread counts without becoming presentation
filters. Existing activity-alert checkpoints and read marks are not moved by an
ignore change. `evennia_boards.presentation.unread_post_count(viewer, posts)`
subtracts current hides, the board mark and exact receipts while preserving
unrelated visible unread posts.

## Disposable guests

Refuse guest posts and replies before creating shared board content.

Guest identity comes from `evennia_links.guests.is_guest`, using the actual
account typeclass and playable ownership rather than a hierarchical Guest
permission check. See the reference game for restricted command composition.
