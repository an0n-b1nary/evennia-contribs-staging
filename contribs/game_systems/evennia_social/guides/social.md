---
key: social
title: Finding people and getting together
category: Roleplaying
order: 30
summary: Where people are, watching for friends to connect, profiles, pages, ignoring someone, and moving to each other by consent.
---
These commands help you find people to play with, talk to them out of character, and get to the same place.

- `+where` shows who's connected and where they are. `+hangouts` lists [[glossary-hangout|hangouts]], busiest first.
- `+watch <character>` tells you when that character connects or disconnects, and bare `+watch` lists who you watch.
- `+finger <character>` shows someone's profile, and `+finger/set` fills in yours.
- `page <character>=<message>` sends a private OOC message, and `page <message>` replies to the last person who paged you.
- `+join <character>` asks to go to someone, and `+summon <character>` asks them to come to you.
- `ooc <message>` speaks out of character to the room.

## Being found

Some players would rather not be findable from across the game. `+unfindable on` leaves your character out of `who`, `+where`, the hangout counts, and any map of who's where or of where roleplay is happening. Anyone in the same room sees you as usual. Staff can still see where you are. `+unfindable off` undoes it. The setting is per character.

`+where/ic` and `+where/ooc` narrow the list to in-character or out-of-character rooms.

## Watching for friends

`+watch <character>` adds someone to your watch list, and `+watch/remove <character>` takes them off. Bare `+watch` lists the characters you watch and which of them are online. While you're playing, you're told when one of them connects (starts being played) or disconnects (stops being played by anyone). Nothing is saved for later: if you aren't playing at that moment, you don't hear about it. A second session on the same character, or logging in without choosing a character, doesn't count as connecting.

Watching follows `who`: someone who's `+unfindable` shows as offline unless you could see them in `who`. Ignoring someone also keeps your connections out of their `+watch`, and theirs out of yours.

`+watch/hide on` makes you show as offline to everyone who watches you, and `+watch/hide off` undoes it. `+watch/hide next` hides just the connection after this one, from when it starts until its last session ends; later connections go back to your on or off setting. Switching your last session to another character, or to an NPC, ends a connection, and so ends a one-time hide. `+watch/hide off` also cancels a pending `next` and ends a one-time hide straight away. Changing these settings never alerts anyone. Bare `+watch/hide` shows your settings. Your watch list and settings are per character, and they don't change `who`.

Watch reports connections only. If your characters often connect at the same moment, watchers could link them. `/hide` keeps your connections out of `+watch`. `who` still shows you unless you're `+unfindable`, which hides you from both.

## Moving to each other

`+join` and `+summon` only send a request. Nobody moves until the other person accepts it with `+join/accept` or `+summon/accept`, and they're free to decline. `+join/pending` and `+summon/pending` show requests waiting on you.

Accepting works even in a room closed to teleporting, because accepting is the consent that counts. It doesn't get anyone into a home or other place they aren't allowed to enter, though.

:::insight[Nobody is moved without saying yes]
A request is all you can send. Whoever would be moved, or would receive a visitor, gets the final say, so nobody can be pulled out of a scene or have one dropped on them.
:::

`+home` takes you to your home room, or to the OOC area if you haven't set one, and `+ooc` takes you straight to the OOC area. `+home/set` makes a room you control your home. `@tel <room>` takes you to a public room you've visited before, or one you control. Your game may open more rooms to it.

## Pages

A page can go to several people at once: `page <name>,<name>=<message>`. `page/last` shows the pages you've received, and `page/recall` shows those you've sent as well. Pages belong to the character, so they never reveal your other characters.

If your game uses Personal notices, you can see offline page alerts for the character you are playing. Use `page/last` to read the original pages. Clearing an alert leaves your pages in history. Change delivery with `+notices/set social-pages=summary`, `=immediate` or `=off`. Games without the Inbox show the unread page count when you begin playing.

## Profiles

`+finger` shows a character's profile: identity fields such as pronouns and role, a quote, roleplay preferences, a short bio (`+finger/edit`), and a few fields of your own (`+finger/custom`). `+finger/follow <theme>` lists themes you'd like to play, so others can find you through them, and `+finger/public <theme>` chooses whether others see each one.

## Ignoring someone

`+ignore <character>` hides that character's room posts behind placeholders and blocks contact. `/full <character>` covers the whole player, including alts; it can reveal alts through filtering, so use it for boundaries, never to discover who plays whom. `/except <character>` shows posts while still blocking contact. Character entries override full entries. IC channels show excepted characters' posts; OOC channel lines from an ignored player stay filtered even for exceptions. `/remove <character>` removes only the entry you made under that name; a covering full entry can still apply. `/clear` removes everything, including earlier full ignores with no recorded name. Bare `+ignore` lists only your entries. Staff messages always get through, and staff readers see every board post and channel line.

`+ignore/channels hide|show` controls ignored live lines on both IC and OOC channels. `show` (the default) displays `[<channel>] An ignored player said something.` without the content or sender names; `hide` suppresses the line entirely. `+ignore/boards hide|show` separately controls ignored posts on both IC and OOC boards: `show` uses a placeholder, and `hide` omits the post. Both settings are shared by your account and work without a selected character. Here, `show` means a placeholder, never revealing ignored content.

Channel history is an exception: the `channel/history` command and website channel logs bypass the live filter and can show ignored content with either setting.

## Rooms

`+mood` shows a short line under a room's description about how it feels right now: "Crowded and loud", say. The room's owner and staff can set it, and so can participants in a public scene running there. In a private scene, only the person who started it can.

A room's owner can also add a lasting smell or sound with `+roomconfig/smell` and `+roomconfig/sound`, and mark the room as a hangout with `+roomconfig/hangout <type>`. `+roomconfig/unhangout` removes that designation.

## Visiting as a guest

Guests can page staff but not other players. `+ooc` and `+home` take a guest back to their own lounge. Guests are marked as guests when others list who's connected, and they can't use `+watch` or be watched.
