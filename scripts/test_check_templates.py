"""Focused regression tests for the repository template convention sweep."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from check_templates import (
    REPO_ROOT,
    SHARED_COLOR_TOKENS,
    check_list_loops,
    check_markup_conventions,
    check_page_links,
    check_stylesheet,
    check_template,
    iter_stylesheets,
    iter_templates,
)


class TemplateConventionTests(unittest.TestCase):
    """The mechanical checks fail on each convention they own."""

    def setUp(self):
        self.path = (
            Path.cwd()
            / "contribs"
            / "game_systems"
            / "evennia_boards"
            / "templates"
            / "evennia_boards"
            / "fixture.html"
        )

    def test_valid_table_and_namespaced_class_pass(self):
        source = (
            '<div class="evennia-boards-table-scroll" role="region">'
            '<table class="table evennia-boards-example"><tr><td>ok</td></tr></table></div>'
        )
        self.assertEqual(check_markup_conventions(self.path, source), [])

    def test_inline_style_and_unscoped_class_fail(self):
        source = '<div class="custom" style="color:red"><table class="table"></table></div>'
        errors = check_markup_conventions(self.path, source)
        self.assertTrue(any("inline style" in error for error in errors))
        self.assertTrue(any("class 'custom'" in error for error in errors))
        self.assertTrue(any("table-scroll" in error for error in errors))

    def test_content_loop_requires_empty_branch(self):
        source = "{% for board in boards %}{{ board.name }}{% endfor %}"
        errors = check_list_loops(self.path, source)
        self.assertTrue(any("needs an" in error for error in errors))

    def test_outer_empty_state_satisfies_a_content_loop(self):
        source = "{% if boards %}{% for board in boards %}{{ board.name }}{% endfor %}{% else %}No boards{% endif %}"
        self.assertEqual(check_list_loops(self.path, source), [])

    def test_empty_state_include_satisfies_a_content_loop(self):
        source = (
            "{% for board in boards %}{{ board.name }}"
            '{% empty %}{% include "evennia_boards/_empty_state.html" %}{% endfor %}'
        )
        self.assertEqual(check_list_loops(self.path, source), [])

    def test_unrelated_inner_else_does_not_hide_a_missing_empty_branch(self):
        source = (
            "{% if boards %}{% for board in boards %}"
            "{% if board.is_new %}new{% else %}old{% endif %}"
            "{% endfor %}{% endif %}"
        )
        errors = check_list_loops(self.path, source)
        self.assertTrue(any("needs an" in error for error in errors))

    def test_bootstrap_prefix_is_not_an_allowlist(self):
        for name in ("btn-xs", "text-host-color", "bg-host", "col-md-99"):
            with self.subTest(name=name):
                self.assertTrue(check_markup_conventions(self.path, f'<p class="{name}">x</p>'))

    def test_multiline_conditional_classes_are_checked(self):
        source = '<p class="{% if state == "new" %}\ncustom{% else %}text-muted{% endif %}">x</p>'
        self.assertTrue(
            any("class 'custom'" in e for e in check_markup_conventions(self.path, source))
        )

    def test_comments_are_not_live_markup(self):
        source = '{% comment %}<p style="color:red" class="custom">{% for x in boards %}{% endfor %}{% endcomment %}'
        self.assertEqual(check_markup_conventions(self.path, source), [])
        self.assertEqual(check_list_loops(self.path, source), [])

    def test_all_content_contexts_require_empty_states(self):
        for expression in (
            "entry.tags.all",
            "new_collection",
            "boards reversed",
            "boards|slice:':5'",
        ):
            with self.subTest(expression=expression):
                source = f"{{% for item in {expression} %}}{{{{ item }}}}{{% endfor %}}"
                self.assertTrue(check_list_loops(self.path, source))

    def test_outer_else_must_guard_the_same_collection(self):
        for condition in ("entry.is_public", "entry.tags.all and is_staff", "not entry.tags.all"):
            with self.subTest(condition=condition):
                source = f"{{% if {condition} %}}{{% for tag in entry.tags.all %}}x{{% endfor %}}{{% else %}}empty{{% endif %}}"
                self.assertTrue(check_list_loops(self.path, source))

    def test_structural_exemption_depends_on_collection_not_variable_name(self):
        self.assertTrue(check_list_loops(self.path, "{% for field in boards %}x{% endfor %}"))
        self.assertEqual(check_list_loops(self.path, "{% for item in form %}x{% endfor %}"), [])

    def test_a_loop_in_an_else_branch_still_needs_an_empty_state(self):
        source = (
            "{% if boards %}Has boards{% else %}{% for board in boards %}x{% endfor %}{% endif %}"
        )
        self.assertTrue(check_list_loops(self.path, source))

    def test_embedded_styles_are_rejected(self):
        self.assertTrue(check_markup_conventions(self.path, "<style>p { color: red; }</style>"))

    def test_void_elements_cannot_serve_as_table_wrappers(self):
        source = '<input class="evennia-boards-table-scroll"><table></table>'
        self.assertTrue(check_markup_conventions(self.path, source))

    def test_malformed_loop_is_left_for_the_compilation_check(self):
        self.assertEqual(check_list_loops(self.path, "{% for item in %}x{% endfor %}"), [])


class PageLinkTests(unittest.TestCase):
    """Only the shared partial writes links to the pages of a list."""

    contrib = REPO_ROOT / "contribs/game_systems/evennia_boards/templates/evennia_boards/x.html"
    game = REPO_ROOT / "example_game/web/templates/website/x.html"

    def test_hand_written_page_links_fail(self):
        for source in (
            '<a href="?page=2">2</a>',
            '<a href="?tag=a&page={{ number }}">Next</a>',
            '<a href="?tag=a&amp;page={{ number }}">Next</a>',
            '<a href="?q=x&{{ rest }}page={{ number }}">Next</a>',
            '<a href="{% querystring page=page_obj.number %}">Again</a>',
            "{{ page_obj.next_page_number }}",
            "{{ page_obj.previous_page_number }}",
            "{% for n in page_obj.paginator.page_range %}{{ n }}{% endfor %}",
            "{% for n in page_obj.paginator.get_elided_page_range %}{{ n }}{% endfor %}",
        ):
            for path in (self.contrib, self.game):
                with self.subTest(source=source, path=path):
                    errors = check_page_links(path, f"<p>\n{source}")
                    self.assertEqual(len(errors), 1)
                    self.assertIn(f"{path}:2: writes its own page links", errors[0])
                    self.assertIn("evennia_links/_pagination.html", errors[0])

    def test_other_links_pass(self):
        for source in (
            '{% include "evennia_links/_pagination.html" %}',
            '<a href="?page=latest&amp;include_ooc=1">Refresh latest entries</a>',
            '<a href="?cursor={{ next_cursor }}">Older</a>',
            '<a href="?homepage=1">Home</a>',
            '<a href="{% querystring tag=tag.name page=None %}">Tag</a>',
            '<a href="?per-page=5">Five</a>',
            "{# href='?page=2' #}",
            '{% comment %}\n<a href="?page=2">2</a>\n{% endcomment %}',
            "Page {{ page_obj.number }} of {{ page_obj.paginator.num_pages }}",
        ):
            with self.subTest(source=source):
                self.assertEqual(check_page_links(self.contrib, source), [])

    def test_the_shared_partial_may(self):
        partial = (
            REPO_ROOT
            / "contribs/base_systems/evennia_links/templates/evennia_links/_pagination.html"
        )
        source = partial.read_text(encoding="utf-8")
        self.assertIn("page=", source)
        self.assertEqual(check_page_links(partial, source), [])

    def test_a_copy_of_the_partial_fails(self):
        copy = self.contrib.with_name("_pagination.html")
        self.assertTrue(check_page_links(copy, '<a href="?page=2">2</a>'))

    def test_the_sweep_runs_the_check(self):
        try:
            from django.template import Engine
        except ImportError:
            self.skipTest("Django is not importable")
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "list.html"
            path.write_text('<a href="?page=2">2</a>', encoding="utf-8")
            self.assertTrue(any("own page links" in e for e in check_template(path, Engine())))


class StylesheetTokenTests(unittest.TestCase):
    """Every colour in a web contrib's stylesheet is a themeable token."""

    def setUp(self):
        self.path = (
            Path.cwd()
            / "contribs"
            / "game_systems"
            / "evennia_boards"
            / "static"
            / "evennia_boards"
            / "css"
            / "evennia_boards.css"
        )

    def check(self, source):
        return check_stylesheet(self.path, source)

    def test_shared_tokens_with_their_defaults_pass(self):
        source = (
            ".evennia-boards-empty { color: var(--evennia-color-muted, #6c757d); }\n"
            ".evennia-boards-x { background: var(--evennia-color-surface-alt, rgba(108,117,125,.1)); }"
        )
        self.assertEqual(self.check(source), [])

    def test_bare_colours_fail(self):
        for value in ("#6c757d", "#fff", "rgba(0, 0, 0, .5)", "hsl(0 0% 50%)", "white"):
            with self.subTest(value=value):
                errors = self.check(f".evennia-boards-x {{ color: {value}; }}")
                self.assertTrue(any("hard-coded colour" in error for error in errors))

    def test_a_shared_token_needs_its_one_default(self):
        self.assertTrue(self.check(".x { color: var(--evennia-color-muted, #777777); }"))
        self.assertTrue(self.check(".x { color: var(--evennia-color-muted); }"))

    def test_unknown_shared_tokens_fail(self):
        errors = self.check(".x { color: var(--evennia-color-brand, #123456); }")
        self.assertTrue(any("not a shared colour token" in error for error in errors))

    def test_own_tokens_take_any_fallback_but_need_one(self):
        self.assertEqual(self.check(".x { color: var(--evennia-boards-pin, #ffd54f); }"), [])
        self.assertTrue(self.check(".x { color: var(--evennia-boards-pin); }"))

    def test_another_namespace_cannot_be_read(self):
        self.assertTrue(self.check(".x { color: var(--primary, #007bff); }"))
        self.assertTrue(self.check(".x { color: var(--evennia-maps-tile, #3a3a3a); }"))

    def test_a_contrib_never_sets_a_shared_token(self):
        self.assertTrue(self.check(":root { --evennia-color-text: #000; }"))
        self.assertEqual(self.check(":root { --evennia-boards-pin: #ffd54f; }"), [])

    def test_comments_selectors_and_keywords_are_not_colours(self):
        source = (
            "/* was #6c757d */\n"
            ".evennia-boards-x:focus-visible { white-space: nowrap; background: none; }\n"
            ".evennia-boards-y { color: inherit; border-color: currentColor; }"
        )
        self.assertEqual(self.check(source), [])

    def test_errors_carry_the_line_number(self):
        errors = self.check("/* one\n   two */\n.x {\n  color: #fff;\n}")
        self.assertIn(f"{self.path}:4:", errors[0])

    def test_other_stylesheets_are_not_checked(self):
        path = Path.cwd() / "example_game" / "web" / "static" / "website" / "css" / "custom.css"
        self.assertEqual(check_stylesheet(path, ".x { color: #fff; }"), [])

    def test_the_sweep_finds_every_web_contrib_stylesheet(self):
        names = {path.stem for path in iter_stylesheets([])}
        self.assertIn("evennia_boards", names)
        self.assertIn("evennia_maps", names)
        self.assertNotIn("accessibility", names)

    def test_the_token_table_is_documented_where_hosts_and_contributors_look(self):
        documents = [
            REPO_ROOT / "UI_CONVENTIONS.md",
            REPO_ROOT / "contribs" / "utils" / "evennia_accessibility" / "README.md",
        ]
        for document in documents:
            text = document.read_text(encoding="utf-8")
            for token, default in SHARED_COLOR_TOKENS.items():
                with self.subTest(document=document.name, token=token):
                    self.assertIn(f"| `--evennia-color-{token}` | `{default}` |", text)


class TemplateDiscoveryTests(unittest.TestCase):
    def test_checkout_beneath_a_build_directory_still_checks_source(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch) / "build" / "checkout"
            template = root / "contribs/game_systems/evennia_maps/templates/room.html"
            stylesheet = root / "contribs/game_systems/evennia_maps/static/map.css"
            for source in (template, stylesheet):
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("", encoding="utf-8")
            with patch("check_templates.REPO_ROOT", root):
                self.assertEqual(iter_templates([]), [template])
                self.assertEqual(iter_stylesheets([]), [stylesheet])

    def test_local_artifacts_are_excluded_but_explicit_paths_can_be_checked(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            contrib = root / "contribs/game_systems/evennia_maps"
            source = contrib / "templates/room.html"
            css = contrib / "static/map.css"
            artifacts = [
                contrib / "build/lib/evennia_maps/templates/room.html",
                contrib / "build/lib/evennia_maps/static/map.css",
                root / ".playtest-runs/host/templates/room.html",
                root / ".downstream-runs/host/templates/room.html",
            ]
            for path in (source, css, *artifacts):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
            with patch("check_templates.REPO_ROOT", root):
                self.assertEqual(iter_templates([]), [source])
                self.assertEqual(iter_stylesheets([]), [css])
                self.assertEqual(iter_templates([str(artifacts[0])]), [artifacts[0]])
                self.assertEqual(iter_stylesheets([str(artifacts[1])]), [artifacts[1]])


if __name__ == "__main__":
    unittest.main()
