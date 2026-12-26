---
key: boards
title: Bulletin boards
category: Community & help
order: 10
summary: Reading and posting on boards, subscriptions, and in-character boards.
---
Boards hold posts that stay up: announcements, notices, discussion and in-character writing. You can read and post in game or on the website.

- `+bb` lists the boards, how many posts each has and how many you haven't read.
- `+bb <board>` lists a board's posts, and `+bb <board>/<post>` reads one.
- `+bb/new` reads your next unread post, oldest first, working through your subscribed boards in order.
- `+bb/catchup <board>` marks a board read. `+bb/catchup` alone marks all your subscribed boards read. Posts that arrive later stay unread.
- `+bb/post <board>=<title>` writes a post, and `+bb/reply <board>/<post>` replies to one.
- `+bb/edit <board>/<post>` edits your own post.
- `+bb/subscribe <board>` turns on new activity alerts for your account.

Reading a post marks that post read, but not the replies listed under it. Listing a board's posts doesn't mark them read. Your own new posts count as read for you.

Boards can be named or numbered: `+bb 2/5` and `+bb General/5` work alike. Post numbers belong to each board, and replies are numbered along with the posts they answer. `+bb/unsubscribe <board>` stops the notices.

Some boards are marked **[read-only]**, such as an announcements board. Anyone can read them, but only staff post there.

## In-character boards

Boards marked **[IC]** hold in-character writing: letters, notices nailed to a door, reports. Your game may reward IC posts with XP, as it would a scene.

## Edits and history

Editing a post keeps every earlier version. Staff can archive a post, which takes it off the board without deleting it. Post numbers are never reused, so an archived post leaves a gap.

Staff can also archive a whole board. It leaves the lists and stops sending notices, and nobody can post there. Links to its posts still open. If staff restore it, your subscription and your place on it come back.

## Who can post

Guests can read the boards but can't post or reply. If staff have stopped someone communicating, for example with a mute, they can't post, reply or edit until it ends, on the website as well as in game.

## Ignored posts

If your game has Social installed, ignored authors' posts use your account's
`+ignore/boards show` preference by default. `show` displays a placeholder,
never the ignored title, author or text; `+ignore/boards hide` omits the posts.
Both settings apply to IC and OOC boards, and replies from other authors remain
visible. Without Social, board posts remain visible.

## On the website

The website lists each board's newest post and, when you're logged in, how many posts you haven't read. A board's page lists its posts by title. Opening one marks just that post read, as `+bb <board>/<post>` does, and offers the next unread post on that board. **Mark board read** does what `+bb/catchup <board>` does: everything now on the board counts as read, and later posts stay unread. After you post, reply or edit on the website you land on that post. Reading in game and on the website share one read state, so a post you've read either way isn't counted again in your login message.


In games with My Notices, subscribing starts alerts for future posts. New
activity from others updates the board's alert. Your own posts do not. You can
choose immediate, summary, or off in Notices preferences. Reading a post,
catching up a board, or seeing an ignored-post placeholder resolves that post's
part of the alert; a partly read alert stays until every covered post is read or
hidden. Clearing the alert leaves your place on the board unchanged. If one of
your followed Plot or Calendar topics also covers a Board post, you receive one
alert: immediate delivery wins over summary, and Boards wins ties. A topic
follow works even without a Board subscription. In games using standalone
alerts, Boards shows when you log in how many new posts on your subscribed
boards you haven't read yet.
