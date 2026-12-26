# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Numbered pages for web lists.

Put ``PagedListMixin`` before ``ListView`` and include
``evennia_links/_pagination.html`` in the template. A view that builds its own
paginator passes the page through ``paging_context`` instead.

Not to be confused with ``pagination``, which splits an in-game book into pages.
"""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

# For ``paginate_by``: use the game's page size, read on each request. Django
# gives None its own meaning (don't page), so it can't stand for the default.
SITE_PAGE_SIZE = object()


def configured_size(name, default):
    """Return the page size in setting `name`, or `default` when it is unset."""
    size = getattr(settings, name, default)
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise ImproperlyConfigured(f"{name} must be a whole number of 1 or more.")
    return size


def web_page_size():
    """Return how many rows a web list shows on a page (LINKS_WEB_PAGE_SIZE)."""
    return configured_size("LINKS_WEB_PAGE_SIZE", 20)


def paging_context(request, page_obj, noun, *, drop=()):
    """Return the context `evennia_links/_pagination.html` needs.

    Args:
        request (HttpRequest): Its query parameters are kept in every page link.
        page_obj (Page or None): The page shown. None renders no page links.
        noun (str): What the list holds, in the plural: "tickets".
        drop (iterable, optional): Parameters to leave out of the links besides
            `page`, such as one that asks for something other than a web page.
    """
    params = request.GET.copy()
    for name in ("page", *drop):
        params.pop(name, None)
    return {"page_obj": page_obj, "page_query": params.urlencode(), "page_noun": noun}


class PagedListMixin:
    """Page a ``ListView`` with the shared page links.

    A malformed page number shows the first page and one that is out of range
    the last, so an old link still opens after the list gets shorter. As in
    Django, ``?page=last`` shows the last page.

    Set `page_noun`, and `paginate_by` to ``SITE_PAGE_SIZE`` or a fixed number.
    """

    page_noun = ""

    def get_paginate_by(self, queryset):
        size = super().get_paginate_by(queryset)
        return web_page_size() if size is SITE_PAGE_SIZE else size

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(
            queryset,
            page_size,
            orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        number = self.request.GET.get("page")
        page = paginator.get_page(paginator.num_pages if number == "last" else number)
        return paginator, page, page.object_list, page.has_other_pages()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(paging_context(self.request, context["page_obj"], self.page_noun))
        return context
