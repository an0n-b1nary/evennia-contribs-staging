# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Marks that travel beside a room line."""

from types import SimpleNamespace
from unittest import TestCase

from evennia_links.room_lines import LineMarks, current, marked


class TestRoomLines(TestCase):
    def test_unmarked_lines_have_empty_marks(self):
        self.assertEqual(current(), LineMarks())

    def test_objects_and_ids_are_accepted_and_none_is_skipped(self):
        with marked(kind="combat", by=(SimpleNamespace(pk=4), None), about=("7", 8)):
            marks = current()
        self.assertEqual(marks.kind, "combat")
        self.assertEqual(marks.by, {4})
        self.assertEqual(marks.about, {7, 8})
        self.assertEqual(current(), LineMarks())

    def test_nested_marks_merge(self):
        outer, inner = object(), object()
        with marked(kind="combat", by=(1,), about=(2,), event=outer):
            with marked(about=(3,)):
                self.assertEqual(
                    current(), LineMarks("combat", frozenset({1}), frozenset({2, 3}), outer)
                )
            with marked(kind="pose", by=(4,), event=inner):
                self.assertEqual(
                    current(), LineMarks("pose", frozenset({1, 4}), frozenset({2}), inner)
                )
            self.assertEqual(current().about, {2})

    def test_marks_are_reset_after_an_exception(self):
        with self.assertRaises(RuntimeError), marked(kind="combat", by=(1,)):
            raise RuntimeError
        self.assertEqual(current(), LineMarks())
