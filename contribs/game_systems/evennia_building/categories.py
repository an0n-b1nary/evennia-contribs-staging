# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Derive the proposal category from the existing project kind and purpose."""

from collections.abc import Mapping

PRIVATE_RESIDENCE = "Private residence"
PUBLIC_SHOP_OR_HANGOUT = "Public shop or hangout"
GRID_EXPANSION = "Grid expansion"
UNCLASSIFIED = "Unclassified"


def category_label(kind, purpose):
    """Return the display category for an existing project kind and purpose.

    A missing kind is the historical interior representation. Frontier kind
    takes precedence over purpose, including old frontier drafts with an
    interior purpose.
    """
    if kind == "frontier":
        return GRID_EXPANSION
    if kind is None or kind == "interior":
        if purpose == "home":
            return PRIVATE_RESIDENCE
        if purpose == "shop":
            return PUBLIC_SHOP_OR_HANGOUT
    return UNCLASSIFIED


def snapshot_category_label(snapshot):
    """Return the display category recorded by a saved candidate snapshot."""
    if not isinstance(snapshot, Mapping):
        return UNCLASSIFIED
    return category_label(snapshot.get("kind"), snapshot.get("purpose"))
