# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Declared filters in a list API. Needs django-filter, so import it only from an API.

See ``list_filters`` for the declaration.
"""

import django_filters
from django import forms

from .list_filters import API, request_context


class _DeclaredField(forms.Field):
    """Checks a value with the declared filter and cleans it to a condition."""

    def __init__(self, *, resolve, **kwargs):
        super().__init__(**kwargs)
        self._resolve = resolve

    def to_python(self, value):
        return self._resolve(value or "")


class _DeclaredFilter(django_filters.Filter):
    field_class = _DeclaredField

    def filter(self, qs, value):
        return qs if value is None else qs.filter(value)


class ListFilterSet(django_filters.FilterSet):
    """A FilterSet that also takes every filter in `list_filters`.

    A bad value is a 400. Filters are added for each request, so those of a
    partner work but don't show in a generated schema: list them in the
    viewset's docstring.
    """

    list_filters = None

    def __init__(self, data=None, queryset=None, *, request=None, prefix=None):
        super().__init__(data, queryset, request=request, prefix=prefix)
        filters = self.list_filters
        context = request_context(filters.model, API, request)
        for name, item in filters.offered(API).items():
            if name in self.filters:
                continue

            def resolve(raw, item=item):
                return filters.resolve(item, raw, context)

            declared = _DeclaredFilter(label=item.label, resolve=resolve)
            declared.model = self.queryset.model
            declared.parent = self
            self.filters[name] = declared
