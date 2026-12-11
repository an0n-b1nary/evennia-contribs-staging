# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Room and exit mixins for evennia_maps.

A contrib cannot patch the game's own Room typeclass, and Evennia ships no
attribute-change signal, so keeping a placed tile's terrain snapshot in
sync requires a mixin — the same shape as evennia_posing's
PosingRoomMixin and evennia_social's SocialRoomMixin. Mix it in ahead of
your other room mixins/ObjectParent::

    from evennia_maps.typeclasses import MapsRoomMixin

    class Room(MapsRoomMixin, ObjectParent, DefaultRoom):
        ...

MapsRoomMixin also lists exits with their tags in compass order when any
exit in the room uses MapsExitMixin (it overrides get_display_exits; with
only stock exits the list is Evennia's own).

Without the mixin the map still works — a room can be placed with +map
and reached via layout the same as any other — but nothing calls
set_terrain(), so RoomTile.terrain stays "" (or stale) until a builder
runs +map/check and fixes it by hand.

MapsExitMixin (opt-in) gives exits their tags and the triggers that go with
them; mix it in ahead of your other exit mixins and DefaultExit::

    from evennia_maps.typeclasses import MapsExitMixin

    class Exit(MapsExitMixin, ObjectParent, DefaultExit):
        ...

An exit tagged ``<N>`` answers ``n`` and ``north`` as well as its name,
whether it declared the direction or the map gave it. Without the mixin,
exits keep Evennia's stock commands and the room keeps the stock exit list.
"""

import logging

from evennia.typeclasses.attributes import AttributeProperty

logger = logging.getLogger("evennia")

_UNSET = object()


def _exit_state(exit_obj):
    """What an exit's built command depends on that has no hook of its own.

    Zero queries: database fields already on the instance. A change to any
    of them (relinked, moved by a direct location write, renamed without
    at_rename, relocked) makes at_cmdset_get rebuild before matching.
    """
    return (
        exit_obj.db_key,
        exit_obj.db_location_id,
        exit_obj.db_destination_id,
        exit_obj.db_lock_storage,
    )


def _sibling_ids(exit_obj):
    """The ids of every exit in this exit's room, itself included.

    Zero queries once the room's contents cache is warm (it is, for the room
    a command is being matched in). A change means an exit left or joined the
    room, including by a direct location write that fires no hook: an archived
    exit restored to the room it was recorded in, for one.
    """
    from evennia_maps import direction

    location = exit_obj.location
    if location is None:
        return frozenset()
    return frozenset(e.id for e in direction.room_exits(location))


class MapsRoomMixin:
    """Room mixin providing a terrain-tag set, change notification and tagged exits."""

    # -- Terrain tags: a set of strings, e.g. {"forest", "hills"} --
    terrain_tags = AttributeProperty(default=None, autocreate=False)

    def has_terrain(self, *tags):
        """Check if this room has all the specified terrain tags.

        Args:
            *tags: One or more terrain tag strings to check for.

        Returns:
            bool: True if terrain_tags is set and contains all given tags.

        Example:
            room.terrain_tags = {"forest", "hills"}
            room.has_terrain("forest")           # True
            room.has_terrain("forest", "hills")  # True
            room.has_terrain("water")            # False
        """
        if not self.terrain_tags or not tags:
            return False
        return all(tag in self.terrain_tags for tag in tags)

    def set_terrain(self, tags):
        """Replace this room's terrain_tags and notify evennia_maps.

        Fires evennia_maps.signals.terrain_changed so a placed tile's
        denormalized terrain snapshot (RoomTile.terrain) stays in sync —
        callers should use this rather than assigning terrain_tags
        directly.

        Args:
            tags (set): New terrain tag set, e.g. {"forest", "hills"}.
        """
        self.terrain_tags = set(tags) if tags else None

        from evennia_maps.signals import terrain_changed

        terrain_changed.send(sender=self.__class__, room=self)

    def get_display_exits(self, looker, **kwargs):
        """List exits with their tags, in compass order.

        Exits tagged with a direction come first, in the order N NE E SE S
        SW W NW UP DOWN IN OUT, then every other exit alphabetically. An
        exit named only by its direction shows as its tag (``<N>``).

        Falls back to Evennia's list when an ``exit_order`` is given, when
        no visible exit uses MapsExitMixin, or if the tags can't be
        computed. Also rebuilds any exit command in the room whose triggers
        no longer match its tag, so what is shown always works.

        Args:
            looker: The object looking.
            **kwargs: Passed on as Evennia does.

        Returns:
            str: The exits line, or "" for a room with no visible exits.
        """
        if kwargs.get("exit_order"):
            return super().get_display_exits(looker, **kwargs)
        exits = self.filter_visible(self.contents_get(content_type="exit"), looker, **kwargs)
        if not any(isinstance(exit_obj, MapsExitMixin) for exit_obj in exits):
            return super().get_display_exits(looker, **kwargs)
        from django.utils.translation import gettext as _
        from evennia.utils.utils import iter_to_str

        from evennia_maps import direction

        try:
            tags = direction.room_exit_tags(self)
            heal_exit_commands(self, tags)
            order = {label: index for index, label in enumerate(direction.COMPASS_ORDER)}
            rows = []
            for exit_obj in exits:
                name = exit_obj.get_display_name(looker, **kwargs)
                rank = len(order)
                if isinstance(exit_obj, MapsExitMixin):
                    tag = tags.get(exit_obj.id)
                    if tag is not None and tag.direction is not None:
                        rank = order.get(tag.label, rank)
                    shown = exit_obj.get_tagged_name(looker, tag=tag, **kwargs)
                else:
                    shown = name
                rows.append((rank, name.casefold(), shown))
        except Exception:
            logger.exception(
                "evennia_maps.typeclasses: tagged exit list failed for room #%s", self.id
            )
            return super().get_display_exits(looker, **kwargs)
        names = iter_to_str([row[2] for row in sorted(rows)], endsep=_(", and"))
        label = _("Exits")
        return f"|w{label}:|n {names}" if names else ""


def heal_exit_commands(room, tags):
    """Rebuild any built MapsExitMixin command in a room whose triggers are stale.

    A tag shown in brackets must work as a command (D1). Hooks and tile
    signals keep built commands current, but a destination change, a
    direct location write, a plane's stack edit, a destination becoming a
    staff or secret room (or ceasing to be one) or a write from another
    process has no hook; this check catches them when the room is looked
    at. No queries: ``tags`` is already computed and exits are cached.

    Args:
        room: The room.
        tags (dict): direction.room_exit_tags(room).

    Returns:
        int: How many exits were rebuilt.
    """
    from evennia_maps import direction

    rebuilt = 0
    with direction.tag_memo({room.id: tags}):
        for exit_obj in direction.room_exits(room):
            if not isinstance(exit_obj, MapsExitMixin):
                continue
            recorded = exit_obj.ndb.maps_exit_triggers
            if recorded is None:
                continue
            key = (exit_obj.db_key or "").strip().lower()
            expected = frozenset({key, *direction.exit_triggers(exit_obj, tags.get(exit_obj.id))})
            if recorded != expected:
                exit_obj.at_cmdset_get(force_init=True, maps_refresh=True)
                rebuilt += 1
    return rebuilt


class MapsExitMixin:
    """Exit mixin: a tag beside the exit's name and the triggers behind it.

    The tag order, first match wins: a declared direction (key or alias),
    a direction inferred from the map, the shortest alias up to
    MAPS_EXIT_TAG_MAX_LENGTH, no tag. See evennia_maps.direction.

    The traversal command answers the exit's key, its aliases, and every
    name of its tag's direction (``n`` and ``north``; ``o`` and ``out``).
    get_display_name() stays plain: the tag is not part of the name, and
    only the room's exit list (MapsRoomMixin.get_display_exits) shows it.
    """

    def __init_subclass__(cls, **kwargs):
        """Tell the tile listeners a mixin exit class exists, so refreshes are worth running."""
        super().__init_subclass__(**kwargs)
        from evennia_maps import exit_commands

        exit_commands.MIXIN_IN_USE = True

    def get_exit_tag(self):
        """Return this exit's tag.

        Returns:
            evennia_maps.direction.ExitTag or None: The tag, computed with
                the exit's room.
        """
        from evennia_maps import direction

        return direction.exit_tag(self)

    def get_tagged_name(self, looker=None, *, tag=_UNSET, **kwargs):
        """Return the display name with the tag, as the exit list shows it.

        Args:
            looker: The object looking.
            tag (ExitTag or None, optional): A tag already computed; by
                default get_exit_tag().
            **kwargs: Passed to get_display_name().

        Returns:
            str: The display name formatted with MAPS_EXIT_TAG_FORMAT.
        """
        from evennia_maps import direction

        if tag is _UNSET:
            tag = self.get_exit_tag()
        name = self.get_display_name(looker, **kwargs)
        return direction.format_tagged_name(name, tag, key=self.key)

    def create_exit_cmdset(self, exidbobj):
        """Build the stock exit cmdset, then add the tag's triggers as aliases.

        Records the triggers it built in ``ndb.maps_exit_triggers`` so a
        look can tell a stale command from a fresh one. If the tag can't be
        computed, the command uses the same explicit aliases without an inferred tag.
        """
        from evennia_maps import direction

        cmdset = super().create_exit_cmdset(exidbobj)
        key = (exidbobj.db_key or "").strip().lower()
        try:
            tag = direction.exit_tag(exidbobj)
        except Exception:
            logger.exception("evennia_maps.typeclasses: exit tag failed for exit #%s", exidbobj.id)
            tag = None
        try:
            triggers = direction.exit_triggers(exidbobj, tag)
        except Exception:
            logger.exception(
                "evennia_maps.typeclasses: exit aliases failed for exit #%s; stock command kept",
                exidbobj.id,
            )
            triggers = [str(alias).strip().lower() for alias in exidbobj.aliases.all()]
        else:
            for command in cmdset.commands:
                command.set_aliases(triggers)
        exidbobj.ndb.maps_exit_triggers = frozenset({key, *triggers})
        exidbobj.ndb.maps_exit_state = _exit_state(exidbobj)
        exidbobj.ndb.maps_exit_siblings = _sibling_ids(exidbobj)
        return cmdset

    def at_cmdset_get(self, **kwargs):
        """Rebuild stale triggers before the command handler matches them.

        The command handler calls this on every exit in the room before each
        command. Zero-query comparisons catch, before matching: this exit
        relinked, relocked, renamed without at_rename, or moved into a room by
        a direct location write; and an exit joining or leaving this room by
        any route, since the room's set of exit ids is recorded too. Then this
        room's exit commands are rebuilt first. What remains is healed by the
        next look: a destination becoming a staff or secret room, or ceasing
        to be one (D31/D34; no hook and nothing recorded changes), a room no
        one has issued a command in since, and guests, whose cmdset Evennia's
        links contrib builds by calling DefaultExit.at_cmdset_get() directly.
        A ``force_init`` rebuild from outside (Evennia's ``alias`` command,
        Building's doors) also refreshes the sibling exits, whose tags may
        depend on this one.

        Keyword Args:
            maps_refresh (bool): Internal; set by refresh_exit_commands so a
                refresh doesn't cascade.
            **kwargs: Passed to DefaultExit.at_cmdset_get().
        """
        from evennia_maps import exit_commands

        refresh = kwargs.pop("maps_refresh", False)
        state = self.ndb.maps_exit_state
        stale = state is not None and (
            state != _exit_state(self) or self.ndb.maps_exit_siblings != _sibling_ids(self)
        )
        if stale and not refresh and "force_init" not in kwargs:
            rooms = {self.db_location_id, state[1]}
            try:
                exit_commands.refresh_exit_commands(rooms, skip_exit_ids={self.id})
            except Exception:
                logger.exception(
                    "evennia_maps.typeclasses: refresh before matching failed for exit #%s",
                    self.id,
                )
            kwargs["force_init"] = True
            refresh = True
        super().at_cmdset_get(**kwargs)
        if "force_init" in kwargs and not refresh:
            exit_commands.schedule_refresh(
                {self.db_location_id}, skip_exit_ids={self.id}, expand=False
            )

    def at_init(self):
        """Forget the recorded triggers along with the dropped cmdset."""
        super().at_init()
        self.ndb.maps_exit_triggers = None
        self.ndb.maps_exit_state = None
        self.ndb.maps_exit_siblings = None

    def at_object_post_creation(self):
        """A new exit can take a direction away from a sibling (D10): refresh them."""
        super().at_object_post_creation()
        from evennia_maps import exit_commands

        exit_commands.schedule_refresh({self.db_location_id}, skip_exit_ids={self.id}, expand=False)

    def at_rename(self, oldname, newname):
        """A new key can declare or drop a direction: refresh this room's exits."""
        super().at_rename(oldname, newname)
        from evennia_maps import exit_commands

        exit_commands.schedule_refresh({self.db_location_id}, expand=False)

    def at_post_move(self, source_location, move_type="move", **kwargs):
        """An exit moved by move_to leaves one room's set and joins another's."""
        super().at_post_move(source_location, move_type=move_type, **kwargs)
        if source_location is None:
            # Creation; at_object_post_creation handles it.
            return
        from evennia_maps import exit_commands

        exit_commands.schedule_refresh(
            {getattr(source_location, "id", None), self.db_location_id}, expand=False
        )

    def delete(self):
        """Delete the exit, then refresh the siblings it leaves behind."""
        location_id = self.db_location_id
        deleted = super().delete()
        if deleted:
            from evennia_maps import exit_commands

            exit_commands.schedule_refresh({location_id}, expand=False)
        return deleted
