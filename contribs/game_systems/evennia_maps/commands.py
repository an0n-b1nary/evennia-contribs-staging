# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Map management command for evennia_maps.

The map grows on its own as builders `dig`/`@tunnel` — the exit-creation
signal listener (listeners.py) auto-places a destination room relative to
its mapped source. +map is the manual override/inspection layer on top of
that: bootstrapping a room onto a fresh plane, fixing a conflict, pinning
a landmark room so auto-placement/reflow never moves it, and reconciling
drift.

Staff (MAPS_STAFF_LOCK, default Builder+) manage placement; all players
can view.

Add to your CharacterCmdSet::

    from evennia_maps.commands import CmdMap

Settings:
    MAPS_STAFF_LOCK — lock string for staff operations (default "cmd:perm(Builder)").
    MAPS_UNMAPPABLE_ROOM_TYPES — room_type values the auto-placer must never
        map (default (), i.e. every room is mappable). /check reports any tile
        that sits on one anyway; /place still honours an explicit request.
"""

import json
import re
from hashlib import sha256

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from evennia.commands.default.muxcommand import MuxCommand

from evennia_links.command_syntax import StrictSwitchMixin
from evennia_maps import direction, layout, nesting, placement
from evennia_maps.direction import resolve as resolve_direction
from evennia_maps.models import MapPlane, RoomTile, SpaceNesting
from evennia_maps.permissions import is_staff, room_attr_values


def _room_ref(caller, ref):
    room = caller.search(ref, global_search=True)
    return room


def _holder_label(holder_room_id):
    holder = RoomTile.objects.filter(room_id=holder_room_id).first()
    return (holder.room_name if holder else None) or f"#{holder_room_id}"


def _explain(conflict):
    """Render a LayoutConflict reason as a builder-facing sentence."""
    if conflict.reason == layout.ROOM_AMBIGUOUS:
        return "reachable at two different coordinates (exits disagree)"
    holder_label = _holder_label(conflict.holder_room_id)
    if conflict.reason == layout.CELL_CONTESTED:
        return f"same cell as {holder_label} (overlapping geometry)"
    return f"cell held by {holder_label}, which this reflow does not move"


def _explain_blocked(blocked):
    """Render a layout.Blocked reason as a builder-facing sentence."""
    holder_label = _holder_label(blocked.holder_room_id)
    if blocked.reason == layout.BLOCKED_BY_PINNED:
        return f"held by {holder_label}, which is pinned"
    if blocked.reason == layout.BLOCKED_BY_BLOCKED:
        return f"held by {holder_label}, which is itself blocked"
    return f"held by {holder_label}, which this reflow does not move"


_EXIT_TAG_FOOTER = "The tag is shown beside the exit's name; it is not part of the name."
_MAX_ROWS = 10


def _built_triggers(exit_obj):
    """Return the names an exit's built traversal command answers to, key first."""
    for cmdset in exit_obj.cmdset.cmdset_stack:
        if cmdset.key == "ExitCmdSet":
            for command in cmdset.commands:
                return [command.key, *sorted(set(command.aliases) - {command.key})]
    return []


def _stock_triggers(exit_obj):
    names = [exit_obj.db_key, *exit_obj.aliases.all()]
    triggers = []
    for name in names:
        name = str(name or "").strip().casefold()
        if name and name not in triggers:
            triggers.append(name)
    return triggers


def _exit_triggers_now(exit_obj, tags):
    """The names an exit answers to as of now, computed rather than read back."""
    from evennia_maps.typeclasses import MapsExitMixin

    if not isinstance(exit_obj, MapsExitMixin):
        return _stock_triggers(exit_obj)
    key = (exit_obj.db_key or "").strip().casefold()
    return [key, *direction.exit_triggers(exit_obj, tags.get(exit_obj.id))]


def _exit_list_rows(exits, tags):
    """Exits in the room list's order: direction tags in compass order, then by name."""
    from evennia_maps.typeclasses import MapsExitMixin

    order = {label: index for index, label in enumerate(direction.COMPASS_ORDER)}
    rows = []
    for exit_obj in exits:
        tag = tags.get(exit_obj.id) if isinstance(exit_obj, MapsExitMixin) else None
        rank = len(order)
        if tag is not None and tag.direction is not None:
            rank = order.get(tag.label, rank)
        rows.append((rank, exit_obj.key.casefold(), exit_obj.id, exit_obj, tag))
    return [(row[3], row[4]) for row in sorted(rows, key=lambda r: r[:3])]


def mixin_exit_typeclass_paths():
    """Return the typeclass paths in use whose class is a MapsExitMixin exit.

    One DISTINCT query over ObjectDB, then each path is imported once
    (cached in sys.modules). A path that no longer imports, such as one from
    a removed contrib, is skipped quietly rather than logged on every run.
    """
    import importlib

    from evennia.objects.models import ObjectDB

    from evennia_maps.typeclasses import MapsExitMixin

    paths = []
    for path in ObjectDB.objects.values_list("db_typeclass_path", flat=True).distinct():
        if not path:
            continue
        module_path, _, name = path.rpartition(".")
        try:
            cls = getattr(importlib.import_module(module_path), name, None)
        except Exception:
            continue
        if isinstance(cls, type) and issubclass(cls, MapsExitMixin):
            paths.append(path)
    return paths


def _expected_cell(offset, source):
    """Where a declared layout direction puts the destination, or None if layout ignores it."""
    dx, dy, d_elevation, kind = offset
    plane_id, x, y, zstack, elevation = source
    if kind == "vertical":
        if not zstack:
            return None
        return ("stack", zstack, elevation + d_elevation, x, y)
    return ("plane", plane_id, x + dx, y + dy)


def _cell_matches(expected, target):
    plane_id, x, y, zstack, elevation = target
    if expected[0] == "stack":
        return (zstack, elevation, x, y) == expected[1:]
    return (plane_id, x, y) == expected[1:]


class CmdMap(StrictSwitchMixin, MuxCommand):
    """
    View and manage the room map.

    Usage:
        +map                            - Render the map of your current plane
        +map/here                       - Same as above
        +map/place <#room>=<plane>      - (Staff) Place a room at (0,0) on
                                           <plane>; a new plane name creates an
                                           interior plane
        +map/move <#room>=<x>,<y>       - (Staff) Reposition a placed room
        +map/unplace <#room>            - (Staff) Remove a room from the map
        +map/pin <#room>                - (Staff) Protect a tile from
                                           auto-placement/reflow
        +map/unpin <#room>              - (Staff) Clear the pin
        +map/reflow <#room>             - (Staff) Dry-run BFS from <#room>;
                                           reports the moves a reflow would make
        +map/reflow <#room>=<token>     - (Staff) Confirms the preview and writes its moves,
                                           in one transaction (never moves a
                                           pinned tile; a move blocked by one
                                           doesn't stop the rest of the map)
        +map/exits [<room>]             - (Staff) List a room's exits with
                                           their tags, where each tag came
                                           from, and the names that work
        +map/nest <plane>=<anchor>      - (Staff) Attach the plane or stack to
                                           the anchor room's coordinate space
        +map/unnest <plane>             - (Staff) Make the plane or stack top-level
        +map/check                      - Lint: unmapped neighbors, missing
                                           terrain snapshots, tiles on room
                                           types declared off-map; with exit
                                           tags, also exits whose direction
                                           disagrees with the map, triggers
                                           two exits share, and names that
                                           begin with a tag
    """

    key = "+map"
    aliases = []  # noqa: RUF012
    help_category = "Building"
    locks = "cmd:all()"
    switch_options = (
        "here",
        "place",
        "move",
        "unplace",
        "pin",
        "unpin",
        "reflow",
        "exits",
        "nest",
        "unnest",
        "check",
    )

    def func(self):
        # MuxCommand ignores unknown switches; inspect the original input first.
        raw_switch = self.raw.split(None, 1)[0] if self.raw.startswith("/") else ""
        if raw_switch.count("/") > 1:
            self.caller.msg("Use one switch at a time. See help +map for usage.")
            return
        if raw_switch and not self.switches:
            self.caller.msg("See help +map for usage.")
            return
        if not self.switches:
            self._do_render()
            return

        switch = self.switches[0].lower()
        dispatch = {
            "here": self._do_render,
            "place": self._do_place,
            "move": self._do_move,
            "unplace": self._do_unplace,
            "pin": lambda: self._do_pin(True),
            "unpin": lambda: self._do_pin(False),
            "reflow": self._do_reflow,
            "exits": self._do_exits,
            "nest": lambda: self._do_nesting(clear=False),
            "unnest": lambda: self._do_nesting(clear=True),
            "check": self._do_check,
        }
        handler = dispatch.get(switch)
        if handler:
            handler()
        else:
            self.caller.msg(f"|rUnknown switch: /{switch}|n")

    # ------------------------------------------------------------------
    # Read-only
    # ------------------------------------------------------------------

    def _do_render(self):
        room = self.caller.location
        if not room:
            self.caller.msg("You have no location.")
            return
        tile = RoomTile.objects.filter(room=room).first()
        if not tile:
            self.caller.msg("Your current room isn't on the map yet.")
            return

        radius = 10
        tiles = RoomTile.objects.filter(
            plane=tile.plane,
            x__gte=tile.x - radius,
            x__lte=tile.x + radius,
            y__gte=tile.y - radius,
            y__lte=tile.y + radius,
        )
        from evennia_maps.permissions import filter_visible_tiles, is_plane_visible

        staff = is_staff(self.caller)
        if not is_plane_visible(tile.plane, viewer=self.caller, staff=staff):
            self.caller.msg("You cannot preview this plane.")
            return
        tiles = filter_visible_tiles(tiles, staff=staff, viewer=self.caller)
        by_coord = {(t.x, t.y): t for t in tiles}

        xs = [c[0] for c in by_coord] or [tile.x]
        ys = [c[1] for c in by_coord] or [tile.y]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)

        lines = [f"|w{tile.plane.name}|n (elevation {tile.plane.elevation})"]
        for y in range(max_y, min_y - 1, -1):
            row = []
            for x in range(min_x, max_x + 1):
                if (x, y) == (tile.x, tile.y):
                    row.append("|y@|n")
                elif (x, y) in by_coord:
                    row.append("|w#|n")
                else:
                    row.append("|x.|n")
            lines.append("".join(row))
        lines.append(f"|y@|n = here   |w#|n = room   ({len(by_coord)} tile(s) shown)")
        self.caller.msg("\n".join(lines))

    # ------------------------------------------------------------------
    # Staff-only
    # ------------------------------------------------------------------

    def _do_nesting(self, *, clear):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to change map nesting.|n")
            return
        name = (self.lhs or "").strip()
        ref = (self.rhs or "").strip()
        if not name or (clear and "=" in self.args) or (not clear and (not ref or "=" in ref)):
            self.caller.msg(
                "Usage: +map/unnest <plane>" if clear else "Usage: +map/nest <plane>=<anchor>"
            )
            return
        planes = list(MapPlane.objects.filter(name__iexact=name)[:2])
        if len(planes) != 1:
            self.caller.msg("Specify one current plane by its unambiguous name.")
            return
        plane = planes[0]
        anchor = None if clear else _room_ref(self.caller, ref)
        if not clear and anchor is None:
            return
        try:
            changed = nesting.set_nesting(plane, anchor)
        except ValidationError as exc:
            self.caller.msg(exc.messages[0])
            return
        if not changed:
            self.caller.msg(f"Map nesting for {plane.name} is already set that way.")
        elif anchor is None:
            self.caller.msg(f"{plane.name} is now top-level.")
        else:
            self.caller.msg(f"{plane.name} is now nested under {anchor.key}.")

    def _do_place(self):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to place rooms.|n")
            return
        if not self.lhs or not self.rhs:
            self.caller.msg("Usage: +map/place <#room>=<plane>")
            return
        room = _room_ref(self.caller, self.lhs.strip())
        if not room:
            return
        plane_name = self.rhs.strip()
        plane = MapPlane.objects.filter(name__iexact=plane_name).first()
        plane_created = plane is None
        if plane is None:
            plane = MapPlane.objects.create(
                name=plane_name,
                created_by=self.caller,
                created_by_name=self.caller.key,
            )
        result = placement.place_tile(room, plane, 0, 0, actor=self.caller)
        if isinstance(result, placement.Conflict):
            self.caller.msg(
                f"|r(0,0) on {plane.name} is already held by "
                f"{result.holder.room_name or f'#{result.holder.room_id}'}.|n Use +map/move instead."
            )
            return
        verb = "created and placed on" if plane_created else "placed on"
        self.caller.msg(f"|w{room.key}|n {verb} |w{plane.name}|n at (0, 0).")

    def _do_move(self):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to move rooms.|n")
            return
        if not self.lhs or not self.rhs:
            self.caller.msg("Usage: +map/move <#room>=<x>,<y>")
            return
        room = _room_ref(self.caller, self.lhs.strip())
        if not room:
            return
        try:
            x_str, y_str = self.rhs.split(",")
            x, y = int(x_str.strip()), int(y_str.strip())
        except ValueError:
            self.caller.msg("|rCoordinates must be <x>,<y> integers.|n")
            return
        result = placement.move_tile(room, x, y, actor=self.caller)
        if result is None:
            self.caller.msg(f"|r{room.key} isn't on the map yet. Use +map/place first.|n")
            return
        if isinstance(result, placement.Conflict):
            self.caller.msg(
                f"|r({x}, {y}) is already held by "
                f"{result.holder.room_name or f'#{result.holder.room_id}'}.|n"
            )
            return
        self.caller.msg(f"Moved |w{room.key}|n to ({x}, {y}) on |w{result.plane.name}|n.")

    def _do_unplace(self):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to unplace rooms.|n")
            return
        name = self.args.strip()
        if not name:
            self.caller.msg("Usage: +map/unplace <#room>")
            return
        room = _room_ref(self.caller, name)
        if not room:
            return
        if placement.unplace_tile(room):
            self.caller.msg(f"Removed |w{room.key}|n from the map.")
        else:
            self.caller.msg(f"|r{room.key} wasn't on the map.|n")

    def _do_pin(self, pinned):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to pin rooms.|n")
            return
        name = self.args.strip()
        if not name:
            self.caller.msg(f"Usage: +map/{'pin' if pinned else 'unpin'} <#room>")
            return
        room = _room_ref(self.caller, name)
        if not room:
            return
        tile = placement.set_pin(room, pinned)
        if tile is None:
            self.caller.msg(f"|r{room.key} isn't on the map yet.|n")
            return
        state = "pinned" if pinned else "unpinned"
        self.caller.msg(f"|w{room.key}|n is now {state}.")

    def _do_reflow(self):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to reflow the map.|n")
            return
        name = self.lhs.strip()
        if not name:
            self.caller.msg("Usage: +map/reflow <#room>[=<token>]")
            return
        room = _room_ref(self.caller, name)
        if not room:
            return

        apply = self.rhs is not None
        written = 0
        try:
            with transaction.atomic():
                # Recompute and validate the preview inside the write transaction.
                result = layout.plan(room)
                preview_lines = self._reflow_lines(room, result)
                expected = self._reflow_confirmation(room, result, preview_lines)
                if apply:
                    try:
                        confirmed = signing.loads(self.rhs, salt="maps-reflow", max_age=900)
                    except signing.BadSignature:
                        self.caller.msg("Invalid or expired token; request a new reflow preview.")
                        return
                    if confirmed != expected:
                        self.caller.msg(
                            "Map or confirmation details changed; request a new reflow preview."
                        )
                        return
                    written = placement.apply_plan(result, actor=self.caller)
                else:
                    token = signing.dumps(expected, salt="maps-reflow")
        except ValueError:
            self.caller.msg(f"|r{room.key} isn't on the map yet. Use +map/place first.|n")
            return
        except IntegrityError:
            self.caller.msg("|rMap changed underneath this reflow; nothing was written.|n")
            return

        lines = self._reflow_lines(room, result, apply=apply, written=written)
        if not apply:
            lines.append(f"Confirm: +map/reflow #{room.pk}={token}")
            lines.append("Token valid for 15 minutes; map changes require a new preview.")
        self.caller.msg("\n".join(lines))

    def _reflow_confirmation(self, room, result, lines):
        """Bind the preview wording, destinations and current tile guards to its actor."""
        room_ids = {r.pk for r, *_ in result.report.assignments}
        room_ids.update(c.room.pk for c in result.report.conflicts)
        room_ids.update(c.holder_room_id for c in result.report.conflicts)
        room_ids.update(b.holder_room_id for b in result.blocked)
        tiles = list(
            RoomTile.objects.filter(room_id__in=room_ids)
            .order_by("room_id")
            .values_list(
                "room_id",
                "plane_id",
                "x",
                "y",
                "pinned",
                "room_name",
                "terrain",
                "plane__name",
                "plane__zstack",
                "plane__elevation",
                "plane__visibility_room_id",
                "plane__is_archived",
            )
        )
        destinations = [
            (move.room.pk, placement.plane_key(move.plane), move.plane.visibility_room_id)
            for move in result.moves
        ]
        state = json.dumps([lines, tiles, destinations], sort_keys=True).encode()
        return {"actor": self.caller.pk, "origin": room.pk, "state": sha256(state).hexdigest()}

    def _reflow_lines(self, room, result, *, apply=False, written=0):
        """Render the same plan for preview, its token guards and confirmation."""
        lines = [f"|wReflow from {room.key}|n ({'applying' if apply else 'dry run'}):"]
        for move in result.moves:
            lines.append(f"  {move.room.key} -> {move.plane.name}({move.x},{move.y})")
        for skip_room, plane, x, y in result.pinned_skips:
            lines.append(f"  |x(skipped, pinned)|n {skip_room.key} -> {plane.name}({x},{y})")
        for b in result.blocked:
            lines.append(
                f"  |r(blocked)|n {b.room.key} -> {b.plane.name}({b.x},{b.y}) "
                f"— {_explain_blocked(b)}"
            )

        if result.report.conflicts:
            lines.append("|rConflicts:|n")
            for c in result.report.conflicts:
                lines.append(f"  {c.room.key} at {c.plane.name}({c.x},{c.y}) — {_explain(c)}")

        summary = (
            f"{len(result.report.assignments)} room(s) reachable, "
            f"{len(result.report.conflicts)} conflict(s), "
            f"{len(result.pinned_skips)} pinned tile(s) skipped, "
            f"{len(result.blocked)} blocked"
        )
        if apply:
            summary += f", {written} written"
        else:
            summary += f", {len(result.moves)} move(s) planned"
        lines.append(summary)
        return lines

    def _do_exits(self):
        from evennia.utils.utils import inherits_from

        from evennia_maps.typeclasses import MapsExitMixin, heal_exit_commands

        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to inspect exits.|n")
            return
        ref = self.args.strip()
        if ref:
            room = _room_ref(self.caller, ref)
            if not room:
                return
        else:
            room = self.caller.location
            if room is None:
                self.caller.msg("You have no location.")
                return
        if not inherits_from(room, "evennia.objects.objects.DefaultRoom"):
            self.caller.msg("That is not a room.")
            return
        exits = direction.room_exits(room)
        if not exits:
            self.caller.msg(f"|w{room.key}|n: No exits.")
            return

        tags = direction.room_exit_tags(room)
        heal_exit_commands(room, tags)
        lines = [f"|wExits of {room.key}|n ({len(exits)})"]
        for exit_obj, tag in _exit_list_rows(exits, tags):
            hidden = "" if direction.is_public_exit(exit_obj) else " (hidden from players)"
            if not isinstance(exit_obj, MapsExitMixin):
                triggers = _stock_triggers(exit_obj)
                lines.append(
                    f"  {exit_obj.key}{hidden} — (no tag: not a MapsExitMixin exit) — "
                    f"triggers: {', '.join(triggers)}"
                )
                continue
            if exit_obj.ndb.maps_exit_triggers is None:
                # Never built since the last reload: build it now, so what is
                # printed is what the command handler will match.
                exit_obj.at_cmdset_get()
            name = exit_obj.get_tagged_name(self.caller, tag=tag)
            if tag is not None:
                source = f"tag {tag.label} ({tag.source})"
            elif direction.destination_hidden(exit_obj) and exit_obj.destination is not None:
                source = "no tag (leads into a staff or secret room; such exits never take a direction from the map)"
            else:
                source = "no tag"
            lines.append(
                f"  {name}{hidden} — {source} — triggers: {', '.join(_built_triggers(exit_obj))}"
            )
        lines.append(_EXIT_TAG_FOOTER)
        self.caller.msg("\n".join(lines))

    def _exit_check_sections(self):
        """+map/check's exit-tag reports, over MapsExitMixin exits only (D21)."""
        from evennia.objects.models import ObjectDB

        from evennia_maps.typeclasses import MapsExitMixin

        paths = mixin_exit_typeclass_paths()
        if not paths:
            return []
        location_ids = (
            ObjectDB.objects.filter(db_typeclass_path__in=paths, db_location__isnull=False)
            .values_list("db_location_id", flat=True)
            .distinct()
        )
        rooms = sorted(ObjectDB.objects.filter(id__in=list(location_ids)), key=lambda r: r.id)
        exits_by_room = {room.id: direction.room_exits(room) for room in rooms}
        wanted = set(exits_by_room)
        for exits in exits_by_room.values():
            wanted.update(e.db_destination_id for e in exits)
        positions = direction.tile_positions(wanted, include_archived_flag=True)
        parents = direction.position_parents(positions)
        planes_by_id = {
            plane.id: plane
            for plane in MapPlane.objects.filter(id__in={p[0] for p in positions.values()})
        }

        layout_labels = {
            group.value: group.label for group in direction.directions() if group.is_layout
        }
        disagreements, shared, prefixed = [], [], []
        for room in rooms:
            exits = exits_by_room[room.id]
            tags = direction.room_exit_tags(room, exits=exits, positions=positions, parents=parents)
            owners = {}
            for exit_obj in exits:
                for trigger in _exit_triggers_now(exit_obj, tags):
                    owners.setdefault(trigger, []).append(exit_obj)
            for trigger, holders in owners.items():
                if len(holders) > 1:
                    names = ", ".join(sorted((e.key for e in holders), key=str.casefold))
                    shared.append(f'  {room.key}: "{trigger}" — {names}')

            for exit_obj in exits:
                if not isinstance(exit_obj, MapsExitMixin):
                    continue
                key = exit_obj.key.casefold()
                for prefix in direction.tag_prefixes(exit_obj):
                    # A tag that ends in a letter or digit (a format with no
                    # brackets) must be followed by a space and more name, so
                    # "East Road" or "Inn" don't match E or IN and an exit keyed
                    # just "n" names no tag. A bracketed tag matches on its own:
                    # "<N>Salt Flats" and "<N>" are the copy-from-the-display
                    # mistake too.
                    pattern = re.escape(prefix.casefold())
                    if prefix[-1:].isalnum():
                        pattern += r"\s+\S"
                    if re.match(pattern, key):
                        prefixed.append(f"  {room.key}: {exit_obj.key}")
                        break

                source = positions.get(room.id)
                target = positions.get(exit_obj.db_destination_id)
                offset = resolve_direction(exit_obj)
                if source is None or target is None or offset is None:
                    continue
                expected = _expected_cell(offset, source[:5])
                if expected is None or _cell_matches(expected, target[:5]):
                    continue
                label = layout_labels[offset]
                found = f"({target[1]}, {target[2]})"
                if target[0] != source[0]:
                    plane = planes_by_id.get(target[0])
                    found += f" on {plane.name if plane else f'plane #{target[0]}'}"
                if expected[0] == "stack":
                    floor = "up" if offset[2] > 0 else "down"
                    want = f"({expected[3]}, {expected[4]}) one floor {floor}"
                else:
                    want = f"({expected[2]}, {expected[3]})"
                disagreements.append(
                    f"  {room.key}: {exit_obj.key} ({label}) — expected {want}, found {found}"
                )

        lines = []
        for header, rows in (
            ("Declared directions that disagree with the map", disagreements),
            ("Triggers shared by two or more exits in one room", shared),
            ("Exit names that begin with a tag", prefixed),
        ):
            lines.append(f"{header}: {len(rows)}")
            lines.extend(rows[:_MAX_ROWS])
        return lines

    def _nesting_check_sections(self, exits_by_room):
        placed = set(exits_by_room)
        destinations = {
            exit_obj.db_destination_id for exits in exits_by_room.values() for exit_obj in exits
        }
        positions = direction.tile_positions(placed | destinations, include_archived_flag=True)
        spaces = nesting.positions_by_room(placed)
        parents = direction.position_parents(positions)
        invalid, missing, disagreements = [], [], []
        for row in SpaceNesting.objects.filter(parent__isnull=False).order_by("child"):
            if row.parent_retired:
                invalid.append(f"  {row.child}: parent {row.parent} was removed")
                continue
            anchor = row.anchor_room_id
            if spaces.get(anchor) != row.parent:
                invalid.append(f"  {row.child}: anchor #{anchor} is off parent {row.parent}")
                continue
            if not any(
                spaces.get(exit_obj.db_destination_id) == row.child
                for exit_obj in exits_by_room.get(anchor, ())
            ):
                missing.append(f"  {row.child}: no exit from anchor #{anchor}")
        for room_id, exits in exits_by_room.items():
            for exit_obj in exits:
                realized = direction.structural_direction(
                    room_id, exit_obj.db_destination_id, positions, parents
                )
                for kind in sorted(
                    direction.declared_portal_kinds(exit_obj, positions) - {realized}
                ):
                    disagreements.append(
                        f"  #{room_id}: {exit_obj.key} declares {kind}, structure is {realized}"
                    )
        lines = []
        for heading, rows in (
            ("Invalid nesting anchors or retired parents", invalid),
            ("Nesting anchors missing a child exit", missing),
            ("Declared in/out that disagree with nesting", disagreements),
        ):
            lines.append(f"{heading}: {len(rows)}")
            lines.extend(rows[:_MAX_ROWS])
        return lines

    def _do_check(self):
        if not is_staff(self.caller):
            self.caller.msg("|rYou need staff permissions to run map checks.|n")
            return
        missing_terrain = RoomTile.objects.filter(terrain="").select_related("plane")
        # One query for the whole placed-room set, rather than an
        # .exists() per exit per tile — this loop walks the entire map.
        placed_room_ids = set(RoomTile.objects.values_list("room_id", flat=True))
        gaps = []
        exits_by_room = {}
        for tile in RoomTile.objects.select_related("plane").all():
            exits = direction.room_exits(tile.room)
            exits_by_room[tile.room_id] = exits
            for exit_obj in exits:
                if resolve_direction(exit_obj) is None:
                    continue
                dest = exit_obj.destination
                if dest and dest.id not in placed_room_ids:
                    gaps.append((tile, exit_obj, dest))

        # The listener refuses to auto-place these, but it can only stop
        # tiles it is asked to create *after* the setting is in place. A
        # tile placed by hand, placed before the game declared the type
        # off-map, or belonging to a room re-typed afterwards is invisible
        # to that guard and can only be found by looking - which is what a
        # lint command is for.
        unmappable = set(getattr(settings, "MAPS_UNMAPPABLE_ROOM_TYPES", ()) or ())
        offmap = []
        if unmappable:
            for tile in RoomTile.objects.select_related("plane").all():
                if set(room_attr_values(tile.room, "room_type")) & unmappable:
                    offmap.append(tile)

        lines = ["|wMap check|n"]
        lines.append(f"Tiles missing terrain: {missing_terrain.count()}")
        for t in missing_terrain[:10]:
            lines.append(f"  #{t.room_id} {t.room_name} on {t.plane.name}")
        lines.append(f"Unmapped neighbors (canonical exit, no destination tile): {len(gaps)}")
        for tile, exit_obj, dest in gaps[:10]:
            lines.append(f"  {tile.room_name} --{exit_obj.key}--> {dest.key} (unmapped)")
        if unmappable:
            lines.append(
                "Tiles on room types declared off-map "
                f"({', '.join(sorted(unmappable))}): {len(offmap)}"
            )
            for t in offmap[:10]:
                lines.append(f"  #{t.room_id} {t.room_name} on {t.plane.name}")
        lines.extend(self._nesting_check_sections(exits_by_room))
        lines.extend(self._exit_check_sections())
        self.caller.msg("\n".join(lines))
