# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
The tracker's one bridge to evennia_social's presence rules.

Social is optional. When it is installed it owns every presence decision
(whether a character can be found from afar), and the tracker asks it here
rather than reading presence Attributes itself, so the tracker and Social
can't disagree. When it is absent every answer is ``None``: findability is
unknown, and callers fail closed for players.

The app label is fixed at ``evennia_social``; there is no setting for it, as
for the channel ``who`` list.
"""

from django.apps import apps

SOCIAL_APP = "evennia_social"


def presence():
    """
    Social's presence module, or None when evennia_social is not installed.

    Returns:
        module or None: ``evennia_social.presence``.
    """
    if not apps.is_installed(SOCIAL_APP):
        return None
    from evennia_social import presence as module

    return module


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
