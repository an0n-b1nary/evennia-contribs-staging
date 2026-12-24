# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Backfill only positively evidenced legacy Board deliveries."""

import hashlib
import json
import re
from typing import ClassVar

from django.db import migrations
from django.utils.dateparse import parse_datetime

_BOARD_EVENT = re.compile(r"^boards-(?P<subscription>[1-9][0-9]*)-(?P<post>[1-9][0-9]*)$")
_TOPIC_EVENT = re.compile(r"^topic-follow-(?P<outbox>[1-9][0-9]*)$")
_BOARD_MODEL = "evennia_boards.post"


def _matches_event(receipt, event):
    data = {
        "event_id": event.event_id,
        "occurred_at": event.occurred_at.isoformat(),
        "subject": event.subject,
        "actors": event.actors,
        "payload": event.payload,
        "replacement_key": event.replacement_key,
        "action_kind": event.action_kind,
    }
    fingerprint = hashlib.sha256(
        json.dumps(data, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    return event.event_id == receipt.event_id and fingerprint == receipt.fingerprint


def _activity(apps, alias, *, account_id, post_id, board_id, anchor):
    Activity = apps.get_model("evennia_notices", "BoardPostActivity")
    key = f"{post_id}:{anchor.isoformat()}" if anchor else f"legacy:{post_id}"
    defaults = {"post_id": post_id, "board_id": board_id, "post_created_at": anchor}
    row, _ = Activity.objects.using(alias).get_or_create(
        account_id=account_id,
        post_key=key,
        defaults=defaults,
    )
    if board_id is not None and row.board_id is None:
        Activity.objects.using(alias).filter(pk=row.pk).update(board_id=board_id)
        row.board_id = board_id
    return row


def _delivery(
    apps, alias, *, activity, account_id, receipt, event, source, item_id=None, evidence=()
):
    Delivery = apps.get_model("evennia_notices", "BoardPostDelivery")
    GrantEvidence = apps.get_model("evennia_notices", "BoardPostGrantEvidence")
    if event is None:
        state = "settled"
    elif event.cleared_at is not None:
        state = "acknowledged"
    elif event.read_at is not None:
        state = "resolved"
    elif event.inactive_reason == "transferred":
        state = "transferred"
    elif event.inactive_at is not None:
        state = "settled"
    else:
        state = "active"
    row, _ = Delivery.objects.using(alias).get_or_create(
        activity_id=activity.pk,
        receipt_id=receipt.pk,
        defaults={
            "account_id": account_id,
            "recipient_id": receipt.recipient_id,
            "item_receipt_id": item_id,
            "source": source,
            "event_id": receipt.event_id,
            "fingerprint": receipt.fingerprint,
            "state": state,
            "read_at": getattr(event, "read_at", None),
            "cleared_at": getattr(event, "cleared_at", None),
            "resolved_at": getattr(event, "read_at", None),
            "hint_attempted_at": getattr(event, "hint_attempted_at", None),
        },
    )
    if evidence:
        GrantEvidence.objects.using(alias).bulk_create(
            [GrantEvidence(delivery_id=row.pk, evidence_id=path_id) for path_id in evidence],
            ignore_conflicts=True,
        )
    return row


def _set_activity_winner(apps, alias, activity, deliveries):
    acknowledged = [row for row in deliveries if row.state == "acknowledged"]
    resolved = [row for row in deliveries if row.state == "resolved"]
    terminal = acknowledged or resolved
    if terminal:
        for row in deliveries:
            if row.state == "active":
                row.state = "transferred"
                row.transferred_at = activity.created_at
                row.save(using=alias, update_fields=("state", "transferred_at"))
        activity.state = "acknowledged" if acknowledged else "resolved"
        activity.current_source = ""
        activity.current_delivery_id = None
        activity.delivery_mode = ""
        activity.read_at = max(
            (row.read_at for row in deliveries if row.read_at is not None),
            default=None,
        )
        activity.acknowledged_at = max(
            (row.acknowledged_at for row in deliveries if row.acknowledged_at is not None),
            default=None,
        )
        activity.cleared_at = max(
            (row.cleared_at for row in deliveries if row.cleared_at is not None),
            default=None,
        )
        activity.resolved_at = max(
            (row.resolved_at for row in deliveries if row.resolved_at is not None),
            default=None,
        )
        activity.save(
            using=alias,
            update_fields=(
                "state",
                "current_source",
                "current_delivery",
                "delivery_mode",
                "read_at",
                "acknowledged_at",
                "cleared_at",
                "resolved_at",
            ),
        )
        return
    active = [row for row in deliveries if row.state == "active"]
    if not active:
        rows = list(deliveries)
        if any(row.state == "resolved" for row in rows):
            activity.state = "resolved"
        elif any(row.state == "acknowledged" for row in rows):
            activity.state = "acknowledged"
        elif rows:
            activity.state = "settled"
        activity.current_source = ""
        activity.current_delivery_id = None
        activity.save(
            using=alias,
            update_fields=("state", "current_source", "current_delivery"),
        )
        return

    def rank(delivery):
        # A witnessed old immediate attempt is the only durable evidence that
        # can distinguish a former immediate winner from a summary. Boards win
        # ties, as in the agreed runtime rule.
        event = None
        if delivery.receipt_id:
            Receipt = apps.get_model("evennia_notices", "DeliveryReceipt")
            receipt = Receipt.objects.using(alias).filter(pk=delivery.receipt_id).first()
            event = receipt.stored_event if receipt else None
        attempted = bool(event and event.hint_attempted_at)
        return (1 if attempted else 0, 1 if delivery.source == "boards" else 0)

    winner = max(active, key=rank)
    activity.state = "active"
    activity.current_source = winner.source
    activity.current_delivery_id = winner.pk
    activity.delivery_mode = "immediate" if rank(winner)[0] else "summary"
    activity.hint_attempted_at = winner.hint_attempted_at
    activity.save(
        using=alias,
        update_fields=(
            "state",
            "current_source",
            "current_delivery",
            "delivery_mode",
            "hint_attempted_at",
        ),
    )
    for loser in active:
        if loser.pk == winner.pk:
            continue
        loser.state = "transferred"
        loser.transferred_at = activity.created_at
        loser.save(using=alias, update_fields=("state", "transferred_at"))


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    Receipt = apps.get_model("evennia_notices", "DeliveryReceipt")
    Event = apps.get_model("evennia_notices", "NoticeEvent")
    Activity = apps.get_model("evennia_notices", "BoardPostActivity")
    TopicItem = apps.get_model("evennia_notices", "TopicItemReceipt")
    TopicOccurrence = apps.get_model("evennia_notices", "TopicOccurrenceReceipt")
    TopicOutbox = apps.get_model("evennia_notices", "TopicOutbox")
    TopicEvidence = apps.get_model("evennia_notices", "TopicEvidence")
    Suppression = apps.get_model("evennia_notices", "ViewerSuppression")
    Account = apps.get_model("accounts", "AccountDB")

    deliveries_by_activity = {}

    # Boards receipts are account-owned. Suppressed source receipts prove only
    # that this exact subscription route was consumed, not an account alert.
    for receipt in Receipt.objects.using(alias).filter(source="boards", disposition="retained"):
        match = _BOARD_EVENT.fullmatch(receipt.event_id)
        account_id = receipt.recipient.account_id
        if not match or account_id is None:
            continue
        post_id = int(match.group("post"))
        event = Event.objects.using(alias).filter(pk=receipt.stored_event_id).first()
        board_id = anchor = None
        if event is not None:
            payload = event.payload if isinstance(event.payload, dict) else {}
            if (
                payload.get("account") != account_id
                or payload.get("subscription") != int(match.group("subscription"))
                or payload.get("post") != post_id
                or type(payload.get("board")) is not int
            ):
                continue
            board_id = payload["board"]
            anchor = event.occurred_at
        activity = _activity(
            apps,
            alias,
            account_id=account_id,
            post_id=post_id,
            board_id=board_id,
            anchor=anchor,
        )
        delivery = _delivery(
            apps,
            alias,
            activity=activity,
            account_id=account_id,
            receipt=receipt,
            event=event,
            source="boards",
        )
        deliveries_by_activity.setdefault(activity.pk, []).append(delivery)

    # Topic grants come only from the exact original outbox and positively
    # witnessed accounts on its bound paths. Current roster is not evidence.
    for claim in (
        TopicItem.objects.using(alias)
        .filter(delivery__isnull=False)
        .select_related("delivery__recipient", "delivery__stored_event")
    ):
        receipt = claim.delivery
        if receipt.source != "topics" or receipt.disposition != "retained":
            continue
        match = _TOPIC_EVENT.fullmatch(receipt.event_id)
        if not match or claim.recipient_id != receipt.recipient_id:
            continue
        event = receipt.stored_event
        if (
            event is None
            or event.notice.source != "topics"
            or event.notice.recipient_id != claim.recipient_id
            or not _matches_event(receipt, event)
            or not isinstance(event.payload, dict)
            or event.payload.get("claim") != claim.pk
        ):
            continue
        outbox_id = int(match.group("outbox"))
        outbox = (
            TopicOutbox.objects.using(alias)
            .filter(pk=outbox_id, recipient_id=claim.recipient_id, subject=claim.subject)
            .first()
        )
        if outbox is None:
            continue
        native_occurrence = None
        if outbox.occurrence:
            native_occurrence = (
                TopicOccurrence.objects.using(alias)
                .filter(
                    recipient_id=claim.recipient_id,
                    occurrence=outbox.occurrence,
                )
                .first()
            )
            if native_occurrence is None or native_occurrence.topics_id != receipt.pk:
                continue
        try:
            model, raw_pk, raw_anchor = claim.subject.split(":", 2)
            post_id = int(raw_pk)
            anchor = parse_datetime(raw_anchor)
        except (AttributeError, TypeError, ValueError):
            continue
        if model != _BOARD_MODEL or post_id <= 0 or anchor is None:
            continue

        paths = list(
            TopicEvidence.objects.using(alias).filter(outbox_id=outbox_id, claim_id=claim.pk)
        )
        path_accounts = set()
        exact_by_path = {}
        for path in paths:
            witness = path.witness if isinstance(path.witness, dict) else {}
            viewers = witness.get("viewers")
            if not isinstance(viewers, list) or any(type(value) is not int for value in viewers):
                continue
            witnessed = set(viewers) - set(path.suppressed_accounts or ())
            exact_by_path[path.pk] = witnessed
            path_accounts.update(witnessed)
        receipt_suppressed = set(
            Suppression.objects.using(alias)
            .filter(receipt_id=receipt.pk)
            .values_list("account_id", flat=True)
        )
        existing_accounts = set(
            Account.objects.using(alias).filter(pk__in=path_accounts).values_list("pk", flat=True)
        )
        for account_id in sorted(path_accounts & existing_accounts - receipt_suppressed):
            if native_occurrence and native_occurrence.grants.get(str(account_id)) != "topics":
                continue
            bound_path_ids = [
                path_id for path_id, viewers in exact_by_path.items() if account_id in viewers
            ]
            if not bound_path_ids:
                continue
            activity = _activity(
                apps,
                alias,
                account_id=account_id,
                post_id=post_id,
                board_id=None,
                anchor=anchor,
            )
            delivery = _delivery(
                apps,
                alias,
                activity=activity,
                account_id=account_id,
                receipt=receipt,
                event=event,
                source="topics",
                item_id=claim.pk,
                evidence=bound_path_ids,
            )
            deliveries_by_activity.setdefault(activity.pk, []).append(delivery)

    for activity_id, deliveries in deliveries_by_activity.items():
        activity = Activity.objects.using(alias).get(pk=activity_id)
        _set_activity_winner(apps, alias, activity, deliveries)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("evennia_notices", "0004_boardpostactivity_boardpostdelivery_and_more"),
    ]

    operations: ClassVar = [migrations.RunPython(backfill, migrations.RunPython.noop)]
