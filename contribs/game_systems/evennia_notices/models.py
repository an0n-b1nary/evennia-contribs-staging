# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Recipient locks, recheckable constituents and content-free routing receipts."""

import secrets
from typing import ClassVar
from uuid import uuid4 as topic_generation

from django.conf import settings
from django.db import models
from django.db.models import Q


def public_ref():
    """Generate a non-sequential public token."""
    return secrets.token_hex(6)


class Recipient(models.Model):
    """One lock row for account ownership or shared playable-character ownership."""

    account = models.OneToOneField(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE
    )
    character = models.OneToOneField(
        "objects.ObjectDB", null=True, blank=True, on_delete=models.CASCADE
    )
    revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=(
                    Q(account__isnull=False, character__isnull=True)
                    | Q(account__isnull=True, character__isnull=False)
                ),
                name="notices_one_owner",
            )
        ]

    @property
    def identity(self):
        """Canonical ownership tuple."""
        return ("account", self.account_id) if self.account_id else ("character", self.character_id)


class Notice(models.Model):
    """Public alert envelope; compacted envelopes keep every constituent."""

    public_ref = models.CharField(max_length=12, unique=True, default=public_ref, editable=False)
    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE, related_name="notices")
    source = models.CharField(max_length=64)
    replacement_key = models.CharField(max_length=255, null=True, blank=True)
    is_compacted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("recipient", "source", "replacement_key"),
                condition=Q(
                    retired_at__isnull=True, is_compacted=False, replacement_key__isnull=False
                ),
                name="notices_active_slot",
            )
        ]
        indexes: ClassVar = [models.Index(fields=("recipient", "retired_at", "source"))]


class RoutineGroupWindow(models.Model):
    """Fixed routing window whose lifetime is independent of the current envelope."""

    recipient = models.ForeignKey(
        Recipient, on_delete=models.CASCADE, related_name="routine_groups"
    )
    source = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    opened_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    envelope = models.ForeignKey(Notice, null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("recipient", "source", "key"), name="notices_routine_group_key"
            )
        ]


class RoutineGroupEpoch(models.Model):
    """Capability row for account-scoped hint occupancy in one fixed window.

    Kept separate from ``RoutineGroupWindow`` so an older installed Notices
    wheel can continue inserting and updating its existing schema. Matching
    ``opened_at`` prevents an old wheel's reset from inheriting stale
    per-account occupancy.
    """

    window = models.ForeignKey(
        RoutineGroupWindow, on_delete=models.CASCADE, related_name="scoped_epochs"
    )
    opened_at = models.DateTimeField()
    legacy = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("window", "opened_at"), name="notices_group_epoch_opened"
            )
        ]


class RoutineGroupViewer(models.Model):
    """Accounts that have used the first visible outcome in a scoped window."""

    epoch = models.ForeignKey(RoutineGroupEpoch, on_delete=models.CASCADE, related_name="viewers")
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=("epoch", "account"), name="notices_group_viewer_once")
        ]


class BoardPostActivity(models.Model):
    """Content-free account claim for one immutable Boards post identity."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending arbitration"
        ACTIVE = "active", "Visible delivery"
        RESOLVED = "resolved", "Read or hidden"
        ACKNOWLEDGED = "acknowledged", "Acknowledged or cleared"
        SETTLED = "settled", "Delivered and no longer replayable"

    account = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="board_post_activities"
    )
    post_id = models.PositiveBigIntegerField()
    board_id = models.PositiveBigIntegerField(null=True, blank=True)
    post_created_at = models.DateTimeField(null=True, blank=True)
    post_key = models.CharField(max_length=255)
    board_subscription_id = models.PositiveBigIntegerField(null=True, blank=True)
    board_subscription_created_at = models.DateTimeField(null=True, blank=True)
    board_candidate_at = models.DateTimeField(null=True, blank=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    current_source = models.CharField(max_length=16, blank=True, default="")
    current_delivery = models.ForeignKey(
        "BoardPostDelivery",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="current_for",
    )
    delivery_mode = models.CharField(max_length=16, blank=True, default="")
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_reason = models.CharField(max_length=16, blank=True, default="")
    hint_attempted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("account", "post_key"), name="notices_board_post_account_key"
            )
        ]
        indexes: ClassVar = [
            models.Index(fields=("account", "post_id")),
            models.Index(fields=("account", "board_id")),
            models.Index(fields=("state", "current_source")),
        ]


class BoardPostDelivery(models.Model):
    """One account-scoped grant to a receipt, including former winners."""

    class State(models.TextChoices):
        ACTIVE = "active", "Current delivery"
        TRANSFERRED = "transferred", "Pending delivery transferred away"
        RESOLVED = "resolved", "Resolved by reading"
        ACKNOWLEDGED = "acknowledged", "Acknowledged or cleared"
        SETTLED = "settled", "Delivered and no longer replayable"

    activity = models.ForeignKey(
        BoardPostActivity, on_delete=models.CASCADE, related_name="deliveries"
    )
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE)
    receipt = models.ForeignKey(
        "DeliveryReceipt",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    item_receipt = models.ForeignKey(
        "TopicItemReceipt", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    occurrence = models.ForeignKey(
        "TopicOccurrenceReceipt",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="board_post_deliveries",
    )
    source = models.CharField(max_length=16)
    event_id = models.CharField(max_length=255)
    fingerprint = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=16, choices=State.choices, default=State.ACTIVE)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    hint_attempted_at = models.DateTimeField(null=True, blank=True)
    transferred_at = models.DateTimeField(null=True, blank=True)

    evidence = models.ManyToManyField(
        "TopicEvidence",
        through="BoardPostGrantEvidence",
        related_name="board_post_deliveries",
    )

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("activity", "account", "recipient", "event_id"),
                name="notices_board_post_delivery_identity",
            ),
            models.UniqueConstraint(
                fields=("activity", "account", "receipt"),
                name="notices_board_post_delivery_receipt",
            ),
        ]
        indexes: ClassVar = [models.Index(fields=("receipt", "account"))]


class BoardPostCandidate(models.Model):
    """A positively witnessed pending Topics contender for one account."""

    activity = models.ForeignKey(
        BoardPostActivity, on_delete=models.CASCADE, related_name="topic_candidates"
    )
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE)
    evidence = models.ForeignKey("TopicEvidence", on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    settled_at = models.DateTimeField(null=True, blank=True)
    settled_reason = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("activity", "account", "recipient", "evidence"),
                name="notices_board_post_candidate_path",
            )
        ]


class BoardPostGrantEvidence(models.Model):
    """Exact witness paths retained for an account's character-owned grant."""

    delivery = models.ForeignKey(BoardPostDelivery, on_delete=models.CASCADE)
    evidence = models.ForeignKey("TopicEvidence", on_delete=models.CASCADE)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("delivery", "evidence"), name="notices_board_post_grant_evidence"
            )
        ]


class NoticeEvent(models.Model):
    """Recheckable source data with independent acknowledgement and history clocks."""

    notice = models.ForeignKey(Notice, related_name="events", on_delete=models.CASCADE)
    event_id = models.CharField(max_length=255)
    occurred_at = models.DateTimeField()
    replacement_key = models.CharField(max_length=255, null=True, blank=True)
    subject = models.JSONField(null=True, blank=True)
    actors = models.JSONField(default=list)
    payload = models.JSONField(default=dict)
    action_kind = models.CharField(max_length=32, null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    inactive_at = models.DateTimeField(null=True, blank=True)
    inactive_reason = models.CharField(max_length=32, blank=True, default="")
    hint_attempted_at = models.DateTimeField(null=True, blank=True)
    routine_grouped = models.BooleanField(default=False)

    class Meta:
        indexes: ClassVar = [models.Index(fields=("notice", "inactive_at", "read_at"))]


class DeliveryReceipt(models.Model):
    """Indefinite content-free identity prevents replay after payload pruning."""

    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE, related_name="receipts")
    source = models.CharField(max_length=64)
    event_id = models.CharField(max_length=255)
    transfer_id = models.CharField(max_length=255, null=True, blank=True)
    fingerprint = models.CharField(max_length=64)
    disposition = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)
    stored_event = models.ForeignKey(NoticeEvent, null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("recipient", "source", "event_id"), name="notices_event_receipt"
            ),
            models.UniqueConstraint(
                fields=("recipient", "source", "transfer_id"),
                condition=Q(transfer_id__isnull=False),
                name="notices_transfer_receipt",
            ),
        ]


class SourcePreference(models.Model):
    """One account-wide choice per source; off never discards a sought-seat decision."""

    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    source = models.CharField(max_length=64)
    mode = models.CharField(
        max_length=16, choices=[(x, x) for x in ("immediate", "summary", "off")]
    )

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=("account", "source"), name="notices_preference")
        ]


class ViewerSuppression(models.Model):
    """Content-free per-account suppression of a canonically character-owned event."""

    receipt = models.ForeignKey(
        DeliveryReceipt, on_delete=models.CASCADE, related_name="viewer_suppressions"
    )
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    reason = models.CharField(max_length=16)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("receipt", "account"), name="notices_viewer_suppression"
            )
        ]


class TopicIngress(models.Model):
    """Singleton ordering point for eligibility writers and enrollment changes."""

    revision = models.PositiveBigIntegerField(default=0)


class TopicFollow(models.Model):
    """A private character enrollment in a normalized public topic."""

    character = models.ForeignKey("objects.ObjectDB", on_delete=models.CASCADE)
    namespace = models.CharField(max_length=6)
    name = models.CharField(max_length=512)
    generation = models.UUIDField(default=topic_generation, editable=False)
    enrolled_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("character", "namespace", "name"), name="notices_topic_follow_key"
            )
        ]
        indexes: ClassVar = [models.Index(fields=("namespace", "name"))]


class TopicOutbox(models.Model):
    """A durable, per-character positive eligibility transition."""

    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE)
    occurrence = models.CharField(max_length=255, blank=True)
    subject = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    last_attempt = models.DateTimeField(null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes: ClassVar = [models.Index(fields=("settled_at", "last_attempt", "id"))]


class TopicEvidence(models.Model):
    """Exact enrollments and source proofs, independent of mutable Inbox envelopes."""

    outbox = models.ForeignKey(TopicOutbox, on_delete=models.CASCADE, related_name="paths")
    claim = models.ForeignKey(
        "TopicItemReceipt", null=True, on_delete=models.CASCADE, related_name="paths"
    )
    enrollment_id = models.PositiveBigIntegerField()
    generation = models.UUIDField()
    witness = models.JSONField()
    suppressed_accounts = models.JSONField(default=list)


class TopicItemReceipt(models.Model):
    """One durable Topic lifetime claim per character and canonical item."""

    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE)
    subject = models.CharField(max_length=255)
    delivery = models.ForeignKey(DeliveryReceipt, null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=("recipient", "subject"), name="notices_topic_item_key")
        ]


class TopicOccurrenceReceipt(models.Model):
    """Shared result of one occurrence, including independent account winners."""

    recipient = models.ForeignKey(Recipient, on_delete=models.CASCADE)
    occurrence = models.CharField(max_length=255)
    plots = models.ForeignKey(
        DeliveryReceipt, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    topics = models.ForeignKey(
        DeliveryReceipt, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    grants = models.JSONField(default=dict)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("recipient", "occurrence"), name="notices_topic_occurrence_key"
            )
        ]


class TopicOrigin(models.Model):
    """Immutable proof of intentional actorless host creation."""

    subject = models.CharField(max_length=255, unique=True)
