# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The optional Maps boundary of Building property promotion."""

from importlib.util import find_spec

from django.apps import apps
from django.conf import settings
from evennia.utils.utils import class_from_module

GENERATED_DIRECTION_CATEGORY = "building_generated_direction"


def property_boundary(anchor, entry, entrance_name):
    """Create the named doors and return the retained attachment intent, if any."""
    from .services import _exit

    spaces = None
    inbound, outbound = ("in",), ("out", "o")
    if apps.is_installed("evennia_maps") and find_spec("evennia_maps.nesting") is not None:
        from evennia_maps.direction import default_boundary_aliases
        from evennia_maps.nesting import retained_space
        from evennia_maps.typeclasses import MapsExitMixin

        spaces = retained_space(anchor.pk, entry.pk)
        if spaces:
            exit_class = (
                getattr(settings, "BASE_EXIT_TYPECLASS", "evennia.objects.objects.DefaultExit")
                or settings.BASE_OBJECT_TYPECLASS
            )
            if isinstance(exit_class, str):
                exit_class = class_from_module(exit_class, settings.TYPECLASS_PATHS)
            if issubclass(exit_class, MapsExitMixin):
                defaults = default_boundary_aliases()
                inbound = tuple(alias for alias in inbound if alias not in defaults)
                outbound = tuple(alias for alias in outbound if alias not in defaults)
    entrance = _exit(anchor, entry, entrance_name, generated_aliases=inbound)
    departure = _exit(
        entry,
        anchor,
        outward=True,
        aliases=("outside",),
        generated_aliases=outbound,
    )
    intent = (anchor.pk, entry.pk, spaces) if spaces else None
    return entrance, departure, intent


def attach_properties(properties):
    """Initialize all finalized Maps relationships before listeners see a Property."""
    initialized = [(property, intent) for property, intent in properties if intent is not None]
    if not initialized:
        return
    from evennia_maps.nesting import attach_retained_spaces

    from .models import Property

    attach_retained_spaces(intent for _, intent in initialized)
    ids = [property.pk for property, _ in initialized]
    Property.objects.filter(pk__in=ids).update(nesting_initialized=True)
    for property, _ in initialized:
        property.nesting_initialized = True


def refresh_property_anchors(anchor_ids):
    """Refresh cached sibling commands when an archived doorway leaves or rejoins."""
    if apps.is_installed("evennia_maps") and find_spec("evennia_maps.exit_commands") is not None:
        from evennia_maps.exit_commands import schedule_refresh

        schedule_refresh(anchor_ids, expand=False)
