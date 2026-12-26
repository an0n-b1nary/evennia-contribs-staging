# Changelog — evennia-boards

All notable changes to `evennia-boards` will be documented here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.8.0] - 2026-12-25

- Staff can archive a board with `+bb/archive <board>`, which asks for a
  confirmation token, or with Archive board on its web page. It leaves `+bb`,
  the website's board list, the numbering, unread counts, login messages, Inbox
  alerts, `+following` and the API's lists. Nobody can post, reply or edit there,
  staff included.
- `+bb/restore` lists the archived boards and `+bb/restore <board>` brings one
  back, last in the list. The website has a staff list, Archived boards
  (`evennia_boards:board-archived`, `board-archive` and `board-restore`).
- Links to an archived board and its posts still open, marked archived, as do
  `+bb <name>` and `+bb <name>/<post>`. Its posts, subscriptions and read state
  are kept, and posts that were unread are unread again after a restore.
- An archived board's name stays taken. Posts already on an archived IC board
  still earn XP.
- Deleting a board, and its posts with it, is still done in the Django admin. An
  archived board opens read-only there.
- Migration `0008_board_archive` adds the archive columns. Existing boards stay
  in use.
- For integrators: `Board.objects` now leaves out archived boards. Use
  `Board.all_objects` for every board. New `archive_board` and `restore_board`
  in `evennia_boards.services`, and `Post.edit`. `Post.create_post`,
  `Post.edit` and new subscriptions raise `BoardArchived`, a
  `PermissionDenied`, on an archived board. The API has new fields `is_archived`
  on boards and `board_is_archived` on posts.
- With `evennia-notices`, use 0.1.8 or later. Earlier versions lose a topic alert
  that was still waiting when its board was archived.
- Fix (#422): `+bb` matches accented names in any case on SQLite, so `+bb élan`
  finds "Élan".
- Fix: `+bb/archive <board>/<post>` works without a character.

## [0.7.0] - 2026-12-24

- Staff can create and change boards in game: `+bb/create <name>=<description>`,
  and `+bb/name`, `/desc`, `/type`, `/order` and `/readonly` with
  `<board>=<value>`. They use `BOARDS_STAFF_LOCK` and need no character.
- The website has New board on the boards page and Edit board on each board's
  page, for web staff (`evennia_boards:board-create` and `board-edit`).
- Changing a board's type also affects its posts from the past 7 days, because
  the XP batch reads the type when it runs. When there are any, `+bb/type` and
  the website show how many and ask you to confirm.
- Board names are now unique without regard to case, and can't be only digits or
  contain `/`, `=`, `|` or unprintable characters. Boards that already have such
  a name keep it until they're renamed.
- `Board.order` is now stored as the board's number in `+bb`, 1 to N, after any
  change. Boards that shared an order keep the numbers they showed.
- The Django admin saves boards the same way. It shows the number in `+bb`
  instead of the raw order, and sets the type only when adding a board.
- For integrators: new `evennia_boards.services`. Create boards in code with
  `create_board` rather than `Board.objects.create`.
- The abbreviations `+bb/n`, `/c`, `/r` and `/re` are now ambiguous and refused.
  Use `/new`, `/catchup` and `/reply`, or longer abbreviations.
- Fix: a post or reply saved after its board became read-only was still posted.
  It is now refused and the text is sent back to its writer.
- Fix: `+bb ²`, `+bb <board>/²` and numbers thousands of digits long raised an
  error.
- Fix: the API lists boards that share an order in `+bb` order.

## [0.6.6] - 2026-12-18

- Resolve each covered Board Inbox alert when its post is read or hidden, while
  keeping partially read board alerts active and leaving subscription read
  checkpoints unchanged.
- Deduplicate linked Board post alerts against Topics per account. Immediate
  delivery wins over summary; Boards wins ties. Topic follows still work without
  a Board subscription.
- Add per-subscription-generation handled-post markers so completed source
  decisions do not reappear in standalone counts or later Inbox discovery.

## [0.6.5] - 2026-12-18

- The website reads one post at a time. A board's page lists post numbers,
  titles, authors, dates and Unread badges in `+bb <board>` order, without
  content, and viewing it marks nothing read apart from shown placeholders. It
  no longer raises the board's read mark; marks recorded before this release
  are kept.
- New post page (`evennia_boards:post-detail`, `/boards/<board>/posts/<post>/`)
  shows one post with its reply headers, like `+bb <board>/<post>`. Opening it
  marks that post read. Reply and Edit moved here. It links to the next unread
  post on the board.
- Mark board read button (`evennia_boards:board-mark-read`, POST only) does what
  `+bb/catchup <board>` does. It shows only when the board has unread posts. A
  logged-out visitor is sent to the host's `LOGIN_URL`.
- Only a GET records read state; a HEAD request marks nothing read.
- Unread badges sit inside the post links, and the index's board links name
  their unread count, so screen readers hear "Unread". The post page's date is
  always UTC, whatever the active time zone.
- Posting, replying and editing on the website go to the post's page with a
  confirmation message.
- Board index: one Last post cell (title, author, date) linking to the post
  page; IC/OOC and Read-only badges replace the Type column; empty boards show no
  author or read state and say how to post (only staff, on read-only boards);
  "N unread", and nothing at zero.
- Breadcrumbs render inside the page content, with one way back, and player and
  staff actions sit in separate groups, to the right of the heading on wide
  screens and under it below 640px. On read-only boards staff get New Post
  and Reply in the staff group. Post, reply and edit forms use
  evennia-accessibility's shared form partials.
- For integrators: `commit_rendered_state` no longer takes `board_id` or
  `high_water`; `PolicyContext.commit_read` is replaced by `open_thread` and
  `commit_thread`; new `unread_on_board`. Only `catch_up` raises a
  `BoardReadMark`.

## [0.6.4] - 2026-12-17

- Add `+bb/new`, which reads your next unread post, oldest first, across your
  subscribed boards in `+bb` order, and says how many unread posts remain.
- Add `+bb/catchup <board>` (any board) and `+bb/catchup` (all subscribed boards)
  to mark everything now on a board read. Later posts stay unread.
- `+bb` shows each board's unread count, in the screen-reader layout too.
- Game commands and the website share one account-wide read state: a
  `BoardReadMark` per board, replacing the `boards_web_read` Attribute, plus
  per-post read receipts. Website counts use the logged-in account.
- Rename `PostReadSuppression` to `PostReadReceipt` with an `opened` or `ignored`
  reason. Only `ignored` receipts affect Inbox discovery; reading never changes
  Inbox alerts or login checkpoints.
- New posts and replies are marked read for their author's account.
- The standalone login message counts only posts that are still unread.
- See MIGRATION_NOTES.md "Read state (0.6.4)" for the data migration.

## [0.6.3] - 2026-12-13

- Add the optional Following overview integration for exact account or character subscriptions.


## [0.6.2] - 2026-12-11

- Recheck directly linked posts for topic follows using existing Board visibility.

## 0.6.1 — 2026-11-18

- Added optional account-owned Inbox alerts for subscribed boards and preserved the
  aggregated login message for standalone hosts.
- Posts by the subscribing account's own characters do not raise Inbox alerts.
- Preserved Boards read markers, ignore receipts, subscriptions and history on
  upgrade. New subscriptions start their Inbox activity at enrollment.

## 0.6.0 — 2026-11-06

- Apply optional Social ignore preferences across command, web, API, unread,
  homepage and linked Plots post appearances. Add sparse durable unread
  suppression receipts without changing existing alert or web-read markers.
- Preserve editor buffers and their save context across reloads and restarts.
- Reject unknown, ambiguous and stacked switches before command lookups or changes, including stock command replacements.

## 0.5.5 — 2026-10-20

- Add the staff-only `boards-staff` guide: tasks and command permissions, safe changes, privacy and review queues. Package it for discovery by evennia-guides.

## 0.5.4 — 2026-10-18

- Guide pages: `boards` now covers read-only boards, unsubscribing, reply numbering, and who can't post (guests, and anyone under a communication restriction).
- README: boards are created in the Django admin. The quickstart documented a `+bb/create` command that doesn't exist.

## 0.5.3 — 2026-10-13

- Apply shared communication restrictions before posts, replies and edits,
  including an editor opened before a mute and website form submissions.

## 0.5.2 — 2026-10-12

- Refuse guest posts and replies before creating shared board content.

## [0.5.1] - 2026-10-10

- **Added:** a player guide page for evennia-guides, `boards` (reading, posting,
  subscriptions and IC boards), in `guides/` and the package data. It describes
  the system in general terms, without exact numbers, and links only to pages
  this contrib or its required dependencies ship. Without evennia-guides it's
  ignored.

## [0.5.0] - 2026-10-10

- **Added:** every colour in the stylesheet is a shared `--evennia-color-*` theme
  token with its previous colour as the fallback, so a host stylesheet that
  sets the tokens on `:root` rethemes this contrib's pages along with the
  others. Nothing changes until a host sets one. The token list is in
  evennia-accessibility's README.

## [0.4.0] - 2026-10-10

- **Added:** every authoring form names the character it writes as ("Posting as
  **Name**") above its submit button, and the button is described by that text for
  screen readers, so a player with several characters can't post as the wrong
  one unnoticed. Authoring views put `acting_character` in the template context;
  the label is `evennia_accessibility/_acting_as.html`. Requires
  evennia-accessibility 0.3.1 for the `[web]` extra.
- A character picked on the website (Evennia's own puppet link) now applies to
  every page and write here when the game installs evennia-links 0.8.1's
  `WebCharacterMiddleware`. No change is needed in this package.

## [0.3.4] - 2026-10-09

- **Fixed:** the website now resolves the acting character from the account's
  playable characters through `evennia_links.characters.web_character`, so a
  visitor who is not connected in-game still acts as their character. Before, only
  a live puppet counted: pages and writes that need a character treated the
  visitor as having none ("A puppeted character is required") unless the account
  was also in the game. Requires evennia-links 0.8.

## [0.3.3] - 2026-10-07

- **Docs:** `BOARDS_ANTIGAMING_REPORTER` examples (README and
  `integrations/xp.py`) now use evennia-jobs' shipped reporter,
  `evennia_jobs.integrations.staff_review.file_review_job`, instead of a
  placeholder path. No code change.

## [0.3.2] - 2026-10-02

- **Fixed:** command helpers import the public accessibility export so the installed
  partner's screen-reader preference is honored; the absent-partner fallback remains.

## [0.3.1] - 2026-10-02

- Stack labelled table rows below 640px while retaining table semantics and desktop columns.

## [0.3.0] — 2026-10-02

- **Fixed:** the login listener emits `board_unread_notified` once per subscribed
  board with new posts, with account, board and unread count.
- **Changed:** the board index shows latest post, author and per-account web unread
  counts. Read markers persist after successful full-board renders, independently
  of subscription notification timestamps; archived posts are excluded.

## [0.2.0] — 2026-10-02

- **Fixed:** long post titles truncate in the flexible title area while the
  author/date byline and Reply/Edit controls remain readable and non-shrinking.

- **Changed:** web templates use the self-contained namespaced stylesheet and
  table, metadata, and empty-state conventions.

- **Changed:** HTTP staff checks now use ``evennia_links.is_staff_user`` and
  the web-wide ``EVENNIA_WEB_STAFF_LOCK`` policy.
- **Fixed:** the board list page raised `TemplateSyntaxError` on every request.
  `BoardListView` attached the per-board post count as `board._post_count`, and
  Django's template engine refuses to resolve any variable whose name begins with
  an underscore. Renamed to `board.post_count`. No view test caught this because
  building a view's context compiles no template; a template compile sweep
  (`scripts/check_templates.py`) now runs in pre-commit and CI.

- **Added:** `TestWebPagesRender` — every board page (list, detail, new post, reply,
  edit) is now rendered for real via `response.render()`, with the test module doubling
  as a test URLconf. The template compile sweep added alongside the fix above is a
  floor, not a substitute: compiling a template resolves no `{% extends %}` or
  `{% include %}` target and reverses no URL.

---

## [0.1.1] — 2026-07-05 — fix README label example

- `BOARDS_CALENDAR_APP_LABEL` README example corrected from `"calendar"` to
  `"evennia_calendar"` to match `evennia_calendar`'s real Django app-label.
  The code default (`None`) was never wrong; only the documentation example
  referenced a non-resolving bare label.

---

## [0.1.0] — 2026-06-07 — initial extraction

Initial extraction. All features drawn from a production MUSH installation.

### Added

**Models**
- `Board` — named bulletin board with OOC/IC type, ordering, and read-only flag
- `Post(AbstractArchived)` — per-board auto-numbered threaded posts; `xp_flagged` / `xp_flag_reason` for anti-gaming sweep
- `Subscription` — account-level board subscriptions with `last_notified_at` timestamp
- `PostVersion(AbstractVersion)` — append-only edit history
- `PostCalendarLink(AbstractAuthoredLink)` — optional integer soft-ref bridge to calendar events

**Commands**
- `CmdBoard` (`+bb` / `+board`) — list boards, read posts, post, reply, subscribe, unsubscribe, archive (staff), set staff lock

**Web**
- Board list, board detail, post-create, post-reply, post-edit CBVs with `BoardsAuthoringMixin`
- REST API (read-only): `BoardViewSet`, `PostViewSet` with cursor pagination and explicit DRF auth

**Integrations**
- `integrations/xp.py` — cutscene collector + anti-gaming sweep for evennia-xp (optional)
- `BOARDS_ANTIGAMING_REPORTER` seam — dotted-path callable for staff ticket creation without importing a jobs app

**Signals**
- `post_created` — fires after `Post.create_post()`
- `board_unread_notified` — fires after login notification sweep

**Login listener**
- `SIGNAL_ACCOUNT_POST_LOGIN` → `_notify_board_subscriptions` — auto-wired in `BoardsConfig.ready()`; no game-side code required

**Settings seams**
- `BOARDS_STAFF_LOCK` (default `cmd:perm(Builder)`)
- `BOARDS_CALENDAR_APP_LABEL` — activates `PostCalendarLink` soft-ref cleanup hook
- `BOARDS_ANTIGAMING_REPORTER` — dotted path to the staff reporting callable
