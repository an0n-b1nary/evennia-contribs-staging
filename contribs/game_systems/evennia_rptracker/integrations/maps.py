# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
RPTracker -> Maps tile overlays: where roleplay is happening, and where it has been.

evennia_maps asks its installed partners once per map render, via the
``collect_tile_overlays`` collector signal, and this module answers for
tracked roleplay. Install both contribs and the live map's "Active now" and
"Recent activity" layers use it; uninstall either and the map renders
without it ("Recent activity" then counts scenes).

Both keys carry markers and numbers only, never who is posing.

Overlay keys
------------
``rp_now``
    ``{room_id: True}`` for rooms where roleplay is happening now: at least
    two characters in the room, each with an activated session there, who
    have posed within ``RPTRACKER_ACTIVE_NOW_WINDOW`` seconds (default 900).
    For players, each of those characters must be findable to the viewer
    (evennia_social's presence rules, with the same-room exception only
    for a viewer connected in game), and flagged sessions and sessions
    linked to a scene that isn't web-readable never count. Without
    evennia_social, players get ``{}``: findability is unknown, so tracked
    roleplay stays hidden. Staff see every room with two recent posers.
    The key is always present when the provider runs.
``recent_rp_seconds``
    ``{room_id: int}``: seconds of roleplay in the room over the last 90
    days, with overlapping sessions counted once (the union of their
    intervals). A session runs from activation to its last pose. For
    players a session counts only if it was recorded as findable
    throughout, along with at least one partner, and it is neither flagged
    nor linked to a scene that isn't web-readable; sessions recorded
    before findability was (or without evennia_social) never count. Staff
    count every activated room session. Rooms with none are absent.

    The key's presence is the contract: present, even as ``{}``, means the
    tracker answers the "Recent activity" weight; absent means the map falls
    back to ``recent_scene_count``. Players get it only when evennia_social
    is installed; staff always do.

"Web-readable" is evennia_scenes' ``Scene.WEB_READABLE_PRIVACY``, read from
the current scene row, so a later privacy change applies to past sessions
too. Archived scenes (hidden by the scenes manager) count as not
web-readable. A deleted scene's links are removed with it, so its sessions
count as unlinked. Without evennia_scenes, every remaining link counts as
not web-readable.

Connected from EvenniaRptrackerConfig.ready(), gated on evennia_maps being
installed. Neither evennia_maps nor evennia_social is imported here.
"""

from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from evennia_rptracker import findability, tracker

#: The "Recent activity" window; the same 90 days as evennia_scenes' heatmap.
RECENT_ACTIVITY_DAYS = 90

#: Default for ``RPTRACKER_ACTIVE_NOW_WINDOW``, in seconds.
DEFAULT_ACTIVE_NOW_WINDOW = 900


def hidden_scene_links():
    """
    Scene links whose scene a player may not read on the web.

    Returns:
        QuerySet: ``RPSessionSceneLink`` rows. Without the scenes app (or a
        Scene model with ``WEB_READABLE_PRIVACY``), every link: fail closed.
    """
    from evennia_rptracker.models import RPSessionSceneLink

    links = RPSessionSceneLink.objects.all()
    label = getattr(settings, "RPTRACKER_SCENES_APP_LABEL", "evennia_scenes")
    try:
        scene_model = apps.get_model(label, "Scene")
    except (LookupError, ValueError):
        return links
    readable = getattr(scene_model, "WEB_READABLE_PRIVACY", None)
    if readable is None:
        return links
    return links.exclude(scene_id__in=scene_model.objects.filter(privacy__in=readable).values("pk"))


def countable_sessions(queryset, *, staff):
    """
    The sessions a map overlay may count for this audience.

    The one privacy filter both overlay keys share: staff see everything;
    players never see flagged sessions or sessions linked to a scene that
    isn't web-readable.

    Args:
        queryset: An ``RPSession`` queryset.
        staff (bool): Whether the viewer is staff.

    Returns:
        QuerySet: The filtered queryset (one SQL statement with subqueries).
    """
    if staff:
        return queryset
    from evennia_rptracker.models import RPSession

    return queryset.exclude(status=RPSession.Status.FLAGGED).exclude(
        pk__in=hidden_scene_links().values("session_id")
    )


def _rp_now(room_ids, *, staff, viewer, social):
    """``{room_id: True}`` for rooms with roleplay happening now."""
    if not staff and social is None:
        return {}
    # Read per call, not at import like the hot-path constants, so a game
    # (or a test) can change it with override_settings.
    window = getattr(settings, "RPTRACKER_ACTIVE_NOW_WINDOW", DEFAULT_ACTIVE_NOW_WINDOW)
    candidates = tracker.recent_posers(room_ids, window)
    if not candidates:
        return {}
    from evennia.objects.models import ObjectDB

    from evennia_rptracker.models import RPSession

    claimed = {
        session_id: (char_id, room_id)
        for room_id, posers in candidates.items()
        for char_id, session_id in posers.items()
    }
    rows = countable_sessions(
        RPSession.objects.filter(
            pk__in=claimed, source_type=RPSession.Source.ROOM, activated_at__isnull=False
        ),
        staff=staff,
    )
    # A state is trusted only if its row belongs to the same character and
    # room: a stale state can name a session id now used by someone else.
    confirmed = {
        char_id: room_id
        for pk, char_id, room_id in rows.order_by().values_list("pk", "character_id", "room_id")
        if claimed[pk] == (char_id, room_id)
    }
    if len(confirmed) < 2:
        return {}
    # Someone who walked away without posing again is no longer there.
    characters = [
        character
        for character in ObjectDB.objects.filter(pk__in=confirmed)
        if character.db_location_id == confirmed[character.pk]
    ]
    if not staff:
        visible = findability.findable_to(characters, viewer) or set()
        characters = [character for character in characters if character.pk in visible]
    per_room = {}
    for character in characters:
        room_id = confirmed[character.pk]
        per_room[room_id] = per_room.get(room_id, 0) + 1
    return {room_id: True for room_id, count in per_room.items() if count >= 2}


def _union_seconds(intervals):
    """Total seconds covered by ``(start, end)`` intervals sorted by start."""
    total = 0.0
    current_start = current_end = None
    for start, end in intervals:
        if end <= start:
            continue
        if current_end is None or start > current_end:
            if current_end is not None:
                total += (current_end - current_start).total_seconds()
            current_start, current_end = start, end
        elif end > current_end:
            current_end = end
    if current_end is not None:
        total += (current_end - current_start).total_seconds()
    return int(total)


def _recent_rp_seconds(room_ids, *, staff):
    """``{room_id: seconds}`` of roleplay in the last RECENT_ACTIVITY_DAYS."""
    from evennia_rptracker.models import RPSession, RPSessionPartner

    now = timezone.now()
    cutoff = now - timedelta(days=RECENT_ACTIVITY_DAYS)
    sessions = RPSession.objects.filter(
        source_type=RPSession.Source.ROOM,
        room_id__in=room_ids,
        activated_at__isnull=False,
        activated_at__lt=now,
    ).filter(Q(ended_at__gte=cutoff) | Q(ended_at__isnull=True, status=RPSession.Status.ACTIVE))
    sessions = countable_sessions(sessions, staff=staff)
    if not staff:
        sessions = sessions.filter(findable=True).filter(
            Exists(RPSessionPartner.objects.filter(session=OuterRef("pk"), findable=True))
        )
    # A session's time ends at its last pose. ended_at also includes the idle
    # timeout (or a restart) that closed it, so it is only the fallback.
    rows = (
        sessions.annotate(end=Coalesce("last_activity_at", "ended_at"))
        .order_by("room_id", "activated_at")
        .values_list("room_id", "activated_at", "end")
    )
    by_room = {}
    for room_id, activated_at, end in rows:
        start = max(activated_at, cutoff)
        end = min(end or now, now)
        by_room.setdefault(room_id, []).append((start, end))
    seconds = {room_id: _union_seconds(intervals) for room_id, intervals in by_room.items()}
    return {room_id: value for room_id, value in seconds.items() if value > 0}


def provide(sender, room_ids, staff, viewer=None, **kwargs):
    """
    ``collect_tile_overlays`` receiver: see the module docstring for the keys.

    Flat in tile count. ``recent_rp_seconds`` is one query. ``rp_now`` reads
    the tracker's in-memory state and makes no query unless a requested
    room has a recent poser; then it makes two (sessions, characters) plus
    Social's room visibility check for all rooms with posers at once (fixed
    with a batch room policy, as evennia-building's). The SVG map
    and the room panel also run this provider; neither shows these keys.
    """
    room_ids = list(set(room_ids or ()))
    if not room_ids:
        return {}
    social = findability.presence()
    result = {"rp_now": _rp_now(room_ids, staff=staff, viewer=viewer, social=social)}
    if staff or social is not None:
        result["recent_rp_seconds"] = _recent_rp_seconds(room_ids, staff=staff)
    return result
