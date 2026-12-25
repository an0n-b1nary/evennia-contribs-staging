# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Private enrollments and the Topics producer unit."""

import logging
import re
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
from .services import (
    RetryRouting,
    _lock_account,
    _recipient,
    _route_locked,
    effective_mode,
)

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
    fresh_board_subjects = defaultdict(set)
    for (character_id, subject, occurrence), paths in grouped.items():
        canonical_subject = subject if isinstance(subject, str) else subject_key(subject)
        outbox = TopicOutbox.objects.using(using).create(
            recipient=owners[character_id],
            occurrence=occurrence or "",
            subject=canonical_subject,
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
        if canonical_subject.startswith("evennia_boards.post:"):
            fresh_board_subjects[canonical_subject].add(outbox.pk)
        else:
            transaction.on_commit(
                lambda row=outbox: _dispatch(row.pk, using, fresh=True),
                using=using,
                robust=True,
            )
    for subject, outbox_ids in fresh_board_subjects.items():
        transaction.on_commit(
            lambda subject=subject, ids=frozenset(outbox_ids): _dispatch_fresh_board_subject(
                subject, using, ids
            ),
            using=using,
            robust=True,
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


_legacy_board_route = ContextVar("legacy_board_route", default=None)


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


def _visible_path(paths, context, using, *, pending=False, witnessed_account=None):
    cache = {}
    deferred = False
    for path in paths:
        if pending or witnessed_account is not None:
            witness_data = path.witness if isinstance(path.witness, dict) else {}
            viewers = witness_data.get("viewers")
            if (
                not isinstance(viewers, list)
                or any(type(viewer) is not int for viewer in viewers)
                or context.account.pk not in viewers
            ):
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

    def _legacy_board_projection(self, event, claim, context, using):
        """Project a prior-wheel Board claim only from its exact retained proof."""
        if claim is None or claim.recipient.character_id != context.character.pk:
            return None
        if claim.delivery_id is None:
            # During the old-wheel fallback route the claim is created before
            # route() evaluates its event, and the receipt FK is attached only
            # after a successful route. Prove this provisional event from the
            # exact claim, outbox and route-time account eligibility. The
            # original native decision is persisted before this transaction commits.
            match = re.fullmatch(r"topic-follow-([1-9][0-9]*)", event.event_id)
            if (
                match is None
                or not isinstance(event.payload, dict)
                or event.payload.get("claim") != claim.pk
                or event.recipient_kind != "character"
                or event.recipient_id != context.character.pk
            ):
                return None
            outbox = (
                TopicOutbox.objects.using(using)
                .filter(
                    pk=int(match.group(1)),
                    recipient=claim.recipient,
                    subject=claim.subject,
                )
                .first()
            )
            authorization = _legacy_board_route.get()
            if (
                outbox is None
                or authorization is None
                or authorization[:3] != (using, outbox.pk, claim.pk)
                or context.account.pk not in authorization[3]
            ):
                return None
            return _visible_path(
                outbox.paths.filter(claim=claim).order_by("pk"),
                context,
                using,
                witnessed_account=context.account.pk,
            )
        receipt = claim.delivery
        if (
            receipt.source != "topics"
            or receipt.disposition != "retained"
            or receipt.stored_event_id is None
            or receipt.event_id != event.event_id
            or receipt.stored_event.event_id != event.event_id
            or receipt.stored_event.notice.recipient_id != claim.recipient_id
        ):
            return None
        try:
            outbox_id = int(event.event_id.removeprefix("topic-follow-"))
        except ValueError:
            return None
        outbox = (
            TopicOutbox.objects.using(using)
            .filter(pk=outbox_id, recipient_id=claim.recipient_id, subject=claim.subject)
            .first()
        )
        if outbox is None:
            return None
        if (
            ViewerSuppression.objects.using(using)
            .filter(
                receipt=receipt,
                account_id=context.account.pk,
            )
            .exists()
        ):
            return None
        if outbox.occurrence:
            occurrence = (
                TopicOccurrenceReceipt.objects.using(using)
                .filter(
                    recipient=claim.recipient,
                    occurrence=outbox.occurrence,
                )
                .first()
            )
            if (
                occurrence is None
                or occurrence.topics_id != receipt.pk
                or occurrence.grants.get(str(context.account.pk)) != "topics"
            ):
                return None
        source_event = NoticeEvent(
            event.event_id,
            event.occurred_at,
            event.subject,
            event.actors,
            event.payload,
            event.replacement_key,
            event.action_kind,
        )
        from .services import _fingerprint

        if receipt.fingerprint != _fingerprint(source_event):
            return None
        paths = outbox.paths.filter(claim=claim).order_by("pk")
        return _visible_path(
            paths,
            context,
            using,
            witnessed_account=context.account.pk,
        )

    def _projection(self, event, context):
        if not context.account or not context.character or not authorize_context(context):
            return None
        if event.recipient_kind != "character" or event.recipient_id != context.character.pk:
            return None
        using = context.character._state.db or DEFAULT_DB_ALIAS
        payload = event.payload if isinstance(event.payload, dict) else {}
        claim = None
        managed_board_event = payload.get("scope") == "board-post-v1"
        if managed_board_event:
            if payload.get("claim") is not None:
                return None
        elif type(payload.get("claim")) is int:
            claim = (
                TopicItemReceipt.objects.using(using)
                .filter(pk=payload["claim"], recipient__character=context.character)
                .first()
            )
            managed_board_event = bool(claim and claim.subject.startswith("evennia_boards.post:"))
        elif payload.get("scope"):
            return None

        if managed_board_event:
            from .board_activity import storage_ready
            from .models import BoardPostDelivery

            if not storage_ready(using):
                return self._legacy_board_projection(event, claim, context, using)
            grant = (
                BoardPostDelivery.objects.using(using)
                .filter(
                    account_id=context.account.pk,
                    recipient__character_id=context.character.pk,
                    source="topics",
                    event_id=event.event_id,
                )
                .select_related("receipt", "item_receipt")
                .first()
            )
            if grant is None:
                return self._legacy_board_projection(event, claim, context, using)
            if (claim is not None and grant.item_receipt_id != claim.pk) or (
                grant.receipt is None
                and not (
                    payload.get("scope") == "board-post-v1"
                    and event.event_id.startswith("board-topic-")
                )
            ):
                return None
            from .services import _fingerprint

            source_event = NoticeEvent(
                event.event_id,
                event.occurred_at,
                event.subject,
                event.actors,
                event.payload,
                event.replacement_key,
                event.action_kind,
            )
            if grant.fingerprint != _fingerprint(source_event):
                return None
            if claim is not None and (
                grant.receipt_id != claim.delivery_id
                or grant.receipt.event_id != event.event_id
                or grant.receipt.fingerprint != grant.fingerprint
            ):
                return None
            if (
                claim is not None
                and grant.occurrence_id is not None
                and (
                    grant.occurrence.topics_id != grant.receipt_id
                    or grant.occurrence.recipient_id != grant.recipient_id
                )
            ):
                return None
            return _visible_path(
                grant.evidence.order_by("pk"),
                context,
                using,
                witnessed_account=context.account.pk,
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


def _bind_scoped_topic_receipt(
    activity, account, recipient, outbox, evidence, witness, using, *, state
):
    """Bind an immutable retained Topics receipt to this exact Board grant."""
    from .board_activity import reactivate_transferred_delivery
    from .models import (
        BoardPostDelivery,
        BoardPostGrantEvidence,
        TopicOccurrenceReceipt,
        ViewerSuppression,
    )

    receipt = (
        DeliveryReceipt.objects.using(using)
        .filter(
            recipient=recipient,
            source="topics",
            event_id=f"topic-follow-{outbox.pk}",
            disposition="retained",
        )
        .select_related("stored_event")
        .first()
    )
    if (
        receipt is None
        or receipt.stored_event_id is None
        or ViewerSuppression.objects.using(using)
        .filter(receipt=receipt, account_id=account.pk)
        .exists()
    ):
        return None
    event = receipt.stored_event
    from .services import _stored_event_fingerprint

    if (
        event.event_id != receipt.event_id
        or event.notice.recipient_id != recipient.pk
        or event.notice.source != "topics"
        or receipt.fingerprint != _stored_event_fingerprint(event)
    ):
        return None
    claim_id = event.payload.get("claim") if isinstance(event.payload, dict) else None
    claim = (
        TopicItemReceipt.objects.using(using)
        .filter(
            pk=claim_id,
            recipient=recipient,
            subject=outbox.subject,
            delivery=receipt,
        )
        .first()
        if type(claim_id) is int
        else None
    )
    if claim is None:
        return None
    occurrence = None
    if outbox.occurrence:
        occurrence = (
            TopicOccurrenceReceipt.objects.using(using)
            .filter(
                recipient=recipient,
                occurrence=outbox.occurrence,
                topics=receipt,
            )
            .first()
        )
        if occurrence is None:
            return None
        grant = occurrence.grants.get(str(account.pk))
        if grant != "topics" and not (
            grant == "boards"
            and BoardPostDelivery.objects.using(using)
            .filter(
                activity=activity,
                account=account,
                receipt=receipt,
                occurrence=occurrence,
                item_receipt=claim,
            )
            .exists()
        ):
            return None
    evidence = [
        path
        for path in evidence
        if path.outbox_id == outbox.pk
        and path.claim_id == claim.pk
        and account.pk in path.witness.get("viewers", ())
        and account.pk not in path.suppressed_accounts
    ]
    if not evidence:
        return None
    delivery, created = BoardPostDelivery.objects.using(using).get_or_create(
        activity=activity,
        account=account,
        recipient=recipient,
        event_id=receipt.event_id,
        defaults={
            "receipt": receipt,
            "item_receipt": claim,
            "occurrence": occurrence,
            "source": "topics",
            "fingerprint": receipt.fingerprint,
            "state": state,
            "transferred_at": timezone.now()
            if state == BoardPostDelivery.State.TRANSFERRED
            else None,
            "hint_attempted_at": event.hint_attempted_at,
        },
    )
    if not created:
        if any(
            value is not None
            for value in (
                delivery.acknowledged_at,
                delivery.read_at,
                delivery.cleared_at,
                delivery.resolved_at,
            )
        ):
            return None
        if delivery.occurrence_id not in (None, getattr(occurrence, "pk", None)):
            return None
        delivery.receipt = receipt
        delivery.item_receipt = claim
        delivery.occurrence = occurrence
        delivery.fingerprint = receipt.fingerprint
        delivery.hint_attempted_at = event.hint_attempted_at
        delivery.save(
            using=using,
            update_fields=(
                "receipt",
                "item_receipt",
                "occurrence",
                "fingerprint",
                "hint_attempted_at",
            ),
        )
    if state == BoardPostDelivery.State.ACTIVE:
        if not reactivate_transferred_delivery(delivery, receipt, using=using):
            return None
    else:
        delivery.state = BoardPostDelivery.State.TRANSFERRED
        delivery.transferred_at = timezone.now()
        delivery.save(using=using, update_fields=("state", "transferred_at"))
    BoardPostGrantEvidence.objects.using(using).bulk_create(
        [BoardPostGrantEvidence(delivery=delivery, evidence=path) for path in evidence],
        ignore_conflicts=True,
    )
    return delivery


def _set_occurrence_grant(recipient, outbox, account_id, source, receipt, using):
    """Keep native occurrence visibility aligned with the account's winner."""
    if not outbox.occurrence:
        return
    occurrence, _ = TopicOccurrenceReceipt.objects.using(using).get_or_create(
        recipient=recipient,
        occurrence=outbox.occurrence,
    )
    grants = dict(occurrence.grants or {})
    grants[str(account_id)] = source
    fields = ["grants"]
    occurrence.grants = grants
    if receipt is not None and source in {"topics", "boards"}:
        occurrence.topics = receipt
        fields.append("topics")
    occurrence.save(using=using, update_fields=fields)


def _retain_topic_deliveries(
    activity, account, candidates, using, *, active_key=None, grant_source
):
    """Attach all retained occurrence siblings, leaving only the selected one active."""
    from .models import BoardPostDelivery, Recipient

    grouped = {}
    for character_id, outbox, path, witness, _ in candidates:
        key = (character_id, outbox.pk)
        if key not in grouped:
            grouped[key] = {"outbox": outbox, "paths": [], "witness": witness}
        grouped[key]["paths"].append(path)
    deliveries = {}
    for key, candidate in grouped.items():
        character_id, _ = key
        outbox = candidate["outbox"]
        owner = Recipient.objects.using(using).get(character_id=character_id)
        delivery = _bind_scoped_topic_receipt(
            activity,
            account,
            owner,
            outbox,
            candidate["paths"],
            candidate["witness"],
            using,
            state=(
                BoardPostDelivery.State.ACTIVE
                if key == active_key
                else BoardPostDelivery.State.TRANSFERRED
            ),
        )
        if delivery is None:
            continue
        deliveries[key] = delivery
        _set_occurrence_grant(owner, outbox, account.pk, grant_source, delivery.receipt, using)
    return deliveries


def _native_plot_decision(owner, outbox, account, paths, using, *, topic_eligible, row, adapter):
    """Return one account's native Plot/Topics result without writing state."""
    if not outbox.occurrence:
        return "topics" if topic_eligible else "none"

    occurrence = (
        TopicOccurrenceReceipt.objects.using(using)
        .filter(recipient=owner, occurrence=outbox.occurrence)
        .first()
    )
    grant = occurrence.grants.get(str(account.pk)) if occurrence else None
    if grant == "plots":
        return "plots"
    if grant in {"topics", "boards"}:
        return "topics" if topic_eligible else "none"

    if row is None:
        return "topics" if topic_eligible else "none"
    native = row.State
    if row.state in {native.PENDING, native.INBOX, native.MANAGED_ATTEMPTING}:
        if row.state != native.MANAGED_ATTEMPTING:
            return "defer"
        if row.last_attempt and row.last_attempt > timezone.now() - timedelta(minutes=5):
            return "defer"
    if row.state == native.MANAGED_OFFLINE:
        return "topics" if topic_eligible else "none"
    if row.state == native.SUPPRESSED:
        return "topics" if topic_eligible else "none"
    if row.state in {native.MANAGED_FALLBACK_DELIVERED, native.MANAGED_UNCERTAIN}:
        # A previous native attempt is terminal for the viewers it did not
        # suppress. No account-specific Topic grant is inferred from the
        # shared character receipt.
        if account.pk in row.suppressed_accounts:
            return "topics" if topic_eligible else "none"
        return "terminal"
    if row.state not in {native.MANAGED_PENDING, native.MANAGED_INBOX}:
        return "defer"

    plot_mode = effective_mode(account, "plots")
    if plot_mode == "off" or adapter is None:
        return "topics" if topic_eligible else "none"
    from evennia_plots.integrations.notices import _managed_route, stored_event

    plot_event = stored_event(row)
    if _native_plot_suppressed(paths, plot_event, account.pk):
        return "topics" if topic_eligible else "none"
    token = _managed_route.set((row._state.db, row.character_id, row.event_key))
    try:
        outcome = evaluate(adapter, [plot_event], NoticeContext(account, owner.character))[
            plot_event.event_id
        ]
    finally:
        _managed_route.reset(token)
    if outcome.status == "defer":
        return "defer"
    if outcome.status == "visible" and (
        not topic_eligible
        or plot_mode == "immediate"
        or effective_mode(account, "topics") == "summary"
    ):
        return "plots"
    return "topics" if topic_eligible else "none"


def probe_native_plot_for_account(account, outbox, paths, using):
    """Pure native arbitration for the Board callback's already locked account."""
    if not outbox.occurrence:
        return "topics"
    from django.apps import apps

    if not apps.is_installed("evennia_plots"):
        return "defer" if "plots" in source_registry() else "topics"
    owner = outbox.recipient
    try:
        row, adapter = _plot_route(owner, outbox, using, lock=False)
    except (LookupError, RetryRouting):
        return "defer"
    return _native_plot_decision(
        owner,
        outbox,
        account,
        paths,
        using,
        topic_eligible=True,
        row=row,
        adapter=adapter,
    )


def _compare_native_plot(
    owner,
    outbox,
    accounts,
    topic_account_ids,
    paths,
    using,
    *,
    fresh,
    pending_accounts=(),
):
    """Compare native Plot and Topics eligibility without creating a Topic receipt.

    The account-level decision helper is shared with the Board-side read-only
    probe. This path owns the native Plot write and persists only decisions
    proven for the individual account.
    """
    info = {
        "row": None,
        "plots": set(),
        "topics": set(),
        "deferred": set(pending_accounts),
        "plot_receipt_id": None,
        "fresh": fresh,
        "settled": False,
    }
    if not outbox.occurrence:
        info["topics"] = set(topic_account_ids)
        return info

    from django.apps import apps

    if not apps.is_installed("evennia_plots"):
        if "plots" not in source_registry():
            info["topics"] = set(topic_account_ids)
        else:
            info["deferred"].update(topic_account_ids)
        return info

    try:
        row, adapter = _plot_route(owner, outbox, using)
    except (LookupError, RetryRouting):
        info["deferred"].update(topic_account_ids)
        return info
    info["row"] = row
    if row is None:
        info["topics"] = set(topic_account_ids)
        return info

    native = row.State
    if row.state == native.MANAGED_ATTEMPTING:
        if row.last_attempt and row.last_attempt > timezone.now() - timedelta(minutes=5):
            # The shared decision helper handles exact prior grants first and
            # leaves only unresolved accounts pending.
            pass
        else:
            row.state = native.MANAGED_UNCERTAIN
            row.claim = None
            row.save(update_fields=("state", "claim"))
    existing = (
        DeliveryReceipt.objects.using(using)
        .filter(recipient=owner, source="plots", event_id=outbox.occurrence)
        .first()
    )
    existing_occurrence = (
        TopicOccurrenceReceipt.objects.using(using)
        .filter(recipient=owner, occurrence=outbox.occurrence)
        .first()
    )
    if existing is not None:
        info["plot_receipt_id"] = existing.pk
    elif existing_occurrence is not None:
        info["plot_receipt_id"] = existing_occurrence.plots_id
    if row.state in {native.PENDING, native.INBOX}:
        # Exact occurrence grants can still settle one account independently;
        # accounts without that proof remain deferred by the shared helper.
        for account in accounts:
            if account.pk in pending_accounts:
                continue
            topic_eligible = account.pk in topic_account_ids
            if topic_eligible and effective_mode(account, "topics") == "off":
                topic_eligible = False
            decision = _native_plot_decision(
                owner,
                outbox,
                account,
                paths,
                using,
                topic_eligible=topic_eligible,
                row=row,
                adapter=adapter,
            )
            if decision == "plots":
                info["plots"].add(account.pk)
            elif decision == "topics":
                info["topics"].add(account.pk)
            elif decision == "defer":
                info["deferred"].add(account.pk)
        return info
    for account in accounts:
        if account.pk in pending_accounts:
            continue
        topic_eligible = account.pk in topic_account_ids
        if not topic_eligible and effective_mode(account, "plots") == "off":
            continue
        if topic_eligible and effective_mode(account, "topics") == "off":
            topic_eligible = False
        decision = _native_plot_decision(
            owner,
            outbox,
            account,
            paths,
            using,
            topic_eligible=topic_eligible,
            row=row,
            adapter=adapter,
        )
        if decision == "plots":
            info["plots"].add(account.pk)
        elif decision == "topics":
            info["topics"].add(account.pk)
        elif decision == "defer":
            info["deferred"].add(account.pk)

    if info["plots"]:
        from evennia_plots.integrations.notices import _managed_route, event_for

        plot_event = event_for(row)
        token = _managed_route.set((row._state.db, row.character_id, row.event_key))
        try:
            result = _route_locked(
                owner,
                owner.character,
                source="plots",
                event=plot_event,
                policy_accounts=accounts,
                grants=info["plots"],
                transfer_id=None if info["fresh"] else plot_event.event_id,
            )
        finally:
            _managed_route.reset(token)
        if result.status not in {"retained", "duplicate"} or result.receipt is None:
            info["deferred"].update(info["plots"])
            info["plots"].clear()
        else:
            receipt = DeliveryReceipt.objects.using(using).get(pk=result.receipt)
            info["plot_receipt_id"] = receipt.pk
            suppressions = ViewerSuppression.objects.using(using).filter(receipt=receipt)
            if result.status == "retained":
                # Remember exactly which negative routing entries were caused
                # by a deferred native comparison. Other suppressions are durable.
                suppressions.filter(account_id__in=info["deferred"], reason="route").update(
                    reason="native-deferred"
                )
            else:
                # A duplicate cannot grant a previously suppressed viewer.
                # Only an explicitly deferred comparison can be completed now.
                if receipt.disposition != "retained" or receipt.stored_event_id is None:
                    info["deferred"].update(info["plots"])
                    info["plots"].clear()
                else:
                    suppressions.filter(
                        account_id__in=info["plots"], reason="native-deferred"
                    ).delete()
                    denied = set(
                        suppressions.filter(account_id__in=info["plots"]).values_list(
                            "account_id", flat=True
                        )
                    )
                    info["plots"].difference_update(denied)
                    info["topics"].update(denied & topic_account_ids)
    if existing_occurrence is not None:
        for account_id, source in (existing_occurrence.grants or {}).items():
            if source == "plots":
                info["plots"].add(int(account_id))
                info["topics"].discard(int(account_id))
    return info


def _create_scoped_topic_delivery(
    activity,
    account,
    owner,
    outbox,
    paths,
    witness,
    account_owners,
    using,
    *,
    fresh,
):
    """Create one immutable, exact-account Board-topic receipt after arbitration."""
    from .board_activity import reactivate_transferred_delivery
    from .models import (
        BoardPostDelivery,
        BoardPostGrantEvidence,
        TopicOccurrenceReceipt,
    )
    from .services import _fingerprint, _route_locked

    event_id = f"board-topic-{outbox.pk}-{account.pk}-{owner.character_id}"
    event = NoticeEvent(
        event_id,
        outbox.created_at,
        payload={"claim": None, "group": _group_key(witness.topic), "scope": "board-post-v1"},
    )
    claim, _ = TopicItemReceipt.objects.using(using).get_or_create(
        recipient=owner,
        subject=outbox.subject,
    )
    occurrence = None
    if outbox.occurrence:
        occurrence, _ = TopicOccurrenceReceipt.objects.using(using).get_or_create(
            recipient=owner,
            occurrence=outbox.occurrence,
        )
    TopicEvidence.objects.using(using).filter(pk__in=[path.pk for path in paths]).update(
        claim=claim
    )
    provisional, created = BoardPostDelivery.objects.using(using).get_or_create(
        activity=activity,
        account=account,
        recipient=owner,
        event_id=event_id,
        defaults={
            "item_receipt": claim,
            "occurrence": occurrence,
            "source": "topics",
            "fingerprint": _fingerprint(event),
            "state": BoardPostDelivery.State.ACTIVE,
        },
    )
    BoardPostGrantEvidence.objects.using(using).bulk_create(
        [BoardPostGrantEvidence(delivery=provisional, evidence=path) for path in paths],
        ignore_conflicts=True,
    )
    try:
        with transaction.atomic(using=using):
            result = _route_locked(
                owner,
                owner.character,
                source="topics",
                event=event,
                policy_accounts=account_owners,
                grants={account.pk},
                transfer_id=None if fresh else event_id,
            )
            if result.status == "suppressed":
                if provisional.receipt_id is None:
                    provisional.delete(using=using)
                return None
            if result.status not in {"retained", "duplicate"} or result.receipt is None:
                raise RetryRouting
    except (RetryRouting, OperationalError):
        if provisional.receipt_id is None:
            provisional.delete(using=using)
        raise

    receipt = DeliveryReceipt.objects.using(using).get(pk=result.receipt)
    if receipt.disposition != "retained":
        if provisional.receipt_id is None:
            provisional.delete(using=using)
        return None
    provisional.receipt = receipt
    provisional.fingerprint = receipt.fingerprint
    stored_event = receipt.stored_event if receipt.stored_event_id else None
    provisional.hint_attempted_at = stored_event.hint_attempted_at if stored_event else None
    if not reactivate_transferred_delivery(provisional, receipt, using=using):
        if created:
            provisional.delete(using=using)
        raise RetryRouting
    if provisional.occurrence_id not in (None, getattr(occurrence, "pk", None)):
        raise RetryRouting
    provisional.occurrence = occurrence
    provisional.save(
        using=using,
        update_fields=("receipt", "fingerprint", "hint_attempted_at", "occurrence"),
    )
    if claim.delivery_id is None:
        claim.delivery_id = receipt.pk
        claim.save(using=using, update_fields=("delivery",))
    return provisional, receipt, claim


def _board_archived(board_id, using):
    """Return whether a board is archived. Boards before 0.8.0 can't archive one."""
    from evennia_boards.models import Board

    board = Board._base_manager.using(using).filter(pk=board_id).first()
    return getattr(board, "is_archived", False)


def _dispatch_fresh_board_subject(subject, using, outbox_ids):
    """Arbitrate one exact fresh Board cohort after its producer unit commits."""
    pending = TopicOutbox.objects.using(using)
    try:
        if _dispatch_board_subject(subject, using, fresh_ids=outbox_ids):
            return
    except RetryRouting:
        for outbox_id in sorted(set(outbox_ids)):
            _record_outbox_attempt(pending, outbox_id)
        return
    except Exception:
        logger.exception("Topics Board cohort dispatch failed for %s", subject)
        for outbox_id in sorted(set(outbox_ids)):
            _record_outbox_attempt(pending, outbox_id)
        return
    for outbox_id in sorted(outbox_ids):
        _dispatch(outbox_id, using, fresh=True)


def _dispatch_board_subject(subject, using, *, fresh_ids=(), _reconciled=False):
    """Arbitrate all live Topic paths for one canonical Board post together."""
    from django.apps import apps

    if not apps.is_installed("evennia_boards"):
        return False

    from .board_activity import (
        account_recipient_identities,
        ensure_activity,
        has_unproven_topic_claim,
        integration_ready,
        parse_board_subject,
        record_board_candidate,
        record_topic_candidate,
    )

    if not integration_ready(using):
        return False

    from evennia_boards.models import Post, Subscription, SubscriptionPostHandling
    from evennia_boards.presentation import PolicyContext, _resolve_notice_activity, unread_posts

    from .models import (
        BoardPostActivity,
        BoardPostCandidate,
        BoardPostDelivery,
    )

    pending_topic_evidence = (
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
            activity__current_delivery__source="boards",
            activity__current_delivery__state=BoardPostDelivery.State.ACTIVE,
            activity__current_delivery__hint_attempted_at__isnull=True,
            activity__current_delivery__acknowledged_at__isnull=True,
            activity__current_delivery__read_at__isnull=True,
            activity__current_delivery__cleared_at__isnull=True,
            activity__current_delivery__resolved_at__isnull=True,
        )
    )

    post_fields = parse_board_subject(subject, using=using)
    if post_fields is None:
        return False
    post_id, board_id, author_id, _, anchor = post_fields
    post = Post.objects.using(using).filter(pk=post_id, created_at=anchor).first()
    if post is None:
        return False
    # Held until the board is restored, before any account is locked.
    if _board_archived(board_id, using):
        raise RetryRouting

    subject_activity = BoardPostActivity.objects.using(using).filter(
        post_id=post_id, post_created_at=anchor
    )
    activity_ids = list(subject_activity.values_list("pk", flat=True))
    saved_candidates = list(
        BoardPostCandidate.objects.using(using)
        .filter(activity_id__in=activity_ids)
        .filter(pending_topic_evidence)
        .select_related("recipient", "evidence__outbox")
        .order_by("recipient__character_id", "evidence_id")
    )
    pending_ids = set(
        TopicOutbox.objects.using(using)
        .filter(subject=subject, settled_at__isnull=True)
        .values_list("pk", flat=True)
    )
    outbox_ids = pending_ids | {row.evidence.outbox_id for row in saved_candidates}
    if not outbox_ids:
        return True
    initial_outboxes = list(
        TopicOutbox.objects.using(using)
        .filter(pk__in=outbox_ids)
        .select_related("recipient__character")
    )
    character_ids = {row.recipient.character_id for row in initial_outboxes}
    character_ids.update(row.recipient.character_id for row in saved_candidates)
    membership = _account_map(character_ids, using)
    account_ids = {aid for viewers in membership.values() for aid in viewers}
    active_grants = list(
        BoardPostDelivery.objects.using(using)
        .filter(activity_id__in=activity_ids, state=BoardPostDelivery.State.ACTIVE)
        .select_related("recipient")
    )
    character_ids.update(row.recipient.character_id for row in saved_candidates)
    character_ids.update(
        row.recipient.character_id for row in active_grants if row.recipient.character_id
    )
    account_ids.update(row.account_id for row in saved_candidates)
    account_ids.update(row.account_id for row in active_grants)
    if account_ids and not _reconciled:
        from evennia.accounts.models import AccountDB

        from .board_activity import reconcile_legacy_account

        for account_id in sorted(account_ids):
            account = AccountDB.objects.using(using).filter(pk=account_id).first()
            if account is None:
                continue
            with transaction.atomic(using=using):
                try:
                    locked_account = _lock_account(account_id, using=using)
                except AccountDB.DoesNotExist:
                    continue
                reconcile_legacy_account(
                    locked_account,
                    using=using,
                    for_routing=True,
                )
        return _dispatch_board_subject(
            subject,
            using,
            fresh_ids=fresh_ids,
            _reconciled=True,
        )
    identities = {("account", aid) for aid in account_ids}
    identities.update({("character", cid) for cid in character_ids})
    identities.update(row.recipient.identity for row in active_grants)
    identities = account_recipient_identities(
        account_ids,
        using=using,
        extra_identities=identities,
    )

    deferred_outboxes = set()
    with transaction.atomic(using=using):
        locked_accounts = {aid: _lock_account(aid, using=using) for aid in sorted(account_ids)}
        current_activity_ids = set(
            BoardPostActivity.objects.using(using)
            .filter(post_id=post_id, post_created_at=anchor)
            .values_list("pk", flat=True)
        )
        if not current_activity_ids <= set(activity_ids):
            raise RetryRouting
        expanded_outboxes = set(
            TopicOutbox.objects.using(using)
            .filter(subject=subject, settled_at__isnull=True)
            .values_list("pk", flat=True)
        )
        if not expanded_outboxes <= outbox_ids:
            raise RetryRouting
        current_outboxes = list(
            TopicOutbox.objects.using(using)
            .filter(pk__in=outbox_ids, settled_at__isnull=True)
            .order_by("pk")
        )
        current_candidates = list(
            BoardPostCandidate.objects.using(using)
            .filter(activity_id__in=activity_ids)
            .filter(pending_topic_evidence)
            .select_related("recipient", "evidence__outbox")
            .order_by("recipient__character_id", "evidence_id")
        )
        current_grants = list(
            BoardPostDelivery.objects.using(using)
            .filter(activity_id__in=activity_ids, state=BoardPostDelivery.State.ACTIVE)
            .select_related("recipient")
        )
        rechecked_characters = {row.recipient.character_id for row in current_outboxes}
        rechecked_characters.update(row.recipient.character_id for row in current_candidates)
        rechecked_characters.update(
            row.recipient.character_id for row in current_grants if row.recipient.character_id
        )
        if not rechecked_characters <= character_ids:
            raise RetryRouting
        rechecked_membership = _account_map(rechecked_characters, using)
        required_accounts = {aid for viewers in rechecked_membership.values() for aid in viewers}
        required_accounts.update(row.account_id for row in current_candidates)
        required_accounts.update(row.account_id for row in current_grants)
        if not required_accounts <= locked_accounts.keys():
            raise RetryRouting
        required_identities = {("character", cid) for cid in rechecked_characters}
        required_identities.update({("account", aid) for aid in required_accounts})
        required_identities.update(row.recipient.identity for row in current_grants)
        if not required_identities <= identities:
            raise RetryRouting
        expanded_identities = account_recipient_identities(
            locked_accounts,
            using=using,
        )
        if not expanded_identities <= identities:
            raise RetryRouting
        # Lock every account owner before every character owner. _recipient
        # creates the lock rows atomically when this is the first route.
        owners = {}
        for kind, pk in sorted(
            identities, key=lambda item: (0 if item[0] == "account" else 1, item[1])
        ):
            owners[kind, pk] = _recipient(kind, pk, using=using)

        outboxes = {
            row.pk: row
            for row in TopicOutbox.objects.using(using)
            .filter(pk__in=outbox_ids)
            .select_for_update(of=("self",))
            .select_related("recipient__character")
            .order_by("pk")
        }

        path_by_id = {}
        for outbox in outboxes.values():
            for path in _pending_paths(outbox, using):
                path_by_id[path.pk] = (outbox, path)
        for candidate in current_candidates:
            path = candidate.evidence
            outbox = outboxes.get(path.outbox_id)
            if outbox and _pending_paths(outbox, using, [path]):
                path_by_id[path.pk] = (outbox, path)

        eligible = {}
        deferred_accounts = set()
        deferred_by_outbox = defaultdict(set)
        if getattr(settings, "NOTICES_TOPICS_ENABLED", True) and "topics" in source_registry():
            adapter = source_registry().get("topics")
            for _path_id, (outbox, path) in sorted(path_by_id.items()):
                character_id = outbox.recipient.character_id
                owner = owners.get(("character", character_id))
                if owner is None:
                    continue
                for account_id in sorted(rechecked_membership.get(character_id, ())):
                    account = locked_accounts[account_id]
                    if adapter is None or not adapter.available(
                        NoticeContext(account, owner.character)
                    ):
                        continue
                    if account_id not in path.witness.get("viewers", ()):
                        continue
                    if account_id in path.suppressed_accounts:
                        continue
                    if effective_mode(account, "topics") == "off":
                        continue
                    try:
                        visible = _visible_path(
                            [path],
                            NoticeContext(account, owner.character),
                            using,
                            pending=True,
                        )
                    except RetryRouting:
                        deferred_accounts.add(account_id)
                        deferred_outboxes.add(outbox.pk)
                        deferred_by_outbox[outbox.pk].add(account_id)
                        continue
                    if visible is None:
                        continue
                    if has_unproven_topic_claim(
                        account_id,
                        character_id,
                        outbox.subject,
                        using=using,
                    ):
                        continue
                    if outbox.occurrence:
                        occurrence = (
                            TopicOccurrenceReceipt.objects.using(using)
                            .filter(
                                recipient=owner,
                                occurrence=outbox.occurrence,
                            )
                            .first()
                        )
                        if occurrence is not None:
                            grant = occurrence.grants.get(str(account_id))
                            if grant not in {"topics", "boards"} and (
                                grant is not None or outbox.settled_at is not None
                            ):
                                continue
                        elif outbox.settled_at is not None:
                            # Old settled occurrences need retained native
                            # receipt evidence. Fresh pending occurrences are
                            # compared below, before any Topic receipt exists.
                            receipt = (
                                DeliveryReceipt.objects.using(using)
                                .filter(
                                    recipient=owner,
                                    source="topics",
                                    event_id=f"topic-follow-{outbox.pk}",
                                )
                                .first()
                            )
                            if (
                                receipt is None
                                or receipt.disposition != "retained"
                                or ViewerSuppression.objects.using(using)
                                .filter(receipt=receipt, account_id=account_id)
                                .exists()
                            ):
                                continue
                    eligible.setdefault(account_id, []).append(
                        (character_id, outbox, path, visible[1], visible[0])
                    )

        native_info = {}
        for outbox in outboxes.values():
            if not outbox.occurrence or outbox.settled_at is not None:
                continue
            character_id = outbox.recipient.character_id
            owner = owners[("character", character_id)]
            topic_account_ids = {
                account_id
                for account_id, candidates in eligible.items()
                if any(candidate[1].pk == outbox.pk for candidate in candidates)
            }
            accounts = [
                locked_accounts[aid] for aid in sorted(rechecked_membership.get(character_id, ()))
            ]
            paths = [
                path
                for candidate_outbox, path in path_by_id.values()
                if candidate_outbox.pk == outbox.pk
            ]
            try:
                with transaction.atomic(using=using):
                    info = _compare_native_plot(
                        owner,
                        outbox,
                        accounts,
                        topic_account_ids,
                        paths,
                        using,
                        fresh=outbox.pk in set(fresh_ids) and outbox.last_attempt is None,
                        pending_accounts=deferred_by_outbox[outbox.pk],
                    )
            except (RetryRouting, OperationalError):
                info = {
                    "row": None,
                    "plots": set(),
                    "topics": set(),
                    "deferred": set(topic_account_ids),
                    "plot_receipt_id": None,
                    "fresh": False,
                    "settled": False,
                }
            native_info[outbox.pk] = info
            if info["deferred"]:
                deferred_accounts.update(info["deferred"])
                deferred_outboxes.add(outbox.pk)
            for account_id, candidates in list(eligible.items()):
                eligible[account_id] = [
                    candidate
                    for candidate in candidates
                    if candidate[1].pk != outbox.pk or account_id in info["topics"]
                ]
                if not eligible[account_id]:
                    eligible.pop(account_id)

        occurrence_grants = defaultdict(dict)
        for outbox_id, info in native_info.items():
            for account_id in info["plots"]:
                occurrence_grants[outbox_id][account_id] = "plots"

        def remember_occurrence(account_id, candidates, source):
            for candidate in candidates:
                outbox = candidate[1]
                if outbox.occurrence:
                    occurrence_grants[outbox.pk][account_id] = source

        BActivity = BoardPostActivity
        for account_id in sorted(set(eligible) | deferred_accounts):
            account = locked_accounts[account_id]
            candidates = sorted(
                eligible.get(account_id, ()),
                key=lambda item: (item[0], item[1].pk, item[2].pk),
            )
            if deferred_accounts and account_id in deferred_accounts:
                continue
            own_ids = {
                character.pk for character in account.characters.all() if character and character.pk
            }
            if author_id in own_ids:
                continue

            read_context = PolicyContext(account)
            if not unread_posts(
                account,
                [post],
                context=read_context,
                persist_hidden=False,
                account_locked=True,
            ):
                if read_context.hidden_ids:
                    read_context.persist_hidden(account_locked=True, recipients_locked=True)
                _resolve_notice_activity(
                    account,
                    post_ids={post_id},
                    using=using,
                    reconcile=False,
                    recipients_locked=True,
                )
                current_sub = (
                    Subscription.objects.using(using)
                    .filter(account_id=account_id, board_id=board_id)
                    .first()
                )
                if current_sub:
                    SubscriptionPostHandling.objects.using(using).get_or_create(
                        subscription=current_sub,
                        post_id=post_id,
                        post_created_at=anchor,
                        defaults={"reason": SubscriptionPostHandling.Reason.READ},
                    )
                continue

            activity = ensure_activity(account, post_fields, using=using)
            if activity is None:
                continue
            if activity.state in {
                BActivity.State.RESOLVED,
                BActivity.State.ACKNOWLEDGED,
                BActivity.State.SETTLED,
            }:
                continue
            if activity.hint_attempted_at is not None:
                remember_occurrence(account_id, candidates, activity.current_source)
                continue

            from evennia_boards.notices import eligible_subscription_event_locked

            board_candidate = None
            try:
                board_candidate = eligible_subscription_event_locked(
                    account,
                    post_fields,
                    subscription_id=activity.board_subscription_id,
                    subscription_created_at=activity.board_subscription_created_at,
                )
            except Exception:
                deferred_accounts.add(account_id)
                for _, outbox, _, _, _ in candidates:
                    deferred_outboxes.add(outbox.pk)
                continue
            for character_id, _, path, _, _ in candidates:
                owner = owners[("character", character_id)]
                record_topic_candidate(activity, account, owner, path, using=using)
            if board_candidate:
                subscription, board_event = board_candidate
                activity = record_board_candidate(account, subscription, post_fields, using=using)

            if not candidates:
                continue
            character_id, outbox, _selected_path, selected_witness, _ = candidates[0]
            topic_mode = effective_mode(account, "topics")
            board_mode = effective_mode(account, "boards")
            board_active = (
                activity.current_source == "boards"
                and activity.current_delivery_id is not None
                and activity.current_delivery.state == BoardPostDelivery.State.ACTIVE
            )
            topic_active = (
                activity.current_source == "topics"
                and activity.current_delivery_id is not None
                and activity.current_delivery.state == BoardPostDelivery.State.ACTIVE
            )
            topic_wins = not board_candidate or (
                topic_mode == "immediate" and board_mode == "summary"
            )

            if board_candidate and not topic_wins:
                remember_occurrence(account_id, candidates, "boards")
                if not board_active:
                    if activity.hint_attempted_at is not None:
                        _retain_topic_deliveries(
                            activity,
                            account,
                            candidates,
                            using,
                            grant_source="topics",
                        )
                        BoardPostCandidate.objects.using(using).filter(
                            activity=activity,
                            account_id=account_id,
                        ).update(settled_at=timezone.now(), settled_reason="topics")
                        SubscriptionPostHandling.objects.using(using).get_or_create(
                            subscription_id=board_candidate[0].pk,
                            post_id=post_id,
                            post_created_at=anchor,
                            defaults={"reason": SubscriptionPostHandling.Reason.TOPICS},
                        )
                        continue
                    if activity.current_source == "topics" and activity.current_delivery_id:
                        # A prior Topics win may already have advanced the
                        # Boards discovery cursor. Transfer the same durable
                        # Board receipt back now that current preferences make
                        # Boards the winner; waiting for the catch-up callback
                        # would leave the transfer stranded behind its marker.
                        from .board_activity import route_board_post

                        result = route_board_post(
                            account,
                            board_candidate[0],
                            post_fields,
                            board_event,
                            fresh=False,
                            using=using,
                        )
                        if result and result.status in {"retained", "duplicate", "settled"}:
                            BoardPostCandidate.objects.using(using).filter(
                                activity=activity,
                                account_id=account_id,
                            ).update(settled_at=timezone.now(), settled_reason="boards")
                            continue
                        deferred_outboxes.update(row[1].pk for row in candidates)
                        deferred_accounts.add(account_id)
                        continue
                    # Let the normal Boards post callback own fresh/immediate
                    # timing. The positive Topic outboxes stay pending.
                    for _, candidate_outbox, _, _, _ in candidates:
                        deferred_outboxes.add(candidate_outbox.pk)
                    continue
                _retain_topic_deliveries(
                    activity,
                    account,
                    candidates,
                    using,
                    grant_source="boards",
                )
                BoardPostCandidate.objects.using(using).filter(
                    activity=activity,
                    account_id=account_id,
                ).update(settled_at=timezone.now(), settled_reason="boards")
                SubscriptionPostHandling.objects.using(using).get_or_create(
                    subscription_id=board_candidate[0].pk,
                    post_id=post_id,
                    post_created_at=anchor,
                    defaults={"reason": SubscriptionPostHandling.Reason.BOARDS},
                )
                continue

            if topic_active:
                remember_occurrence(account_id, candidates, "topics")
                current_event_id = activity.current_delivery.event_id
                active_key = next(
                    (
                        (candidate_character, candidate_outbox.pk)
                        for candidate_character, candidate_outbox, _, _, _ in candidates
                        if current_event_id == f"topic-follow-{candidate_outbox.pk}"
                        or current_event_id.startswith(
                            f"board-topic-{candidate_outbox.pk}-{account_id}-"
                        )
                    ),
                    None,
                )
                selected_key = (candidates[0][0], candidates[0][1].pk)
                if active_key == selected_key:
                    _retain_topic_deliveries(
                        activity,
                        account,
                        candidates,
                        using,
                        active_key=active_key,
                        grant_source="topics",
                    )
                    BoardPostCandidate.objects.using(using).filter(
                        activity=activity,
                        account_id=account_id,
                    ).update(settled_at=timezone.now(), settled_reason="topics")
                    if board_candidate:
                        SubscriptionPostHandling.objects.using(using).get_or_create(
                            subscription_id=board_candidate[0].pk,
                            post_id=post_id,
                            post_created_at=anchor,
                            defaults={"reason": SubscriptionPostHandling.Reason.TOPICS},
                        )
                    continue

            if topic_mode == "off":
                continue
            current_owner = owners[("character", character_id)]
            selected_paths = [
                path
                for candidate_character, candidate_outbox, path, _, _ in candidates
                if candidate_character == character_id and candidate_outbox.pk == outbox.pk
            ]
            provisional = _bind_scoped_topic_receipt(
                activity,
                account,
                current_owner,
                outbox,
                selected_paths,
                selected_witness,
                using,
                state=BoardPostDelivery.State.ACTIVE,
            )
            if provisional is not None and provisional.receipt_id is not None:
                receipt = provisional.receipt
                claim = provisional.item_receipt
            else:
                provisional = None
            if provisional is None:
                account_owners = [
                    locked_accounts[aid]
                    for aid in sorted(rechecked_membership.get(character_id, ()))
                ]
                try:
                    routed = _create_scoped_topic_delivery(
                        activity,
                        account,
                        current_owner,
                        outbox,
                        selected_paths,
                        selected_witness,
                        account_owners,
                        using,
                        fresh=native_info.get(outbox.pk, {}).get(
                            "fresh", outbox.pk in set(fresh_ids) and outbox.last_attempt is None
                        ),
                    )
                except (RetryRouting, OperationalError):
                    deferred_accounts.add(account_id)
                    deferred_outboxes.update(row[1].pk for row in candidates)
                    continue
                if routed is None:
                    continue
                provisional, receipt, claim = routed
            old_delivery = activity.current_delivery
            if old_delivery and old_delivery.pk != provisional.pk:
                from .board_activity import transfer_delivery

                transfer_delivery(old_delivery, using=using)
            activity.current_source = "topics"
            activity.current_delivery = provisional
            activity.delivery_mode = topic_mode
            activity.hint_attempted_at = provisional.hint_attempted_at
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
            remember_occurrence(account_id, candidates, "topics")
            if claim and claim.delivery_id is None:
                claim.delivery_id = receipt.pk
                claim.save(using=using, update_fields=("delivery",))
            BoardPostCandidate.objects.using(using).filter(
                activity=activity,
                account_id=account_id,
            ).update(settled_at=timezone.now(), settled_reason="topics")
            if board_candidate:
                SubscriptionPostHandling.objects.using(using).get_or_create(
                    subscription_id=board_candidate[0].pk,
                    post_id=post_id,
                    post_created_at=anchor,
                    defaults={"reason": SubscriptionPostHandling.Reason.TOPICS},
                )

        for outbox_id in sorted(native_info.keys() | occurrence_grants.keys()):
            info = native_info.get(outbox_id, {"row": None, "plot_receipt_id": None})
            # A completed negative native decision is durable too. In
            # particular, do not leave a managed-pending Plot row available
            # for standalone retry after its Topic work has been consumed.
            if (
                not occurrence_grants.get(outbox_id)
                and info["plot_receipt_id"] is None
                and (info["row"] is None or outbox_id in deferred_outboxes)
            ):
                continue
            outbox = outboxes[outbox_id]
            owner = owners[("character", outbox.recipient.character_id)]
            occurrence, _ = TopicOccurrenceReceipt.objects.using(using).get_or_create(
                recipient=owner,
                occurrence=outbox.occurrence,
            )
            grants = dict(occurrence.grants or {})
            grants.update(
                {
                    str(account_id): source
                    for account_id, source in occurrence_grants.get(outbox_id, {}).items()
                }
            )
            occurrence.grants = grants
            fields = ["grants"]
            if info["plot_receipt_id"] is not None:
                occurrence.plots_id = info["plot_receipt_id"]
                fields.append("plots")
            occurrence.save(using=using, update_fields=fields)
            if info["row"] is not None and info["row"].state == info["row"].State.MANAGED_PENDING:
                info["row"].state = (
                    info["row"].State.MANAGED_PENDING
                    if info["deferred"] or outbox_id in deferred_outboxes
                    else info["row"].State.MANAGED_INBOX
                    if info["plot_receipt_id"] is not None
                    else info["row"].State.SUPPRESSED
                )
                if info["row"].state != info["row"].State.MANAGED_PENDING:
                    info["row"].claim = None
                    info["row"].save(update_fields=("state", "claim"))

        # Again, for an archive that committed since. This undoes the whole dispatch.
        if _board_archived(board_id, using):
            raise RetryRouting

        settled_at = timezone.now()
        TopicOutbox.objects.using(using).filter(
            pk__in=outbox_ids - deferred_outboxes,
            settled_at__isnull=True,
        ).update(settled_at=settled_at)
        if deferred_outboxes:
            TopicOutbox.objects.using(using).filter(
                pk__in=deferred_outboxes,
                settled_at__isnull=True,
            ).update(last_attempt=settled_at)
    return True


def _dispatch(pk, using, *, fresh=False):
    pending = TopicOutbox.objects.using(using)
    try:
        seed = (
            pending.filter(pk=pk, settled_at__isnull=True)
            .values("recipient__character_id", "subject", "occurrence")
            .first()
        )
        if not seed:
            return
        if (
            isinstance(seed["subject"], str)
            and seed["subject"].startswith("evennia_boards.post:")
            and _dispatch_board_subject(seed["subject"], using, fresh_ids={pk} if fresh else set())
        ):
            return
        character_id = seed["recipient__character_id"]
        ids = _account_map({character_id}, using).get(character_id, set())
        with transaction.atomic(using=using):
            locked = {aid: _lock_account(aid, using=using) for aid in sorted(ids)}
            current = _account_map({character_id}, using).get(character_id, set())
            if not current <= ids:
                raise RetryRouting
            owner = _recipient("character", character_id, using=using)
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


def _plot_route(owner, outbox, using, *, lock=True):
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
    rows = model.objects.using(using).filter(
        character_id=owner.character_id,
        event_key=outbox.occurrence,
    )
    if lock:
        rows = rows.select_for_update()
    row = rows.first()
    return row, configured


def _topic_result(owner, outbox, accounts, eligible, paths, using, *, fresh):
    claim = TopicItemReceipt.objects.using(using).create(recipient=owner, subject=outbox.subject)
    TopicEvidence.objects.using(using).filter(pk__in=[p.pk for p in paths]).update(claim=claim)
    event = NoticeEvent(
        f"topic-follow-{outbox.pk}",
        outbox.created_at,
        payload={"claim": claim.pk, "group": _group_key(min(eligible.values()))},
    )
    token = _legacy_board_route.set((using, outbox.pk, claim.pk, frozenset(eligible)))
    try:
        result = _route_locked(
            owner,
            owner.character,
            source="topics",
            event=event,
            policy_accounts=accounts,
            grants=set(eligible),
            transfer_id=None if fresh else event.event_id,
        )
    finally:
        _legacy_board_route.reset(token)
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
            receipt_id = _topic_result(owner, outbox, accounts, eligible, paths, using, fresh=fresh)
            if outbox.occurrence:
                TopicOccurrenceReceipt.objects.using(using).get_or_create(
                    recipient=owner,
                    occurrence=outbox.occurrence,
                    defaults={
                        "topics_id": receipt_id,
                        "grants": {str(account_id): "topics" for account_id in eligible},
                    },
                )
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


def _reversible_candidate_remains(outbox, using):
    """Check whether an unattempted saved path can still win arbitration."""
    if not getattr(settings, "NOTICES_TOPICS_ENABLED", True):
        return False
    adapter = source_registry().get("topics")
    if adapter is None:
        return False
    from .models import BoardPostActivity, BoardPostCandidate, BoardPostDelivery

    for candidate in (
        BoardPostCandidate.objects.using(using)
        .filter(
            evidence__outbox=outbox,
            activity__state=BoardPostActivity.State.ACTIVE,
            activity__hint_attempted_at__isnull=True,
            activity__current_delivery__state=BoardPostDelivery.State.ACTIVE,
            activity__current_delivery__hint_attempted_at__isnull=True,
            activity__current_delivery__acknowledged_at__isnull=True,
            activity__current_delivery__read_at__isnull=True,
            activity__current_delivery__cleared_at__isnull=True,
            activity__current_delivery__resolved_at__isnull=True,
        )
        .select_related("account", "recipient__character", "evidence")
        .order_by("pk")
    ):
        account = candidate.account
        character = candidate.recipient.character
        if not character or account.pk not in _account_map({character.pk}, using).get(
            character.pk, set()
        ):
            continue
        if effective_mode(account, "topics") == "off":
            continue
        paths = _pending_paths(outbox, using, [candidate.evidence])
        if not paths:
            continue
        context = NoticeContext(account, character)
        try:
            if not adapter.available(context):
                continue
            if (
                _visible_path(
                    paths,
                    context,
                    using,
                    pending=True,
                    witnessed_account=account.pk,
                )
                is not None
            ):
                return True
        except RetryRouting:
            return True
    return False


def prune_evidence(cutoff):
    """Remove old source attestations after retained grants no longer need them.

    Every path attachment is made while holding its character Recipient lock.
    Pruning takes only that lock, then rechecks all references before deleting
    the outbox; it never takes an account lock after a recipient lock.
    """
    if not storage_ready(DEFAULT_DB_ALIAS):
        return
    from .board_activity import storage_ready as activity_ready
    from .models import BoardPostCandidate, BoardPostGrantEvidence, Recipient

    using = DEFAULT_DB_ALIAS
    has_activity = activity_ready(using)
    recipient_ids = (
        TopicOutbox.objects.using(using)
        .filter(settled_at__lte=cutoff)
        .order_by("recipient_id")
        .values_list("recipient_id", flat=True)
        .distinct()
    )
    for recipient_id in recipient_ids.iterator(chunk_size=100):
        last_pk = 0
        while True:
            outbox_ids = list(
                TopicOutbox.objects.using(using)
                .filter(recipient_id=recipient_id, settled_at__lte=cutoff, pk__gt=last_pk)
                .order_by("pk")
                .values_list("pk", flat=True)[:100]
            )
            if not outbox_ids:
                break
            last_pk = outbox_ids[-1]
            with transaction.atomic(using=using):
                recipients = Recipient.objects.using(using)
                if not recipients.filter(pk=recipient_id).update(revision=F("revision")):
                    continue
                owner = recipients.select_for_update().get(pk=recipient_id)
                for outbox_id in outbox_ids:
                    outbox = (
                        TopicOutbox.objects.using(using)
                        .select_for_update()
                        .filter(pk=outbox_id, recipient=owner, settled_at__lte=cutoff)
                        .first()
                    )
                    if outbox is None:
                        continue
                    retained_legacy_claim = (
                        TopicEvidence.objects.using(using)
                        .filter(
                            outbox=outbox,
                            claim__delivery__stored_event__isnull=False,
                        )
                        .exists()
                    )
                    pending_contender = retained_grant = False
                    if has_activity:
                        pending_contender = BoardPostCandidate.objects.using(using).filter(
                            evidence__outbox=outbox,
                            settled_at__isnull=True,
                        ).exists() or _reversible_candidate_remains(outbox, using)
                        retained_grant = (
                            BoardPostGrantEvidence.objects.using(using)
                            .filter(
                                evidence__outbox=outbox,
                            )
                            .filter(
                                Q(delivery__receipt__stored_event__isnull=False)
                                | Q(
                                    delivery__state="active",
                                    delivery__receipt__isnull=True,
                                )
                            )
                            .exists()
                        )
                    if not (retained_legacy_claim or pending_contender or retained_grant):
                        outbox.delete(using=using)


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
    from .board_activity import storage_ready as activity_ready
    from .models import BoardPostCandidate, BoardPostGrantEvidence

    selected = Q(outbox__settled_at__isnull=True) | Q(claim__isnull=False)
    if activity_ready(using):
        associated_paths = (
            BoardPostCandidate.objects.using(using)
            .filter(recipient=recipient)
            .values("evidence_id")
        )
        granted_paths = (
            BoardPostGrantEvidence.objects.using(using)
            .filter(delivery__recipient=recipient)
            .values("evidence_id")
        )
        selected |= Q(pk__in=associated_paths) | Q(pk__in=granted_paths)
    cache = {}
    for path in (
        TopicEvidence.objects.using(using)
        .select_for_update(of=("self",))
        .filter(outbox__recipient=recipient)
        .filter(selected)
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
    managed = {
        pk: receipt
        for receipt in TopicOccurrenceReceipt.objects.using(using)
        .filter(Q(plots__stored_event_id__in=ids) | Q(topics__stored_event_id__in=ids))
        .select_related("plots", "topics")
        for side in (receipt.plots, receipt.topics)
        if side and (pk := side.stored_event_id) in ids
    }
    from .board_activity import storage_ready as activity_ready

    if not activity_ready(using):
        return managed
    from .models import BoardPostDelivery

    for delivery in (
        BoardPostDelivery.objects.using(using)
        .filter(
            source="topics",
            occurrence__isnull=False,
            receipt__stored_event_id__in=ids,
        )
        .select_related("occurrence", "receipt")
    ):
        managed[delivery.receipt.stored_event_id] = delivery.occurrence
    return managed


def sibling_rows(rows):
    return {
        side.stored_event_id
        for receipt in managed_rows(rows).values()
        for side in (receipt.plots, receipt.topics)
        if side and side.stored_event_id
    }
