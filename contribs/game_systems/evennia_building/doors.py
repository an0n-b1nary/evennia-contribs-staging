# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Destination names and stable identities for generated Building exits."""

import re

from django.core.exceptions import ValidationError
from evennia.objects.models import ObjectDB

FOLLOW = "building_name_follows"
CLASH = "building_name_clash"


def validate_name(name):
    """Refuse names copied from a tagged exit display."""
    if re.match(r"^\s*<[^>]+>", name):
        raise ValidationError(
            "Name the door without a direction tag; set direction aliases instead."
        )


def aliases_for(direction):
    """Return all configured synonyms for a declared direction."""
    from .frontier import offsets

    if direction in {"in", "out", "o", "outside"}:
        return ["in"] if direction == "in" else ["out", "o", "outside"]
    value = offsets().get(direction.casefold())
    if not value or value[3] not in {"planar", "vertical"}:
        raise ValidationError("Choose a compass direction, up or down.")
    return sorted(key for key, offset in offsets().items() if offset == value)


def declared(exit):
    """Read the declared layout direction, including on a detached archived exit."""
    from .frontier import offsets

    registry = offsets()
    for name in [exit.key, *exit.aliases.all()]:
        value = registry.get(name.casefold())
        if value and value[3] in {"planar", "vertical"}:
            return name.casefold()
    return None


def canonical(value):
    """Ignore only the cosmetic name of explicitly destination-following exits.

    IDs, endpoints, aliases and locks remain part of the agreement. Explicitly
    named doors retain their reviewed names. Building's managed fallback ``in``
    never reaches a stored record: services._exit_data leaves it out at the
    source, because it moves as a room's interiors change. This also works on stored JSON,
    without querying or trusting the current database to interpret a receipt.
    """
    if isinstance(value, list):
        return [canonical(item) for item in value]
    if isinstance(value, dict):
        return {
            key: canonical(item)
            for key, item in value.items()
            if not (
                key == "name"
                and "follows" in value
                and value["follows"] == value.get("target")
                and "id" in value
            )
        }
    return value


def equivalent(left, right):
    """Compare preserved routes by stable identity and reviewed structure."""
    return canonical(left) == canonical(right)


def synonyms():
    """Return the trigger sets that mean ``in`` and ``out`` in this game.

    Without Maps these are the literal words, plus ``o`` for ``out``. With
    Maps, each also holds its configured direction group's synonyms (for
    example a game's ``enter``).
    """
    from .map_nesting import direction_names

    return direction_names("in"), direction_names("out")


def triggers(names, words=None):
    """Return casefolded triggers, adding ``in``/``out`` for any of their synonyms.

    Args:
        names (iterable of str): An exit's key and aliases.
        words (tuple, optional): The ``(in, out)`` sets from synonyms(), to
            avoid rereading the direction table in a loop.

    Returns:
        set: The triggers, so that two exits clash when their sets intersect.
    """
    inward, outward = words or synonyms()
    found = {str(value).casefold() for value in names}
    if found & inward:
        found.add("in")
    if found & outward:
        found.add("out")
    return found


def answers(names, *, maps_exit, words=None):
    """Return the casefolded commands an exit with these names exposes.

    A stock exit answers only its literal key and aliases. A Maps exit answers
    every name in a direction group it declares, so its ``in`` also answers a
    game's ``enter``, and its ``enter`` also answers ``in``.

    Args:
        names (iterable of str): The exit's key and aliases.
        maps_exit (bool): Whether the exit builds its commands through Maps.
        words (tuple, optional): The ``(in, out)`` sets from synonyms().

    Returns:
        set: Two exits share a command when their sets intersect.
    """
    found = {str(value).casefold() for value in names}
    if maps_exit:
        for group in words or synonyms():
            if found & group:
                found |= group
    return found


def maps_exit_class():
    """Return MapsExitMixin when the installed Maps offers it, else None."""
    from .map_nesting import _maps_nesting

    if not _maps_nesting():
        return None
    from evennia_maps.typeclasses import MapsExitMixin

    return MapsExitMixin


def exposed(exit, names=None, words=None):
    """Return the commands one exit exposes; see answers().

    Args:
        exit (ObjectDB): The exit.
        names (iterable of str, optional): Its key and aliases, if already read.
        words (tuple, optional): The ``(in, out)`` sets from synonyms().
    """
    mixin = maps_exit_class()
    if names is None:
        names = [exit.key, *exit.aliases.all()]
    return answers(names, maps_exit=mixin is not None and isinstance(exit, mixin), words=words)


def check_names(source, name, aliases=(), *, exclude=None):
    """Check every new trigger against other door names and aliases.

    Every alias counts, Building's generated ones included: a room has at most
    one exit answering ``in`` and one answering ``out``. ``o`` counts as
    ``out``; with Maps installed, any ``in``/``out`` direction synonym counts
    as that trigger.
    """
    validate_name(name)
    words = synonyms()
    wanted = triggers([name, *aliases], words)
    for exit in ObjectDB.objects.filter(db_location=source, db_destination__isnull=False).exclude(
        pk=exclude
    ):
        if wanted & triggers([exit.key, *exit.aliases.all()], words):
            raise ValidationError("That door name or direction alias is already in use.")


def claims(source, *, exclude=None, ignore_managed=True):
    """Return what each exit in a room answers to, as reconcile and restore see it.

    Args:
        source (ObjectDB or int): The room.
        exclude (int, optional): An exit ID to leave out.
        ignore_managed (bool): Leave out the generated fallback ``in`` on the
            entrances of properties anchored in ``source``: reconcile_inward
            rewrites exactly those.

    Returns:
        dict: exit ID -> the set of commands it exposes (see answers()). A
            literal ``in`` or ``out`` is present when claimed; a Maps exit also
            claims ``in``/``out`` through any synonym of that direction group.
    """
    from .map_nesting import GENERATED_DIRECTION_CATEGORY, MANAGED_INWARD
    from .models import Property

    source_id = getattr(source, "pk", source)
    managed = (
        set(
            Property.objects.filter(anchor_id=source_id)
            .exclude(entrance=None)
            .values_list("entrance_id", flat=True)
        )
        if ignore_managed
        else set()
    )
    words = synonyms()
    result = {}
    for exit in ObjectDB.objects.filter(
        db_location_id=source_id, db_destination__isnull=False
    ).exclude(pk=exclude):
        names = [exit.key]
        for alias, category in exit.aliases.all(return_key_and_category=True):
            if (
                exit.pk in managed
                and alias == MANAGED_INWARD
                and category == GENERATED_DIRECTION_CATEGORY
            ):
                continue
            names.append(alias)
        result[exit.pk] = exposed(exit, names, words)
    return result


def follow_renames(sender, **kwargs):
    """Follow room renames without changing custom names or passage identity."""
    from .models import DraftDoor, FrontierConnection, Property

    # A rename signal also fires for exits, accounts and scripts.
    if not isinstance(sender, ObjectDB) or sender.destination or sender.location:
        return
    for exit in ObjectDB.objects.filter(db_destination=sender):
        if not exit.attributes.get(FOLLOW):
            continue
        source = exit.location
        if source is None:
            # Archived exits retain their source in the lifecycle snapshot.
            property = Property.objects.filter(entrance=exit).first()
            source = property.anchor if property else None
            if source is None:
                door = DraftDoor.objects.select_related("source__room").filter(exit=exit).first()
                source = door.source.room if door else None
            if source is None:
                connection = FrontierConnection.objects.filter(exit=exit).first()
                source = (
                    ObjectDB.objects.filter(pk=connection.data.get("source")).first()
                    if connection
                    else None
                )
        try:
            if source:
                check_names(source, sender.key, exclude=exit.pk)
            validate_name(sender.key)
        except ValidationError:
            exit.attributes.add(CLASH, sender.key)
            continue
        exit.attributes.remove(CLASH)
        exit.key = sender.key
        exit.at_cmdset_get(force_init=True)
    # Room names are independently part of a draft's exact candidate, so
    # authoring services still invalidate its version and agreements.
    # This receiver only updates the automatic door labels.


def warnings(project):
    """Report unusable labels and questionable geometry for review."""
    from .frontier import direction

    result = []
    for door in project.doors.select_related("source", "target", "exit"):
        if not door.exit:
            continue
        exit = door.exit
        if exit.attributes.get(CLASH):
            result.append(
                f"Door '{exit.key}' could not follow destination name "
                f"'{exit.attributes.get(CLASH)}': that name clashes with another door."
            )
        delta = (
            door.target.x - door.source.x,
            door.target.y - door.source.y,
            door.target.floor - door.source.floor,
        )
        label = declared(exit)
        if label and tuple(direction(label)[:3]) != delta:
            result.append(f"Door '{exit.key}' declares {label}, which disagrees with its cells.")
        if (
            delta == (0, 0, 0)
            or any(abs(value) > 1 for value in delta)
            or (delta[2] and (delta[0] or delta[1]))
        ):
            result.append(
                f"Door '{exit.key}' joins non-neighbouring rooms; it has no map-inferred direction label."
            )
    return result


def name_warnings(rooms):
    """Show a blocked automatic rename on the owning property's staff page."""
    return [
        f"Door '{exit.key}' could not follow destination name '{exit.attributes.get(CLASH)}': "
        "that name clashes with another door."
        for exit in ObjectDB.objects.filter(db_location__in=rooms, db_destination__isnull=False)
        if exit.attributes.get(CLASH)
    ]
