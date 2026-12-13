# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Optional catalog and transactional producer capability for private follows."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from unicodedata import category, normalize

from django.dispatch import Signal

from .collect import collect_dicts

catalog_topics = Signal()
topic_backend = Signal()
subject_transitions = Signal()
subject_display = Signal()


@dataclass(frozen=True, order=True)
class TopicKey:
    namespace: str
    name: str


@dataclass(frozen=True)
class Topic:
    key: TopicKey
    label: str


def make_topic(namespace, name):
    """Normalize a public name while preserving its spelling for display."""
    if namespace not in {"tag", "region"} or not isinstance(name, str):
        raise ValueError("Give a valid topic name.")
    label = normalize("NFC", name.strip())
    key = normalize("NFC", label.casefold())
    if not key or len(key) > 512 or any(category(char).startswith("C") for char in label):
        raise ValueError("Give a valid topic name.")
    return Topic(TopicKey(namespace, key), label)


def parse_topic(argument):
    prefix, separator, remainder = argument.strip().partition("/")
    if separator and prefix.casefold() in {"tag", "region"}:
        return make_topic(prefix.casefold(), remainder)
    return make_topic("tag", argument)


def topic_address(topic):
    label = topic.label
    if topic.key.namespace == "region":
        return f"region/{label}"
    if label.startswith("/") or label.partition("/")[0].casefold() in {"tag", "region"}:
        return f"tag/{label}"
    return label


def topic_command(topic):
    """Return an action target only when it can be encoded literally in MXP."""
    address = topic_address(topic)
    if address.startswith("/") or any(char in address for char in "|<>&\"'\\;"):
        return None
    return f"+follow {address}"


def catalog(using="default"):
    """Collect public labels without exposing any subscription or source item."""
    result = {}
    for topics in collect_dicts(catalog_topics, sender=Topic, using=using).values():
        for topic in topics:
            if topic.key not in result or topic.label < result[topic.key].label:
                result[topic.key] = topic
    return result


def backend(using):
    """Call the configured backend strictly, distinguishing failure from absence."""
    providers = [
        provider
        for _, provider in topic_backend.send(sender=Topic, using=using)
        if provider is not None
    ]
    if len(providers) > 1:
        raise ValueError("Several applications provide Topic follow storage.")
    return providers[0] if providers else None


def producer_unit(using):
    provider = backend(using)
    return provider.unit(using) if provider else nullcontext()


@dataclass(frozen=True, order=True)
class Subject:
    model: str
    pk: int
    anchor: str


@dataclass(frozen=True)
class Evidence:
    provider: str
    topic: TopicKey
    subject: Subject
    refs: tuple[int, ...]
    actors: tuple
    automation: bool = False
    anchors: tuple[str, ...] = ()


def subject_for(instance):
    """Identify one eligible item across all producers that know about it."""
    return Subject(instance._meta.label_lower, instance.pk, instance.created_at.isoformat())


def register_provider(model, provider):
    catalog_topics.connect(
        provider.catalog, sender=Topic, dispatch_uid=f"topics.catalog.{model._meta.label_lower}"
    )
    resolve_evidence.connect(
        provider.resolve, sender=model, dispatch_uid=f"topics.resolve.{model._meta.label_lower}"
    )


resolve_evidence = Signal()


class TopicProviderUnavailable(LookupError):
    """The saved provider binding is unresolved; keep pending work available."""


def project_evidence(evidence, context, using):
    from django.apps import apps

    try:
        model = apps.get_model(evidence.provider)
    except LookupError as exc:
        raise TopicProviderUnavailable(evidence.provider) from exc
    results = resolve_evidence.send(sender=model, evidence=evidence, context=context, using=using)
    if len(results) != 1:
        raise TopicProviderUnavailable(evidence.provider)
    return results[0][1]


def native_stage(characters, callback, using):
    """Buffer a source callback for the single combined account lock acquisition."""
    provider = backend(using)
    return bool(provider and provider.native_stage(characters, callback, using))


managed_projection = Signal()
managed_ignore_snapshot = Signal()


def managed_view(recipient_id, event_id, account_id, using):
    """Ask the current Inbox to verify a managed Plot route's exact winner."""
    results = managed_projection.send(
        sender=Topic,
        recipient_id=recipient_id,
        event_id=event_id,
        account_id=account_id,
        using=using,
    )
    return results[0][1] if len(results) == 1 else None


_topic_actor = ContextVar("topic_actor", default=None)


@contextmanager
def topic_actor(actor):
    """Carry the exact actor through a compound source mutation."""
    if actor is None:
        yield
        return
    from evennia.accounts.models import AccountDB
    from evennia.objects.models import ObjectDB

    from .notices import ActorRef

    if isinstance(actor, AccountDB):
        ref = ActorRef("account", actor.pk)
    elif isinstance(actor, ObjectDB):
        ref = ActorRef("character", actor.pk)
    else:
        raise ValueError("A Topic mutation actor must be a character or account.")
    token = _topic_actor.set(ref)
    try:
        yield
    finally:
        _topic_actor.reset(token)


def mutation_actor():
    return _topic_actor.get()


_automated_models = ContextVar("topic_automated_models", default=frozenset())


@contextmanager
def topic_automation(model, enabled=True):
    if not enabled:
        yield
        return
    token = _automated_models.set(_automated_models.get() | {model})
    try:
        yield
    finally:
        _automated_models.reset(token)


def record_automated_origin(instance, using):
    if type(instance) in _automated_models.get() and (provider := backend(using)):
        provider.record_origin(subject_for(instance), using)


def has_automated_origin(instance, using):
    provider = backend(using)
    return bool(provider and provider.has_origin(subject_for(instance), using))


@contextmanager
def topic_write(model, actor=None):
    """Reserve ingress before an interactive writer reads permissions or targets."""
    from django.db import router

    using = router.db_for_write(model)
    provider = backend(using)
    if provider is None:
        yield using
        return
    with provider.unit(using), topic_actor(actor):
        yield using
