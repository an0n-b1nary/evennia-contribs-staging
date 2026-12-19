# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Account-scoped arbitration and lifecycle state for linked Board posts.

This module stores only stable post identity and delivery evidence. It imports
the optional Boards package inside operations so Notices remains installable
and migratable without Boards.
"""

import re

from django.apps import apps
from django.db import OperationalError, connections
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from evennia_links.notices import RouteResult

from .models import (
    BoardPostActivity,
    BoardPostCandidate,
    BoardPostDelivery,
    BoardPostGrantEvidence,
    Recipient,
)


def storage_ready(using="default"):
    """Return whether this Notices schema has the additive activity tables."""
    if not apps.is_installed("evennia_notices"):
        return False
    try:
        tables = set(connections[using].introspection.table_names())
    except (OperationalError, KeyError):
        return False
    required = {
        BoardPostActivity._meta.db_table,
        BoardPostDelivery._meta.db_table,
        BoardPostCandidate._meta.db_table,
        BoardPostGrantEvidence._meta.db_table,
    }
    if not required <= tables:
        return False
    try:
        with connections[using].cursor() as cursor:
            columns = {
                column.name
                for column in connections[using].introspection.get_table_description(
                    cursor,
                    BoardPostDelivery._meta.db_table,
                )
            }
    except (OperationalError, KeyError):
        return False
    return BoardPostDelivery._meta.get_field("occurrence").column in columns


def integration_ready(using="default"):
    """Return whether both source and activity schemas are available."""
    if not storage_ready(using) or not apps.is_installed("evennia_boards"):
        return False
    try:
        from evennia_boards.models import SubscriptionPostHandling

        tables = set(connections[using].introspection.table_names())
    except (ImportError, OperationalError, KeyError):
        return False
    return SubscriptionPostHandling._meta.db_table in tables


def activity_post_ids(account_id, board_ids=(), post_ids=(), *, using="default"):
    """Return exact post ids with an unresolved account claim in this read."""
    if not (board_ids or post_ids) or not storage_ready(using):
        return set()
    candidates = Q(state__in=(BoardPostActivity.State.PENDING, BoardPostActivity.State.ACTIVE))
    scope = Q(pk__in=[])
    if board_ids:
        scope |= Q(board_id__in=set(board_ids))
    if post_ids:
        scope |= Q(post_id__in=set(post_ids))
    return set(
        BoardPostActivity.objects.using(using)
        .filter(candidates, account_id=account_id)
        .filter(scope)
        .values_list("post_id", flat=True)
    )


def post_key(post_id, anchor):
    """Build the canonical Board identity from database PK and creation time."""
    return f"{int(post_id)}:{anchor.isoformat()}"


def parse_board_subject(subject, *, using="default"):
    """Resolve an exact canonical Links subject to its active Board post."""
    try:
        model, raw_post_id, raw_anchor = subject.split(":", 2)
        post_id = int(raw_post_id)
        anchor = parse_datetime(raw_anchor)
    except (AttributeError, TypeError, ValueError):
        return None
    if model != "evennia_boards.post" or post_id <= 0 or anchor is None:
        return None
    try:
        from evennia_boards.integrations.notices import POST_FIELDS
        from evennia_boards.models import Post
    except (ImportError, LookupError):
        return None
    row = (
        Post.objects.using(using)
        .filter(pk=post_id, created_at=anchor)
        .values_list(*POST_FIELDS)
        .first()
    )
    if row is None or row[4].isoformat() != raw_anchor:
        return None
    return row


def record_topic_candidate(activity, account, recipient, evidence, *, using="default"):
    """Keep the exact positively witnessed path while a winner can transfer."""
    if not storage_ready(using):
        return None
    return BoardPostCandidate.objects.using(using).get_or_create(
        activity=activity,
        account_id=account.pk,
        recipient=recipient,
        evidence=evidence,
    )[0]


def record_board_candidate(account, subscription, post, *, using="default"):
    """Remember an exact eligible subscription generation before progress moves."""
    post_id, board_id, _, _, anchor = post
    if not storage_ready(using):
        return None
    activity, _ = BoardPostActivity.objects.using(using).get_or_create(
        account_id=account.pk,
        post_key=post_key(post_id, anchor),
        defaults={
            "post_id": post_id,
            "board_id": board_id,
            "post_created_at": anchor,
            "state": BoardPostActivity.State.PENDING,
        },
    )
    if activity.post_id != post_id or activity.post_created_at != anchor:
        raise ValueError("Canonical Board post identity collision")
    if activity.board_subscription_id not in (None, subscription.pk):
        raise ValueError("Board subscription contender changed generation")
    changed = []
    if activity.board_id != board_id:
        activity.board_id = board_id
        changed.append("board_id")
    if activity.board_subscription_id is None:
        activity.board_subscription_id = subscription.pk
        changed.append("board_subscription_id")
    if activity.board_subscription_created_at is None:
        activity.board_subscription_created_at = subscription.created_at
        changed.append("board_subscription_created_at")
    if activity.board_candidate_at is None:
        activity.board_candidate_at = timezone.now()
        changed.append("board_candidate_at")
    if changed:
        activity.save(using=using, update_fields=changed)
    return activity


def reactivate_transferred_delivery(delivery, receipt, *, using="default"):
    """Restore one exact pending receipt without changing its event identity."""
    if delivery.state not in {
        BoardPostDelivery.State.ACTIVE,
        BoardPostDelivery.State.TRANSFERRED,
    }:
        return False
    if (
        delivery.receipt_id != receipt.pk
        or receipt.disposition != "retained"
        or receipt.source != delivery.source
        or receipt.event_id != delivery.event_id
        or receipt.fingerprint != delivery.fingerprint
        or any(
            value is not None
            for value in (
                delivery.acknowledged_at,
                delivery.read_at,
                delivery.cleared_at,
                delivery.resolved_at,
            )
        )
        or receipt.stored_event_id is None
    ):
        return False

    from .models import Notice, NoticeEvent

    event = (
        NoticeEvent.objects.using(using)
        .select_related("notice")
        .filter(pk=receipt.stored_event_id)
        .first()
    )
    if (
        event is None
        or event.event_id != delivery.event_id
        or event.notice.source != delivery.source
        or event.notice.recipient_id != delivery.recipient_id
        or event.read_at is not None
        or event.cleared_at is not None
        or (event.inactive_at is not None and event.inactive_reason != "transferred")
    ):
        return False

    restoring = (
        delivery.state == BoardPostDelivery.State.TRANSFERRED or event.inactive_at is not None
    )
    if restoring and (
        delivery.hint_attempted_at is not None or event.hint_attempted_at is not None
    ):
        return False

    if event.inactive_at is not None:
        event.inactive_at = None
        event.inactive_reason = ""
        event.save(using=using, update_fields=("inactive_at", "inactive_reason"))

    if event.notice.retired_at is not None:
        if delivery.source == "boards" and event.replacement_key and not event.notice.is_compacted:
            active_slot = (
                Notice.objects.using(using)
                .filter(
                    recipient_id=delivery.recipient_id,
                    source="boards",
                    replacement_key=event.replacement_key,
                    retired_at__isnull=True,
                    is_compacted=False,
                )
                .exclude(pk=event.notice_id)
                .first()
            )
            if active_slot is not None:
                event.notice_id = active_slot.pk
                event.save(using=using, update_fields=("notice",))
            else:
                Notice.objects.using(using).filter(pk=event.notice_id).update(retired_at=None)
        else:
            Notice.objects.using(using).filter(pk=event.notice_id).update(retired_at=None)

    delivery.state = BoardPostDelivery.State.ACTIVE
    delivery.transferred_at = None
    delivery.save(using=using, update_fields=("state", "transferred_at"))
    return True


def ensure_activity(account, post, *, using="default"):
    """Create the account/post ledger even when the Topics path stands alone."""
    post_id, board_id, _, _, anchor = post
    if not storage_ready(using):
        return None
    activity, _ = BoardPostActivity.objects.using(using).get_or_create(
        account_id=account.pk,
        post_key=post_key(post_id, anchor),
        defaults={
            "post_id": post_id,
            "board_id": board_id,
            "post_created_at": anchor,
            "state": BoardPostActivity.State.PENDING,
        },
    )
    if activity.post_id != post_id or activity.post_created_at != anchor:
        raise ValueError("Canonical Board post identity collision")
    if activity.board_id is None:
        activity.board_id = board_id
        activity.save(using=using, update_fields=("board_id", "updated_at"))
    return activity


def _mark_subscription_handled(subscription, post, *, using, reason):
    try:
        from evennia_boards.models import SubscriptionPostHandling

        post_id, _, _, _, anchor = post
        SubscriptionPostHandling.objects.using(using).get_or_create(
            subscription_id=subscription.pk,
            post_id=post_id,
            post_created_at=anchor,
            defaults={"reason": reason},
        )
    except (ImportError, LookupError):
        return


def _transfer_topic_delivery(activity, *, using, now, exclude_ids=()):
    """Hide only this account's pending Topic grant after a Board transfer."""
    grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(activity=activity, source="topics", state=BoardPostDelivery.State.ACTIVE)
        .exclude(pk__in=set(exclude_ids))
        .order_by("pk")
    )
    for grant in grants:
        grant.state = BoardPostDelivery.State.TRANSFERRED
        grant.transferred_at = now
        grant.save(using=using, update_fields=("state", "transferred_at"))
        if grant.receipt_id is None:
            continue
        other_active = (
            BoardPostDelivery.objects.using(using)
            .filter(receipt_id=grant.receipt_id, state=BoardPostDelivery.State.ACTIVE)
            .exists()
        )
        if other_active:
            continue
        receipt = grant.receipt
        if receipt and receipt.stored_event_id:
            from .models import NoticeEvent

            NoticeEvent.objects.using(using).filter(
                pk=receipt.stored_event_id, inactive_at__isnull=True
            ).update(inactive_at=now, inactive_reason="transferred")


def route_board_post(account, subscription, post, event, *, fresh=False, using="default"):
    """Route one eligible Boards constituent and bind its durable account claim."""
    if not integration_ready(using):
        return None
    from .services import RetryRouting, effective_mode, route

    preferred_mode = effective_mode(account, "boards")
    if preferred_mode == "off":
        return None
    activity = record_board_candidate(account, subscription, post, using=using)
    if activity is None:
        return None
    if activity.state in {
        BoardPostActivity.State.RESOLVED,
        BoardPostActivity.State.ACKNOWLEDGED,
        BoardPostActivity.State.SETTLED,
    }:
        if activity.state == BoardPostActivity.State.RESOLVED:
            _mark_subscription_handled(
                subscription,
                post,
                using=using,
                reason="read",
            )
        elif activity.current_source == "topics":
            _mark_subscription_handled(
                subscription,
                post,
                using=using,
                reason="topics",
            )
        elif activity.current_source == "boards":
            _mark_subscription_handled(
                subscription,
                post,
                using=using,
                reason="boards",
            )
        return RouteResult("settled")

    if activity.hint_attempted_at is not None:
        _mark_subscription_handled(
            subscription,
            post,
            using=using,
            reason="topics" if activity.current_source == "topics" else "boards",
        )
        return RouteResult("settled")

    mode = (
        activity.delivery_mode
        if activity.current_source == "boards" and activity.current_delivery_id
        else preferred_mode
    )
    topic_candidates = list(
        activity.topic_candidates.filter(
            Q(settled_at__isnull=True)
            | Q(
                settled_reason="boards",
                activity__state=BoardPostActivity.State.ACTIVE,
                activity__current_source="boards",
                activity__hint_attempted_at__isnull=True,
                activity__current_delivery__state=BoardPostDelivery.State.ACTIVE,
                activity__current_delivery__hint_attempted_at__isnull=True,
                activity__current_delivery__acknowledged_at__isnull=True,
                activity__current_delivery__read_at__isnull=True,
                activity__current_delivery__cleared_at__isnull=True,
                activity__current_delivery__resolved_at__isnull=True,
            )
        )
        .select_related("recipient", "evidence__outbox")
        .order_by("recipient__character_id", "evidence_id")
    )
    candidate_deferred = False
    if topic_candidates:
        from django.conf import settings

        from evennia_links.notices import NoticeContext, source_registry

        from .topics import _pending_paths, _visible_path

        adapter = source_registry().get("topics")
        validated = []
        if getattr(settings, "NOTICES_TOPICS_ENABLED", True) and adapter is not None:
            for candidate in topic_candidates:
                outbox = candidate.evidence.outbox
                paths = _pending_paths(outbox, using, [candidate.evidence])
                context = NoticeContext(account, candidate.recipient.character)
                if not paths or not adapter.available(context):
                    continue
                try:
                    visible = _visible_path(
                        paths,
                        context,
                        using,
                        pending=True,
                        witnessed_account=account.pk,
                    )
                except RetryRouting:
                    candidate_deferred = True
                    continue
                if visible is not None:
                    validated.append(candidate)
        topic_candidates = validated
    if candidate_deferred and not topic_candidates:
        return RouteResult("retry")
    topic_mode = None
    if activity.current_source == "topics" and activity.current_delivery_id:
        current = activity.current_delivery
        if (
            current
            and current.state == BoardPostDelivery.State.ACTIVE
            and activity.hint_attempted_at
        ):
            _mark_subscription_handled(
                subscription,
                post,
                using=using,
                reason="topics",
            )
            return RouteResult("settled")
        # Arbitration follows the account's current settings. ``delivery_mode``
        # records the mode used to create this stored occurrence, which may
        # have changed since it was transferred to Topics.
        topic_mode = effective_mode(account, "topics")
    if topic_candidates and topic_mode is None:
        from .services import effective_mode as mode_for

        topic_mode = mode_for(account, "topics")

    if topic_mode == "immediate" and mode == "summary":
        if activity.current_source == "topics" and activity.current_delivery_id:
            _mark_subscription_handled(
                subscription,
                post,
                using=using,
                reason="topics",
            )
            return RouteResult("settled")
        # The topic producer owns creation of its character-scoped delivery.
        # Leave its positive outbox work available and do not advance this
        # Board witness until that callback settles the arbitration.
        return RouteResult("retry")

    result = route(
        account,
        source="boards",
        event=event,
        transfer_id=None if fresh else f"transfer-{event.event_id}",
    )
    receipt = None
    if result.receipt is not None:
        from .models import DeliveryReceipt

        receipt = DeliveryReceipt.objects.using(using).filter(pk=result.receipt).first()
    if receipt is None:
        return result
    if receipt.disposition != "retained":
        return RouteResult(receipt.disposition, str(receipt.pk))

    recipient = receipt.recipient
    delivery, _ = BoardPostDelivery.objects.using(using).get_or_create(
        activity=activity,
        receipt=receipt,
        defaults={
            "account_id": account.pk,
            "recipient": recipient,
            "source": "boards",
            "event_id": event.event_id,
            "fingerprint": receipt.fingerprint,
            "state": BoardPostDelivery.State.ACTIVE,
            "hint_attempted_at": (
                receipt.stored_event.hint_attempted_at
                if receipt.stored_event_id and receipt.stored_event
                else None
            ),
        },
    )
    if not reactivate_transferred_delivery(delivery, receipt, using=using):
        return RouteResult("retry")
    now = timezone.now()
    _transfer_topic_delivery(activity, using=using, now=now)
    activity.current_source = "boards"
    activity.current_delivery = delivery
    activity.delivery_mode = mode
    activity.hint_attempted_at = delivery.hint_attempted_at
    activity.state = BoardPostActivity.State.ACTIVE
    activity.save(
        using=using,
        update_fields=(
            "current_source",
            "current_delivery",
            "delivery_mode",
            "hint_attempted_at",
            "state",
            "updated_at",
        ),
    )
    if topic_candidates:
        BoardPostCandidate.objects.using(using).filter(
            pk__in=[row.pk for row in topic_candidates], settled_at__isnull=True
        ).update(settled_at=now, settled_reason="boards")
    _mark_subscription_handled(subscription, post, using=using, reason="boards")
    return result


def reconcile_legacy_account(account, *, using="default", for_routing=False):
    """Attach provable pre-ledger receipts before Board discovery resumes.

    This is safe to call on every account preparation: it only creates missing
    associations from retained receipts and immutable source evidence. Current
    roster membership alone never creates a Topic grant.
    """
    if not account or not storage_ready(using):
        return 0
    from evennia.accounts.models import AccountDB

    from evennia_links.characters import playable_accounts

    from .models import (
        BoardPostActivity,
        BoardPostDelivery,
        DeliveryReceipt,
        NoticeEvent,
        TopicItemReceipt,
        TopicOccurrenceReceipt,
        TopicOutbox,
        ViewerSuppression,
    )

    board_pattern = re.compile(r"^boards-(?P<subscription>[1-9][0-9]*)-(?P<post>[1-9][0-9]*)$")
    topic_pattern = re.compile(r"^topic-follow-(?P<outbox>[1-9][0-9]*)$")
    characters = next(
        (
            [character.pk for character in roster]
            for account_id, roster in playable_accounts(
                AccountDB.objects.using(using).filter(pk=account.pk)
            )
            if account_id == account.pk
        ),
        [],
    )
    board_receipts = list(
        DeliveryReceipt.objects.using(using)
        .filter(recipient__account_id=account.pk, source="boards", disposition="retained")
        .select_related("stored_event")
        .order_by("pk")
    )
    topic_claims = list(
        TopicItemReceipt.objects.using(using)
        .filter(
            recipient__character_id__in=characters,
            delivery__source="topics",
            delivery__disposition="retained",
        )
        .select_related("recipient", "delivery__stored_event")
        .order_by("pk")
    )
    lock_account_recipients(
        account,
        using=using,
        extra_identities={row.recipient.identity for row in topic_claims},
        create_account_owner=for_routing,
    )
    if not board_receipts and not topic_claims:
        return 0

    from evennia_boards.models import Post

    touched = {}

    def legacy_activity(post_id, board_id, anchor):
        key = post_key(post_id, anchor) if anchor is not None else f"legacy:{post_id}"
        activity, _ = BoardPostActivity.objects.using(using).get_or_create(
            account_id=account.pk,
            post_key=key,
            defaults={
                "post_id": post_id,
                "board_id": board_id,
                "post_created_at": anchor,
                "state": BoardPostActivity.State.PENDING,
            },
        )
        if activity.board_id is None and board_id is not None:
            activity.board_id = board_id
            activity.save(using=using, update_fields=("board_id", "updated_at"))
        touched[activity.pk] = activity
        return activity

    def delivery_state(event):
        if event is None:
            return BoardPostDelivery.State.SETTLED
        if event.cleared_at is not None:
            return BoardPostDelivery.State.ACKNOWLEDGED
        if event.read_at is not None:
            return BoardPostDelivery.State.RESOLVED
        if event.inactive_reason == "transferred":
            return BoardPostDelivery.State.TRANSFERRED
        if event.inactive_at is not None:
            return BoardPostDelivery.State.SETTLED
        return BoardPostDelivery.State.ACTIVE

    for receipt in board_receipts:
        match = board_pattern.fullmatch(receipt.event_id)
        if match is None:
            continue
        post_id = int(match.group("post"))
        event = receipt.stored_event
        payload = event.payload if event is not None and isinstance(event.payload, dict) else {}
        if event is not None and (
            event.notice.source != "boards"
            or event.notice.recipient_id != receipt.recipient_id
            or payload.get("account") != account.pk
            or payload.get("subscription") != int(match.group("subscription"))
            or payload.get("post") != post_id
        ):
            continue
        post = (
            Post.objects.using(using)
            .filter(pk=post_id)
            .values_list("pk", "board_id", "created_at")
            .first()
        )
        # A pruned receipt has no exact event timestamp left. The content-free
        # legacy post-PK key keeps it from being confused with a later activity
        # generation that happens to use the same row.
        anchor = event.occurred_at if event is not None else None
        board_id = (
            payload.get("board")
            if type(payload.get("board")) is int
            else (post[1] if post else None)
        )
        activity = legacy_activity(post_id, board_id, anchor)
        delivery, _ = BoardPostDelivery.objects.using(using).get_or_create(
            activity=activity,
            account=account,
            receipt=receipt,
            defaults={
                "recipient": receipt.recipient,
                "source": "boards",
                "event_id": receipt.event_id,
                "fingerprint": receipt.fingerprint,
                "state": delivery_state(event),
                "hint_attempted_at": event.hint_attempted_at if event else None,
                "read_at": event.read_at if event else None,
                "cleared_at": event.cleared_at if event else None,
                "resolved_at": event.read_at if event else None,
            },
        )
        touched[activity.pk] = activity

    for claim in topic_claims:
        receipt = claim.delivery
        match = topic_pattern.fullmatch(receipt.event_id)
        if match is None:
            continue
        event = receipt.stored_event
        if (
            event is None
            or event.notice.source != "topics"
            or event.notice.recipient_id != claim.recipient_id
            or not isinstance(event.payload, dict)
            or event.payload.get("claim") != claim.pk
        ):
            continue
        outbox = (
            TopicOutbox.objects.using(using)
            .filter(
                pk=int(match.group("outbox")),
                recipient_id=claim.recipient_id,
                subject=claim.subject,
            )
            .first()
        )
        if outbox is None:
            continue
        native_occurrence = None
        if outbox.occurrence:
            native_occurrence = (
                TopicOccurrenceReceipt.objects.using(using)
                .filter(
                    recipient=claim.recipient,
                    occurrence=outbox.occurrence,
                )
                .first()
            )
            if (
                native_occurrence is None
                or native_occurrence.grants.get(str(account.pk)) != "topics"
            ):
                continue
        try:
            model, raw_post_id, raw_anchor = claim.subject.split(":", 2)
            post_id = int(raw_post_id)
            anchor = parse_datetime(raw_anchor)
        except (AttributeError, TypeError, ValueError):
            continue
        if model != "evennia_boards.post" or post_id <= 0 or anchor is None:
            continue
        post = (
            Post.objects.using(using)
            .filter(pk=post_id, created_at=anchor)
            .values_list("pk", "board_id", "created_at")
            .first()
        )
        if post is None:
            continue
        suppressed = (
            ViewerSuppression.objects.using(using)
            .filter(receipt=receipt, account_id=account.pk)
            .exists()
        )
        if suppressed:
            continue
        paths = list(outbox.paths.filter(claim=claim).order_by("pk"))
        eligible = []
        for path in paths:
            witness = path.witness if isinstance(path.witness, dict) else {}
            viewers = witness.get("viewers")
            if (
                isinstance(viewers, list)
                and all(type(viewer) is int for viewer in viewers)
                and account.pk in viewers
                and account.pk not in (path.suppressed_accounts or [])
            ):
                eligible.append(path)
        if not eligible:
            continue
        activity = legacy_activity(post_id, post[1], anchor)
        delivery, _ = BoardPostDelivery.objects.using(using).get_or_create(
            activity=activity,
            account=account,
            recipient=claim.recipient,
            event_id=receipt.event_id,
            defaults={
                "receipt": receipt,
                "item_receipt": claim,
                "occurrence": native_occurrence,
                "source": "topics",
                "fingerprint": receipt.fingerprint,
                "state": delivery_state(event),
                "hint_attempted_at": event.hint_attempted_at,
                "read_at": event.read_at,
                "cleared_at": event.cleared_at,
                "resolved_at": event.read_at,
            },
        )
        if delivery.occurrence_id not in (None, getattr(native_occurrence, "pk", None)):
            continue
        if delivery.occurrence_id is None and native_occurrence is not None:
            delivery.occurrence = native_occurrence
            delivery.save(using=using, update_fields=("occurrence",))
        BoardPostGrantEvidence.objects.using(using).bulk_create(
            [BoardPostGrantEvidence(delivery=delivery, evidence=path) for path in eligible],
            ignore_conflicts=True,
        )
        touched[activity.pk] = activity

    for activity in touched.values():
        deliveries = list(
            BoardPostDelivery.objects.using(using)
            .filter(activity=activity)
            .select_related("receipt__stored_event")
            .order_by("pk")
        )
        terminal = [
            row
            for row in deliveries
            if row.state in (BoardPostDelivery.State.ACKNOWLEDGED, BoardPostDelivery.State.RESOLVED)
        ]
        if terminal:
            for delivery in deliveries:
                if delivery.state == BoardPostDelivery.State.ACTIVE:
                    delivery.state = BoardPostDelivery.State.TRANSFERRED
                    delivery.transferred_at = activity.updated_at
                    delivery.save(using=using, update_fields=("state", "transferred_at"))
            activity.state = (
                BoardPostActivity.State.ACKNOWLEDGED
                if any(row.state == BoardPostDelivery.State.ACKNOWLEDGED for row in terminal)
                else BoardPostActivity.State.RESOLVED
            )
            activity.current_source = ""
            activity.current_delivery = None
            activity.delivery_mode = ""
            activity.read_at = max((row.read_at for row in deliveries if row.read_at), default=None)
            activity.acknowledged_at = max(
                (
                    row.acknowledged_at or row.cleared_at
                    for row in deliveries
                    if row.acknowledged_at or row.cleared_at
                ),
                default=None,
            )
            activity.resolved_at = max(
                (row.resolved_at for row in deliveries if row.resolved_at),
                default=None,
            )
            activity.resolved_reason = "read" if activity.read_at else ""
            activity.save(
                using=using,
                update_fields=(
                    "state",
                    "current_source",
                    "current_delivery",
                    "delivery_mode",
                    "read_at",
                    "acknowledged_at",
                    "resolved_at",
                    "resolved_reason",
                    "updated_at",
                ),
            )
            continue
        active = list(
            BoardPostDelivery.objects.using(using)
            .filter(activity=activity, state=BoardPostDelivery.State.ACTIVE)
            .select_related("receipt__stored_event")
            .order_by("pk")
        )
        if not active:
            deliveries = list(
                BoardPostDelivery.objects.using(using).filter(activity=activity).order_by("pk")
            )
            if any(row.state == BoardPostDelivery.State.RESOLVED for row in deliveries):
                activity.state = BoardPostActivity.State.RESOLVED
                activity.resolved_reason = "read"
                activity.resolved_at = max(
                    (row.resolved_at for row in deliveries if row.resolved_at), default=None
                )
                activity.read_at = max(
                    (row.read_at for row in deliveries if row.read_at), default=None
                )
            elif any(row.state == BoardPostDelivery.State.ACKNOWLEDGED for row in deliveries):
                activity.state = BoardPostActivity.State.ACKNOWLEDGED
                activity.acknowledged_at = max(
                    (
                        row.acknowledged_at or row.cleared_at
                        for row in deliveries
                        if row.acknowledged_at or row.cleared_at
                    ),
                    default=None,
                )
            elif deliveries:
                activity.state = BoardPostActivity.State.SETTLED
            else:
                continue
            activity.current_source = ""
            activity.current_delivery = None
            activity.delivery_mode = ""
            activity.save(
                using=using,
                update_fields=(
                    "state",
                    "resolved_reason",
                    "resolved_at",
                    "read_at",
                    "acknowledged_at",
                    "current_source",
                    "current_delivery",
                    "delivery_mode",
                    "updated_at",
                ),
            )
            continue

        def rank(delivery):
            stored_event = (
                delivery.receipt.stored_event
                if delivery.receipt_id and delivery.receipt.stored_event_id
                else None
            )
            attempted = bool(
                delivery.hint_attempted_at or (stored_event and stored_event.hint_attempted_at)
            )
            return (
                int(attempted),
                int(delivery.source == "boards"),
            )

        winner = max(active, key=rank)
        now = timezone.now()
        for loser in active:
            if loser.pk == winner.pk:
                continue
            if loser.hint_attempted_at is not None:
                continue
            loser.state = BoardPostDelivery.State.TRANSFERRED
            loser.transferred_at = now
            loser.save(using=using, update_fields=("state", "transferred_at"))
            if loser.receipt_id and loser.receipt.stored_event_id:
                NoticeEvent.objects.using(using).filter(
                    pk=loser.receipt.stored_event_id,
                    inactive_at__isnull=True,
                    hint_attempted_at__isnull=True,
                ).update(inactive_at=now, inactive_reason="transferred")
        activity.current_source = winner.source
        activity.current_delivery = winner
        activity.delivery_mode = "immediate" if rank(winner)[0] else "summary"
        activity.hint_attempted_at = winner.hint_attempted_at
        activity.state = BoardPostActivity.State.ACTIVE
        activity.save(
            using=using,
            update_fields=(
                "current_source",
                "current_delivery",
                "delivery_mode",
                "hint_attempted_at",
                "state",
                "updated_at",
            ),
        )

    if touched:
        from evennia_boards.presentation import _resolve_notice_activity

        _resolve_notice_activity(
            account,
            post_ids={row.post_id for row in touched.values()},
            using=using,
            reconcile=False,
            recipients_locked=True,
        )
    return len(touched)


def account_recipient_identities(account_ids, *, using="default", extra_identities=()):
    """Return the full recipient lock set for these accounts.

    Resolution can touch any current roster character or any character retained
    by an earlier Board delivery/candidate. Build the set before taking a
    recipient lock so callers can acquire account owners and then every
    character owner in one stable order.
    """
    ids = {int(pk) for pk in account_ids if pk}
    if not ids or not storage_ready(using):
        return set(extra_identities)

    from evennia.accounts.models import AccountDB

    from evennia_links.characters import playable_accounts

    from .models import BoardPostCandidate, BoardPostDelivery

    identities = {("account", pk) for pk in ids}
    characters = {
        character.pk
        for account_id, roster in playable_accounts(
            AccountDB.objects.using(using).filter(pk__in=ids).order_by("pk")
        )
        if account_id in ids
        for character in roster
    }
    characters.update(
        pk
        for pk in BoardPostDelivery.objects.using(using)
        .filter(activity__account_id__in=ids)
        .values_list("recipient__character_id", flat=True)
        if pk
    )
    characters.update(
        pk
        for pk in BoardPostCandidate.objects.using(using)
        .filter(activity__account_id__in=ids)
        .values_list("recipient__character_id", flat=True)
        if pk
    )
    identities.update({("character", pk) for pk in characters})
    identities.update(extra_identities)
    return identities


def lock_account_recipients(
    account,
    *,
    using="default",
    extra_identities=(),
    create_account_owner=False,
):
    """Lock all existing Notice owners for one account in canonical order.

    Read-only resolution never creates an account Recipient row. A caller
    about to route new account-owned deliveries can request that row before
    character locks are acquired.
    """
    if not account or not account.pk or not storage_ready(using):
        return set()

    from .models import Recipient
    from .services import _lock_recipients, _recipient

    identities = account_recipient_identities(
        {account.pk}, using=using, extra_identities=extra_identities
    )
    if create_account_owner:
        _recipient("account", account.pk, using=using)
    account_ids = [pk for kind, pk in identities if kind == "account"]
    character_ids = [pk for kind, pk in identities if kind == "character"]
    existing = (
        Recipient.objects.using(using)
        .filter(Q(account_id__in=account_ids) | Q(character_id__in=character_ids))
        .values_list("account_id", "character_id")
    )
    present = {
        ("account", account_id) if account_id else ("character", character_id)
        for account_id, character_id in existing
    }
    if create_account_owner:
        present.add(("account", account.pk))
    _lock_recipients(present, using=using)
    expanded = account_recipient_identities(
        {account.pk}, using=using, extra_identities=extra_identities
    )
    if not expanded <= identities:
        from .services import RetryRouting

        raise RetryRouting
    return present


def _lock_recipients(identities, *, using):
    """Lock account owners before character owners, by public identity order."""
    owners = []
    for kind, pk in sorted(
        identities, key=lambda item: (0 if item[0] == "account" else 1, item[1])
    ):
        field = f"{kind}_id"
        rows = Recipient.objects.using(using)
        rows.filter(**{field: pk}).update(revision=F("revision"))
        owners.append(rows.select_for_update().get(**{field: pk}))
    return owners


def _topic_receipt_grants(receipt_id, *, using):
    """Return the complete witnessed Topic grant set for one shared receipt."""
    from .models import TopicOccurrenceReceipt

    occurrence = (
        BoardPostDelivery.objects.using(using)
        .filter(receipt_id=receipt_id, occurrence__isnull=False)
        .select_related("occurrence")
        .values_list("occurrence_id", flat=True)
        .first()
    )
    if occurrence is not None:
        occurrence = TopicOccurrenceReceipt.objects.using(using).filter(pk=occurrence).first()
    if occurrence is None:
        occurrence = (
            TopicOccurrenceReceipt.objects.using(using).filter(topics_id=receipt_id).first()
        )
    if occurrence is None or not isinstance(occurrence.grants, dict):
        return None

    expected = set()
    for raw_account_id, source in occurrence.grants.items():
        if source not in {"topics", "plots", "boards"}:
            return None
        if source != "topics":
            continue
        try:
            account_id = int(raw_account_id)
        except (TypeError, ValueError):
            return None
        if account_id <= 0:
            return None
        expected.add(account_id)
    if not expected:
        return None

    rows = list(
        BoardPostDelivery.objects.using(using)
        .filter(receipt_id=receipt_id, source="topics", account_id__in=expected)
        .values("account_id", "state", "read_at", "cleared_at", "acknowledged_at", "resolved_at")
    )
    if expected - {row["account_id"] for row in rows}:
        return None
    return rows


def resolve_read(account, identities, *, using="default", recipients_locked=False):
    """Settle this account's existing Board activity after B commits a read.

    ``identities`` is an iterable of ``(post_id, created_at)`` tuples already
    checked by ``evennia_boards.presentation.unread_posts``. The caller owns
    the account lock and the surrounding transaction.
    """
    if not account or not identities or not storage_ready(using):
        return 0
    wanted = {(int(post_id), anchor) for post_id, anchor in identities}
    activities = list(
        BoardPostActivity.objects.using(using)
        .filter(account_id=account.pk, state__in=("pending", "active"))
        .order_by("pk")
    )
    activities = [
        activity
        for activity in activities
        if (activity.post_id, activity.post_created_at) in wanted
        or (activity.post_created_at is None and (activity.post_id, None) in wanted)
    ]
    if not activities:
        return 0

    grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(
            activity_id__in=[row.pk for row in activities], state=BoardPostDelivery.State.ACTIVE
        )
        .select_related("recipient")
        .order_by("recipient_id", "pk")
    )
    owner_ids = {row.recipient_id for row in grants}
    if not recipients_locked:
        owners = _lock_recipients({row.recipient.identity for row in grants}, using=using)
    else:
        owners = list(Recipient.objects.using(using).filter(pk__in=owner_ids))
    activities = list(
        BoardPostActivity.objects.using(using)
        .select_for_update()
        .filter(pk__in=[row.pk for row in activities])
        .order_by("pk")
    )
    grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(
            activity_id__in=[row.pk for row in activities], state=BoardPostDelivery.State.ACTIVE
        )
        .order_by("pk")
    )

    now = timezone.now()
    activity_ids = [row.pk for row in activities]
    BoardPostDelivery.objects.using(using).filter(
        activity_id__in=activity_ids, account_id=account.pk, state=BoardPostDelivery.State.ACTIVE
    ).update(
        state=BoardPostDelivery.State.RESOLVED,
        read_at=now,
        resolved_at=now,
    )
    BoardPostActivity.objects.using(using).filter(pk__in=activity_ids).update(
        state=BoardPostActivity.State.RESOLVED,
        read_at=now,
        resolved_at=now,
        resolved_reason="read",
        updated_at=now,
    )

    # Account-owned Boards rows have no other viewer clock. Topic rows are
    # projected through their per-account delivery grant and are aggregated
    # only once every positive grant is terminal.
    board_receipts = [
        grant.receipt_id
        for grant in grants
        if grant.source == "boards" and grant.receipt_id is not None
    ]
    if board_receipts:
        from .models import Notice, NoticeEvent

        board_events = NoticeEvent.objects.using(using).filter(
            notice__recipient__account_id=account.pk,
            notice__source="boards",
            pk__in=BoardPostDelivery.objects.using(using)
            .filter(receipt_id__in=board_receipts)
            .values_list("receipt__stored_event_id", flat=True),
        )
        notice_ids = set(board_events.values_list("notice_id", flat=True))
        board_events.filter(read_at__isnull=True).update(read_at=now)
        board_events.update(
            inactive_at=now,
            inactive_reason="resolved",
        )
        for notice_id in notice_ids:
            if (
                not NoticeEvent.objects.using(using)
                .filter(notice_id=notice_id, inactive_at__isnull=True)
                .exists()
            ):
                Notice.objects.using(using).filter(pk=notice_id, retired_at__isnull=True).update(
                    retired_at=now
                )

    topic_receipts = {
        grant.receipt_id
        for grant in grants
        if grant.source == "topics" and grant.receipt_id is not None
    }
    if topic_receipts:
        from .models import DeliveryReceipt, Notice, NoticeEvent

        for receipt_id in topic_receipts:
            receipt = DeliveryReceipt.objects.using(using).filter(pk=receipt_id).first()
            if receipt is None or receipt.stored_event_id is None:
                continue
            grants = _topic_receipt_grants(receipt_id, using=using)
            if grants is None or any(
                row["state"] == BoardPostDelivery.State.ACTIVE for row in grants
            ):
                continue
            event = NoticeEvent.objects.using(using).filter(pk=receipt.stored_event_id).first()
            if event is None:
                continue
            NoticeEvent.objects.using(using).filter(
                pk=event.pk,
                inactive_at__isnull=True,
            ).update(inactive_at=now, inactive_reason="resolved")
            if (
                not NoticeEvent.objects.using(using)
                .filter(notice_id=event.notice_id, inactive_at__isnull=True)
                .exists()
            ):
                Notice.objects.using(using).filter(
                    pk=event.notice_id, retired_at__isnull=True
                ).update(retired_at=now)

    for owner in owners:
        Recipient.objects.using(using).filter(pk=owner.pk).update(revision=F("revision") + 1)
    return len(activities)


def acknowledge_events(account, event_ids, operation, *, using="default"):
    """Record account-scoped Inbox read/clear clocks for managed Board topics."""
    if not account or not event_ids or operation not in {"read", "clear"}:
        return set()
    if not storage_ready(using):
        return set()
    from .models import DeliveryReceipt, NoticeEvent

    grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(
            account_id=account.pk,
            receipt__stored_event_id__in=set(event_ids),
        )
        .select_related("recipient", "activity")
        .order_by("recipient_id", "pk")
    )
    if not grants:
        return set()
    owners = _lock_recipients({row.recipient.identity for row in grants}, using=using)
    grant_ids = [row.pk for row in grants]
    now = timezone.now()
    updates = {
        "state": BoardPostDelivery.State.ACKNOWLEDGED,
        "acknowledged_at": now,
    }
    if operation == "clear":
        updates["cleared_at"] = now
    BoardPostDelivery.objects.using(using).filter(pk__in=grant_ids).update(**updates)
    current_activity_ids = [
        row.activity_id
        for row in grants
        if row.activity.current_delivery_id == row.pk
        and row.activity.state in (BoardPostActivity.State.ACTIVE, BoardPostActivity.State.PENDING)
    ]
    if current_activity_ids:
        activity_updates = {
            "state": BoardPostActivity.State.ACKNOWLEDGED,
            "acknowledged_at": now,
            "updated_at": now,
        }
        if operation == "clear":
            activity_updates["cleared_at"] = now
        BoardPostActivity.objects.using(using).filter(pk__in=current_activity_ids).update(
            **activity_updates
        )

    topic_receipts = {row.receipt_id for row in grants if row.source == "topics"}
    board_receipts = {row.receipt_id for row in grants if row.source == "boards"}
    if board_receipts:
        event_ids_for_board = set(
            DeliveryReceipt.objects.using(using)
            .filter(pk__in=board_receipts, stored_event_id__isnull=False)
            .values_list("stored_event_id", flat=True)
        )
        event_update = {"read_at": now}
        if operation == "clear":
            event_update["cleared_at"] = now
        NoticeEvent.objects.using(using).filter(pk__in=event_ids_for_board).update(**event_update)

    managed_ids = {
        row.receipt.stored_event_id
        for row in grants
        if row.receipt_id is not None and row.receipt.stored_event_id is not None
    }
    for receipt_id in topic_receipts:
        receipt = DeliveryReceipt.objects.using(using).filter(pk=receipt_id).first()
        if receipt is None or receipt.stored_event_id is None:
            continue
        grants = _topic_receipt_grants(receipt_id, using=using)
        if grants is None:
            continue
        if operation == "read":
            aggregate = all(
                row["read_at"] is not None
                or row["acknowledged_at"] is not None
                or row["cleared_at"] is not None
                or row["resolved_at"] is not None
                or row["state"] == BoardPostDelivery.State.TRANSFERRED
                for row in grants
            )
        else:
            aggregate = all(
                row["cleared_at"] is not None
                or row["resolved_at"] is not None
                or row["state"] == BoardPostDelivery.State.TRANSFERRED
                for row in grants
            )
        if aggregate:
            event_update = {"read_at": now}
            if operation == "clear":
                event_update["cleared_at"] = now
            NoticeEvent.objects.using(using).filter(pk=receipt.stored_event_id).update(
                **event_update
            )
    for owner in owners:
        Recipient.objects.using(using).filter(pk=owner.pk).update(revision=F("revision") + 1)
    return managed_ids
