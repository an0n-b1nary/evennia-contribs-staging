---
key: map
title: The map
category: The world
order: 40
summary: The in-game map, the website's maps, and what the live map shows.
---
The world is laid out on a grid, and the map grows as rooms are built. Each room has a place on the grid, and the map draws it with its terrain. An underground layer or a city interior is a separate map, called a **plane**.

- `+map` shows the map around you in game.
- The website's **Map** page lists every plane. Each plane has a plain map that works for anyone and a **live map** for players who are logged in.

## The live map

The live map keeps itself up to date while you have it open, without moving the map or closing the room you're looking at. Point at a room to see its name, terrain and region, plus short notes on anything going on:

- **Live scene:** a scene is being played there.
- **RP happening now:** at least two characters have been roleplaying there in the last little while. It appears once both have posed a couple of times.
- **Event soon:** an event is coming up there.
- **Lore here:** there's lore tied to the room.
- **"3 here":** characters in the room right now.
- **"2 here · 5 inside":** on a door into a building or another place inside, also how many people are inside it ("5 inside" when the room itself is empty). People inside are counted, never named.
- **RP happening now inside, via Consulate Lobby**, **Live scene inside, via …** and **Event soon inside, via …:** something is going on inside the place a door leads into, named after the room that door opens onto.
- **A hangout type**, such as Bar or Market: the room is marked as a place to find people.

Click a room to open its panel: a short description, who's there, scenes happening now, recent logs and upcoming events, with links to each and to the room's region. Depending on what your game runs, the panel can also show:

- **Lore** tied to the room's region: what your character already knows, linked, and what it hasn't learned yet, listed but locked.
- **Plots** that have had a scene in the room.
- **Gathering:** what gathering in the room's terrain can turn up.

On a wide screen the panel sits beside the map; on a phone it slides up from the bottom. Close it with its × button or Escape. Rooms on other planes are reached through **portals**, marked with an arrow. A portal room opens its panel like any other room, scenes and events included, and the panel has a **Go to** link for each place it leads, which opens that plane's live map. Pointing at a portal shows where it leads: "Consulate Hall · Consulate Lobby (in)". A portal room's panel also shows what's going on inside each place its doors lead into, in an "Inside, via …" section: how many people are there (never who), live scenes and upcoming events, and a link to that place's map.

The layer buttons in the map's top corner turn extra markers on and off. The **Activity** key in the bottom corner, above the terrain key, says what each one that is on means; on a phone, a short window or a map with many floors, tap a key's heading to open it.

- **Active now** (on to start with) puts a glow around rooms with a live scene or roleplay happening now, in the room or inside a place its door leads into. The glow is stronger when more people are there. Only a live scene in the room itself gives it a highlighted border.
- **Recent activity** (off to start with) puts a circle on rooms where roleplay has happened lately: the bigger the circle, the more hours of it. In games that don't track roleplay, the circle counts the scenes logged there instead.
- **Lore pins** and **Hangouts** mark rooms with lore and rooms marked as places to find people.

The **Room list** button under the map lists every room you can see, grouped by region. Each entry opens the same panel as clicking the map, so you can use the live map from a keyboard or with a screen reader.

## Exits

When you look around a room, each exit may show a **tag** in brackets before its name, such as `<N> Salt Flats`. Everything in brackets works as a command: `n` or `north` takes you to the Salt Flats, as does typing `salt flats`. Exits are listed in compass order: north, northeast, east and round to northwest, then up, down, in and out, then the rest alphabetically. An exit named only by its direction shows as the tag alone, such as `<OUT>`.

A tag comes from one of three places:

- **The exit's own name or alias.** A builder who digs `dig Salt Flats = Salt Flats;n;flats, Hot Springs;s` gets `<N> Salt Flats` and `<S> Hot Springs`. Either spelling works, so `n` and `north` both do.
- **The map.** If the room an exit leads to sits next to this one on the map, the exit takes that direction, as long as no other exit here already does.
- **A short alias**, such as `<LADDER>` for a rickety ladder.

The tag isn't part of the exit's name: the exit is still called "Salt Flats".

## What the map doesn't show

- **Hidden rooms**, such as staff areas and secret places, are left off for players. The map doesn't hint at how many rooms are hidden, either.
- **Private places**, such as homes and buildings still being drafted, show only to the characters allowed to see them. A plane or floor with nothing you're allowed to see is left out entirely, name and all.
- **Private scenes** are left out of the scene notes, and roleplay that's part of one doesn't count towards Active now or Recent activity.
- **Unfindable characters** aren't counted or named, unless your character is in the same room in game, where you'd see them anyway. Their roleplay doesn't light a room either, and doesn't count towards Recent activity. Staff see everyone.
- **Who is roleplaying.** Active now and Recent activity show that something is going on, never who.
- **Who is inside.** A door's "N inside" counts people without naming them, and the same rules apply to what it counts: hidden rooms, private places, private scenes and unfindable characters inside add nothing for you.
- **Lore your character hasn't learned** is listed without a link, and lore that can only be shared with you is counted, not named.

:::insight[A map is a way of finding people]
The map shows where the game is happening. That makes it the quickest way to find a scene, but it also shows where people are. So anything someone has chosen to keep private stays off it, and the live map is only for logged-in players.
:::

A portal can lead **in** to a nested map or **out** to its immediate parent. A
portal with several destinations gets a directional marker when all visible
destinations go the same way. The panel shows the actual door names alongside
their destinations when they differ. In game, use the name shown in the exit
list. A single eligible door can also answer to a displayed `IN` or `OUT`
direction. Several doors leading in from the same room keep their own names.
