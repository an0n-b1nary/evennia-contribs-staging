# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The staff review queue, defined once for its page, its command and its count.

These functions only read. They do not check permissions: call them for staff.
"""

from django.conf import settings

from evennia_lore.models import LoreEntry


def submissions():
    """Return every entry submitted for publication, oldest first."""
    return LoreEntry.objects.filter(status=LoreEntry.Status.SUBMITTED).order_by("created_at")


def affirmation_requests():
    """Return the published entries whose authors asked staff to affirm them."""
    return LoreEntry.objects.filter(
        status=LoreEntry.Status.PUBLISHED, affirmation=LoreEntry.Affirmation.REQUESTED
    ).order_by("entry_number")


def review_submissions():
    """Return the submissions the review page shows: none unless approval is required."""
    if not getattr(settings, "LORE_REQUIRE_APPROVAL", False):
        return LoreEntry.objects.none()
    return submissions()


def review_count():
    """Return how many entries the review page shows, in both of its sections."""
    return review_submissions().count() + affirmation_requests().count()
