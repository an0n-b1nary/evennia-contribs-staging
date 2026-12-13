from .access import managed_access, managed_access_many


def room_visibility(room, viewer=None):
    """True/False for managed rooms, None for host-owned visibility policy."""
    return managed_access(room, viewer, scope="maps")


def room_visibility_many(rooms, viewer=None):
    """``room_visibility`` for many rooms: ``{room.pk: True | False | None}``.

    Evennia Links' ``room_visibility_many`` finds it as ``room_visibility.many``,
    so a surface asking about many rooms costs a fixed number of queries.
    """
    return managed_access_many(rooms, viewer, scope="maps")


room_visibility.many = room_visibility_many
