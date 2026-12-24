---
key: scenes
title: Scenes and logs
category: Roleplaying
order: 20
summary: Opening a scene, who gets a seat and who can read it, and finding logs afterwards.
---
A **scene** is a stretch of roleplay in one room, logged as it happens. Poses, emits and says in the room go into the log while the scene is running, along with OOC chatter, which is kept separate.

Some things that happen in the room are logged too, such as an object being used, credited to whoever caused it. They don't count as anyone's pose.

- `+scene/open <title>` starts a scene in your room, and `+scene` shows the one that's running.
- `+scene/join` takes a seat in the scene, and `+scene/leave` takes you out of it.
- `+scene/close` pauses the scene, and `+scene/resume <number>` picks it up again.
- `+log` lists recent scenes you took part in (not ones you only watched), and `+log <number>` reads any scene you can read.

## Observers and seats

Walking into a room while a scene is running makes you an **observer**. You can watch, but you aren't listed as a participant. To take part you need a **seat**: you're listed as a participant, your poses are counted, and your first pose can start the scene.

In a public scene your first pose, say or emit takes a seat, and so does `+scene/join`. OOC never takes a seat and never counts as a pose, in any scene.

A scene observer isn't listed as a participant, and their poses don't count toward the scene. This is separate from `+pot/obs`, Posing's observe mode.

## Who gets a seat and who can read

| Privacy | Who can read it | Who gets a seat |
|---|---|---|
| **Public** | Anyone | Anyone in the room who poses or joins |
| **Pose-private** | Anyone | Invited characters, the scene's creator and staff |
| **View-private** | Only invited characters, the scene's creator and staff | Invited characters, the scene's creator and staff |

`+scene/privacy` sets it, and `+scene/invite <character>` invites someone, which gives them a seat. `+scene/uninvite <character>` takes the invite back. They become an observer again; their earlier poses stay in the log, and in a view-private scene they can no longer read it. `/uninvite` works on the scene running in your room. To withdraw an invite to a paused scene, resume it in its room, uninvite, then close it.

In a private scene, anyone else's poses still show in the room and go into the log, but they stay an observer. They're told the scene is invite-only when they arrive and each time they pose, and the scene's creator is told once that they're posing without an invite.

Switching a running scene to pose-private or view-private invites its participants (including any who used `+scene/leave`). Observers stay observers. Someone listed as a participant who wasn't invited gets an invite the next time they pose. Making a scene public again gives a seat to everyone who poses, and switching back to private invites them. Participant lists and counts, in the game and on the website, show participants only.

Public and pose-private scenes appear on the website while they're running, so people can follow along, and stay there afterwards. There's no separate step to publish a log.

The same goes in the game: the recent-scene lists from `+scene` and `+log`, `+scene/info` and `+log <number>` only show you scenes you could read on the website. The person who opened a scene can read it too.

:::insight[Private means private everywhere]
A view-private scene stays off the website for anyone who wasn't invited and didn't open it, and features that point at scenes, such as a map of where play is happening, leave it out too. A privacy setting the game doesn't recognise counts as private, so a scene is never shown by mistake.
:::

## Editing the log

You can fix a typo in your own log entries with `+log/edit <entry>`. Every version is kept, `+log/history <entry>` shows them, and staff can roll back an edit. `+log/ic` and `+log/ooc` show only the IC or OOC entries.

## Scene numbers

Every scene has a number that never changes. Use it with `+scene/resume`, `+scene/info` and `+log`, and to point other people at a scene.

## How it connects

A scene's page on the website lists the lore, plots and calendar events linked to it. Private plots, unpublished lore and cancelled events stay off it. `+scene/title` and `+scene/desc` set the title and description it shows.
