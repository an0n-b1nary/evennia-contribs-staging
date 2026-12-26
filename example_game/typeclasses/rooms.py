"""
Room

Rooms are simple containers that has no location of their own.

Contrib sandbox extensions (mixin-based, no hand-rolled hooks):
- `MapsRoomMixin` (evennia_maps) — terrain tags (`terrain_tags`) and
  `set_terrain()`, which fires `terrain_changed` so a placed tile's
  denormalized `RoomTile.terrain` stays in sync. It also overrides
  `get_display_exits()` to list `MapsExitMixin` exits with their tags in
  compass order. No other room mixin here overrides `get_display_exits()`
  (posing only highlights names, and it takes no part in the cooperative
  `msg()` chain), so its position in the MRO is still free; it goes first
  to match the contrib's own README example. Without it the map still
  works — nothing would call `set_terrain()`, so tile terrain would just
  stay blank until a builder ran `+map/check`.
- `SocialRoomMixin` (evennia_social) — hangout-directory designation
  (`hangout_type`) and per-room teleport access control (`allow_teleport`),
  read by `+hangouts`/`+where`/`@tel`.
- `PosingRoomMixin` (evennia_posing) — pose-sorted character listing (used
  by `+pot`/`+lastpose`) and name highlighting in room appearance. It also
  shows "(reading at own pace)" for `+readmode`, so evennia_accessibility's
  `ReadModeRoomMixin` isn't needed here.

Game-owned attributes kept on this class directly (not provided by either
mixin):
- `room_type` — a shared game-level attribute read by evennia_rptracker
  (only "ic" rooms are tracked), evennia_scenes, and evennia_social's
  `+where`. Owned by no single contrib, per evennia_social's README
  attribute table — rooms without it default to "ic" on the rptracker
  side, but we set it explicitly here so seed content can flip specific
  rooms to "ooc".
- `active_scene_id` — evennia_scenes' integration contract: the room stores
  the active scene's pk here, an Evennia Attribute (not a Django FK), so
  cross-domain consumers (rptracker's scene bridge) can read it without a
  hard dependency on evennia_scenes.
- `at_object_receive` override — records arriving player characters as
  scene observers, per evennia_scenes' "Wire capture hooks" recipe.
  Evennia ships no room-receive signal, so this stays hand-wired.
"""

# Economy is optional in partner profiles; the fallback keeps the host importable.
from django.apps import apps
from evennia.objects.objects import DefaultRoom
from evennia.typeclasses.attributes import AttributeProperty

from evennia_maps.typeclasses import MapsRoomMixin
from evennia_posing import PosingRoomMixin
from evennia_social import SocialRoomMixin

from .objects import ObjectParent

if apps.is_installed("evennia_building"):
    from evennia_building.typeclasses import BuildingRoomMixin
else:

    class BuildingRoomMixin:
        pass


if apps.is_installed("evennia_economy"):
    from evennia_economy.typeclasses import MarketRoomMixin
else:

    class MarketRoomMixin:
        pass


if apps.is_installed("evennia_rp_crafting"):
    from evennia_rp_crafting.typeclasses import CraftingRoomMixin
else:

    class CraftingRoomMixin:
        pass


class Room(
    CraftingRoomMixin,
    BuildingRoomMixin,
    MarketRoomMixin,
    MapsRoomMixin,
    SocialRoomMixin,
    PosingRoomMixin,
    ObjectParent,
    DefaultRoom,
):
    """
    Rooms are like any Object, except their location is None
    (which is default). They also use basetype_setup() to
    add locks so they cannot be puppeted or picked up.
    (to change that, use at_object_creation instead)

    See mygame/typeclasses/objects.py for a list of
    properties and methods available on all Objects.
    """

    # "ic" (tracked by evennia_rptracker) or "ooc" (excluded). Rooms without
    # this attribute default to "ic" on the rptracker side; set explicitly
    # here so seed content can mark OOC rooms.
    room_type = AttributeProperty(default="ic")

    # Integer pk of the active evennia_scenes Scene, or None. See module
    # docstring — this is the contrib's documented integration contract.
    active_scene_id = AttributeProperty(default=None, autocreate=False)

    def get_extra_display_name_info(self, looker=None, **kwargs):
        """Keep room headings free of database identifiers in the client."""
        return ""

    def at_object_receive(self, moved_obj, source_location, move_type="move", **kwargs):
        """Record arriving player characters as scene observers.

        Arriving never takes a seat; in an invite-only scene a character
        without one is told they're observing. evennia_scenes ships no
        room-receive signal, so this must be wired manually (see its README
        §"Capture hooks").
        """
        super().at_object_receive(moved_obj, source_location, move_type=move_type, **kwargs)
        from django.apps import apps

        if moved_obj.has_account and apps.is_installed("evennia_scenes"):
            from evennia_scenes.capture import register_room_entry

            register_room_entry(self, moved_obj)
