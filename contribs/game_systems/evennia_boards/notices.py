# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Discovery and transport for account-owned subscribed Boards activity."""

import logging
import time

from django.apps import apps
from django.conf import settings
from django.db import OperationalError, connection, router, transaction
from django.db.models import Exists, F, Max, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from evennia.accounts.models import AccountDB
from evennia.objects.models import ObjectDB

from evennia_boards.integrations.notices import POST_FIELDS, SOURCE, event_for, own_character_ids
from evennia_boards.models import (
    Post,
    PostReadReceipt,
    StandaloneNoticeClaim,
    Subscription,
    SubscriptionPostHandling,
    subscription_post_handling_ready,
)
from evennia_links.guests import is_guest
from evennia_links.ignoring import notice_ignore_status
from evennia_links.notices import NoticeContext, RouteResult, notify, source_registry, transfer

logger = logging.getLogger("evennia")
BATCH = 100
_INITIAL = object()
Status = StandaloneNoticeClaim.Status


class RetryDiscovery(Exception):
    """Leave the entire source scope eligible for a later attempt."""


def _inbox_enabled():
    if not apps.is_installed("evennia_notices") or not getattr(settings, "NOTICES_ENABLED", True):
        return False
    configured = getattr(settings, "LINKS_NOTICE_SOURCES", {})
    if isinstance(configured, dict) and SOURCE not in configured:
        return False
    if SOURCE not in source_registry():
        raise RetryDiscovery("Configured Boards notice source is unavailable")
    return True


def _account_lock(account_id, using=None):
    accounts = AccountDB.objects.using(using)
    accounts.filter(pk=account_id).update(last_login=F("last_login"))
    account = accounts.select_for_update().get(pk=account_id)
    account.attributes.reset_cache()
    return account


def _subscriptions(account_id, using=None):
    """The account's subscriptions, leaving out archived boards."""
    return _all_subscriptions(account_id, using).filter(board__is_archived=False)


def _all_subscriptions(account_id, using=None):
    return (
        Subscription.objects.using(using)
        .filter(account_id=account_id)
        .order_by("board__order", "board__name", "pk")
    )


def _scope(subscription, *, position=_INITIAL, ceiling=None, inbox=False):
    upper = (
        Post.all_objects.using(subscription._state.db)
        .filter(board_id=subscription.board_id)
        .aggregate(last=Max("pk"))["last"]
    )
    if ceiling is not None:
        upper = min(upper or 0, ceiling)
    position = subscription.discovery_post_id if position is _INITIAL else position
    legacy = position is None and (not inbox or subscription.inbox_start_post_id is None)
    cutoff = subscription.last_notified_at if legacy else None
    return [position or 0, max(upper or 0, position or 0), cutoff.isoformat() if cutoff else None]


def _scope_filter(scope, *, floor=0):
    lower, upper, cutoff = scope
    condition = Q(pk__gt=max(lower, floor), pk__lte=upper)
    if cutoff is not None:
        condition &= Q(created_at__gt=parse_datetime(cutoff))
    return condition


def _checkpoint(subscription, upper, *, acknowledged):
    fields = {"discovery_post_id": max(subscription.discovery_post_id or 0, upper)}
    if acknowledged:
        fields["last_notified_at"] = timezone.now()
    Subscription.objects.using(subscription._state.db).filter(pk=subscription.pk).update(**fields)
    subscription.discovery_post_id = fields["discovery_post_id"]
    if acknowledged:
        subscription.last_notified_at = fields["last_notified_at"]
    _cleanup_handled_markers(subscription)


class _StrictPolicy:
    def __init__(self, account):
        self.account = account
        self.cache = {}
        self.statuses = {}
        self.own = own_character_ids(account)

    def load(self, rows):
        ids = {row[2] for row in rows if row[2] is not None and row[2] not in self.statuses}
        using = self.account._state.db
        for author_id in sorted(ids):
            try:
                with transaction.atomic(using=using):
                    actor = ObjectDB.objects.using(using).filter(pk=author_id).first()
                    self.statuses[author_id] = (
                        notice_ignore_status(self.account, actor, policy_cache=self.cache)
                        if actor
                        else "suppress"
                    )
            except Exception:
                # An unavailable author policy is a per-post retry gap. Keep
                # scanning independent witnesses in the same source range.
                self.statuses[author_id] = "defer"

    def status(self, row):
        if row[2] in self.own:
            return "suppress"
        return "allow" if row[2] is None else self.statuses[row[2]]


def _pages(posts):
    query = posts.order_by("-pk").values_list(*POST_FIELDS)
    while rows := list(query[:BATCH]):
        yield rows
        query = query.filter(pk__lt=rows[-1][0])


def _fallback(*args):
    return RouteResult("retry")


def _disposition(result, account):
    if result.status == "duplicate":
        from evennia_notices.models import DeliveryReceipt

        return (
            DeliveryReceipt.objects.using(account._state.db)
            .get(pk=result.receipt, recipient__account=account, source=SOURCE)
            .disposition
        )
    return result.status


def _eligible_posts(account, subscription, scope, *, floor):
    # Only this account's ignore receipts filter the discovery query directly.
    # Exact source-handled markers are excluded separately; read marks and
    # opened receipts are checked by the shared unread predicate per witness.
    # An Exists subquery binds the ignored reason to one receipt row, avoiding
    # a multi-valued exclude().
    db = subscription._state.db
    ignored = PostReadReceipt.objects.using(db).filter(
        account_id=account.pk, post_id=OuterRef("pk"), reason=PostReadReceipt.Reason.IGNORED
    )
    posts = (
        Post.objects.using(db)
        .filter(_scope_filter(scope, floor=floor), board_id=subscription.board_id)
        .exclude(Exists(ignored))
    )
    if subscription_post_handling_ready(db):
        posts = posts.exclude(
            Exists(
                SubscriptionPostHandling.objects.using(db).filter(
                    subscription_id=subscription.pk,
                    post_id=OuterRef("pk"),
                    post_created_at=OuterRef("created_at"),
                )
            )
        )
    return posts


def record_handled(subscription, post, reason):
    """Persist a source-owned, generation-scoped terminal decision."""
    post_id, _, _, _, created_at = post
    if not subscription_post_handling_ready(subscription._state.db):
        return
    if reason not in SubscriptionPostHandling.Reason.values:
        raise ValueError("Unknown subscription post handling reason")
    SubscriptionPostHandling.objects.using(subscription._state.db).get_or_create(
        subscription_id=subscription.pk,
        post_id=post_id,
        post_created_at=created_at,
        defaults={"reason": reason},
    )


def _without_handled(subscription, posts):
    """Exclude exact posts already settled for this subscription generation."""
    db = subscription._state.db
    if not subscription_post_handling_ready(db):
        return posts
    handled = SubscriptionPostHandling.objects.using(db).filter(
        subscription_id=subscription.pk,
        post_id=OuterRef("pk"),
        post_created_at=OuterRef("created_at"),
    )
    return posts.exclude(Exists(handled))


def _cleanup_handled_markers(subscription):
    """Prune markers only after every legacy and frozen reader moved past them."""
    if subscription.discovery_post_id is None or subscription.last_notified_at is None:
        return 0
    db = subscription._state.db
    if not subscription_post_handling_ready(db):
        return 0
    rows = list(
        SubscriptionPostHandling.objects.using(db)
        .filter(
            subscription_id=subscription.pk,
            post_id__lte=subscription.discovery_post_id,
            post_created_at__lte=subscription.last_notified_at,
        )
        .values_list("pk", "post_id", "post_created_at")
    )
    if not rows:
        return 0
    active_ranges = list(
        StandaloneNoticeClaim.objects.using(db)
        .filter(
            account_id=subscription.account_id,
            status__in=(Status.PENDING, Status.ATTEMPTING, Status.UNCERTAIN),
        )
        .values_list("ranges", flat=True)
    )
    key = str(subscription.pk)
    keep = set()
    for claim_ranges in active_ranges:
        scope = claim_ranges.get(key)
        if not scope:
            continue
        lower, upper, cutoff = scope
        for marker_id, post_id, created_at in rows:
            if post_id <= max(lower, subscription.inbox_start_post_id or 0) or post_id > upper:
                continue
            if cutoff and created_at.isoformat() <= cutoff:
                continue
            keep.add(marker_id)
    remove = [marker_id for marker_id, _, _ in rows if marker_id not in keep]
    return SubscriptionPostHandling.objects.using(db).filter(pk__in=remove).delete()[0]


def eligible_subscription_event_locked(
    account,
    post,
    *,
    subscription_id=None,
    subscription_created_at=None,
):
    """Return the exact live Boards contender for one post, if currently eligible.

    The optional generation snapshot lets arbitration recheck a contender
    after the discovery cursor has moved. It never admits a later
    subscription generation or skips current policy/read checks.
    """
    if not _inbox_enabled():
        return None
    from evennia_notices.services import effective_mode

    if effective_mode(account, SOURCE) == "off":
        return None
    using = account._state.db
    if len(post) != len(POST_FIELDS):
        return None
    post_id, board_id, _, _, created_at = post
    current = Post.objects.using(using).filter(pk=post_id).first()
    if current is None or current.created_at != created_at or current.board_id != board_id:
        return None
    subscription = _subscriptions(account.pk, using).filter(board_id=board_id).first()
    if subscription is None:
        return None
    if subscription_id is not None and (
        subscription.pk != subscription_id
        or (
            subscription_created_at is not None
            and subscription.created_at != subscription_created_at
        )
    ):
        return None
    floor = subscription.inbox_start_post_id or 0
    if post_id <= floor:
        return None

    # A fresh candidate belongs to the current cursor or to a still-frozen
    # source range. A previously captured generation remains valid after the
    # cursor moves, subject to the exact live subscription check above.
    in_scope = False
    if subscription_id is not None:
        in_scope = True
    else:
        scope = _scope(subscription, inbox=True)
        in_scope = (
            Post.objects.using(using).filter(_scope_filter(scope, floor=floor), pk=post_id).exists()
        )
        if not in_scope:
            key = str(subscription.pk)
            for ranges in (
                StandaloneNoticeClaim.objects.using(using)
                .filter(
                    account_id=account.pk,
                    status__in=(Status.PENDING, Status.ATTEMPTING, Status.UNCERTAIN),
                )
                .values_list("ranges", flat=True)
            ):
                pending = ranges.get(key)
                if (
                    pending
                    and Post.objects.using(using)
                    .filter(_scope_filter(pending, floor=floor), pk=post_id)
                    .exists()
                ):
                    in_scope = True
                    break
    if not in_scope:
        return None

    if subscription_post_handling_ready(using):
        handled = (
            SubscriptionPostHandling.objects.using(using)
            .filter(
                subscription_id=subscription.pk,
                post_id=post_id,
                post_created_at=created_at,
            )
            .first()
        )
        if handled is not None:
            if handled.reason in {
                SubscriptionPostHandling.Reason.READ,
                SubscriptionPostHandling.Reason.OFF,
                SubscriptionPostHandling.Reason.SUPPRESSED,
            }:
                return None
            if handled.reason == SubscriptionPostHandling.Reason.TOPICS:
                try:
                    from evennia_notices.board_activity import storage_ready
                    from evennia_notices.models import BoardPostActivity, BoardPostDelivery
                except (ImportError, LookupError):
                    return None
                if not storage_ready(using):
                    return None

                reversible_topic = (
                    BoardPostActivity.objects.using(using)
                    .filter(
                        account_id=account.pk,
                        post_id=post_id,
                        post_created_at=created_at,
                        state=BoardPostActivity.State.ACTIVE,
                        current_source="topics",
                        hint_attempted_at__isnull=True,
                        current_delivery__source="topics",
                        current_delivery__state=BoardPostDelivery.State.ACTIVE,
                        current_delivery__hint_attempted_at__isnull=True,
                        current_delivery__acknowledged_at__isnull=True,
                        current_delivery__read_at__isnull=True,
                        current_delivery__cleared_at__isnull=True,
                        current_delivery__resolved_at__isnull=True,
                    )
                    .exists()
                )
                if not reversible_topic:
                    return None

    event = event_for(subscription, post)
    if event is None:
        return None
    policy = _StrictPolicy(account)
    try:
        with transaction.atomic(using=using):
            policy.load([post])
    except Exception as exc:
        raise RetryDiscovery("Boards notice policy is unavailable") from exc
    status = policy.status(post)
    if status == "defer":
        raise RetryDiscovery("Boards notice policy is unavailable")
    if status != "allow":
        return None
    from evennia_boards.presentation import PolicyContext, unread_posts

    row = current
    if not unread_posts(
        account,
        [row],
        context=PolicyContext(account),
        persist_hidden=False,
        account_locked=True,
    ):
        return None
    return subscription, event


def _witnesses(subscription, posts, *, policy=None):
    for rows in _pages(posts):
        if policy is not None:
            policy.load(rows)
        for row in rows:
            event = event_for(subscription, row)
            if event is None:
                continue
            if policy is not None:
                status = policy.status(row)
                if status == "defer":
                    raise RetryDiscovery("Boards ignore policy is unavailable")
                if status != "allow":
                    continue
            yield row, event


def _route_witness(account, subscription, scopes, *, policy, off, fresh_post, nowait=False):
    floor = max(subscription.inbox_start_post_id or 0, subscription.inbox_witness_post_id or 0)
    using = subscription._state.db
    latest_witness = None
    unresolved = False
    visited = set()
    for scope in sorted(scopes, key=lambda scope: scope[1], reverse=True):
        posts = _eligible_posts(account, subscription, scope, floor=floor)
        for page in _pages(posts):
            for row in page:
                post_id = row[0]
                if post_id in visited:
                    continue
                visited.add(post_id)
                event = event_for(subscription, row)
                if event is None:
                    record_handled(subscription, row, SubscriptionPostHandling.Reason.SUPPRESSED)
                    continue
                if not off:
                    try:
                        policy.load([row])
                    except Exception:
                        unresolved = True
                        continue
                    status = policy.status(row)
                    if status == "defer":
                        unresolved = True
                        continue
                    if status != "allow":
                        record_handled(
                            subscription, row, SubscriptionPostHandling.Reason.SUPPRESSED
                        )
                        continue
                from evennia_boards.presentation import PolicyContext, unread_post_metadata

                read_context = PolicyContext(account)
                current = (
                    Post.objects.using(using)
                    .filter(pk=post_id)
                    .values_list("pk", "board_id", "post_number", "author_id")
                    .first()
                )
                if current is None:
                    continue
                unread = unread_post_metadata(
                    account,
                    [current],
                    context=read_context,
                    persist_hidden=False,
                    account_locked=True,
                )
                if not unread:
                    if post_id in read_context.hidden_ids:
                        read_context.persist_hidden(account_locked=True, recipients_locked=True)
                    record_handled(subscription, row, SubscriptionPostHandling.Reason.READ)
                    from evennia_boards.presentation import _resolve_notice_activity

                    _resolve_notice_activity(
                        account,
                        post_ids={post_id},
                        using=using,
                        reconcile=False,
                        recipients_locked=True,
                    )
                    continue

                if off:
                    record_handled(subscription, row, SubscriptionPostHandling.Reason.OFF)
                    continue

                try:
                    with transaction.atomic(using=using):
                        witness = (
                            posts.select_for_update(nowait=nowait)
                            .filter(pk=post_id)
                            .order_by()
                            .values_list(*POST_FIELDS)
                            .first()
                        )
                        if witness != row:
                            unresolved = True
                            continue
                        result = None
                        if not off and apps.is_installed("evennia_notices"):
                            try:
                                from evennia_notices.board_activity import route_board_post

                                result = route_board_post(
                                    account,
                                    subscription,
                                    witness,
                                    event,
                                    fresh=fresh_post == post_id,
                                    using=using,
                                )
                            except (ImportError, LookupError):
                                result = None
                        if result is None:
                            args = {"source": SOURCE, "event": event, "fallback": _fallback}
                            result = (
                                notify(account, **args)
                                if fresh_post == post_id
                                else transfer(
                                    account,
                                    transfer_id=f"transfer-{event.event_id}",
                                    **args,
                                )
                            )
                        status = (
                            result.status
                            if result.status == "settled"
                            else _disposition(result, account)
                        )
                        if status in {"retained", "settled"}:
                            latest_witness = max(latest_witness or 0, post_id)
                            handled_reason = SubscriptionPostHandling.Reason.BOARDS
                            if result.status == "settled" and apps.is_installed("evennia_notices"):
                                try:
                                    from evennia_notices.models import BoardPostActivity

                                    current_activity = (
                                        BoardPostActivity.objects.using(using)
                                        .filter(
                                            account_id=account.pk,
                                            post_id=post_id,
                                            post_created_at=row[4],
                                        )
                                        .first()
                                    )
                                except (ImportError, LookupError):
                                    current_activity = None
                                if current_activity and current_activity.current_source == "topics":
                                    handled_reason = SubscriptionPostHandling.Reason.TOPICS
                            record_handled(subscription, witness, handled_reason)
                        elif status == "suppressed":
                            # This exact Boards source identity was consumed;
                            # it does not suppress another source's receipt.
                            record_handled(
                                subscription,
                                witness,
                                SubscriptionPostHandling.Reason.SUPPRESSED,
                            )
                            continue
                        else:
                            unresolved = True
                except (RetryDiscovery, OperationalError):
                    unresolved = True
                    continue
                except Exception:
                    logger.warning("Boards post route deferred for post %s", post_id, exc_info=True)
                    unresolved = True
                    continue

    return latest_witness, unresolved


def _prepare_locked(account, *, board_id=None, fresh_post=None, nowait=False):
    from evennia_notices.services import effective_mode

    using = account._state.db
    off = effective_mode(account, SOURCE) == "off"
    policy = _StrictPolicy(account)
    pending = list(
        StandaloneNoticeClaim.objects.using(using).filter(account=account, status=Status.PENDING)
    )
    subscriptions = _all_subscriptions(account.pk, using).select_related("board")
    if board_id is not None:
        subscriptions = subscriptions.filter(board_id=board_id)
    # One read, so a board archived meanwhile is either routed or held.
    subscriptions = list(subscriptions)
    held = {str(row.pk) for row in subscriptions if row.board.is_archived}
    handled = set()
    unresolved_keys = set()
    for subscription in subscriptions:
        if subscription.board.is_archived:
            continue
        current = _scope(subscription, ceiling=fresh_post, inbox=True)
        key = str(subscription.pk)
        older = [claim.ranges[key] for claim in pending if key in claim.ranges]
        witness, unresolved = _route_witness(
            account,
            subscription,
            [current, *older],
            policy=policy,
            off=off,
            fresh_post=fresh_post,
            nowait=nowait,
        )
        if unresolved:
            unresolved_keys.add(key)
            if not any(claim.ranges.get(key) == current for claim in pending):
                StandaloneNoticeClaim.objects.using(using).create(
                    account=account,
                    ranges={key: current},
                )
            continue
        if witness is not None:
            Subscription.objects.using(using).filter(pk=subscription.pk).update(
                inbox_witness_post_id=max(subscription.inbox_witness_post_id or 0, witness)
            )
            subscription.inbox_witness_post_id = max(
                subscription.inbox_witness_post_id or 0, witness
            )
        if older or current[1] != subscription.discovery_post_id:
            _checkpoint(subscription, current[1], acknowledged=True)
        handled.add(key)

    # A live post can cover its own board's pending scopes. A full preparation
    # also seals scopes whose subscription generation has since disappeared, but
    # keeps those of archived boards for a restore.
    for claim in pending:
        remaining = {
            key: scope
            for key, scope in claim.ranges.items()
            if key not in handled or key in unresolved_keys
        }
        if board_id is None:
            remaining = {
                key: scope for key, scope in remaining.items() if key in unresolved_keys | held
            }
        if not remaining:
            _set_status(claim, Status.TRANSFERRED)
        elif len(remaining) != len(claim.ranges):
            # Keep the immutable original claim intact and stage only its
            # unhandled boards for fallback or a later preparation.
            StandaloneNoticeClaim.objects.using(using).create(account=account, ranges=remaining)
            _set_status(claim, Status.TRANSFERRED)


def prepare_account(account_id, *, board_id=None, fresh_post=None, using=None):
    """Account-first quiet discovery, with an exact fresh commit witness when supplied."""
    try:
        if not _inbox_enabled():
            return
        using = using or router.db_for_read(AccountDB)
        account = AccountDB.objects.using(using).get(pk=account_id)
        if is_guest(account):
            if fresh_post is not None:
                _guest_login(account, _sessions(None), True, board_id=board_id)
            return
        from django.db import connections

        from evennia_links.topics import backend

        using = account._state.db
        nowait = (
            backend(using) is not None and connections[using].features.has_select_for_update_nowait
        )
        with transaction.atomic(using=using):
            account = _account_lock(account_id, using)
            if not is_guest(account):
                try:
                    from evennia_notices.board_activity import reconcile_legacy_account
                except (ImportError, LookupError):
                    pass
                else:
                    reconcile_legacy_account(account, using=using, for_routing=True)
                _prepare_locked(
                    account,
                    board_id=board_id,
                    fresh_post=fresh_post,
                    nowait=nowait,
                )
    except AccountDB.DoesNotExist:
        pass
    except Exception:
        logger.warning("Boards notice discovery deferred", exc_info=True)


def post_committed(board_id, post_id, *, using=None):
    """Discover committed activity one subscriber at a time."""
    try:
        if not _inbox_enabled():
            return
        using = using or router.db_for_read(Subscription)
        subscribers = (
            Subscription.objects.using(using)
            .filter(board_id=board_id)
            .order_by("account_id")
            .values_list("account_id", flat=True)
        )
        for account_id in subscribers.iterator(chunk_size=BATCH):
            prepare_account(account_id, board_id=board_id, fresh_post=post_id, using=using)
    except Exception:
        logger.warning("Boards post subscriber discovery deferred", exc_info=True)


def _set_status(claim, status):
    claim.status = status
    claim.save(update_fields=["status", "updated_at"])


def _legacy_count(account, subscription, scope, policy, *, persist_hidden, recipients_locked=False):
    from evennia_boards.presentation import unread_post_metadata

    posts = _without_handled(
        subscription,
        Post.objects.filter(_scope_filter(scope), board_id=subscription.board_id).order_by("pk"),
    ).values_list("pk", "board_id", "post_number", "author_id")
    return len(
        unread_post_metadata(
            account,
            posts,
            context=policy,
            persist_hidden=persist_hidden,
            account_locked=persist_hidden,
            recipients_locked=recipients_locked,
        )
    )


def _sessions(session):
    if session is not None:
        return (session,)
    from evennia.server.sessionhandler import SESSIONS

    return tuple(SESSIONS.get_sessions())


def _live_session(session, account):
    from evennia.server.sessionhandler import SESSIONS

    return (
        any(current is session for current in SESSIONS.get_sessions())
        and session.get_account() == account
        and AccountDB.objects.filter(pk=account.pk).exists()
    )


def _any_session(sessions, account):
    for session in sessions:
        try:
            if _live_session(session, account):
                return True
        except Exception:
            logger.warning("Boards session eligibility unavailable", exc_info=True)
    return False


def _legacy_activity(account, ranges, *, subscriptions=None, recipients_locked=False):
    from evennia_boards.presentation import PolicyContext

    policy = PolicyContext(account)
    if subscriptions is None:
        subscriptions = _subscriptions(account.pk).filter(pk__in=ranges).select_related("board")
    activity = []
    for subscription in subscriptions:
        count = _legacy_count(
            account,
            subscription,
            ranges[str(subscription.pk)],
            policy,
            persist_hidden=True,
            recipients_locked=recipients_locked,
        )
        if count:
            activity.append((subscription.board, count))
    return activity


def _legacy_text(activity):
    lines = ["|wNew board posts:|n"]
    for board, count in activity:
        lines.append(f"  |w{board.name}|n: {count} new post{'s' if count != 1 else ''}")
    lines.append("Use |w+bb <board>|n to read.")
    return "\n".join(lines)


def _legacy_signal(account, activity):
    from evennia_boards.signals import board_unread_notified

    for board, count in activity:
        board_unread_notified.send_robust(
            sender=Subscription, account=account, board=board, unread_count=count
        )


def _stage_standalone(account, *, recipients_locked=False):
    from evennia_boards.presentation import PolicyContext

    reservations = set()
    claims = StandaloneNoticeClaim.objects.filter(
        account=account, status__in=(Status.PENDING, Status.ATTEMPTING)
    ).order_by("pk")
    for claim in claims.iterator(chunk_size=BATCH):
        if claim.status == Status.PENDING and _legacy_activity(
            account, claim.ranges, recipients_locked=recipients_locked
        ):
            return claim
        reservations.update(claim.ranges)
    policy = PolicyContext(account)
    ranges = {}
    for subscription in _subscriptions(account.pk).iterator(chunk_size=BATCH):
        scope = _scope(subscription)
        key = str(subscription.pk)
        count = _legacy_count(
            account,
            subscription,
            scope,
            policy,
            persist_hidden=True,
            recipients_locked=recipients_locked,
        )
        if count:
            ranges[key] = scope
        _checkpoint(subscription, scope[1], acknowledged=not count and key not in reservations)
    return StandaloneNoticeClaim.objects.create(account=account, ranges=ranges) if ranges else None


def _start_standalone(claim_id, account_id, session):
    with transaction.atomic():
        account = _account_lock(account_id)
        if _inbox_enabled() or is_guest(account) or not _live_session(session, account):
            return False
        return bool(
            StandaloneNoticeClaim.objects.filter(
                pk=claim_id, account=account, status=Status.PENDING
            ).update(status=Status.ATTEMPTING, updated_at=timezone.now())
        )


def _standalone_delivery(claim_id, account_id, session):
    # Re-evaluate after the durable reservation commits. The frozen range
    # still needs live source, policy, receipt, and connection checks.
    with transaction.atomic():
        account = _account_lock(account_id)
        if _inbox_enabled() or is_guest(account) or not _live_session(session, account):
            return None
        from evennia_boards.presentation import _lock_notice_recipients

        recipients_locked = _lock_notice_recipients(account)
        claim = StandaloneNoticeClaim.objects.get(pk=claim_id, account=account)
        # One read, so a board archived meanwhile is either announced or held.
        subscriptions = list(
            _all_subscriptions(account.pk).filter(pk__in=claim.ranges).select_related("board")
        )
        activity = _legacy_activity(
            account,
            claim.ranges,
            subscriptions=[row for row in subscriptions if not row.board.is_archived],
            recipients_locked=recipients_locked,
        )
        if activity:
            _hold_archived(claim, subscriptions)
            return account, activity, _legacy_text(activity)


def _hold_archived(claim, subscriptions):
    """Move archived boards' ranges to a claim of their own, to announce after a restore."""
    archived = {str(row.pk) for row in subscriptions if row.board.is_archived}
    held = {key: scope for key, scope in claim.ranges.items() if key in archived}
    if held:
        StandaloneNoticeClaim.objects.create(account=claim.account, ranges=held)
        claim.ranges = {key: scope for key, scope in claim.ranges.items() if key not in held}
        claim.save(update_fields=["ranges", "updated_at"])


def _attempt_standalone(claim_id, account_id, sessions):
    reserved = attempted = delivered = False
    try:
        for session in sessions:
            try:
                if not reserved:
                    reserved = _start_standalone(claim_id, account_id, session)
                if not reserved:
                    continue
                delivery = _standalone_delivery(claim_id, account_id, session)
                if delivery is None:
                    continue
                account, activity, message = delivery
                send = session.msg
                if not callable(send) or not _live_session(session, account):
                    continue
                first = not attempted
                attempted = True
                try:
                    send(message)
                    delivered = True
                finally:
                    if first:
                        _legacy_signal(account, activity)
            except Exception:
                logger.warning("Boards standalone delivery interrupted", exc_info=True)
    finally:
        if reserved:
            state = (
                Status.DELIVERED if delivered else Status.UNCERTAIN if attempted else Status.PENDING
            )
            _finalize_standalone(claim_id, account_id, state)


def _finalize_standalone(claim_id, account_id, state):
    # A SQLite writer conflict can occur before releasing an unused claim.
    # Retry the idempotent state update without retrying any socket writes.
    for attempt in range(3):
        try:
            _finish_standalone(claim_id, account_id, state)
            return
        except OperationalError as exc:
            if connection.vendor != "sqlite" or "locked" not in str(exc).lower() or attempt == 2:
                raise
            time.sleep(0.025 * (attempt + 1))


def _finish_standalone(claim_id, account_id, state):
    with transaction.atomic():
        account = _account_lock(account_id)
        claim = StandaloneNoticeClaim.objects.get(pk=claim_id, account=account)
        if claim.status != Status.ATTEMPTING:
            return
        _set_status(claim, state)
        if state != Status.PENDING:
            # Every board announced, even one archived since.
            _all_subscriptions(account_id).filter(pk__in=claim.ranges).update(
                last_notified_at=timezone.now()
            )


def _guest_counts(account, scopes):
    from evennia_boards.presentation import PolicyContext

    policy = PolicyContext(account)
    return [
        (subscription.board, count)
        for subscription, scope in scopes
        if (count := _legacy_count(account, subscription, scope, policy, persist_hidden=False))
    ]


def _guest_inbox_message(account, scopes):
    from evennia_boards.integrations.notices import BoardNoticeSource
    from evennia_links.notices import normalize_rendered

    policy = _StrictPolicy(account)
    events = []
    for subscription, scope in scopes:
        posts = _eligible_posts(
            account, subscription, scope, floor=subscription.inbox_start_post_id or 0
        )
        witness = next(_witnesses(subscription, posts, policy=policy), None)
        if witness is not None:
            events.append(witness[1])
    if not events:
        return None
    from evennia_links.notices import StoredEvent

    stored = [
        StoredEvent(**event.__dict__, recipient_kind="account", recipient_id=account.pk)
        for event in events
    ]
    return normalize_rendered(BoardNoticeSource().render(stored, NoticeContext(account))).text


def _guest_login(account, sessions, inbox_enabled, *, board_id=None):
    for session in sessions:
        try:
            if not _live_session(session, account):
                continue
            owner, positions = getattr(session, "_boards_notice_positions", (None, {}))
            positions = positions if owner == account.pk else {}
            subscriptions = _subscriptions(account.pk).select_related("board")
            if board_id is not None:
                subscriptions = subscriptions.filter(board_id=board_id)
            scopes = [
                (sub, _scope(sub, position=positions.get(sub.pk), inbox=inbox_enabled))
                for sub in subscriptions
            ]
            activity = [] if inbox_enabled else _guest_counts(account, scopes)
            message = (
                _guest_inbox_message(account, scopes)
                if inbox_enabled
                else _legacy_text(activity)
                if activity
                else None
            )
            send = session.msg if message else None
            if message and not callable(send):
                continue
            if not _live_session(session, account):
                continue
            session._boards_notice_positions = (
                account.pk,
                positions | {sub.pk: scope[1] for sub, scope in scopes},
            )
            if send is not None:
                try:
                    send(message)
                finally:
                    _legacy_signal(account, activity)
        except Exception:
            logger.warning("Boards guest delivery interrupted", exc_info=True)


def notify_login(account, session=None):
    """Run the one legacy login sweep, or transient delivery for a live guest."""
    try:
        inbox_enabled = _inbox_enabled()
        if is_guest(account):
            _guest_login(account, _sessions(session), inbox_enabled)
            return
        if inbox_enabled:
            return
        sessions = _sessions(session)
        if not _any_session(sessions, account):
            return
        with transaction.atomic():
            locked = _account_lock(account.pk)
            if _inbox_enabled() or not _any_session(sessions, locked):
                return
            from evennia_boards.presentation import (
                _lock_notice_recipients,
            )

            recipients_locked = _lock_notice_recipients(locked)
            claim = _stage_standalone(locked, recipients_locked=recipients_locked)
            if claim is not None:
                transaction.on_commit(
                    lambda: _safe_standalone(claim.pk, locked.pk, sessions),
                    robust=True,
                )
    except Exception:
        logger.warning("Boards login sweep deferred", exc_info=True)


def _safe_standalone(claim_id, account_id, sessions):
    try:
        _attempt_standalone(claim_id, account_id, sessions)
    except Exception:
        logger.warning("Boards standalone claim could not be finalized", exc_info=True)
