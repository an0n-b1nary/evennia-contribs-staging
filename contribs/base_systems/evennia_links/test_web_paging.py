# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Shared page links for web lists."""

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.views.generic import ListView

from evennia_links.web_paging import (
    SITE_PAGE_SIZE,
    PagedListMixin,
    paging_context,
    web_page_size,
)

PARTIAL = "evennia_links/_pagination.html"


class PostList(PagedListMixin, ListView):
    queryset = range(1, 94)
    paginate_by = SITE_PAGE_SIZE
    page_noun = "posts"


class TestPagedListMixin(SimpleTestCase):
    def context(self, query="", **initkwargs):
        view = PostList(**initkwargs)
        view.setup(RequestFactory().get(f"/posts/{query}"))
        view.object_list = view.get_queryset()
        return view.get_context_data()

    def html(self, query="", **initkwargs):
        return render_to_string(PARTIAL, self.context(query, **initkwargs))

    def test_links_keep_every_other_parameter_encoded(self):
        html = self.html("?tag=a+%26+b&page=2&tag=c&q=caf%C3%A9")
        for page in (1, 3):
            self.assertIn(f'href="?tag=a+%26+b&amp;tag=c&amp;q=caf%C3%A9&page={page}"', html)
        self.assertNotIn("page=2", html)

    def test_links_without_parameters(self):
        self.assertIn('href="?page=2"', self.html())

    def test_parameters_cannot_break_out_of_the_link(self):
        html = self.html("?q=%22%3E%3Cscript%3E")
        self.assertNotIn("<script>", html)
        self.assertIn("q=%22%3E%3Cscript%3E&page=2", html)

    def test_drop_leaves_parameters_out(self):
        request = RequestFactory().get("/?poll=1&ooc=1&page=3")
        page = Paginator(range(93), 20).get_page(3)
        context = paging_context(request, page, "posts", drop=("poll",))
        self.assertEqual(context["page_query"], "ooc=1")
        self.assertEqual(request.GET["poll"], "1")

    def test_bad_page_numbers_fall_back(self):
        cases = {"": 1, "abc": 1, "1.5": 1, "last": 5, "999": 5, "0": 5, "-1": 5, "2": 2}
        for value, expected in cases.items():
            with self.subTest(page=value):
                context = self.context(f"?page={value}")
                self.assertEqual(context["page_obj"].number, expected)
        self.assertEqual(self.context("?page=999")["object_list"], range(81, 94))

    def test_a_page_past_the_end_is_not_a_404(self):
        request = RequestFactory().get("/posts/?page=999")
        request.user = AnonymousUser()
        response = PostList.as_view(template_name=PARTIAL)(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Page 5 of 5", response.render().content.decode())

    def test_count_and_screen_reader_text(self):
        html = self.html("?page=2")
        self.assertIn("Page 2 of 5 · 93 posts", html)
        self.assertIn('<nav aria-label="Pagination"', html)
        self.assertIn('aria-current="page" aria-label="Page 2, current"', html)
        self.assertIn('<span class="sr-only">Previous</span>', html)
        self.assertIn('<span class="sr-only">Next</span>', html)
        self.assertIn('aria-label="Go to page 3"', html)

    def test_the_ends_disable_a_link(self):
        self.assertIn('aria-label="Previous page, unavailable"', self.html())
        self.assertIn('aria-label="Next page, unavailable"', self.html("?page=5"))

    def test_one_page_or_none_shows_no_links(self):
        for queryset in ([], [1, 2]):
            with self.subTest(queryset=queryset):
                self.assertEqual(self.html(queryset=queryset).strip(), "")

    def test_page_sizes(self):
        self.assertEqual(len(self.context()["object_list"]), 20)
        self.assertEqual(len(self.context(paginate_by=2)["object_list"]), 2)
        context = self.context(paginate_by=None)
        self.assertEqual(len(context["object_list"]), 93)
        self.assertEqual(render_to_string(PARTIAL, context).strip(), "")

    @override_settings(LINKS_WEB_PAGE_SIZE=7)
    def test_the_setting_changes_only_the_default(self):
        self.assertEqual(len(self.context()["object_list"]), 7)
        self.assertEqual(len(self.context(paginate_by=50)["object_list"]), 50)

    def test_a_bad_setting_is_named(self):
        for value in (0, -5, "20", None, True, 2.5):
            with (
                self.subTest(value=value),
                override_settings(LINKS_WEB_PAGE_SIZE=value),
                self.assertRaisesMessage(ImproperlyConfigured, "LINKS_WEB_PAGE_SIZE"),
            ):
                web_page_size()
