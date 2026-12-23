# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Serialized ingestion and one privacy projection for every inbox reader."""

import hashlib
import json
import logging
import time
from contextlib import suppress
from copy import copy
from dataclasses import asdict, dataclass
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from evennia.accounts.models import AccountDB

from evennia_links.notices import (
    ActorRef,
    Evaluation,
    NoticeContext,
    RenderedNotice,
    RouteResult,
    StoredEvent,
    SubjectRef,
    authorize_context,
    connected_contexts,
    evaluate,
    normalize_rendered,
    notice_db,
    recipient_identity,
    source_available,
    source_registry,
    validate_event,
)

from .context import ownerships
from .models import (
    BoardPostActivity,
    BoardPostDelivery,
    DeliveryReceipt,
    Notice,
    NoticeEvent,
    Recipient,
    SourcePreference,
    ViewerSuppression,
)

logger = logging.getLogger("evennia")
SUPPORTS_ROUTINE_GROUPS = True
_ROUTINE_GROUP_WINDOW = timedelta(minutes=5)


class RetryRouting(Exception):
    """The source must leave pending work unacknowledged."""


class ProjectionPage(list):
    """Bounded projected results plus a safe continuation token, even for hidden rows."""

    next_cursor = None


@dataclass(frozen=True)
class ProjectedNotice:
    """A currently authorized rendered envelope with safe constituent state."""

    notice: object
    events: tuple
    evaluations: tuple
    text: str
    actions: tuple
    label: str

    @property
    def unread(self):
        """Whether at least one eligible constituent remains unread."""
        return any(e.read_at is None for e in self.events)

    @property
    def outstanding(self):
        """Whether any eligible current source decision remains outstanding."""
        return any(e.outstanding for e in self.evaluations)

    @property
    def cleared(self):
        """Whether every eligible constituent was explicitly cleared."""
        return all(e.cleared_at is not None for e in self.events)


def _retry(operation):
    for attempt in range(3):
        try:
            return operation()
        except RetryRouting:
            if attempt == 2:
                raise
            time.sleep(0.025 * (attempt + 1))
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 2:
                raise
            time.sleep(0.025 * (attempt + 1))


def _lock_account(account_id, *, using="default"):
    # No-op UPDATE acquires SQLite's writer before any mutation-state read.
    accounts = AccountDB.objects.using(using)
    accounts.filter(pk=account_id).update(last_login=F("last_login"))
    return accounts.select_for_update().get(pk=account_id)


def _recipient(kind, pk, *, using="default"):
    recipients = Recipient.objects.using(using)
    fields = {f"{kind}_id": pk}
    # Attempt the write by ownership before even looking up an existing row.
    # A preliminary SELECT would make concurrent SQLite readers race to upgrade.
    if not recipients.filter(**fields).update(revision=F("revision")):
        try:
            with transaction.atomic(using=using):
                recipients.create(**fields)
        except IntegrityError:
            pass
        recipients.filter(**fields).update(revision=F("revision"))
    return recipients.select_for_update().get(**fields)


def _lock_recipients(identities, *, using="default"):
    """Acquire recipient rows in account-first public identity order."""
    owners = []
    for kind, pk in sorted(
        identities, key=lambda item: (0 if item[0] == "account" else 1, item[1])
    ):
        fields = {f"{kind}_id": pk}
        rows = Recipient.objects.using(using)
        rows.filter(**fields).update(revision=F("revision"))
        owners.append(rows.select_for_update().get(**fields))
    return owners


def _scope(context):
    query = Q(pk__in=[])
    for kind, pk in ownerships(context):
        query |= Q(**{f"{kind}_id": pk})
    return query


def _stored(row):
    kind, pk = row.notice.recipient.identity
    return StoredEvent(
        row.event_id,
        row.occurred_at,
        SubjectRef(**row.subject) if row.subject else None,
        tuple(ActorRef(**a) for a in row.actors),
        row.payload,
        row.replacement_key,
        row.action_kind,
        kind,
        pk,
    )


def _fingerprint(event):
    data = asdict(event)
    data["occurred_at"] = event.occurred_at.isoformat()
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _stored_event_fingerprint(row):
    from evennia_links.notices import NoticeEvent as SourceEvent

    event = _stored(row)
    return _fingerprint(
        SourceEvent(
            event.event_id,
            event.occurred_at,
            event.subject,
            event.actors,
            event.payload,
            event.replacement_key,
            event.action_kind,
        )
    )


def effective_mode(account, source, outstanding=False):
    """Return effective immediate/summary/off for routine or sought-seat activity."""
    choice = (
        SourcePreference.objects.using(account._state.db)
        .filter(account=account, source=source)
        .values_list("mode", flat=True)
        .first()
    )
    if outstanding:
        return "immediate" if choice is None or choice == "immediate" else "summary"
    return choice or "summary"


def _group_envelope(owner, source, key, now):
    window = owner.routine_groups.filter(source=source, key=key).first()
    is_first = window is None or window.expires_at <= now
    envelope = None if is_first else window.envelope
    if envelope is None or envelope.retired_at is not None:
        envelope = Notice.objects.using(owner._state.db).create(recipient=owner, source=source)
        if is_first:
            owner.routine_groups.update_or_create(
                source=source,
                key=key,
                defaults={
                    "opened_at": now,
                    "expires_at": now + _ROUTINE_GROUP_WINDOW,
                    "envelope": envelope,
                },
            )
        else:
            window.envelope = envelope
            window.save(update_fields=["envelope"])
    return envelope, is_first


def _topic_group_envelope(owner, key, now, eligible_accounts):
    """Open a fixed Topics window and return accounts eligible for its first hint."""
    from .board_activity import storage_ready

    if not storage_ready(owner._state.db):
        envelope, is_first = _group_envelope(owner, "topics", key, now)
        return envelope, eligible_accounts if is_first else set()

    from .models import RoutineGroupEpoch, RoutineGroupViewer

    using = owner._state.db
    window = (
        owner.routine_groups.using(using)
        .select_for_update()
        .filter(source="topics", key=key)
        .first()
    )
    opened = window is None or window.expires_at <= now
    if opened:
        envelope = Notice.objects.using(using).create(recipient=owner, source="topics")
        if window is None:
            from .models import RoutineGroupWindow

            window = RoutineGroupWindow.objects.using(using).create(
                recipient=owner,
                source="topics",
                key=key,
                opened_at=now,
                expires_at=now + _ROUTINE_GROUP_WINDOW,
                envelope=envelope,
            )
        else:
            window.scoped_epochs.all().delete()
            window.opened_at = now
            window.expires_at = now + _ROUTINE_GROUP_WINDOW
            window.envelope = envelope
            window.save(update_fields=("opened_at", "expires_at", "envelope"))
    else:
        envelope = window.envelope
        if envelope is None or envelope.retired_at is not None:
            envelope = Notice.objects.using(using).create(recipient=owner, source="topics")
            window.envelope = envelope
            window.save(update_fields=("envelope",))

    epoch = (
        RoutineGroupEpoch.objects.using(using)
        .filter(window=window, opened_at=window.opened_at)
        .first()
    )
    if epoch is None:
        # An unexpired window made by an older Notices wheel had one global
        # hint. Its unknown account occupancy cannot safely justify replay.
        epoch = RoutineGroupEpoch.objects.using(using).create(
            window=window,
            opened_at=window.opened_at,
            legacy=not opened,
        )
    if epoch.legacy or not eligible_accounts:
        return envelope, set()

    occupied = set(
        RoutineGroupViewer.objects.using(using)
        .filter(epoch=epoch, account_id__in=eligible_accounts)
        .values_list("account_id", flat=True)
    )
    first_accounts = set(eligible_accounts) - occupied
    if first_accounts:
        RoutineGroupViewer.objects.using(using).bulk_create(
            [
                RoutineGroupViewer(epoch=epoch, account_id=account_id)
                for account_id in first_accounts
            ],
            ignore_conflicts=True,
        )
    return envelope, first_accounts


def _consume_open_topic_group(owner, key, now, eligible_accounts):
    """Record quiet occupancy for a duplicate only in an already-open window."""
    from .board_activity import storage_ready

    if not storage_ready(owner._state.db):
        return
    from .models import RoutineGroupEpoch, RoutineGroupViewer

    using = owner._state.db
    window = (
        owner.routine_groups.using(using)
        .select_for_update()
        .filter(source="topics", key=key, expires_at__gt=now)
        .first()
    )
    if window is None or not eligible_accounts:
        return
    epoch = (
        RoutineGroupEpoch.objects.using(using)
        .filter(window=window, opened_at=window.opened_at)
        .first()
    )
    if epoch is None:
        epoch = RoutineGroupEpoch.objects.using(using).create(
            window=window,
            opened_at=window.opened_at,
            legacy=True,
        )
    if epoch.legacy:
        return
    RoutineGroupViewer.objects.using(using).bulk_create(
        [
            RoutineGroupViewer(epoch=epoch, account_id=account_id)
            for account_id in eligible_accounts
        ],
        ignore_conflicts=True,
    )


def _consume_duplicate_topic_occupancy(
    owner, recipient, event, policy_accounts, *, grants=None, context=None
):
    """Keep a retained duplicate quiet while honoring current account visibility."""
    if event.action_kind:
        return
    adapter = source_registry().get("topics")
    group_key = getattr(adapter, "routine_group_key", None)
    if group_key is None:
        return
    kind, owner_pk = owner.identity
    stored = StoredEvent(**event.__dict__, recipient_kind=kind, recipient_id=owner_pk)
    key = group_key(stored)
    if key is None:
        return
    eligible = set()
    for account in policy_accounts:
        if grants is not None and account.pk not in grants:
            continue
        if effective_mode(account, "topics") == "off":
            continue
        current = (
            context
            if context and context.account.pk == account.pk
            else NoticeContext(account, recipient if kind == "character" else None)
        )
        outcome = evaluate(adapter, [stored], current)[event.event_id]
        if outcome.status == "visible":
            eligible.add(account.pk)
        elif outcome.status == "defer" and outcome.reason != "context":
            raise RetryRouting
    _consume_open_topic_group(owner, key, timezone.now(), eligible)


def route(recipient, *, source, event, context=None, transfer_id=None):
    """Persist one routing decision atomically, before acknowledging source work."""
    validate_event(event)
    kind, pk = recipient_identity(recipient)
    using = recipient._state.db
    from evennia_links.characters import playable_accounts

    policy_accounts = (
        [recipient]
        if kind == "account"
        else list(
            AccountDB.objects.using(using)
            .filter(
                pk__in=[
                    account_id
                    for account_id, chars in playable_accounts(AccountDB.objects.using(using))
                    if pk in {c.pk for c in chars}
                ]
            )
            .order_by("pk")
        )
    )
    if not policy_accounts:
        return RouteResult("retry")

    def operation():
        with transaction.atomic(using=using):
            for account in sorted(policy_accounts, key=lambda a: a.pk):
                _lock_account(account.pk, using=using)
            owner = _recipient(kind, pk, using=using)
            if source == "plots" and kind == "character":
                from .topics import blocks_legacy_route

                if blocks_legacy_route(owner, event.event_id):
                    raise RetryRouting
            return _route_locked(
                owner,
                recipient,
                source=source,
                event=event,
                context=context,
                transfer_id=transfer_id,
                policy_accounts=policy_accounts,
            )

    try:
        return _retry(operation)
    except (RetryRouting, OperationalError):
        return RouteResult("retry")


def _route_locked(
    owner,
    recipient,
    *,
    source,
    event,
    context=None,
    transfer_id=None,
    policy_accounts,
    grants=None,
):
    """Ingest under the exact prelocked account set and Recipient."""
    using = owner._state.db
    kind, pk = owner.identity
    fingerprint = _fingerprint(event)
    existing = (
        owner.receipts.filter(source=source)
        .filter(
            Q(event_id=event.event_id)
            | (Q(transfer_id=transfer_id) if transfer_id else Q(pk__in=[]))
        )
        .first()
    )
    if existing:
        if existing.event_id != event.event_id or existing.fingerprint != fingerprint:
            raise ValueError("Notice identity reused with different event data")
        if transfer_id and existing.transfer_id not in (None, transfer_id):
            raise ValueError("Notice transfer identity mismatch")
        if transfer_id and existing.transfer_id is None:
            existing.transfer_id = transfer_id
            existing.save(update_fields=["transfer_id"])
        if source == "topics" and existing.disposition == "retained":
            _consume_duplicate_topic_occupancy(
                owner,
                recipient,
                event,
                policy_accounts,
                grants=grants,
                context=context,
            )
        return RouteResult("duplicate", str(existing.pk))
    if not getattr(settings, "NOTICES_ENABLED", True):
        return RouteResult("unavailable")
    try:
        adapter = source_registry()[source]
    except (KeyError, ImportError, ValueError) as exc:
        raise RetryRouting from exc
    stored = StoredEvent(**event.__dict__, recipient_kind=kind, recipient_id=pk)
    viewer_outcomes = {}
    viewer_suppressed = {}
    for account in policy_accounts:
        current = (
            context
            if context and context.account.pk == account.pk
            else NoticeContext(account, recipient if kind == "character" else None)
        )
        outcome = (
            Evaluation("hidden")
            if grants is not None and account.pk not in grants
            else evaluate(adapter, [stored], current)[event.event_id]
        )
        mode = effective_mode(account, source, bool(event.action_kind))
        if grants is not None and account.pk not in grants:
            viewer_suppressed[account.pk] = "route"
        elif mode == "off" and not event.action_kind:
            viewer_suppressed[account.pk] = "preference"
        elif outcome.status in {"hidden", "invalid"}:
            viewer_suppressed[account.pk] = outcome.status
        elif outcome.status == "defer" and outcome.reason != "context":
            raise RetryRouting
        viewer_outcomes[account.pk] = (outcome, current, mode)
    suppressed = len(viewer_suppressed) == len(policy_accounts)
    row = None
    board_activity_ready = False
    if source == "boards" and event.replacement_key is not None:
        try:
            from .board_activity import storage_ready

            board_activity_ready = storage_ready(using)
        except (ImportError, LookupError):
            pass
    board_constituent = (
        source == "boards" and event.replacement_key is not None and board_activity_ready
    )
    if not suppressed:
        sources = set(
            owner.notices.filter(
                retired_at__isnull=True,
                events__inactive_at__isnull=True,
                events__cleared_at__isnull=True,
                events__read_at__isnull=True,
                events__action_kind__isnull=True,
            ).values_list("source", flat=True)
        )
        limit = getattr(settings, "NOTICES_ROUTINE_LIMIT", 500)
        if not event.action_kind and len(sources | {source}) > limit:
            raise RetryRouting
        prior_events = []
        if event.replacement_key:
            prior = NoticeEvent.objects.using(using).filter(
                notice__recipient=owner,
                notice__source=source,
                replacement_key=event.replacement_key,
                inactive_at__isnull=True,
                notice__retired_at__isnull=True,
            )
            if board_constituent:
                prior = prior.filter(read_at__isnull=True, cleared_at__isnull=True)
            prior_events = list(prior.select_related("notice__recipient"))
        if board_constituent and prior_events:
            live_board_event_ids = set(
                BoardPostDelivery.objects.using(using)
                .filter(
                    account_id=owner.account_id,
                    source="boards",
                    state=BoardPostDelivery.State.ACTIVE,
                    activity__state=BoardPostActivity.State.ACTIVE,
                    activity__current_source="boards",
                    activity__current_delivery__state=BoardPostDelivery.State.ACTIVE,
                )
                .values_list("receipt__stored_event_id", flat=True)
            )
            prior_events = [row for row in prior_events if row.pk in live_board_event_ids]
        old_actions = [e for e in prior_events if e.action_kind]
        for _, old_context, _ in viewer_outcomes.values():
            if old_actions:
                outcomes = evaluate(adapter, [_stored(e) for e in old_actions], old_context)
                if any(o.outstanding or o.status == "defer" for o in outcomes.values()):
                    raise RetryRouting
        if prior_events and not board_constituent:
            now = timezone.now()
            NoticeEvent.objects.using(using).filter(pk__in=[e.pk for e in prior_events]).update(
                inactive_at=now, inactive_reason="replaced"
            )
            for parent_id in {e.notice_id for e in prior_events}:
                if (
                    not NoticeEvent.objects.using(using)
                    .filter(notice_id=parent_id, inactive_at__isnull=True)
                    .exists()
                ):
                    Notice.objects.using(using).filter(pk=parent_id).update(retired_at=now)
        if event.replacement_key and not board_constituent:
            # A slot whose constituents all went inactive (e.g. a decision that
            # maintenance resolved) still holds the active-slot key; free it.
            Notice.objects.using(using).filter(
                recipient=owner,
                source=source,
                replacement_key=event.replacement_key,
                retired_at__isnull=True,
                is_compacted=False,
            ).exclude(events__inactive_at__isnull=True).update(retired_at=timezone.now())
        key = None
        group_key = getattr(adapter, "routine_group_key", None)
        if not event.action_kind and not event.replacement_key and group_key:
            key = group_key(stored)
            if key is not None and (not isinstance(key, str) or not 0 < len(key) <= 128):
                raise RetryRouting
        is_first = True
        grouped_hint_accounts = set()
        if key is not None:
            visible_accounts = {
                aid
                for aid, (outcome, _, _) in viewer_outcomes.items()
                if outcome.status == "visible" and aid not in viewer_suppressed
            }
            if not visible_accounts:
                raise RetryRouting
            if source == "topics":
                envelope, first_accounts = _topic_group_envelope(
                    owner, key, timezone.now(), visible_accounts
                )
                grouped_hint_accounts = {
                    aid for aid in first_accounts if viewer_outcomes[aid][2] == "immediate"
                }
                is_first = bool(first_accounts)
            else:
                envelope, is_first = _group_envelope(owner, source, key, timezone.now())
        elif board_constituent and prior_events:
            # A Boards source slot is an envelope of independent post
            # constituents. Adding a post never replaces an earlier one.
            envelope = prior_events[0].notice
        else:
            if board_constituent and event.replacement_key:
                # Retire a slot after every previous constituent reached a
                # terminal read/clear/hide outcome. A transferred grant stays
                # reversible while its owning activity is still pending.
                reversible_events = list(
                    BoardPostDelivery.objects.using(using)
                    .filter(
                        account_id=owner.account_id,
                        source="boards",
                        receipt__stored_event__notice__source="boards",
                        receipt__stored_event__replacement_key=event.replacement_key,
                        state=BoardPostDelivery.State.TRANSFERRED,
                        hint_attempted_at__isnull=True,
                        acknowledged_at__isnull=True,
                        read_at__isnull=True,
                        cleared_at__isnull=True,
                        resolved_at__isnull=True,
                        activity__state="active",
                        activity__hint_attempted_at__isnull=True,
                        activity__current_delivery__hint_attempted_at__isnull=True,
                        activity__current_delivery__acknowledged_at__isnull=True,
                        activity__current_delivery__read_at__isnull=True,
                        activity__current_delivery__cleared_at__isnull=True,
                        activity__current_delivery__resolved_at__isnull=True,
                    )
                    .values_list("receipt__stored_event_id", flat=True)
                )
                reversible_event = (
                    NoticeEvent.objects.using(using)
                    .filter(pk__in=reversible_events)
                    .select_related("notice")
                    .order_by("pk")
                    .first()
                )
                reversible_notice_ids = set(
                    NoticeEvent.objects.using(using)
                    .filter(pk__in=reversible_events)
                    .values_list("notice_id", flat=True)
                )
                if reversible_event is not None:
                    envelope = reversible_event.notice
                else:
                    for stale_slot in (
                        Notice.objects.using(using)
                        .filter(
                            recipient=owner,
                            source=source,
                            replacement_key=event.replacement_key,
                            retired_at__isnull=True,
                            is_compacted=False,
                        )
                        .exclude(pk__in=reversible_notice_ids)
                        .order_by("pk")
                    ):
                        stale_slot.retired_at = timezone.now()
                        stale_slot.save(using=using, update_fields=("retired_at",))
                    for collision_attempt in range(3):
                        try:
                            with transaction.atomic(using=using):
                                envelope = Notice.objects.using(using).create(
                                    recipient=owner,
                                    source=source,
                                    replacement_key=event.replacement_key,
                                )
                            break
                        except IntegrityError:
                            if collision_attempt == 2:
                                raise
            else:
                for collision_attempt in range(3):
                    try:
                        with transaction.atomic(using=using):
                            envelope = Notice.objects.using(using).create(
                                recipient=owner,
                                source=source,
                                replacement_key=event.replacement_key,
                            )
                        break
                    except IntegrityError:
                        if collision_attempt == 2:
                            raise
        row = NoticeEvent.objects.using(using).create(
            notice=envelope,
            event_id=event.event_id,
            occurred_at=event.occurred_at,
            replacement_key=event.replacement_key,
            subject=asdict(event.subject) if event.subject else None,
            actors=[asdict(a) for a in event.actors],
            payload=event.payload,
            action_kind=event.action_kind,
            routine_grouped=key is not None,
        )
        immediate_accounts = {
            aid
            for aid, (outcome, _, mode) in viewer_outcomes.items()
            if outcome.status == "visible" and mode == "immediate" and aid not in viewer_suppressed
        }
        should_hint = (
            bool(grouped_hint_accounts & immediate_accounts)
            if source == "topics"
            else (is_first and bool(immediate_accounts))
        )
        if transfer_id is None and should_hint:
            row.hint_attempted_at = timezone.now()
            row.save(update_fields=["hint_attempted_at"])
            if key is None:
                transaction.on_commit(
                    lambda: _immediate(recipient, source, event.event_id), using=using
                )
            elif source == "topics":
                transaction.on_commit(
                    lambda: _grouped_immediate(
                        recipient,
                        source,
                        row.pk,
                        account_ids=grouped_hint_accounts & immediate_accounts,
                    ),
                    using=using,
                    robust=True,
                )
            else:
                transaction.on_commit(
                    lambda: _grouped_immediate(recipient, source, row.pk), using=using, robust=True
                )
        _compact_locked(owner)
        Recipient.objects.using(using).filter(pk=owner.pk).update(revision=F("revision") + 1)
    receipt = DeliveryReceipt.objects.using(using).create(
        recipient=owner,
        source=source,
        event_id=event.event_id,
        transfer_id=transfer_id,
        fingerprint=fingerprint,
        disposition="suppressed" if suppressed else "retained",
        stored_event=row,
    )
    if row is not None:
        ViewerSuppression.objects.using(using).bulk_create(
            [
                ViewerSuppression(receipt=receipt, account_id=aid, reason=reason)
                for aid, reason in viewer_suppressed.items()
            ]
        )
    return RouteResult(receipt.disposition, str(receipt.pk))


def _evaluate_rows(rows, context):
    """Evaluate bounded batches with independent owner/source event namespaces."""
    registry = source_registry()
    groups = {}
    for row in rows:
        groups.setdefault((row.notice.recipient_id, row.notice.source), []).append(row)
    from .topics import managed_rows

    outcomes = {}
    protected = managed_rows(rows)
    policy_cache = {}
    for (_, source), batch in groups.items():
        adapter = registry.get(source)
        for offset in range(0, len(batch), 100):
            chunk = batch[offset : offset + 100]
            visible = []
            account_id = getattr(context.account, "pk", None)
            for row in chunk:
                managed = protected.get(row.pk)
                if managed is None:
                    visible.append(row)
                elif account_id is not None and managed.grants.get(str(account_id)) != source:
                    outcomes[row.pk] = Evaluation("hidden")
                elif adapter is None or (
                    source == "plots" and not getattr(adapter, "supports_managed_topics", False)
                ):
                    outcomes[row.pk] = Evaluation("defer", reason="unavailable")
                else:
                    visible.append(row)
            result = (
                evaluate(adapter, [_stored(r) for r in visible], context, policy_cache=policy_cache)
                if adapter
                else {}
            )
            for row in chunk:
                outcomes.setdefault(
                    row.pk, result.get(row.event_id, Evaluation("defer", reason="unavailable"))
                )
    return outcomes, registry


def project(
    context,
    status="active",
    source=None,
    cursor=None,
    render=True,
    public_ref=None,
    event_ids=None,
    page_size=25,
    reconcile=True,
):
    """Project a bounded page or one explicitly addressed authorized envelope."""
    if not getattr(settings, "NOTICES_ENABLED", True):
        return []
    using = notice_db(context)
    if reconcile and context.account and context.account.pk:
        from django.apps import apps

        if apps.is_installed("evennia_boards"):
            try:
                from .board_activity import reconcile_legacy_account, storage_ready
            except (ImportError, LookupError):
                pass
            else:
                if storage_ready(using):
                    with transaction.atomic(using=using):
                        account = _lock_account(context.account.pk, using=using)
                        reconcile_legacy_account(account, using=using, projection=True)
    scoped_history_ids = _scoped_board_event_ids(
        context,
        using=using,
        historical=True,
    )
    owners = Recipient.objects.using(using).filter(_scope(context))
    envelopes = (
        Notice.objects.using(using).filter(recipient__in=owners).order_by("created_at", "pk")
    )
    if source:
        envelopes = envelopes.filter(source=source)
    if public_ref is not None:
        envelopes = envelopes.filter(public_ref=public_ref)
    if status not in {"history", "all"}:
        envelopes = envelopes.filter(
            retired_at__isnull=True,
            events__inactive_at__isnull=True,
            events__cleared_at__isnull=True,
        )
    if status == "history":
        envelopes = envelopes.filter(
            Q(retired_at__isnull=False)
            | Q(events__read_at__isnull=False)
            | Q(events__cleared_at__isnull=False)
            | Q(events__inactive_at__isnull=False)
            | Q(events__pk__in=scoped_history_ids)
        )
    elif status == "pending":
        envelopes = envelopes.filter(events__action_kind__isnull=False)
    legacy_rows = NoticeEvent.objects.using(using).filter(
        notice_id=OuterRef("pk"), routine_grouped=False
    )
    if status == "history":
        legacy_rows = legacy_rows.filter(
            Q(notice__retired_at__isnull=False)
            | Q(read_at__isnull=False)
            | Q(cleared_at__isnull=False)
            | Q(inactive_at__isnull=False)
            | Q(pk__in=scoped_history_ids)
        )
    elif status not in {"all"}:
        legacy_rows = legacy_rows.filter(inactive_at__isnull=True, cleared_at__isnull=True)
        if status == "pending":
            legacy_rows = legacy_rows.filter(action_kind__isnull=False)
    envelopes = envelopes.annotate(legacy_cursor=Exists(legacy_rows)).distinct()

    def after(query, row):
        return query.filter(
            Q(created_at__gt=row.created_at) | Q(created_at=row.created_at, pk__gt=row.pk)
        )

    if cursor:
        previous = envelopes.filter(public_ref=cursor).first()
        if previous is None or (
            not previous.legacy_cursor
            and not _project_rows([previous], context, status, False, event_ids)
        ):
            return ProjectionPage()
        envelopes = after(envelopes, previous)
    if not page_size:
        return _project_rows(list(envelopes), context, status, render, event_ids)

    result = ProjectionPage()
    counted = []
    grouped_contributed = False
    while True:
        candidates = list(envelopes[:page_size])
        if not candidates:
            return result
        projected = {
            item.notice.pk: item
            for item in _project_rows(candidates, context, status, render, event_ids)
        }
        for candidate in candidates:
            item = projected.get(candidate.pk)
            if not candidate.legacy_cursor and item is None:
                continue
            if len(counted) == page_size:
                result.next_cursor = counted[-1].public_ref
                return result
            counted.append(candidate)
            if item is not None:
                result.append(item)
                grouped_contributed |= any(row.routine_grouped for row in item.events)
        if len(counted) == page_size and not grouped_contributed:
            result.next_cursor = counted[-1].public_ref
            return result
        envelopes = after(envelopes, candidates[-1])


def _project_rows(candidates, context, status, render, event_ids):
    using = notice_db(context)
    ids = [row.pk for row in candidates]
    rows_query = NoticeEvent.objects.using(using).filter(notice_id__in=ids)
    if event_ids is not None:
        rows_query = rows_query.filter(pk__in=event_ids)
    suppressed = (
        ViewerSuppression.objects.using(using)
        .filter(account=context.account, receipt__stored_event__isnull=False)
        .values_list("receipt__stored_event_id", flat=True)
    )
    rows = list(
        rows_query.exclude(pk__in=suppressed)
        .select_related("notice__recipient")
        .order_by("occurred_at", "pk")
    )
    scoped_states = _scoped_board_event_states(
        context,
        {row.pk for row in rows},
        using=using,
    )
    outcomes, registry = _evaluate_rows(rows, context)
    grouped = {}
    for row in rows:
        outcome = outcomes[row.pk]
        if outcome.status != "visible":
            continue
        scoped_state = scoped_states.get(row.pk)
        if scoped_state is not None:
            if scoped_state.state == BoardPostDelivery.State.TRANSFERRED:
                continue
            if status == "history":
                if scoped_state.state == "active" and not (
                    row.inactive_at is not None
                    or row.cleared_at is not None
                    or row.read_at is not None
                ):
                    continue
            elif status != "all" and scoped_state.state != "active":
                continue
            row = copy(row)
            row.read_at = row.read_at or scoped_state.read_at
            if scoped_state.cleared_at is not None:
                row.cleared_at = row.cleared_at or scoped_state.cleared_at
            elif scoped_state.acknowledged_at is not None:
                row.read_at = row.read_at or scoped_state.acknowledged_at
            if scoped_state.resolved_at is not None:
                row.inactive_at = row.inactive_at or scoped_state.resolved_at
        historical = (
            row.inactive_at is not None
            or row.cleared_at is not None
            or row.notice.retired_at is not None
        )
        if status == "history" and not (historical or row.read_at):
            continue
        if status not in {"history", "all"} and (
            historical or (row.action_kind and not outcome.outstanding)
        ):
            continue
        if status in {"unread", "routine"} and row.read_at is not None and not outcome.outstanding:
            continue
        if status == "pending" and not outcome.outstanding:
            continue
        if status == "routine" and outcome.outstanding:
            continue
        grouped.setdefault(row.notice_id, []).append(row)
    result = ProjectionPage()
    for candidate in candidates:
        batch = grouped.get(candidate.pk)
        if not batch:
            continue
        envelope = batch[0].notice
        adapter = registry[envelope.source]
        try:
            rendered = (
                normalize_rendered(adapter.render([_stored(r) for r in batch], context))
                if render
                else None
            )
            actions = []
            for action in rendered.actions if rendered else ():
                url = None
                if action.route_name:
                    with suppress(NoReverseMatch):
                        url = reverse(action.route_name, args=action.route_args)
                actions.append((action.label, action.command, url))
        except Exception:
            logger.warning("Notice source presentation unavailable; retaining activity")
            continue
        result.append(
            ProjectedNotice(
                envelope,
                tuple(batch),
                tuple(outcomes[r.pk] for r in batch),
                rendered.text if rendered else "",
                tuple(actions),
                adapter.label,
            )
        )
    return result


def _scoped_board_event_ids(context, *, using, historical=False):
    """Return Board-topic event ids with a positive per-account grant."""
    if not getattr(context, "account", None):
        return []
    from .board_activity import storage_ready

    if not storage_ready(using):
        return []
    from .models import BoardPostDelivery

    rows = BoardPostDelivery.objects.using(using).filter(account_id=context.account.pk)
    if historical:
        rows = rows.exclude(state=BoardPostDelivery.State.ACTIVE)
    return rows.filter(receipt__stored_event_id__isnull=False).values_list(
        "receipt__stored_event_id", flat=True
    )


def _scoped_board_event_states(context, event_ids, *, using):
    if not event_ids or not getattr(context, "account", None):
        return {}
    from .board_activity import storage_ready

    if not storage_ready(using):
        return {}
    from .models import BoardPostDelivery

    return {
        row.receipt.stored_event_id: row
        for row in BoardPostDelivery.objects.using(using)
        .filter(
            account_id=context.account.pk,
            receipt__stored_event_id__in=event_ids,
        )
        .select_related("receipt")
    }


def mutate(context, public_ref, operation):
    """Recheck read/clear under the same writer lock as replacement and compaction."""
    if operation not in {"read", "clear"}:
        raise ValueError("Unknown notice operation")

    using = notice_db(context)

    def change():
        with transaction.atomic(using=using):
            account = _lock_account(context.account.pk, using=using)
            from .board_activity import (
                lock_account_recipients,
                reconcile_legacy_account,
                storage_ready,
            )

            scope_identities = set(ownerships(context))
            locked_identities = None
            if storage_ready(using):
                locked_identities = lock_account_recipients(
                    account, using=using, extra_identities=scope_identities
                )
                reconcile_legacy_account(account, using=using, locked_identities=locked_identities)
            else:
                account_ids = [pk for kind, pk in scope_identities if kind == "account"]
                character_ids = [pk for kind, pk in scope_identities if kind == "character"]
                existing = Recipient.objects.using(using).filter(
                    Q(account_id__in=account_ids) | Q(character_id__in=character_ids)
                )
                _lock_recipients({row.identity for row in existing}, using=using)
            item = next(
                iter(
                    project(
                        context,
                        status="all",
                        public_ref=public_ref,
                        reconcile=False,
                    )
                ),
                None,
            )
            if item is None:
                raise ValueError("Notice not available")
            if operation == "clear" and item.outstanding:
                raise ValueError("This decision must be resolved at its source")
            now = timezone.now()
            ids = [e.pk for e in item.events]
            scoped = _scoped_board_event_states(context, set(ids), using=using)
            board_topic_ids = {
                event_id for event_id, grant in scoped.items() if grant.source == "topics"
            }
            from .topics import sibling_rows

            siblings = sibling_rows(
                [event for event in item.events if event.pk not in board_topic_ids]
            )
            from .board_activity import storage_ready

            board_topic_siblings = (
                set(
                    BoardPostDelivery.objects.using(using)
                    .filter(source="topics", receipt__stored_event_id__in=siblings)
                    .values_list("receipt__stored_event_id", flat=True)
                )
                if storage_ready(using)
                else set()
            )
            ids.extend(siblings - board_topic_siblings)
            from .board_activity import acknowledge_events

            scoped_ids = acknowledge_events(
                context.account,
                ids,
                operation,
                using=using,
                locked_identities=locked_identities,
            )
            ordinary_ids = set(ids) - scoped_ids
            if operation == "read":
                NoticeEvent.objects.using(using).filter(
                    pk__in=ordinary_ids, read_at__isnull=True
                ).update(read_at=now)
            else:
                NoticeEvent.objects.using(using).filter(
                    pk__in=ordinary_ids, read_at__isnull=True
                ).update(read_at=now)
                NoticeEvent.objects.using(using).filter(
                    pk__in=ordinary_ids, cleared_at__isnull=True
                ).update(cleared_at=now)
            Recipient.objects.using(using).filter(pk=item.notice.recipient_id).update(
                revision=F("revision") + 1
            )
            return item

    return _retry(change)


class UnknownPreference(ValueError):
    """A preference refusal that reads exactly like an unknown source or mode."""


def set_preference(context, source, mode):
    """Store one account-wide source choice without replaying or reading activity."""
    adapter = source_registry().get(source)
    if adapter is None or mode not in {"immediate", "summary", "off"}:
        raise UnknownPreference("Unknown source or preference")
    ownerships(context)
    # Checked after authorization so hooks only see an authorized context.
    if not source_available(adapter, context):
        raise UnknownPreference("Unknown source or preference")

    using = notice_db(context)

    def change():
        with transaction.atomic(using=using):
            _lock_account(context.account.pk, using=using)
            return SourcePreference.objects.using(using).update_or_create(
                account=context.account, source=source, defaults={"mode": mode}
            )[0]

    return _retry(change)


def _compact_locked(owner, now=None):
    limit = getattr(settings, "NOTICES_ROUTINE_LIMIT", 500)
    candidates = list(
        owner.notices.filter(
            retired_at__isnull=True,
            events__inactive_at__isnull=True,
            events__cleared_at__isnull=True,
            events__read_at__isnull=True,
            events__action_kind__isnull=True,
        )
        .distinct()
        .order_by("created_at", "pk")
    )
    if len(candidates) <= limit:
        return 0
    groups = {}
    protected = set(
        owner.routine_groups.filter(expires_at__gt=now or timezone.now())
        .exclude(envelope=None)
        .values_list("envelope_id", flat=True)
    )
    for row in candidates:
        if row.pk in protected:
            continue
        # An envelope containing a potential obligation is never compacted.
        if row.events.filter(action_kind__isnull=False, inactive_at__isnull=True).exists():
            continue
        groups.setdefault(row.source, []).append(row)
    total = len(candidates)
    if len(groups) > limit:
        raise RetryRouting
    changed = 0
    for batch in groups.values():
        if total <= limit:
            break
        if len(batch) < 2:
            continue
        target = next((n for n in batch if n.is_compacted), batch[0])
        target.is_compacted = True
        target.replacement_key = None
        target.save(update_fields=["is_compacted", "replacement_key"])
        others = [n.pk for n in batch if n.pk != target.pk]
        NoticeEvent.objects.using(owner._state.db).filter(notice_id__in=others).update(
            notice=target
        )
        Notice.objects.using(owner._state.db).filter(pk__in=others).delete()
        total -= len(others)
        changed += len(others)
    if total > limit:
        raise RetryRouting
    return changed


def _immediate(recipient, source, event_id):
    """Dispatch only the immutable new event, wherever compaction moved it."""
    using = recipient._state.db
    try:
        kind, pk = recipient_identity(recipient)
        row_id = (
            DeliveryReceipt.objects.using(using)
            .filter(
                recipient__in=Recipient.objects.using(using).filter(**{f"{kind}_id": pk}),
                source=source,
                event_id=event_id,
            )
            .values_list("stored_event_id", flat=True)
            .first()
        )
        if not row_id:
            return
        for context in connected_contexts(recipient):
            items = project(context, event_ids=[row_id], source=source, page_size=None)
            for item in items:
                if effective_mode(context.account, source, item.outstanding) == "immediate":
                    context.session.msg(f"{item.text}\nUse +notices to read or manage this alert.")
    except Exception:
        logger.warning("Notice immediate hint failed; durable inbox retained")


def _grouped_immediate(recipient, source, row_id, *, account_ids=None):
    """Attempt each authorized exact-character session once, after reprojection."""
    seen = set()
    for context in connected_contexts(recipient):
        if account_ids is not None and context.account.pk not in account_ids:
            continue
        session = context.session
        if id(session) in seen:
            continue
        seen.add(id(session))
        try:
            items = project(context, event_ids=[row_id], source=source, page_size=None)
            for item in items:
                if source in {"topics", "plots"}:
                    from evennia.server.sessionhandler import SESSIONS

                    if not any(current is session for current in SESSIONS.get_sessions()):
                        continue
                    context.account.attributes.reset_cache()
                    refreshed = project(context, event_ids=[row_id], source=source, page_size=None)
                    if not refreshed:
                        continue
                    item = refreshed[0]
                if (
                    effective_mode(context.account, source) == "immediate"
                    and authorize_context(context)
                    and getattr(settings, "NOTICES_ENABLED", True)
                    and session.logged_in
                    and session.get_account() == context.account
                    and session.get_puppet() == context.character
                ):
                    session.msg(f"{item.text}\nUse +notices to read or manage this alert.")
        except Exception:
            logger.warning("Grouped notice hint failed on one connection; durable inbox retained")


def summarize(context):
    """Count current safe activity without invoking source renderers or names."""
    items = project(context, status="unread", render=False, page_size=None)
    portions = {}
    for item in items:
        key = item.notice.recipient.identity
        rows = portions.setdefault(key, [])
        rows.extend(
            (item.notice.source, e.event_id, bool(e.read_at), o.outstanding, item.notice.public_ref)
            for e, o in zip(item.events, item.evaluations, strict=True)
        )
    session = context.session
    seen = getattr(session, "_notice_summaries", {}) if session else {}
    changed = {k for k, rows in portions.items() if tuple(sorted(rows)) != seen.get(k)}
    if session:
        session._notice_summaries = {k: tuple(sorted(v)) for k, v in portions.items()}
    unread_by_source = {}
    labels = {}
    pending = 0
    for item in items:
        if item.notice.recipient.identity not in changed:
            continue
        if item.unread:
            source = item.notice.source
            unread_by_source[source] = unread_by_source.get(source, 0) + 1
            if source not in labels:
                label = normalize_rendered(RenderedNotice(item.label)).text
                label = " ".join(label.replace("|", " ").split())
                labels[source] = label or source
        pending += sum(bool(evaluation.outstanding) for evaluation in item.evaluations)
    unread = sum(unread_by_source.values())
    if (unread or pending) and session:
        lines = []
        if unread:
            sources = ", ".join(
                f"{labels[source]} {unread_by_source[source]} unread"
                for source in sorted(unread_by_source)
            )
            lines.append(f"Notices: {sources}.")
        if pending:
            lines.append(f"Outstanding decisions: {pending}.")
        lines.append("Use +notices for details.")
        session.msg("\n".join(lines))
    return unread, pending


def maintain(now=None):
    """Recheck source state, compact and prune aged acknowledged history."""
    if not getattr(settings, "NOTICES_ENABLED", True):
        return {"removed": 0, "compacted": 0}
    from .board_activity import storage_ready
    from .topics import drain, prune_evidence

    try:
        drain()
    except Exception:
        logger.exception("Topics outbox maintenance drain failed; continuing Inbox cleanup")
    now = now or timezone.now()
    cutoff = now - timedelta(days=getattr(settings, "NOTICES_RETENTION_DAYS", 30))
    removed = compacted = 0
    board_activity_ready = storage_ready()
    from .board_activity import (
        account_ids_for_recipient,
        account_recipient_identities,
        reconcile_legacy_account,
        verify_account_recipient_locks,
    )
    from .models import TopicItemReceipt

    recipient_identities = list(Recipient.objects.values_list("account_id", "character_id"))
    recipient_identities.sort(
        key=lambda identity: (
            0 if identity[0] else 1,
            identity[0] if identity[0] else identity[1],
        )
    )

    def maintain_owner(identity):
        account_id, character_id = identity
        from evennia.objects.models import ObjectDB

        owner_identity = ("account", account_id) if account_id else ("character", character_id)
        owner_fields = {f"{owner_identity[0]}_id": owner_identity[1]}
        owner = Recipient.objects.filter(**owner_fields).first()
        if owner is None:
            return 0, 0
        # Outside the transaction, discover the account lock set. SQLite's
        # first statement inside atomic must be a write to avoid a read snapshot
        # that cannot be upgraded while another writer holds the database.
        account_ids = account_ids_for_recipient(owner)
        owner_removed = 0
        with transaction.atomic():
            if not account_ids:
                _lock_recipients({owner_identity})
            locked_accounts = {
                lock_account_id: _lock_account(lock_account_id)
                for lock_account_id in sorted(account_ids)
            }
            if (
                account_ids_for_recipient(
                    Recipient.objects.get(**{f"{owner_identity[0]}_id": owner_identity[1]})
                )
                - account_ids
            ):
                raise RetryRouting
            lock_identities = account_recipient_identities(
                account_ids,
                extra_identities={owner_identity},
            )
            account_owner_ids = [pk for kind, pk in lock_identities if kind == "account"]
            character_owner_ids = [pk for kind, pk in lock_identities if kind == "character"]
            present = Recipient.objects.filter(
                Q(account_id__in=account_owner_ids) | Q(character_id__in=character_owner_ids)
            ).values_list("account_id", "character_id")
            present_identities = {
                ("account", aid) if aid else ("character", cid) for aid, cid in present
            }
            if account_ids:
                _lock_recipients(present_identities)
            if (
                not account_recipient_identities(
                    account_ids,
                    extra_identities={owner_identity},
                )
                <= lock_identities
            ):
                raise RetryRouting
            owner = Recipient.objects.get(**owner_fields)
            if account_ids_for_recipient(owner) - account_ids:
                raise RetryRouting
            if board_activity_ready and (
                owner.receipts.filter(
                    source="boards",
                    disposition="retained",
                    stored_event__isnull=False,
                ).exists()
                or BoardPostDelivery.objects.filter(
                    recipient=owner,
                    receipt__stored_event__isnull=False,
                ).exists()
                or TopicItemReceipt.objects.filter(
                    recipient=owner,
                    subject__startswith="evennia_boards.post:",
                    delivery__stored_event__isnull=False,
                ).exists()
            ):
                # Restore exact shared-read clocks before interpreting an
                # active, already-read Board event as invalid. The account
                # and complete persisted owner set are already locked.
                for account in locked_accounts.values():
                    verify_account_recipient_locks(
                        account, present_identities, extra_identities={owner_identity}
                    )
                    reconcile_legacy_account(
                        account,
                        locked_identities=present_identities,
                    )
            context = NoticeContext(
                AccountDB.objects.get(pk=account_id) if account_id else None,
                ObjectDB.objects.get(pk=character_id) if character_id else None,
            )
            rows = list(
                NoticeEvent.objects.filter(notice__recipient=owner).select_related(
                    "notice__recipient"
                )
            )
            outcomes, _ = _evaluate_rows(rows, context)
            protected_transfers = set()
            if board_activity_ready:
                from .board_activity import settle_terminal_topic_transfers

                settle_terminal_topic_transfers(rows)
                protected_transfers = set(
                    BoardPostDelivery.objects.filter(
                        receipt__stored_event_id__in=[row.pk for row in rows],
                        state=BoardPostDelivery.State.TRANSFERRED,
                        activity__state=BoardPostActivity.State.ACTIVE,
                        activity__hint_attempted_at__isnull=True,
                        activity__current_delivery__state=BoardPostDelivery.State.ACTIVE,
                        activity__current_delivery__hint_attempted_at__isnull=True,
                        activity__current_delivery__acknowledged_at__isnull=True,
                        activity__current_delivery__read_at__isnull=True,
                        activity__current_delivery__cleared_at__isnull=True,
                        activity__current_delivery__resolved_at__isnull=True,
                    ).values_list("receipt__stored_event_id", flat=True)
                )

            def remove_event(row, protected_transfers=protected_transfers):
                if row.pk in protected_transfers:
                    return False
                delivery_ids = (
                    list(
                        BoardPostDelivery.objects.filter(
                            receipt__stored_event_id=row.pk,
                            state=BoardPostDelivery.State.ACTIVE,
                        ).values_list("pk", "activity_id")
                    )
                    if board_activity_ready
                    else []
                )
                if delivery_ids:
                    BoardPostDelivery.objects.filter(
                        pk__in=[delivery_id for delivery_id, _ in delivery_ids]
                    ).update(state=BoardPostDelivery.State.SETTLED)
                    BoardPostActivity.objects.filter(
                        pk__in=[activity_id for _, activity_id in delivery_ids],
                        state__in=(
                            BoardPostActivity.State.ACTIVE,
                            BoardPostActivity.State.PENDING,
                        ),
                    ).update(
                        state=BoardPostActivity.State.SETTLED,
                        resolved_at=now,
                        resolved_reason="pruned",
                        updated_at=now,
                    )
                row.delete()
                return True

            for row in rows:
                outcome = outcomes[row.pk]
                if outcome.status == "invalid" or (account_id and outcome.status == "hidden"):
                    owner_removed += int(remove_event(row))
                elif (
                    row.action_kind
                    and outcome.status == "visible"
                    and not outcome.outstanding
                    and row.inactive_at is None
                ):
                    row.inactive_at, row.inactive_reason = now, "resolved"
                    row.save(update_fields=["inactive_at", "inactive_reason"])
                elif not row.action_kind or (not outcome.outstanding and outcome.status != "defer"):
                    clocks = [
                        clock for clock in (row.read_at, row.cleared_at, row.inactive_at) if clock
                    ]
                    clock = min(clocks) if clocks else None
                    if clock and clock <= cutoff:
                        owner_removed += int(remove_event(row))
            Notice.objects.filter(recipient=owner, events__isnull=True).delete()
            owner.routine_groups.filter(expires_at__lte=now).delete()
            owner_compacted = _compact_locked(owner, now)
        return owner_removed, owner_compacted

    for identity in recipient_identities:
        owner_removed, owner_compacted = _retry(lambda identity=identity: maintain_owner(identity))
        removed += owner_removed
        compacted += owner_compacted
    prune_evidence(cutoff)
    return {"removed": removed, "compacted": compacted}


def snapshot_ignore(sender, viewer, kind=None, **kwargs):
    """Remove activity already suppressed by old policy before unignore can revive it."""
    if kind not in (None, "notices"):
        return
    from evennia_links.characters import web_roster

    from .board_activity import (
        lock_account_recipients,
        reconcile_legacy_account,
        storage_ready,
    )
    from .topics import managed_rows, snapshot_paths

    using = viewer._state.db
    with transaction.atomic(using=using):
        viewer = _lock_account(viewer.pk, using=using)
        roster = {character.pk: character for character in web_roster(viewer)}
        if storage_ready(using):
            present = lock_account_recipients(viewer, using=using)
            reconcile_legacy_account(viewer, using=using, locked_identities=present)
        else:
            present = {
                row.identity
                for row in Recipient.objects.using(using).filter(
                    Q(account_id=viewer.pk) | Q(character_id__in=roster)
                )
            }
            _lock_recipients(present, using=using)
        owners = [
            Recipient.objects.using(using).get(**{f"{kind}_id": pk})
            for kind, pk in sorted(
                present, key=lambda item: (0 if item[0] == "account" else 1, item[1])
            )
        ]
        for owner in owners:
            if owner.character_id:
                snapshot_paths(owner, viewer)
            if kind is not None:
                continue
            context = NoticeContext(viewer, roster.get(owner.character_id))
            rows = list(
                NoticeEvent.objects.using(using)
                .filter(notice__recipient=owner)
                .exclude(notice__source="topics")
                .select_related("notice__recipient")
            )
            managed = managed_rows(rows)
            rows = [row for row in rows if row.pk not in managed]
            outcomes, _ = _evaluate_rows(rows, context)
            if any(
                r.actors and outcomes[r.pk].status == "defer" and outcomes[r.pk].reason != "context"
                for r in rows
            ):
                raise RetryRouting("Cannot safely snapshot current notice ignore policy")

            hidden_ids = [r.pk for r in rows if outcomes[r.pk].status == "hidden"]
            invalid_ids = [r.pk for r in rows if outcomes[r.pk].status == "invalid"]
            if storage_ready(using):
                from .board_activity import settle_removed_events

                settle_removed_events(viewer, hidden_ids + invalid_ids, using=using)
            if owner.character_id:
                receipts = DeliveryReceipt.objects.using(using).filter(
                    stored_event_id__in=hidden_ids
                )
                for receipt in receipts:
                    ViewerSuppression.objects.using(using).get_or_create(
                        receipt=receipt, account=viewer, defaults={"reason": "hidden"}
                    )
                NoticeEvent.objects.using(using).filter(pk__in=invalid_ids).delete()
            else:
                NoticeEvent.objects.using(using).filter(pk__in=hidden_ids + invalid_ids).delete()
            Notice.objects.using(using).filter(recipient=owner, events__isnull=True).delete()
