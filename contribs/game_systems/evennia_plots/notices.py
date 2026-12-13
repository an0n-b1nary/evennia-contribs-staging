# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Dispatch plot notices from committed service transitions."""

import logging
from dataclasses import dataclass
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    OperationalError,
    connections,
    router,
    transaction,
)
from django.db.models import F
from django.utils import timezone
from evennia.accounts.models import AccountDB
from twisted.internet import reactor

from evennia_links.characters import account_ids, playable_accounts
from evennia_links.guests import is_guest
from evennia_links.ignoring import ignore_policy_changing, notice_ignore_status
from evennia_links.notices import (
    NoticeContext,
    RouteResult,
    authorize_context,
    notify,
    source_registry,
    transfer,
)

from .integrations.notices import SOURCE, PlotNoticeSource, Witnesses, event_for, event_key
from .models import PlotNoticeReceipt

State = PlotNoticeReceipt.State
logger = logging.getLogger("evennia")


def _sqlite_retry(operation, using=DEFAULT_DB_ALIAS):
    for attempt in range(3):
        try:
            return operation()
        except OperationalError as exc:
            if (
                connections[using].vendor != "sqlite"
                or "locked" not in str(exc).lower()
                or attempt == 2
            ):
                raise
            sleep(0.025 * (attempt + 1))


def _backend(row=None):
    """Resolve a clean standalone host separately from a broken binding."""
    if not apps.is_installed("evennia_notices") or not getattr(settings, "NOTICES_ENABLED", True):
        return "standalone"
    configured = getattr(settings, "LINKS_NOTICE_SOURCES", {})
    if not isinstance(configured, dict):
        return "retry"
    if SOURCE not in configured:
        return "standalone"
    try:
        if isinstance(source_registry().get(SOURCE), PlotNoticeSource):
            if row is not None and row.kind == PlotNoticeReceipt.Kind.FOLLOW:
                from evennia_notices import services

                if not getattr(services, "SUPPORTS_ROUTINE_GROUPS", False):
                    return "retry"
            return "inbox"
    except Exception:
        logger.warning("Plots notice binding could not be resolved")
    return "retry"


def _memberships(characters, accounts=None):
    memberships = {character.pk: set() for character in characters}
    if not memberships:
        return memberships
    for pk, roster in playable_accounts(accounts):
        for character in roster:
            if character.pk in memberships:
                memberships[character.pk].add(pk)
    return memberships


def _reserve_writer(using=DEFAULT_DB_ALIAS):
    if connections[using].vendor == "sqlite":
        AccountDB.objects.using(using).filter(pk__lt=0).update(last_login=F("last_login"))


def _lock_recipient_accounts(characters, *, using=DEFAULT_DB_ALIAS):
    # Account locks precede any receipt lock. Domain witnesses are ordinary reads.
    _reserve_writer(using)
    characters = [character for character in characters if not is_guest(character)]
    memberships = _memberships(characters, AccountDB.objects.using(using))
    accounts = {}
    for pk in sorted(set().union(*memberships.values())):
        AccountDB.objects.using(using).filter(pk=pk).update(last_login=F("last_login"))
        account = AccountDB.objects.using(using).select_for_update().filter(pk=pk).first()
        if account is not None and not is_guest(account):
            account.attributes.reset_cache()
            accounts[pk] = account
    memberships = _memberships(characters, AccountDB.objects.using(using).filter(pk__in=accounts))
    return {pk: [accounts[owner] for owner in sorted(owners)] for pk, owners in memberships.items()}


def _follow_mode(account):
    if not apps.is_installed("evennia_notices"):
        return None
    try:
        from evennia_notices.services import effective_mode

        with transaction.atomic(using=account._state.db):
            return effective_mode(account, SOURCE)
    except (ImportError, DatabaseError):
        # Optional installation or upgrade can briefly make preferences unavailable.
        return None


def _ignore(row, account, witnesses, cache=None):
    if account.pk in row.suppressed_accounts:
        return "suppress"
    actors = witnesses.actors(row)
    if actors is None:
        return "invalid"
    policies = {notice_ignore_status(account, actor, policy_cache=cache) for actor in actors}
    for result in ("suppress", "invalid", "defer"):
        if result in policies:
            return result
    return "allow"


def _policy(row, account, witnesses):
    if row.kind == PlotNoticeReceipt.Kind.FOLLOW and _follow_mode(account) == "off":
        return "suppress"
    return _ignore(row, account, witnesses)


def _snapshot(row, accounts, witnesses, *, ingress=False):
    policies = {}
    for account in accounts:
        policy = _policy(row, account, witnesses)
        if (
            ingress
            and row.kind == PlotNoticeReceipt.Kind.FOLLOW
            and policy == "allow"
            and witnesses.status(row, account=account) != "visible"
        ):
            policy = "suppress"
        policies[account.pk] = policy
    row.suppressed_accounts = sorted(
        set(row.suppressed_accounts)
        | {pk for pk, policy in policies.items() if policy == "suppress"}
    )
    return policies


def record(kind, plot, actor, recipients, *, thread=None, activity=None, accounts=None, managed=()):
    """Stage receipts and arrange post-commit delivery for each exact recipient."""
    if actor is None and activity is None:
        return
    recipients = [
        (character, owner)
        for character, owner in recipients
        if character is not None and (activity is not None or character.pk != actor.pk)
    ]
    if not recipients:
        return

    using = router.db_for_write(PlotNoticeReceipt, instance=plot)
    if accounts is None:
        from evennia_links.topics import native_stage

        if native_stage(
            [character for character, _ in recipients],
            lambda current, _: record(
                kind, plot, actor, recipients, thread=thread, activity=activity, accounts=current
            ),
            using,
        ):
            return
        accounts = _lock_recipient_accounts([character for character, _ in recipients], using=using)
    for character, owner in recipients:
        row = PlotNoticeReceipt(
            character=character,
            plot=plot,
            thread=thread,
            owner=owner,
            actor_id=actor.pk if actor else None,
            kind=kind,
            activity=activity,
        )
        if activity is not None:
            row.occurred_at = activity.occurred_at
        row.event_key = event_key(row)
        owners = accounts.get(character.pk, [])
        backend = _backend(row)
        if not owners:
            if activity is None or backend in ("standalone", "inbox"):
                _stage_transient(row)
            continue

        witnesses = Witnesses([row], using=using)
        policies = _snapshot(row, owners, witnesses, ingress=True)
        all_denied = all(policy == "suppress" for policy in policies.values())
        if (activity is not None and all_denied) or (
            backend == "standalone" and (witnesses.status(row) != "visible" or all_denied)
        ):
            row.state = State.SUPPRESSED
        elif character.pk in managed:
            row.state = State.MANAGED_PENDING
        elif backend == "standalone" and _observed_offline(character, policies):
            row.state = State.STANDALONE_OFFLINE
        row.save(using=using)
        if row.state in (State.PENDING, State.MANAGED_PENDING):
            transaction.on_commit(
                lambda row=row: _safe_route(row, fresh=True), using=using, robust=True
            )


def _registered_sessions():
    from evennia.server.sessionhandler import SESSIONS

    return SESSIONS.get_sessions()


def _session_context(session, character, mode):
    try:
        if not session.logged_in or session.get_puppet() != character:
            return None
        account = session.get_account()
        if not isinstance(account, AccountDB) or not account.pk:
            return None
        if mode == "guest":
            eligible = is_guest(account) and is_guest(character) and character.account == account
        elif mode == "nonroster":
            eligible = (
                not is_guest(account) and not is_guest(character) and not account_ids(character)
            )
        else:
            account.attributes.reset_cache()
            eligible = not is_guest(character) and authorize_context(
                NoticeContext(account, character, session)
            )
        return NoticeContext(account, character, session) if eligible else None
    except Exception:
        logger.warning("Plots notice skipped an unavailable connection")
        return None


def _sessions(character, mode="playable"):
    return [
        context
        for session in _registered_sessions()
        if (context := _session_context(session, character, mode)) is not None
    ]


def _observed_offline(character, policies):
    try:
        return not any(
            policies.get(context.account.pk) in {"allow", "defer"}
            for context in _sessions(character)
        )
    except Exception:
        logger.warning("Plots notice could not check for a connected character")
        return False


def _same_connection(context, mode):
    if not any(session is context.session for session in _registered_sessions()):
        return False
    current = _session_context(context.session, context.character, mode)
    return current is not None and (current.account.pk, current.account.date_joined) == (
        context.account.pk,
        context.account.date_joined,
    )


def _fallback_pending(*args):
    return RouteResult("fallback_pending")


def _route(row_id, character, *, fresh=False, context=None):
    using = character._state.db or DEFAULT_DB_ALIAS
    with transaction.atomic(using=using):
        accounts = _lock_recipient_accounts([character], using=using).get(character.pk, [])
        if not accounts or (context and context.account.pk not in {a.pk for a in accounts}):
            return
        row = (
            PlotNoticeReceipt.objects.using(using)
            .select_for_update()
            .filter(
                pk=row_id, character=character, state__in=(State.PENDING, State.MANAGED_PENDING)
            )
            .first()
        )
        if row is None:
            return

        backend = _backend(row)
        managed = row.state == State.MANAGED_PENDING
        if managed and (
            backend != "standalone"
            or (apps.is_installed("evennia_notices") and getattr(settings, "NOTICES_ENABLED", True))
        ):
            return
        if managed:
            from .integrations.topics import link_witness_status

            if link_witness_status(row.activity, row._state.db) != "visible":
                return
        row.last_attempt = timezone.now()
        witnesses = Witnesses([row])
        status = witnesses.status(row)
        policies = _snapshot(row, accounts, witnesses) if status == "visible" else {}
        if status == "invalid" or (
            policies and all(value == "suppress" for value in policies.values())
        ):
            row.state = State.SUPPRESSED
        elif backend == "inbox":
            event = event_for(row)
            kwargs = dict(source=SOURCE, event=event, context=context, fallback=_fallback_pending)
            result = (
                notify(character, **kwargs)
                if fresh
                else transfer(character, transfer_id=event.event_id, **kwargs)
            )
            # Links validates the immutable event and matching fingerprint before
            # returning duplicate, even if the old Inbox event was cleared.
            if result.receipt and result.status in {"retained", "duplicate", "suppressed"}:
                row.state = State.SUPPRESSED if result.status == "suppressed" else State.INBOX
        elif backend == "standalone" and status == "visible":
            sessions = [
                item for item in _sessions(character) if policies.get(item.account.pk) == "allow"
            ]
            if sessions:
                row.state = State.MANAGED_ATTEMPTING if managed else State.ATTEMPTING
                row.claim = uuid4()
                row.save(update_fields=["state", "claim", "last_attempt", "suppressed_accounts"])
                return row, sessions
            if managed and _observed_offline(character, policies):
                row.state = State.MANAGED_OFFLINE
        row.save(update_fields=["state", "last_attempt", "suppressed_accounts"])


def _safe_route(row, *, fresh=False, context=None):
    try:
        claim = _sqlite_retry(
            lambda: _route(row.pk, row.character, fresh=fresh, context=context), row._state.db
        )
        if claim:
            claimed, sessions = claim
            attempted, delivered, _ = _send(claimed, sessions)
            _settle(claimed, attempted, delivered)
    except Exception:
        logger.warning("Plots notice dispatch deferred")
        # A DB or adapter exception must also move behind peers on the next
        # bounded pass. This update cannot acknowledge an in-flight claim.
        try:
            _sqlite_retry(lambda: _mark_retry(row.pk, row._state.db), row._state.db)
        except Exception:
            logger.warning("Plots notice retry position unavailable")


def _mark_retry(row_id, using):
    with transaction.atomic(using=using):
        _reserve_writer(using)
        PlotNoticeReceipt.objects.using(using).filter(
            pk=row_id, state__in=(State.PENDING, State.MANAGED_PENDING)
        ).update(last_attempt=timezone.now())


def _finalize(row, character, *, attempted, delivered):
    using = row._state.db or DEFAULT_DB_ALIAS
    with transaction.atomic(using=using):
        accounts = _lock_recipient_accounts([character], using=using).get(character.pk, [])
        if delivered:
            state = State.FALLBACK_DELIVERED
        elif attempted:
            state = State.UNCERTAIN
        else:
            state = State.PENDING
        if row.state == State.MANAGED_ATTEMPTING:
            state = {
                State.PENDING: State.MANAGED_PENDING,
                State.FALLBACK_DELIVERED: State.MANAGED_FALLBACK_DELIVERED,
                State.UNCERTAIN: State.MANAGED_UNCERTAIN,
            }[state]
        matches = PlotNoticeReceipt.objects.using(using).filter(
            pk=row.pk, claim=row.claim, state=row.state
        )
        if row.kind == PlotNoticeReceipt.Kind.FOLLOW:
            current = matches.select_for_update().first()
            if current is None:
                return
            policies = _snapshot(current, accounts, Witnesses([current]))
            if (
                not attempted
                and policies
                and all(policy == "suppress" for policy in policies.values())
            ):
                state = State.SUPPRESSED
            matches.update(suppressed_accounts=current.suppressed_accounts)
        matches.update(state=state, claim=None, last_attempt=timezone.now())


_waiting_finalizations = {}
_finalizations_lock = Lock()


def _settle(row, attempted, delivered):
    try:
        _sqlite_retry(
            lambda: _finalize(row, row.character, attempted=attempted, delivered=delivered),
            row._state.db,
        )
    except Exception:
        # The process knows whether it wrote to the socket. Keep that outcome
        # and retry only the claim CAS, never transport.
        with _finalizations_lock:
            _waiting_finalizations[row.claim] = row, attempted, delivered
        logger.warning("Plots notice finalization deferred")
    else:
        with _finalizations_lock:
            _waiting_finalizations.pop(row.claim, None)


def _current_claim(row, mode):
    if mode != "playable":
        return row
    return (
        PlotNoticeReceipt.objects.using(row._state.db)
        .filter(pk=row.pk, claim=row.claim, state=row.state)
        .first()
    )


def _write_policy(row, context, mode):
    if mode == "playable" and _backend(row) != "standalone":
        return "defer", None
    current = _current_claim(row, mode)
    if current is None:
        return "invalid", None
    if current.state == State.MANAGED_ATTEMPTING:
        from .integrations.topics import link_witness_status

        if link_witness_status(current.activity, current._state.db) != "visible":
            return ("defer", None)
    context.account.attributes.reset_cache()
    witnesses = Witnesses([current])
    status = witnesses.status(current, account=context.account)
    if status != "visible":
        return status, None
    policy = _policy(current, context.account, witnesses)
    if policy == "suppress" and row.kind == PlotNoticeReceipt.Kind.FOLLOW:
        _sqlite_retry(lambda: _remember_follow_denial(current, context.account, mode))
    return policy, witnesses


def _write_boundary(row, context, mode):
    if mode == "playable" and _backend(row) != "standalone":
        return "defer"
    current = _current_claim(row, mode)
    if current is None:
        return "invalid"
    if current.state == State.MANAGED_ATTEMPTING:
        from .integrations.topics import link_witness_status

        if link_witness_status(current.activity, current._state.db) != "visible":
            return "defer"
    status = Witnesses([current]).status(current, account=context.account)
    if status != "visible":
        return status
    if not _same_connection(context, mode):
        return "defer"
    policy = _policy(current, context.account, Witnesses([current]))
    if policy == "suppress" and row.kind == PlotNoticeReceipt.Kind.FOLLOW:
        _sqlite_retry(lambda: _remember_follow_denial(current, context.account, mode))
    return policy


def _remember_follow_denial(row, account, mode):
    using = row._state.db or DEFAULT_DB_ALIAS
    with transaction.atomic(using=using):
        if mode != "playable":
            row.suppressed_accounts = sorted({*row.suppressed_accounts, account.pk})
            return
        accounts = _lock_recipient_accounts([row.character], using=using).get(row.character_id, [])
        if account.pk not in {viewer.pk for viewer in accounts}:
            return
        current = (
            PlotNoticeReceipt.objects.using(using)
            .select_for_update()
            .filter(pk=row.pk, claim=row.claim, state=row.state)
            .first()
        )
        if current is not None and account.pk not in current.suppressed_accounts:
            current.suppressed_accounts = sorted({*current.suppressed_accounts, account.pk})
            current.save(update_fields=["suppressed_accounts"])


def _send(row, sessions, *, mode="playable"):
    attempted = delivered = False
    outcomes = []
    for context in sessions:
        outcomes.append("defer")
        try:
            if not _same_connection(context, mode):
                continue
            policy, witnesses = _write_policy(row, context, mode)
            outcomes[-1] = policy
            if policy != "allow":
                continue
            text = witnesses.presentation(row, standalone=True).text
            writer = context.session.msg
            if not callable(writer):
                continue
            policy, _ = _write_policy(row, context, mode)
            if policy == "allow":
                policy = _write_boundary(row, context, mode)
            outcomes[-1] = policy
            if policy != "allow":
                continue
            # Only invocation of the verified writer starts an attempt.
            attempted = True
            writer(text)
            delivered = True
        except Exception:
            logger.warning("Plots notice did not complete on one connection")
    return (
        attempted,
        delivered,
        bool(outcomes) and all(result in {"invalid", "suppress"} for result in outcomes),
    )


def prepare(context, *, limit=100):
    """Retry bounded recorded work; a later transfer cannot trigger a live hint."""
    character = context.character
    if character is None or not authorize_context(context) or _backend() != "inbox":
        return
    _drain(character, limit=limit, context=context)


def _drain(character, *, limit=100, context=None):
    transaction.on_commit(
        lambda: _drain_committed(character, limit, context), using=character._state.db, robust=True
    )


def _drain_committed(character, limit, context):
    with _finalizations_lock:
        waiting = [
            outcome
            for outcome in _waiting_finalizations.values()
            if outcome[0].character_id == character.pk
        ][:limit]
    for outcome in waiting:
        _settle(*outcome)
    rows = list(
        PlotNoticeReceipt.objects.using(character._state.db)
        .filter(character=character, state=State.PENDING)
        .order_by(F("last_attempt").asc(nulls_first=True), "pk")[:limit]
    )
    for row in rows:
        _safe_route(row, context=context)


def _snapshot_ignore(sender, viewer, kind=None, **kwargs):
    if kind not in (None, "notices"):
        return
    _snapshot_transient(viewer)
    if is_guest(viewer):
        return
    account_roster = playable_accounts(
        AccountDB.objects.using(viewer._state.db).filter(pk=viewer.pk)
    )
    character_ids = {character.pk for _, roster in account_roster for character in roster}
    states = [State.PENDING, State.ATTEMPTING]
    if _backend() == "standalone" and (
        not apps.is_installed("evennia_notices") or not getattr(settings, "NOTICES_ENABLED", True)
    ):
        states.extend((State.MANAGED_PENDING, State.MANAGED_ATTEMPTING))
    _snapshot_receipts(viewer, character_ids, states)


def snapshot_managed_ignore(sender, viewer, character_id, **kwargs):
    from .integrations.topics import storage_ready

    if not storage_ready(viewer._state.db):
        return False
    _snapshot_receipts(
        viewer,
        (character_id,),
        (State.MANAGED_PENDING, State.MANAGED_ATTEMPTING, State.MANAGED_INBOX),
        managed=True,
    )
    return True


def _snapshot_receipts(viewer, character_ids, states, *, managed=False):
    rows = list(
        PlotNoticeReceipt.objects.using(viewer._state.db)
        .select_for_update()
        .filter(character_id__in=character_ids, state__in=states)
        .order_by("pk")
    )
    witnesses = Witnesses(rows)
    cache = {}
    changed = []
    for row in rows:
        if not managed and witnesses.status(row) == "invalid":
            continue
        policy = _ignore(row, viewer, witnesses, cache)
        if policy == "defer" or (managed and policy == "invalid"):
            raise RuntimeError("Plots notice ignore policy could not be checked")
        if policy == "suppress" and viewer.pk not in row.suppressed_accounts:
            row.suppressed_accounts = sorted([*row.suppressed_accounts, viewer.pk])
            changed.append(row)
    if changed:
        PlotNoticeReceipt.objects.using(viewer._state.db).bulk_update(
            changed, ["suppressed_accounts"]
        )


# Transient work is never rediscovered from domain rows on a later login.
_TRANSIENT_WINDOW = 60
_transient = {}
_transient_lock = Lock()


@dataclass
class _TransientClaim:
    expires: float
    row: PlotNoticeReceipt | None
    mode: str
    sessions: tuple
    state: str = "pending"


def _stage_transient(row):
    mode = "guest" if is_guest(row.character) else "nonroster"
    try:
        sessions = tuple(_sessions(row.character, mode))
    except Exception:
        logger.warning("Transient Plots notice could not find its connection")
        return
    if not sessions:
        return
    accounts = {context.account.pk: context.account for context in sessions}
    for account in accounts.values():
        account.attributes.reset_cache()
    _snapshot(row, accounts.values(), Witnesses([row]), ingress=True)
    transaction.on_commit(lambda: _start_transient(row, mode, sessions), robust=True)


def _start_transient(row, mode, sessions):
    key = row.character_id, row.event_key, row.occurred_at
    with _transient_lock:
        if key not in _transient:
            claim = _TransientClaim(monotonic() + _TRANSIENT_WINDOW, row, mode, sessions)
            _transient[key] = claim
            reactor.callFromThread(
                reactor.callLater, _TRANSIENT_WINDOW, _expire_transient, key, claim.expires
            )
    _retry_transient(key)


def _expire_transient(key, expires):
    with _transient_lock:
        claim = _transient.get(key)
        if claim and claim.expires == expires:
            del _transient[key]


def _snapshot_transient(viewer):
    with _transient_lock:
        claims = [
            claim
            for claim in _transient.values()
            if claim.state != "consumed"
            and claim.expires > monotonic()
            and any(context.account == viewer for context in claim.sessions)
        ]
    for claim in claims:
        row = claim.row
        if row is None:
            continue
        policy = _ignore(row, viewer, Witnesses([row]))
        if policy == "defer":
            raise RuntimeError("Transient Plots notice ignore policy could not be checked")
        if policy == "suppress":
            # The account already hides this notice under the old policy. A
            # rollback leaves that policy in place, so capture the mask now.
            with _transient_lock:
                row.suppressed_accounts = sorted({*row.suppressed_accounts, viewer.pk})


def _retry_transient(key):
    with _transient_lock:
        claim = _transient.get(key)
        if not claim or claim.expires <= monotonic() or claim.state != "pending":
            return
        claim.state = "sending"
    attempted, _, suppressed = _send(claim.row, claim.sessions, mode=claim.mode)
    with _transient_lock:
        if attempted or suppressed:
            claim.state = "consumed"
            claim.row = None
            claim.sessions = ()
        else:
            claim.state = "pending"


def _puppet(sender, session=None, **kwargs):
    if session is None:
        return

    def retry():
        with _transient_lock:
            keys = [key for key in _transient if key[0] == sender.pk]
        for key in keys:
            _retry_transient(key)
        if _backend() == "standalone" and _session_context(session, sender, "playable"):
            _drain(sender)

    transaction.on_commit(retry, robust=True)


def register():
    from evennia.server.signals import SIGNAL_OBJECT_POST_PUPPET

    from evennia_links.topics import managed_ignore_snapshot

    managed_ignore_snapshot.connect(
        snapshot_managed_ignore, dispatch_uid="evennia_plots.managed_ignore"
    )

    SIGNAL_OBJECT_POST_PUPPET.connect(_puppet, dispatch_uid="evennia_plots.notices_puppet")
    ignore_policy_changing.connect(_snapshot_ignore, dispatch_uid="evennia_plots.notices_ignore")
