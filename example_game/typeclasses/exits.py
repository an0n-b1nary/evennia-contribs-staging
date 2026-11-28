"""
Exits

Exits are connectors between Rooms. An exit always has a destination property
set and has a single command defined on itself with the same name as its key,
for allowing Characters to traverse the exit to its destination.

Contrib sandbox extensions:
- `MapsExitMixin` (evennia_maps) — exit tags. The room's exit list shows
  `<N> Salt Flats` for an exit declared `Salt Flats;n` or one the map puts
  north of its room, and the exit answers `n` and `north` as well as its
  name. It overrides `create_exit_cmdset`/`at_cmdset_get` and refreshes its
  sibling exits from `delete()` only once `DefaultObject.delete()` has
  returned True, so a `BuildingExitMixin.at_object_delete()` veto refreshes
  nothing wherever the mixins sit. Its position among the exit mixins is
  free; it goes first by convention, matching the contrib's README.
- `BuildingExitMixin` (evennia_building) — protects Building's entrances
  from deletion and checks departures on traversal.

"""

from django.apps import apps
from evennia.objects.objects import DefaultExit

from evennia_maps.typeclasses import MapsExitMixin

from .objects import ObjectParent

if apps.is_installed("evennia_building"):
    from evennia_building.typeclasses import BuildingExitMixin
else:

    class BuildingExitMixin:
        pass


class Exit(MapsExitMixin, BuildingExitMixin, ObjectParent, DefaultExit):
    """
    Exits are connectors between rooms. Exits are normal Objects except
    they defines the `destination` property and overrides some hooks
    and methods to represent the exits.

    See mygame/typeclasses/objects.py for a list of
    properties and methods available on all Objects child classes like this.

    """

    pass
