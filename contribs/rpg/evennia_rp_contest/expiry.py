# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Public expiry hooks for a game, optional partners and an idle sweep."""

from django.db.models import Q
from django.utils import timezone

from evennia_rp_contest import conf
from evennia_rp_contest.models import Challenge, OpposedInvitation
from evennia_rp_contest.services import close_challenge


def _close(queryset, reason):
    return sum(close_challenge(challenge, reason=reason) for challenge in queryset)


def sweep_idle(*, room=None, now=None):
    """Close idle challenges and expire opposed invites at action boundaries."""
    now = now or timezone.now()
    count = 0
    ttl = conf.idle_ttl()
    if ttl is not None:
        cutoff = now - ttl
        queryset = Challenge.objects.filter(
            status=Challenge.Status.OPEN,
            last_activity__lte=cutoff,
        )
        if room is not None:
            queryset = queryset.filter(room=room)
        count += sum(close_challenge(c, reason="idle", idle_before=cutoff) for c in queryset)

    ttl = conf.opposed_ttl()
    invitations = OpposedInvitation.objects.filter(status=OpposedInvitation.Status.PENDING)
    if room is not None:
        invitations = invitations.filter(room=room)
    if ttl is not None:
        invitations = invitations.filter(created_at__lte=now - ttl)
        count += invitations.update(status=OpposedInvitation.Status.EXPIRED, ended_at=now)

    # Scene/session signals are synchronous but a missed or replayed signal is
    # not the expiry contract. Read their persisted state before any action.
    from evennia_rp_contest.opposed import _answer_error

    candidates = OpposedInvitation.objects.filter(status=OpposedInvitation.Status.PENDING)
    if room is not None:
        candidates = candidates.filter(room=room)
    for invitation in candidates:
        if _answer_error(invitation, now):
            count += OpposedInvitation.objects.filter(
                pk=invitation.pk, status=OpposedInvitation.Status.PENDING
            ).update(status=OpposedInvitation.Status.EXPIRED, ended_at=now)
    return count


def close_for_setter(character):
    return _close(
        Challenge.objects.filter(set_by=character, status=Challenge.Status.OPEN), "session_end"
    )


def expire_for_participant(character, *, ended_at=None):
    """Expire consent when a real room RP session ends for either subject."""
    ended_at = ended_at or timezone.now()
    return OpposedInvitation.objects.filter(
        Q(challenger=character) | Q(challenged=character),
        status=OpposedInvitation.Status.PENDING,
        created_at__lte=ended_at,
    ).update(status=OpposedInvitation.Status.EXPIRED, ended_at=ended_at)


def expire_for_scene(scene_id, *, ended_at=None, replay=False):
    """Expire pending consent associated with a closed or deleted scene."""
    invitations = OpposedInvitation.objects.filter(
        scene_id=scene_id, status=OpposedInvitation.Status.PENDING
    )
    if replay and ended_at is not None:
        invitations = invitations.filter(created_at__lte=ended_at)
    return invitations.update(
        status=OpposedInvitation.Status.EXPIRED, ended_at=ended_at or timezone.now()
    )


def close_for_scene(scene_id, *, include_opposed=True, ended_at=None):
    count = _close(
        Challenge.objects.filter(scene_id=scene_id, status=Challenge.Status.OPEN), "scene_closed"
    )
    if include_opposed:
        count += expire_for_scene(scene_id, ended_at=ended_at)
    return count
