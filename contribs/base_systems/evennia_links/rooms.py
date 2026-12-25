# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Room rights without a dependency on an ownership package.

LINKS_ROOM_PERMISSION is a dotted callable(actor, room, action) -> bool.
LINKS_ROOM_OWNER is a dotted callable(room) -> character or None. Providers
are authoritative; missing/broken configured providers fail closed. With no
provider, permissions use Evennia control access and ownership is unknown.
Staff overrides belong to the caller's existing policy, not this helper.
"""

import logging

from django.conf import settings

from .collect import resolve_dotted

_log = logging.getLogger("evennia")
ACTIONS = frozenset(
    {"describe", "configure", "lock", "admit", "install", "manage_places", "transfer", "decorate"}
)

_scene_run_resolver = None


def active_scene_reference(room):
    """Read the room's persisted, uncategorized ``active_scene_id`` integer.

    Hosts may provide ``get_active_scene_reference()`` for a custom binding
    contract. Ordinary Evennia ``AttributeProperty`` values are read from a
    fresh scalar Attribute row so a stale handler cache cannot change which
    scene an accepted action refers to.
    """
    if room is None or not getattr(room, "pk", None):
        return None
    custom_getter = getattr(room, "get_active_scene_reference", None)
    if callable(custom_getter):
        value = custom_getter()
    else:
        descriptor = getattr(type(room), "active_scene_id", None)
        if isinstance(descriptor, property):
            value = getattr(room, "active_scene_id", None)
        else:
            from evennia.objects.models import ObjectDB
            from evennia.utils.dbserialize import from_pickle

            raw = (
                ObjectDB.objects.filter(
                    pk=room.pk,
                    db_attributes__db_key="active_scene_id",
                    db_attributes__db_category__isnull=True,
                )
                .values_list("db_attributes__db_value", flat=True)
                .first()
            )
            value = from_pickle(raw) if raw is not None else None
    return value if type(value) is int and value > 0 else None


def register_scene_run_resolver(callback):
    """Register the optional Scenes scalar run-revision reader."""
    global _scene_run_resolver
    if not callable(callback):
        raise TypeError("Scene run resolver must be callable.")
    if (
        _scene_run_resolver is not None
        and _scene_run_resolver is not callback
        and getattr(_scene_run_resolver, "__module__", None)
        != getattr(callback, "__module__", None)
    ):
        # Django may reconstruct AppConfigs in tests. The same public provider
        # may be registered more than once, but an unrelated provider cannot
        # silently replace it.
        raise ValueError("A different scene run resolver is already registered.")
    _scene_run_resolver = callback


def scene_run_revision(scene_id):
    """Return an active scene's run revision, or None without an optional provider."""
    if type(scene_id) is not int or scene_id <= 0 or _scene_run_resolver is None:
        return None
    try:
        revision = _scene_run_resolver(scene_id)
    except Exception:
        _log.error("evennia_links: scene run resolver failed")
        return None
    return revision if type(revision) is int and revision > 0 else None


def can(actor, room, action):
    """Whether an actor has one of ACTIONS here. Unknown actions deny."""
    if actor is None or room is None or not isinstance(action, str) or action not in ACTIONS:
        return False
    if action == "decorate":
        from .atmosphere import can_decorate

        return can_decorate(actor, room)
    try:
        path = getattr(settings, "LINKS_ROOM_PERMISSION", None)
        if not path:
            return bool(room.access(actor, "control"))
        provider = resolve_dotted(path) if isinstance(path, str) else path
        if not callable(provider) or provider is can:
            raise ValueError("Invalid room permission provider")
        return bool(provider(actor, room, action))
    except Exception:
        _log.exception("evennia_links: room permission lookup failed; denying %s", action)
        return False


def owner_of(room, *, include_inactive=False):
    """The owning character, or None. Control access does not imply ownership."""
    if room is None:
        return None
    try:
        path = getattr(settings, "LINKS_ROOM_OWNER", None)
        if not path:
            return None
        provider = resolve_dotted(path) if isinstance(path, str) else path
        if not callable(provider) or provider is owner_of:
            raise ValueError("Invalid room owner provider")
        owner = provider(room, include_inactive=True) if include_inactive else provider(room)
        if owner is not None:
            from evennia.objects.models import ObjectDB

            if not isinstance(owner, ObjectDB) or not owner.pk:
                raise ValueError("Room owner must be a saved ObjectDB or None")
        return owner
    except Exception:
        _log.exception("evennia_links: room owner lookup failed; returning no owner")
        return None


def is_live(room):
    """Hosts can suspend room effects without deleting their objects or layers."""
    try:
        path = getattr(settings, "LINKS_ROOM_LIVE", None)
        provider = resolve_dotted(path) if isinstance(path, str) else path
        return bool(provider(room)) if path else True
    except Exception:
        _log.exception("evennia_links: room lifecycle lookup failed; suspending effects")
        return False


def lock_state(room):
    """Serialize a consumer with host ownership/lifecycle mutations.

    Call inside atomic before locking item objects. Provider failures propagate
    so a mutation cannot proceed with an unprotected permission snapshot.
    """
    path = getattr(settings, "LINKS_ROOM_LOCK", None)
    if path:
        callback = resolve_dotted(path) if isinstance(path, str) else path
        callback(room)


def owned_room_ids(character):
    """Optional bulk ownership lookup for cap consumers; None means fallback."""
    path = getattr(settings, "LINKS_OWNED_ROOMS", None)
    if not path:
        return None
    try:
        callback = resolve_dotted(path) if isinstance(path, str) else path
        ids = list(callback(character))
        if any(type(pk) is not int or pk <= 0 for pk in ids):
            raise ValueError("Owned rooms must be saved positive integer ids")
        return ids
    except Exception:
        _log.exception("evennia_links: bulk ownership lookup failed; returning no rooms")
        return []
