# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Every web list of the installed contribs and this game uses Links' page links."""

from django.template.loader import get_template
from django.test import SimpleTestCase
from django.urls import URLResolver, get_resolver
from django.views.generic.list import MultipleObjectMixin

from evennia_links.web_paging import SITE_PAGE_SIZE, PagedListMixin

PARTIAL = '{% include "evennia_links/_pagination.html" %}'


def _view_classes(resolver):
    for pattern in resolver.url_patterns:
        if isinstance(pattern, URLResolver):
            yield from _view_classes(pattern)
        elif view_class := getattr(pattern.callback, "view_class", None):
            yield view_class


class PagedListsTests(SimpleTestCase):
    def test_every_paged_list_uses_the_shared_mixin_and_partial(self):
        paged = {
            view_class
            for view_class in _view_classes(get_resolver())
            if issubclass(view_class, MultipleObjectMixin)
            and view_class.__module__.startswith(("evennia_", "web."))
            and view_class.paginate_by is not None
        }
        # Guards the walk itself: an empty or partial one would pass silently.
        self.assertGreaterEqual(
            {view_class.__module__.split(".")[0] for view_class in paged},
            {
                "evennia_calendar",
                "evennia_jobs",
                "evennia_lore",
                "evennia_maps",
                "evennia_plots",
                "evennia_regions",
                "evennia_scenes",
                "evennia_xp",
                "web",
            },
        )
        for view_class in paged:
            with self.subTest(view=f"{view_class.__module__}.{view_class.__name__}"):
                self.assertTrue(issubclass(view_class, PagedListMixin))
                self.assertTrue(view_class.page_noun)
                # XP history is the one agreed exception to the game's page size.
                size = 50 if view_class.__module__ == "evennia_xp.views" else SITE_PAGE_SIZE
                self.assertIs(view_class.paginate_by, size)
                source = get_template(view_class.template_name).template.source
                self.assertIn(PARTIAL, source)
