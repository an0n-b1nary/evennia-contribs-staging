# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Private enrollments and the Topics producer unit."""

import logging
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from hashlib import sha256
from types import MappingProxyType

from django.conf import settings
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    OperationalError,
    connections,
    router,
    transaction,
)
from django.db.models import F, Q
from django.utils import timezone
from evennia.accounts.models import AccountDB

from evennia_links.characters import playable_accounts
from evennia_links.guests import is_guest
from evennia_links.ignoring import notice_ignore_status
from evennia_links.notices import (
    ActorRef,
    Evaluation,
    NoticeContext,
    NoticeEvent,
    RenderedNotice,
    authorize_context,
    evaluate,
    source_registry,
)
from evennia_links.topic_schema import topic_models_colocated, topic_schema_ready
from evennia_links.topics import (
    Evidence,
    Subject,
    TopicKey,
    catalog,
    managed_ignore_snapshot,
    managed_projection,
    mutation_actor,
    project_evidence,
    topic_backend,
)

from .models import (
    DeliveryReceipt,
    TopicEvidence,
    TopicFollow,
    TopicIngress,
    TopicItemReceipt,
    TopicOccurrenceReceipt,
    TopicOrigin,
    TopicOutbox,
    ViewerSuppression,
)
from .services import RetryRouting, _lock_account, _recipient, _route_locked, effective_mode

_active_units = ContextVar("topic_units", default=MappingProxyType({}))
logger = logging.getLogger("evennia")


@contextmanager
def _ingress_transaction(using):
    """Acquire SQLite's writer before source effects, retrying only this ingress."""
    for attempt in range(3):
        ingress_acquired = False
        try:
            with transaction.atomic(using=using):
                if (
                    not TopicIngress.objects.using(using)
                    .filter(pk=1)
                    .update(revision=F("revision"))
                ):
                    raise RuntimeError("Topics ingress row is missing.")
                ingress_acquired = True
                yield
            return
        except OperationalError as exc:
            if (
                ingress_acquired
                or connections[using].vendor != "sqlite"
                or "locked" not in str(exc).lower()
                or attempt == 2
            ):
                raise
            time.sleep(0.025 * (attempt + 1))


def storage_ready(using):
    from .models import Recipient

    models = (
        AccountDB,
        TopicFollow._meta.get_field("character").related_model,
        Recipient,
        DeliveryReceipt,
        TopicIngress,
        TopicFollow,
        TopicOrigin,
        TopicOutbox,
        TopicEvidence,
        TopicItemReceipt,
        TopicOccurrenceReceipt,
    )
    # Evennia's core identity cache is process-wide and keyed by PK. The
    # supplied alias must own the live accounts and objects, not just tables
    # with matching names or a copy of the same numeric identifiers.
    if any(router.db_for_write(model) != using for model in models[:2]):
        return False
    return topic_models_colocated(using, *models) and topic_schema_ready(
        using,
        "evennia_notices",
        "0003_topicingress_topicorigin_topicitemreceipt_and_more",
        models,
    )


def resolve_backend(sender, using, **kwargs):
    if (
        not getattr(settings, "NOTICES_ENABLED", True)
        or not getattr(settings, "NOTICES_TOPICS_ENABLED", True)
        or "topics" not in getattr(settings, "LINKS_NOTICE_SOURCES", {})
    ):
        return None
    if not storage_ready(using):
        return None
    if not isinstance(source_registry().get("topics"), TopicsSource):
        raise RetryRouting
    return TopicBackend


def register():
    topic_backend.connect(resolve_backend, dispatch_uid="evennia_notices.topics")
    managed_projection.connect(_managed_projection, dispatch_uid="evennia_notices.topic_grants")


@dataclass
class ProducerWork:
    paths: list = field(default_factory=list)
    callbacks: list = field(default_factory=list)

    def merge(self, child):
        self.paths.extend(child.paths)
        self.callbacks.extend(child.callbacks)


class EligibilitySnapshot(dict):
    """Known viewer transitions, with provider failures marked as unknown."""

    def __init__(self, *args, complete=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.complete = complete
        self.unknown = defaultdict(set)


class TopicBackend:
    @staticmethod
    @contextmanager
    def unit(using):
        units = _active_units.get()
        outer = units.get(using)
        work = ProducerWork()
        transaction_context = (
            _ingress_transaction(using) if outer is None else transaction.atomic(using=using)
        )
        with transaction_context:
            token = _active_units.set({**units, using: work})
            try:
                yield
                if outer is None:
                    _flush(work, using)
            finally:
                # Django runs transaction.on_commit callbacks as atomic exits.
                _active_units.reset(token)
        if outer is not None:
            outer.merge(work)

    @staticmethod
    def record_origin(subject, using):
        TopicOrigin.objects.using(using).get_or_create(subject=subject_key(subject))

    @staticmethod
    def has_origin(subject, using):
        return TopicOrigin.objects.using(using).filter(subject=subject_key(subject)).exists()

    @staticmethod
    def eligible(evidence, using):
        try:
            with transaction.atomic(using=using):
                return _eligible(evidence, using)
        except Exception:
            logger.exception("Topics eligibility scan failed; deferring this transition")
            return EligibilitySnapshot(complete=False)

    @staticmethod
    def eligible_snapshot(snapshot, using):
        try:
            with transaction.atomic(using=using):
                return TopicBackend.eligible(snapshot(), using)
        except Exception:
            logger.exception("Topics provider capture failed; deferring this transition")
            return EligibilitySnapshot(complete=False)

    @staticmethod
    def stage_delta(before, after, using, *, occurrence=None):
        if not getattr(before, "complete", True) or not getattr(after, "complete", True):
            return
        unknown_before = getattr(before, "unknown", {})
        unknown_after = getattr(after, "unknown", {})
        work = _active_units.get()[using]
        for pair, viewers in after.items():
            before_unknown = unknown_before.get(pair, set())
            after_unknown = unknown_after.get(pair, set())
            known_before = before.get(pair, set()) - before_unknown
            known_after = viewers - after_unknown
            gained = known_after - known_before - before_unknown
            if gained:
                path, follow = pair
                work.paths.append((path, follow, occurrence, gained, mutation_actor()))

    @staticmethod
    def native_stage(characters, callback, using):
        work = _active_units.get().get(using)
        if work is None:
            return False
        work.callbacks.append((tuple(characters), callback))
        return True


def _eligible(evidence, using):
    evidence = set(evidence)
    if not evidence:
        return {}
    query = Q(pk__in=[])
    for key in {path.topic for path in evidence}:
        query |= Q(namespace=key.namespace, name=key.name)
    by_key = defaultdict(list)
    follows = list(TopicFollow.objects.using(using).filter(query).select_related("character"))
    for follow in follows:
        if not is_guest(follow.character):
            by_key[TopicKey(follow.namespace, follow.name)].append(follow)
    memberships = _account_map({follow.character_id for follow in follows}, using)
    accounts = AccountDB.objects.using(using).in_bulk(
        {aid for viewers in memberships.values() for aid in viewers}
    )
    result = EligibilitySnapshot()
    for path in evidence:
        for follow in by_key[path.topic]:
            key = (path, follow)
            result[key] = set()
            for aid in memberships.get(follow.character_id, ()):
                if aid not in accounts:
                    continue
                try:
                    with transaction.atomic(using=using):
                        account = accounts[aid]
                        if is_guest(account):
                            continue
                        visible = project_evidence(
                            path, NoticeContext(account, follow.character), using
                        )
                except Exception:
                    result.unknown[key].add(aid)
                    logger.warning(
                        "Topics provider %s could not render for account %s; withholding it",
                        path.provider,
                        aid,
                        exc_info=True,
                    )
                    continue
                if visible is not None:
                    result[key].add(aid)
    return result


def _account_map(character_ids, using):
    owners = defaultdict(set)
    if not character_ids:
        return owners
    wanted = set(character_ids)
    matches = {}
    for account_id, roster in playable_accounts(AccountDB.objects.using(using)):
        characters = {
            character.pk
            for character in roster
            if character.pk in wanted and not is_guest(character)
        }
        if characters:
            matches[account_id] = characters
    accounts = AccountDB.objects.using(using).in_bulk(matches)
    for account_id, characters in matches.items():
        account = accounts.get(account_id)
        if account is None or is_guest(account):
            continue
        for character_id in characters:
            owners[character_id].add(account_id)
    return owners


def _flush(work, using):
    if not work.paths and not work.callbacks:
        return
    candidates = {follow.character_id for _, follow, _, _, _ in work.paths}
    native = {character.pk for chars, _ in work.callbacks for character in chars}
    seen = _account_map(candidates | native, using)
    accounts = {}
    for pk in sorted({pk for ids in seen.values() for pk in ids}):
        try:
            account = _lock_account(pk, using=using)
        except AccountDB.DoesNotExist:
            continue
        account.attributes.reset_cache()
        accounts[pk] = account
    current = _account_map(candidates | native, using)
    if any(pk not in accounts for ids in current.values() for pk in ids):
        logger.warning("Topic audience changed during a producer unit; skipping new accounts")
    by_character = {
        pk: [accounts[aid] for aid in sorted(aids & accounts.keys())]
        for pk, aids in current.items()
        if aids & accounts.keys()
    }
    owners = {
        pk: _recipient("character", pk, using=using)
        for pk in sorted(candidates & by_character.keys())
    }
    grouped = defaultdict(lambda: defaultdict(set))
    for path, follow, occurrence, viewers, actor in work.paths:
        if follow.character_id in owners:
            witnessed = viewers & current.get(follow.character_id, set()) & accounts.keys()
            if witnessed:
                grouped[follow.character_id, path.subject, occurrence][path, follow, actor].update(
                    witnessed
                )
    managed = defaultdict(set)
    for character_id, _, occurrence in grouped:
        if occurrence:
            managed[occurrence].add(character_id)
    for _, callback in work.callbacks:
        callback(by_character, managed)
    for (character_id, subject, occurrence), paths in grouped.items():
        outbox = TopicOutbox.objects.using(using).create(
            recipient=owners[character_id],
            occurrence=occurrence or "",
            subject=subject_key(subject),
        )
        TopicEvidence.objects.using(using).bulk_create(
            [
                TopicEvidence(
                    outbox=outbox,
                    enrollment_id=follow.pk,
                    generation=follow.generation,
                    witness=_witness_data(path, viewers, actor),
                    suppressed_accounts=[
                        account.pk
                        for account in by_character[character_id]
                        if account.pk in viewers
                        and _starting_policy(path, viewers, actor, account, using) == "suppress"
                    ],
                )
                for (path, follow, actor), viewers in paths.items()
            ]
        )
        transaction.on_commit(
            lambda row=outbox: _dispatch(row.pk, using, fresh=True), using=using, robust=True
        )


def subject_key(subject):
    return f"{subject.model}:{subject.pk}:{subject.anchor}"


def _character(context):
    if (
        not authorize_context(context)
        or context.character is None
        or is_guest(context.account)
        or is_guest(context.character)
    ):
        raise ValueError("Use +follow from your controlled playable character.")
    return context.character


def list_follows(context):
    character = _character(context)
    using = character._state.db or DEFAULT_DB_ALIAS
    if not storage_ready(using):
        return []
    return [
        TopicKey(namespace, name)
        for namespace, name in TopicFollow.objects.using(using)
        .filter(character=character)
        .order_by("namespace", "name")
        .values_list("namespace", "name")
    ]


def following_rows(character, using=None):
    """Read saved topic rows with exact generation identity for the overview."""
    using = using or character._state.db or DEFAULT_DB_ALIAS
    if not storage_ready(using) or is_guest(character):
        return []
    return list(
        TopicFollow.objects.using(using)
        .filter(character_id=character.pk)
        .order_by("namespace", "name", "pk")
    )


def stop_following_exact(context, identity):
    """Stop one captured generation without consulting the public catalog."""
    from evennia_notices.following import character_authorized

    account, character = context.account, context.character
    using = account._state.db or DEFAULT_DB_ALIAS
    if (
        not character_authorized(context, strict=True)
        or character._state.db != using
        or not storage_ready(using)
    ):
        return False
    row_id, generation, namespace, name = identity
    with TopicBackend.unit(using):
        _lock_account(account.pk, using=using)
        if not character_authorized(context, strict=True):
            return False
        _recipient("character", character.pk, using=using)
        row = (
            TopicFollow.objects.using(using)
            .select_for_update()
            .filter(
                pk=row_id,
                character_id=character.pk,
                generation=generation,
                namespace=namespace,
                name=name,
            )
            .first()
        )
        if row is None:
            return False
        row.delete(using=using)
        return True


def change_follow(context, key, *, stop=False):
    character = _character(context)
    using = character._state.db or DEFAULT_DB_ALIAS
    if not storage_ready(using):
        if stop:
            return False
        raise ValueError("Topic enrollment is unavailable.")
    if not stop and resolve_backend(None, using) is None:
        raise ValueError("Topic enrollment is unavailable.")
    with TopicBackend.unit(using):
        _lock_account(context.account.pk, using=using)
        _character(context)
        _recipient("character", character.pk, using=using)
        matches = TopicFollow.objects.using(using).filter(
            character=character, namespace=key.namespace, name=key.name
        )
        if stop:
            return bool(matches.delete()[0])
        if matches.exists():
            return False
        if key not in catalog(using):
            raise ValueError("No available topic has that name.")
        matches.create(character=character, namespace=key.namespace, name=key.name)
        return True


def _witness(data):
    actors = tuple(ActorRef(**actor) for actor in data["actors"])
    return Evidence(
        data["provider"],
        TopicKey(**data["topic"]),
        Subject(**data["subject"]),
        tuple(data["refs"]),
        actors,
        data["automation"],
        tuple(data.get("anchors", ())),
    )


def _witness_data(witness, viewers, actor):
    return {
        **asdict(witness),
        "viewers": sorted(viewers),
        "actor": asdict(actor) if actor else None,
    }


def _starting_policy(witness, viewers, actor, viewer, using):
    path = TopicEvidence(witness=_witness_data(witness, viewers, actor))
    try:
        with transaction.atomic(using=using):
            policy = _actor_policy(path, viewer, using, {})
    except Exception:
        logger.warning(
            "Topics Ignore policy unavailable at ingress; deferring this viewer", exc_info=True
        )
        return "defer"
    if policy == "defer":
        logger.warning("Topics Ignore policy unavailable at ingress; deferring this viewer")
    return policy


def _actor_policy(path, viewer, using, cache):
    from evennia.objects.models import ObjectDB

    witness = _witness(path.witness)
    if not witness.actors and not witness.automation:
        return "invalid"
    if viewer.pk in path.suppressed_accounts:
        return "suppress"
    initiator = path.witness.get("actor")
    actors = {*witness.actors, *([ActorRef(**initiator)] if initiator else [])}
    for actor in actors:
        key = (actor.kind, actor.id)
        if key not in cache:
            model = {"account": AccountDB, "character": ObjectDB}[actor.kind]
            instance = model.objects.using(using).filter(pk=actor.id).first()
            cache[key] = (
                notice_ignore_status(viewer, instance, policy_cache=cache)
                if instance
                else "invalid"
            )
        if cache[key] != "allow":
            return cache[key]
    return "allow"


def _visible_path(paths, context, using, *, pending=False):
    cache = {}
    deferred = False
    for path in paths:
        if pending and context.account.pk not in path.witness["viewers"]:
            continue
        policy = _actor_policy(path, context.account, using, cache)
        if policy == "defer":
            deferred = True
        if policy != "allow":
            continue
        witness = _witness(path.witness)
        try:
            rendered = project_evidence(witness, context, using)
        except (DatabaseError, LookupError):
            deferred = True
            continue
        if rendered is not None:
            return rendered, witness
    if deferred:
        raise RetryRouting
    return None


def _pending_paths(outbox, using, paths=None):
    paths = list(paths if paths is not None else outbox.paths.all())
    enrollments = TopicFollow.objects.using(using).in_bulk({path.enrollment_id for path in paths})
    return [
        path
        for path in paths
        if path.enrollment_id in enrollments
        and enrollments[path.enrollment_id].generation == path.generation
        and enrollments[path.enrollment_id].character_id == outbox.recipient.character_id
    ]


class TopicsSource:
    label = "Topics"

    def available(self, context):
        return bool(context.character and catalog(context.character._state.db))

    def routine_group_key(self, event):
        return event.payload["group"]

    def _projection(self, event, context):
        if not context.account or not context.character or not authorize_context(context):
            return None
        if event.recipient_kind != "character" or event.recipient_id != context.character.pk:
            return None
        using = context.character._state.db or DEFAULT_DB_ALIAS
        claim = (
            TopicItemReceipt.objects.using(using)
            .filter(pk=event.payload["claim"], recipient__character=context.character)
            .first()
        )
        return _visible_path(claim.paths.order_by("pk"), context, using) if claim else None

    def evaluate(self, events, context):
        if not context.account:
            return {event.event_id: Evaluation("defer", reason="context") for event in events}
        return {
            event.event_id: Evaluation("visible" if self._projection(event, context) else "hidden")
            for event in events
        }

    def render(self, events, context):
        known = catalog(context.character._state.db)
        lines = []
        actions = []
        for event in events:
            visible = self._projection(event, context)
            if visible is None:
                continue
            rendered, witness = visible
            topic = known.get(witness.topic)
            prefix = (
                topic.label
                if topic and _group_key(witness.topic) == event.payload["group"]
                else "Topic activity"
            )
            lines.append(f"{prefix}: {rendered.text}")
            actions.extend(rendered.actions)
        if not lines:
            raise RetryRouting
        return RenderedNotice("\n".join(lines), tuple(actions))

    def prepare(self, context):
        if context.character and authorize_context(context):
            drain(character=context.character)


def _group_key(topic):
    return sha256(f"{topic.namespace}:{topic.name}".encode()).hexdigest()


def _dispatch(pk, using, *, fresh=False):
    pending = TopicOutbox.objects.using(using)
    try:
        seed = (
            pending.filter(pk=pk, settled_at__isnull=True)
            .values_list("recipient__character_id", flat=True)
            .first()
        )
        if not seed:
            return
        ids = _account_map({seed}, using).get(seed, set())
        with transaction.atomic(using=using):
            locked = {aid: _lock_account(aid, using=using) for aid in sorted(ids)}
            current = _account_map({seed}, using).get(seed, set())
            if not current <= ids:
                raise RetryRouting
            owner = _recipient("character", seed, using=using)
            outbox = pending.select_for_update().filter(pk=pk, settled_at__isnull=True).first()
            if not outbox:
                return
            accounts = [locked[aid] for aid in sorted(current)]
            _route_outbox(owner, outbox, accounts, using, fresh=fresh)
            outbox.settled_at = timezone.now()
            outbox.save(update_fields=["settled_at"])
    except (RetryRouting, OperationalError, LookupError):
        _record_outbox_attempt(pending, pk)
    except Exception:
        logger.exception("Topics outbox dispatch failed for row %s", pk)
        _record_outbox_attempt(pending, pk)


def _record_outbox_attempt(pending, pk):
    try:
        pending.filter(pk=pk, settled_at__isnull=True).update(last_attempt=timezone.now())
    except Exception:
        logger.exception("Topics outbox retry position unavailable for row %s", pk)


def _managed_projection(sender, recipient_id, event_id, account_id, using, **kwargs):
    if not storage_ready(using):
        return None
    receipt = (
        TopicOccurrenceReceipt.objects.using(using)
        .filter(recipient__character_id=recipient_id, occurrence=event_id)
        .first()
    )
    return receipt.grants.get(str(account_id)) == "plots" if receipt else None


def _plot_route(owner, outbox, using):
    from django.apps import apps

    if not outbox.occurrence:
        return None, None
    configured = source_registry().get("plots")
    if "plots" in getattr(settings, "LINKS_NOTICE_SOURCES", {}) and not getattr(
        configured, "supports_managed_topics", False
    ):
        raise RetryRouting
    try:
        model = apps.get_model("evennia_plots", "PlotNoticeReceipt")
    except LookupError:
        raise RetryRouting from None
    row = (
        model.objects.using(using)
        .select_for_update()
        .filter(character_id=owner.character_id, event_key=outbox.occurrence)
        .first()
    )
    return row, configured


def _topic_result(owner, outbox, accounts, eligible, paths, using, *, fresh):
    claim = TopicItemReceipt.objects.using(using).create(recipient=owner, subject=outbox.subject)
    TopicEvidence.objects.using(using).filter(pk__in=[p.pk for p in paths]).update(claim=claim)
    event = NoticeEvent(
        f"topic-follow-{outbox.pk}",
        outbox.created_at,
        payload={"claim": claim.pk, "group": _group_key(min(eligible.values()))},
    )
    result = _route_locked(
        owner,
        owner.character,
        source="topics",
        event=event,
        policy_accounts=accounts,
        grants=set(eligible),
        transfer_id=None if fresh else event.event_id,
    )
    if result.status != "retained":
        raise RetryRouting
    claim.delivery_id = result.receipt
    claim.save(update_fields=["delivery"])
    return result.receipt


def _route_outbox(owner, outbox, accounts, using, *, fresh):
    native_paths = list(outbox.paths.all().order_by("pk"))
    paths = _pending_paths(outbox, using, native_paths)
    claim = (
        TopicItemReceipt.objects.using(using)
        .filter(recipient=owner, subject=outbox.subject)
        .first()
    )
    if claim:
        TopicEvidence.objects.using(using).filter(pk__in=[p.pk for p in paths]).update(claim=claim)
    eligible = {}
    if (
        not claim
        and getattr(settings, "NOTICES_TOPICS_ENABLED", True)
        and "topics" in source_registry()
    ):
        for account in accounts:
            if effective_mode(account, "topics") == "off":
                continue
            result = _visible_path(
                paths, NoticeContext(account, owner.character), using, pending=True
            )
            if result:
                eligible[account.pk] = result[1].topic

    row, adapter = _plot_route(owner, outbox, using)
    if row is None:
        if eligible:
            _topic_result(owner, outbox, accounts, eligible, paths, using, fresh=fresh)
        return

    if (
        TopicOccurrenceReceipt.objects.using(using)
        .filter(recipient=owner, occurrence=outbox.occurrence)
        .exists()
    ):
        return
    _managed_route_outbox(
        owner,
        outbox,
        accounts,
        eligible,
        paths,
        row,
        adapter,
        using,
        fresh=fresh,
        native_paths=native_paths,
    )


def _managed_route_outbox(
    owner,
    outbox,
    accounts,
    eligible,
    paths,
    row,
    adapter,
    using,
    *,
    fresh,
    native_paths,
):
    from evennia_plots.integrations.notices import _managed_route, event_for, stored_event

    native = row.State
    if row.state in {native.PENDING, native.INBOX}:
        # An old native route has its own delivery ownership. It cannot be
        # reclassified as an overlapping occurrence.
        raise RetryRouting
    if row.state == native.MANAGED_ATTEMPTING:
        if row.last_attempt and row.last_attempt > timezone.now() - timedelta(minutes=5):
            raise RetryRouting
        row.state = native.MANAGED_UNCERTAIN
        row.claim = None
        row.save(update_fields=["state", "claim"])
    if row.state in {native.MANAGED_FALLBACK_DELIVERED, native.MANAGED_UNCERTAIN} or (
        DeliveryReceipt.objects.using(using)
        .filter(recipient=owner, source="plots", event_id=outbox.occurrence)
        .exists()
    ):
        TopicOccurrenceReceipt.objects.using(using).create(
            recipient=owner,
            occurrence=outbox.occurrence,
        )
        return
    if row.state == native.MANAGED_OFFLINE:
        fresh = False

    grants = {aid: "topics" for aid in eligible}
    token = _managed_route.set((using, row.character_id, row.event_key))
    try:
        if row.state == native.MANAGED_PENDING and adapter is not None:
            event = stored_event(row)
            for account in accounts:
                mode = effective_mode(account, "plots")
                if mode == "off":
                    continue
                if _native_plot_suppressed(native_paths, event, account.pk):
                    continue
                current = NoticeContext(account, owner.character)
                outcome = evaluate(adapter, [event], current)[event.event_id]
                if outcome.status == "defer":
                    raise RetryRouting
                if outcome.status == "visible" and (
                    account.pk not in eligible
                    or mode == "immediate"
                    or effective_mode(account, "topics") == "summary"
                ):
                    grants[account.pk] = "plots"

        plot_accounts = {aid for aid, source in grants.items() if source == "plots"}
        topic_accounts = {aid: key for aid, key in eligible.items() if grants[aid] == "topics"}
        plot_receipt = topic_receipt = None
        if plot_accounts:
            event = event_for(row)
            result = _route_locked(
                owner,
                owner.character,
                source="plots",
                event=event,
                policy_accounts=accounts,
                grants=plot_accounts,
                transfer_id=None if fresh else event.event_id,
            )
            if result.status != "retained":
                raise RetryRouting
            plot_receipt = result.receipt
        if topic_accounts:
            topic_receipt = _topic_result(
                owner,
                outbox,
                accounts,
                topic_accounts,
                paths,
                using,
                fresh=fresh,
            )
        elif eligible and plot_accounts:
            claim = TopicItemReceipt.objects.using(using).create(
                recipient=owner,
                subject=outbox.subject,
            )
            TopicEvidence.objects.using(using).filter(pk__in=[path.pk for path in paths]).update(
                claim=claim
            )
        TopicOccurrenceReceipt.objects.using(using).create(
            recipient=owner,
            occurrence=outbox.occurrence,
            plots_id=plot_receipt,
            topics_id=topic_receipt,
            grants={str(aid): source for aid, source in grants.items()},
        )
        row.state = native.MANAGED_INBOX if plot_accounts else native.SUPPRESSED
        row.claim = None
        row.save(update_fields=["state", "claim"])
    finally:
        _managed_route.reset(token)


def drain(character=None, *, using=DEFAULT_DB_ALIAS, limit=100):
    if not getattr(settings, "NOTICES_ENABLED", True):
        return
    if character:
        using = character._state.db or using
    if not storage_ready(using):
        return
    pending = TopicOutbox.objects.using(using).filter(settled_at__isnull=True)
    if character:
        pending = pending.filter(recipient__character=character)
    ids = pending.order_by(F("last_attempt").asc(nulls_first=True), "pk").values_list(
        "pk", flat=True
    )[:limit]
    for pk in list(ids):
        _dispatch(pk, using)


def prune_evidence(cutoff):
    """Remove old source attestations once no retained Topic event needs them."""
    if not storage_ready(DEFAULT_DB_ALIAS):
        return
    TopicOutbox.objects.filter(settled_at__lte=cutoff).exclude(
        paths__claim__delivery__stored_event__isnull=False
    ).delete()


def snapshot_paths(recipient, viewer):
    using = recipient._state.db or DEFAULT_DB_ALIAS
    if not storage_ready(using):
        return
    responses = managed_ignore_snapshot.send(
        sender=TopicOccurrenceReceipt, viewer=viewer, character_id=recipient.character_id
    )
    managed_snapshot_available = any(result is True for _, result in responses)
    if not managed_snapshot_available:
        _snapshot_stored_plot_suppressions(recipient, viewer, using)
    cache = {}
    for path in (
        TopicEvidence.objects.using(using)
        .select_for_update(of=("self",))
        .filter(outbox__recipient=recipient)
        .filter(Q(outbox__settled_at__isnull=True) | Q(claim__isnull=False))
        .select_related("outbox")
        .order_by("pk")
    ):
        policy = _actor_policy(path, viewer, using, cache)
        if policy == "defer":
            raise RetryRouting("Cannot safely snapshot current topic ignore policy")
        if policy == "suppress" and viewer.pk not in path.suppressed_accounts:
            path.suppressed_accounts = sorted([*path.suppressed_accounts, viewer.pk])
            path.save(update_fields=["suppressed_accounts"])
        if not managed_snapshot_available and path.outbox.occurrence:
            _snapshot_denied_actors(path, viewer, using, cache)


def _snapshot_stored_plot_suppressions(recipient, viewer, using):
    """Keep Ignore suppression durable while the optional Plots adapter is absent."""
    from evennia.objects.models import ObjectDB

    rows = (
        TopicOccurrenceReceipt.objects.using(using)
        .filter(recipient=recipient, plots__stored_event__isnull=False)
        .select_related("plots__stored_event")
        .order_by("pk")
    )
    for occurrence in rows:
        receipt = occurrence.plots
        if ViewerSuppression.objects.using(using).filter(receipt=receipt, account=viewer).exists():
            continue
        event = receipt.stored_event
        policy_cache = {}
        suppressed = False
        for actor_data in event.actors:
            actor = ActorRef(**actor_data)
            model = {"account": AccountDB, "character": ObjectDB}.get(actor.kind)
            instance = model.objects.using(using).filter(pk=actor.id).first() if model else None
            try:
                policy = (
                    notice_ignore_status(viewer, instance, policy_cache=policy_cache)
                    if instance is not None
                    else "invalid"
                )
            except Exception:
                policy = "defer"
            if policy != "allow":
                # An unknown policy is hidden for this account, so an offline
                # optional source cannot make a later restoration reveal it.
                suppressed = True
                break
        if suppressed:
            ViewerSuppression.objects.using(using).get_or_create(
                receipt=receipt,
                account=viewer,
                defaults={"reason": "hidden"},
            )


def _snapshot_denied_actors(path, viewer, using, cache):
    """Remember which old-policy denials also apply to a native Plot event."""
    from evennia.objects.models import ObjectDB

    witness = path.witness
    refs = list(witness.get("actors", ()))
    if witness.get("actor"):
        refs.append(witness["actor"])
    denied = {}
    for actor_data in refs:
        actor = ActorRef(**actor_data)
        key = (actor.kind, actor.id)
        if key not in cache:
            model = {"account": AccountDB, "character": ObjectDB}.get(actor.kind)
            instance = model.objects.using(using).filter(pk=actor.id).first() if model else None
            cache[key] = (
                notice_ignore_status(viewer, instance, policy_cache=cache)
                if instance is not None
                else "invalid"
            )
        if cache[key] != "allow":
            denied[key] = asdict(actor)
    if not denied:
        return
    by_account = dict(witness.get("ignored_actors", {}))
    account_key = str(viewer.pk)
    previous = {
        (actor.get("kind"), actor.get("id")): actor
        for actor in by_account.get(account_key, ())
        if isinstance(actor, dict)
    }
    previous.update(denied)
    by_account[account_key] = [previous[key] for key in sorted(previous)]
    path.witness = {**witness, "ignored_actors": by_account}
    path.save(update_fields=["witness"])


def _native_plot_suppressed(paths, event, account_id):
    native_actors = set(event.actors)
    for path in paths:
        denied = path.witness.get("ignored_actors", {}).get(str(account_id), ())
        try:
            if any(ActorRef(**actor) in native_actors for actor in denied):
                return True
        except (TypeError, KeyError):
            raise RetryRouting("Cannot verify the saved native Plot Ignore witness") from None
    return False


def blocks_legacy_route(owner, occurrence):
    if not storage_ready(owner._state.db):
        return False
    return (
        TopicOutbox.objects.using(owner._state.db)
        .filter(recipient=owner, occurrence=occurrence, settled_at__isnull=True)
        .exists()
    )


def managed_rows(rows, using=None):
    ids = {row.pk for row in rows if row.notice.source in {"plots", "topics"}}
    if not ids:
        return {}
    using = using or next(row._state.db for row in rows if row.pk in ids)
    if not storage_ready(using):
        return {}
    return {
        pk: receipt
        for receipt in TopicOccurrenceReceipt.objects.using(using)
        .filter(Q(plots__stored_event_id__in=ids) | Q(topics__stored_event_id__in=ids))
        .select_related("plots", "topics")
        for side in (receipt.plots, receipt.topics)
        if side and (pk := side.stored_event_id) in ids
    }


def sibling_rows(rows):
    return {
        side.stored_event_id
        for receipt in managed_rows(rows).values()
        for side in (receipt.plots, receipt.topics)
        if side and side.stored_event_id
    }
