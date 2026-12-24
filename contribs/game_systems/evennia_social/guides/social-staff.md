---
key: social-staff
title: "Staff: presence, travel and rooms"
audience: staff
category: Staff
summary: What staff see in where, finger and watch, presence, teleporting, staff rooms, hangouts and moods.
---
Social is how players find each other and get together. Staff see more of it than players do, and can move people and things around. Players' side of it is on [[social]].

## Tasks and commands

- **Seeing who's where:** `+where` and the live map show staff every connected character, including unfindable ones, with a marker. `+finger <character>` adds a staff section with the account behind the character and its sessions.
- **Being unlisted:** `+unfindable on` leaves you out of `who`, `+where` and the map, as it does for players. Staff see unfindable characters with the `(unfindable)` marker. Anyone in the same room still sees you.
- **Watching:** staff see through `+unfindable` in `+watch` as `presence.is_listed` decides (not while quelled; `who` also counts an account-level Builder). `+watch/hide` hides a player from staff watchers too.
- **Travel:** `@tel <room>` takes staff anywhere, including private and secret rooms. `@tel <object>=<room>` moves a character or an object, which only staff can do.
- **Staff rooms:** rooms whose type is "staff" are left out of players' `+where`, `+hangouts`, `+summon`, `+join` and `+home`.
- **Rooms:** `+roomconfig/hangout <type>` lists a room under `+hangouts`, and `+roomconfig/smell` and `/sound` set its sensory lines. `+roomconfig/unhangout` removes the hangout designation. Staff can configure any room; players only rooms they own.
- **Mood:** `+mood <text>` sets a room's atmosphere line, and `+mood/clear` removes it. Staff can always set it. Players can in a room they own, or during a scene there: any participant in a public scene, or the host of any other.

## What players can and can't do to staff

- **Ignore:** a player's `+ignore` doesn't stop pages or summon requests from staff.
- **Watch:** a player's `+ignore` doesn't hide them from staff `+watch`; `+watch/hide` does.
- **Staff-run marker:** a game can mark staff-run characters as "(staff-run)" in `+finger`, `who` and `+where`. It shows only that a character is staff-run, never which account runs it or what its other characters are.

## Privacy

- **Unfindable is a player's choice.** You can see through it to do your job; don't tell other players where an unfindable character is.
- **Watch isn't for linking characters.** Don't use `+watch` connection times to work out which characters a player runs.
- **Accounts and alts** appear only in the staff section of `+finger`. Keep which characters share an account within staff.

## What's safe to change

Teleporting a character moves them without asking. Prefer `+summon` and `+join`, which ask first, unless there's a reason not to. A room's type, hangout and mood are ordinary room settings and safe to change.

## Review jobs

Social files no jobs.

Apply the Social migration when upgrading to 0.11.2. With the optional Inbox and `social-pages` source configured, eligible pages after the old puppet-time cutoff transfer on character selection. Older versions could count both live and offline pages under that cutoff. To prepare pending alerts quietly, use `evennia transfer_social_page_notices --character DBREF --limit 100`. A disabled or absent Inbox restores the connected standalone count. Social records which alerts have already been handled.
