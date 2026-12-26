# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_xp.

Covers models, awards, batch engine (registry), gating seam, commands,
web view, REST API, and Script.

This module doubles as a **test URLconf** (see ``urlpatterns`` below). Cases
that reverse a URL or render a template opt in with
``@override_settings(ROOT_URLCONF=__name__)``.

Run:
    evennia test --settings test_xp_settings.py evennia_xp
"""

import contextlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections, transaction
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.http import Http404
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path, reverse
from evennia.objects.models import ObjectDB
from evennia.objects.objects import DefaultCharacter
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_xp.awards import record_xp
from evennia_xp.batch import (
    Award,
    BatchSummary,
    _last_monday_00_utc,
    _week_str_from_window_end,
    _window_end_from_week_str,
    run_weekly_batch,
)
from evennia_xp.history import (
    XPSubject,
    earned_by_source,
    find_subject,
    history_keys,
    load_entries,
    search_characters,
)
from evennia_xp.models import CharacterXP, XPLog, XPSpend
from evennia_xp.signals import xp_refunded, xp_spent
from evennia_xp.spending import InsufficientXP, refund_xp, spend_xp
from evennia_xp.views import XPCharacterView, XPSummaryView

# ---------------------------------------------------------------------------
# Test URLconf (see the module docstring)
# ---------------------------------------------------------------------------

# evennia_xp mounts its route without a namespace, exactly as its urls.py
# documents. Evennia's own routes come along because website/base.html — which
# xp_summary.html extends — reverses "index" and the account routes.
urlpatterns = [
    path("xp/", include("evennia_xp.urls")),
    *evennia_default_urlpatterns,
]

# ---------------------------------------------------------------------------
# Module-level fixtures for registry tests (must be importable by dotted path)
# ---------------------------------------------------------------------------

_SWEEP_LOG = []
_HOOK_LOG = []


def _test_collector(window_end):
    """Yields one Award for character_id=1 (source_ref_id=9001)."""
    yield Award(
        character_id=1,
        amount=Decimal("2.0"),
        source_type=XPLog.SourceType.RP_SESSION,
        source_ref_id=9001,
        multiplier=Decimal("1.0"),
        reason="test",
    )


def _test_collector_b(window_end):
    """Second collector for sources= filter tests (source_ref_id=9002)."""
    yield Award(
        character_id=1,
        amount=Decimal("1.0"),
        source_type=XPLog.SourceType.LORE_AUTHORED,
        source_ref_id=9002,
        multiplier=Decimal("1.0"),
        reason="test-b",
    )


def _test_sweep(window_end):
    _SWEEP_LOG.append(window_end)


def _test_hook(window_end, awards, week_label):
    _HOOK_LOG.append((window_end, awards, week_label))


def _test_multiplier_resolver(source, *, thread=None, room=None, character=None):
    """Returns 0.5 for rp_session, 1.0 otherwise."""
    if source == "rp_session":
        return Decimal("0.5")
    return Decimal("1.0")


def _broken_resolver(source, **kwargs):
    raise RuntimeError("resolver exploded")


# ---------------------------------------------------------------------------
# Window helpers
# ---------------------------------------------------------------------------


class TestWindowHelpers(EvenniaTest):
    def test_last_monday_round_trip(self):
        """_week_str → _window_end → _week_str should be identity."""
        from datetime import datetime

        # Use a known Monday
        monday = datetime(2026, 5, 4, 0, 0, 0, tzinfo=UTC)
        week_label = _week_str_from_window_end(monday)
        self.assertEqual(week_label, "2026-W18")
        recovered = _window_end_from_week_str(week_label)
        self.assertEqual(recovered, monday)

    def test_last_monday_00_utc_is_monday(self):
        import calendar

        window_end = _last_monday_00_utc()
        self.assertEqual(window_end.weekday(), calendar.MONDAY)
        self.assertEqual(window_end.hour, 0)
        self.assertEqual(window_end.minute, 0)


# ---------------------------------------------------------------------------
# record_xp — ledger
# ---------------------------------------------------------------------------


class TestRecordXp(EvenniaTest):
    def test_creates_xplog_and_characterxp(self):
        log = record_xp(
            character_id=42,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=100,
            week="2026-W20",
            character_name="Alice",
        )
        self.assertIsNotNone(log)
        self.assertEqual(log.character_id, 42)
        self.assertEqual(log.amount, Decimal("1.0"))

        cxp = CharacterXP.objects.get(character_id=42)
        self.assertEqual(cxp.total_earned, Decimal("1.0"))
        self.assertEqual(cxp.current_balance, Decimal("1.0"))

    def test_idempotent_second_call_returns_none(self):
        record_xp(
            character_id=42,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=200,
            week="2026-W20",
        )
        result = record_xp(
            character_id=42,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=200,
            week="2026-W20",
        )
        self.assertIsNone(result)
        # Only one row
        self.assertEqual(XPLog.objects.filter(source_ref_id=200).count(), 1)

    def test_award_for_an_id_without_an_object_has_a_blank_name(self):
        log = record_xp(987654, 1, XPLog.SourceType.RP_SESSION, 201)
        self.assertEqual(log.character_name, "")
        self.assertEqual(CharacterXP.objects.get(character_id=987654).character_name, "")

    def test_manual_grant_always_creates(self):
        log1 = record_xp(
            character_id=42,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.MANUAL_GRANT,
            source_ref_id=0,
            reason="test",
        )
        log2 = record_xp(
            character_id=42,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.MANUAL_GRANT,
            source_ref_id=0,
            reason="test again",
        )
        self.assertIsNotNone(log1)
        self.assertIsNotNone(log2)
        self.assertNotEqual(log1.pk, log2.pk)
        # source_ref_id set to own pk
        self.assertEqual(log1.source_ref_id, log1.pk)

    def test_characterxp_aggregation_via_F(self):
        record_xp(
            character_id=55,
            amount=Decimal("2.0"),
            source_type=XPLog.SourceType.LORE_AUTHORED,
            source_ref_id=301,
        )
        record_xp(
            character_id=55,
            amount=Decimal("3.0"),
            source_type=XPLog.SourceType.CUTSCENE,
            source_ref_id=302,
        )
        cxp = CharacterXP.objects.get(character_id=55)
        self.assertEqual(cxp.total_earned, Decimal("5.0"))
        self.assertEqual(cxp.current_balance, Decimal("5.0"))

    def test_xp_awarded_signal_fires(self):
        fired = []

        def handler(sender, character_id, xplog, source_type, **kwargs):
            fired.append(character_id)

        from evennia_xp.signals import xp_awarded

        xp_awarded.connect(handler)
        try:
            record_xp(
                character_id=77,
                amount=Decimal("1.0"),
                source_type=XPLog.SourceType.RP_SESSION,
                source_ref_id=401,
            )
            self.assertEqual(fired, [77])
        finally:
            xp_awarded.disconnect(handler)


# ---------------------------------------------------------------------------
# Batch engine via registry
# ---------------------------------------------------------------------------


_COLLECTOR_PATH = "evennia_xp.tests._test_collector"
_COLLECTOR_B_PATH = "evennia_xp.tests._test_collector_b"
_SWEEP_PATH = "evennia_xp.tests._test_sweep"
_HOOK_PATH = "evennia_xp.tests._test_hook"


class TestBatchRegistry(EvenniaTest):
    def setUp(self):
        super().setUp()
        _SWEEP_LOG.clear()
        _HOOK_LOG.clear()

    @override_settings(
        XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_registered_collector_invoked(self):
        summary = run_weekly_batch(week="2026-W20", dry_run=True)
        self.assertEqual(summary.total_awards, 1)
        self.assertEqual(summary.total_xp, Decimal("2.0"))

    @override_settings(XP_COLLECTORS=[], XP_ANTIGAMING_SWEEPS=[], XP_POST_BATCH_HOOKS=[])
    def test_no_collectors_empty_summary(self):
        summary = run_weekly_batch(week="2026-W20")
        self.assertIsInstance(summary, BatchSummary)
        self.assertEqual(summary.total_awards, 0)
        self.assertEqual(summary.total_xp, Decimal("0.00"))
        self.assertEqual(summary.errors, [])

    @override_settings(
        XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_dry_run_writes_nothing(self):
        run_weekly_batch(week="2026-W20", dry_run=True)
        self.assertEqual(XPLog.objects.count(), 0)
        self.assertEqual(CharacterXP.objects.count(), 0)

    @override_settings(
        XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_live_run_writes_rows(self):
        run_weekly_batch(week="2026-W20")
        self.assertEqual(XPLog.objects.filter(source_ref_id=9001).count(), 1)
        cxp = CharacterXP.objects.get(character_id=1)
        self.assertEqual(cxp.total_earned, Decimal("2.0"))

    @override_settings(
        XP_COLLECTORS=[
            ("rp_session", _COLLECTOR_PATH),
            ("lore_authored", _COLLECTOR_B_PATH),
        ],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_sources_filter_limits_collectors(self):
        summary = run_weekly_batch(week="2026-W20", sources=["rp_session"])
        self.assertEqual(summary.total_awards, 1)
        self.assertIn("rp_session", summary.by_source)
        self.assertNotIn("lore_authored", summary.by_source)

    @override_settings(
        XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
        XP_ANTIGAMING_SWEEPS=[_SWEEP_PATH],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_antigaming_sweep_runs_before_collectors(self):
        run_weekly_batch(week="2026-W20")
        self.assertEqual(len(_SWEEP_LOG), 1)

    @override_settings(
        XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[_HOOK_PATH],
    )
    def test_post_batch_hook_runs_after(self):
        run_weekly_batch(week="2026-W20")
        self.assertEqual(len(_HOOK_LOG), 1)
        _window_end, awards, week_label = _HOOK_LOG[0]
        self.assertEqual(week_label, "2026-W20")
        self.assertEqual(len(awards), 1)

    @override_settings(
        XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_xp_batch_completed_signal(self):
        received = []

        def handler(sender, summary, week, **kwargs):
            received.append(summary)

        from evennia_xp.signals import xp_batch_completed

        xp_batch_completed.connect(handler)
        try:
            run_weekly_batch(week="2026-W20")
            self.assertEqual(len(received), 1)
            self.assertIsInstance(received[0], BatchSummary)
        finally:
            xp_batch_completed.disconnect(handler)

    @override_settings(
        XP_COLLECTORS=[("rp_session", "evennia_xp.tests._test_collector")],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
    )
    def test_idempotent_rerun(self):
        run_weekly_batch(week="2026-W20")
        run_weekly_batch(week="2026-W20")
        self.assertEqual(XPLog.objects.filter(source_ref_id=9001).count(), 1)

    def pay_char2(self):
        """Pay char2 through the batch, whose awards carry no character name."""
        award = Award(self.char2.pk, Decimal("2.0"), "rp_session", 9003, Decimal("1.0"), "test")
        with (
            override_settings(
                XP_COLLECTORS=[("rp_session", _COLLECTOR_PATH)],
                XP_ANTIGAMING_SWEEPS=[],
                XP_POST_BATCH_HOOKS=[],
            ),
            patch(_COLLECTOR_PATH, return_value=[award]),
        ):
            self.assertEqual(run_weekly_batch(week="2026-W20").total_awards, 1)

    def test_payout_saves_the_characters_name(self):
        self.pay_char2()
        self.assertEqual(XPLog.objects.get().character_name, "Char2")
        self.assertEqual(CharacterXP.objects.get().character_name, "Char2")

    def test_payout_saves_the_name_before_evennia_is_initialised(self):
        # As in `evennia run_xp_batch`, where evennia.search_object is still None.
        with patch("evennia.search_object", None):
            self.pay_char2()
        self.assertEqual(XPLog.objects.get().character_name, "Char2")

    def test_a_missing_id_does_not_take_another_objects_name(self):
        character_id = self.char2.pk
        self.obj1.aliases.add(f"#{character_id}")
        self.char2.delete()
        log = record_xp(character_id, "1.0", XPLog.SourceType.RP_SESSION, 9107)
        self.assertEqual(log.character_name, "")

    def test_a_paid_character_keeps_their_name_after_deletion(self):
        self.pay_char2()
        character_id = self.char2.pk
        self.char2.delete()
        self.assertEqual(find_subject(character_id), XPSubject(character_id, "Char2", deleted=True))


# ---------------------------------------------------------------------------
# Gating seam
# ---------------------------------------------------------------------------

_RESOLVER_PATH = "evennia_xp.tests._test_multiplier_resolver"
_BROKEN_PATH = "evennia_xp.tests._broken_resolver"


class TestGatingSeam(EvenniaTest):
    @override_settings(XP_MULTIPLIER_RESOLVER=_RESOLVER_PATH)
    def test_resolver_honored(self):
        from evennia_xp.gating import resolve_xp_multiplier

        result = resolve_xp_multiplier("rp_session")
        self.assertEqual(result, Decimal("0.5"))

    @override_settings(XP_MULTIPLIER_RESOLVER=_RESOLVER_PATH)
    def test_resolver_full_rate_for_other_source(self):
        from evennia_xp.gating import resolve_xp_multiplier

        result = resolve_xp_multiplier("lore_authored")
        self.assertEqual(result, Decimal("1.0"))

    @override_settings(XP_MULTIPLIER_RESOLVER=None)
    def test_unset_resolver_returns_one(self):
        from evennia_xp.gating import resolve_xp_multiplier

        self.assertEqual(resolve_xp_multiplier("rp_session"), Decimal("1.0"))

    @override_settings(XP_MULTIPLIER_RESOLVER=_BROKEN_PATH)
    def test_broken_resolver_degrades_to_one(self):
        from evennia_xp.gating import resolve_xp_multiplier

        result = resolve_xp_multiplier("rp_session")
        self.assertEqual(result, Decimal("1.0"))

    @override_settings(XP_MULTIPLIER_RESOLVER=_RESOLVER_PATH)
    def test_thread_pauses_xp_predicate(self):
        from evennia_xp.gating import thread_pauses_xp

        self.assertFalse(thread_pauses_xp("lore_authored"))


# ---------------------------------------------------------------------------
# History (history.py)
# ---------------------------------------------------------------------------


def _at(row, day):
    """Move an award or spend to 2026-01-<day>; both dates are auto_now_add."""
    field = "awarded_at" if isinstance(row, XPLog) else "created_at"
    when = datetime(2026, 1, day, 12, tzinfo=UTC)
    type(row).objects.filter(pk=row.pk).update(**{field: when})
    return row


class TestHistory(EvenniaCommandTest):
    def award(self, amount=5, *, day=1, **kwargs):
        return _at(
            record_xp(
                self.char1.pk,
                Decimal(amount),
                XPLog.SourceType.MANUAL_GRANT,
                0,
                character_name=self.char1.key,
                **kwargs,
            ),
            day,
        )

    def spend(self, amount, ref_key, *, day=1, **kwargs):
        return _at(spend_xp(self.char1.pk, amount, ref_key=ref_key, **kwargs), day)

    def entries(self):
        return load_entries(history_keys(self.char1.pk))

    def test_history_merges_awards_and_spends_newest_first(self):
        self.award(5, day=1)
        self.spend(2, "first", day=2)
        self.award(3, day=3)
        self.spend(1, "second", day=4, category="stat_upgrade")
        self.assertEqual(
            [(entry.amount, entry.label) for entry in self.entries()],
            [
                ("-1.00", "Spent: Stat Upgrade"),
                ("+3.00", "Manual Grant"),
                ("-2.00", "Spent: Ability"),
                ("+5.00", "Manual Grant"),
            ],
        )

    def test_history_ties_have_one_order_across_pages(self):
        awards = [self.award() for _ in range(3)]
        spends = [self.spend(1, f"tie-{number}") for number in range(3)]
        keys = history_keys(self.char1.pk)
        walked = [key[1:] for start in range(0, 6, 2) for key in keys[start : start + 2]]
        self.assertEqual(
            walked,
            [(1, row.pk) for row in reversed(spends)] + [(0, row.pk) for row in reversed(awards)],
        )

    def test_a_history_page_loads_only_its_own_rows(self):
        for number in range(15):
            self.award(day=number + 1)
            self.spend(1, f"page-{number}", day=number + 1)
        with self.assertNumQueries(3) as queries:
            self.assertEqual(len(load_entries(history_keys(self.char1.pk)[:5])), 5)
        # The keys come from one LIMITed query, not from reading either ledger.
        self.assertIn("LIMIT 5", queries[0]["sql"])

    def test_refunded_spend_stays_one_marked_entry(self):
        self.award(5, day=1)
        self.spend(2, "refunded", day=2)
        self.award(1, day=3)
        refund_xp(self.char1.pk, ref_key="refunded")
        entries = self.entries()
        self.assertEqual([entry.amount for entry in entries], ["+1.00", "-2.00", "+5.00"])
        self.assertEqual(entries[1].at.day, 2)
        self.assertEqual(entries[1].refunded_at, XPSpend.objects.get().refunded_at)

    def test_log_marks_refunds_without_naming_the_reference_or_refunder(self):
        from evennia_xp.commands import CmdXp

        self.award(5, day=1)
        self.spend(3, "private-ref-key", day=2, reason="Expertise")
        refund_xp(self.char1.pk, ref_key="private-ref-key", by=self.char2)
        XPSpend.objects.update(refunded_at=datetime(2026, 1, 9, 12, tzinfo=UTC))
        visual = self.call(CmdXp(), "/log", None, caller=self.char1)
        self.assertIn(
            "2026-01-02  -3.00  Spent: Ability       Expertise (refunded 2026-01-09)", visual
        )
        self.assertIn("Showing your 2 most recent entries.", visual)
        with patch("evennia_xp.commands.uses_screenreader", return_value=True):
            plain = self.call(CmdXp(), "/log", None, caller=self.char1)
        self.assertIn(
            "2026-01-02 | -3.00 | Spent: Ability — Expertise | refunded 2026-01-09", plain
        )
        for output in (visual, plain):
            self.assertNotIn("private-ref-key", output)
            self.assertNotIn(self.char2.key, output)

    def test_log_count_covers_awards_and_spends_together(self):
        from evennia_xp.commands import CmdXp

        for number in range(3):
            self.award(day=number + 1)
            self.spend(1, f"count-{number}", day=number + 1)
        output = self.call(CmdXp(), "/log 4", None, caller=self.char1)
        self.assertEqual((output.count("+5.00"), output.count("-1.00")), (2, 2))

    def test_subject_uses_live_name_then_latest_saved_name(self):
        character_id = self.char2.pk
        for name in ("First Name", "Second Name"):
            record_xp(character_id, 1, XPLog.SourceType.MANUAL_GRANT, 0, character_name=name)
        self.char2.key = "Live Name"
        self.assertEqual(find_subject(character_id), XPSubject(character_id, "Live Name"))
        self.char2.delete()
        self.assertEqual(
            find_subject(character_id), XPSubject(character_id, "Second Name", deleted=True)
        )

    def test_subject_needs_a_character_or_xp(self):
        self.assertEqual(find_subject(self.char2.pk).name, self.char2.key)
        self.assertIsNone(find_subject(self.room1.pk))
        self.assertIsNone(find_subject(987654))
        XPSpend.objects.create(character_id=987654, amount=1, category="ability", ref_key="alone")
        self.assertEqual(find_subject(987654), XPSubject(987654, "Character #987654", deleted=True))

    def test_earned_by_source_leaves_out_spends(self):
        self.award("0.10")
        self.award("0.20")
        self.spend("0.30", "all")
        self.assertEqual(earned_by_source(self.char1.pk), [("Manual Grant", Decimal("0.30"))])


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


class TestCmdXpStaffLock(EvenniaCommandTest):
    @override_settings(XP_STAFF_LOCK="cmd:perm(Builder)")
    def test_non_staff_grant_denied(self):
        from evennia_xp.commands import CmdXp

        # char2's account has no Builder/Developer permission, so the lock fails.
        self.call(
            CmdXp(),
            "/grant TestChar=1 # reason",
            "You need staff permission",
            caller=self.char2,
        )

    @override_settings(XP_STAFF_LOCK="cmd:perm(Builder)")
    def test_staff_grant_succeeds(self):
        from evennia_xp.commands import CmdXp

        # Give char1 Builder permission
        self.char1.permissions.add("Builder")
        # char1 tries to grant to itself (search finds itself)
        with patch("evennia_xp.awards.record_xp") as mock_grant:
            mock_log = MagicMock()
            mock_log.pk = 1
            mock_grant.return_value = mock_log
            self.call(
                CmdXp(),
                f"/grant {self.char1.key}=2 # for testing",
                "Granted",
                caller=self.char1,
            )
        self.char1.permissions.remove("Builder")


class TestCmdXpBalance(EvenniaCommandTest):
    @override_settings(
        XP_COLLECTORS=[],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
        XP_MULTIPLIER_RESOLVER=None,
    )
    def test_balance_no_xp(self):
        from evennia_xp.commands import CmdXp

        self.call(CmdXp(), "", "XP —", caller=self.char1)

    @override_settings(
        XP_COLLECTORS=[],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
        XP_MULTIPLIER_RESOLVER=None,
    )
    def test_log_no_entries(self):
        from evennia_xp.commands import CmdXp

        self.call(CmdXp(), "/log", "No XP awards or spends found", caller=self.char1)

    @override_settings(
        XP_COLLECTORS=[],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
        XP_MULTIPLIER_RESOLVER=None,
    )
    def test_sources_lists_collectors(self):
        from evennia_xp.commands import CmdXp

        with override_settings(XP_COLLECTORS=[("rp_session", "some.path")]):
            result = self.call(CmdXp(), "/sources", None, caller=self.char1)
        self.assertIn("rp_session", result)

    @override_settings(
        XP_COLLECTORS=[],
        XP_ANTIGAMING_SWEEPS=[],
        XP_POST_BATCH_HOOKS=[],
        XP_MULTIPLIER_RESOLVER=_RESOLVER_PATH,
    )
    def test_balance_downtime_banner(self):
        from evennia_xp.commands import CmdXp

        result = self.call(CmdXp(), "", None, caller=self.char1)
        self.assertIn("XP RATES MODIFIED", result)


@override_settings(XP_COLLECTORS=[], XP_MULTIPLIER_RESOLVER=None)
class TestCmdXpOtherCharacter(EvenniaCommandTest):
    """``+xp <character>`` and ``+xp/log <character>``. char1 is staff, char2 isn't."""

    def setUp(self):
        super().setUp()
        self.award(self.char1, 40)

    def award(self, char, amount):
        return record_xp(char.pk, amount, XPLog.SourceType.MANUAL_GRANT, 0, character_name=char.key)

    def character(self, key):
        return create_object(DefaultCharacter, key=key)

    def run_xp(self, args, caller=None):
        from evennia_xp.commands import CmdXp

        return self.call(CmdXp(), args, None, caller=caller or self.char1)

    def test_staff_see_another_characters_balance(self):
        self.award(self.char2, 7)
        for screenreader in (False, True):
            with (
                self.subTest(screenreader=screenreader),
                patch("evennia_xp.commands.uses_screenreader", return_value=screenreader),
            ):
                output = self.run_xp(" Char2")
                self.assertIn(self.char2.key, output)
                self.assertIn("7.00", output)
                self.assertNotIn("40.00", output)
                self.assertNotRegex(output.lower(), r"\byou")
                self.assertIn(f"+xp/log #{self.char2.pk}", output)

    def test_staff_view_of_a_character_without_xp(self):
        self.assertIn("0.00", self.run_xp(" Char2"))
        self.assertEqual(self.run_xp("/log Char2"), "No XP awards or spends found for Char2.")

    def test_staff_see_another_characters_log(self):
        self.award(self.char2, 7)
        spend_xp(self.char2.pk, 3, ref_key="log")
        for screenreader in (False, True):
            with (
                self.subTest(screenreader=screenreader),
                patch("evennia_xp.commands.uses_screenreader", return_value=screenreader),
            ):
                output = self.run_xp("/log Char2")
                self.assertIn(self.char2.key, output)
                self.assertIn("+7.00", output)
                self.assertIn("-3.00", output)
                self.assertNotIn("40.00", output)
                self.assertNotRegex(output.lower(), r"\byou")
        self.assertIn("Showing 2 most recent entries for Char2.", self.run_xp("/log Char2"))
        self.assertIn("Showing 1 of 2.", self.run_xp("/log Char2=1"))

    def test_log_says_when_it_leaves_entries_out(self):
        self.award(self.char1, 41)
        self.award(self.char1, 42)
        for _ in range(3):
            self.award(self.char2, 7)
        website = " The full history is on the website."
        for args in ("/log 2", "/log Char2=2"):
            for screenreader in (False, True):
                for urlconf, ending in ((__name__, website), ("evennia.web.urls", "")):
                    with (
                        self.subTest(args=args, screenreader=screenreader, urlconf=urlconf),
                        patch("evennia_xp.commands.uses_screenreader", return_value=screenreader),
                        override_settings(ROOT_URLCONF=urlconf),
                    ):
                        output = self.run_xp(args)
                        self.assertTrue(output.endswith(f"Showing 2 of 3.{ending}"), output)
                        self.assertNotIn("most recent", output)

    def test_log_that_shows_everything_mentions_no_total(self):
        self.award(self.char1, 41)
        for args in ("/log", "/log 2", "/log 100"):
            for screenreader in (False, True):
                with (
                    self.subTest(args=args, screenreader=screenreader),
                    patch("evennia_xp.commands.uses_screenreader", return_value=screenreader),
                    override_settings(ROOT_URLCONF=__name__),
                ):
                    output = self.run_xp(args)
                    self.assertNotIn(" of 2", output)
                    self.assertNotIn("website", output)
                    self.assertEqual(
                        "Showing your 2 most recent entries." in output, not screenreader
                    )

    def test_naming_yourself_is_your_own_view(self):
        for name in ("me", self.char1.key, f"#{self.char1.pk}"):
            with self.subTest(name=name):
                self.assertIn("Showing your most recent entry.", self.run_xp(f"/log {name}"))
                self.assertIn("+xp/sources", self.run_xp(f" {name}"))

    def test_bare_number_is_a_count_even_when_a_character_has_that_name(self):
        self.award(self.character("5"), 9)
        for args in ("/log 5", "/log  5 ", "/log 0", "/log -3", "/log 999"):
            with self.subTest(args=args):
                output = self.run_xp(args)
                self.assertIn("+40.00", output)
                self.assertNotIn("+9.00", output)

    def test_log_character_equals_count(self):
        numeric = self.character("5")
        for char, args in ((self.char2, " Char2 = 1 "), (numeric, "5=1")):
            with self.subTest(args=args):
                self.award(char, 7)
                self.award(char, 9)
                output = self.run_xp(f"/log {args}")
                self.assertIn("+9.00", output)
                self.assertNotIn("+7.00", output)

    def test_malformed_log_arguments_show_usage(self):
        for args in ("=5", "Char2=", "Char2=x", "="):
            with self.subTest(args=args):
                self.assertEqual(self.run_xp(f"/log {args}"), "Usage: +xp/log <character>=<number>")

    def test_non_staff_get_one_refusal_without_a_lookup(self):
        refusal = (
            "Only staff can view another character's XP. Use +xp for your balance, "
            "or +xp/log <number> for your history."
        )
        names = ("Char", "Nobody", "Char2", "me", f"#{self.char1.pk}", "#987654", "abc", "Char=5")
        log_only = ("=5", "Char=", "Char=x", "=")
        with (
            patch.object(self.char2, "search", side_effect=AssertionError("looked up a name")),
            patch("evennia_xp.history.find_subject", side_effect=AssertionError("looked up an id")),
        ):
            for args in (
                " 20",
                *(f" {name}" for name in names),
                *(f"/log {name}" for name in names + log_only),
            ):
                with self.subTest(args=args):
                    self.assertEqual(self.run_xp(args, caller=self.char2), refusal)

    @override_settings(EVENNIA_WEB_STAFF_LOCK="cmd:all()")
    def test_the_web_staff_policy_does_not_open_the_command(self):
        self.assertIn("Only staff", self.run_xp(" Char", caller=self.char2))

    @override_settings(XP_STAFF_LOCK="cmd:all()")
    def test_the_command_uses_the_xp_staff_lock(self):
        self.assertIn("40.00", self.run_xp(" Char", caller=self.char2))

    def test_unknown_names_and_ids(self):
        for text in (
            "Nobody",
            self.obj1.key,
            "here",
            "Char2=5",
            "#987654",
            f"#{self.room1.pk}",
            "#0",
            "#²",
            f"#{10**30}",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.run_xp(f" {text}"), f"No character found for '{text}'.")

    def test_same_named_characters_are_listed_by_id(self):
        twins = [self.character("Twin") for _ in range(2)]
        output = self.run_xp(" Twin")
        for twin in twins:
            self.assertIn(f"Twin (#{twin.pk})", output)
        self.assertIn("Use the #number.", output)
        for _ in range(10):
            self.character("Twin")
        self.assertIn(", and 2 more.", self.run_xp(" Twin"))

    def test_an_item_sharing_the_name_is_ignored(self):
        self.obj1.key = "Char2"
        self.award(self.char2, 7)
        self.assertIn("7.00", self.run_xp(" Char2"))

    def test_deleted_character_opens_by_dbref(self):
        self.award(self.char2, 7)
        dbref = f"#{self.char2.pk}"
        self.char2.delete()
        self.assertIn("Char2 (deleted)", self.run_xp(f" {dbref}"))
        self.assertIn("+7.00", self.run_xp(f"/log {dbref}"))

    def test_sources_still_ignores_its_argument(self):
        self.assertIn("XP Sources", self.run_xp("/sources Char", caller=self.char2))


# ---------------------------------------------------------------------------
# Projected XP (projection.py, +xp, the +activity hook)
# ---------------------------------------------------------------------------

_PROJECTED = {"rp_session": [], "lore_authored": []}


def _projected_sessions(window_end):
    yield from _PROJECTED["rp_session"]


def _projected_lore(window_end):
    yield from _PROJECTED["lore_authored"]


def _exploding_collector(window_end):
    raise RuntimeError("collector exploded")


_PROJECTION_COLLECTORS = [
    ("rp_session", "evennia_xp.tests._projected_sessions"),
    ("lore_authored", "evennia_xp.tests._projected_lore"),
]


def _pending(char, amount, source_type, ref_id):
    return Award(
        character_id=char.pk,
        amount=Decimal(amount),
        source_type=source_type,
        source_ref_id=ref_id,
        multiplier=Decimal("1.0"),
        reason="projection test",
    )


class _ProjectionFixture:
    """char1 has 1.00 + 0.50 of RP sessions pending; char2 has 3.00."""

    def setUp(self):
        super().setUp()
        for awards in _PROJECTED.values():
            awards.clear()
        rp = XPLog.SourceType.RP_SESSION
        _PROJECTED["rp_session"].extend(
            [
                _pending(self.char1, "1.00", rp, 501),
                _pending(self.char1, "0.50", rp, 502),
                _pending(self.char2, "3.00", rp, 503),
            ]
        )

    def tearDown(self):
        for awards in _PROJECTED.values():
            awards.clear()
        super().tearDown()


@override_settings(XP_COLLECTORS=_PROJECTION_COLLECTORS, XP_MULTIPLIER_RESOLVER=None)
class TestProjectForCharacter(_ProjectionFixture, EvenniaTest):
    def _project(self, char=None):
        from evennia_xp.projection import project_for_character

        return project_for_character((char or self.char1).pk)

    def test_sums_this_characters_awards_per_source_in_registry_order(self):
        projection = self._project()
        self.assertEqual(list(projection.by_source), ["rp_session", "lore_authored"])
        self.assertEqual(projection.by_source["rp_session"], Decimal("1.50"))
        self.assertEqual(projection.by_source["lore_authored"], Decimal("0.00"))
        self.assertEqual(projection.total, Decimal("1.50"))
        self.assertEqual(self._project(self.char2).total, Decimal("3.00"))

    def test_awards_already_in_the_ledger_are_left_out(self):
        record_xp(self.char1.pk, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 501, week="2026-W40")
        # Same ref id under another source is a different award.
        record_xp(
            self.char1.pk, Decimal("9.00"), XPLog.SourceType.LORE_AUTHORED, 502, week="2026-W40"
        )
        self.assertEqual(self._project().total, Decimal("0.50"))

    def test_projection_writes_nothing(self):
        self._project()
        self.assertFalse(XPLog.objects.exists())
        self.assertFalse(CharacterXP.objects.exists())

    @override_settings(
        XP_COLLECTORS=[
            ("rp_session", "evennia_xp.tests._projected_sessions"),
            ("cutscene", "evennia_xp.tests._exploding_collector"),
        ]
    )
    def test_a_failing_collector_counts_as_zero_and_is_logged(self):
        with self.assertLogs("evennia", level="ERROR") as logs:
            projection = self._project()
        self.assertEqual(projection.by_source["cutscene"], Decimal("0.00"))
        self.assertEqual(projection.total, Decimal("1.50"))
        self.assertIn("cutscene", logs.output[0])

    def test_source_labels(self):
        from evennia_xp.projection import source_label

        self.assertEqual(source_label("rp_session"), "RP Session")
        self.assertEqual(source_label("tavern_tales"), "Tavern Tales")


@override_settings(XP_COLLECTORS=_PROJECTION_COLLECTORS, XP_MULTIPLIER_RESOLVER=None)
class TestActivityLines(_ProjectionFixture, EvenniaTest):
    def _lines(self, char=None):
        from django.utils import timezone

        from evennia_xp.projection import activity_lines

        return activity_lines((char or self.char1).pk, timezone.now())

    def test_pending_sources_and_total(self):
        lines = self._lines()
        self.assertEqual(lines[0], "-" * 50)
        self.assertIn("RP Session +1.50", lines[1])
        self.assertIn("Total |w1.50|n", lines[1])
        self.assertNotIn("Lore Authored", lines[1])  # nothing pending there
        self.assertIn("+xp", lines[2])

    def test_nothing_pending(self):
        _PROJECTED["rp_session"].clear()
        self.assertIn("nothing pending yet", self._lines()[1])

    def test_screenreader_output_is_plain(self):
        with patch("evennia_xp.projection.uses_screenreader", return_value=True):
            lines = self._lines()
        self.assertEqual(lines[0], "Projected XP, not yet awarded: RP Session 1.50. Total 1.50.")
        self.assertFalse(any("|" in line or "---" in line for line in lines))

    @override_settings(XP_COLLECTORS=[])
    def test_no_collectors_means_no_lines(self):
        self.assertEqual(self._lines(), [])

    def test_a_failure_is_logged_and_returns_nothing(self):
        with (
            patch(
                "evennia_xp.projection.project_for_character",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("evennia", level="ERROR"),
        ):
            self.assertEqual(self._lines(), [])


@override_settings(
    XP_COLLECTORS=_PROJECTION_COLLECTORS,
    XP_ANTIGAMING_SWEEPS=[],
    XP_POST_BATCH_HOOKS=[],
    XP_MULTIPLIER_RESOLVER=None,
)
class TestCmdXpProjected(_ProjectionFixture, EvenniaCommandTest):
    def test_balance_shows_every_source_and_the_total(self):
        from evennia_xp.commands import CmdXp

        result = self.call(CmdXp(), "", None, caller=self.char1)
        self.assertIn("Projected (not yet awarded):", result)
        self.assertRegex(result, r"RP Session\s+1\.50")
        self.assertRegex(result, r"Lore Authored\s+0\.00")
        self.assertRegex(result, r"Total\s+1\.50 XP")

    def test_staff_see_the_other_characters_projection(self):
        from evennia_xp.commands import CmdXp

        result = self.call(CmdXp(), "Char2", None, caller=self.char1)
        self.assertRegex(result, r"Total\s+3\.00 XP")
        self.assertNotIn("1.50", result)

    def test_screenreader_balance(self):
        from evennia_xp.commands import CmdXp

        with patch("evennia_xp.commands.uses_screenreader", return_value=True):
            result = self.call(CmdXp(), "", None, caller=self.char1)
        self.assertIn("Projected, not yet awarded:", result)
        self.assertIn("RP Session: 1.50", result)
        self.assertIn("Total: 1.50", result)

    @override_settings(XP_COLLECTORS=[])
    def test_no_collectors_no_block(self):
        from evennia_xp.commands import CmdXp

        self.assertNotIn("Projected", self.call(CmdXp(), "", None, caller=self.char1))

    def test_a_failed_projection_still_shows_the_balance(self):
        from evennia_xp.commands import CmdXp

        with (
            patch(
                "evennia_xp.projection.project_for_character",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("evennia", level="ERROR"),
        ):
            result = self.call(CmdXp(), "", None, caller=self.char1)
        self.assertIn("Balance", result)
        self.assertNotIn("Projected", result)


# ---------------------------------------------------------------------------
# Web view
# ---------------------------------------------------------------------------


def _build_view(view_class, request):
    """Wire up a ListView for direct context inspection (no template rendering)."""
    view = view_class()
    view.request = request
    view.kwargs = {}
    view.args = ()
    view.object_list = view.get_queryset()
    view.paginate_by = None
    return view


class TestXPSummaryViewAuth(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def test_anonymous_redirected(self):
        from django.contrib.auth.models import AnonymousUser

        from evennia_xp.views import XPSummaryView

        request = self.factory.get("/xp/")
        request.user = AnonymousUser()
        view = XPSummaryView.as_view()
        response = view(request)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_no_character_returns_empty_queryset(self):
        from evennia_xp.views import XPSummaryView

        request = self.factory.get("/xp/")
        request.user = self.account2
        # Ensure no playable characters.
        self.account2.db._playable_characters = []
        view = XPSummaryView()
        view.request = request
        view.kwargs = {}
        view.args = ()
        self.assertFalse(view.get_queryset().exists())

    def test_roster_character_works_without_live_puppet(self):
        from evennia_xp.views import XPSummaryView

        self.account2.characters.add(self.char2)
        request = self.factory.get("/xp/")
        request.user = self.account2
        view = XPSummaryView()
        view.request = request
        view.kwargs = {}
        view.args = ()
        self.assertEqual(view._character_id(), self.char2.pk)

    def test_multiple_roster_prefers_a_live_roster_character_only(self):
        from evennia_xp.permissions import get_character_id

        self.account.db._playable_characters = [self.char2, self.char1]
        with patch.object(self.account, "get_all_puppets", return_value=[self.char1]):
            self.assertEqual(get_character_id(self.account), self.char1.pk)
        # A live puppet outside the account roster must not become the XP
        # identity; the last roster puppet, then roster order, is the fallback.
        outsider = MagicMock(pk=999999)
        with patch.object(self.account, "get_all_puppets", return_value=[outsider]):
            self.assertEqual(get_character_id(self.account), self.char1.pk)
            self.account.db._last_puppet = None
            self.assertEqual(get_character_id(self.account), self.char2.pk)


class TestXPSummaryViewContext(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def _make_request(self, account, char):
        request = self.factory.get("/xp/")
        request.user = account
        # Patch get_character_id to return char.pk
        self._patcher = patch("evennia_xp.views.get_character_id", return_value=char.pk)
        self._patcher.start()
        return request

    def tearDown(self):
        super().tearDown()
        if hasattr(self, "_patcher"):
            self._patcher.stop()

    def test_context_has_expected_keys(self):
        from evennia_xp.views import XPSummaryView

        request = self._make_request(self.account, self.char1)
        view = _build_view(XPSummaryView, request)
        ctx = view.get_context_data()
        for key in ("balance", "total_earned", "total_spent", "by_source", "logs"):
            self.assertIn(key, ctx)

    def test_context_balance_values(self):
        from evennia_xp.views import XPSummaryView

        record_xp(
            character_id=self.char1.pk,
            amount=Decimal("3.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=5001,
        )
        request = self._make_request(self.account, self.char1)
        view = _build_view(XPSummaryView, request)
        ctx = view.get_context_data()
        self.assertEqual(ctx["balance"], Decimal("3.0"))
        self.assertEqual(ctx["total_earned"], Decimal("3.0"))

    @override_settings(XP_MULTIPLIER_RESOLVER=_RESOLVER_PATH)
    def test_downtime_active_when_mult_below_one(self):
        from evennia_xp.views import XPSummaryView

        request = self._make_request(self.account, self.char1)
        view = _build_view(XPSummaryView, request)
        ctx = view.get_context_data()
        self.assertTrue(ctx["downtime_active"])

    @override_settings(XP_MULTIPLIER_RESOLVER=None)
    def test_downtime_inactive_when_no_resolver(self):
        from evennia_xp.views import XPSummaryView

        request = self._make_request(self.account, self.char1)
        view = _build_view(XPSummaryView, request)
        ctx = view.get_context_data()
        self.assertFalse(ctx["downtime_active"])


# ---------------------------------------------------------------------------
# REST API — XPLogViewSet
# ---------------------------------------------------------------------------


class TestXPLogApi(EvenniaTest):
    def setUp(self):
        super().setUp()
        from rest_framework.test import APIRequestFactory

        from evennia_xp.api.views import XPLogViewSet

        self.factory = APIRequestFactory()
        self.viewset = XPLogViewSet

    def _get_list(self, user, char_pk=None):
        """Perform GET on /xp-log/ as *user*, patching character id."""
        request = self.factory.get("/xp-log/")
        request.user = user
        view = self.viewset.as_view({"get": "list"})
        with (
            patch("evennia_xp.permissions.get_character_id", return_value=char_pk),
            patch("evennia_xp.api.views.get_character_id", return_value=char_pk),
        ):
            return view(request)

    def test_authenticated_with_puppet_sees_own_rows(self):
        record_xp(
            character_id=self.char1.pk,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=6001,
        )
        response = self._get_list(self.account, char_pk=self.char1.pk)
        self.assertEqual(response.status_code, 200)
        response.accepted_renderer = MagicMock()
        response.accepted_media_type = "application/json"
        response.renderer_context = {}
        response.render()
        ids = [row["id"] for row in response.data["results"]]
        self.assertEqual(len(ids), 1)

    def test_no_puppet_returns_empty(self):
        record_xp(
            character_id=self.char1.pk,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=6002,
        )
        response = self._get_list(self.account2, char_pk=None)
        self.assertEqual(response.status_code, 200)
        response.accepted_renderer = MagicMock()
        response.accepted_media_type = "application/json"
        response.renderer_context = {}
        response.render()
        self.assertEqual(len(response.data["results"]), 0)

    def test_char1_cannot_see_char2_rows(self):
        """Self-only privacy: char1 logged in cannot see char2's XPLog rows."""
        record_xp(
            character_id=self.char2.pk,
            amount=Decimal("1.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=6003,
        )
        response = self._get_list(self.account, char_pk=self.char1.pk)
        self.assertEqual(response.status_code, 200)
        response.accepted_renderer = MagicMock()
        response.accepted_media_type = "application/json"
        response.renderer_context = {}
        response.render()
        # char1 has no rows — only char2 does
        self.assertEqual(len(response.data["results"]), 0)


# ---------------------------------------------------------------------------
# Script
# ---------------------------------------------------------------------------


class TestXPBatchScript(EvenniaTest):
    def test_ensure_idempotent(self):
        """Calling ensure_xp_batch_script_running twice does not create two scripts."""
        from evennia_xp.scripts import ensure_xp_batch_script_running

        with (
            patch("evennia.utils.search.search_script") as mock_search,
            patch("evennia.utils.create.create_script") as mock_create,
        ):
            # First call: not found
            mock_search.return_value = []
            ensure_xp_batch_script_running()
            self.assertEqual(mock_create.call_count, 1)

            # Second call: found
            mock_search.return_value = [MagicMock()]
            ensure_xp_batch_script_running()
            self.assertEqual(mock_create.call_count, 1)  # still 1, not called again

    def test_at_repeat_noop_when_week_already_run(self):
        """at_repeat does nothing when last_batch_week == current target week."""
        from evennia_xp.scripts import XPBatchScript

        script = MagicMock(spec=XPBatchScript)
        script.db = MagicMock()

        from datetime import datetime

        monday = datetime(2026, 5, 4, 0, 0, 0, tzinfo=UTC)
        expected_week = "2026-W18"
        script.db.last_batch_week = expected_week

        with (
            patch("evennia_xp.batch._last_monday_00_utc", return_value=monday),
            patch(
                "evennia_xp.batch._week_str_from_window_end",
                return_value=expected_week,
            ),
            patch("evennia_xp.batch.run_weekly_batch") as mock_batch,
        ):
            # Call the real at_repeat via the unbound method
            XPBatchScript.at_repeat(script)
            mock_batch.assert_not_called()

    def test_at_repeat_runs_when_week_new(self):
        """at_repeat calls run_weekly_batch when the week hasn't been run."""
        from evennia_xp.scripts import XPBatchScript

        script = MagicMock(spec=XPBatchScript)
        script.db = MagicMock()
        script.db.last_batch_week = "2026-W17"

        from datetime import datetime

        monday = datetime(2026, 5, 4, 0, 0, 0, tzinfo=UTC)
        target_week = "2026-W18"

        mock_summary = MagicMock()
        mock_summary.week = target_week
        mock_summary.total_awards = 0
        mock_summary.total_xp = Decimal("0.00")
        mock_summary.errors = []

        with (
            patch("evennia_xp.batch._last_monday_00_utc", return_value=monday),
            patch(
                "evennia_xp.batch._week_str_from_window_end",
                return_value=target_week,
            ),
            patch("evennia_xp.batch.run_weekly_batch", return_value=mock_summary) as mock_batch,
        ):
            XPBatchScript.at_repeat(script)
            mock_batch.assert_called_once_with(week=target_week)


# ---------------------------------------------------------------------------
# Antigaming helpers
# ---------------------------------------------------------------------------


class TestAntgamingHelpers(EvenniaTest):
    def _make_item(self, ts):
        item = MagicMock()
        item.created_at = ts
        del item.ended_at  # ensure _item_time uses created_at
        return item

    def test_find_burst_detects_burst(self):
        from datetime import datetime, timedelta

        from evennia_xp.antigaming import _find_burst

        base = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
        items = [self._make_item(base + timedelta(hours=i)) for i in range(5)]
        burst = _find_burst(items, count=3, window_hours=3)
        self.assertEqual(len(burst), 3)

    def test_find_burst_no_burst(self):
        from datetime import datetime, timedelta

        from evennia_xp.antigaming import _find_burst

        base = datetime(2026, 5, 1, 0, 0, 0, tzinfo=UTC)
        # Use a spread > 24h between pairs so no 3-item burst fits in 24h window.
        items = [self._make_item(base + timedelta(hours=13 * i)) for i in range(4)]
        burst = _find_burst(items, count=3, window_hours=24)
        self.assertEqual(burst, [])


# ---------------------------------------------------------------------------
# Standalone import (no partner apps)
# ---------------------------------------------------------------------------


class TestStandaloneImport(EvenniaTest):
    def test_import_evennia_xp(self):
        import evennia_xp

        self.assertTrue(hasattr(evennia_xp, "__version__"))
        self.assertTrue(hasattr(evennia_xp, "xp_awarded"))
        self.assertTrue(hasattr(evennia_xp, "xp_batch_completed"))

    def test_lazy_model_load(self):
        from evennia_xp import XPLog

        self.assertTrue(issubclass(XPLog, __import__("django.db.models", fromlist=["Model"]).Model))


# ---------------------------------------------------------------------------
# Web page: render for real
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=__name__)
class TestXPSummaryRenders(EvenniaTest):
    """
    Render the XP summary page for real.

    XPSummaryView is a ListView, so it returns a lazy TemplateResponse: a test
    that inspects context_data compiles no template and would not notice a
    missing partial or an unreversable URL. Both of this page's states — the
    award table and the empty state, each an {% include %} of a partial — are
    rendered here.

    RequestFactory + direct view invocation rather than Django's TestClient,
    because the TestClient trips an Evennia template-context RecursionError on
    authenticated HTML pages.
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def _render(self, *, path_="/xp/", screenreader=False):
        request = self.factory.get(path_)
        request.user = self.account
        # Evennia's general_context processor reads request.session["puppet"]
        # for any authenticated user, and RequestFactory attaches no session.
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        with patch("evennia_xp.views.get_character_id", return_value=self.char1.pk):
            response = XPSummaryView.as_view()(request)
        response.render()
        html = response.content.decode()
        self.assertIn("evennia_xp/css/evennia_xp.css", html)
        return html

    def test_summary_renders_the_balance_and_award_log(self):
        xp_row = CharacterXP.objects.create(
            character_id=self.char1.pk,
            character_name=self.char1.key,
            current_balance=Decimal("12.50"),
            total_earned=Decimal("20.00"),
            total_spent=Decimal("7.50"),
        )
        record_xp(
            character_id=self.char1.pk,
            amount=Decimal("2.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=7001,
            reason="A long scene.",
        )
        # record_xp credits the balance, so read it back rather than assuming.
        xp_row.refresh_from_db()
        html = self._render()
        self.assertIn("My XP", html)
        self.assertIn(self.char1.key, html)
        self.assertIn(f"{xp_row.current_balance} XP", html)
        self.assertIn("XP History", html)
        self.assertIn("A long scene.", html)
        self.assertIn("Lifetime Breakdown by Source", html)

    def test_summary_renders_its_empty_state(self):
        html = self._render()
        self.assertIn("No XP has been awarded yet.", html)
        self.assertNotIn("Lifetime Breakdown by Source", html)

    def test_summary_renders_no_character_state(self):
        request = self.factory.get("/xp/")
        request.user = self.account2
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        self.account2.db._playable_characters = []
        with patch("evennia_xp.views.get_character_id", return_value=None):
            response = XPSummaryView.as_view()(request)
        response.render()
        html = response.content.decode()
        self.assertIn("No playable character is linked", html)
        self.assertNotIn("Current Balance", html)

    def test_summary_renders_the_screenreader_layout(self):
        record_xp(
            character_id=self.char1.pk,
            amount=Decimal("3.0"),
            source_type=XPLog.SourceType.RP_SESSION,
            source_ref_id=7002,
        )
        spend_xp(self.char1.pk, 1, ref_key="sr-spend")
        refund_xp(self.char1.pk, ref_key="sr-spend")
        spend = XPSpend.objects.get()
        with patch("evennia_xp.views._accessibility_sr", return_value=True):
            html = self._render()
        # The linear-list branch replaces both tables with <ul aria-label=...>.
        self.assertIn('<ul aria-label="XP history">', html)
        self.assertNotIn('role="region" aria-label="XP history"', html)
        for text in (
            f"{spend.created_at:%Y-%m-%d}",
            "+3.00 RP Session",
            "-1.00 Spent: Ability",
            f"Refunded {spend.refunded_at:%Y-%m-%d}",
        ):
            self.assertIn(text, html)

    def test_player_sees_their_own_spends_without_database_ids(self):
        _award_for_summary(self.char1, Decimal("5.00"), XPLog.SourceType.RP_SESSION, 7003)
        spend_xp(self.char1.pk, 3, ref_key="private-ref-key", reason="Expertise")
        refund_xp(self.char1.pk, ref_key="private-ref-key", by=self.char2)
        html = self._render()
        for text in ("-3.00", "Spent: Ability", "Expertise", "Refunded"):
            self.assertIn(text, html)
        self.assertNotIn(f"#{self.char1.pk}", html)
        self.assertNotIn("private-ref-key", html)
        self.assertNotIn(self.char2.key, html)


class _WebFixture:
    """account is staff on the web; account2 is a player whose character is char2."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.account2.characters.add(self.char2)

    def respond(self, view_class, url, user, **kwargs):
        request = self.factory.get(url)
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = view_class.as_view()(request, **kwargs)
        if hasattr(response, "render"):
            response.render()
        return response

    def award(self, char, amount, **kwargs):
        return record_xp(
            char.pk, amount, XPLog.SourceType.MANUAL_GRANT, 0, character_name=char.key, **kwargs
        )

    def web_builder(self):
        """Make account2 a Builder, who is staff only while the lock says so."""
        self.account2.permissions.add("Builder")
        return self.account2


@override_settings(ROOT_URLCONF=__name__)
class TestXPCharacterView(_WebFixture, EvenniaTest):
    def open(self, character_id, user=None, query=""):
        return self.respond(
            XPCharacterView,
            reverse("xp-character", args=[character_id]) + query,
            user or self.account,
            character_id=character_id,
        )

    def html(self, *args, **kwargs):
        response = self.open(*args, **kwargs)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_staff_see_the_whole_balance(self):
        self.char2.key = "Rowan"
        self.award(self.char2, 9, reason="A long scene.")
        spend_xp(self.char2.pk, 2, ref_key="kept", reason="Expertise")
        spend_xp(self.char2.pk, 4, ref_key="private-ref-key")
        refund_xp(self.char2.pk, ref_key="private-ref-key", by=self.char1)
        self.award(self.char1, 40)
        html = self.html(self.char2.pk)
        for text in (
            f"XP — Rowan (#{self.char2.pk})</h1>",
            "XP: Rowan",
            "7.00 XP",
            "A long scene.",
            "+9.00",
            "-2.00",
            "Expertise",
            "-4.00",
            "Refunded",
            "Lifetime Breakdown by Source",
        ):
            self.assertIn(text, html)
        content = html[html.index("<h1") : html.index("<footer")]
        self.assertNotIn("My XP", content)
        self.assertNotIn("40.00", content)
        self.assertNotIn("private-ref-key", content)
        self.assertNotRegex(content.lower(), r"\byou")

    def test_character_without_xp_has_an_empty_state(self):
        html = self.html(self.char2.pk)
        self.assertIn(f"(#{self.char2.pk})", html)
        self.assertIn("No XP has been awarded yet.", html)

    def test_unknown_ids_are_not_found(self):
        for character_id in (0, 987654, self.room1.pk, 10**30):
            with self.subTest(character_id=character_id), self.assertRaises(Http404):
                self.open(character_id)

    def test_deleted_character_with_history(self):
        self.award(self.char2, 9)
        character_id = self.char2.pk
        self.char2.delete()
        html = self.html(character_id)
        self.assertIn(f"XP — Char2 (#{character_id}, deleted)", html)
        self.assertIn("+9.00", html)

    def test_second_page_of_a_mixed_history(self):
        self.award(self.char2, 90, reason="The first award")
        for number in range(50):
            spend_xp(self.char2.pk, 1, ref_key=f"page-{number}")
        html = self.html(self.char2.pk, query="?ref=a+%26+b")
        self.assertNotIn("The first award", html)
        self.assertIn('href="?ref=a+%26+b&page=2"', html)
        self.assertIn("Page 1 of 2 · 51 entries", html)
        for query in ("?page=2", "?page=99"):
            with self.subTest(query=query):
                html = self.html(self.char2.pk, query=query)
                self.assertIn("The first award", html)
                self.assertIn("Page 2 of 2 · 51 entries", html)

    @override_settings(LOGIN_URL="/sign-in/")
    def test_anonymous_visitors_go_to_the_hosts_login_page(self):
        response = self.open(self.char2.pk, user=AnonymousUser())
        self.assertRedirects(
            response,
            f"/sign-in/?next=/xp/character/{self.char2.pk}/",
            fetch_redirect_response=False,
        )

    def test_non_staff_get_403_before_any_lookup(self):
        with patch("evennia_xp.views.find_subject", side_effect=AssertionError("looked up")):
            for character_id in (self.char1.pk, self.char2.pk, 987654):
                with self.subTest(character_id=character_id), self.assertRaises(PermissionDenied):
                    self.open(character_id, user=self.account2)

    @override_settings(XP_STAFF_LOCK="cmd:all()")
    def test_the_in_game_lock_does_not_open_the_page(self):
        with self.assertRaises(PermissionDenied):
            self.open(self.char1.pk, user=self.account2)

    def test_the_web_staff_lock_decides(self):
        builder = self.web_builder()
        self.assertEqual(self.open(self.char1.pk, user=builder).status_code, 200)
        with (
            override_settings(EVENNIA_WEB_STAFF_LOCK="cmd:false()"),
            self.assertRaises(PermissionDenied),
        ):
            self.open(self.char1.pk, user=builder)


class SearchTestCharacter(DefaultCharacter):
    """A game's own character typeclass."""


@override_settings(ROOT_URLCONF=__name__)
class TestXPCharacterSearch(_WebFixture, EvenniaTest):
    FORM = 'name="character"'

    def html(self, query=None, user=None, **params):
        if query is not None:
            params["character"] = query
        url = "/xp/" + (f"?{urlencode(params)}" if params else "")
        return self.respond(XPSummaryView, url, user or self.account).content.decode()

    def link(self, char):
        return f'<a href="/xp/character/{char.pk}/">{char.key} (#{char.pk})</a>'

    def test_partial_name_finds_only_characters(self):
        rowan = create_object(SearchTestCharacter, key="Rowan Vale")
        self.obj1.key = "Rowan's hat"
        self.room1.key = "Rowan's room"
        html = self.html("wAN")
        self.assertIn(self.link(rowan), html)
        self.assertNotIn("Rowan&#x27;s", html)

    def test_an_object_whose_typeclass_is_gone_is_skipped(self):
        rowan = create_object(DefaultCharacter, key="Rowan")
        ObjectDB.objects.filter(pk=self.obj1.pk).update(
            db_key="Rowan's relic", db_typeclass_path="gone.module.Thing"
        )
        self.assertEqual(search_characters("rowan"), ([(rowan.pk, "Rowan")], False))

    def test_same_named_characters_are_told_apart(self):
        twins = [create_object(DefaultCharacter, key="Twin") for _ in range(2)]
        html = self.html("twin")
        for twin in twins:
            self.assertIn(self.link(twin), html)

    def test_no_match_and_blank(self):
        self.assertIn('No character\'s name contains "Nobody".', self.html("Nobody"))
        for query in (None, "", "   "):
            with self.subTest(query=query):
                html = self.html(query)
                self.assertIn(self.FORM, html)
                self.assertNotIn("Matching characters", html)

    def test_staff_without_a_character_can_search(self):
        self.account.db._playable_characters = []
        with patch("evennia_xp.views.get_character_id", return_value=None):
            html = self.html("Char2")
        self.assertIn("No playable character is linked", html)
        self.assertIn(self.link(self.char2), html)

    def test_non_staff_search_parameter_does_nothing(self):
        # A Builder, so that only the web policy keeps them out.
        with (
            override_settings(EVENNIA_WEB_STAFF_LOCK="cmd:false()", XP_STAFF_LOCK="cmd:all()"),
            patch("evennia_xp.views.search_characters", side_effect=AssertionError("searched")),
        ):
            html = self.html("Zebra", user=self.web_builder())
        self.assertNotIn(self.FORM, html)
        self.assertNotIn("Zebra", html)

    def test_players_have_no_search(self):
        html = self.html("Zebra", user=self.account2)
        self.assertNotIn(self.FORM, html)
        self.assertNotIn("Zebra", html)

    def test_odd_queries(self):
        for query in ("%", "_", "x" * 300, "\x00"):
            with self.subTest(query=query):
                self.assertNotIn(self.link(self.char2), self.html(query))
        self.assertIn(self.link(self.char2), self.html("Cha\x00r2"))

    def test_long_results_are_cut_without_extra_queries(self):
        with CaptureQueriesContext(connection) as one:
            search_characters("Char2")
        for number in range(26):
            create_object(DefaultCharacter, key=f"Crowd {number:02}")
        with self.assertNumQueries(len(one)):
            rows, more = search_characters("crowd")
        self.assertEqual((len(rows), more), (25, True))
        html = self.html("crowd")
        self.assertIn("Showing the first 25 matches.", html)
        self.assertNotIn("Crowd 25", html)

    def test_paging_through_the_log_keeps_the_search(self):
        self.account.characters.add(self.char1)
        for _ in range(51):
            self.award(self.char1, 1)
        with patch("evennia_xp.views.get_character_id", return_value=self.char1.pk):
            html = self.html("Char & 2")
            self.assertIn('href="?character=Char+%26+2&page=2"', html)
            self.assertIn("Page 1 of 2 · 51 entries", html)
            for page in ("2", "99"):
                with self.subTest(page=page):
                    html = self.html("Char & 2", page=page)
                    self.assertIn("Page 2 of 2 · 51 entries", html)
                    self.assertIn('value="Char &amp; 2"', html)


def _award_for_summary(char, amount, source_type, ref_id, week="2026-W18"):
    """Write an XPLog row and the CharacterXP aggregate, as a batch would."""
    from evennia_xp.awards import record_xp

    return record_xp(
        character_id=char.pk,
        amount=amount,
        source_type=source_type,
        source_ref_id=ref_id,
        week=week,
        character_name=char.key,
    )


@override_settings(NOTICES_ENABLED=False)
class TestNotifyXpSummary(EvenniaTest):
    """The first-login summary, ported from the source project's suite."""

    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.session.puppet = self.char1
        self.char1.msg = MagicMock()

    def _notify(self):
        from evennia_xp.summary import notify_xp_summary

        with self.captureOnCommitCallbacks() as callbacks:
            notify_xp_summary(self.char1)
        return callbacks[0]()

    def _output(self):
        return self.char1.msg.call_args[0][0]

    def test_summary_shown_when_payout_week_is_new(self):
        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 1001)
        self.assertTrue(self._notify())
        self.char1.msg.assert_called_once()

    def test_summary_names_week_source_amount_and_command(self):
        _award_for_summary(self.char1, Decimal("3.00"), XPLog.SourceType.RP_SESSION, 1002)
        self._notify()
        output = self._output()
        for expected in ("2026-W18", "RP Session", "3.00", "+xp"):
            self.assertIn(expected, output)

    def test_multiple_sources_are_grouped_and_totalled(self):
        _award_for_summary(self.char1, Decimal("2.00"), XPLog.SourceType.RP_SESSION, 2001)
        _award_for_summary(self.char1, Decimal("0.50"), XPLog.SourceType.RP_SESSION, 2002)
        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.CUTSCENE, 2003)
        self._notify()
        output = self._output()
        self.assertIn("RP Session (+2.50)", output)
        self.assertIn("Cutscene (+1.00)", output)
        self.assertIn("3.50 XP total", output)

    def test_not_shown_twice_for_the_same_week(self):
        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 3001)
        self._notify()
        self.char1.msg.reset_mock()
        self.assertFalse(self._notify())
        self.char1.msg.assert_not_called()

    def test_week_attribute_records_what_was_shown(self):
        from evennia_xp.summary import SUMMARY_WEEK_ATTRIBUTE

        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 4001)
        self.assertIsNone(self.char1.attributes.get(SUMMARY_WEEK_ATTRIBUTE))
        self._notify()
        self.assertEqual(self.char1.attributes.get(SUMMARY_WEEK_ATTRIBUTE), "2026-W18")

    def test_a_later_batch_triggers_a_new_summary_for_its_own_week(self):
        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 5001)
        self._notify()
        self.char1.msg.reset_mock()
        _award_for_summary(
            self.char1, Decimal("2.00"), XPLog.SourceType.RP_SESSION, 5002, week="2026-W19"
        )
        CharacterXP.objects.filter(character_id=self.char1.pk).update(last_payout_week="2026-W19")
        self._notify()
        output = self._output()
        self.assertIn("2026-W19", output)
        self.assertIn("2.00", output)
        self.assertNotIn("2026-W18", output)

    def test_silent_without_any_xp(self):
        self.assertFalse(self._notify())
        self.char1.msg.assert_not_called()

    def test_silent_when_already_seen(self):
        from evennia_xp.summary import SUMMARY_WEEK_ATTRIBUTE

        self.char1.attributes.add(SUMMARY_WEEK_ATTRIBUTE, "2026-W18")
        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 6001)
        self.assertFalse(self._notify())
        self.char1.msg.assert_not_called()

    def test_another_characters_xp_does_not_leak(self):
        _award_for_summary(self.char2, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 7001)
        self.assertFalse(self._notify())
        self.char1.msg.assert_not_called()

    def test_screenreader_output_drops_colour_and_glyphs(self):
        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 8001)
        with patch("evennia_xp.summary.uses_screenreader", return_value=True):
            self._notify()
        output = self._output()
        self.assertNotIn("|w", output)
        self.assertNotIn("•", output)
        self.assertIn("RP Session: +1.00", output)

    def test_started_socket_failure_is_never_replayed(self):
        from evennia_xp.models import XPNoticeReceipt
        from evennia_xp.summary import SUMMARY_WEEK_ATTRIBUTE

        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 9001)
        self.char1.msg.side_effect = RuntimeError("write failed")
        self.assertFalse(self._notify())
        self.assertIsNone(self.char1.attributes.get(SUMMARY_WEEK_ATTRIBUTE))
        self.assertEqual(XPNoticeReceipt.objects.get().state, XPNoticeReceipt.State.UNCERTAIN)
        self.char1.msg.reset_mock(side_effect=True)
        self.assertFalse(self._notify())
        self.char1.msg.assert_not_called()

    def test_render_failure_stays_pending_and_retries_at_next_puppet(self):
        from evennia_xp.models import XPNoticeReceipt

        _award_for_summary(self.char1, Decimal("1.00"), XPLog.SourceType.RP_SESSION, 9002)
        with patch("evennia_xp.notices.summary_text", side_effect=RuntimeError("render failed")):
            self.assertFalse(self._notify())
        self.assertEqual(XPNoticeReceipt.objects.get().state, XPNoticeReceipt.State.PENDING)
        self.assertTrue(self._notify())


class TestXPSummaryCharacterMixin(EvenniaTest):
    def test_post_puppet_runs_the_chain_then_the_summary(self):
        from evennia_xp.typeclasses import XPSummaryCharacterMixin

        calls = []

        class _Base:
            def at_post_puppet(self, **kwargs):
                calls.append(("base", kwargs))

        class _Character(XPSummaryCharacterMixin, _Base):
            pass

        character = _Character()
        with patch(
            "evennia_xp.typeclasses.notify_xp_summary",
            side_effect=lambda obj: calls.append(("summary", obj)),
        ):
            character.at_post_puppet(session="s")
        self.assertEqual(calls, [("base", {"session": "s"}), ("summary", character)])


class SpendingTests(TestCase):
    def setUp(self):
        CharacterXP.objects.create(character_id=1, total_earned=10, current_balance=10)

    def test_spend_changes_only_spend_totals(self):
        spend = spend_xp(1, "2.50", ref_key="purchase")
        row = CharacterXP.objects.get(character_id=1)
        self.assertEqual(
            (row.total_earned, row.total_spent, row.current_balance),
            (Decimal(10), Decimal("2.50"), Decimal("7.50")),
        )
        self.assertEqual(spend.amount, Decimal("2.50"))
        self.assertFalse(XPLog.objects.exists())

    def test_insufficient_and_missing_balance_leave_no_debit(self):
        for character_id, amount in ((1, 11), (999, 1)):
            with self.assertRaises(InsufficientXP):
                spend_xp(character_id, amount, ref_key="failed")
        self.assertFalse(XPSpend.objects.exists())

    def test_reference_retry_and_conflict(self):
        first = spend_xp(1, 10, ref_key="once")
        self.assertEqual(spend_xp(1, 10, ref_key="once").pk, first.pk)
        for character, amount, category in ((2, 10, "ability"), (1, 9, "ability"), (1, 10, "move")):
            with self.assertRaises(ValueError):
                spend_xp(character, amount, ref_key="once", category=category)
        self.assertEqual(XPSpend.objects.count(), 1)

    def test_refund_is_once_and_does_not_allow_reference_reuse(self):
        spend_xp(1, 4, ref_key="refund")
        self.assertEqual(refund_xp(2, ref_key="refund"), 0)
        self.assertEqual(refund_xp(1, ref_key="missing"), 0)
        self.assertEqual(refund_xp(1, ref_key="refund"), 4)
        self.assertEqual(refund_xp(1, ref_key="refund"), 0)
        spend_xp(1, 4, ref_key="refund")
        row = CharacterXP.objects.get(character_id=1)
        self.assertEqual((row.total_earned, row.total_spent, row.current_balance), (10, 0, 10))
        self.assertIsNotNone(XPSpend.objects.get().refunded_at)

    def test_invalid_amounts_and_references(self):
        for value in (0, -1, "NaN", "Infinity", "0.001", "100000000", "bad"):
            with self.assertRaises(ValueError):
                spend_xp(1, value, ref_key="invalid")
        for ref in ("", " ", "x" * 129):
            with self.assertRaises(ValueError):
                spend_xp(1, 1, ref_key=ref)
        self.assertFalse(XPSpend.objects.exists())

    def test_signals_wait_for_outer_commit_and_skip_retries(self):
        spent, refunded = Mock(), Mock()
        xp_spent.connect(spent, weak=False)
        xp_refunded.connect(refunded, weak=False)
        self.addCleanup(xp_spent.disconnect, spent)
        self.addCleanup(xp_refunded.disconnect, refunded)
        with self.captureOnCommitCallbacks(execute=True):
            spend_xp(1, 2, ref_key="signals")
            spend_xp(1, 2, ref_key="signals")
            refund_xp(1, ref_key="signals")
            refund_xp(1, ref_key="signals")
            spent.assert_not_called()
            refunded.assert_not_called()
        spent.assert_called_once()
        refunded.assert_called_once()

    def test_outer_rollback_restores_debit_and_refund(self):
        with (
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            self.assertRaises(RuntimeError),
            transaction.atomic(),
        ):
            spend_xp(1, 2, ref_key="rollback")
            raise RuntimeError()
        self.assertEqual(callbacks, [])
        self.assertFalse(XPSpend.objects.exists())
        spend_xp(1, 2, ref_key="refund-rollback")
        with self.assertRaises(RuntimeError), transaction.atomic():
            refund_xp(1, ref_key="refund-rollback")
            raise RuntimeError()
        self.assertIsNone(XPSpend.objects.get().refunded_at)
        self.assertEqual(CharacterXP.objects.get().current_balance, 8)


class ConcurrentSpendingTests(TransactionTestCase):
    """Two writers on a temporary SQLite file: shared-memory SQLite fails a waiting writer."""

    def setUp(self):
        original = connections["default"]
        if original.vendor != "sqlite":
            super().setUp()
            return
        original.ensure_connection()
        config = original.settings_dict.copy()
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(self.restore_db, original, config)
        db_path = Path(scratch.name) / "xp-spending.sqlite3"
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            original.connection.backup(db)
        current = {**config, "NAME": str(db_path), "OPTIONS": {"timeout": 10}}
        connections.databases["default"] = current
        connections["default"] = DatabaseWrapper(current, "default")
        super().setUp()

    @staticmethod
    def restore_db(original, config):
        connections.close_all()
        connections.databases["default"] = config
        connections["default"] = original

    def test_two_writers_cannot_overspend(self):
        CharacterXP.objects.create(character_id=1, total_earned=10, current_balance=10)
        barrier = Barrier(2)

        def buy(ref):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    spend_xp(1, 7, ref_key=ref)
                    return "paid"
                except InsufficientXP:
                    return "short"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(buy, ("one", "two")))
        self.assertCountEqual(results, ["paid", "short"])
        row = CharacterXP.objects.get(character_id=1)
        self.assertEqual((row.current_balance, row.total_spent), (3, 7))
        self.assertEqual(XPSpend.objects.count(), 1)
