---
key: maps-staff
title: "Staff: map layout"
audience: staff
category: Staff
summary: Placing rooms, pins, reflow previews, layout checks and map privacy.
---
## What it's for

Staff keep room geometry readable and repair placement conflicts. See [[map]] for the player view. Placement, pinning, reflow and checks use `MAPS_STAFF_LOCK`, Builder by default; ordinary map viewing is open to players.

## Tasks and commands

- **Place or move:** `+map/place <#room>=<plane>` puts a room at the plane's origin; a new name creates an interior plane. `+map/move <#room>=<x>,<y>` changes its mapped position. `/unplace <#room>` removes its tile, not the room or exits.
- **Protect a landmark:** `+map/pin <#room>` keeps automatic placement and reflow from moving its tile; `/unpin` releases it. A pin is a layout constraint, not a privacy flag.
- **Preview before reflow:** `+map/reflow <#room>` walks the connected layout and reports proposed moves and conflicts without applying them. `+map/reflow <#room>=<token>` applies the allowed moves atomically using the token from that preview. The token is valid for 15 minutes and only for the staff character and origin that requested it; if the layout changes, request a new preview. Pinned or conflicting tiles stay put; a blocked move does not stop unrelated moves. Read the fresh report and check the result afterwards.
- **Inspect exits:** `+map/exits [<room>]` lists each exit with its tag, where the tag came from (the exit's own direction, the map, or a short alias) and every name that works as a command. Hidden exits are marked. Exits only take a direction from the map when everyone can see them and they don't lead into a staff or secret room; `+map/exits` says when that is why an exit has no tag. Give such an exit its direction as an alias if it should answer to one.
- **Find drift:** `+map/check` reports unmapped neighbours, missing terrain snapshots and tiles on room types declared off-map. With exit tags in use it also reports exits whose declared direction disagrees with where the map puts their rooms, names two exits in one room share (including `in` and `out`), and exit names that begin with a tag, such as `<N> Salt Flats`. Correct the underlying exits, terrain or placement rather than repeatedly moving a symptom.

## What's safe to change

Use the map commands to preserve placement checks and cache invalidation. Keep planes and room identities stable. Changing a tile does not repair an exit or move a physical room; inspect both geometry and traversal when fixing a conflict. Automatic placement follows newly created exits and will not invent the intended layout when exits disagree. A direction an exit takes from the map never moves a room; only declared directions do.

## Privacy

Mapped is not the same as public. Host room-visibility rules filter the website and feeds; a pin or a plane name does not hide a private room. With a property integration installed, check its map permissions as well as entry access before publishing a floor plan.

The live map's Active now and Recent activity layers are filtered per viewer. Staff see every live scene and all tracked roleplay, including flagged sessions, sessions in private scenes and roleplay by unfindable characters, so a staff view can show activity a player's view does not. Staff views also count everything inside portal cells: the "N inside", glow and "Inside, via …" panel sections include hidden rooms, private floors and unfindable characters inside. Check a player's view before telling a player what the map shows them.

## Review jobs

Maps files no automatic review jobs. `+map/check` and the reflow report are its diagnostic lists. If someone reports a broken map through the game's request tools, record the room and plane, repair the underlying problem, and check the player's view before replying.

### Nest an interior or town map

Run `+map/nest <plane>=<#anchor>` to attach a plane or aligned stack to the map
space containing a placed anchor room. Any floor name selects the whole stack,
including floors added later. The anchor should have a door to a room on one
of those floors. Use `+map/unnest <plane>` to make the space top-level again.

Other entrances on the same parent space and returns to it also count as
inward and outward. Connections across unrelated spaces or skipping a level
stay neutral. `+map/check` reports misplaced or missing anchors, absent anchor
doors, and declared `in` and `out` directions that disagree with the relationship.
Manage map visibility independently through the plane's visibility room.
