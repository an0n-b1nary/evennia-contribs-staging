# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The one region lore uses for a room: map overlay, ``+hint`` and passive discovery."""

from django.apps import apps
from django.conf import settings


def region_ids_by_room(room_ids):
    """
    ``{room_id: region_id}`` for the rooms in at least one live region, in one query.

    The flagged primary comes first, then the earliest membership, with pk
    breaking ties between rows created in the same transaction.

    Archived regions are excluded: a visitor cannot navigate to one, so it
    should not lend a room its lore. The filter has to be spelled out on the
    join, because querying through RegionMembership does not apply Region's
    default (archive-excluding) manager to the joined table. This deliberately
    differs from regions' ``RegionMembership.primary_for()``, which other
    packages use and which counts archived regions.

    Empty when the app at ``LORE_REGIONS_APP_LABEL`` is absent.
    """
    label = getattr(settings, "LORE_REGIONS_APP_LABEL", "evennia_regions")
    try:
        RegionMembership = apps.get_model(label, "RegionMembership")
    except LookupError:
        return {}
    rows = (
        RegionMembership.objects.filter(room_id__in=room_ids, region__is_archived=False)
        .order_by("room_id", "-is_primary", "created_at", "pk")
        .values_list("room_id", "region_id")
    )
    result = {}
    for room_id, region_id in rows:
        result.setdefault(room_id, region_id)
    return result


def region_id_for_room(room_id):
    """The region id for one room, or None. See :func:`region_ids_by_room`."""
    return None if room_id is None else region_ids_by_room([room_id]).get(room_id)
