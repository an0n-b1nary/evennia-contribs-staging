# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Close challenges when their setter's RP session ends."""

from importlib import import_module

from django.utils import timezone

from evennia_rp_contest.expiry import close_for_setter, expire_for_participant


def on_session_ended(sender, session=None, **kwargs):
    character = getattr(session, "character", None)
    if character is not None:
        close_for_setter(character)
        from evennia_rptracker.models import RPSession

        persisted = (
            RPSession.objects.filter(pk=session.pk).values("source_type", "ended_at").first()
            if getattr(session, "pk", None)
            else None
        )
        source_type = (
            persisted["source_type"] if persisted else getattr(session, "source_type", None)
        )
        if source_type == RPSession.Source.ROOM:
            ended_at = (
                (persisted and persisted["ended_at"])
                or getattr(session, "ended_at", None)
                or timezone.now()
            )
            expire_for_participant(character, ended_at=ended_at)


def connect(app_config):
    signals = import_module(f"{app_config.name}.signals")
    signals.rp_session_ended.connect(on_session_ended, dispatch_uid="rp_contest.session_end")
