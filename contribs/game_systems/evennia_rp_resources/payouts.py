# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Staff-approved plot budgets, frozen at conclusion and safely retryable."""

import logging

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from evennia_links.characters import playable_characters
from evennia_links.guests import is_guest

from . import conf, notices
from .models import PlotPayoutReceipt, PlotPayoutRun, PlotThreadResourcePayout
from .services import ResourceError, _quantity, definition, grant

logger = logging.getLogger("evennia")


EDITABLE_STATUSES = ("proposed", "active")


def awaiting_approval():
    """Return the plots whose payout budget staff can approve now, or None without Plots.

    A plot is listed once however many of its resources wait. This only reads and
    does not check permissions: call it for staff.
    """
    if not apps.is_installed("evennia_plots"):
        return None
    waiting = PlotThreadResourcePayout.objects.filter(approved_by_id__isnull=True)
    return (
        apps.get_model("evennia_plots", "PlotThread")
        .objects.filter(pk__in=waiting.values("thread_id"), status__in=EDITABLE_STATUSES)
        .exclude(pk__in=PlotPayoutRun.objects.values("thread_id"))
        .order_by("plot_number")
    )


def awaiting_approval_count():
    """Return how many plots have a payout awaiting approval, or None without Plots."""
    plots = awaiting_approval()
    return None if plots is None else plots.count()


def plot_for(actor, plot_id, *, staff=False, mutable=False):
    if is_guest(actor):
        raise ResourceError("Guests cannot manage plot rewards.")
    if not apps.is_installed("evennia_plots"):
        raise ResourceError("Plots is not installed.")
    model = apps.get_model("evennia_plots", "PlotThread")
    plot = model.objects.select_for_update().filter(pk=plot_id).first()
    if not plot or not (conf.is_staff(actor) or (not staff and plot.is_owner(actor))):
        raise ResourceError("Only plot owners or staff may manage this payout.")
    if mutable and (
        plot.status not in EDITABLE_STATUSES
        or PlotPayoutRun.objects.filter(thread_id=plot.pk).exists()
    ):
        raise ResourceError("The plot award is frozen; use logged staff adjustments.")
    return plot


@transaction.atomic
def propose(actor, plot_id, key, quantity):
    plot_for(actor, plot_id, mutable=True)
    _quantity(quantity)
    if quantity > 2**63 - 1:
        raise ResourceError("Payout quantity exceeds the supported range.")
    resource = definition(key)
    row, _ = PlotThreadResourcePayout.objects.update_or_create(
        thread_id=plot_id,
        resource=resource,
        defaults={"quantity": quantity, "set_by_id": actor.pk, "approved_by_id": None},
    )
    return row


@transaction.atomic
def approve(actor, plot_id):
    plot_for(actor, plot_id, staff=True, mutable=True)
    rows = list(
        PlotThreadResourcePayout.objects.filter(thread_id=plot_id).select_related("resource")
    )
    if not rows or any(row.resource.archived for row in rows):
        raise ResourceError("Supply a budget of active resources before approval.")
    PlotThreadResourcePayout.objects.filter(pk__in=[row.pk for row in rows]).update(
        approved_by_id=actor.pk
    )
    return len(rows)


@transaction.atomic
def remove(actor, plot_id, key):
    plot_for(actor, plot_id, mutable=True)
    PlotThreadResourcePayout.objects.filter(thread_id=plot_id, resource__key=key).delete()


@transaction.atomic
def on_concluded(sender, thread, **kwargs):
    # Conclude holds the plot row lock, shared with budget editing. No owner or
    # Thread lead becomes a participant merely by holding that role.
    if PlotPayoutRun.objects.filter(thread_id=thread.pk).exists():
        return
    rows = list(
        PlotThreadResourcePayout.objects.filter(thread_id=thread.pk).select_related("resource")
    )
    if not rows:
        return
    if any(not row.approved_by_id or row.resource.archived for row in rows):
        raise ResourceError("Approve all payout resources before concluding this plot.")
    active = list(
        thread.participants.filter(is_active=True)
        .order_by("character_id")
        .values("character_id", "character_name")
    )
    # One roster sweep; the host eligibility hook only sees this plot's participants.
    ids = {row["character_id"] for row in active}
    predicate = conf.hook("RP_ECONOMY_ELIGIBLE")
    eligible = {
        character.pk
        for character in playable_characters(
            lambda character: character.pk in ids and (predicate is None or predicate(character))
        )
    }
    recipients = [row for row in active if row["character_id"] in eligible]
    run = PlotPayoutRun.objects.create(
        thread_id=thread.pk,
        plot_name=thread.name,
        amounts={row.resource.key: row.quantity for row in rows},
        approvals={row.resource.key: row.approved_by_id for row in rows},
        recipients=recipients,
    )
    PlotPayoutReceipt.objects.bulk_create(
        [PlotPayoutReceipt(run=run, **recipient) for recipient in recipients]
    )
    # Delivery failures never undo a conclusion: the durable snapshot can retry.
    transaction.on_commit(lambda: deliver(run.pk))


def deliver(run_id):
    result = {"paid": [], "skipped": [], "errors": {}}
    for receipt_id, character_id in PlotPayoutReceipt.objects.filter(
        run_id=run_id, paid_at__isnull=True, skipped=False
    ).values_list("pk", "character_id"):
        try:
            with transaction.atomic():
                # Character first, matching the holdings service and economy.
                character = notices.lock_character(character_id)
                receipt = (
                    PlotPayoutReceipt.objects.select_for_update()
                    .select_related("run")
                    .get(pk=receipt_id)
                )
                if receipt.paid_at or receipt.skipped:
                    continue
                if character is None:
                    receipt.skipped = True
                    receipt.save(update_fields=["skipped"])
                    result["skipped"].append(receipt.character_id)
                    continue
                for key, quantity in receipt.run.amounts.items():
                    grant(
                        character,
                        key,
                        quantity,
                        "payout",
                        allow_archived=True,
                        thread_id=receipt.run.thread_id,
                        by=receipt.run.approvals[key],
                        note=f"Plot award: {receipt.run.plot_name}",
                        details={"payout_run": run_id, "receipt": receipt.pk},
                    )
                receipt.paid_at = timezone.now()
                receipt.save(update_fields=["paid_at"])
                notices.stage_award(character, plot=receipt)
                result["paid"].append(character.pk)
        except Exception as exc:
            logger.exception("Resource plot payout %s receipt %s failed", run_id, receipt_id)
            result["errors"][receipt_id] = str(exc)
    return result


def retry(actor, plot_id):
    with transaction.atomic():
        plot_for(actor, plot_id, staff=True)
        run = PlotPayoutRun.objects.filter(thread_id=plot_id).first()
        if run is None:
            raise ResourceError(
                "No frozen award exists; unbudgeted and historical plots are not backfilled."
            )
    return deliver(run.pk)
