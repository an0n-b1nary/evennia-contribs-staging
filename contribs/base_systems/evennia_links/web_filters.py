# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Declared filters on a web list.

Put ``FilteredListMixin`` before ``PagedListMixin``, call ``filter_list`` in
``get_queryset`` and include ``evennia_links/_filter_chips.html`` in the
template. See ``list_filters`` for the declaration.
"""

from functools import cached_property

from .list_filters import WEB, request_context


class FilteredListMixin:
    """Filter a ``ListView`` by the ``ListFilters`` in `list_filters`.

    The context gets `filter_fields` to build the form from, and `filter_chips`
    and `filter_errors` for the partial.
    """

    list_filters = None

    @cached_property
    def reading(self):
        """The filters this request asks for."""
        context = request_context(self.list_filters.model, WEB, self.request)
        return self.list_filters.read(self.request.GET, context)

    def filter_list(self, queryset):
        """Return the rows of `queryset` that match, or none if a value is bad."""
        if self.reading.errors:
            return queryset.none()
        return queryset.filter(self.reading.condition)

    def other_filters(self):
        """Return ``(parameter, text)`` for each filter in use that the view reads itself."""
        return []

    def _without(self, name):
        params = self.request.GET.copy()
        for dropped in (name, "page"):
            params.pop(dropped, None)
        return params.urlencode()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        offered = self.list_filters.offered(WEB)
        active = {item.item.name: item for item in self.reading.active}
        fields = []
        for name, item in offered.items():
            raw = active[name].raw if name in active else ""
            fields.append(
                {
                    "name": name,
                    "label": item.label,
                    "hint": item.hint,
                    "value": raw if item.takes_value else "1",
                    "input_type": item.input_type(raw),
                    "checked": not item.takes_value and name in active,
                }
            )
        chips = [(name, item.text) for name, item in active.items()] + self.other_filters()
        context["filter_fields"] = fields
        context["filter_chips"] = [
            {"text": text, "query": self._without(name)} for name, text in chips
        ]
        context["filter_errors"] = [
            {"label": offered[name].label, "message": message}
            for name, message in self.reading.errors.items()
        ]
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        # The rows can depend on who is asking.
        response["Cache-Control"] = "private, no-store"
        return response
