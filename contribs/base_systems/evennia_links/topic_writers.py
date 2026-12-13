# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Writer boundaries for the specific domain relations participating in Topics."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import cache, cached_property, wraps

from django.db import router
from django.db.models.fields.related_descriptors import ManyToManyDescriptor

from .topics import backend, producer_unit, record_automated_origin, topic_write

_native_link_models = ContextVar("topic_native_link_models", default=frozenset())


@contextmanager
def preserve_native_link(model):
    token = _native_link_models.set(_native_link_models.get() | {model})
    try:
        yield
    finally:
        _native_link_models.reset(token)


class TopicWriterAdmin:
    """Acquire ingress before Django forms load or apply a compound POST."""

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        render = super().changeform_view
        if request.method == "POST":
            actor = request.user if request.user.is_authenticated else None
            with topic_write(self.model, actor):
                return render(request, object_id, form_url, extra_context)
        return render(request, object_id, form_url, extra_context)


def _write(using, snapshot, operation, around=None, skip_capture=None):
    provider = backend(using)
    if provider is None:
        return operation()
    with provider.unit(using), around() if around else nullcontext():
        if skip_capture and skip_capture():
            return operation()
        before = provider.eligible_snapshot(snapshot, using)
        result = operation()
        after = provider.eligible_snapshot(snapshot, using)
        provider.stage_delta(before, after, using)
        return result


def changed_name(instance, using, kwargs, *, qualification_field=None, qualified_value=True):
    """Identify a rename that should skip capture, except on first qualification."""
    touched = kwargs.get("update_fields")
    if touched is not None and "name" not in touched:
        return False
    if not instance.pk:
        return False
    fields = ["name"]
    if qualification_field:
        fields.append(qualification_field)
    previous = (
        type(instance)._base_manager.using(using).filter(pk=instance.pk).values(*fields).first()
    )
    if not previous or previous["name"] == instance.name:
        return False
    if qualification_field:
        old_qualified = previous[qualification_field] == qualified_value
        new_value = (
            getattr(instance, qualification_field)
            if touched is None or qualification_field in touched
            else previous[qualification_field]
        )
        if not old_qualified and new_value == qualified_value:
            return False
    return True


def guard_save(model, capture, *, fields=(), guard=None, skip_capture=None):
    """Wrap one owned model's ordinary save, leaving fixture save_base untouched."""
    if skip_capture:
        model._topic_skip_capture = skip_capture
    original = model.save
    if getattr(original, "_topic_model", None) is model:
        return

    @wraps(original)
    def save(self, *args, **kwargs):
        touched = kwargs.get("update_fields")
        skip_name = getattr(model, "_topic_skip_capture", None)
        name_touched = skip_name and (touched is None or "name" in touched)
        if (
            touched is not None
            and fields
            and not set(touched).intersection(fields)
            and not name_touched
        ):
            return original(self, *args, **kwargs)
        using = kwargs.get("using") or router.db_for_write(model, instance=self)
        old_pk = self.pk

        def snapshot():
            return capture(using, {pk for pk in (old_pk, self.pk) if pk is not None})

        def operation():
            creating = self._state.adding
            result = original(self, *args, **kwargs)
            if creating and getattr(self, "created_at", None):
                record_automated_origin(self, using)
            return result

        if model in _native_link_models.get():
            return operation()
        return _write(
            using,
            snapshot,
            operation,
            lambda: guard(self, using) if guard else nullcontext(),
            lambda: skip_name(self, using, kwargs) if name_touched else False,
        )

    save._topic_model = model
    model.save = save
    _guard_managers(model)


@cache
def _write_queryset(base):
    class TopicWriteQuerySet(base):
        def update(self, **kwargs):
            if "name" in kwargs and getattr(self.model, "_topic_skip_capture", None):
                using = self._db or router.db_for_write(self.model)
                with producer_unit(using):
                    return super().update(**kwargs)
            return super().update(**kwargs)

        def bulk_update(self, objs, fields, batch_size=None):
            if "name" in fields and getattr(self.model, "_topic_skip_capture", None):
                using = self._db or router.db_for_write(self.model)
                with producer_unit(using):
                    return super().bulk_update(objs, fields, batch_size=batch_size)
            return super().bulk_update(objs, fields, batch_size=batch_size)

        def get_or_create(self, defaults=None, **kwargs):
            using = self._db or router.db_for_write(self.model)
            with producer_unit(using):
                return super().get_or_create(defaults=defaults, **kwargs)

        def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
            using = self._db or router.db_for_write(self.model)
            with producer_unit(using):
                return super().update_or_create(
                    defaults=defaults, create_defaults=create_defaults, **kwargs
                )

    return TopicWriteQuerySet


def _guard_managers(model):
    # Preserve each manager's archive defaults and deconstruction. Extend only
    # the querysets returned by the concrete participating model's managers.
    for manager in model._meta.managers:
        original = type(manager).get_queryset
        base = type(manager)

        class TopicWriteManager(base):
            def get_queryset(self, original=original):
                query = original(self)
                query.__class__ = _write_queryset(type(query))
                return query

            def deconstruct(self, base=base):
                args, kwargs = self._constructor_args
                return base(*args, **kwargs).deconstruct()

        manager.__class__ = TopicWriteManager


class TopicTagsDescriptor(ManyToManyDescriptor):
    """Retain Django's relationship manager and guard only its public mutations."""

    def __init__(self, rel, reverse, adapter):
        super().__init__(rel, reverse=reverse)
        self.adapter = adapter

    @cached_property
    def related_manager_cls(self):
        parent = super().related_manager_cls
        reverse = self.reverse
        adapter = self.adapter

        class TopicTagManager(parent):
            def _write_topics(self, operation):
                using = router.db_for_write(self.through, instance=self.instance)
                if not adapter.available(using):
                    return operation()
                return _write(
                    using,
                    lambda: adapter.tag_relation(using, self.instance.pk, reverse),
                    operation,
                )

            def add(self, *objs, **kwargs):
                method = super().add
                return self._write_topics(lambda: method(*objs, **kwargs))

            def set(self, objs, **kwargs):
                method = super().set
                return self._write_topics(lambda: method(objs, **kwargs))

            def remove(self, *objs):
                method = super().remove
                return self._write_topics(lambda: method(*objs))

            def clear(self):
                return self._write_topics(super().clear)

            def create(self, **kwargs):
                method = super().create
                return self._write_topics(lambda: method(**kwargs))

            def get_or_create(self, **kwargs):
                method = super().get_or_create
                return self._write_topics(lambda: method(**kwargs))

            def update_or_create(self, **kwargs):
                method = super().update_or_create
                return self._write_topics(lambda: method(**kwargs))

        return TopicTagManager


def guard_tags(model, adapter):
    field = model._meta.get_field("tags")
    relation = field.remote_field
    setattr(model, field.name, TopicTagsDescriptor(relation, False, adapter))
    setattr(
        relation.model, relation.get_accessor_name(), TopicTagsDescriptor(relation, True, adapter)
    )
    through = relation.through
    source = field.m2m_field_name()

    def capture(using, ids):
        if not adapter.available(using):
            return ()
        return adapter.capture(
            using,
            set(
                through.objects.using(using)
                .filter(pk__in=ids)
                .values_list(f"{source}_id", flat=True)
            ),
        )

    guard_save(through, capture)


def catalog_names(namespace, names):
    from .topics import make_topic

    for name in names:
        try:
            yield make_topic(namespace, name)
        except ValueError:
            continue
