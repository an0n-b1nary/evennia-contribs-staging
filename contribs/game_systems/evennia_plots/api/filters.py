# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""django-filter FilterSets for the evennia_plots API."""

import django_filters
from django_filters.rest_framework import BooleanFilter

from evennia_plots.models import PlotThread
from evennia_plots.quiet import exclude_quiet, only_quiet


class PlotThreadFilter(django_filters.FilterSet):
    """Filter plots by tag, status and quiet.

    Without ``quiet``, quiet plots are left out unless a tag asks for them.
    ``status=active`` always means active and not quiet.
    """

    tag = django_filters.CharFilter(field_name="tags__name", lookup_expr="icontains")
    status = django_filters.CharFilter(field_name="status", lookup_expr="exact")
    # The REST framework's filter also understands 1 and 0.
    quiet = BooleanFilter(method="filter_quiet")

    class Meta:
        model = PlotThread
        fields = ["status"]  # noqa: RUF012

    def filter_quiet(self, queryset, name, value):
        return only_quiet(queryset) if value else exclude_quiet(queryset)

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        chosen = self.form.cleaned_data
        if chosen.get("quiet") is not None:
            return queryset
        if chosen.get("tag") and chosen.get("status") != PlotThread.Status.ACTIVE:
            return queryset
        return exclude_quiet(queryset)
