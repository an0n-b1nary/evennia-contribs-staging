# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Syntax, multi-kind spelling collisions and difficulty scale behavior."""

from django.test import SimpleTestCase, override_settings

from evennia_rp_contest.difficulty import resolve_difficulty
from evennia_rp_contest.parsing import (
    ContestError,
    find_tag,
    parse_challenge,
    parse_contest,
    parse_contest_answer,
    parse_test,
)
from evennia_rp_rules.testing import RulesetTestMixin, fresh_test_ruleset


class ParsingTests(RulesetTestMixin, SimpleTestCase):
    def test_stat_alias_and_comment_delimiters(self):
        req = parse_test(" #2=str/clim # a {brace} $You() |r~more=still ")
        self.assertEqual((req.stat, req.tag, req.challenge_number), ("brawn", "climbing", 2))
        self.assertEqual(req.comment, "a {brace} $You() |r~more=still")

    def test_opposed_invite_and_answer_parse_distinct_approaches(self):
        invitation = parse_contest("Char Two=brawn/clim # steady # pull")
        answer = parse_contest_answer("#12=brains/fire # careful = counter")
        self.assertEqual(
            (invitation.target, invitation.stat, invitation.tag), ("Char Two", "brawn", "climbing")
        )
        self.assertEqual(invitation.comment, "steady # pull")
        self.assertEqual((answer.number, answer.stat, answer.tag), (12, "brains", "fire"))
        self.assertEqual(answer.comment, "careful = counter")
        for text in ("=brawn", "Char=brawn=brains", "Char=", "Char=brawn~old"):
            with self.subTest(text=text), self.assertRaises(ContestError):
                parse_contest(text)

    def test_optional_tag_and_suggestion(self):
        self.assertIsNone(parse_test("brains").tag)
        req = parse_challenge("High=Cross the chasm")
        self.assertIsNone(req.stat)
        self.assertIsNone(req.tag)
        req = parse_challenge("High=Read #12 = the flames ~ carefully", once=True)
        self.assertEqual((req.stat, req.tag, req.once), (None, None, True))
        self.assertEqual(req.description, "Read #12 = the flames ~ carefully")

    def test_invalid_input(self):
        for text in (
            "",
            "#0=brawn",
            "#foo=brawn",
            "brains/",
            "unknown",
            "brains/nope",
            "brawn~old",
            "#2/brawn",
        ):
            with self.subTest(text=text), self.assertRaises(ContestError):
                parse_test(text)
        for text in ("Mid", "~prompt", "Mid~", "=prompt", "Mid="):
            with self.subTest(text=text), self.assertRaises(ContestError):
                parse_challenge(text)

    @override_settings(RP_CONTEST_COMMENT_MAX=5)
    def test_long_text_is_refused(self):
        with self.assertRaises(ContestError):
            parse_test("brawn # longer")
        with self.assertRaises(ContestError):
            parse_challenge("Mid=longer")

    @override_settings(RP_CONTEST_TAG_KIND="domain")
    def test_single_kind(self):
        self.assertEqual(find_tag("clim").key, "climbing")
        with self.assertRaises(ContestError):
            find_tag("fire")

    @override_settings(RP_CONTEST_TAG_KIND=None)
    def test_any_kind(self):
        self.assertEqual(find_tag("fire").kind, "element")

    def test_unique_names_resolve_across_kinds_and_prefixes_can_be_ambiguous(self):
        spec = fresh_test_ruleset()
        spec["tags"].append({"key": "firecraft", "name": "Firecraft", "kind": "domain"})
        with override_settings(RP_RULES_RULESET=spec):
            with self.assertRaisesRegex(ContestError, "'fi' could mean Fire, Firecraft"):
                find_tag("fi")
            self.assertEqual(find_tag("Fire").key, "fire")
            self.assertEqual(find_tag("Firecraft").key, "firecraft")
            with self.assertRaises(ContestError):
                find_tag("element:fire")

    @override_settings(RP_CONTEST_DEFAULT_DIFFICULTY=None, RP_CONTEST_DIFFICULTIES={"Hard": "High"})
    def test_default_and_presets(self):
        self.assertEqual(resolve_difficulty().rung.key, "mid")
        self.assertEqual(resolve_difficulty("HARD").rung.key, "high")
        self.assertEqual(resolve_difficulty("Mid++", stat="brawn").edge, 2)
