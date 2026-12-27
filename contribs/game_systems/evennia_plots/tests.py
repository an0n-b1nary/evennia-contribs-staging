# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_plots.

Covers models (lifecycle, factories, bonus XP, permissions), bridges, listener,
XP gating, anti-gaming sweep, XP collectors, commands, web privacy, API privacy,
and a full render of every shipped page.

This module doubles as a **test URLconf** (see ``urlpatterns`` below). Cases
that reverse a URL or render a template opt in with
``@override_settings(ROOT_URLCONF=__name__)``.

Run:
    evennia test --settings test_plots_settings evennia_plots
"""

import unittest
from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from importlib.metadata import version
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.test import RequestFactory, override_settings
from django.urls import include, path
from django.utils import timezone
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_plots.commands import CmdArc, CmdHook, CmdPlot
from evennia_plots.integrations.antigaming import _flag_thread_gaming
from evennia_plots.integrations.gating import resolve_active_arc, resolve_xp_multiplier
from evennia_plots.listeners import on_scene_linked_to_thread
from evennia_plots.models import (
    PlotArc,
    PlotBoardLink,
    PlotBonusCredit,
    PlotCalendarLink,
    PlotOwner,
    PlotParticipant,
    PlotTag,
    PlotThread,
    PlotUpdate,
    PlotUpdateVersion,
    ScenePlotLink,
    ThreadLink,
)
from evennia_plots.views import (
    PlotArcCreateView,
    PlotArcDetailView,
    PlotArcEditView,
    PlotArcListView,
    PlotCreateView,
    PlotDetailView,
    PlotEditView,
    PlotInviteView,
    PlotListView,
    PlotTagCreateView,
    PlotTagListView,
    PlotUpdateCreateView,
    PlotUpdateDiffView,
    PlotUpdateEditView,
    PlotUpdateHistoryView,
)

# ---------------------------------------------------------------------------
# Test URLconf (see the module docstring)
# ---------------------------------------------------------------------------

# The plot templates reverse their own routes through the evennia_plots
# namespace, so they are mounted namespaced exactly as urls.py documents.
# Evennia's own routes come along because website/base.html — which every
# plot template extends — reverses "index" and the account routes.
urlpatterns = [
    path("plots/", include(("evennia_plots.urls", "evennia_plots"))),
    *evennia_default_urlpatterns,
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_thread(name="Test Thread", creator=None, privacy="public", status=None):
    thread = PlotThread.create_thread(name=name, creator=creator, description="", privacy=privacy)
    if status == "active":
        thread.activate()
    elif status == "concluded":
        thread.activate()
        thread.conclude()
    return thread


def _make_arc(name="Test Arc", creator=None, arc_type=None):
    return PlotArc.create_arc(name=name, creator=creator, arc_type=arc_type)


class catch_signal:
    """Context manager that records every send of a Django Signal.

    Connects with ``weak=False`` so the receiver is not garbage-collected
    before the signal fires (a bound lambda has no other strong reference),
    and disconnects the exact receiver on exit.

    Usage::

        with catch_signal(plot_thread_created) as received:
            PlotThread.create_thread(...)
        self.assertEqual(len(received), 1)
    """

    def __init__(self, signal):
        self.signal = signal
        self.received = []

    def _receiver(self, **kwargs):
        self.received.append(kwargs)

    def __enter__(self):
        self.signal.connect(self._receiver, weak=False)
        return self.received

    def __exit__(self, *exc):
        self.signal.disconnect(self._receiver)
        return False


# ---------------------------------------------------------------------------
# __init__.py exports
# ---------------------------------------------------------------------------


class TestPlotsInit(unittest.TestCase):
    def test_version(self):
        import evennia_plots

        self.assertEqual(evennia_plots.__version__, version("evennia-plots"))

    def test_deprecated_integration_modules_removed(self):
        """0.3 removes the empty pre-0.2 import paths; documented paths remain."""
        for name in ("collectors", "antigaming", "gating"):
            with self.subTest(name=name):
                self.assertIsNone(find_spec(f"evennia_plots.{name}"))
        for name in ("xp", "antigaming", "gating"):
            with self.subTest(name=name):
                self.assertIsNotNone(find_spec(f"evennia_plots.integrations.{name}"))

    def test_signals_eagerly_exported(self):
        from django.dispatch import Signal

        import evennia_plots

        for name in [
            "plot_thread_created",
            "plot_thread_activated",
            "plot_thread_concluded",
            "plot_thread_archived",
            "scene_linked_to_thread",
            "post_linked_to_thread",
            "event_linked_to_thread",
            "thread_link_accepted",
            "plot_update_created",
            "plot_thread_edited",
            "arc_type_changed",
            "arc_currency_changed",
        ]:
            with self.subTest(signal=name):
                self.assertIsInstance(getattr(evennia_plots, name), Signal)

    def test_lazy_model_exports_resolve(self):
        import evennia_plots

        for name in [
            "PlotThread",
            "PlotArc",
            "PlotTag",
            "PlotParticipant",
            "PlotUpdate",
            "ThreadLink",
            "ScenePlotLink",
            "PlotCalendarLink",
            "PlotBoardLink",
            "PlotBonusCredit",
        ]:
            with self.subTest(model=name):
                self.assertIsNotNone(getattr(evennia_plots, name))

    def test_unknown_attr_raises(self):
        import evennia_plots

        with self.assertRaises(AttributeError):
            _ = evennia_plots.NonExistentModel


# ---------------------------------------------------------------------------
# PlotTag
# ---------------------------------------------------------------------------


class TestPlotTagModel(EvenniaTest):
    def test_create_tag_major(self):
        tag = PlotTag.objects.create(name="Magic", is_major=True)
        self.assertTrue(tag.is_major)

    def test_str_major(self):
        tag = PlotTag.objects.create(name="Politics", is_major=True)
        self.assertIn("Major", str(tag))
        self.assertIn("Politics", str(tag))

    def test_str_minor(self):
        tag = PlotTag.objects.create(name="Dragons")
        self.assertIn("Minor", str(tag))


# ---------------------------------------------------------------------------
# PlotArc — factory + lifecycle + XP multiplier
# ---------------------------------------------------------------------------


class TestPlotArcFactory(EvenniaTest):
    def test_arc_number_starts_at_one(self):
        arc = _make_arc(creator=self.char1)
        self.assertEqual(arc.arc_number, 1)

    def test_arc_number_increments(self):
        a1 = _make_arc("Arc A", creator=self.char1)
        a2 = _make_arc("Arc B", creator=self.char1)
        self.assertGreater(a2.arc_number, a1.arc_number)

    def test_creator_name_denormalized(self):
        arc = _make_arc(creator=self.char1)
        self.assertEqual(arc.creator_name, self.char1.key)

    def test_default_type_is_story(self):
        arc = _make_arc(creator=self.char1)
        self.assertEqual(arc.arc_type, PlotArc.ArcType.STORY)

    def test_default_status_is_active(self):
        arc = _make_arc(creator=self.char1)
        self.assertEqual(arc.status, PlotArc.Status.ACTIVE)


class TestPlotArcLifecycle(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.arc = _make_arc(creator=self.char1)

    def test_conclude_sets_status(self):
        self.arc.conclude()
        self.arc.refresh_from_db()
        self.assertEqual(self.arc.status, PlotArc.Status.CONCLUDED)

    def test_conclude_sets_concluded_at(self):
        self.arc.conclude()
        self.arc.refresh_from_db()
        self.assertIsNotNone(self.arc.concluded_at)

    def test_conclude_clears_is_current_if_set(self):
        self.arc.is_current = True
        self.arc.save(update_fields=["is_current"])
        self.arc.conclude()
        self.arc.refresh_from_db()
        self.assertFalse(self.arc.is_current)

    def test_archive_sets_status(self):
        self.arc.archive()
        self.arc.refresh_from_db()
        self.assertEqual(self.arc.status, PlotArc.Status.ARCHIVED)


class TestPlotArcXPMultiplier(EvenniaTest):
    def test_story_default_is_one(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.STORY)
        self.assertEqual(arc.get_xp_multiplier("rp_session"), Decimal("1.0"))

    def test_downtime_default_is_zero(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.DOWNTIME)
        self.assertEqual(arc.get_xp_multiplier("rp_session"), Decimal("0.0"))

    def test_per_arc_override_wins_over_type_default(self):
        arc = _make_arc(creator=self.char1)
        arc.xp_mult_rp_session = Decimal("2.5")
        arc.save(update_fields=["xp_mult_rp_session"])
        self.assertEqual(arc.get_xp_multiplier("rp_session"), Decimal("2.5"))

    def test_downtime_override_can_restore_xp(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.DOWNTIME)
        arc.xp_mult_lore = Decimal("1.0")
        arc.save(update_fields=["xp_mult_lore"])
        self.assertEqual(arc.get_xp_multiplier("lore"), Decimal("1.0"))

    def test_unknown_source_raises_value_error(self):
        arc = _make_arc(creator=self.char1)
        with self.assertRaises(ValueError):
            arc.get_xp_multiplier("nonexistent_source")

    def test_pauses_xp_true_for_downtime(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.DOWNTIME)
        self.assertTrue(arc.pauses_xp)

    def test_pauses_xp_false_for_story(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.STORY)
        self.assertFalse(arc.pauses_xp)

    def test_all_xp_sources_accessible(self):
        arc = _make_arc(creator=self.char1)
        for source in PlotArc.XP_SOURCES:
            with self.subTest(source=source):
                mult = arc.get_xp_multiplier(source)
                self.assertIsInstance(mult, Decimal)


class TestPlotArcOneCurrentConstraint(EvenniaTest):
    def test_two_current_arcs_raises_integrity_error(self):
        a1 = _make_arc("Arc 1", creator=self.char1)
        a1.is_current = True
        a1.save(update_fields=["is_current"])

        a2 = _make_arc("Arc 2", creator=self.char1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            a2.is_current = True
            a2.save(update_fields=["is_current"])

    def test_zero_current_arcs_allowed(self):
        a1 = _make_arc("Arc 1", creator=self.char1)
        a2 = _make_arc("Arc 2", creator=self.char1)
        self.assertFalse(a1.is_current)
        self.assertFalse(a2.is_current)


# ---------------------------------------------------------------------------
# PlotThread — factory + lifecycle
# ---------------------------------------------------------------------------


class TestPlotThreadFactory(EvenniaTest):
    def test_plot_number_starts_at_one(self):
        t = _make_thread(creator=self.char1)
        self.assertEqual(t.plot_number, 1)

    def test_plot_number_increments(self):
        t1 = _make_thread("Thread A", creator=self.char1)
        t2 = _make_thread("Thread B", creator=self.char1)
        self.assertGreater(t2.plot_number, t1.plot_number)

    def test_creator_name_denormalized(self):
        t = _make_thread(creator=self.char1)
        self.assertEqual(t.creator_name, self.char1.key)

    def test_default_status_is_proposed(self):
        t = _make_thread(creator=self.char1)
        self.assertEqual(t.status, PlotThread.Status.PROPOSED)

    def test_fires_plot_thread_created_signal(self):
        from evennia_plots.signals import plot_thread_created

        with catch_signal(plot_thread_created) as received:
            _make_thread(creator=self.char1)
        self.assertEqual(len(received), 1)
        self.assertIn("thread", received[0])


class TestPlotThreadLifecycle(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.thread = _make_thread(creator=self.char1)

    def test_activate_transitions_to_active(self):
        self.thread.activate()
        self.assertEqual(self.thread.status, PlotThread.Status.ACTIVE)

    def test_conclude_transitions_to_concluded(self):
        self.thread.activate()
        self.thread.conclude()
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.status, PlotThread.Status.CONCLUDED)

    def test_conclude_sets_concluded_at(self):
        self.thread.activate()
        self.thread.conclude()
        self.thread.refresh_from_db()
        self.assertIsNotNone(self.thread.concluded_at)

    def test_conclude_returns_int_bonus(self):
        self.thread.activate()
        bonus = self.thread.conclude()
        self.assertIsInstance(bonus, int)
        self.assertGreaterEqual(bonus, 0)
        self.assertLessEqual(bonus, 5)

    def test_conclude_stores_bonus_xp_computed(self):
        self.thread.activate()
        bonus = self.thread.conclude()
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.bonus_xp_computed, bonus)

    def test_conclude_fires_signal(self):
        from evennia_plots.signals import plot_thread_concluded

        with catch_signal(plot_thread_concluded) as received:
            self.thread.activate()
            self.thread.conclude()
        self.assertEqual(len(received), 1)
        self.assertIn("bonus_xp", received[0])
        self.assertIsNone(received[0]["concluded_by"])

    def test_conclude_signal_names_who_concluded(self):
        from evennia_plots.signals import plot_thread_concluded

        with catch_signal(plot_thread_concluded) as received:
            self.thread.activate()
            self.thread.conclude(concluded_by=self.char1)
        self.assertEqual(received[0]["concluded_by"], self.char1)

    def test_required_conclusion_listener_failure_rolls_back_plot(self):
        from evennia_plots.signals import plot_thread_concluded

        def refuse(sender, **kwargs):
            raise ValueError("Partner rejected conclusion")

        self.thread.activate()
        plot_thread_concluded.connect(refuse, weak=False)
        try:
            with self.assertRaisesRegex(ValueError, "Partner rejected"):
                self.thread.conclude(concluded_by=self.char1)
        finally:
            plot_thread_concluded.disconnect(refuse)
        self.assertEqual(self.thread.status, PlotThread.Status.ACTIVE)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.status, PlotThread.Status.ACTIVE)
        self.assertIsNone(self.thread.concluded_at)

    def test_archive_transitions_to_archived(self):
        self.thread.archive()
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.status, PlotThread.Status.ARCHIVED)

    def test_archive_sets_archived_at(self):
        self.thread.archive()
        self.thread.refresh_from_db()
        self.assertIsNotNone(self.thread.archived_at)


# ---------------------------------------------------------------------------
# Bonus XP — all three checklist rules
# ---------------------------------------------------------------------------


class TestBonusXP(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.thread = _make_thread("Bonus Thread", creator=self.char1, status="active")

    def test_advance_notice_met_awards_three(self):
        PlotCalendarLink.objects.create(thread=self.thread, event_id=1, advance_notice_met=True)
        self.assertEqual(self.thread._compute_bonus_xp(), 3)

    def test_advance_notice_not_met_awards_zero(self):
        PlotCalendarLink.objects.create(thread=self.thread, event_id=1, advance_notice_met=False)
        self.assertEqual(self.thread._compute_bonus_xp(), 0)

    def test_two_scene_links_awards_one(self):
        ScenePlotLink.objects.create(thread=self.thread, scene_id=1)
        ScenePlotLink.objects.create(thread=self.thread, scene_id=2)
        self.assertEqual(self.thread._compute_bonus_xp(), 1)

    def test_one_scene_link_awards_zero(self):
        ScenePlotLink.objects.create(thread=self.thread, scene_id=1)
        self.assertEqual(self.thread._compute_bonus_xp(), 0)

    def test_is_ic_post_awards_one(self):
        PlotBoardLink.objects.create(thread=self.thread, post_id=1, is_ic_post=True)
        self.assertEqual(self.thread._compute_bonus_xp(), 1)

    def test_non_ic_post_awards_zero(self):
        PlotBoardLink.objects.create(thread=self.thread, post_id=1, is_ic_post=False)
        self.assertEqual(self.thread._compute_bonus_xp(), 0)

    def test_all_three_rules_awards_five(self):
        PlotCalendarLink.objects.create(thread=self.thread, event_id=1, advance_notice_met=True)
        ScenePlotLink.objects.create(thread=self.thread, scene_id=1)
        ScenePlotLink.objects.create(thread=self.thread, scene_id=2)
        PlotBoardLink.objects.create(thread=self.thread, post_id=1, is_ic_post=True)
        self.assertEqual(self.thread._compute_bonus_xp(), 5)

    def test_no_rules_awards_zero(self):
        self.assertEqual(self.thread._compute_bonus_xp(), 0)


# ---------------------------------------------------------------------------
# PlotUpdate — factory + block_number + clean XOR
# ---------------------------------------------------------------------------


class TestPlotUpdateFactory(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.thread = _make_thread(creator=self.char1, status="active")
        self.arc = _make_arc(creator=self.char1)

    def test_block_number_starts_at_one_for_thread(self):
        u = PlotUpdate.create_update(self.thread, self.char1, "First block")
        self.assertEqual(u.block_number, 1)

    def test_block_number_increments_per_thread(self):
        u1 = PlotUpdate.create_update(self.thread, self.char1, "Block A")
        u2 = PlotUpdate.create_update(self.thread, self.char1, "Block B")
        self.assertEqual(u1.block_number, 1)
        self.assertEqual(u2.block_number, 2)

    def test_block_number_starts_at_one_for_arc(self):
        u = PlotUpdate.create_update(self.arc, self.char1, "Arc block")
        self.assertEqual(u.block_number, 1)

    def test_thread_and_arc_block_numbers_are_independent(self):
        PlotUpdate.create_update(self.thread, self.char1, "T1")
        PlotUpdate.create_update(self.thread, self.char1, "T2")
        u_arc = PlotUpdate.create_update(self.arc, self.char1, "A1")
        self.assertEqual(u_arc.block_number, 1)

    def test_fires_plot_update_created_signal(self):
        from evennia_plots.signals import plot_update_created

        with catch_signal(plot_update_created) as received:
            PlotUpdate.create_update(self.thread, self.char1, "Signal test")
        self.assertEqual(len(received), 1)

    def test_clean_raises_when_both_thread_and_arc_set(self):
        update = PlotUpdate(thread=self.thread, arc=self.arc, content="Bad", block_number=1)
        with self.assertRaises(ValidationError):
            update.clean()

    def test_clean_raises_when_neither_set(self):
        update = PlotUpdate(content="Bad", block_number=1)
        with self.assertRaises(ValidationError):
            update.clean()


# ---------------------------------------------------------------------------
# PlotUpdateVersion
# ---------------------------------------------------------------------------


class TestPlotUpdateVersion(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.thread = _make_thread(creator=self.char1, status="active")
        self.update = PlotUpdate.create_update(self.thread, self.char1, "Original")

    def test_create_version_starts_at_one(self):
        v = PlotUpdateVersion.create_version(self.update, "Original", editor=self.char1)
        self.assertEqual(v.version_number, 1)

    def test_create_version_increments(self):
        v1 = PlotUpdateVersion.create_version(self.update, "First", editor=self.char1)
        v2 = PlotUpdateVersion.create_version(self.update, "Second", editor=self.char1)
        self.assertEqual(v1.version_number, 1)
        self.assertEqual(v2.version_number, 2)

    def test_create_version_stores_content(self):
        v = PlotUpdateVersion.create_version(self.update, "Snapshot A", editor=self.char1)
        self.assertEqual(v.content, "Snapshot A")

    def test_rollback_to_creates_new_version(self):
        PlotUpdateVersion.create_version(self.update, "v1 content", editor=self.char1)
        rollback = PlotUpdateVersion.rollback_to(self.update, 1, editor=self.char1)
        self.assertEqual(rollback.version_number, 2)
        self.assertTrue(rollback.is_rollback)
        self.assertEqual(rollback.rolled_back_from, 1)
        self.assertEqual(rollback.content, "v1 content")

    def test_unique_together_enforced(self):
        PlotUpdateVersion.create_version(self.update, "Content", editor=self.char1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PlotUpdateVersion.objects.create(
                parent=self.update,
                version_number=1,
                content="Dup",
                editor=self.char1,
                editor_name=self.char1.key,
            )


# ---------------------------------------------------------------------------
# ThreadLink — accept + mirror + signal
# ---------------------------------------------------------------------------


class TestThreadLinkAccept(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.t1 = _make_thread("Thread Alpha", creator=self.char1, status="active")
        self.t2 = _make_thread("Thread Beta", creator=self.char2, status="active")
        self.link = ThreadLink.objects.create(
            from_thread=self.t1,
            to_thread=self.t2,
            link_type=ThreadLink.LinkType.RELATED,
            is_accepted=False,
        )

    def test_accept_sets_is_accepted(self):
        self.link.accept(accepted_by=self.char2)
        self.link.refresh_from_db()
        self.assertTrue(self.link.is_accepted)

    def test_accept_creates_mirrored_reverse_link(self):
        self.link.accept(accepted_by=self.char2)
        self.assertTrue(ThreadLink.objects.filter(from_thread=self.t2, to_thread=self.t1).exists())

    def test_accept_mirror_is_idempotent(self):
        self.link.accept(accepted_by=self.char2)
        self.link.accept(accepted_by=self.char2)
        self.assertEqual(
            ThreadLink.objects.filter(from_thread=self.t2, to_thread=self.t1).count(), 1
        )

    def test_accept_fires_thread_link_accepted_signal(self):
        from evennia_plots.signals import thread_link_accepted

        with catch_signal(thread_link_accepted) as received:
            self.link.accept(accepted_by=self.char2)
        self.assertEqual(len(received), 1)
        self.assertIs(received[0]["link"], self.link)


# ---------------------------------------------------------------------------
# Permissions — can_link, can_view, can_update (with PLOTS_STAFF_LOCK seam)
# ---------------------------------------------------------------------------


class TestThreadPermissions(EvenniaTest):
    def test_can_link_public_active_any_character(self):
        t = _make_thread(creator=self.char1, status="active", privacy="public")
        self.assertTrue(t.can_link(self.char2))

    def test_can_link_private_active_non_creator_denied(self):
        t = _make_thread(creator=self.char1, status="active", privacy="private")
        self.assertFalse(t.can_link(self.char2))

    def test_can_link_private_creator_allowed(self):
        t = _make_thread(creator=self.char1, status="active", privacy="private")
        self.assertTrue(t.can_link(self.char1))

    def test_can_link_proposed_thread_denied(self):
        t = _make_thread(creator=self.char1, privacy="public")  # status=proposed
        self.assertFalse(t.can_link(self.char2))

    def test_can_link_invite_only_invited_allowed(self):
        t = _make_thread(creator=self.char1, status="active", privacy="invite_only")
        t.invited_characters.add(self.char2)
        self.assertTrue(t.can_link(self.char2))

    def test_can_link_invite_only_not_invited_denied(self):
        t = _make_thread(creator=self.char1, status="active", privacy="invite_only")
        self.assertFalse(t.can_link(self.char2))

    def test_can_view_public_any_character(self):
        t = _make_thread(creator=self.char1, status="active", privacy="public")
        self.assertTrue(t.can_view(self.char2))

    def test_can_view_invite_only_any_character(self):
        t = _make_thread(creator=self.char1, status="active", privacy="invite_only")
        self.assertTrue(t.can_view(self.char2))

    def test_can_view_private_non_creator_denied(self):
        t = _make_thread(creator=self.char1, status="active", privacy="private")
        self.assertFalse(t.can_view(self.char2))

    def test_can_view_private_creator_allowed(self):
        t = _make_thread(creator=self.char1, status="active", privacy="private")
        self.assertTrue(t.can_view(self.char1))

    def test_can_view_private_none_denied(self):
        t = _make_thread(creator=self.char1, status="active", privacy="private")
        self.assertFalse(t.can_view(None))

    def test_can_update_participant_allowed(self):
        t = _make_thread(creator=self.char1, status="active")
        PlotParticipant.objects.create(
            thread=t, character=self.char2, character_name=self.char2.key
        )
        self.assertTrue(t.can_update(self.char2))

    def test_can_update_non_participant_denied(self):
        t = _make_thread(creator=self.char1, status="active")
        self.assertFalse(t.can_update(self.char2))

    def test_can_update_concluded_thread_denied(self):
        t = _make_thread(creator=self.char1, status="concluded")
        # creator cannot update a concluded thread
        self.assertFalse(t.can_update(self.char1))

    @override_settings(PLOTS_STAFF_LOCK="cmd:perm(Admin)")
    def test_staff_lock_respected_on_private_can_link(self):
        from evennia_plots.permissions import is_plot_staff

        t = _make_thread(creator=self.char1, status="active", privacy="private")
        # char2 has no Admin perm → not staff → cannot link to private
        self.assertFalse(is_plot_staff(self.char2))
        self.assertFalse(t.can_link(self.char2))


# ---------------------------------------------------------------------------
# ScenePlotLink bridge
# ---------------------------------------------------------------------------


class TestScenePlotLink(EvenniaTest):
    def _mock_scene(self, pk=100):
        scene = MagicMock()
        scene.pk = pk
        return scene

    def test_create_link_stores_scene_id(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, created = ScenePlotLink.create_link(scene=self._mock_scene(pk=42), thread=thread)
        self.assertTrue(created)
        self.assertEqual(link.scene_id, 42)

    def test_create_link_fires_scene_linked_to_thread_signal(self):
        from evennia_plots.signals import scene_linked_to_thread

        thread = _make_thread(creator=self.char1, status="active")
        with catch_signal(scene_linked_to_thread) as received:
            ScenePlotLink.create_link(scene=self._mock_scene(pk=55), thread=thread)
        self.assertEqual(len(received), 1)
        self.assertIs(received[0]["thread"], thread)

    def test_create_link_idempotent_no_duplicate_signal(self):
        from evennia_plots.signals import scene_linked_to_thread

        thread = _make_thread(creator=self.char1, status="active")
        scene = self._mock_scene(pk=77)
        with catch_signal(scene_linked_to_thread) as received:
            ScenePlotLink.create_link(scene=scene, thread=thread)
            _, created2 = ScenePlotLink.create_link(scene=scene, thread=thread)
        self.assertFalse(created2)
        self.assertEqual(len(received), 1)


# ---------------------------------------------------------------------------
# PlotCalendarLink bridge
# ---------------------------------------------------------------------------


class TestPlotCalendarLink(EvenniaTest):
    def _mock_event(self, pk=200, days_from_now=8):
        event = MagicMock()
        event.pk = pk
        event.scheduled_time = timezone.now() + timedelta(days=days_from_now)
        return event

    def test_advance_notice_met_when_7_plus_days(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, created = PlotCalendarLink.create_link(
            thread=thread, event=self._mock_event(pk=201, days_from_now=8)
        )
        self.assertTrue(created)
        self.assertTrue(link.advance_notice_met)

    def test_advance_notice_not_met_when_under_7_days(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, _ = PlotCalendarLink.create_link(
            thread=thread, event=self._mock_event(pk=202, days_from_now=3)
        )
        self.assertFalse(link.advance_notice_met)

    def test_stores_event_id_not_object(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, _ = PlotCalendarLink.create_link(thread=thread, event=self._mock_event(pk=99))
        self.assertEqual(link.event_id, 99)


# ---------------------------------------------------------------------------
# PlotBoardLink bridge
# ---------------------------------------------------------------------------


class TestPlotBoardLink(EvenniaTest):
    def _mock_post(self, pk=300, board_type="ic"):
        post = MagicMock()
        post.pk = pk
        post.board.board_type = board_type
        return post

    def test_is_ic_post_true_for_ic_board(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, created = PlotBoardLink.create_link(
            thread=thread, post=self._mock_post(pk=301, board_type="ic")
        )
        self.assertTrue(created)
        self.assertTrue(link.is_ic_post)

    def test_is_ic_post_false_for_ooc_board(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, _ = PlotBoardLink.create_link(
            thread=thread, post=self._mock_post(pk=302, board_type="ooc")
        )
        self.assertFalse(link.is_ic_post)

    def test_stores_post_id_not_object(self):
        thread = _make_thread(creator=self.char1, status="active")
        link, _ = PlotBoardLink.create_link(thread=thread, post=self._mock_post(pk=777))
        self.assertEqual(link.post_id, 777)


# ---------------------------------------------------------------------------
# Listener — on_scene_linked_to_thread → PlotParticipant
# ---------------------------------------------------------------------------


class TestListenerParticipant(EvenniaTest):
    def _make_scene_with_participants(self, *characters):
        participants = []
        for char in characters:
            sp = MagicMock()
            sp.character_id = char.pk
            sp.character_name = char.key
            participants.append(sp)
        scene = MagicMock()
        scene.pk = 999
        scene.participants.filter.return_value.select_related.return_value = participants
        return scene

    def test_creates_participants_from_scene(self):
        thread = _make_thread(creator=self.char1, status="active")
        scene = self._make_scene_with_participants(self.char1, self.char2)
        on_scene_linked_to_thread(sender=ScenePlotLink, thread=thread, scene=scene, linked_by=None)
        self.assertEqual(PlotParticipant.objects.filter(thread=thread).count(), 2)

    def test_participant_creation_is_idempotent(self):
        thread = _make_thread(creator=self.char1, status="active")
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        scene = self._make_scene_with_participants(self.char1)
        on_scene_linked_to_thread(sender=ScenePlotLink, thread=thread, scene=scene, linked_by=None)
        self.assertEqual(PlotParticipant.objects.filter(thread=thread).count(), 1)

    def test_skips_participants_with_no_character_id(self):
        thread = _make_thread(creator=self.char1, status="active")
        sp = MagicMock()
        sp.character_id = None
        scene = MagicMock()
        scene.pk = 888
        scene.participants.filter.return_value.select_related.return_value = [sp]
        on_scene_linked_to_thread(sender=ScenePlotLink, thread=thread, scene=scene, linked_by=None)
        self.assertEqual(PlotParticipant.objects.filter(thread=thread).count(), 0)


# ---------------------------------------------------------------------------
# Gating — resolve_active_arc, resolve_xp_multiplier
# ---------------------------------------------------------------------------


class TestGating(EvenniaTest):
    def test_resolve_active_arc_uses_thread_arc(self):
        arc = _make_arc(creator=self.char1)
        thread = _make_thread(creator=self.char1, status="active")
        thread.arc = arc
        thread.save(update_fields=["arc"])
        self.assertEqual(resolve_active_arc(thread=thread), arc)

    def test_resolve_active_arc_falls_back_to_global_current(self):
        arc = _make_arc(creator=self.char1)
        arc.is_current = True
        arc.save(update_fields=["is_current"])
        thread = _make_thread(creator=self.char1, status="active")
        self.assertEqual(resolve_active_arc(thread=thread), arc)

    def test_resolve_active_arc_returns_none_when_no_arc(self):
        thread = _make_thread(creator=self.char1, status="active")
        self.assertIsNone(resolve_active_arc(thread=thread))

    def test_resolve_xp_multiplier_no_arc_returns_one(self):
        thread = _make_thread(creator=self.char1, status="active")
        self.assertEqual(resolve_xp_multiplier("rp_session", thread=thread), Decimal("1.0"))

    def test_resolve_xp_multiplier_downtime_arc_returns_zero(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.DOWNTIME)
        arc.is_current = True
        arc.save(update_fields=["is_current"])
        thread = _make_thread(creator=self.char1, status="active")
        self.assertEqual(resolve_xp_multiplier("rp_session", thread=thread), Decimal("0.0"))

    def test_thread_arc_wins_over_global_current_arc(self):
        story_arc = _make_arc("Story", creator=self.char1, arc_type=PlotArc.ArcType.STORY)
        story_arc.is_current = True
        story_arc.save(update_fields=["is_current"])

        downtime_arc = _make_arc("Downtime", creator=self.char1, arc_type=PlotArc.ArcType.DOWNTIME)
        thread = _make_thread(creator=self.char1, status="active")
        thread.arc = downtime_arc
        thread.save(update_fields=["arc"])

        self.assertEqual(resolve_xp_multiplier("rp_session", thread=thread), Decimal("0.0"))

    def test_resolve_xp_multiplier_per_arc_override(self):
        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.STORY)
        arc.xp_mult_lore = Decimal("2.0")
        arc.save(update_fields=["xp_mult_lore"])
        arc.is_current = True
        arc.save(update_fields=["is_current"])
        thread = _make_thread(creator=self.char1, status="active")
        self.assertEqual(resolve_xp_multiplier("lore", thread=thread), Decimal("2.0"))


# ---------------------------------------------------------------------------
# Anti-gaming sweep — _flag_thread_gaming
# ---------------------------------------------------------------------------


class TestAntigaming(EvenniaTest):
    def _set_thread_times(self, thread, created_hours_ago, concluded_offset_hours=0):
        now = timezone.now()
        created_at = now - timedelta(hours=created_hours_ago)
        concluded_at = created_at + timedelta(hours=concluded_offset_hours)
        PlotThread.objects.filter(pk=thread.pk).update(
            status=PlotThread.Status.CONCLUDED,
            bonus_xp_computed=3,
            bonus_xp_awarded=False,
            bonus_xp_flag_reason="",
            created_at=created_at,
            concluded_at=concluded_at,
        )
        return now

    def test_flags_thread_concluded_within_24h(self):
        thread = _make_thread(creator=self.char1)
        now = self._set_thread_times(thread, created_hours_ago=12, concluded_offset_hours=12)
        _flag_thread_gaming(window_end=now + timedelta(hours=1))
        thread.refresh_from_db()
        self.assertEqual(thread.bonus_xp_computed, 0)
        self.assertNotEqual(thread.bonus_xp_flag_reason, "")

    def test_does_not_flag_thread_concluded_after_24h(self):
        thread = _make_thread(creator=self.char1)
        now = self._set_thread_times(thread, created_hours_ago=50, concluded_offset_hours=30)
        _flag_thread_gaming(window_end=now + timedelta(hours=1))
        thread.refresh_from_db()
        self.assertEqual(thread.bonus_xp_computed, 3)
        self.assertEqual(thread.bonus_xp_flag_reason, "")

    def test_already_flagged_threads_skipped(self):
        thread = _make_thread(creator=self.char1)
        now = self._set_thread_times(thread, created_hours_ago=6, concluded_offset_hours=6)
        PlotThread.objects.filter(pk=thread.pk).update(bonus_xp_flag_reason="already flagged")
        _flag_thread_gaming(window_end=now + timedelta(hours=1))
        thread.refresh_from_db()
        # Already-flagged threads are excluded from queryset → bonus_xp_computed unchanged
        self.assertEqual(thread.bonus_xp_computed, 3)

    def test_zero_bonus_threads_skipped(self):
        thread = _make_thread(creator=self.char1)
        self._set_thread_times(thread, created_hours_ago=6, concluded_offset_hours=6)
        PlotThread.objects.filter(pk=thread.pk).update(bonus_xp_computed=0)
        now = timezone.now()
        _flag_thread_gaming(window_end=now + timedelta(hours=1))
        thread.refresh_from_db()
        self.assertEqual(thread.bonus_xp_flag_reason, "")


# ---------------------------------------------------------------------------
# XP Collectors (requires evennia_xp)
# ---------------------------------------------------------------------------


def _collector_multiplier(source, **context):
    from evennia_plots.integrations.gating import resolve_xp_multiplier

    return Decimal("2") * resolve_xp_multiplier(source, **context)


def _collector_paused(source, **context):
    return Decimal("0")


@unittest.skipUnless(apps.is_installed("evennia_xp"), "requires evennia_xp")
class TestCollectors(EvenniaTest):
    @override_settings(XP_MULTIPLIER_RESOLVER="evennia_plots.tests._collector_multiplier")
    def test_collector_uses_configured_xp_resolver(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses

        thread, now = self._make_concluded_thread_with_bonus(bonus=3)
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        awards = list(collect_thread_bonuses(now + timedelta(hours=1)))
        self.assertEqual(len(awards), 1)
        self.assertEqual(awards[0].amount, Decimal("6"))
        self.assertEqual(awards[0].multiplier, Decimal("2"))

    @override_settings(XP_MULTIPLIER_RESOLVER="evennia_plots.tests._collector_paused")
    def test_configured_resolver_can_pause_thread_awards(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses

        thread, now = self._make_concluded_thread_with_bonus(bonus=3)
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        self.assertEqual(list(collect_thread_bonuses(now + timedelta(hours=1))), [])

    def _make_concluded_thread_with_bonus(self, bonus=3):
        now = timezone.now()
        thread = _make_thread(creator=self.char1)
        PlotThread.objects.filter(pk=thread.pk).update(
            status=PlotThread.Status.CONCLUDED,
            bonus_xp_computed=bonus,
            bonus_xp_awarded=False,
            concluded_at=now,
        )
        return thread, now

    def test_yields_award_for_concluded_thread(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses

        thread, now = self._make_concluded_thread_with_bonus(bonus=3)
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        awards = list(collect_thread_bonuses(window_end=now + timedelta(hours=1)))
        self.assertGreater(len(awards), 0)
        self.assertEqual(awards[0].character_id, self.char1.pk)

    def test_creates_plot_bonus_credit(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses

        thread, now = self._make_concluded_thread_with_bonus(bonus=2)
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        list(collect_thread_bonuses(window_end=now + timedelta(hours=1)))
        self.assertTrue(
            PlotBonusCredit.objects.filter(thread=thread, character_id=self.char1.pk).exists()
        )

    def test_idempotent_when_xplog_already_has_credit(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses
        from evennia_xp.models import XPLog

        thread, now = self._make_concluded_thread_with_bonus(bonus=2)
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        window_end = now + timedelta(hours=1)

        # First run creates the credit and yields awards.
        awards_first = list(collect_thread_bonuses(window_end))
        self.assertGreater(len(awards_first), 0)
        credit = PlotBonusCredit.objects.get(thread=thread, character_id=self.char1.pk)

        # Simulate the batch having written the XPLog for that credit.
        XPLog.objects.create(
            character_id=self.char1.pk,
            source_type=XPLog.SourceType.THREAD_BONUS,
            source_ref_id=credit.pk,
            amount=Decimal("2"),
        )

        # Second run with the credit already in XPLog → no awards.
        awards_second = list(collect_thread_bonuses(window_end))
        self.assertEqual(len(awards_second), 0)

    def test_downtime_arc_suppresses_yield(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses

        arc = _make_arc(creator=self.char1, arc_type=PlotArc.ArcType.DOWNTIME)
        arc.is_current = True
        arc.save(update_fields=["is_current"])

        thread, now = self._make_concluded_thread_with_bonus(bonus=3)
        PlotParticipant.objects.create(
            thread=thread, character=self.char1, character_name=self.char1.key
        )
        # Downtime arc → thread_bonus multiplier is 0 → bonus_xp_should_award=False
        awards = list(collect_thread_bonuses(window_end=now + timedelta(hours=1)))
        self.assertEqual(len(awards), 0)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


class TestCmdPlot(EvenniaCommandTest):
    def test_create_makes_thread(self):
        before = PlotThread.objects.count()
        self.call(CmdPlot(), "/create My Thread", caller=self.char1)
        self.assertEqual(PlotThread.objects.count(), before + 1)

    def test_create_outputs_success_message(self):
        result = self.call(CmdPlot(), "/create My Thread", caller=self.char1)
        self.assertIn("Created", result)
        self.assertIn("My Thread", result)

    def test_create_requires_name(self):
        result = self.call(CmdPlot(), "/create", caller=self.char1)
        self.assertIn("Usage", result)

    def test_conclude_sets_thread_status(self):
        thread = _make_thread("ConcTest", creator=self.char1, status="active")
        self.call(CmdPlot(), f"/conclude #{thread.plot_number}", caller=self.char1)
        thread.refresh_from_db()
        self.assertEqual(thread.status, PlotThread.Status.CONCLUDED)

    def test_conclude_outputs_bonus_xp(self):
        thread = _make_thread("BonusTest", creator=self.char1, status="active")
        result = self.call(CmdPlot(), f"/conclude #{thread.plot_number}", caller=self.char1)
        self.assertIn("Bonus XP", result)

    def test_conclude_checklist_uses_scoped_sources_and_distinct_scene_ids(self):
        from evennia_plots import threads
        from evennia_plots.models import StoryCalendarLink, StorySceneLink

        plot = _make_thread("Scoped bonus", creator=self.char1, status="active")
        story = threads.add_thread(plot, self.char1, "Scoped awards")
        StoryCalendarLink.objects.create(story_thread=story, event_id=55, advance_notice_met=True)
        StorySceneLink.objects.create(story_thread=story, scene_id=66)
        ScenePlotLink.objects.create(thread=plot, scene_id=66)
        result = self.call(CmdPlot(), f"/conclude #{plot.plot_number}", caller=self.char1)
        self.assertIn("3/5", result)
        self.assertIn("calendar event with 1+ week advance notice", result)
        self.assertNotIn("multiple linked scenes", result)

    def test_invite_adds_character_to_invite_list(self):
        thread = _make_thread("InviteTest", creator=self.char1, status="active")
        self.call(CmdPlot(), f"/invite #{thread.plot_number}={self.char2.key}", caller=self.char1)
        thread.refresh_from_db()
        self.assertIn(self.char2, thread.invited_characters.all())

    def test_bare_list_returns_non_empty_output(self):
        _make_thread("Visible", creator=self.char1, status="active", privacy="public")
        result = self.call(CmdPlot(), "", caller=self.char1)
        self.assertTrue(len(result) > 0)

    def test_screenreader_fallback_non_empty(self):
        _make_thread("SR Thread", creator=self.char1, status="active", privacy="public")
        with patch("evennia_plots.commands.uses_screenreader", return_value=True):
            result = self.call(CmdPlot(), "", caller=self.char1)
        self.assertTrue(len(result) > 0)


class TestCmdArc(EvenniaCommandTest):
    def test_setcurrent_sets_is_current(self):
        arc = _make_arc("Current Arc", creator=self.char1)
        self.call(CmdArc(), f"/current #{arc.arc_number}", caller=self.char1)
        arc.refresh_from_db()
        self.assertTrue(arc.is_current)

    def test_setcurrent_demotes_existing_current(self):
        old = _make_arc("Old", creator=self.char1)
        old.is_current = True
        old.save(update_fields=["is_current"])

        new = _make_arc("New", creator=self.char1)
        self.call(CmdArc(), f"/current #{new.arc_number}", caller=self.char1)

        old.refresh_from_db()
        new.refresh_from_db()
        self.assertFalse(old.is_current)
        self.assertTrue(new.is_current)

    def test_setcurrent_non_staff_denied(self):
        arc = _make_arc("Restricted", creator=self.char1)
        result = self.call(CmdArc(), f"/current #{arc.arc_number}", caller=self.char2)
        self.assertIn("permission", result.lower())

    def test_create_arc_makes_arc(self):
        before = PlotArc.objects.count()
        self.call(CmdArc(), "/create New Arc", caller=self.char1)
        self.assertEqual(PlotArc.objects.count(), before + 1)


class TestCmdHook(EvenniaCommandTest):
    def test_hook_appends_to_thread_hook_log(self):
        thread = _make_thread("HookTest", creator=self.char1, status="active")
        self.call(CmdHook(), f"#{thread.plot_number}={self.char2.key}", caller=self.char1)
        thread.refresh_from_db()
        self.assertEqual(len(thread.hook_log), 1)

    def test_hook_records_staff_and_target_names(self):
        thread = _make_thread("HookLog", creator=self.char1, status="active")
        self.call(CmdHook(), f"#{thread.plot_number}={self.char2.key}", caller=self.char1)
        thread.refresh_from_db()
        entry = thread.hook_log[0]
        self.assertIn("staff", entry)
        self.assertIn("target", entry)

    def test_hook_non_staff_denied(self):
        thread = _make_thread("HookDenied", creator=self.char1, status="active")
        result = self.call(CmdHook(), f"#{thread.plot_number}={self.char1.key}", caller=self.char2)
        self.assertIn("permission", result.lower())

    def test_hook_rejects_private_thread(self):
        thread = _make_thread("PrivateHook", creator=self.char1, status="active", privacy="private")
        result = self.call(CmdHook(), f"#{thread.plot_number}={self.char2.key}", caller=self.char1)
        self.assertIn("private", result.lower())


# ---------------------------------------------------------------------------
# Web privacy
# ---------------------------------------------------------------------------


class TestWebPrivacy(EvenniaTest):
    def _anon_request(self, path="/"):
        from django.contrib.auth.models import AnonymousUser

        req = RequestFactory().get(path)
        req.user = AnonymousUser()
        return req

    def test_private_thread_excluded_from_detail_queryset(self):
        from evennia_plots.views import PlotDetailView

        private = _make_thread("Secret", creator=self.char1, status="active", privacy="private")
        view = PlotDetailView()
        view.request = self._anon_request(f"/plots/{private.pk}/")
        self.assertFalse(view.get_queryset().filter(pk=private.pk).exists())

    def test_public_thread_included_in_detail_queryset(self):
        from evennia_plots.views import PlotDetailView

        public = _make_thread("Open", creator=self.char1, status="active", privacy="public")
        view = PlotDetailView()
        view.request = self._anon_request(f"/plots/{public.pk}/")
        self.assertTrue(view.get_queryset().filter(pk=public.pk).exists())

    def test_invite_only_thread_included_in_detail_queryset(self):
        from evennia_plots.views import PlotDetailView

        invite = _make_thread("Invite", creator=self.char1, status="active", privacy="invite_only")
        view = PlotDetailView()
        view.request = self._anon_request(f"/plots/{invite.pk}/")
        self.assertTrue(view.get_queryset().filter(pk=invite.pk).exists())


# ---------------------------------------------------------------------------
# Template compile checks (14 templates)
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=__name__)
class TestWebPagesRender(EvenniaTest):
    """
    Render every plots page for real.

    This class used to only call get_template() on each of the fourteen files.
    Compiling a template resolves no {% extends %} or {% include %} target, so
    all fourteen compiled cleanly while every one of them named partials under
    "website/partials/" — paths this contrib does not ship, Evennia does not
    ship, and no game is told to create. Every form page and every empty state
    was a guaranteed TemplateDoesNotExist 500. Each case here calls
    response.render(), which is the only check that would have caught it.

    RequestFactory + direct view invocation rather than Django's TestClient,
    because the TestClient trips an Evennia template-context RecursionError on
    authenticated HTML pages.

    EvenniaTest defaults: account/char1 = Developer (staff); account2/char2 =
    non-staff. Bare test accounts have no sessions, so get_all_puppets()
    returns [] — every case that needs a character patches it.
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.thread = _make_thread("The Salt Road", creator=self.char1, status="active")
        self.arc = _make_arc("Winter Campaign", creator=self.char1)
        self.tag = PlotTag.objects.create(name="Intrigue", is_major=True)
        self.update = PlotUpdate.create_update(
            parent=self.thread, author=self.char1, content="The caravan set out."
        )

    def _render_response(self, view, *, path_="/plots/", user=None, puppet=None, **kwargs):
        request = self.factory.get(path_)
        request.user = AnonymousUser() if user is None else user
        # Evennia's general_context processor reads request.session["puppet"]
        # for any authenticated user, and RequestFactory attaches no session.
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        if puppet is None:
            response = view.as_view()(request, **kwargs)
        else:
            with patch.object(user, "get_all_puppets", return_value=[puppet]):
                response = view.as_view()(request, **kwargs)
        return response.render()

    def _render(self, view, **kwargs):
        html = self._render_response(view, **kwargs).content.decode()
        self.assertIn("evennia_plots/css/evennia_plots.css", html)
        return html

    def _as_owner(self, view, **kwargs):
        """Render an authoring page as account/char1, who created the fixtures."""
        return self._render(view, user=self.account, puppet=self.char1, **kwargs)

    # -- read-only pages ----------------------------------------------------

    def test_thread_list_renders_active_threads(self):
        html = self._render(PlotListView)
        self.assertIn("Plots", html)
        self.assertIn("The Salt Road", html)
        self.assertIn(f'href="/plots/{self.thread.pk}/"', html)
        self.assertRegex(
            html,
            r'<input[^>]*id="id_tag_filter"[^>]*class="form-control form-control-sm evennia-plots-filter-control"',
        )
        self.assertNotRegex(html, r'<input[^>]*class="[^"]*"[^>]*class=')

    def test_plot_tables_count_only_distinct_scenes_for_the_selected_viewer(self):
        if not apps.is_installed("evennia_scenes"):
            self.skipTest("optional Scenes package is absent")
        from evennia_plots import threads
        from evennia_plots.models import StorySceneLink
        from evennia_scenes.models import Scene, SceneParticipant

        self.thread.arc = self.arc
        self.thread.save(update_fields=["arc"])
        public = threads.add_thread(self.thread, self.char1, "Visible scope")
        restricted = threads.add_thread(self.thread, self.char1, "Restricted scope")
        restricted.status = "requested"
        restricted.save(update_fields=["status"])
        private = Scene.objects.create(title="Private scene", privacy=Scene.Privacy.VIEW_PRIVATE)
        SceneParticipant.objects.create(scene=private, character=self.char2, is_invited=True)
        visible = Scene.objects.create(title="Scoped-only scene")
        hidden = Scene.objects.create(title="Public scene in a restricted scope")
        shared = Scene.objects.create(title="Scene in both scopes")
        ScenePlotLink.objects.create(thread=self.thread, scene_id=private.pk)
        ScenePlotLink.objects.create(thread=self.thread, scene_id=shared.pk)
        StorySceneLink.objects.create(story_thread=public, scene_id=visible.pk)
        StorySceneLink.objects.create(story_thread=restricted, scene_id=hidden.pk)
        StorySceneLink.objects.create(story_thread=public, scene_id=shared.pk)
        from evennia.utils.create import create_object

        alt = create_object("evennia.DefaultCharacter", key="Scene-count alt", nohome=True)
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.account2.characters.add(alt)

        for view, kwargs in ((PlotListView, {}), (PlotArcDetailView, {"pk": self.arc.pk})):
            for user, puppet, expected in (
                (None, None, 2),
                (self.account2, self.char2, 3),
                (self.account2, alt, 2),
                (self.account, self.char1, 4),
            ):
                with self.subTest(view=view.__name__, puppet=puppet):
                    response = self._render_response(view, user=user, puppet=puppet, **kwargs)
                    self.assertIn(f">Scenes</span>{expected}</td>", response.content.decode())
                    self.assertEqual(response["Cache-Control"], "private, no-store")

    @override_settings(PLOTS_SCENES_APP_LABEL="missing_scenes")
    def test_plot_tables_count_zero_when_scenes_is_unavailable(self):
        self.thread.arc = self.arc
        self.thread.save(update_fields=["arc"])
        ScenePlotLink.objects.create(thread=self.thread, scene_id=500)
        for view, kwargs in ((PlotListView, {}), (PlotArcDetailView, {"pk": self.arc.pk})):
            response = self._render_response(view, **kwargs)
            self.assertIn(">Scenes</span>0</td>", response.content.decode())

    @override_settings(PLOTS_SCENES_APP_LABEL="custom_scenes")
    def test_plot_tables_use_custom_scene_visibility_without_stock_scenes(self):
        from evennia.utils.create import create_object

        from evennia_plots import threads
        from evennia_plots.models import StorySceneLink

        class CustomScene:
            _meta = SimpleNamespace(app_config=SimpleNamespace(name="custom_game.scenes"))
            Privacy = SimpleNamespace(VIEW_PRIVATE="invited")
            WEB_READABLE_PRIVACY = ("published",)

            def __init__(self, privacy, *, archived=False, invited=None):
                self.privacy = privacy
                self.is_archived = archived
                self.participants = SimpleNamespace(
                    filter=lambda character_id, is_invited: SimpleNamespace(
                        exists=lambda: is_invited and invited == character_id
                    )
                )

        scenes = {
            501: CustomScene("published"),
            502: CustomScene("invited", invited=self.char2.pk),
            503: CustomScene("published", archived=True),
            504: CustomScene("unknown", invited=self.char2.pk),
            505: CustomScene("published"),
            507: CustomScene("invited"),
            508: CustomScene("invited"),
            509: CustomScene("invited"),
        }
        scenes[507].participants = [self.char2.pk]
        scenes[508].participants = SimpleNamespace(filter=lambda **_: [self.char2.pk])
        scenes[509].participants = SimpleNamespace(filter=lambda predicate: predicate)
        CustomScene.objects = SimpleNamespace(
            in_bulk=lambda ids: {pk: scenes[pk] for pk in ids if pk in scenes}
        )
        self.thread.arc = self.arc
        self.thread.save(update_fields=["arc"])
        open_story = threads.add_thread(self.thread, self.char1, "Open scope")
        restricted_story = threads.add_thread(self.thread, self.char1, "Restricted scope")
        restricted_story.status = "requested"
        restricted_story.save(update_fields=["status"])
        for scene_id in (501, 502, 503, 504, 506, 507, 508, 509):
            ScenePlotLink.objects.create(thread=self.thread, scene_id=scene_id)
        StorySceneLink.objects.create(story_thread=open_story, scene_id=501)
        StorySceneLink.objects.create(story_thread=restricted_story, scene_id=505)

        alt = create_object("evennia.DefaultCharacter", key="Uninvited scene viewer", nohome=True)
        self.account2.characters.add(self.char2)
        self.account2.characters.add(alt)
        modules = {
            "evennia_scenes": None,
            "evennia_scenes.permissions": None,
            "evennia_scenes.commands": None,
        }
        with (
            patch("evennia_plots.linked_subjects.apps") as registry,
            patch.dict("sys.modules", modules),
        ):
            registry.get_model.return_value = CustomScene
            for view, kwargs in ((PlotListView, {}), (PlotArcDetailView, {"pk": self.arc.pk})):
                for user, puppet, expected in (
                    (None, None, 1),
                    (self.account2, self.char2, 2),
                    (self.account2, alt, 1),
                ):
                    with self.subTest(view=view.__name__, puppet=puppet):
                        response = self._render_response(view, user=user, puppet=puppet, **kwargs)
                        self.assertIn(f">Scenes</span>{expected}</td>", response.content.decode())
                        self.assertEqual(response["Cache-Control"], "private, no-store")
            registry.get_model.assert_called_with("custom_scenes", "Scene")

    def test_thread_list_renders_its_empty_state(self):
        PlotThread.objects.all().delete()
        # The empty state is an {% include %} of a partial. Compiling the
        # template never resolves that target; only rendering does.
        self.assertIn("No active plots.", self._render(PlotListView))

    def test_filtered_thread_list_renders_its_own_empty_state(self):
        html = self._render(PlotListView, path_="/plots/?tag=nosuchtag")
        self.assertIn("No active plots with that tag.", html)

    def test_thread_detail_renders_updates(self):
        html = self._render(PlotDetailView, path_=f"/plots/{self.thread.pk}/", pk=self.thread.pk)
        self.assertIn("The Salt Road", html)
        self.assertIn("The caravan set out.", html)

    def test_missing_creator_uses_the_web_attribution_placeholder(self):
        self.thread.creator = None
        self.thread.creator_name = "Unknown"
        self.thread.save(update_fields=["creator", "creator_name"])
        html = self._render(PlotDetailView, pk=self.thread.pk)
        self.assertIn("Unattributed", html)
        self.assertNotIn(">Unknown<", html)

    def test_a_character_named_unknown_keeps_their_attribution(self):
        self.thread.creator_name = "Unknown"
        self.thread.save(update_fields=["creator_name"])
        html = self._render(PlotDetailView, pk=self.thread.pk)
        self.assertIn(">Unknown<", html)

    def test_player_thread_detail_hides_status_and_privacy(self):
        html = self._render(PlotDetailView, path_=f"/plots/{self.thread.pk}/", pk=self.thread.pk)
        self.assertNotIn("Status", html)
        self.assertNotIn("Privacy", html)

    def test_staff_thread_detail_shows_status_and_privacy(self):
        html = self._render(
            PlotDetailView,
            path_=f"/plots/{self.thread.pk}/",
            user=self.account,
            puppet=self.char1,
            pk=self.thread.pk,
        )
        self.assertIn("Status", html)
        self.assertIn("Privacy", html)

    def test_thread_detail_renders_without_updates(self):
        bare = _make_thread("Quiet Thread", creator=self.char1, status="active")
        html = self._render(PlotDetailView, path_=f"/plots/{bare.pk}/", pk=bare.pk)
        self.assertIn("No narrative updates yet.", html)

    def test_arc_detail_renders_member_threads(self):
        self.thread.arc = self.arc
        self.thread.save()
        html = self._render(PlotArcDetailView, path_=f"/plots/arc/{self.arc.pk}/", pk=self.arc.pk)
        self.assertIn("Winter Campaign", html)
        self.assertIn("The Salt Road", html)

    def test_arc_detail_renders_its_empty_states(self):
        html = self._render(PlotArcDetailView, path_=f"/plots/arc/{self.arc.pk}/", pk=self.arc.pk)
        self.assertIn("No narrative updates yet.", html)
        self.assertIn("No plots in this arc yet.", html)

    def test_tag_index_renders_major_and_minor_tags(self):
        PlotTag.objects.create(name="Smuggling", is_major=False)
        html = self._render(PlotTagListView, path_="/plots/tags/")
        self.assertIn("Plot Tags", html)
        self.assertIn("Intrigue", html)
        self.assertIn("Smuggling", html)

    def test_tag_index_renders_its_empty_state(self):
        PlotTag.objects.all().delete()
        self.assertIn("No tags yet.", self._render(PlotTagListView, path_="/plots/tags/"))

    # -- thread authoring ---------------------------------------------------

    def test_thread_create_form_renders(self):
        html = self._as_owner(PlotCreateView, path_="/plots/new/")
        self.assertIn("Start a New Plot", html)
        self.assertIn("id_name", html)
        self.assertIn('name="csrfmiddlewaretoken"', html)

    def _post_plot(self, view, **kwargs):
        request = self.factory.post(
            "/plots/",
            {
                "name": "Posted plot",
                "description": "Edited",
                "privacy": "private",
                "contribution_policy": "open",
            },
        )
        request.user = self.account2
        self.account2.characters.add(self.char2)
        return view.as_view()(request, **kwargs)

    def test_plot_create_then_edit_posts_succeed_for_owner(self):
        response = self._post_plot(PlotCreateView)
        self.assertEqual(response.status_code, 302)
        plot = PlotThread.objects.get(name="Posted plot")
        self.assertTrue(plot.is_owner(self.char2))
        PlotThread.objects.filter(pk=plot.pk).update(name="First name", privacy="public")
        response = self._post_plot(PlotEditView, pk=plot.pk)
        self.assertEqual(response.status_code, 302)
        plot.refresh_from_db()
        self.assertEqual((plot.name, plot.privacy), ("Posted plot", "private"))

    def test_stale_web_editor_cannot_change_privacy_or_prune_follows(self):
        from django.core.exceptions import PermissionDenied

        from evennia_plots import threads
        from evennia_plots.follows import change_follow
        from evennia_plots.models import PlotFollow

        threads.add_owner(self.thread, self.char1, self.char2)
        change_follow(self.thread, self.char2)
        original = PlotEditView.check_permission

        def lose_owner_after_preflight(view, character_id, target):
            original(view, character_id, target)
            threads.remove_owner(self.thread, self.char1, self.char2)

        with (
            patch.object(PlotEditView, "check_permission", lose_owner_after_preflight),
            self.assertRaises(PermissionDenied),
        ):
            self._post_plot(PlotEditView, pk=self.thread.pk)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.privacy, "public")
        self.assertFalse(self.thread.is_owner(self.char2))
        self.assertTrue(PlotFollow.objects.filter(plot=self.thread, character=self.char2).exists())

    def test_thread_edit_form_renders_with_the_existing_thread(self):
        html = self._as_owner(
            PlotEditView, path_=f"/plots/{self.thread.pk}/edit/", pk=self.thread.pk
        )
        self.assertIn("Edit Plot: The Salt Road", html)
        self.assertIn(f'action="/plots/{self.thread.pk}/edit/"', html)

    def test_invite_form_renders_its_empty_roster(self):
        html = self._as_owner(
            PlotInviteView, path_=f"/plots/{self.thread.pk}/invite/", pk=self.thread.pk
        )
        self.assertIn("Manage Invites: The Salt Road", html)
        self.assertIn("No characters are currently invited.", html)

    def test_invite_form_lists_invited_characters(self):
        self.thread.invited_characters.add(self.char2)
        html = self._as_owner(
            PlotInviteView, path_=f"/plots/{self.thread.pk}/invite/", pk=self.thread.pk
        )
        self.assertIn(self.char2.key, html)

    # -- updates ------------------------------------------------------------

    def test_update_create_form_renders(self):
        html = self._as_owner(
            PlotUpdateCreateView,
            path_=f"/plots/{self.thread.pk}/updates/new/",
            pk=self.thread.pk,
        )
        self.assertIn("id_content", html)
        self.assertIn('name="csrfmiddlewaretoken"', html)

    def test_update_edit_form_renders_with_the_existing_content(self):
        html = self._as_owner(
            PlotUpdateEditView,
            path_=f"/plots/{self.thread.pk}/updates/{self.update.pk}/edit/",
            pk=self.thread.pk,
            update_id=self.update.pk,
        )
        self.assertIn("The caravan set out.", html)

    def test_update_history_renders_its_empty_state(self):
        html = self._as_owner(
            PlotUpdateHistoryView,
            path_=f"/plots/{self.thread.pk}/updates/{self.update.pk}/history/",
            pk=self.thread.pk,
            update_id=self.update.pk,
        )
        self.assertIn("No edits recorded yet.", html)

    def test_update_history_renders_versions_with_diff_links(self):
        # The history table lists version metadata and links out to the diff;
        # the snapshot text itself lives on the diff page.
        version = PlotUpdateVersion.create_version(
            parent=self.update, content="An earlier telling.", editor=self.char1
        )
        html = self._as_owner(
            PlotUpdateHistoryView,
            path_=f"/plots/{self.thread.pk}/updates/{self.update.pk}/history/",
            pk=self.thread.pk,
            update_id=self.update.pk,
        )
        self.assertIn(f"v{version.version_number}", html)
        self.assertIn(self.char1.key, html)
        self.assertIn(
            f"/plots/{self.thread.pk}/updates/{self.update.pk}/diff/{version.version_number}/",
            html,
        )

    def test_update_diff_renders_both_sides(self):
        version = PlotUpdateVersion.create_version(
            parent=self.update, content="An earlier telling.", editor=self.char1
        )
        html = self._as_owner(
            PlotUpdateDiffView,
            path_=(
                f"/plots/{self.thread.pk}/updates/{self.update.pk}/diff/{version.version_number}/"
            ),
            pk=self.thread.pk,
            update_id=self.update.pk,
            version_number=version.version_number,
        )
        self.assertIn("An earlier telling.", html)
        self.assertIn("The caravan set out.", html)

    def _history_pages(self, update_type):
        """Yield both history pages of an update char1 wrote and later edited."""
        update = PlotUpdate.create_update(self.thread, self.char1, "Old text", update_type)
        update.edit("New text", snapshot_editor=self.char1)
        kwargs = {"pk": update.thread_id, "update_id": update.pk}
        yield PlotUpdateHistoryView, kwargs
        yield PlotUpdateDiffView, {**kwargs, "version_number": 1}

    def test_update_history_opens_for_its_author_participants_and_staff_only(self):
        from evennia.utils.create import create_object

        def character(key, account=self.account2):
            made = create_object("evennia.DefaultCharacter", key=key, nohome=True)
            account.characters.add(made)
            return made

        stranger = character("Stranger")
        invited, participant, owner = (character(k) for k in ("Invited", "Player", "Owner"))
        self.thread.invited_characters.add(invited)
        PlotParticipant.objects.create(thread=self.thread, character=participant)
        PlotOwner.objects.create(plot=self.thread, character=owner)
        writer = character("Writer")

        for update_type in ("ic", "ooc"):
            for view, kwargs in self._history_pages(update_type):
                PlotUpdate.objects.filter(pk=kwargs["update_id"]).update(author=writer)
                for user, puppet in ((None, None), (self.account2, stranger)):
                    with (
                        self.subTest(view=view.__name__, type=update_type, puppet=puppet),
                        self.assertRaises(Http404),
                    ):
                        self._render_response(view, user=user, puppet=puppet, **kwargs)
                readers = [(self.account2, c) for c in (writer, invited, participant, owner)]
                # Staff who have no part in the plot.
                readers.append((self.account, character("Helper", self.account)))
                for user, puppet in readers:
                    with self.subTest(view=view.__name__, type=update_type, puppet=puppet):
                        response = self._render_response(view, user=user, puppet=puppet, **kwargs)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_a_private_plots_update_history_is_not_on_the_web(self):
        pages = [page for kind in ("ic", "ooc") for page in self._history_pages(kind)]
        PlotThread.objects.filter(pk=self.thread.pk).update(privacy="private")
        PlotOwner.objects.get_or_create(plot=self.thread, character=self.char2)
        for view, kwargs in pages:
            for user, puppet in (
                (None, None),
                (self.account2, self.char2),
                (self.account, self.char1),
            ):
                with (
                    self.subTest(view=view.__name__, puppet=puppet),
                    self.assertRaises(Http404),
                ):
                    self._render_response(view, user=user, puppet=puppet, **kwargs)
        kwargs = {"pk": self.thread.pk, "update_id": self.update.pk}
        html = self._as_owner(PlotUpdateEditView, **kwargs)
        self.assertNotIn(f"/updates/{self.update.pk}/history/", html)

    # -- arcs and tags (staff) ----------------------------------------------

    def test_arc_list_renders_for_staff(self):
        html = self._as_owner(PlotArcListView, path_="/plots/arcs/")
        self.assertIn("Plot Arcs", html)
        self.assertIn("Winter Campaign", html)

    def test_arc_list_renders_its_empty_state(self):
        PlotArc.objects.all().delete()
        self.assertIn("No plot arcs found.", self._as_owner(PlotArcListView, path_="/plots/arcs/"))

    def test_arc_list_second_page_keeps_both_filters(self):
        for number in range(21):
            arc = _make_arc(f"Lull {number}", creator=self.char1, arc_type="downtime")
            PlotArc.objects.filter(pk=arc.pk).update(status="concluded")
        # Each matches one filter only.
        _make_arc("Current Rest", creator=self.char1, arc_type="downtime")
        PlotArc.objects.filter(pk=self.arc.pk).update(status="concluded")
        filters = "?status=concluded&arc_type=downtime"
        html = self._as_owner(PlotArcListView, path_=f"/plots/arcs/{filters}")
        self.assertIn('href="?status=concluded&amp;arc_type=downtime&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 arcs", html)
        for page in ("2", "99"):
            with self.subTest(page=page):
                html = self._as_owner(PlotArcListView, path_=f"/plots/arcs/{filters}&page={page}")
                self.assertIn("Page 2 of 2 · 21 arcs", html)
                self.assertEqual(html.count("Lull "), 1)
                self.assertNotIn("Current Rest", html)
                self.assertNotIn("Winter Campaign", html)

    def test_arc_create_form_renders(self):
        html = self._as_owner(PlotArcCreateView, path_="/plots/arc/new/")
        self.assertIn("Create Plot Arc", html)
        self.assertIn('action="/plots/arc/new/"', html)

    def test_arc_edit_form_renders_with_the_existing_arc(self):
        html = self._as_owner(
            PlotArcEditView, path_=f"/plots/arc/{self.arc.pk}/edit/", pk=self.arc.pk
        )
        self.assertIn("Edit Arc: Winter Campaign", html)
        # The arc form exposes the per-source XP multiplier overrides.
        self.assertIn("id_xp_mult_rp_session", html)

    def test_tag_create_form_renders_the_existing_major_tags(self):
        html = self._as_owner(PlotTagCreateView, path_="/plots/tags/new/")
        self.assertIn("Create Plot Tag (Major)", html)
        self.assertIn("Intrigue", html)


# ---------------------------------------------------------------------------
# API privacy (requires djangorestframework)
# ---------------------------------------------------------------------------


class TestAPIPrivacy(EvenniaTest):
    def setUp(self):
        super().setUp()
        try:
            from rest_framework.test import APIRequestFactory, force_authenticate

            self._api_factory = APIRequestFactory()
            self._force_authenticate = force_authenticate
            self._no_drf = False
        except ImportError:
            self._no_drf = True

    def _skip_if_no_drf(self):
        if self._no_drf:
            self.skipTest("requires djangorestframework")

    def _get_list_ids(self, user):
        from evennia_plots.api.views import PlotThreadViewSet

        request = self._api_factory.get("/api/v1/plots/")
        self._force_authenticate(request, user=user)
        view = PlotThreadViewSet.as_view({"get": "list"})
        response = view(request)
        data = response.data
        if isinstance(data, dict) and "results" in data:
            return {item["id"] for item in data["results"]}
        return {item["id"] for item in data}

    def test_private_thread_hidden_from_non_staff(self):
        self._skip_if_no_drf()
        _make_thread("Public", creator=self.char1, status="active", privacy="public")
        private = _make_thread("Secret", creator=self.char1, status="active", privacy="private")
        ids = self._get_list_ids(user=self.account2)
        self.assertNotIn(private.pk, ids)

    def test_proposed_thread_hidden_from_non_staff(self):
        self._skip_if_no_drf()
        proposed = _make_thread("Proposed", creator=self.char1, privacy="public")
        ids = self._get_list_ids(user=self.account2)
        self.assertNotIn(proposed.pk, ids)

    def test_active_public_thread_visible_to_non_staff(self):
        self._skip_if_no_drf()
        active = _make_thread(
            "Active Public", creator=self.char1, status="active", privacy="public"
        )
        ids = self._get_list_ids(user=self.account2)
        self.assertIn(active.pk, ids)

    def test_staff_sees_private_threads(self):
        self._skip_if_no_drf()
        private = _make_thread(
            "StaffSecret", creator=self.char1, status="active", privacy="private"
        )
        ids = self._get_list_ids(user=self.account)
        self.assertIn(private.pk, ids)


class TestWebCharacterWithoutLiveSession(EvenniaTest):
    """Regression: a website visitor need not be connected in-game.

    The resolver returned the first live puppet, so an account browsing the
    site without a game session had no character and every write was denied.
    """

    def test_roster_character_resolves_without_a_live_puppet(self):
        from evennia_plots.permissions import get_character_id, require_character

        self.account2.characters.add(self.char2)
        self.assertEqual(get_character_id(self.account2), self.char2.pk)
        from types import SimpleNamespace

        request = SimpleNamespace(user=self.account2)
        self.assertEqual(require_character(request), self.char2.pk)


class TestAuthoringNamesTheActingCharacter(EvenniaTest):
    """Authoring pages get ``acting_character``, which the form names as "Posting as"."""

    def test_context_carries_the_character_the_write_will_use(self):
        from django.test import RequestFactory
        from django.views.generic import TemplateView

        from evennia_plots.authoring import AuthoringMixin

        class Probe(AuthoringMixin, TemplateView):
            template_name = "unused.html"

        self.account2.characters.add(self.char2)
        request = RequestFactory().get("/")
        request.user = self.account2
        view = Probe()
        view.setup(request)
        context = view.get_context_data()
        self.assertEqual(context["acting_character"], self.char2)
        self.assertEqual(context["acting_character"].pk, view.get_character())


# ---------------------------------------------------------------------------
# Maps room panel: "Plots here" (integrations/maps.py)
# ---------------------------------------------------------------------------


@unittest.skipUnless(apps.is_installed("evennia_scenes"), "requires evennia_scenes")
@patch("evennia_plots.integrations.maps._thread_url", lambda pk: f"/plots/{pk}/")
class TestMapsRoomPanelPlots(EvenniaTest):
    """Threads touch a room through scenes held there; each domain keeps its privacy."""

    def setUp(self):
        super().setUp()
        self.Scene = apps.get_model("evennia_scenes", "Scene")

    def _thread(self, name, *, privacy="public", status=PlotThread.Status.ACTIVE, arc=None):
        thread = PlotThread.create_thread(name, self.char1, privacy=privacy)
        thread.status = status
        thread.arc = arc
        thread.save()
        return thread

    def _scene_in(self, room, thread, privacy="public"):
        scene = self.Scene.objects.create(room=room, privacy=privacy, title="A scene")
        ScenePlotLink.create_link(scene, thread)
        return scene

    def _section(self, *, staff=False, room=None):
        from evennia_plots.integrations.maps import provide_detail

        room = room or self.room1
        return provide_detail(sender=None, room_id=room.id, room=room, staff=staff).get("plots")

    def test_a_thread_with_a_scene_here_is_listed(self):
        arc = PlotArc.create_arc("The Long Night", self.char1)
        thread = self._thread("Bells at Dusk", arc=arc)
        self._scene_in(self.room1, thread)
        section = self._section()
        self.assertEqual((section["title"], section["order"]), ("Plots here", 50))
        self.assertEqual(
            section["items"],
            [
                {
                    "label": "Bells at Dusk",
                    "url": f"/plots/{thread.pk}/",
                    "note": "part of The Long Night",
                }
            ],
        )

    def test_scenes_elsewhere_do_not_count(self):
        self._scene_in(self.room2, self._thread("Elsewhere"))
        self.assertIsNone(self._section())

    def test_a_private_scene_never_reveals_a_thread_to_players(self):
        self._scene_in(self.room1, self._thread("Quiet Pact"), privacy="view_private")
        self.assertIsNone(self._section())
        self.assertEqual(self._section(staff=True)["items"][0]["label"], "Quiet Pact")

    def test_a_private_thread_is_staff_only_and_unlinked(self):
        self._scene_in(self.room1, self._thread("Hidden Hand", privacy="private"))
        self.assertIsNone(self._section())
        item = self._section(staff=True)["items"][0]
        self.assertEqual((item["url"], item["note"]), ("", "private"))

    def test_concluded_threads_are_noted_and_proposed_ones_left_out(self):
        self._scene_in(self.room1, self._thread("Done", status=PlotThread.Status.CONCLUDED))
        self._scene_in(self.room1, self._thread("Maybe", status=PlotThread.Status.PROPOSED))
        items = self._section()["items"]
        self.assertEqual([(item["label"], item["note"]) for item in items], [("Done", "concluded")])

    def test_active_threads_come_first(self):
        self._scene_in(self.room1, self._thread("Done", status=PlotThread.Status.CONCLUDED))
        self._scene_in(self.room1, self._thread("Ongoing"))
        self.assertEqual([item["label"] for item in self._section()["items"]], ["Ongoing", "Done"])


@unittest.skipUnless(
    apps.is_installed("evennia_maps") and apps.is_installed("evennia_scenes"),
    "requires evennia_maps and evennia_scenes",
)
class TestMapsRoomPanelPlotsWiring(EvenniaTest):
    """PlotsConfig.ready() connected provide_detail to the room panel's seam."""

    def test_the_panel_collects_the_plots_section(self):
        from evennia_maps.detail import collect_sections

        Scene = apps.get_model("evennia_scenes", "Scene")
        thread = PlotThread.create_thread("Bells at Dusk", self.char1)
        thread.status = PlotThread.Status.ACTIVE
        thread.save()
        ScenePlotLink.create_link(Scene.objects.create(room=self.room1, title="A scene"), thread)
        sections = collect_sections(self.room1, staff=False, viewer=self.char2)
        self.assertIn("plots", [section["key"] for section in sections])
