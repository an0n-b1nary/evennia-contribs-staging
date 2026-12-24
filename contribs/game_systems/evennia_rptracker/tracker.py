# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
RPTracker session manager.

Manages the runtime logic for detecting and tracking RP sessions. This
module is the single integration point called from your Character typeclass's
pose hook and disconnect hook. See README for the full integration recipe.

Architecture:
- A module-level dict (_active_sessions) keyed by character.id holds
  lightweight session state for the hot path, avoiding a DB query per pose.
- record_rp_activity(character, room) is the entry point, called on every
  qualifying pose.
- DB writes are batched: pose_count is flushed every RPTRACKER_POSE_FLUSH_THRESHOLD
  poses or on session end, not on every individual pose.
- RPIdleCheckScript (Evennia Script) runs periodically to close idle sessions.
- flush_all_sessions() is called on graceful server shutdown.
- recover_orphaned_sessions() is called on startup to close any ACTIVE sessions
  that were left open by a crash.

In-memory state per character entry in _active_sessions:
{
    "status": "pending" | "active",
    "session_id": int | None,       # RPSession.pk once activated
    "room_id": int,                  # Room pk where tracking started
    "started_at": float,             # Unix timestamp when tracking began
    "last_pose_at": float,           # Unix timestamp of most recent pose
    "pose_count": int,               # Total poses in this tracking cycle
    "pending_pose_count": int,       # Poses not yet flushed to the DB
    "partner_pose_counts": dict,     # {partner_char_id: int} approximate
    "findable": bool | None,         # owner findable at every pose so far
    "partner_findable": dict,        # {partner_char_id: bool | None}, likewise
}

Findability is sampled from evennia_social on every pose (see
findability.py) and is sticky: one unfindable sample makes the session's
flag False for good, and a False sample on an active session is written
through at once rather than waiting for the next batched flush. Without
Social every sample is None (not recorded).

Activation threshold: RPTRACKER_SESSION_ACTIVATION_POSES poses from the
character AND at least 1 other character in the room whose last_pose_time
is within the past RPTRACKER_PARTNER_ACTIVE_WINDOW seconds.

Tests that need a different threshold value should patch the module global
directly (e.g. ``tracker.SESSION_ACTIVATION_POSES = 1``), not override
settings — the constants are resolved at import time.
"""

import logging
import time
from datetime import UTC, datetime

from django.conf import settings
from django.utils import timezone

from evennia_rptracker import findability

logger = logging.getLogger("evennia")

# ---------------------------------------------------------------------------
# Constants — resolved from settings at import time.
# ---------------------------------------------------------------------------

SESSION_IDLE_TIMEOUT = getattr(settings, "RPTRACKER_SESSION_IDLE_TIMEOUT", 3600)
PARTNER_ACTIVE_WINDOW = getattr(settings, "RPTRACKER_PARTNER_ACTIVE_WINDOW", 3600)
SESSION_ACTIVATION_POSES = getattr(settings, "RPTRACKER_SESSION_ACTIVATION_POSES", 2)
POSE_FLUSH_THRESHOLD = getattr(settings, "RPTRACKER_POSE_FLUSH_THRESHOLD", 5)

# ---------------------------------------------------------------------------
# In-memory session state
# ---------------------------------------------------------------------------

_active_sessions = {}  # character.id -> state dict
_SCENE_UNSET = object()


def _make_pending_state(room_id, partner_ids, findable=None, partner_findable=None):
    """Return a fresh pending state dict for a new tracking entry.

    Args:
        room_id (int): The room's pk.
        partner_ids: Ids of the partners active at the first pose.
        findable (bool or None): The owner's findability sample.
        partner_findable (dict or None): ``{partner_id: bool | None}`` samples.
    """
    now = time.time()
    partner_findable = partner_findable or {}
    return {
        "status": "pending",
        "session_id": None,
        "room_id": room_id,
        "started_at": now,
        "last_pose_at": now,
        "pose_count": 1,
        "pending_pose_count": 0,
        "partner_pose_counts": {pid: 0 for pid in partner_ids},
        "findable": findable,
        "partner_findable": {pid: partner_findable.get(pid) for pid in partner_ids},
    }


def _combine(recorded, sample):
    """Fold one findability sample into a recorded flag.

    False wins (one unfindable moment is enough to keep the session off
    players' maps), then None (not recorded), then True.
    """
    if recorded is False or sample is False:
        return False
    if recorded is None or sample is None:
        return None
    return True


def _record_findability(state, char_id, partners, sample):
    """Fold this pose's samples into ``state``.

    Args:
        state (dict): The character's tracking state.
        char_id (int): The posing character's id.
        partners (dict): ``{partner_id: obj}`` active at this pose.
        sample (dict): ``{pk: bool | None}`` from ``findability.recorded``.

    Returns:
        bool: True if the owner or a partner turned False with this pose.
    """
    turned_false = False
    before = state.get("findable")
    state["findable"] = _combine(before, sample.get(char_id))
    turned_false |= before is not False and state["findable"] is False
    seen = state.setdefault("partner_findable", {})
    for pid in partners:
        if pid in seen:
            before = seen[pid]
            seen[pid] = _combine(before, sample.get(pid))
            turned_false |= before is not False and seen[pid] is False
        else:
            seen[pid] = sample.get(pid)
            turned_false |= seen[pid] is False
    return turned_false


def _as_datetime(timestamp):
    """A unix timestamp as a datetime the database accepts under USE_TZ."""
    value = datetime.fromtimestamp(timestamp, tz=UTC)
    return value if settings.USE_TZ else timezone.make_naive(value)


# ---------------------------------------------------------------------------
# Partner detection
# ---------------------------------------------------------------------------


def _get_active_partners(character, room, now):
    """Return the characters who are actively posing in the room.

    "Actively posing" means: the character is in the room, is a puppeted
    object (has an account), has a ``last_pose_time`` attribute set, and
    that pose was within RPTRACKER_PARTNER_ACTIVE_WINDOW seconds ago.
    NPCs (tagged ``"npc"`` in category ``"npc_system"``) are excluded.

    Args:
        character: The posing Character (excluded from results).
        room: The Room object.
        now (float): Current unix timestamp.

    Returns:
        dict: ``{character_id: character}`` for each active partner.
    """
    from evennia_links.guests import is_guest

    cutoff = now - PARTNER_ACTIVE_WINDOW
    partners = {}
    for obj in room.contents:
        if obj is character:
            continue
        if not hasattr(obj, "last_pose_time"):
            continue
        if obj.tags.get("npc", category="npc_system"):
            continue
        last_pose = getattr(obj, "last_pose_time", None)
        if last_pose and last_pose > cutoff and not is_guest(obj):
            partners[obj.id] = obj
    return partners


def _get_active_partner_ids(character, room, now):
    """Return a set of character IDs who are actively posing in the room.

    See ``_get_active_partners``.
    """
    return set(_get_active_partners(character, room, now))


# ---------------------------------------------------------------------------
# DB operations
# ---------------------------------------------------------------------------


def _drop_if_stale(char_id, state):
    """Drop an active entry whose RPSession row no longer exists.

    The row can vanish under a surviving in-memory entry: a rolled-back test
    transaction, a manual DB purge, or a crash between activation and flush.
    Anything that then writes a row referencing the session (a partner sync,
    or a scene link from an rp_activity_recorded listener) inserts a dangling
    FK, which detonates later at commit time under SQLite's deferred FK checks
    (surfaced when other apps' test suites ran with game glue feeding
    record_rp_activity() inside rolled-back transactions).

    Returns:
        bool: True if the entry was stale and has been dropped.
    """
    from evennia_rptracker.models import RPSession

    if RPSession.objects.filter(pk=state["session_id"]).exists():
        return False
    _active_sessions.pop(char_id, None)
    return True


def _flush_session(char_id, state):
    """Persist the pending pose count for an active session to the DB.

    Also records the session's findability and its last pose time
    (``last_activity_at``, so a session's RP time ends at its last pose, not
    at the idle timeout that closed it), and syncs RPSessionPartner records
    with current partner_pose_counts and partner findability. Resets
    pending_pose_count to 0.

    A stale entry (see _drop_if_stale) is dropped instead; the next
    record_rp_activity() starts a fresh pending state.
    """
    from evennia_rptracker.models import RPSession, RPSessionPartner

    session_id = state.get("session_id")
    if not session_id:
        return

    if _drop_if_stale(char_id, state):
        return

    pending = state.get("pending_pose_count", 0)
    updates = {"findable": state.get("findable")}
    if state.get("last_pose_at"):
        updates["last_activity_at"] = _as_datetime(state["last_pose_at"])
    try:
        from django.db.models import F

        if pending > 0:
            updates["pose_count"] = F("pose_count") + pending
        RPSession.objects.filter(pk=session_id).update(**updates)
    except Exception:
        logger.exception("RPTracker: failed to flush session #%s", session_id)
    state["pending_pose_count"] = 0
    partner_findable = state.get("partner_findable", {})

    from evennia.objects.models import ObjectDB

    partner_names = {}
    if state["partner_pose_counts"]:
        for obj in ObjectDB.objects.filter(pk__in=state["partner_pose_counts"].keys()).only(
            "pk", "db_key"
        ):
            partner_names[obj.pk] = obj.db_key

    for partner_id, p_count in state["partner_pose_counts"].items():
        try:
            obj, created = RPSessionPartner.objects.get_or_create(
                session_id=session_id,
                partner_id=partner_id,
                defaults={
                    "pose_count": p_count,
                    "partner_name": partner_names.get(partner_id, ""),
                    "findable": partner_findable.get(partner_id),
                },
            )
            if not created:
                changed = False
                if obj.pose_count != p_count:
                    obj.pose_count = p_count
                    changed = True
                if not obj.partner_name and partner_id in partner_names:
                    obj.partner_name = partner_names[partner_id]
                    changed = True
                if obj.findable != partner_findable.get(partner_id):
                    obj.findable = partner_findable.get(partner_id)
                    changed = True
                if changed:
                    obj.save(update_fields=["pose_count", "partner_name", "findable"])
        except Exception:
            logger.exception(
                "RPTracker: failed to sync partner %s for session #%s",
                partner_id,
                session_id,
            )


def _activate_session(char_id, character, room, state):
    """Transition a pending tracking entry to an active RPSession in the DB.

    The first flush follows at once, so an active session always has its
    partners, findability and last pose time on record.
    """
    from evennia_rptracker.models import RPSession
    from evennia_rptracker.signals import rp_session_started

    try:
        session = RPSession.objects.create(
            character=character,
            character_name=character.key,
            room=room,
            room_name=room.key if room else "",
            account_id_snapshot=getattr(getattr(character, "account", None), "pk", None),
            status=RPSession.Status.ACTIVE,
            findable=state.get("findable"),
        )
        session.activated_at = timezone.now()
        session.save(update_fields=["activated_at"])
    except Exception:
        logger.exception("RPTracker: failed to create RPSession for character %s", char_id)
        return

    state["status"] = "active"
    state["session_id"] = session.pk
    _flush_session(char_id, state)

    try:
        rp_session_started.send(sender=RPSession, session=session)
    except Exception:
        logger.exception("RPTracker: rp_session_started signal failed for session #%s", session.pk)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def record_rp_activity(character, room, *, scene_id=_SCENE_UNSET):
    """Main entry point — call from your Character's pose hook.

    Skips non-IC rooms (``room.room_type != "ic"``) and NPC characters
    (``character.tags.get("npc", category="npc_system")``).

    Character must expose ``last_pose_time`` (float unix timestamp) so
    partner detection can determine which characters are actively posing.

    Args:
        character: The posing Character typeclass instance.
        room: The Room typeclass instance (character.location).
    """
    from evennia_links.guests import is_guest

    if is_guest(character):
        return
    if getattr(room, "room_type", "ic") != "ic":
        return
    if character.tags.get("npc", category="npc_system"):
        return

    now = time.time()
    char_id = character.id
    partners = _get_active_partners(character, room, now)
    partner_ids = set(partners)
    # One room visibility check for the owner and every partner together.
    sample = findability.recorded([character, *partners.values()])

    def fresh_state():
        return _make_pending_state(room.pk, partner_ids, sample.get(char_id), sample)

    if char_id not in _active_sessions:
        _active_sessions[char_id] = fresh_state()
        return

    state = _active_sessions[char_id]

    if state["room_id"] != room.pk:
        if state["status"] == "active":
            end_session(char_id, manual=False)
        _active_sessions[char_id] = fresh_state()
        return

    state["last_pose_at"] = now
    state["pose_count"] += 1

    for pid in partner_ids:
        state["partner_pose_counts"][pid] = state["partner_pose_counts"].get(pid, 0) + 1
    turned_false = _record_findability(state, char_id, partners, sample)

    if state["status"] == "pending":
        if state["pose_count"] >= SESSION_ACTIVATION_POSES and partner_ids:
            _activate_session(char_id, character, room, state)
            if state["status"] == "active":
                _fire_activity_signal(character, state, room, scene_id=scene_id)
        return

    if state["status"] == "active":
        # Listeners must never see a session_id with no row behind it; this
        # pose starts over as the first of a new pending state instead.
        if _drop_if_stale(char_id, state):
            _active_sessions[char_id] = fresh_state()
            return
        state["pending_pose_count"] += 1
        # An unfindable moment is written at once, not behind the batch.
        if turned_false or state["pending_pose_count"] >= POSE_FLUSH_THRESHOLD:
            _flush_session(char_id, state)
        _fire_activity_signal(character, state, room, scene_id=scene_id)


def _fire_activity_signal(character, state, room, *, scene_id=_SCENE_UNSET):
    """Fire rp_activity_recorded for an active session."""
    from evennia_rptracker.signals import rp_activity_recorded

    try:
        kwargs = {
            "sender": character.__class__,
            "character": character,
            "session_id": state["session_id"],
            "room": room,
        }
        if scene_id is not _SCENE_UNSET:
            kwargs["scene_id"] = scene_id
        rp_activity_recorded.send(**kwargs)
    except Exception:
        logger.exception(
            "RPTracker: rp_activity_recorded signal failed for session #%s",
            state.get("session_id"),
        )


def end_session(character_id, manual=False):
    """End the tracked session for a character.

    Call from your Character's disconnect hook (``at_post_unpuppet``) and
    from the +activity/end command handler.

    Args:
        character_id (int): The character's DB id.
        manual (bool): True if triggered by the player via +activity/end.
    """
    state = _active_sessions.pop(character_id, None)
    if not state:
        return

    session_id = state.get("session_id")
    if not session_id:
        return

    _flush_session(character_id, state)

    from evennia_rptracker.models import RPSession
    from evennia_rptracker.signals import rp_session_ended

    try:
        session = RPSession.objects.get(pk=session_id)
    except RPSession.DoesNotExist:
        return

    session.complete(manual=manual)

    if manual:
        _check_manual_end_flag(session)

    try:
        rp_session_ended.send(sender=RPSession, session=session)
    except Exception:
        logger.exception("RPTracker: rp_session_ended signal failed for session #%s", session_id)


def _check_manual_end_flag(session):
    """Auto-flag if the character has too many manual session ends today."""
    from django.conf import settings
    from django.utils import timezone

    from evennia_rptracker.models import RPSession

    threshold = getattr(settings, "RPTRACKER_MANUAL_END_ABUSE_COUNT", 3)
    today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    manual_today = RPSession.objects.filter(
        character=session.character,
        source_type=session.source_type,
        ended_manually=True,
        ended_at__gte=today_start,
    ).count()
    if manual_today >= threshold:
        session.flag(
            reason=(
                f"Auto-flag: {manual_today} manual session ends today "
                f"(threshold: {threshold}). Review for session-splitting."
            )
        )


def get_active_session_id(character_id):
    """Return the RPSession PK for a character's active session, or None."""
    state = _active_sessions.get(character_id)
    if state and state["status"] == "active":
        return state["session_id"]
    return None


def get_session_state(character_id):
    """Return a copy of the in-memory state for a character, or None."""
    state = _active_sessions.get(character_id)
    if state is None:
        return None
    return dict(state)


def recent_posers(room_ids, window, *, now=None):
    """Who has posed recently in each room, from in-memory state only.

    Read by the map's "RP happening now" overlay. No query and no change to
    the state: each entry is copied once, and an entry missing any field
    is skipped. Only activated sessions count; a pending entry has no
    session row, so the flagged and private-scene rules couldn't apply to it.

    The web server runs in the Evennia Server process, so a web request
    reads the same dict the pose hook writes. A web server in another
    process sees nothing here.

    Args:
        room_ids: Room pks to answer for.
        window (float): Seconds; a pose exactly ``window`` ago still counts.
        now (float, optional): Unix time; defaults to the current time.

    Returns:
        dict: ``{room_id: {character_id: session_id}}``; rooms with no
        recent poser are absent.
    """
    now = time.time() if now is None else now
    wanted = set(room_ids or ())
    found = {}
    if not wanted:
        return found
    # list() takes the items in one step, so a pose on the reactor thread
    # can't change the dict's size mid-iteration.
    for char_id, state in list(_active_sessions.items()):
        state = dict(state)
        if state.get("status") != "active" or not state.get("session_id"):
            continue
        room_id = state.get("room_id")
        last_pose_at = state.get("last_pose_at")
        if room_id not in wanted or last_pose_at is None:
            continue
        if now - last_pose_at <= window:
            found.setdefault(room_id, {})[char_id] = state["session_id"]
    return found


# ---------------------------------------------------------------------------
# Idle check
# ---------------------------------------------------------------------------


def _check_idle_sessions():
    """Close sessions idle for longer than RPTRACKER_SESSION_IDLE_TIMEOUT."""
    now = time.time()
    cutoff = now - SESSION_IDLE_TIMEOUT
    timed_out = [
        char_id
        for char_id, state in list(_active_sessions.items())
        if state["last_pose_at"] < cutoff
    ]
    for char_id in timed_out:
        state = _active_sessions.get(char_id)
        if not state:
            continue
        if state["status"] == "active":
            end_session(char_id, manual=False)
        else:
            _active_sessions.pop(char_id, None)
    from evennia_rptracker.channel_tracker import check_idle_sessions

    check_idle_sessions(now)


# ---------------------------------------------------------------------------
# Server lifecycle hooks
# ---------------------------------------------------------------------------


def flush_all_sessions():
    """Persist all in-memory sessions and mark them COMPLETED.

    Call from ``at_server_stop()`` in your server startup/shutdown module.
    """
    for char_id in list(_active_sessions.keys()):
        end_session(char_id, manual=False)
    from evennia_rptracker.channel_tracker import flush_all_sessions as flush_channels

    flush_channels()


def recover_orphaned_sessions():
    """Mark orphaned ACTIVE sessions as COMPLETED on startup.

    Call from ``at_server_start()`` in your server startup/shutdown module.
    """
    from django.utils import timezone

    from evennia_rptracker.models import RPSession

    orphans = RPSession.objects.filter(
        status=RPSession.Status.ACTIVE, source_type=RPSession.Source.ROOM
    )
    count = orphans.count()
    if count:
        logger.info(
            "RPTracker: recovering %d orphaned ACTIVE session(s) from previous run.",
            count,
        )
        orphans.update(status=RPSession.Status.COMPLETED, ended_at=timezone.now())
    from django.db.models.functions import Coalesce

    RPSession.objects.filter(
        status=RPSession.Status.ACTIVE, source_type=RPSession.Source.CHANNEL
    ).update(
        status=RPSession.Status.COMPLETED,
        ended_at=Coalesce("last_activity_at", "activated_at", "started_at"),
    )


# ---------------------------------------------------------------------------
# IC-channel collection (independent of room tracking)
# ---------------------------------------------------------------------------


def record_rp_channel_activity(character, channel):
    """Record one accepted IC message; see channel_tracker for session rules."""
    from evennia_rptracker.channel_tracker import record_rp_channel_activity as record

    return record(character, channel)


# ---------------------------------------------------------------------------
# Evennia Script: idle check runner
# ---------------------------------------------------------------------------
#
# The RPIdleCheckScript class lives in scripts.py, NOT here. tracker.py is
# imported eagerly during Django's app-loading phase (via __init__.py), at
# which point evennia.DefaultScript may not yet be available — subclassing it
# would fail or bind to None. scripts.py is imported lazily (only when
# create_script() resolves the dotted path at server start, by which point
# evennia is fully initialized), so the Script class is always built against
# a real DefaultScript.


def ensure_idle_check_running():
    """Create the RPIdleCheckScript if it is not already running.

    Call from ``at_server_start()``. Safe to call multiple times.
    """
    from evennia.utils.search import search_script

    existing = search_script("rp_idle_check")
    if not existing:
        from evennia.utils.create import create_script

        create_script(
            "evennia_rptracker.scripts.RPIdleCheckScript",
            key="rp_idle_check",
            persistent=True,
            autostart=True,
        )
        logger.info("RPTracker: idle check Script started.")
