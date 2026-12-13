"""Optional authoritative room travel/visibility policy, independent of ownership.

None means unmanaged: the caller retains its established policy. Configured
providers must return True, False or None; errors deny. No partner imports.
"""

import logging

from django.conf import settings

from .collect import resolve_dotted

logger = logging.getLogger("evennia")


def _answer(setting, actor, room):
    path = getattr(settings, setting, None)
    if not path:
        return None
    try:
        provider = resolve_dotted(path)
        result = (
            provider(room, actor) if setting == "LINKS_ROOM_VISIBILITY" else provider(actor, room)
        )
        if result is not None and type(result) is not bool:
            raise ValueError("Room policy must return True, False or None")
        return result
    except Exception:
        logger.exception("%s failed; denying room access", setting)
        return False


def travel_permission(actor, room):
    return _answer("LINKS_ROOM_TRAVEL", actor, room)


def room_visibility(room, viewer=None):
    return _answer("LINKS_ROOM_VISIBILITY", viewer, room)


def room_visibility_many(rooms, viewer=None):
    """
    ``room_visibility`` for many rooms: ``{room.pk: True | False | None}``.

    A ``LINKS_ROOM_VISIBILITY`` policy may offer a batch form as its ``many``
    attribute: called once as ``many(rooms, viewer)``, it returns a
    ``{room.pk: answer}`` dict with the same answers the policy gives room
    by room, so a surface asking about many rooms needn't cost a query per
    room. Without one, each room is asked in turn. A batch that raises,
    leaves out a room or answers anything but True, False or None denies
    every room.
    """
    rooms = {room.pk: room for room in rooms if room is not None}
    path = getattr(settings, "LINKS_ROOM_VISIBILITY", None)
    if not rooms or not path:
        return dict.fromkeys(rooms)
    try:
        many = getattr(resolve_dotted(path), "many", None)
    except Exception:
        logger.exception("LINKS_ROOM_VISIBILITY failed; denying room access")
        return dict.fromkeys(rooms, False)
    if many is None:
        return {pk: room_visibility(room, viewer) for pk, room in rooms.items()}
    try:
        answers = many(list(rooms.values()), viewer)
        result = {pk: answers[pk] for pk in rooms}
        if any(value is not None and type(value) is not bool for value in result.values()):
            raise ValueError("Room policy must return True, False or None")
        return result
    except Exception:
        logger.exception("LINKS_ROOM_VISIBILITY batch failed; denying room access")
        return dict.fromkeys(rooms, False)
