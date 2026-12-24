# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Permission helpers and the shared scene reader policy for evennia_scenes.

``can_view_scene`` (one scene) and ``visible_scenes`` (its queryset form, for
lists) are the single answer to "may this character read this scene and its
log?" for the web views, the in-game commands and partners (Topics, Plots).

HTTP staff checks use the shared ``evennia_links.is_staff_user`` policy rather
than Django's ``is_staff`` flag. ``SCENES_STAFF_LOCK`` remains the lock for
in-game scene actions and authoring policy.

Usage::

    from evennia_scenes.permissions import is_staff_user, get_character_id, require_character

    if not is_staff_user(request):
        raise PermissionDenied

    character_id = require_character(request)  # raises PermissionDenied if no character
"""

from django.conf import settings
from django.core.exceptions import PermissionDenied

from evennia_links import is_staff_user as is_staff_user
from evennia_links.characters import web_character


def is_scene_staff(character) -> bool:
    """Return True if *character* passes ``SCENES_STAFF_LOCK`` (default ``cmd:perm(Builder)``).

    The in-game staff rule for scene actions: staff may run any scene, hold a
    seat in a private scene without an invite and read archived scenes by
    number. Any error checking the lock counts as not staff.
    """
    lock_expr = getattr(settings, "SCENES_STAFF_LOCK", "cmd:perm(Builder)")
    expr = lock_expr[4:] if lock_expr.startswith("cmd:") else lock_expr
    try:
        return bool(character.locks.check_lockstring(character, expr))
    except Exception:
        return False


def get_character_id(user) -> int | None:
    """Return the ObjectDB pk of the character *user* acts as on the web.

    Resolved by ``evennia_links.characters.web_character``: a live puppet is
    preferred but not required, so a visitor who is not connected in-game
    still acts as a character from their account. Returns None if the user is
    unauthenticated or has no character.
    """
    character = web_character(user)
    return character.pk if character else None


def require_character(request) -> int:
    """Return the ObjectDB pk of the acting character, or raise PermissionDenied.

    Use for write actions (form submits, POSTs) that require a character identity.

    Raises:
        PermissionDenied: if unauthenticated, or logged in but has no character.
    """
    character_id = get_character_id(request.user)
    if character_id is None:
        raise PermissionDenied("A character is required for this action.")
    return character_id


def can_view_scene(scene, character_id, *, staff=False, staff_sees_archived=False):
    """Return True if *character_id* (or staff) may read *scene* and its log.

    The single per-scene reader rule for the web views, the in-game commands
    and partners (Topics, Plots). Readable when the tier is web-readable
    (fail-closed membership, see ``Scene.WEB_READABLE_PRIVACY``), or when the
    viewer is staff, the scene's creator, or an invited participant. Archived
    scenes are unreadable for everyone; ``staff_sees_archived=True`` is the
    in-game exception that lets *staff only* open an archived scene by number
    or entry id. Web callers never pass it.
    """
    if scene.is_archived and not (staff and staff_sees_archived):
        return False
    if staff or scene.is_web_readable(scene.privacy):
        return True
    # Checked before the creator comparison: a creatorless scene has
    # creator_id None, and None == None must not open it to anonymous viewers.
    if character_id is None:
        return False
    if scene.creator_id == character_id:
        return True
    return scene.participants.filter(character_id=character_id, is_invited=True).exists()


def visible_scenes(character_id, *, staff=False):
    """Non-archived scenes *character_id* may read: the queryset form of can_view_scene.

    Lists use this so filtering happens in the database (a sliced list still
    fills from older readable scenes). Archived scenes are never included,
    staff included; there is no staff_sees_archived here on purpose. Callers
    chain ``.filter()`` and ordering onto the result.
    """
    from django.db.models import Exists, OuterRef, Q

    from evennia_scenes.models import Scene, SceneParticipant

    qs = Scene.objects.all()
    if staff:
        return qs
    readable = Q(privacy__in=Scene.WEB_READABLE_PRIVACY)
    if character_id is not None:
        # Only with a real viewer: Q(creator_id=None) would match every
        # creatorless scene (the same trap as in can_view_scene).
        readable |= Q(creator_id=character_id) | Q(
            Exists(
                SceneParticipant.objects.filter(
                    scene_id=OuterRef("pk"), character_id=character_id, is_invited=True
                )
            )
        )
    return qs.filter(readable)
