# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Account-scoped arbitration and lifecycle state for linked Board posts.

This module stores only stable post identity and delivery evidence. It imports
the optional Boards package inside operations so Notices remains installable
and migratable without Boards.
"""

import re
from types import SimpleNamespace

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


def has_pruned_board_guard(account_id, post_id, *, using="default"):
    """Return whether a retained legacy Board receipt was pruned for this account."""
    if not storage_ready(using):
        return False
    return (
        BoardPostActivity.objects.using(using)
        .filter(
            account_id=account_id,
            post_key=f"legacy:{int(post_id)}",
            deliveries__source="boards",
            deliveries__receipt__disposition="retained",
            deliveries__receipt__stored_event__isnull=True,
        )
        .exists()
    )


def has_unproven_topic_claim(account_id, character_id, subject, *, using="default"):
    """Conservatively guard a legacy Topic item without an exact account grant."""
    if not storage_ready(using):
        return False
    from .models import BoardPostDelivery, TopicItemReceipt

    claim = (
        TopicItemReceipt.objects.using(using)
        .filter(recipient__character_id=character_id, subject=subject)
        .first()
    )
    if claim is None or claim.delivery_id is None:
        return False
    receipt = claim.delivery
    if (
        receipt.source != "topics"
        or receipt.disposition != "retained"
        or not re.fullmatch(r"topic-follow-[1-9][0-9]*", receipt.event_id)
    ):
        return False
    from .models import TopicOccurrenceReceipt, TopicOutbox, ViewerSuppression

    if (
        ViewerSuppression.objects.using(using)
        .filter(receipt=receipt, account_id=account_id)
        .exists()
    ):
        return False
    outbox = (
        TopicOutbox.objects.using(using)
        .filter(
            pk=int(receipt.event_id.removeprefix("topic-follow-")),
            recipient_id=claim.recipient_id,
            subject=subject,
        )
        .first()
    )
    if outbox is not None:
        if outbox.occurrence:
            occurrence = (
                TopicOccurrenceReceipt.objects.using(using)
                .filter(
                    recipient_id=claim.recipient_id,
                    occurrence=outbox.occurrence,
                    topics_id=receipt.pk,
                )
                .first()
            )
            if occurrence is not None and occurrence.grants.get(str(account_id)) == "plots":
                return False
        paths = list(outbox.paths.filter(claim=claim))
        if (
            paths
            and all(
                isinstance(path.witness, dict) and isinstance(path.witness.get("viewers"), list)
                for path in paths
            )
            and all(
                account_id not in path.witness["viewers"] or account_id in path.suppressed_accounts
                for path in paths
            )
        ):
            return False
    return (
        not BoardPostDelivery.objects.using(using)
        .filter(
            account_id=account_id,
            recipient__character_id=character_id,
            item_receipt=claim,
            source="topics",
        )
        .exists()
    )


def record_board_candidate(account, subscription, post, *, using="default"):
    """Remember an exact eligible subscription generation before progress moves."""
    post_id, board_id, _, _, anchor = post
    if not storage_ready(using):
        return None
    if has_pruned_board_guard(account.pk, post_id, using=using):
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

    old_notice_id = event.notice_id
    active_slot = None
    if delivery.source == "boards" and event.replacement_key:
        active_slot = (
            BoardPostDelivery.objects.using(using)
            .filter(
                account_id=delivery.account_id,
                recipient_id=delivery.recipient_id,
                source="boards",
                state=BoardPostDelivery.State.ACTIVE,
                activity__state=BoardPostActivity.State.ACTIVE,
                activity__current_source="boards",
                activity__current_delivery_id=F("pk"),
                receipt__stored_event__replacement_key=event.replacement_key,
                receipt__stored_event__inactive_at__isnull=True,
                receipt__stored_event__read_at__isnull=True,
                receipt__stored_event__cleared_at__isnull=True,
                receipt__stored_event__notice__retired_at__isnull=True,
            )
            .exclude(pk=delivery.pk)
            .select_related("receipt__stored_event")
            .order_by("pk")
            .first()
        )
    if active_slot is not None:
        event.notice_id = active_slot.receipt.stored_event.notice_id
        if event.notice_id != old_notice_id:
            event.save(using=using, update_fields=("notice",))
            if (
                not NoticeEvent.objects.using(using)
                .filter(
                    notice_id=old_notice_id,
                    inactive_at__isnull=True,
                    read_at__isnull=True,
                    cleared_at__isnull=True,
                )
                .exists()
            ):
                Notice.objects.using(using).filter(pk=old_notice_id).update(
                    retired_at=timezone.now()
                )
    elif event.notice.retired_at is not None:
        Notice.objects.using(using).filter(pk=old_notice_id).update(retired_at=None)

    delivery.state = BoardPostDelivery.State.ACTIVE
    delivery.transferred_at = None
    delivery.save(using=using, update_fields=("state", "transferred_at"))
    return True


def ensure_activity(account, post, *, using="default"):
    """Create the account/post ledger even when the Topics path stands alone."""
    post_id, board_id, _, _, anchor = post
    if not storage_ready(using):
        return None
    if has_pruned_board_guard(account.pk, post_id, using=using):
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


def transfer_delivery(delivery, *, now=None, using="default"):
    """Transfer one pending grant, retiring only its account-owned Board event."""
    if delivery.state != BoardPostDelivery.State.ACTIVE:
        return
    now = now or timezone.now()
    if delivery.source == "boards" and delivery.receipt_id is not None:
        from .models import DeliveryReceipt

        receipt = (
            DeliveryReceipt.objects.using(using)
            .select_related("stored_event__notice__recipient")
            .filter(pk=delivery.receipt_id, disposition="retained")
            .first()
        )
        event = receipt.stored_event if receipt and receipt.stored_event_id else None
        if (
            event is not None
            and receipt.source == "boards"
            and receipt.event_id == delivery.event_id
            and receipt.fingerprint == delivery.fingerprint
            and event.event_id == delivery.event_id
            and event.notice.source == "boards"
            and event.notice.recipient.account_id == delivery.account_id
            and event.notice.recipient.character_id is None
            and event.read_at is None
            and event.cleared_at is None
            and event.hint_attempted_at is None
            and event.inactive_at is None
            and delivery.hint_attempted_at is None
        ):
            event.inactive_at = now
            event.inactive_reason = "transferred"
            event.save(using=using, update_fields=("inactive_at", "inactive_reason"))
    delivery.state = BoardPostDelivery.State.TRANSFERRED
    delivery.transferred_at = now
    delivery.save(using=using, update_fields=("state", "transferred_at"))


def _withdraw_native_topics_grant(delivery, *, using):
    """Keep the original native receipt and withdraw only this account's winner."""
    if delivery.occurrence_id is None:
        return
    occurrence = delivery.occurrence
    grants = dict(occurrence.grants or {})
    account_key = str(delivery.account_id)
    if grants.get(account_key) == "topics":
        grants[account_key] = "boards"
        occurrence.grants = grants
        occurrence.save(using=using, update_fields=("grants",))


def _transfer_topic_delivery(activity, *, using, now):
    """Withdraw this account's native Topics grants after a Board transfer.

    Earlier character-specific losers can retain their old native occurrence
    grants after legacy reconciliation selected one quiet Topics winner.
    Their original receipts stay bound, but neither character may retain a
    positive native Topics grant once the Board delivery wins.
    """
    grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(
            activity=activity,
            source="topics",
            state__in=(BoardPostDelivery.State.ACTIVE, BoardPostDelivery.State.TRANSFERRED),
        )
        .select_related("occurrence")
        .order_by("pk")
    )
    for grant in grants:
        transfer_delivery(grant, now=now, using=using)
        _withdraw_native_topics_grant(grant, using=using)


def route_board_post(account, subscription, post, event, *, fresh=False, using="default"):
    """Route one eligible Boards constituent and bind its durable account claim."""
    if not integration_ready(using):
        return None
    from .services import RetryRouting, effective_mode, route

    preferred_mode = effective_mode(account, "boards")
    if preferred_mode == "off":
        return None
    post_id = post[0]
    if has_pruned_board_guard(account.pk, post_id, using=using):
        _mark_subscription_handled(
            subscription,
            post,
            using=using,
            reason="boards",
        )
        return RouteResult("settled")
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

    mode = preferred_mode
    topic_candidates = list(
        activity.topic_candidates.filter(
            Q(settled_at__isnull=True)
            | Q(
                settled_reason="topics",
                activity__state=BoardPostActivity.State.ACTIVE,
                activity__current_source="topics",
                activity__hint_attempted_at__isnull=True,
                activity__current_delivery__state=BoardPostDelivery.State.ACTIVE,
                activity__current_delivery__hint_attempted_at__isnull=True,
                activity__current_delivery__acknowledged_at__isnull=True,
                activity__current_delivery__read_at__isnull=True,
                activity__current_delivery__cleared_at__isnull=True,
                activity__current_delivery__resolved_at__isnull=True,
            )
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
    from django.conf import settings

    from evennia_links.notices import NoticeContext, authorize_context, source_registry

    from .topics import _pending_paths, _visible_path, probe_native_plot_for_account

    adapter = source_registry().get("topics")
    validated = []
    native_decisions = {}
    candidate_keys = set()
    topics_enabled = (
        getattr(settings, "NOTICES_TOPICS_ENABLED", True)
        and adapter is not None
        and effective_mode(account, "topics") != "off"
    )
    if topics_enabled:
        for candidate in topic_candidates:
            outbox = candidate.evidence.outbox
            if has_unproven_topic_claim(
                account.pk,
                candidate.recipient.character_id,
                outbox.subject,
                using=using,
            ):
                continue
            paths = _pending_paths(outbox, using, [candidate.evidence])
            context = NoticeContext(account, candidate.recipient.character)
            if not paths or not authorize_context(context) or not adapter.available(context):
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
                native_key = (outbox.pk, account.pk)
                decision = native_decisions.get(native_key)
                if decision is None:
                    decision = probe_native_plot_for_account(
                        account,
                        outbox,
                        _pending_paths(outbox, using),
                        using,
                    )
                    native_decisions[native_key] = decision
                if decision == "defer":
                    candidate_deferred = True
                elif decision == "topics":
                    validated.append(candidate)
                    candidate_keys.add((outbox.pk, candidate.evidence_id))

        # The source producer may have committed an exact Topic outbox before
        # its dispatcher runs. Probe that live path as well, so a Board
        # callback cannot bypass native Plot/Topics arbitration by winning the
        # on-commit callback race.
        from .models import TopicOutbox

        post_id, _, _, _, anchor = post
        subject = f"evennia_boards.post:{post_id}:{anchor.isoformat()}"
        for outbox in (
            TopicOutbox.objects.using(using)
            .filter(subject=subject, settled_at__isnull=True)
            .select_related("recipient__character")
            .order_by("pk")
        ):
            owner = outbox.recipient
            if not owner.character_id:
                continue
            context = NoticeContext(account, owner.character)
            if not authorize_context(context) or not adapter.available(context):
                continue
            if has_unproven_topic_claim(
                account.pk,
                owner.character_id,
                outbox.subject,
                using=using,
            ):
                continue
            all_paths = _pending_paths(outbox, using)
            for path in all_paths:
                if (outbox.pk, path.pk) in candidate_keys:
                    continue
                witness = path.witness if isinstance(path.witness, dict) else {}
                if account.pk not in witness.get("viewers", ()) or account.pk in (
                    path.suppressed_accounts or ()
                ):
                    continue
                try:
                    visible = _visible_path(
                        [path],
                        context,
                        using,
                        pending=True,
                        witnessed_account=account.pk,
                    )
                except RetryRouting:
                    candidate_deferred = True
                    continue
                if visible is None:
                    continue
                native_key = (outbox.pk, account.pk)
                decision = native_decisions.get(native_key)
                if decision is None:
                    decision = probe_native_plot_for_account(
                        account,
                        outbox,
                        all_paths,
                        using,
                    )
                    native_decisions[native_key] = decision
                if decision == "defer":
                    candidate_deferred = True
                elif decision == "topics":
                    validated.append(
                        SimpleNamespace(
                            pk=None,
                            evidence=path,
                            evidence_id=path.pk,
                            recipient=owner,
                        )
                    )
                    candidate_keys.add((outbox.pk, path.pk))
    topic_candidates = validated
    if candidate_deferred:
        return RouteResult("retry")
    # Only a currently validated path can participate in arbitration. The
    # attempted-hint barrier above already handles committed winners.
    topic_mode = effective_mode(account, "topics") if topic_candidates else None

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
        persisted_ids = [row.pk for row in topic_candidates if row.pk is not None]
        if persisted_ids:
            BoardPostCandidate.objects.using(using).filter(pk__in=persisted_ids).update(
                settled_at=now, settled_reason="boards"
            )
    _mark_subscription_handled(subscription, post, using=using, reason="boards")
    return result


def reconcile_legacy_account(
    account, *, using="default", for_routing=False, locked_identities=None, projection=False
):
    """Attach provable pre-ledger receipts before Board discovery resumes.

    This is safe to call on every account preparation: it only creates missing
    associations from retained receipts and immutable source evidence. Current
    roster membership alone never creates a Topic grant.
    """
    if not account or not apps.is_installed("evennia_boards") or not storage_ready(using):
        return 0
    from evennia.accounts.models import AccountDB

    from evennia_links.characters import playable_accounts

    from .models import (
        BoardPostActivity,
        BoardPostDelivery,
        BoardPostGrantEvidence,
        DeliveryReceipt,
        TopicItemReceipt,
        TopicOccurrenceReceipt,
        TopicOutbox,
        ViewerSuppression,
    )
    from .services import _stored_event_fingerprint

    board_receipt_rows = DeliveryReceipt.objects.using(using).filter(
        recipient__account_id=account.pk, source="boards", disposition="retained"
    )
    topic_claim_rows = TopicItemReceipt.objects.using(using).filter(
        subject__startswith="evennia_boards.post:",
        delivery__source="topics",
        delivery__disposition="retained",
    )
    scoped_delivery_rows = BoardPostDelivery.objects.using(using).filter(
        account_id=account.pk,
        source="topics",
        receipt__source="topics",
        receipt__disposition="retained",
        receipt__stored_event__isnull=False,
    )
    # Ordinary Inbox projections without any Board evidence need no roster
    # scan or recipient locks for legacy reconciliation. Write/route callers
    # still require their full lock set even when no retained receipt exists.
    if projection and not (
        board_receipt_rows.exists() or scoped_delivery_rows.exists() or topic_claim_rows.exists()
    ):
        return 0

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
    board_receipts = list(board_receipt_rows.select_related("stored_event").order_by("pk"))
    topic_claims = list(
        topic_claim_rows.filter(recipient__character_id__in=characters)
        .select_related("recipient", "delivery__stored_event")
        .order_by("pk")
    )
    scoped_deliveries = list(
        scoped_delivery_rows.select_related(
            "activity",
            "recipient",
            "item_receipt",
            "receipt__stored_event__notice__recipient",
            "occurrence",
        ).order_by("pk")
    )
    if projection and not board_receipts and not topic_claims and not scoped_deliveries:
        return 0
    extra_identities = {row.recipient.identity for row in topic_claims}
    if locked_identities is None:
        locked_identities = lock_account_recipients(
            account,
            using=using,
            extra_identities=extra_identities,
            create_account_owner=for_routing,
        )
    verify_account_recipient_locks(
        account, locked_identities, using=using, extra_identities=extra_identities
    )
    if not board_receipts and not topic_claims and not scoped_deliveries:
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

    def sync_legacy_delivery(delivery, event):
        """Import old-wheel event clocks without reopening a terminal grant."""
        if (
            event is not None
            and isinstance(event.payload, dict)
            and event.payload.get("scope") == "board-post-v1"
        ):
            return
        desired = delivery_state(event)
        terminal = {
            BoardPostDelivery.State.ACKNOWLEDGED,
            BoardPostDelivery.State.RESOLVED,
            BoardPostDelivery.State.SETTLED,
        }
        fields = []
        if delivery.state not in terminal and desired != BoardPostDelivery.State.ACTIVE:
            delivery.state = desired
            fields.append("state")
        if event is not None:
            for field, value in (
                ("hint_attempted_at", event.hint_attempted_at),
                ("read_at", event.read_at),
                ("cleared_at", event.cleared_at),
                ("resolved_at", event.read_at),
            ):
                current = getattr(delivery, field)
                if value is not None and (current is None or value > current):
                    setattr(delivery, field, value)
                    fields.append(field)
        if fields:
            delivery.save(using=using, update_fields=tuple(dict.fromkeys(fields)))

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
        delivery, created = BoardPostDelivery.objects.using(using).get_or_create(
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
        if not created:
            sync_legacy_delivery(delivery, event)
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
        if event.event_id != receipt.event_id or receipt.fingerprint != _stored_event_fingerprint(
            event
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
                or native_occurrence.topics_id != receipt.pk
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
        delivery, created = BoardPostDelivery.objects.using(using).get_or_create(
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
        if not created:
            sync_legacy_delivery(delivery, event)
        if delivery.occurrence_id is None and native_occurrence is not None:
            delivery.occurrence = native_occurrence
            delivery.save(using=using, update_fields=("occurrence",))
        BoardPostGrantEvidence.objects.using(using).bulk_create(
            [BoardPostGrantEvidence(delivery=delivery, evidence=path) for path in eligible],
            ignore_conflicts=True,
        )
        if (
            delivery.state in {BoardPostDelivery.State.ACTIVE, BoardPostDelivery.State.TRANSFERRED}
            and event.hint_attempted_at is None
            and event.read_at is None
            and event.cleared_at is None
        ):
            for path in eligible:
                record_topic_candidate(activity, account, claim.recipient, path, using=using)
        touched[activity.pk] = activity

    for delivery in scoped_deliveries:
        activity = delivery.activity
        recipient = delivery.recipient
        receipt = delivery.receipt
        event = receipt.stored_event
        claim = delivery.item_receipt
        match = re.fullmatch(
            r"board-topic-(?P<outbox_id>[1-9][0-9]*)-(?P<account_id>[1-9][0-9]*)-"
            r"(?P<character_id>[1-9][0-9]*)",
            delivery.event_id,
        )
        if (
            claim is None
            or activity.post_created_at is None
            or receipt.event_id != delivery.event_id
            or receipt.recipient_id != recipient.pk
            or delivery.fingerprint != receipt.fingerprint
            or event.event_id != delivery.event_id
            or event.notice.source != "topics"
            or event.notice.recipient_id != recipient.pk
            or not isinstance(event.payload, dict)
            or event.payload.get("scope") != "board-post-v1"
            or event.payload.get("claim") is not None
            or not match
            or int(match.group("account_id")) != account.pk
            or int(match.group("character_id")) != recipient.character_id
            or recipient.character_id not in characters
            or claim.recipient_id != recipient.pk
            or claim.subject
            != f"evennia_boards.post:{activity.post_id}:{activity.post_created_at.isoformat()}"
        ):
            continue
        outbox = (
            TopicOutbox.objects.using(using)
            .filter(
                pk=int(match.group("outbox_id")),
                recipient_id=recipient.pk,
                subject=claim.subject,
            )
            .first()
        )
        if outbox is None:
            continue
        if (
            receipt.fingerprint != _stored_event_fingerprint(event)
            or ViewerSuppression.objects.using(using)
            .filter(receipt=receipt, account=account)
            .exists()
        ):
            continue
        if outbox.occurrence:
            if (
                delivery.occurrence_id is None
                or delivery.occurrence.occurrence != outbox.occurrence
                or delivery.occurrence.recipient_id != recipient.pk
                or not isinstance(delivery.occurrence.grants, dict)
                or delivery.occurrence.grants.get(str(account.pk)) not in {"topics", "boards"}
            ):
                continue
        elif delivery.occurrence_id is not None:
            continue
        evidence = list(
            BoardPostGrantEvidence.objects.using(using)
            .filter(delivery=delivery, evidence__outbox=outbox, evidence__claim=claim)
            .select_related("evidence")
        )
        if not evidence:
            continue
        proven = False
        for attachment in evidence:
            witness = (
                attachment.evidence.witness if isinstance(attachment.evidence.witness, dict) else {}
            )
            viewers = witness.get("viewers")
            suppressed_path = attachment.evidence.suppressed_accounts or ()
            if (
                isinstance(viewers, list)
                and all(type(viewer) is int and viewer > 0 for viewer in viewers)
                and all(type(viewer) is int and viewer > 0 for viewer in suppressed_path)
                and account.pk in viewers
                and account.pk not in suppressed_path
            ):
                proven = True
                break
        if proven:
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
                    transfer_delivery(delivery, now=activity.updated_at, using=using)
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
            transfer_delivery(loser, now=now, using=using)
            if winner.source == "boards" and loser.source == "topics":
                _withdraw_native_topics_grant(loser, using=using)
        if winner.source == "boards":
            for grant in deliveries:
                if grant.source == "topics" and grant.state == BoardPostDelivery.State.TRANSFERRED:
                    _withdraw_native_topics_grant(grant, using=using)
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

    verify_account_recipient_locks(
        account, locked_identities, using=using, extra_identities=extra_identities
    )
    if touched:
        try:
            from evennia_boards.presentation import _resolve_notice_activity
        except ImportError:
            return len(touched)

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


def account_ids_for_recipient(recipient, *, using="default"):
    """Find every current or retained account whose state can depend on an owner."""
    if recipient.account_id:
        return {recipient.account_id}
    if not recipient.character_id or not storage_ready(using):
        return set()

    from evennia.accounts.models import AccountDB

    from evennia_links.characters import playable_accounts

    from .models import BoardPostCandidate, BoardPostDelivery

    character_id = recipient.character_id
    ids = {
        account_id
        for account_id, roster in playable_accounts(AccountDB.objects.using(using))
        if any(character.pk == character_id for character in roster)
    }
    ids.update(
        BoardPostDelivery.objects.using(using)
        .filter(recipient=recipient)
        .values_list("account_id", flat=True)
    )
    ids.update(
        BoardPostCandidate.objects.using(using)
        .filter(recipient=recipient)
        .values_list("activity__account_id", flat=True)
    )
    return ids


def _present_recipient_identities(identities, *, using):
    account_ids = [pk for kind, pk in identities if kind == "account"]
    character_ids = [pk for kind, pk in identities if kind == "character"]
    existing = (
        Recipient.objects.using(using)
        .filter(Q(account_id__in=account_ids) | Q(character_id__in=character_ids))
        .values_list("account_id", "character_id")
    )
    return {
        ("account", account_id) if account_id else ("character", character_id)
        for account_id, character_id in existing
    }


def verify_account_recipient_locks(
    account, locked_identities, *, using="default", extra_identities=()
):
    """Reject newly discovered owners before acquiring any additional lock."""
    from .services import RetryRouting

    expanded = account_recipient_identities(
        {account.pk}, using=using, extra_identities=extra_identities
    )
    if not _present_recipient_identities(expanded, using=using) <= locked_identities:
        raise RetryRouting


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

    from .services import _lock_recipients, _recipient

    identities = account_recipient_identities(
        {account.pk}, using=using, extra_identities=extra_identities
    )
    if create_account_owner:
        _recipient("account", account.pk, using=using)
    present = _present_recipient_identities(identities, using=using)
    _lock_recipients(present, using=using)
    if (
        not account_recipient_identities(
            {account.pk}, using=using, extra_identities=extra_identities
        )
        <= identities
    ):
        from .services import RetryRouting

        raise RetryRouting
    verify_account_recipient_locks(account, present, using=using, extra_identities=extra_identities)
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


def _receipt_grant_state(grant):
    """Represent lifecycle clocks without exposing losing-source history."""
    activity = grant.activity
    current = activity.current_delivery
    transfer_terminal = grant.state == BoardPostDelivery.State.TRANSFERRED and (
        activity.state != BoardPostActivity.State.ACTIVE
        or activity.hint_attempted_at is not None
        or current is None
        or current.state != BoardPostDelivery.State.ACTIVE
        or current.hint_attempted_at is not None
    )
    return {
        "account_id": grant.account_id,
        "state": grant.state,
        "read_at": grant.read_at,
        "cleared_at": grant.cleared_at,
        "acknowledged_at": grant.acknowledged_at,
        "resolved_at": grant.resolved_at,
        "transfer_terminal": transfer_terminal,
    }


def _topic_receipt_grants(receipt_id, *, using):
    """Return every exact account grant for one immutable Topic receipt."""
    from .models import (
        DeliveryReceipt,
        TopicItemReceipt,
        TopicOccurrenceReceipt,
        TopicOutbox,
        ViewerSuppression,
    )

    receipt = (
        DeliveryReceipt.objects.using(using)
        .select_related("stored_event")
        .filter(pk=receipt_id, source="topics")
        .first()
    )
    if receipt is None or receipt.disposition != "retained":
        return None
    event = receipt.stored_event
    if (
        event is None
        or event.notice.source != "topics"
        or event.notice.recipient_id != receipt.recipient_id
        or event.event_id != receipt.event_id
    ):
        return None
    payload = event.payload if isinstance(event.payload, dict) else {}

    rows_query = BoardPostDelivery.objects.using(using).filter(
        receipt_id=receipt_id,
        source="topics",
    )
    if payload.get("scope") == "board-post-v1":
        rows = list(
            rows_query.select_related("activity", "recipient", "item_receipt")
            .prefetch_related("evidence__outbox")
            .order_by("pk")
        )
        if len(rows) != 1:
            return None
        row = rows[0]
        claim = row.item_receipt
        match = re.fullmatch(r"board-topic-([1-9][0-9]*)-([1-9][0-9]*)-([1-9][0-9]*)", row.event_id)
        if (
            claim is None
            or row.activity.post_created_at is None
            or row.receipt_id != receipt.pk
            or row.event_id != receipt.event_id
            or row.recipient_id != receipt.recipient_id
            or row.fingerprint != receipt.fingerprint
            or claim.recipient_id != row.recipient_id
            or not match
            or int(match.group(2)) != row.account_id
            or int(match.group(3)) != row.recipient.character_id
        ):
            return None
        outbox_id = int(match.group(1))
        subject = (
            f"evennia_boards.post:{row.activity.post_id}:{row.activity.post_created_at.isoformat()}"
        )
        if claim.subject != subject:
            return None
        outbox = (
            TopicOutbox.objects.using(using)
            .filter(pk=outbox_id, recipient_id=row.recipient_id, subject=subject)
            .first()
        )
        evidence = list(row.evidence.all())
        if (
            outbox is None
            or not evidence
            or any(path.outbox_id != outbox.pk or path.claim_id != claim.pk for path in evidence)
        ):
            return None
        witness_accounts = set()
        for path in evidence:
            witness = path.witness if isinstance(path.witness, dict) else {}
            viewers = witness.get("viewers")
            path_suppressed = path.suppressed_accounts or ()
            if (
                not isinstance(viewers, list)
                or any(type(viewer) is not int or viewer <= 0 for viewer in viewers)
                or any(type(viewer) is not int or viewer <= 0 for viewer in path_suppressed)
            ):
                return None
            witness_accounts.update(set(viewers) - set(path_suppressed))
        if row.account_id not in witness_accounts:
            return None
        return [_receipt_grant_state(row)]

    legacy_claim = TopicItemReceipt.objects.using(using).filter(delivery_id=receipt.pk).first()
    legacy_match = re.fullmatch(r"topic-follow-([1-9][0-9]*)", receipt.event_id)
    if (
        legacy_claim is None
        or not legacy_match
        or payload.get("claim") != legacy_claim.pk
        or legacy_claim.recipient_id != receipt.recipient_id
    ):
        return None
    outbox = (
        TopicOutbox.objects.using(using)
        .filter(
            pk=int(legacy_match.group(1)),
            recipient_id=legacy_claim.recipient_id,
            subject=legacy_claim.subject,
        )
        .first()
    )
    if outbox is None:
        return None

    suppressed = set(
        ViewerSuppression.objects.using(using)
        .filter(receipt=receipt)
        .values_list("account_id", flat=True)
    )
    occurrence = TopicOccurrenceReceipt.objects.using(using).filter(topics_id=receipt_id).first()
    if occurrence is None:
        occurrence_id = (
            rows_query.exclude(occurrence_id=None).values_list("occurrence_id", flat=True).first()
        )
        if occurrence_id is not None:
            occurrence = (
                TopicOccurrenceReceipt.objects.using(using).filter(pk=occurrence_id).first()
            )
    expected = set()
    if occurrence is not None:
        if (
            occurrence.topics_id != receipt_id
            or occurrence.recipient_id != receipt.recipient_id
            or occurrence.occurrence != outbox.occurrence
            or not occurrence.occurrence
            or not isinstance(occurrence.grants, dict)
        ):
            return None
        witnessed = set()
        paths = list(outbox.paths.filter(claim=legacy_claim).order_by("pk"))
        if not paths:
            return None
        for path in paths:
            witness = path.witness if isinstance(path.witness, dict) else {}
            viewers = witness.get("viewers")
            path_suppressed = path.suppressed_accounts or ()
            if (
                not isinstance(viewers, list)
                or any(type(pk) is not int or pk <= 0 for pk in viewers)
                or any(type(pk) is not int or pk <= 0 for pk in path_suppressed)
            ):
                return None
            witnessed.update(set(viewers) - set(path_suppressed))
        bound_accounts = set(
            rows_query.filter(
                occurrence=occurrence,
                item_receipt=legacy_claim,
                event_id=receipt.event_id,
                fingerprint=receipt.fingerprint,
            ).values_list("account_id", flat=True)
        )
        for raw_account_id, source in occurrence.grants.items():
            if source not in {"topics", "plots", "boards"}:
                return None
            if source in {"topics", "boards"}:
                try:
                    account_id = int(raw_account_id)
                except (TypeError, ValueError):
                    return None
                if account_id <= 0 or str(account_id) != raw_account_id:
                    return None
                if (
                    account_id in witnessed
                    and account_id not in suppressed
                    and (source == "topics" or account_id in bound_accounts)
                ):
                    expected.add(account_id)
    else:
        claim = legacy_claim
        if claim is None or claim.subject == "" or outbox.occurrence:
            return None
        paths = list(outbox.paths.filter(claim=claim).order_by("pk"))
        if not paths:
            return None
        for path in paths:
            witness = path.witness if isinstance(path.witness, dict) else {}
            viewers = witness.get("viewers")
            if not isinstance(viewers, list) or any(
                type(pk) is not int or pk <= 0 for pk in viewers
            ):
                return None
            path_suppressed = path.suppressed_accounts or ()
            if any(type(pk) is not int or pk <= 0 for pk in path_suppressed):
                return None
            expected.update(set(viewers) - set(path_suppressed) - suppressed)
    from evennia.accounts.models import AccountDB

    expected = set(
        AccountDB.objects.using(using).filter(pk__in=expected).values_list("pk", flat=True)
    )
    rows = list(
        rows_query.filter(account_id__in=expected).select_related("activity__current_delivery")
    )
    if expected != {row.account_id for row in rows}:
        return None
    return [_receipt_grant_state(row) for row in rows]


def settle_terminal_topic_transfers(events, *, using="default"):
    """Finalize losing Topic grants whose winning path can no longer transfer.

    Maintenance owns the accounts and recipient locks for these events.
    Transferred grants keep their invisible state, with a terminal timestamp
    for expiry. Shared receipt clocks are set only after exact grant proof.
    """
    events_by_id = {event.pk: event for event in events if event.notice.source == "topics"}
    transfers = (
        BoardPostDelivery.objects.using(using)
        .filter(
            receipt__stored_event_id__in=events_by_id,
            source="topics",
            state=BoardPostDelivery.State.TRANSFERRED,
        )
        .select_related("activity__current_delivery", "receipt")
    )
    receipt_ids = {}
    for transfer in transfers:
        if not _receipt_grant_state(transfer)["transfer_terminal"]:
            continue
        activity = transfer.activity
        if transfer.resolved_at is None:
            transfer.resolved_at = (
                activity.resolved_at
                or activity.acknowledged_at
                or (activity.hint_attempted_at or activity.updated_at)
            )
            transfer.save(using=using, update_fields=("resolved_at",))
        receipt_ids[transfer.receipt_id] = transfer.receipt.stored_event_id
    for receipt_id, event_id in receipt_ids.items():
        grants = _topic_receipt_grants(receipt_id, using=using)
        if not grants or not all(
            grant["transfer_terminal"]
            or grant["state"]
            in {
                BoardPostDelivery.State.ACKNOWLEDGED,
                BoardPostDelivery.State.RESOLVED,
                BoardPostDelivery.State.SETTLED,
            }
            for grant in grants
        ):
            continue
        clock = max(
            (
                grant[field]
                for grant in grants
                for field in ("read_at", "cleared_at", "acknowledged_at", "resolved_at")
                if grant[field] is not None
            ),
            default=None,
        )
        if clock is None:
            continue
        event = events_by_id[event_id]
        fields = []
        if event.read_at is None:
            event.read_at = clock
            fields.append("read_at")
        if event.cleared_at is None and all(
            grant["cleared_at"] or grant["resolved_at"] or grant["transfer_terminal"]
            for grant in grants
        ):
            event.cleared_at = clock
            fields.append("cleared_at")
        if fields:
            event.save(using=using, update_fields=fields)


def _settle_board_siblings(account_id, activity_ids, now, *, using, clear=False):
    """Retire losing Board slots without making transferred events historical."""
    if not activity_ids:
        return
    from .models import Notice, NoticeEvent

    deliveries = list(
        BoardPostDelivery.objects.using(using)
        .filter(
            account_id=account_id,
            activity_id__in=activity_ids,
            source="boards",
        )
        .select_related("receipt")
        .order_by("pk")
    )
    event_ids = {
        delivery.receipt.stored_event_id
        for delivery in deliveries
        if delivery.receipt_id and delivery.receipt.stored_event_id
    }
    transferred_event_ids = {
        delivery.receipt.stored_event_id
        for delivery in deliveries
        if delivery.state == BoardPostDelivery.State.TRANSFERRED
        and delivery.receipt_id
        and delivery.receipt.stored_event_id
    }
    transferred_delivery_ids = [
        delivery.pk
        for delivery in deliveries
        if delivery.state == BoardPostDelivery.State.TRANSFERRED
    ]
    if transferred_delivery_ids:
        transferred = BoardPostDelivery.objects.using(using).filter(pk__in=transferred_delivery_ids)
        transferred.filter(read_at__isnull=True).update(read_at=now)
        transferred.filter(resolved_at__isnull=True).update(resolved_at=now)

    events = NoticeEvent.objects.using(using).filter(
        notice__recipient__account_id=account_id,
        notice__source="boards",
        pk__in=event_ids,
    )
    notice_ids = set(events.values_list("notice_id", flat=True))
    active_events = events.exclude(pk__in=transferred_event_ids)
    active_events.filter(read_at__isnull=True).update(read_at=now)
    if clear:
        active_events.filter(cleared_at__isnull=True).update(cleared_at=now)
    active_events.filter(inactive_at__isnull=True).update(
        inactive_at=now, inactive_reason="resolved"
    )
    for notice_id in notice_ids:
        if (
            not NoticeEvent.objects.using(using)
            .filter(
                notice_id=notice_id,
                inactive_at__isnull=True,
            )
            .exists()
        ):
            Notice.objects.using(using).filter(pk=notice_id, retired_at__isnull=True).update(
                retired_at=now
            )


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
    _settle_board_siblings(account.pk, activity_ids, now, using=using)
    BoardPostDelivery.objects.using(using).filter(
        activity_id__in=activity_ids,
        account_id=account.pk,
        source="topics",
        state=BoardPostDelivery.State.TRANSFERRED,
        resolved_at__isnull=True,
    ).update(resolved_at=now)

    topic_receipts = set(
        BoardPostDelivery.objects.using(using)
        .filter(
            account_id=account.pk,
            activity_id__in=activity_ids,
            source="topics",
            receipt_id__isnull=False,
        )
        .values_list("receipt_id", flat=True)
    )
    if topic_receipts:
        from .models import DeliveryReceipt, Notice, NoticeEvent

        for receipt_id in topic_receipts:
            receipt = DeliveryReceipt.objects.using(using).filter(pk=receipt_id).first()
            if receipt is None or receipt.stored_event_id is None:
                continue
            grants = _topic_receipt_grants(receipt_id, using=using)
            if grants is None or any(
                row["state"] == BoardPostDelivery.State.ACTIVE
                or (
                    row["state"] == BoardPostDelivery.State.TRANSFERRED
                    and not row["transfer_terminal"]
                )
                for row in grants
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


def acknowledge_events(account, event_ids, operation, *, using="default", locked_identities=None):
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
    if locked_identities is None:
        owners = _lock_recipients({row.recipient.identity for row in grants}, using=using)
    else:
        verify_account_recipient_locks(account, locked_identities, using=using)
        owners = list(
            Recipient.objects.using(using).filter(pk__in={row.recipient_id for row in grants})
        )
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
        _settle_board_siblings(
            account.pk,
            current_activity_ids,
            now,
            using=using,
            clear=operation == "clear",
        )

    BoardPostDelivery.objects.using(using).filter(
        activity_id__in=current_activity_ids,
        account_id=account.pk,
        source="topics",
        state=BoardPostDelivery.State.TRANSFERRED,
        resolved_at__isnull=True,
    ).update(resolved_at=now)
    topic_receipts = {row.receipt_id for row in grants if row.source == "topics"}
    topic_receipts.update(
        BoardPostDelivery.objects.using(using)
        .filter(
            account_id=account.pk,
            activity_id__in=current_activity_ids,
            source="topics",
            receipt_id__isnull=False,
        )
        .values_list("receipt_id", flat=True)
    )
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
                or row["transfer_terminal"]
                for row in grants
            )
        else:
            aggregate = all(
                row["cleared_at"] is not None
                or row["resolved_at"] is not None
                or row["transfer_terminal"]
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


def settle_removed_events(account, event_ids, *, using="default"):
    """Consume this account's grants before an Ignore snapshot removes payload."""
    if not account or not event_ids or not storage_ready(using):
        return 0
    wanted = set(event_ids)
    grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(
            account_id=account.pk,
            receipt__stored_event_id__in=wanted,
            state=BoardPostDelivery.State.ACTIVE,
        )
        .values_list("pk", "activity_id")
    )
    if not grants:
        return 0
    now = timezone.now()
    delivery_ids = [delivery_id for delivery_id, _ in grants]
    activity_ids = {activity_id for _, activity_id in grants}
    BoardPostDelivery.objects.using(using).filter(pk__in=delivery_ids).update(
        state=BoardPostDelivery.State.SETTLED,
        resolved_at=now,
    )
    BoardPostActivity.objects.using(using).filter(
        pk__in=activity_ids,
        current_delivery_id__in=delivery_ids,
        state__in=(BoardPostActivity.State.PENDING, BoardPostActivity.State.ACTIVE),
    ).update(
        state=BoardPostActivity.State.SETTLED,
        current_source="",
        current_delivery=None,
        delivery_mode="",
        resolved_at=now,
        resolved_reason="hidden",
        updated_at=now,
    )
    return len(delivery_ids)
