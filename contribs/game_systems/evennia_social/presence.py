# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Presence: whether a character can be found from afar.

Each character has one visibility, stored in its ``presence_visibility``
Attribute (``SocialCharacterMixin.presence_visibility``):

- ``findable`` (default): shown wherever presence is shown.
- ``unfindable``: unlisted. Hidden from every *remote* presence surface:
  ``who``, ``+where``, ``+hangouts`` counts, a web map's who's-here and the
  public web. Any character may choose it.

Only these two visibility values are supported. A legacy stored value of
``dark`` is read as ``unfindable`` and left unchanged until the character
chooses a supported setting.

Being in the same room always reveals a character: presence is privacy from
people who aren't there, not invisibility. Staff see unfindable characters
with a marker.

Every presence surface asks this module, so the settings can't disagree:
``is_findable(character, viewer)`` for location surfaces and
``is_listed(character, viewer)`` for online lists. Web code with no
in-game viewer uses ``is_publicly_findable`` / ``is_publicly_listed``; web
code with a viewer passes it through ``web_viewer`` first. Surfaces that
check many characters at once use ``findable_among``, which asks the room
visibility policy about all their rooms at once.
"""

from evennia_links.travel import room_visibility, room_visibility_many
from evennia_social.social import is_staff

FINDABLE = "findable"
UNFINDABLE = "unfindable"
VISIBILITIES = (FINDABLE, UNFINDABLE)
ATTRIBUTE = "presence_visibility"


def visibility(character):
    """The character's effective visibility: ``findable`` or ``unfindable``."""
    if character is None:
        return FINDABLE
    stored = character.attributes.get(ATTRIBUTE, default=None)
    if stored == "dark":
        return UNFINDABLE
    return stored if stored in VISIBILITIES else FINDABLE


def set_visibility(character, value):
    """
    Store a visibility.

    Raises:
        ValueError: for a value other than ``findable`` or ``unfindable``.
    """
    if value not in VISIBILITIES:
        raise ValueError(f"unknown visibility {value!r}")
    if value == FINDABLE:
        character.attributes.remove(ATTRIBUTE)
    else:
        character.attributes.add(ATTRIBUTE, value)


def _sees_through(character, viewer):
    if viewer is None:
        return False
    if viewer == character or is_staff(viewer):
        return True
    location = getattr(viewer, "location", None)
    return location is not None and location == getattr(character, "location", None)


def is_findable(character, viewer=None):
    """Whether ``viewer`` may see where ``character`` is."""
    if _sees_through(character, viewer):
        return True
    room = getattr(character, "location", None)
    if room is not None and room_visibility(room, viewer) is False:
        return False
    return visibility(character) == FINDABLE


def findable_among(characters, viewer=None):
    """
    The pks of ``characters`` that ``viewer`` may see the whereabouts of.

    The batch form of ``is_findable``, with the same answer for each
    character. The room visibility policy (``LINKS_ROOM_VISIBILITY``) may
    query the database, so it is asked about every room once, together
    (``room_visibility_many``): a policy with a batch form then costs the
    same however many rooms there are.

    Args:
        characters: Iterable of characters.
        viewer: As for ``is_findable``.

    Returns:
        set: Primary keys of the findable characters.
    """
    found = set()
    remote = []
    for character in characters:
        if character is None:
            continue
        if _sees_through(character, viewer):
            found.add(character.pk)
        else:
            remote.append(character)
    rooms = [getattr(character, "location", None) for character in remote]
    hidden = {
        pk
        for pk, answer in room_visibility_many([r for r in rooms if r is not None], viewer).items()
        if answer is False
    }
    for character, room in zip(remote, rooms, strict=True):
        if room is not None and room.pk in hidden:
            continue
        if visibility(character) == FINDABLE:
            found.add(character.pk)
    return found


def web_viewer(viewer):
    """
    The viewer a web surface should pass to ``is_findable``.

    The same-room exception is for someone who is there. A web visitor's
    character counts as there only while it is connected in game: Evennia
    moves a character out of the world when it goes offline, but a game may
    leave offline characters standing in rooms, and browsing the website as
    one of those is not being there.

    Args:
        viewer: The character the visitor plays on the website, or None.

    Returns:
        The viewer when it is connected in game, else None (the public rule).
    """
    if viewer is None or not viewer.sessions.count():
        return None
    return viewer


def is_listed(character, viewer=None):
    """Whether ``viewer`` may see that ``character`` is online at all."""
    return visibility(character) == FINDABLE or _sees_through(character, viewer)


def is_publicly_findable(character):
    """``is_findable`` for a viewer who is in no room and not staff (the public web)."""
    return is_findable(character)


def is_publicly_listed(character):
    """``is_listed`` for a viewer who is in no room and not staff (the public web)."""
    from evennia_links.guests import is_guest

    if is_guest(character):
        return False
    return visibility(character) == FINDABLE


def staff_marker(character):
    """``" (unfindable)"`` or ``""``, for staff-facing lists."""
    current = visibility(character)
    return " (unfindable)" if current == UNFINDABLE else ""
