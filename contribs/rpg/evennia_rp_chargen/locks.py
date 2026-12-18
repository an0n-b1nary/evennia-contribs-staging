# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Build locks: edge and loadout freeze while a character is in a scene.

    unlocked --(IC pose, a resolved check, or +lock)--> locked
    locked --(+unlock, RP session end, or the idle TTL)--> unlocked

A pose while unlocked locks again, which covers "unlock, swap, re-lock". What
a lock freezes is `RP_CHARGEN_LOCK_SCOPES` (edge pips and loadout by default).
Draft sheets never lock: a player still building needs everything editable.

Locking and unlocking by hand are self-service and announced to the room, so
the norm doing the work is transparency rather than a staff gate. Automatic
locks and releases are told only to the character.

Hooks for the game:

- `note_ic_action(character)`: call it from the game's single pose listener
  (or its own pose method). chargen never connects to a pose signal itself.
- `check_resolved` (from evennia_rp_rules) is connected in `ready()`: a
  resolved check counts as IC action for the actor.
- With evennia_rptracker installed, its `rp_session_ended` releases the lock
  (`integrations/rptracker.py`).
- `RP_CHARGEN_LOCK_TTL` releases a lock that long after the last IC action,
  for solo posing that never makes a session and for games with no tracker.
  It's checked when the lock is read; no script runs.
- `frozen(character)` and `locked_message()` are for partner apps whose own
  state must freeze with the build (worn gear, for instance).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from evennia_rp_chargen import conf

logger = logging.getLogger("evennia")

ATTR_KEY = "rp_build_locks"
ATTR_CATEGORY = "rp_chargen"

POSE = "pose"
CHECK = "check"
MANUAL = "manual"
SESSION_END = "session ended"
IDLE = "idle"


@dataclass(frozen=True)
class LockState:
    locked: bool = False
    since: datetime | None = None
    last_action: datetime | None = None
    reason: str = ""


def _has_lockable_build(character) -> bool:
    from evennia_rp_chargen.models import CharacterBuild

    return (
        CharacterBuild.objects.filter(character_id=character.id)
        .exclude(status=CharacterBuild.Status.DRAFT)
        .exists()
    )


def _load(character) -> LockState:
    raw = character.attributes.get(ATTR_KEY, category=ATTR_CATEGORY, default=None)
    if not raw:
        return LockState()
    return LockState(
        locked=bool(raw.get("locked")),
        since=raw.get("since"),
        last_action=raw.get("last_action"),
        reason=raw.get("reason", ""),
    )


def _save(character, state: LockState) -> None:
    character.attributes.add(
        ATTR_KEY,
        {
            "locked": state.locked,
            "since": state.since,
            "last_action": state.last_action,
            "reason": state.reason,
        },
        category=ATTR_CATEGORY,
    )


def _expired(state: LockState, now: datetime) -> bool:
    ttl = conf.lock_ttl()
    if not state.locked or ttl is None:
        return False
    last = state.last_action or state.since
    return last is not None and now - last >= ttl


def state(character, *, notify=True) -> LockState:
    """The character's lock, releasing it first if the idle TTL has passed."""
    combat = character.attributes.get("build_lock", category="rp_combat")
    if combat:
        return LockState(locked=not combat.get("correction", False), reason="combat")
    current = _load(character)
    if _expired(current, timezone.now()):
        release(character, IDLE, notify=notify)
        return _load(character)
    return current


def is_locked(character) -> bool:
    return state(character).locked


def scope_locked(character, scope: str) -> bool:
    """Whether changes in `scope` ("pips", "loadout") are frozen right now."""
    combat = character.attributes.get("build_lock", category="rp_combat")
    if combat:
        return not combat.get("correction", False)
    return scope in conf.lock_scopes() and is_locked(character)


def frozen(character) -> bool:
    """Whether any part of the build is frozen right now.

    For partner apps whose own state hangs off the build, such as worn gear:
    they can't change at any moment when pips or loadout can't. Draft sheets
    never freeze.
    """
    combat = character.attributes.get("build_lock", category="rp_combat")
    if combat:
        return not combat.get("correction", False)
    return bool(conf.lock_scopes()) and is_locked(character) and _has_lockable_build(character)


def locked_message(character=None) -> str:
    """Give the correction command for the lock that currently owns the build."""
    if character is not None and character.attributes.get("build_lock", category="rp_combat"):
        return (
            "Your combat build is frozen. Clear pending exchanges, then use "
            "+combat/unlock for an announced correction and +combat/relock when finished."
        )
    return (
        f"Your {conf.locked_things()} are locked for the scene. "
        "Use +unlock first; the room is told."
    )


def _announce(character, room_text: str, self_text: str) -> None:
    character.msg(self_text)
    location = getattr(character, "location", None)
    if location is not None:
        # The only substitution is the actor's name; the text itself is ours.
        location.msg_contents(
            room_text, exclude=[character], mapping={"actor": character}, from_obj=character
        )


def lock(character, *, reason: str = MANUAL, announce: bool | None = None, notify=True) -> bool:
    """Lock the build. Returns False if it was already locked (the TTL clock still restarts).

    `announce` defaults to True for manual locks and False for automatic ones.
    """
    combat = character.attributes.get("build_lock", category="rp_combat")
    if combat:
        if reason == MANUAL:
            from evennia_rp_chargen.services import ChargenError

            raise ChargenError(
                "Use +combat/relock to validate and lock your corrected combat build."
            )
        return False
    now = timezone.now()
    current = state(character, notify=notify)
    if current.locked:
        _save(character, LockState(True, current.since, now, current.reason))
        return False
    _save(character, LockState(True, now, now, reason))
    things = conf.locked_things()
    should_announce = reason == MANUAL if announce is None else announce
    if should_announce:
        _announce(character, f"{{actor}} locks their {things}.", f"You lock your {things}.")
    elif notify:
        verb = "are" if " and " in things else "is"
        character.msg(
            f"Your {things} {verb} now locked for the scene. "
            "(+unlock to change them; the room is told.)"
        )
    return True


def unlock(character) -> bool:
    """Unlock by hand, announced to the room. Returns False if it wasn't locked."""
    if character.attributes.get("build_lock", category="rp_combat"):
        from evennia_rp_chargen.services import ChargenError

        raise ChargenError(
            "Use +combat/unlock for a combat build correction; clear pending exchanges first."
        )
    if not state(character).locked:
        return False
    _save(character, LockState())
    things = conf.locked_things()
    _announce(
        character,
        f"{{actor}} unlocks their {things}.",
        f"You unlock your {things}. Your next IC pose locks them again.",
    )
    return True


def release(character, reason: str, *, notify=True) -> bool:
    """Release without an announcement (session end, idle TTL). Tells the character."""
    if character.attributes.get("build_lock", category="rp_combat"):
        # Retire the underlying scene lock quietly; the combat marker still owns
        # the effective lock until correction or the fight releases it.
        _save(character, LockState())
        return False
    if not _load(character).locked:
        return False
    _save(character, LockState())
    if notify:
        _notify_released(character, reason)
    return True


def _route_opposed_feedback(character, account_id, message):
    """Deliver private opposed feedback to the same account's actual session."""
    if not account_id:
        return False
    from evennia.accounts.models import AccountDB

    from evennia_links.characters import account_ids

    if account_id not in account_ids(character):
        return False
    account = AccountDB.objects.filter(pk=account_id).first()
    if account is None:
        return False
    for session in account.sessions.all():
        try:
            if session.get_account() != account:
                continue
            puppet = account.get_puppet(session)
        except Exception:
            continue
        if puppet == character:
            if session.puppet == character and session in character.sessions.all():
                session.msg(message)
                return True
            continue
        if not apps.is_installed("evennia_npcs") or not puppet:
            continue
        try:
            if not puppet.tags.has("npc", category="npc_system"):
                continue
            if (
                puppet.account != account
                or session.puppet != puppet
                or session not in puppet.sessions.all()
            ):
                continue
            from evennia_npcs import services as npc_services

            record = npc_services.record_for(puppet)
            if (
                record
                and record.controller_id == character.pk
                and npc_services.can_play(character, record.blueprint)
            ):
                from evennia_npcs.integrations import require_scene_access

                require_scene_access(puppet, character)
                session.msg(message)
                return True
        except Exception:
            continue
    return False


def _notify_released(character, reason, *, account_id=None):
    things = conf.locked_things()
    why = {SESSION_END: "your RP session ended", IDLE: "no IC activity for a while"}.get(
        reason, reason
    )
    message = f"Your {things} unlocked: {why}."
    if not account_id:
        character.msg(message)
    else:
        _route_opposed_feedback(character, account_id, message)


def _notify_locked(character, *, account_id=None):
    things = conf.locked_things()
    verb = "are" if " and " in things else "is"
    message = f"Your {things} {verb} now locked for the scene. (+unlock to change them.)"
    if not account_id:
        character.msg(message)
    else:
        _route_opposed_feedback(character, account_id, message)


def note_ic_action(character) -> None:
    """An IC pose (or other IC action) happened: lock, or restart the idle clock.

    Cheap for characters without a finalized sheet: one indexed query, no writes.
    """
    if character is None or not _has_lockable_build(character):
        return
    lock(character, reason=POSE)


def on_check_resolved(sender, check=None, result=None, **kwargs) -> None:
    """A check locks its actor; opted-in opposed contests lock both sides."""
    actor = getattr(check, "actor", None)
    if check and getattr(check, "opposed", False) and check.context.get("opposed_contest"):
        objects = {}
        for character in (actor, getattr(check, "opponent", None)):
            if (
                hasattr(character, "attributes")
                and getattr(character, "id", None) is not None
                and _has_lockable_build(character)
            ):
                objects[character.pk] = character
        for character in objects.values():
            combat_locked = bool(character.attributes.get("build_lock", category="rp_combat"))
            expired = not combat_locked and _expired(_load(character), timezone.now())
            changed = lock(character, reason=CHECK, notify=False)
            if expired or changed:
                account_id = (
                    check.context.get("opposed_actor_controller_account_id")
                    if character == actor
                    else check.context.get("opposed_opponent_controller_account_id")
                )

                def notify(
                    character=character,
                    account_id=account_id,
                    expired=expired,
                    changed=changed,
                ):
                    if expired:
                        try:
                            _notify_released(character, IDLE, account_id=account_id)
                        except Exception:
                            logger.exception("Opposed contest lock release notification failed")
                    if changed:
                        try:
                            _notify_locked(character, account_id=account_id)
                        except Exception:
                            logger.exception("Opposed contest lock notification failed")

                transaction.on_commit(notify)
        return
    is_object = hasattr(actor, "attributes") and getattr(actor, "id", None) is not None
    if is_object and _has_lockable_build(actor):
        lock(actor, reason=CHECK)


__all__ = [
    "LockState",
    "frozen",
    "is_locked",
    "lock",
    "locked_message",
    "note_ic_action",
    "on_check_resolved",
    "release",
    "scope_locked",
    "state",
    "unlock",
]
