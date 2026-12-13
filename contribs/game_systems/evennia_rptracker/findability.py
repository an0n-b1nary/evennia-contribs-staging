# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
The tracker's one bridge to evennia_social's presence rules.

Social is optional. When it is installed it owns every presence decision
(whether a character can be found from afar), and the tracker asks it here
rather than reading presence Attributes itself, so the tracker and Social
can't disagree. When it is absent, or older than the 0.12.0 that added the
batch helpers asked for here, every answer is ``None``: findability is
unknown, and callers fail closed for players. Room RP tracking itself never
depends on Social.

An older Social is possible because the ``social`` extra pins its version
only when a game selects that extra.

The app label is fixed at ``evennia_social``; there is no setting for it, as
for the channel ``who`` list.
"""

import logging

from django.apps import apps

SOCIAL_APP = "evennia_social"

#: The presence helpers the tracker calls, added in evennia_social 0.12.0.
REQUIRED = ("findable_among", "web_viewer")

logger = logging.getLogger("evennia")
_warned = False


def presence():
    """
    Social's presence module, or None when evennia_social is not installed
    or predates the helpers in ``REQUIRED`` (warned once per process).

    Returns:
        module or None: ``evennia_social.presence``.
    """
    global _warned
    if not apps.is_installed(SOCIAL_APP):
        return None
    from evennia_social import presence as module

    if all(callable(getattr(module, name, None)) for name in REQUIRED):
        return module
    if not _warned:
        _warned = True
        logger.warning(
            "evennia_rptracker: evennia_social is older than 0.12.0; findability is not "
            "recorded and players see no tracked RP on the map until it is upgraded."
        )
    return None


def recorded(characters):
    """
    Sample whether each character can be found by the public right now.

    The tracker stores this on sessions while they run. A character in a
    room the public may not see counts as not findable.

    Args:
        characters: Iterable of characters, usually all in one room.

    Returns:
        dict: ``{pk: True | False}``, or ``{pk: None}`` for every character
        when Social is absent (not recorded).
    """
    characters = [c for c in characters if c is not None]
    module = presence()
    if module is None:
        return {c.pk: None for c in characters}
    found = module.findable_among(characters)
    return {c.pk: c.pk in found for c in characters}


def findable_to(characters, viewer):
    """
    The pks of ``characters`` a web visitor may see the whereabouts of.

    Args:
        characters: Iterable of characters.
        viewer: The character the visitor plays on the website, or None. A
            viewer not connected in game counts as the public
            (``presence.web_viewer``).

    Returns:
        set or None: The findable pks, or None when Social is absent.
    """
    module = presence()
    if module is None:
        return None
    return module.findable_among(characters, module.web_viewer(viewer))
