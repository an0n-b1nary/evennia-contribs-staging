# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The staff ticket queue, defined once for its page, its command and its counts.

These functions only read. They do not check permissions: call them for staff.
"""

from django.db.models import OuterRef, Subquery

from evennia_jobs.models import Job, JobStatus, RequestSubmission


def open_jobs():
    """Return every ticket that is not closed, most urgent and then oldest first."""
    return Job.objects.by_priority().exclude(status=JobStatus.CLOSED)


def pending_requests(form_key=None):
    """Return the request forms staff can decide now.

    Only the latest revision on an open ticket can be decided, and only while it
    has neither a decision nor a withdrawal.

    Args:
        form_key (str, optional): Return only requests made with this form.

    Returns:
        QuerySet: Matching `RequestSubmission` rows, at most one per ticket.
    """
    latest = RequestSubmission.objects.filter(job_id=OuterRef("job_id")).order_by("-revision")
    rows = RequestSubmission.objects.filter(
        pk=Subquery(latest.values("pk")[:1]),
        decision__isnull=True,
        withdrawal__isnull=True,
    ).exclude(job__status=JobStatus.CLOSED)
    return rows if form_key is None else rows.filter(form_key=form_key)


def open_count():
    """Return how many tickets are open."""
    return open_jobs().count()


def unassigned_count():
    """Return how many open tickets nobody holds, including any whose assignee was deleted."""
    return open_jobs().filter(assignee__isnull=True).count()


def assigned_count(character):
    """Return how many open tickets `character` holds, or None without a character."""
    if character is None:
        return None
    return open_jobs().filter(assignee_id=character.pk).count()


def pending_request_count():
    """Return how many request forms await a decision."""
    return pending_requests().count()
