# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Shared tag evidence operations used by the three owning source adapters."""

from typing import ClassVar

from .notices import ActorRef
from .topic_schema import topic_models_colocated
from .topic_writers import catalog_names, changed_name, guard_save, guard_tags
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
        field = model._meta.get_field("tags")
        self.tag_model = field.remote_field.model
        self.through = field.remote_field.through
        self.item_field = field.m2m_field_name()
        self.tag_field = field.m2m_reverse_field_name()
        self.provider_key = model._meta.label_lower
        self.links = []

    def register(self):
        register_provider(self.model, self)
        guard_save(self.model, self.capture, fields=self.watched)
        skip_tag_rename = changed_name
        if "is_major" in self.major_filter:

            def skip_tag_rename(instance, using, kwargs):
                return changed_name(
                    instance,
                    using,
                    kwargs,
                    qualification_field="is_major",
                )

        guard_save(
            self.tag_model,
            lambda using, ids: self.capture(
                using, self.items(using).filter(tags__in=ids).values_list("pk", flat=True)
            ),
            fields=("is_major",),
            skip_capture=skip_tag_rename,
        )
        guard_tags(self.model, self)

    def available(self, using):
        return topic_models_colocated(using, self.model, self.tag_model, self.through)

    def tags(self, item, using):
        memberships = (
            self.through.objects.using(using)
            .filter(
                **{f"{self.item_field}_id": item.pk},
                **{
                    f"{self.tag_field}__{field}": value
                    for field, value in self.major_filter.items()
                },
            )
            .select_related(self.tag_field)
        )
        for membership in memberships:
            tag = getattr(membership, self.tag_field)
            try:
                topic = make_topic("tag", tag.name).key
            except ValueError:
                continue
            created = getattr(tag, "created_at", None)
            yield topic, tag.pk, (str(membership.pk), created.isoformat() if created else "")

    def items(self, using):
        return self.model._default_manager.using(using)

    def catalog(self, sender, using, **kwargs):
        if not self.available(using):
            return {self.provider_key: []}
        names = (
            self.tag_model.objects.using(using)
            .filter(**self.major_filter)
            .values_list("name", flat=True)
        )
        return {self.provider_key: list(catalog_names("tag", names))}

    def tag_relation(self, using, pk, reverse):
        if not self.available(using):
            return ()
        ids = self.items(using).filter(tags=pk).values_list("pk", flat=True) if reverse else (pk,)
        return self.capture(using, ids)

    def capture(self, using, ids):
        if not self.available(using):
            return
        ids = tuple(ids)
        for link in self.links:
            yield from link.parent_paths(using, ids)
        for item in self.items(using).filter(pk__in=ids):
            author = getattr(item, f"{self.author_field}_id")
            automation = not author and self.allow_automation and has_automated_origin(item, using)
            if not author and not automation:
                continue
            for topic, tag_id, anchors in self.tags(item, using):
                yield Evidence(
                    self.provider_key,
                    topic,
                    subject_for(item),
                    (item.pk, tag_id),
                    (ActorRef("character", author),) if author else (),
                    automation,
                    anchors,
                )

    def resolve(self, sender, evidence, context, using, **kwargs):
        if not self.available(using):
            raise TopicProviderUnavailable(self.provider_key)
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
        if (evidence.topic, tag_id, evidence.anchors) not in self.tags(item, using):
            return None
        return self.render_item(item, context)


class LinkedTopicProvider:
    """A direct edge from one tagged parent to a separately owned subject."""

    def __init__(
        self,
        parent,
        bridge,
        parent_field,
        subject_model,
        subject_field,
        *,
        enabled=None,
        visibility_relations=(),
    ):
        self.parent = parent
        self.bridge = bridge
        self.parent_field = parent_field
        self.subject_model = subject_model
        self.subject_field = subject_field
        self.enabled = enabled
        self.key = bridge._meta.label_lower
        self.parent_model = parent.model
        self.model = subject_model()
        self.visibility_models = (
            tuple(
                field.related_model
                for field in self.model._meta.get_fields()
                if field.name in visibility_relations and field.related_model is not None
            )
            if self.model is not None
            else ()
        )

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

    def available(self, using):
        return (
            (self.enabled is None or self.enabled())
            and self.model is not None
            and self.subject_model() is self.model
            and self.parent.available(using)
            and topic_models_colocated(using, self.bridge, self.model, *self.visibility_models)
        )

    def capture_links(self, using, ids):
        return self._evidence(self.bridge.objects.using(using).filter(pk__in=ids), using)

    def _evidence(self, links, using):
        return (path for path, _ in self._paths(links, using))

    def parent_paths(self, using, ids):
        return self._evidence(
            self.bridge.objects.using(using).filter(**{f"{self.parent_field}__in": ids}),
            using,
        )

    def subject_paths(self, sender, using, ids, **kwargs):
        return list(
            self._evidence(
                self.bridge.objects.using(using).filter(**{f"{self.subject_field}__in": ids}),
                using,
            )
        )

    def _paths(self, links, using):
        if not self.available(using):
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
            for topic, tag_id, anchors in self.parent.tags(parent, using):
                yield (
                    Evidence(
                        self.key,
                        topic,
                        subject_for(item),
                        (link.pk, parent.pk, item.pk, tag_id),
                        actors,
                        not actors,
                        (
                            link.created_at.isoformat(),
                            parent._meta.label_lower,
                            parent.created_at.isoformat(),
                            str(parent_actor),
                            str(link.created_by_id),
                            *(str(pk) for pk in subject_actors),
                            *anchors,
                        ),
                    ),
                    item,
                )

    def resolve(self, sender, evidence, context, using, **kwargs):
        from .topics import subject_display

        link_id, parent_id, item_id, _ = evidence.refs
        links = self.bridge.objects.using(using).filter(
            pk=link_id, **{self.parent_field: parent_id, self.subject_field: item_id}
        )
        if not self.available(using):
            raise TopicProviderUnavailable(self.key)
        for current, item in self._paths(links, using):
            if current == evidence:
                results = subject_display.send(sender=self.model, instance=item, context=context)
                return results[0][1] if len(results) == 1 else None
        return None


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
