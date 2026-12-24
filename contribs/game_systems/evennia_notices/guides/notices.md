---
key: notices
title: Personal notices
category: Communication
summary: Read alerts, choose source preferences and resolve pending decisions.
order: 40
---

Your inbox keeps account notices and notices for the one character you are
currently playing or have explicitly selected on the website. It never uses
another simultaneous session's character to grant access. Staff cannot read
someone else's inbox. Disposable guests receive connected messages only.

Use `+notices` for unread alerts and outstanding decisions, `+notices/read <notice>`
to acknowledge an alert, `+notices/clear <notice>` to dismiss it, and
`+notices/history` for retained history. The website's **My Notices** has the
same state. Opening a page does not mark it read; use **Mark read**.

At login and when you start playing a character, a short digest counts unread
notices by source and lists outstanding decisions separately, including offers
you have already marked read. Use `+notices` for the notice details and actions.

Reading or clearing an alert does not mark its Board post read or change your
Board unread count. Separately, reading a Board post covered by an alert
resolves that alert for your account. This includes opening the post in game or
on the website, catching up its board, or seeing a hidden-post placeholder; a
multi-post alert stays until all of its posts are read or hidden. If you clear
the Inbox alert instead, your Board read state stays as it was. Reading an
alert also does not read a conversation, accept an invitation, or resolve a
decision. Only a currently outstanding sought lottery selection or waitlist
offer prevents clearing. Follow its source instructions to confirm or decline;
expiry or cancellation removes it from pending decisions automatically.
Ordinary invitations remain dismissible.

`+notices/settings` shows account-wide source choices. Set one with
`+notices/set <source>=summary`, `=immediate` or `=off`. Routine alerts default to
quiet summary storage. Immediate stores them and sends an eligible connected
session a hint. Off suppresses new routine activity. Decisions always persist:
their default is immediate, and explicit off or summary keeps them in summaries.
Changing preferences neither replays old activity nor changes source read state.
The list shows only the sources your game offers you right now. A choice you made
earlier is kept and applies again if that source returns.

Every count, summary and rendered notice rechecks current source visibility,
validity and ignore boundaries. Missing context or unavailable sources expose
neither names nor counts and remain retryable. Hidden or invalid content leaves
the active inbox. Social treats notices as OOC contact: hidden/full boundaries,
legacy full boundaries and posts exceptions suppress their activity completely.
Staff sender/viewer bypass follows Social's existing rules.

When the game offers the Social pages source, offline page alerts belong to the character that received them. Use `page/last` on that character to see the original page. Reading or clearing an alert leaves the page in Social history. Set its delivery preference with the source name `social-pages`.

Older routine activity may combine within one source. Combined notices keep
their separate read state and show only activity you may currently see. Read,
cleared and replaced history is normally removed after 30 days from its first
acknowledgement or replacement. Unread alerts and pending decisions survive. Retrying old
activity never recreates a notice you already dismissed.

## Follow a topic

Use `+follow <tag>` for a major or canonical tag. Follow Lore linked to a
region with `+follow region/<name>`. Use `+follow/list` to see your character's
private list and `+follow/stop <name>` to remove a subscription. New events
qualify after subscribing. Manage the Topics delivery mode in `+notices/settings`.
A matching visible theme in `+finger/themes` offers a shortcut to the same
subscription command.

## Following overview

Use `+following` or **My Notices → Following** to see account-wide Board
subscriptions and subscriptions for the one playable character selected on the
website or controlled by the command session. With no selected playable
character, the overview still shows account subscriptions. It never switches to
another puppet to fill in character rows.

Each saved row has its own stop action. In game, copy its reference into
`+following/stop <reference>`; on the website, use the matching **Stop
following** button. Plot ownership also appears as an automatic row and ends
when the owner role ends. It does not add an explicit follow and cannot be
stopped from the overview.

Stopping a saved topic removes only that character's Topic subscription. It is
separate from the account-wide delivery setting in `+notices/settings`, and
does not remove source history or change read state. Add Board subscriptions
with `+bb/subscribe`, Plot subscriptions with `+plot/follow`, and Topics with
`+follow`.
