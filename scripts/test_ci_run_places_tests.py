# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Unit tests for the Places CI runner."""

import unittest

import ci_run_places_tests as runner

CASE = "test_case (ci_places_partner_tests.Seams.test_case)"


class PassedOnceTests(unittest.TestCase):
    def passed(self, *lines):
        return runner._passed("\n".join(lines), "Seams", "test_case")

    def test_accepts_each_way_the_runner_prints_a_pass(self):
        self.assertTrue(self.passed(f"{CASE} ... ok", "", "OK"))
        self.assertTrue(self.passed(CASE, "What the case protects. ... ok", "", "OK"))
        self.assertTrue(self.passed(f"  Applying sites.0002_alter...{CASE} ... ok"))

    def test_refuses_anything_but_one_pass(self):
        for lines in (
            ["Ran 1 test", "OK"],
            [f"{CASE} ... FAIL"],
            [f"{CASE} ... skipped 'PostgreSQL only'"],
            [CASE, "What the case protects. ... ERROR"],
            [f"{CASE} ... FAIL", "test_other (ci_places_partner_tests.Seams.test_other) ... ok"],
            [f"{CASE} ... ok", f"{CASE} ... ok"],
        ):
            with self.subTest(lines=lines):
                self.assertFalse(self.passed(*lines))


if __name__ == "__main__":
    unittest.main()
