# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Shared tag evidence operations used by the three owning source adapters."""

from typing import ClassVar

from .notices import ActorRef
from .topic_writers import catalog_names, guard_save, guard_tags
from .topics import (
    Evidence,
    TopicProviderUnavailable,
    has_automated_origin,
    make_topic,
    register_provider,
    subject_for,
)


class TagTopicProvider:
    major_filter: ClassVar = {}
    watched = ()
    author_field = ""
    allow_automation = False

    def __init__(self, model):
        self.model = model
        self.tag_model = model._meta.get_field("tags").remote_field.model
        self.provider_key = model._meta.label_lower
        self.links = []

    def register(self):
        register_provider(self.model, self)
        guard_save(self.model, self.capture, fields=self.watched)
        guard_save(
            self.tag_model,
            lambda using, ids: self.capture(
                using, self.items(using).filter(tags__in=ids).values_list("pk", flat=True)
            ),
            fields=("is_major",),
        )
        guard_tags(self.model, self)

    def items(self, using):
        return self.model._default_manager.using(using)

    def catalog(self, sender, using, **kwargs):
        names = (
            self.tag_model.objects.using(using)
            .filter(**self.major_filter)
            .values_list("name", flat=True)
        )
        return {self.provider_key: list(catalog_names("tag", names))}

    def tag_relation(self, using, pk, reverse):
        ids = self.items(using).filter(tags=pk).values_list("pk", flat=True) if reverse else (pk,)
        return self.capture(using, ids)

    def capture(self, using, ids):
        ids = tuple(ids)
        for link in self.links:
            yield from link.parent_paths(using, ids)
        for item in self.items(using).filter(pk__in=ids):
            author = getattr(item, f"{self.author_field}_id")
            automation = not author and self.allow_automation and has_automated_origin(item, using)
            if not author and not automation:
                continue
            for tag in item.tags.using(using).filter(**self.major_filter):
                try:
                    topic = make_topic("tag", tag.name).key
                except ValueError:
                    continue
                yield Evidence(
                    self.provider_key,
                    topic,
                    subject_for(item),
                    (item.pk, tag.pk),
                    (ActorRef("character", author),) if author else (),
                    automation,
                )

    def resolve(self, sender, evidence, context, using, **kwargs):
        item_id, tag_id = evidence.refs
        item = self.items(using).filter(pk=item_id).first()
        if item is None or subject_for(item) != evidence.subject:
            return None
        author = getattr(item, f"{self.author_field}_id")
        if author:
            if evidence.actors != (ActorRef("character", author),):
                return None
        elif not (
            evidence.automation and self.allow_automation and has_automated_origin(item, using)
        ):
            return None
        tag = item.tags.using(using).filter(pk=tag_id, **self.major_filter).first()
        if tag is None or make_topic("tag", tag.name).key != evidence.topic:
            return None
        return self.render_item(item, context)


class LinkedTopicProvider:
    """A direct edge from one tagged parent to a separately owned subject."""

    def __init__(self, parent, bridge, parent_field, subject_model, subject_field, *, enabled=None):
        self.parent = parent
        self.bridge = bridge
        self.parent_field = parent_field
        self.subject_model = subject_model
        self.subject_field = subject_field
        self.enabled = enabled
        self.key = bridge._meta.label_lower
        self.parent_model = parent.model
        self.model = subject_model()

    def register(self, *, bridge_guard=None):
        from .topics import resolve_evidence, subject_transitions

        if self.model is None:
            return
        resolve_evidence.connect(
            self.resolve,
            sender=self.bridge,
            dispatch_uid=f"topics.resolve.{self.key}",
            weak=False,
        )
        subject_transitions.connect(
            self.subject_paths,
            sender=self.model,
            dispatch_uid=f"topics.subject.{self.key}",
            weak=False,
        )
        self.parent.links.append(self)
        guard_save(self.bridge, self.capture_links, guard=bridge_guard)

    def capture_links(self, using, ids):
        return self._paths(self.bridge.objects.using(using).filter(pk__in=ids), using)

    def parent_paths(self, using, ids):
        return self._paths(
            self.bridge.objects.using(using).filter(**{f"{self.parent_field}__in": ids}),
            using,
        )

    def subject_paths(self, sender, using, ids, **kwargs):
        return list(
            self._paths(
                self.bridge.objects.using(using).filter(**{f"{self.subject_field}__in": ids}),
                using,
            )
        )

    def _paths(self, links, using):
        if (
            self.enabled is not None and not self.enabled()
        ) or self.subject_model() is not self.model:
            return
        for link in links:
            parent_id = getattr(link, self.parent_field)
            item_id = getattr(link, self.subject_field)
            parent = self.parent.items(using).filter(pk=parent_id).first()
            item = self.model._default_manager.using(using).filter(pk=item_id).first()
            if parent is None or item is None:
                continue
            if not subject_exists(item):
                continue
            parent_actor = getattr(parent, f"{self.parent.author_field}_id")
            subject_actors = subject_authors(item)
            if subject_actors is None:
                continue
            if not parent_actor and not (
                self.parent.allow_automation and has_automated_origin(parent, using)
            ):
                continue
            if not link.created_by_id and not has_automated_origin(link, using):
                continue
            actors = tuple(
                ActorRef("character", pk)
                for pk in sorted({parent_actor, link.created_by_id, *subject_actors} - {None})
            )
            for tag in parent.tags.using(using).filter(**self.parent.major_filter):
                try:
                    topic = make_topic("tag", tag.name).key
                except ValueError:
                    continue
                yield Evidence(
                    self.key,
                    topic,
                    subject_for(item),
                    (link.pk, parent.pk, item.pk, tag.pk),
                    actors,
                    not actors,
                    (
                        link.created_at.isoformat(),
                        parent._meta.label_lower,
                        parent.created_at.isoformat(),
                        str(parent_actor),
                        str(link.created_by_id),
                        *(str(pk) for pk in subject_actors),
                    ),
                )

    def resolve(self, sender, evidence, context, using, **kwargs):
        from .topics import subject_display

        link_id, parent_id, item_id, _ = evidence.refs
        links = self.bridge.objects.using(using).filter(
            pk=link_id, **{self.parent_field: parent_id, self.subject_field: item_id}
        )
        if self.subject_model() is not self.model:
            raise TopicProviderUnavailable(self.key)
        if evidence not in self._paths(links, using):
            return None
        item = self.model._default_manager.using(using).get(pk=item_id)
        results = subject_display.send(sender=self.model, instance=item, context=context)
        return results[0][1] if len(results) == 1 else None


def subject_exists(item):
    return not item.is_archived


def subject_authors(item):
    if item._meta.model_name == "scene":
        return (item.creator_id,) if item.creator_id else None
    if item._meta.model_name == "post":
        if item.author_id:
            return (
                (item.author_id, item.parent_post.author_id)
                if item.parent_post_id and item.parent_post.author_id
                else (item.author_id,)
            )
        if item.is_system_post:
            return ()
    return None


def partner_model(setting, default, model_name):
    from django.apps import apps
    from django.conf import settings

    label = getattr(settings, setting, default)
    try:
        model = apps.get_model(label, model_name)
    except LookupError:
        return None
    # Standard projections are deliberately scoped to the model they attest.
    if model._meta.app_config.name != default:
        return None
    return model
