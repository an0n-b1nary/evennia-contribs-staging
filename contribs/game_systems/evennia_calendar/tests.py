# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_calendar contrib.

Uses EvenniaTest which provides:
    self.char1 (key="Char"), self.char2 (key="Char2") — both in self.room1
    self.account, self.account2

This module doubles as a **test URLconf** (see ``urlpatterns`` below). Cases
that reverse a URL or render a template opt in with
``@override_settings(ROOT_URLCONF=__name__)``.

Run with:
    evennia test evennia_calendar --settings test_calendar_settings
"""

import contextlib
import datetime
import random
import unittest
from importlib import import_module
from importlib.metadata import version
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError, connection, transaction
from django.test import RequestFactory, override_settings
from django.urls import include, path
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_calendar.integrations import maps as maps_overlays
from evennia_calendar.models import (
    RSVP,
    CalendarEvent,
    CalendarNotice,
    ClusterRSVP,
    ClusterRSVPPreference,
    EventCluster,
    EventExclusion,
    EventTag,
    PriorityToken,
    SceneCalendarLink,
)
from evennia_calendar.scheduler import (
    expire_unconfirmed,
    issue_post_event_tokens,
    promote_waitlist,
    run_cluster_lottery,
    run_lottery,
)
from evennia_calendar.views import (
    CalendarEventDetailView,
    CalendarListView,
    CalendarMonthView,
    ClusterCreateView,
    ClusterDetailView,
    ClusterEditView,
    ClusterMembershipView,
    EventCancelView,
    EventCreateView,
    EventEditView,
    EventInviteView,
    EventTagCreateView,
    EventTagView,
    ExclusionManageView,
)

# ---------------------------------------------------------------------------
# Test URLconf (see the module docstring)
# ---------------------------------------------------------------------------

# The calendar templates reverse their own routes through the evennia_calendar
# namespace, so they are mounted namespaced exactly as urls.py documents.
# Evennia's own routes come along because website/base.html — which every
# calendar template extends — reverses "index" and the account routes.
urlpatterns = [
    path("calendar/", include(("evennia_calendar.urls", "evennia_calendar"))),
    *evennia_default_urlpatterns,
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _future(hours=24):
    return timezone.now() + datetime.timedelta(hours=hours)


def _past(hours=1):
    return timezone.now() - datetime.timedelta(hours=hours)


def _make_event(creator, title="Test Event", hours=48, **kwargs):
    return CalendarEvent.create_event(
        creator=creator,
        title=title,
        scheduled_time=_future(hours),
        **kwargs,
    )


def _make_staff_event(creator, cap=5, hours=96, **kwargs):
    return CalendarEvent.create_event(
        creator=creator,
        title="Staff Event",
        scheduled_time=_future(hours),
        is_staff_event=True,
        participant_cap=cap,
        **kwargs,
    )


def _make_cluster(creator, title="Test Cluster", locked=False):
    c = EventCluster.objects.create(title=title, creator=creator, creator_name=creator.key)
    if locked:
        c.is_locked = True
        c.save(update_fields=["is_locked"])
    return c


def _rsvp_lottery(event, character):
    return RSVP.objects.create(
        event=event,
        character=character,
        character_name=character.key,
        status=RSVP.Status.LOTTERY_ENTERED,
    )


def _seeded_rng(seed=42):
    return random.Random(seed)


def _rsvp_snapshot(rsvp):
    """Capture lifecycle fields which a rejected host action must preserve."""
    return (
        rsvp.status,
        rsvp.waitlist_position,
        rsvp.notice_generation,
        rsvp.updated_at,
    )


@contextlib.contextmanager
def _deadline_passes_during_rsvp_write(event):
    """Start just before the deadline; reach it while an RSVP write is running.

    Stands in for a write that waits on a database lock across the cutoff.
    """
    clock = {"now": event.confirmation_deadline - datetime.timedelta(seconds=1)}
    table = connection.ops.quote_name(RSVP._meta.db_table)
    writes = (f"INSERT INTO {table}", f"UPDATE {table}")

    def cross(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith(writes):
            clock["now"] = event.confirmation_deadline
        return result

    with (
        patch("django.utils.timezone.now", side_effect=lambda: clock["now"]),
        connection.execute_wrapper(cross),
    ):
        yield clock


@contextlib.contextmanager
def _event_changes_during_request(event, *, on="lookup", **changes):
    """Change the saved event once, behind the request's back.

    With ``on="lookup"`` this follows the request's first RSVP lookup: it has loaded
    the event and passed its opening checks, and has not yet written. With
    ``on="write"`` it follows the first RSVP write, and is undone if that is.
    """
    table = connection.ops.quote_name(RSVP._meta.db_table)
    fired = []

    def triggers(sql):
        if on == "lookup":
            return sql.startswith("SELECT") and f"FROM {table}" in sql
        return sql.startswith((f"INSERT INTO {table}", f"UPDATE {table}"))

    def change(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not fired and triggers(sql):
            fired.append(changes)
            CalendarEvent.objects.filter(pk=event.pk).update(**changes)
        return result

    with connection.execute_wrapper(change):
        yield fired


# ---------------------------------------------------------------------------
# __init__.py exports
# ---------------------------------------------------------------------------


class TestInitExports(EvenniaTest):
    def test_version_exported(self):
        import evennia_calendar

        self.assertEqual(evennia_calendar.__version__, version("evennia-calendar"))

    def test_signals_eagerly_exported(self):
        """Signals must be plain Signal objects importable without AppRegistryNotReady."""
        from django.dispatch import Signal

        import evennia_calendar

        for name in [
            "event_created",
            "event_cancelled",
            "event_starting_soon",
            "lottery_drawn",
            "lottery_selected",
            "lottery_confirmation_expired",
            "rsvp_status_changed",
            "waitlist_promoted",
            "cluster_drawn",
            "cluster_seat_assigned",
        ]:
            self.assertIsInstance(
                getattr(evennia_calendar, name),
                Signal,
                msg=f"evennia_calendar.{name} should be a Signal",
            )

    def test_models_lazily_exported(self):
        """Model classes are accessible via __getattr__."""
        import evennia_calendar

        for name in [
            "CalendarEvent",
            "EventCluster",
            "RSVP",
            "ClusterRSVP",
            "ClusterRSVPPreference",
            "EventTag",
            "PriorityToken",
            "EventExclusion",
        ]:
            obj = getattr(evennia_calendar, name)
            self.assertTrue(hasattr(obj, "objects"), msg=f"{name} should be a model")

    def test_enum_aliases_exported(self):
        """Inner-class enums are accessible via top-level aliases."""
        import evennia_calendar

        self.assertIs(evennia_calendar.Emphasis, CalendarEvent.Emphasis)
        self.assertIs(evennia_calendar.ClusterStatus, ClusterRSVP.Status)
        self.assertIs(evennia_calendar.RSVPStatus, RSVP.Status)
        self.assertIs(evennia_calendar.TokenScope, PriorityToken.Scope)


# ---------------------------------------------------------------------------
# EventTag
# ---------------------------------------------------------------------------


class TestEventTag(EvenniaTest):
    def test_create_tag(self):
        tag = EventTag.objects.create(name="Arcane")
        self.assertEqual(str(tag), "Arcane")

    def test_tag_unique(self):
        EventTag.objects.create(name="Military")
        with transaction.atomic(), self.assertRaises(IntegrityError):
            EventTag.objects.create(name="Military")


# ---------------------------------------------------------------------------
# EventCluster
# ---------------------------------------------------------------------------


class TestEventCluster(EvenniaTest):
    def test_create_cluster(self):
        cluster = _make_cluster(self.char1)
        self.assertEqual(cluster.creator, self.char1)
        self.assertFalse(cluster.is_locked)
        self.assertFalse(cluster.has_run)

    def test_draw_time_is_72h_before_earliest_member(self):
        cluster = _make_cluster(self.char1)
        ev1 = _make_staff_event(self.char1, hours=100, cluster=cluster)
        _make_staff_event(self.char1, hours=200, cluster=cluster)
        draw_time = cluster.draw_time
        expected = ev1.scheduled_time - datetime.timedelta(hours=72)
        self.assertAlmostEqual(draw_time.timestamp(), expected.timestamp(), delta=1)

    def test_draw_time_none_for_empty_cluster(self):
        cluster = _make_cluster(self.char1)
        self.assertIsNone(cluster.draw_time)

    def test_has_run_true_after_draw(self):
        cluster = _make_cluster(self.char1, locked=True)
        ev = _make_staff_event(self.char1, hours=96, cluster=cluster)
        ev.lottery_drawn_at = timezone.now()
        ev.save(update_fields=["lottery_drawn_at"])
        self.assertTrue(cluster.has_run)

    def test_clean_rejects_mixed_staff_flags(self):
        from django.core.exceptions import ValidationError

        cluster = _make_cluster(self.char1)
        _make_event(self.char1, cluster=cluster, is_staff_event=False)
        _make_event(self.char1, cluster=cluster, is_staff_event=True)
        with self.assertRaises(ValidationError):
            cluster.clean()

    def test_clean_rejects_mixed_scheduled_times(self):
        """Cluster members must share scheduled_time (parallel events)."""
        from django.core.exceptions import ValidationError

        cluster = _make_cluster(self.char1)
        _make_event(self.char1, cluster=cluster, hours=48)
        _make_event(self.char1, cluster=cluster, hours=72)
        with self.assertRaises(ValidationError):
            cluster.clean()

    def test_clean_accepts_uniform_members(self):
        cluster = _make_cluster(self.char1)
        when = _future(48)
        CalendarEvent.create_event(
            creator=self.char1, title="A", scheduled_time=when, cluster=cluster
        )
        CalendarEvent.create_event(
            creator=self.char1, title="B", scheduled_time=when, cluster=cluster
        )
        cluster.clean()  # no ValidationError raised


# ---------------------------------------------------------------------------
# CalendarEvent
# ---------------------------------------------------------------------------


class TestCalendarEvent(EvenniaTest):
    def test_create_event_factory(self):
        ev = _make_event(self.char1)
        self.assertEqual(ev.creator, self.char1)
        self.assertEqual(ev.creator_name, self.char1.key)
        self.assertFalse(ev.is_cancelled)
        self.assertFalse(ev.is_staff_event)

    def test_is_past_false_for_future(self):
        ev = _make_event(self.char1, hours=24)
        self.assertFalse(ev.is_past)

    def test_is_past_true_for_past(self):
        ev = CalendarEvent.create_event(
            creator=self.char1, title="Past", scheduled_time=_past(hours=2)
        )
        self.assertTrue(ev.is_past)

    def test_lottery_draw_time_is_72h_before(self):
        ev = _make_staff_event(self.char1, hours=96)
        expected = ev.scheduled_time - datetime.timedelta(hours=72)
        self.assertEqual(ev.lottery_draw_time, expected)

    def test_lottery_draw_time_none_for_player_event(self):
        ev = _make_event(self.char1)
        self.assertIsNone(ev.lottery_draw_time)

    def test_confirmation_deadline_is_48h_before(self):
        ev = _make_event(self.char1, hours=72)
        expected = ev.scheduled_time - datetime.timedelta(hours=48)
        self.assertEqual(ev.confirmation_deadline, expected)

    def test_seats_remaining_none_for_unlimited(self):
        ev = _make_event(self.char1)
        self.assertIsNone(ev.seats_remaining)

    def test_seats_remaining_counts_confirmed(self):
        ev = _make_event(self.char1, participant_cap=3)
        RSVP.objects.create(
            event=ev,
            character=self.char1,
            character_name=self.char1.key,
            status=RSVP.Status.CONFIRMED,
        )
        self.assertEqual(ev.seats_remaining, 2)

    def test_is_clustered_when_cluster_set(self):
        cluster = _make_cluster(self.char1)
        ev = _make_event(self.char1, cluster=cluster)
        self.assertTrue(ev.is_clustered)

    def test_cancel_sets_flag(self):
        ev = _make_event(self.char1)
        ev.cancel()
        self.assertTrue(ev.is_cancelled)

    def test_str_contains_title(self):
        ev = _make_event(self.char1, title="Founders Ball")
        self.assertIn("Founders Ball", str(ev))


# ---------------------------------------------------------------------------
# ClusterRSVP + ClusterRSVPPreference
# ---------------------------------------------------------------------------


class TestClusterRSVP(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.cluster = _make_cluster(self.char1, locked=True)
        self.ev1 = _make_staff_event(self.char1, hours=100, cluster=self.cluster)
        self.ev2 = _make_staff_event(self.char1, hours=200, cluster=self.cluster)

    def test_create_cluster_rsvp(self):
        crsvp = ClusterRSVP.objects.create(
            cluster=self.cluster,
            character=self.char2,
            character_name=self.char2.key,
        )
        self.assertEqual(crsvp.status, ClusterRSVP.Status.PENDING)

    def test_unique_per_cluster_character(self):
        ClusterRSVP.objects.create(
            cluster=self.cluster,
            character=self.char2,
            character_name=self.char2.key,
        )
        with transaction.atomic(), self.assertRaises(IntegrityError):
            ClusterRSVP.objects.create(
                cluster=self.cluster,
                character=self.char2,
                character_name=self.char2.key,
            )

    def test_preference_rank_unique_per_rsvp(self):
        crsvp = ClusterRSVP.objects.create(
            cluster=self.cluster,
            character=self.char2,
            character_name=self.char2.key,
        )
        ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=self.ev1, rank=1)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=self.ev2, rank=1)

    def test_get_ordered_preferences(self):
        crsvp = ClusterRSVP.objects.create(
            cluster=self.cluster,
            character=self.char2,
            character_name=self.char2.key,
        )
        ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=self.ev2, rank=2)
        ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=self.ev1, rank=1)
        prefs = list(crsvp.get_ordered_preferences())
        self.assertEqual(prefs[0].event, self.ev1)
        self.assertEqual(prefs[1].event, self.ev2)


# ---------------------------------------------------------------------------
# RSVP
# ---------------------------------------------------------------------------


class TestRSVP(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.event = _make_event(self.char1, participant_cap=3)

    def test_confirm_sets_status(self):
        rsvp = RSVP.objects.create(
            event=self.event,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.LOTTERY_SELECTED,
        )
        rsvp.confirm()
        self.assertEqual(rsvp.status, RSVP.Status.CONFIRMED)

    def test_release_sets_status(self):
        rsvp = RSVP.objects.create(
            event=self.event,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.LOTTERY_SELECTED,
        )
        rsvp.release()
        self.assertEqual(rsvp.status, RSVP.Status.RELEASED)

    def test_unique_per_event_character(self):
        RSVP.objects.create(
            event=self.event,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.CONFIRMED,
        )
        with transaction.atomic(), self.assertRaises(IntegrityError):
            RSVP.objects.create(
                event=self.event,
                character=self.char2,
                character_name=self.char2.key,
                status=RSVP.Status.CONFIRMED,
            )


# ---------------------------------------------------------------------------
# PriorityToken
# ---------------------------------------------------------------------------


class TestPriorityToken(EvenniaTest):
    def test_is_redeemed_false_initially(self):
        ev = _make_staff_event(self.char1)
        token = PriorityToken.objects.create(
            character=self.char2,
            character_name=self.char2.key,
            source_event=ev,
            scope=PriorityToken.Scope.EVENT,
        )
        self.assertFalse(token.is_redeemed)

    def test_is_redeemed_true_after_redemption(self):
        ev = _make_staff_event(self.char1)
        token = PriorityToken.objects.create(
            character=self.char2,
            character_name=self.char2.key,
            source_event=ev,
            scope=PriorityToken.Scope.EVENT,
            redeemed_at=timezone.now(),
        )
        self.assertTrue(token.is_redeemed)

    def test_str_contains_scope(self):
        token = PriorityToken.objects.create(
            character=self.char2,
            character_name=self.char2.key,
            scope=PriorityToken.Scope.CLUSTER_RANK1,
        )
        self.assertIn("Cluster", str(token))


# ---------------------------------------------------------------------------
# EventExclusion
# ---------------------------------------------------------------------------


class TestEventExclusion(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.ev1 = _make_event(self.char1, title="Event A")
        self.ev2 = _make_event(self.char1, title="Event B")

    def test_canonical_ordering_enforced(self):
        high, low = sorted([self.ev1, self.ev2], key=lambda e: e.pk, reverse=True)
        ex = EventExclusion.objects.create(
            event_a=high,
            event_b=low,
            created_by=self.char1,
            creator_name=self.char1.key,
        )
        self.assertLessEqual(ex.event_a_id, ex.event_b_id)

    def test_are_exclusive_returns_true(self):
        EventExclusion.objects.create(
            event_a=self.ev1,
            event_b=self.ev2,
            created_by=self.char1,
            creator_name=self.char1.key,
        )
        self.assertTrue(EventExclusion.are_exclusive(self.ev1, self.ev2))
        self.assertTrue(EventExclusion.are_exclusive(self.ev2, self.ev1))

    def test_are_exclusive_returns_false_when_unlinked(self):
        self.assertFalse(EventExclusion.are_exclusive(self.ev1, self.ev2))

    def test_get_exclusions_for(self):
        EventExclusion.objects.create(
            event_a=self.ev1,
            event_b=self.ev2,
            created_by=self.char1,
            creator_name=self.char1.key,
        )
        result = list(EventExclusion.get_exclusions_for(self.ev1))
        self.assertIn(self.ev2, result)


# ---------------------------------------------------------------------------
# Scheduler: run_lottery (standalone)
# ---------------------------------------------------------------------------


class TestRunLottery(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.event = _make_staff_event(self.char1, cap=2, hours=96)

    def test_lottery_selects_up_to_cap(self):
        _rsvp_lottery(self.event, self.char1)
        _rsvp_lottery(self.event, self.char2)
        run_lottery(self.event, rng=_seeded_rng())
        selected = self.event.rsvps.filter(status=RSVP.Status.LOTTERY_SELECTED).count()
        self.assertEqual(selected, 2)

    def test_lottery_leaves_extras_entered(self):
        from evennia.utils.create import create_object

        char3 = create_object("typeclasses.characters.Character", key="Char3")
        _rsvp_lottery(self.event, self.char1)
        _rsvp_lottery(self.event, self.char2)
        _rsvp_lottery(self.event, char3)
        run_lottery(self.event, rng=_seeded_rng())
        entered = self.event.rsvps.filter(status=RSVP.Status.LOTTERY_ENTERED).count()
        self.assertEqual(entered, 1)

    def test_lottery_sets_drawn_at(self):
        _rsvp_lottery(self.event, self.char2)
        run_lottery(self.event, rng=_seeded_rng())
        self.event.refresh_from_db()
        self.assertIsNotNone(self.event.lottery_drawn_at)

    def test_lottery_idempotent(self):
        _rsvp_lottery(self.event, self.char2)
        run_lottery(self.event, rng=_seeded_rng())
        first_drawn_at = self.event.lottery_drawn_at
        run_lottery(self.event, rng=_seeded_rng())
        self.event.refresh_from_db()
        self.assertEqual(self.event.lottery_drawn_at, first_drawn_at)

    def test_token_holder_seated_first(self):
        PriorityToken.objects.create(
            character=self.char2,
            character_name=self.char2.key,
            scope=PriorityToken.Scope.EVENT,
        )
        _rsvp_lottery(self.event, self.char1)
        _rsvp_lottery(self.event, self.char2)
        self.event.participant_cap = 1
        self.event.save(update_fields=["participant_cap"])
        run_lottery(self.event, rng=_seeded_rng())
        char2_rsvp = self.event.rsvps.get(character=self.char2)
        self.assertEqual(char2_rsvp.status, RSVP.Status.LOTTERY_SELECTED)

    def test_lottery_skips_non_staff_event(self):
        ev = _make_event(self.char1)
        _rsvp_lottery(ev, self.char2)
        run_lottery(ev)
        rsvp = ev.rsvps.get(character=self.char2)
        self.assertEqual(rsvp.status, RSVP.Status.LOTTERY_ENTERED)

    def test_lottery_skips_clustered_event(self):
        cluster = _make_cluster(self.char1)
        ev = _make_staff_event(self.char1, hours=96, cluster=cluster)
        _rsvp_lottery(ev, self.char2)
        run_lottery(ev)
        rsvp = ev.rsvps.get(character=self.char2)
        self.assertEqual(rsvp.status, RSVP.Status.LOTTERY_ENTERED)


# ---------------------------------------------------------------------------
# Scheduler: run_cluster_lottery
# ---------------------------------------------------------------------------


class TestRunClusterLottery(EvenniaTest):
    def _setup_cluster(self, caps=(2, 2)):
        cluster = _make_cluster(self.char1, locked=True)
        events = []
        for i, cap in enumerate(caps):
            ev = _make_staff_event(self.char1, cap=cap, hours=100 + i * 10, cluster=cluster)
            events.append(ev)
        return cluster, events

    def _add_crsvp(self, cluster, character, ranked_events):
        crsvp = ClusterRSVP.objects.create(
            cluster=cluster,
            character=character,
            character_name=character.key,
        )
        for rank, ev in enumerate(ranked_events, start=1):
            ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=ev, rank=rank)
        return crsvp

    def test_players_seated_in_rank_order(self):
        cluster, (ev1, ev2) = self._setup_cluster()
        self._add_crsvp(cluster, self.char2, [ev1, ev2])
        run_cluster_lottery(cluster, rng=_seeded_rng())
        crsvp = ClusterRSVP.objects.get(cluster=cluster, character=self.char2)
        self.assertEqual(crsvp.status, ClusterRSVP.Status.SEATED)
        concrete = crsvp.concrete_rsvps.first()
        self.assertIsNotNone(concrete)
        self.assertEqual(concrete.event, ev1)

    def test_overflow_falls_to_rank2(self):
        from evennia.utils.create import create_object

        cluster, (ev1, ev2) = self._setup_cluster(caps=(1, 2))
        char3 = create_object("typeclasses.characters.Character", key="Char3")
        self._add_crsvp(cluster, self.char2, [ev1, ev2])
        self._add_crsvp(cluster, char3, [ev1, ev2])
        run_cluster_lottery(cluster, rng=_seeded_rng(seed=1))
        statuses = set(ClusterRSVP.objects.filter(cluster=cluster).values_list("status", flat=True))
        self.assertIn(ClusterRSVP.Status.SEATED, statuses)
        self.assertNotIn(ClusterRSVP.Status.UNSEATED, statuses)

    def test_unseated_gets_token(self):
        from evennia.utils.create import create_object

        cluster, (ev1,) = self._setup_cluster(caps=(1,))
        char3 = create_object("typeclasses.characters.Character", key="Char3")
        self._add_crsvp(cluster, self.char2, [ev1])
        self._add_crsvp(cluster, char3, [ev1])
        run_cluster_lottery(cluster, rng=_seeded_rng(seed=42))
        unseated = ClusterRSVP.objects.filter(cluster=cluster, status=ClusterRSVP.Status.UNSEATED)
        self.assertEqual(unseated.count(), 1)
        token = PriorityToken.objects.filter(
            source_cluster=cluster, scope=PriorityToken.Scope.CLUSTER_RANK1
        )
        self.assertGreaterEqual(token.count(), 1)

    def test_cluster_draw_idempotent(self):
        cluster, (ev1,) = self._setup_cluster(caps=(2,))
        self._add_crsvp(cluster, self.char2, [ev1])
        run_cluster_lottery(cluster, rng=_seeded_rng())
        ev1.refresh_from_db()
        drawn_at = ev1.lottery_drawn_at
        run_cluster_lottery(cluster, rng=_seeded_rng())
        ev1.refresh_from_db()
        self.assertEqual(ev1.lottery_drawn_at, drawn_at)

    def test_cluster_draw_refuses_unlocked(self):
        cluster = _make_cluster(self.char1, locked=False)
        ev1 = _make_staff_event(self.char1, hours=96, cluster=cluster)
        self._add_crsvp(cluster, self.char2, [ev1])
        run_cluster_lottery(cluster, rng=_seeded_rng())
        ev1.refresh_from_db()
        self.assertIsNone(ev1.lottery_drawn_at)

    def test_token_preseat_rank1(self):
        cluster, (ev1, ev2) = self._setup_cluster(caps=(1, 2))
        PriorityToken.objects.create(
            character=self.char2,
            character_name=self.char2.key,
            source_cluster=cluster,
            scope=PriorityToken.Scope.CLUSTER_RANK1,
        )
        self._add_crsvp(cluster, self.char2, [ev1, ev2])
        run_cluster_lottery(cluster, rng=_seeded_rng())
        crsvp = ClusterRSVP.objects.get(cluster=cluster, character=self.char2)
        concrete = crsvp.concrete_rsvps.first()
        self.assertEqual(concrete.event, ev1)

    def test_sets_lottery_drawn_at_on_all_members(self):
        cluster, (ev1, ev2) = self._setup_cluster()
        run_cluster_lottery(cluster, rng=_seeded_rng())
        ev1.refresh_from_db()
        ev2.refresh_from_db()
        self.assertIsNotNone(ev1.lottery_drawn_at)
        self.assertIsNotNone(ev2.lottery_drawn_at)

    def test_double_issuance_guard(self):
        """Token holder bumped to rank-2 gets exactly one replacement token, not two."""
        from evennia.utils.create import create_object

        cluster, (ev1, ev2) = self._setup_cluster(caps=(1, 2))
        char3 = create_object("typeclasses.characters.Character", key="Char3")
        PriorityToken.objects.create(
            character=self.char2,
            character_name=self.char2.key,
            source_cluster=cluster,
            scope=PriorityToken.Scope.CLUSTER_RANK1,
        )
        PriorityToken.objects.create(
            character=char3,
            character_name=char3.key,
            source_cluster=cluster,
            scope=PriorityToken.Scope.CLUSTER_RANK1,
        )
        self._add_crsvp(cluster, self.char2, [ev1, ev2])
        self._add_crsvp(cluster, char3, [ev1, ev2])
        run_cluster_lottery(cluster, rng=_seeded_rng())
        total_unredeemed = PriorityToken.objects.filter(
            scope=PriorityToken.Scope.CLUSTER_RANK1, redeemed_at__isnull=True
        ).count()
        self.assertEqual(total_unredeemed, 1)


# ---------------------------------------------------------------------------
# Scheduler: expire_unconfirmed
# ---------------------------------------------------------------------------


class TestExpireUnconfirmed(EvenniaTest):
    def test_releases_lottery_selected(self):
        ev = _make_staff_event(self.char1, cap=2, hours=96)
        rsvp = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.LOTTERY_SELECTED,
        )
        expire_unconfirmed(ev)
        rsvp.refresh_from_db()
        self.assertEqual(rsvp.status, RSVP.Status.RELEASED)

    def test_releases_invited(self):
        ev = _make_event(self.char1, participant_cap=3)
        rsvp = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.INVITED,
        )
        expire_unconfirmed(ev)
        rsvp.refresh_from_db()
        self.assertEqual(rsvp.status, RSVP.Status.RELEASED)

    def test_leaves_confirmed_alone(self):
        ev = _make_event(self.char1)
        rsvp = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.CONFIRMED,
        )
        expire_unconfirmed(ev)
        rsvp.refresh_from_db()
        self.assertEqual(rsvp.status, RSVP.Status.CONFIRMED)


# ---------------------------------------------------------------------------
# Scheduler: issue_post_event_tokens
# ---------------------------------------------------------------------------


class TestIssuePostEventTokens(EvenniaTest):
    def test_issues_token_to_lottery_entered(self):
        ev = _make_staff_event(self.char1, hours=96)
        _rsvp_lottery(ev, self.char2)
        issue_post_event_tokens(ev)
        token = PriorityToken.objects.filter(
            character=self.char2,
            source_event=ev,
            scope=PriorityToken.Scope.EVENT,
        )
        self.assertTrue(token.exists())

    def test_skips_clustered_events(self):
        cluster = _make_cluster(self.char1, locked=True)
        ev = _make_staff_event(self.char1, hours=96, cluster=cluster)
        _rsvp_lottery(ev, self.char2)
        issue_post_event_tokens(ev)
        self.assertEqual(PriorityToken.objects.count(), 0)

    def test_skips_non_staff_events(self):
        ev = _make_event(self.char1)
        RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.LOTTERY_ENTERED,
        )
        issue_post_event_tokens(ev)
        self.assertEqual(PriorityToken.objects.count(), 0)


# ---------------------------------------------------------------------------
# Scheduler: promote_waitlist
# ---------------------------------------------------------------------------


class TestPromoteWaitlist(EvenniaTest):
    def test_promotes_first_waitlisted(self):
        ev = _make_event(self.char1, participant_cap=1)
        RSVP.objects.create(
            event=ev,
            character=self.char1,
            character_name=self.char1.key,
            status=RSVP.Status.CONFIRMED,
        )
        rsvp2 = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=1,
        )
        promote_waitlist(ev, count=1)
        rsvp2.refresh_from_db()
        self.assertEqual(rsvp2.status, RSVP.Status.CONFIRMED)


# ---------------------------------------------------------------------------
# CALENDAR_STAFF_LOCK seam (commands module)
# ---------------------------------------------------------------------------


class TestCalendarStaffLock(EvenniaTest):
    """CALENDAR_STAFF_LOCK is honoured by the shared _is_staff() in commands.py.

    char1 has Developer (Builder+) by default in EvenniaTest; char2 has no
    special perms. Both CmdCalendar and CmdRsvp are in the same merged module.
    """

    def test_default_is_perm_builder(self):
        from evennia_calendar.commands import _is_staff

        self.assertTrue(_is_staff(self.char1))
        self.assertFalse(_is_staff(self.char2))

    def test_nondefault_lock_respected(self):
        from django.test import override_settings

        from evennia_calendar.commands import _is_staff

        with override_settings(CALENDAR_STAFF_LOCK="cmd:perm(Developer)"):
            self.assertTrue(_is_staff(self.char1))
            self.assertFalse(_is_staff(self.char2))

    def test_exception_returns_false(self):
        from django.test import override_settings

        from evennia_calendar.commands import _is_staff

        with override_settings(CALENDAR_STAFF_LOCK="cmd:invalid!!lock??"):
            self.assertFalse(_is_staff(self.char1))


# ---------------------------------------------------------------------------
# Command: CmdCalendar — smoke tests
# ---------------------------------------------------------------------------


class TestCmdCalendar(EvenniaTest):
    def _call_cmd(self, cmdstr, caller=None):
        from evennia.commands.cmdhandler import cmdhandler

        from evennia_calendar.commands import CmdCalendar

        caller = caller or self.char1
        cmd = CmdCalendar()
        cmd.caller = caller
        parts = cmdstr.split(" ", 1)
        cmd.switches = []
        cmd.args = ""
        if "/" in parts[0]:
            sw_part = parts[0].split("/", 1)[1]
            cmd.switches = sw_part.split("/")
        if len(parts) > 1:
            cmd.args = parts[1]
        cmd.func()

    def test_list_upcoming_empty(self):
        from evennia_calendar.commands import CmdCalendar

        cmd = CmdCalendar()
        cmd.caller = self.char1
        cmd.switches = []
        cmd.args = ""
        cmd.func()
        self.assertTrue(True)  # No exception raised.

    def test_view_invalid_id(self):
        from evennia_calendar.commands import CmdCalendar

        cmd = CmdCalendar()
        cmd.caller = self.char1
        cmd.switches = ["view"]
        cmd.args = "notanumber"
        cmd.func()
        # Should send an error message, not raise.
        self.assertTrue(True)

    def test_cancel_requires_owner_or_staff(self):
        ev = _make_event(self.char1)
        from evennia_calendar.commands import CmdCalendar

        cmd = CmdCalendar()
        cmd.caller = self.char2  # not the creator
        cmd.switches = ["cancel"]
        cmd.args = str(ev.pk)
        cmd.func()
        ev.refresh_from_db()
        self.assertFalse(ev.is_cancelled)  # char2 was blocked

    def test_staff_toggle_requires_staff(self):
        ev = _make_event(self.char2)  # char2 owns it
        from evennia_calendar.commands import CmdCalendar

        cmd = CmdCalendar()
        cmd.caller = self.char2  # not staff
        cmd.switches = ["staff"]
        cmd.args = str(ev.pk)
        cmd.func()
        ev.refresh_from_db()
        self.assertFalse(ev.is_staff_event)  # blocked


# ---------------------------------------------------------------------------
# Command: CmdRsvp — anti-favoritism + basic flow
# ---------------------------------------------------------------------------


class TestCmdRsvp(EvenniaTest):
    def _run_rsvp(self, caller, switches, args):
        from evennia_calendar.commands import CmdRsvp

        cmd = CmdRsvp()
        cmd.caller = caller
        cmd.switches = switches
        cmd.args = args
        cmd.func()

    def test_rsvp_open_event_confirms(self):
        ev = _make_event(self.char1)
        self._run_rsvp(self.char2, [], str(ev.pk))
        rsvp = RSVP.objects.filter(event=ev, character=self.char2).first()
        self.assertIsNotNone(rsvp)
        self.assertEqual(rsvp.status, RSVP.Status.CONFIRMED)

    def test_rsvp_capped_full_waitlists(self):
        ev = _make_event(self.char1, participant_cap=1)
        # Fill the seat.
        RSVP.objects.create(
            event=ev,
            character=self.char1,
            character_name=self.char1.key,
            status=RSVP.Status.CONFIRMED,
        )
        self._run_rsvp(self.char2, [], str(ev.pk))
        rsvp = RSVP.objects.filter(event=ev, character=self.char2).first()
        self.assertIsNotNone(rsvp)
        self.assertEqual(rsvp.status, RSVP.Status.WAITLISTED)

    def test_rsvp_staff_event_enters_lottery(self):
        ev = _make_staff_event(self.char1, hours=96)
        self._run_rsvp(self.char2, [], str(ev.pk))
        rsvp = RSVP.objects.filter(event=ev, character=self.char2).first()
        self.assertIsNotNone(rsvp)
        self.assertEqual(rsvp.status, RSVP.Status.LOTTERY_ENTERED)

    def test_invite_blocked_on_staff_event(self):
        """Anti-favoritism: /invite is rejected for staff events."""
        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        ev = _make_staff_event(self.char1, hours=96)
        notice_count = CalendarNotice.objects.count()
        for now in (
            ev.confirmation_deadline - datetime.timedelta(seconds=1),
            ev.confirmation_deadline,
            ev.confirmation_deadline + datetime.timedelta(seconds=1),
        ):
            with self.subTest(now=now):
                with (
                    patch("django.utils.timezone.now", return_value=now),
                    patch.object(rsvp_status_changed, "send") as send,
                    patch.object(notices, "notify") as notify,
                    patch.object(self.char1, "msg") as host_msg,
                ):
                    self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")
                self.assertIn("Staff characters cannot pre-invite", host_msg.call_args.args[0])
                self.assertFalse(RSVP.objects.filter(event=ev, character=self.char2).exists())
                self.assertEqual(send.call_count, 0)
                self.assertEqual(notify.call_count, 0)
                self.assertEqual(CalendarNotice.objects.count(), notice_count)

    def test_host_invite_closes_at_the_confirmation_deadline(self):
        """The deadline is inclusive and rejects inserts and lifecycle updates."""
        from evennia.utils.create import create_object

        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        char3 = create_object("typeclasses.characters.Character", key="Char3")
        for offset, existing_status in (
            (-datetime.timedelta(seconds=1), None),
            (datetime.timedelta(0), RSVP.Status.WAITLISTED),
            (datetime.timedelta(seconds=1), RSVP.Status.RELEASED),
        ):
            with self.subTest(offset=offset):
                ev = _make_event(self.char1, hours=96, participant_cap=4)
                deadline = ev.confirmation_deadline
                existing = None
                if existing_status:
                    existing = RSVP.objects.create(
                        event=ev,
                        character=char3,
                        character_name=char3.key,
                        status=existing_status,
                        waitlist_position=3 if existing_status == RSVP.Status.WAITLISTED else None,
                    )
                    existing_before = _rsvp_snapshot(existing)
                notice_count = CalendarNotice.objects.count()

                with (
                    patch("django.utils.timezone.now", return_value=deadline + offset),
                    patch.object(rsvp_status_changed, "send") as send,
                    patch.object(notices, "notify") as notify,
                    patch.object(self.char1, "msg") as host_msg,
                ):
                    # A new invitation must be refused at/after the cutoff;
                    # existing waitlisted/released rows must remain untouched.
                    self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")
                    if existing:
                        self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={char3.key}")
                        self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={char3.key}")

                new_rsvp = RSVP.objects.filter(event=ev, character=self.char2).first()
                if offset < datetime.timedelta(0):
                    self.assertIsNotNone(new_rsvp)
                    self.assertEqual(new_rsvp.status, RSVP.Status.INVITED)
                    self.assertEqual(send.call_count, 1)
                    self.assertEqual(notify.call_count, 1)
                    self.assertIn("has been invited", host_msg.call_args.args[0])
                else:
                    self.assertIsNone(new_rsvp)
                    self.assertEqual(send.call_count, 0)
                    self.assertEqual(notify.call_count, 0)
                    self.assertIn(
                        "Invitations close 48 hours before the event", host_msg.call_args.args[0]
                    )
                    if existing:
                        existing.refresh_from_db()
                        self.assertEqual(_rsvp_snapshot(existing), existing_before)
                self.assertEqual(CalendarNotice.objects.count(), notice_count)

    def test_host_invite_keeps_predeadline_transition_capacity_and_duplicate_rules(self):
        """Allowed invites retain the existing transition and guard behavior."""
        from evennia.utils.create import create_object

        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        char3 = create_object("typeclasses.characters.Character", key="Char3")
        ev = _make_event(self.char1, hours=96, participant_cap=4)
        released = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.RELEASED,
        )
        waitlisted = RSVP.objects.create(
            event=ev,
            character=char3,
            character_name=char3.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=2,
        )
        at = ev.confirmation_deadline - datetime.timedelta(seconds=1)
        with (
            patch("django.utils.timezone.now", return_value=at),
            patch.object(rsvp_status_changed, "send") as send,
            patch.object(notices, "notify") as notify,
        ):
            self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")
            self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={char3.key}")

            # Active duplicates retain their established refusal behavior.
            self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")

            # Host invitation capacity still counts confirmed and invited rows.
            full = _make_event(self.char1, hours=96, participant_cap=2)
            RSVP.objects.create(
                event=full,
                character=self.char1,
                character_name=self.char1.key,
                status=RSVP.Status.CONFIRMED,
            )
            RSVP.objects.create(
                event=full,
                character=self.char2,
                character_name=self.char2.key,
                status=RSVP.Status.INVITED,
            )
            self._run_rsvp(self.char1, ["invite"], f"{full.pk}={char3.key}")

        released.refresh_from_db()
        waitlisted.refresh_from_db()
        self.assertEqual(released.status, RSVP.Status.INVITED)
        self.assertIsNone(released.waitlist_position)
        self.assertEqual(waitlisted.status, RSVP.Status.INVITED)
        self.assertIsNone(waitlisted.waitlist_position)
        self.assertFalse(RSVP.objects.filter(event=full, character=char3).exists())
        self.assertEqual(send.call_count, 2)
        self.assertEqual(notify.call_count, 2)

    def test_host_invite_rechecks_after_character_lookup(self):
        """A request crossing the cutoff during target lookup cannot mutate."""
        from evennia.utils.search import search_object as real_search_object

        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        ev = _make_event(self.char1, hours=96, participant_cap=3)
        deadline = ev.confirmation_deadline
        clock = {"now": deadline - datetime.timedelta(seconds=1)}

        def find_and_cross(*args, **kwargs):
            found = real_search_object(*args, **kwargs)
            clock["now"] = deadline
            return found

        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock["now"]),
            patch("evennia.utils.search.search_object", side_effect=find_and_cross),
            patch.object(rsvp_status_changed, "send") as send,
            patch.object(notices, "notify") as notify,
            patch.object(self.char1, "msg") as host_msg,
        ):
            self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")

        self.assertFalse(RSVP.objects.filter(event=ev, character=self.char2).exists())
        self.assertEqual(send.call_count, 0)
        self.assertEqual(notify.call_count, 0)
        self.assertIn("Invitations close 48 hours before the event", host_msg.call_args.args[0])
        self.assertEqual(CalendarNotice.objects.count(), 0)

    def test_invite_and_ping_still_enforce_owner_permissions_at_both_times(self):
        """The deadline does not replace existing owner checks."""
        from evennia.utils.create import create_object

        from evennia_calendar.signals import rsvp_status_changed, waitlist_promoted

        char3 = create_object("typeclasses.characters.Character", key="Char3")
        ev = _make_event(self.char1, hours=96, participant_cap=3)
        waiting = RSVP.objects.create(
            event=ev,
            character=char3,
            character_name=char3.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=1,
        )
        snapshot = _rsvp_snapshot(waiting)
        for now in (
            ev.confirmation_deadline - datetime.timedelta(seconds=1),
            ev.confirmation_deadline,
            ev.confirmation_deadline + datetime.timedelta(seconds=1),
        ):
            with self.subTest(now=now):
                with (
                    patch("django.utils.timezone.now", return_value=now),
                    patch.object(rsvp_status_changed, "send") as invite_send,
                    patch.object(waitlist_promoted, "send") as ping_send,
                    patch.object(self.char2, "msg") as actor_msg,
                ):
                    self._run_rsvp(self.char2, ["invite"], f"{ev.pk}={char3.key}")
                    self.assertIn("your own events", actor_msg.call_args.args[0])
                    actor_msg.reset_mock()
                    self._run_rsvp(self.char2, ["ping"], str(ev.pk))
                    self.assertIn("your own events", actor_msg.call_args.args[0])
                self.assertEqual(invite_send.call_count, 0)
                self.assertEqual(ping_send.call_count, 0)
                waiting.refresh_from_db()
                self.assertEqual(_rsvp_snapshot(waiting), snapshot)

    def test_host_ping_closes_at_the_confirmation_deadline(self):
        """Ping offers only the first row before the cutoff and nothing after."""
        from evennia.utils.create import create_object

        from evennia_calendar.signals import waitlist_promoted

        char3 = create_object("typeclasses.characters.Character", key="Char3")
        for offset in (
            -datetime.timedelta(seconds=1),
            datetime.timedelta(0),
            datetime.timedelta(seconds=1),
        ):
            with self.subTest(offset=offset):
                ev = _make_event(self.char1, hours=96, participant_cap=2)
                first = RSVP.objects.create(
                    event=ev,
                    character=self.char2,
                    character_name=self.char2.key,
                    status=RSVP.Status.WAITLISTED,
                    waitlist_position=1,
                )
                second = RSVP.objects.create(
                    event=ev,
                    character=char3,
                    character_name=char3.key,
                    status=RSVP.Status.WAITLISTED,
                    waitlist_position=2,
                )
                first_before = _rsvp_snapshot(first)
                second_before = _rsvp_snapshot(second)
                deadline = ev.confirmation_deadline
                notice_count = CalendarNotice.objects.count()
                with (
                    patch("django.utils.timezone.now", return_value=deadline + offset),
                    patch.object(waitlist_promoted, "send") as promoted,
                    patch.object(self.char1, "msg") as host_msg,
                ):
                    self._run_rsvp(self.char1, ["ping"], str(ev.pk))
                    if offset >= datetime.timedelta(0):
                        self._run_rsvp(self.char1, ["ping"], str(ev.pk))

                first.refresh_from_db()
                second.refresh_from_db()
                if offset < datetime.timedelta(0):
                    self.assertEqual(first.status, RSVP.Status.INVITED)
                    self.assertIsNone(first.waitlist_position)
                    self.assertEqual(second.status, RSVP.Status.WAITLISTED)
                    self.assertEqual(second.waitlist_position, 2)
                    self.assertEqual(promoted.call_count, 1)
                    self.assertIn("has been offered the next spot", host_msg.call_args.args[0])
                else:
                    self.assertEqual(_rsvp_snapshot(first), first_before)
                    self.assertEqual(_rsvp_snapshot(second), second_before)
                    self.assertEqual(promoted.call_count, 0)
                    self.assertIn(
                        "Invitations close 48 hours before the event", host_msg.call_args.args[0]
                    )
                self.assertEqual(CalendarNotice.objects.count(), notice_count)

    def test_host_ping_rechecks_after_waitlist_lookup(self):
        """A request crossing the cutoff while selecting the row is rejected."""
        from django.db.models.query import QuerySet

        from evennia_calendar.signals import waitlist_promoted

        ev = _make_event(self.char1, hours=96, participant_cap=2)
        waiting = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=1,
        )
        before = _rsvp_snapshot(waiting)
        deadline = ev.confirmation_deadline
        clock = {"now": deadline - datetime.timedelta(seconds=1)}
        real_first = QuerySet.first

        def first_and_cross(queryset):
            result = real_first(queryset)
            if queryset.model is RSVP and result and result.event_id == ev.pk:
                clock["now"] = deadline
            return result

        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock["now"]),
            patch.object(QuerySet, "first", first_and_cross),
            patch.object(waitlist_promoted, "send") as promoted,
            patch.object(self.char1, "msg") as host_msg,
        ):
            self._run_rsvp(self.char1, ["ping"], str(ev.pk))

        waiting.refresh_from_db()
        self.assertEqual(_rsvp_snapshot(waiting), before)
        self.assertEqual(promoted.call_count, 0)
        self.assertIn("Invitations close 48 hours before the event", host_msg.call_args.args[0])
        self.assertEqual(CalendarNotice.objects.count(), 0)

    def test_host_invite_is_undone_when_the_deadline_passes_during_the_write(self):
        """Neither a new row nor a changed one survives a write that ends late."""
        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        for existing_status in (None, RSVP.Status.WAITLISTED, RSVP.Status.RELEASED):
            with self.subTest(existing_status=existing_status):
                ev = _make_event(self.char1, hours=96, participant_cap=3)
                existing = None
                if existing_status:
                    existing = RSVP.objects.create(
                        event=ev,
                        character=self.char2,
                        character_name=self.char2.key,
                        status=existing_status,
                        waitlist_position=1 if existing_status == RSVP.Status.WAITLISTED else None,
                    )
                    before = _rsvp_snapshot(existing)
                with (
                    _deadline_passes_during_rsvp_write(ev) as clock,
                    patch.object(rsvp_status_changed, "send") as send,
                    patch.object(notices, "notify") as notify,
                    patch.object(self.char1, "msg") as host_msg,
                ):
                    self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")

                self.assertEqual(clock["now"], ev.confirmation_deadline)
                if existing:
                    existing.refresh_from_db()
                    self.assertEqual(_rsvp_snapshot(existing), before)
                else:
                    self.assertFalse(RSVP.objects.filter(event=ev).exists())
                self.assertEqual(send.call_count, 0)
                self.assertEqual(notify.call_count, 0)
                self.assertEqual(host_msg.call_count, 1)
                self.assertIn(
                    "Invitations close 48 hours before the event", host_msg.call_args.args[0]
                )

    def test_host_ping_is_undone_when_the_deadline_passes_during_the_write(self):
        """A waitlist offer that ends late leaves the row in its place."""
        from evennia_calendar.signals import waitlist_promoted

        ev = _make_event(self.char1, hours=96, participant_cap=2)
        waiting = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=1,
        )
        before = _rsvp_snapshot(waiting)
        with (
            _deadline_passes_during_rsvp_write(ev) as clock,
            patch.object(waitlist_promoted, "send") as promoted,
            patch.object(self.char1, "msg") as host_msg,
        ):
            self._run_rsvp(self.char1, ["ping"], str(ev.pk))

        self.assertEqual(clock["now"], ev.confirmation_deadline)
        waiting.refresh_from_db()
        self.assertEqual(_rsvp_snapshot(waiting), before)
        self.assertEqual(promoted.call_count, 0)
        self.assertEqual(host_msg.call_count, 1)
        self.assertIn("Invitations close 48 hours before the event", host_msg.call_args.args[0])

    def test_host_invite_is_refused_when_the_event_is_moved_up_meanwhile(self):
        """The saved schedule decides, not the one the command loaded."""
        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        for existing_status in (None, RSVP.Status.WAITLISTED, RSVP.Status.RELEASED):
            with self.subTest(existing_status=existing_status):
                ev = _make_event(self.char1, hours=96, participant_cap=3)
                existing = None
                if existing_status:
                    existing = RSVP.objects.create(
                        event=ev,
                        character=self.char2,
                        character_name=self.char2.key,
                        status=existing_status,
                        waitlist_position=1 if existing_status == RSVP.Status.WAITLISTED else None,
                    )
                    before = _rsvp_snapshot(existing)
                with (
                    _event_changes_during_request(ev, scheduled_time=_future(24)) as moved,
                    patch.object(rsvp_status_changed, "send") as send,
                    patch.object(notices, "notify") as notify,
                    patch.object(self.char1, "msg") as host_msg,
                ):
                    self._run_rsvp(self.char1, ["invite"], f"{ev.pk}={self.char2.key}")

                ev.refresh_from_db()
                self.assertEqual([{"scheduled_time": ev.scheduled_time}], moved)
                if existing:
                    existing.refresh_from_db()
                    self.assertEqual(_rsvp_snapshot(existing), before)
                else:
                    self.assertFalse(RSVP.objects.filter(event=ev).exists())
                self.assertEqual(send.call_count, 0)
                self.assertEqual(notify.call_count, 0)
                self.assertEqual(host_msg.call_count, 1)
                self.assertIn(
                    "Invitations close 48 hours before the event", host_msg.call_args.args[0]
                )

    def test_host_ping_is_refused_when_the_event_is_moved_up_meanwhile(self):
        """A waitlist offer uses the saved schedule and leaves the row in its place."""
        from evennia_calendar.signals import waitlist_promoted

        ev = _make_event(self.char1, hours=96, participant_cap=2)
        waiting = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=1,
        )
        before = _rsvp_snapshot(waiting)
        with (
            _event_changes_during_request(ev, scheduled_time=_future(24)) as moved,
            patch.object(waitlist_promoted, "send") as promoted,
            patch.object(self.char1, "msg") as host_msg,
        ):
            self._run_rsvp(self.char1, ["ping"], str(ev.pk))

        ev.refresh_from_db()
        self.assertEqual([{"scheduled_time": ev.scheduled_time}], moved)
        waiting.refresh_from_db()
        self.assertEqual(_rsvp_snapshot(waiting), before)
        self.assertEqual(promoted.call_count, 0)
        self.assertEqual(host_msg.call_count, 1)
        self.assertIn("Invitations close 48 hours before the event", host_msg.call_args.args[0])

    def _run_cluster(self, caller, args):
        from evennia_calendar.commands import CmdCluster

        cmd = CmdCluster()
        cmd.caller, cmd.switches, cmd.args = caller, ["rank"], args
        cmd.func()

    def test_cluster_rsvp_requires_locked_cluster(self):
        cluster = _make_cluster(self.char1, locked=False)
        ev = _make_staff_event(self.char1, hours=96, cluster=cluster)
        self._run_cluster(self.char2, f"{cluster.pk}={ev.pk}")
        # ClusterRSVP must NOT be created.
        self.assertFalse(ClusterRSVP.objects.filter(cluster=cluster, character=self.char2).exists())

    def test_cluster_rsvp_creates_preferences(self):
        cluster = _make_cluster(self.char1, locked=True)
        ev1 = _make_staff_event(self.char1, hours=100, cluster=cluster)
        ev2 = _make_staff_event(self.char1, hours=100, cluster=cluster)
        self._run_cluster(self.char2, f"{cluster.pk}={ev1.pk},{ev2.pk}")
        crsvp = ClusterRSVP.objects.filter(cluster=cluster, character=self.char2).first()
        self.assertIsNotNone(crsvp)
        prefs = list(crsvp.get_ordered_preferences())
        self.assertEqual(prefs[0].event, ev1)
        self.assertEqual(prefs[1].event, ev2)

    def test_screenreader_is_off_by_default(self):
        """The optional helper is callable and defaults to standard output."""
        from evennia_calendar import commands as cmd_mod

        orig = getattr(cmd_mod, "uses_screenreader", None)
        self.assertIsNotNone(orig)
        self.assertFalse(orig(self.char1))


# ---------------------------------------------------------------------------
# Cancelled events
# ---------------------------------------------------------------------------


class TestCancelledEvents(EvenniaTest):
    """A cancelled event keeps its RSVPs, but nobody new gets a place on it."""

    cancelled_text = "That event has been cancelled."

    def setUp(self):
        super().setUp()
        from evennia.utils.create import create_object

        self.char3 = create_object("typeclasses.characters.Character", key="Char3")

    def _run(self, command, caller, switches, args):
        """Run a command and return the messages its caller received."""
        cmd = command()
        cmd.caller, cmd.switches, cmd.args = caller, switches, args
        with patch.object(caller, "msg") as msg:
            cmd.func()
        return [call.args[0] for call in msg.call_args_list]

    def _run_rsvp(self, caller, switches, args):
        from evennia_calendar.commands import CmdRsvp

        return self._run(CmdRsvp, caller, switches, args)

    def _sign_up(self, event, character, status):
        return RSVP.objects.create(
            event=event,
            character=character,
            character_name=character.key if character else "Former guest",
            status=status,
            waitlist_position=1 if status == RSVP.Status.WAITLISTED else None,
        )

    def _snapshots(self, event):
        return {rsvp.pk: _rsvp_snapshot(rsvp) for rsvp in RSVP.objects.filter(event=event)}

    def _assert_refused(
        self, caller, switch, event, *, target=None, text=cancelled_text, during=None
    ):
        """The command says only ``text``, changes no RSVP and tells nobody.

        ``during`` is an ``_event_changes_during_request`` context to run it in.
        """
        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed, waitlist_promoted

        before = self._snapshots(event)
        notice_count = CalendarNotice.objects.count()
        args = f"{event.pk}={target.key}" if target else str(event.pk)
        with (
            patch.object(rsvp_status_changed, "send") as changed,
            patch.object(waitlist_promoted, "send") as promoted,
            patch.object(notices, "notify") as notify,
            during or contextlib.nullcontext(["not used"]) as fired,
        ):
            told = self._run_rsvp(caller, [switch], args)
        self.assertEqual(len(fired), 1)
        self.assertEqual(len(told), 1, told)
        self.assertIn(text, told[0])
        self.assertEqual(self._snapshots(event), before)
        self.assertEqual(changed.call_count, 0)
        self.assertEqual(promoted.call_count, 0)
        self.assertEqual(notify.call_count, 0)
        self.assertEqual(CalendarNotice.objects.count(), notice_count)

    # -- already cancelled --------------------------------------------------

    def test_host_invite_is_refused(self):
        for hours in (96, 24):
            for status in (None, RSVP.Status.WAITLISTED, RSVP.Status.RELEASED):
                with self.subTest(hours=hours, status=status):
                    ev = _make_event(self.char1, hours=hours, participant_cap=3)
                    if status:
                        self._sign_up(ev, self.char2, status)
                    ev.cancel()
                    self._assert_refused(self.char1, "invite", ev, target=self.char2)
                    self._assert_refused(self.char1, "invite", ev, target=self.char2)

    def test_host_ping_is_refused(self):
        for hours in (96, 24):
            for waiting in (True, False):
                with self.subTest(hours=hours, waiting=waiting):
                    ev = _make_event(self.char1, hours=hours, participant_cap=3)
                    if waiting:
                        self._sign_up(ev, self.char2, RSVP.Status.WAITLISTED)
                    ev.cancel()
                    self._assert_refused(self.char1, "ping", ev)
                    self._assert_refused(self.char1, "ping", ev)

    def test_confirm_is_refused(self):
        for status in (RSVP.Status.INVITED, RSVP.Status.LOTTERY_SELECTED):
            with self.subTest(status=status):
                ev = _make_event(self.char1, hours=96)
                self._sign_up(ev, self.char2, status)
                ev.cancel()
                self._assert_refused(self.char2, "confirm", ev)
                self._assert_refused(self.char2, "confirm", ev)

    def test_permission_checks_come_before_the_cancelled_message(self):
        ev = _make_event(self.char1, hours=96, participant_cap=3)
        self._sign_up(ev, self.char3, RSVP.Status.WAITLISTED)
        ev.cancel()
        own = "your own events"
        self._assert_refused(self.char2, "invite", ev, target=self.char3, text=own)
        self._assert_refused(self.char2, "ping", ev, text=own)
        staff_event = _make_staff_event(self.char1, hours=96)
        staff_event.cancel()
        self._assert_refused(
            self.char1,
            "invite",
            staff_event,
            target=self.char2,
            text="Staff characters cannot pre-invite",
        )

    # -- cancelled while the request runs -----------------------------------

    def test_invite_is_undone_when_cancelled_meanwhile(self):
        """The saved event decides, both before the write and during it."""
        for on in ("lookup", "write"):
            for status in (None, RSVP.Status.WAITLISTED, RSVP.Status.RELEASED):
                with self.subTest(on=on, status=status):
                    ev = _make_event(self.char1, hours=96, participant_cap=3)
                    if status:
                        self._sign_up(ev, self.char2, status)
                    self._assert_refused(
                        self.char1,
                        "invite",
                        ev,
                        target=self.char2,
                        during=_event_changes_during_request(ev, on=on, is_cancelled=True),
                    )

    def test_ping_is_undone_when_cancelled_meanwhile(self):
        for on in ("lookup", "write"):
            with self.subTest(on=on):
                ev = _make_event(self.char1, hours=96, participant_cap=3)
                self._sign_up(ev, self.char2, RSVP.Status.WAITLISTED)
                self._assert_refused(
                    self.char1,
                    "ping",
                    ev,
                    during=_event_changes_during_request(ev, on=on, is_cancelled=True),
                )

    def test_confirm_is_undone_when_cancelled_meanwhile(self):
        for on in ("lookup", "write"):
            for status in (RSVP.Status.INVITED, RSVP.Status.LOTTERY_SELECTED):
                with self.subTest(on=on, status=status):
                    ev = _make_event(self.char1, hours=96)
                    self._sign_up(ev, self.char2, status)
                    self._assert_refused(
                        self.char2,
                        "confirm",
                        ev,
                        during=_event_changes_during_request(ev, on=on, is_cancelled=True),
                    )

    def test_cancelled_wins_when_the_event_also_moves_past_the_deadline(self):
        for on in ("lookup", "write"):
            for switch, target in (("invite", self.char2), ("ping", None)):
                with self.subTest(on=on, switch=switch):
                    ev = _make_event(self.char1, hours=96, participant_cap=3)
                    self._sign_up(ev, self.char2, RSVP.Status.WAITLISTED)
                    changes = {"is_cancelled": True, "scheduled_time": _future(24)}
                    self._assert_refused(
                        self.char1,
                        switch,
                        ev,
                        target=target,
                        during=_event_changes_during_request(ev, on=on, **changes),
                    )

    # -- leaving a cancelled event ------------------------------------------

    def _full_event(self):
        """A one-place event with char2 confirmed and char3 waiting."""
        ev = _make_event(self.char1, hours=96, participant_cap=1)
        going = self._sign_up(ev, self.char2, RSVP.Status.CONFIRMED)
        waiting = self._sign_up(ev, self.char3, RSVP.Status.WAITLISTED)
        return ev, going, waiting

    def test_cancelling_an_rsvp_moves_the_waitlist_only_on_an_active_event(self):
        from evennia_calendar import notices
        from evennia_calendar.signals import waitlist_promoted

        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                ev, going, waiting = self._full_event()
                if cancelled:
                    ev.cancel()
                before = _rsvp_snapshot(waiting)
                with (
                    patch.object(waitlist_promoted, "send") as promoted,
                    patch.object(notices, "notify") as notify,
                ):
                    told = self._run_rsvp(self.char2, ["cancel"], str(ev.pk))
                    after_first = self._snapshots(ev)
                    told_again = self._run_rsvp(self.char2, ["cancel"], str(ev.pk))
                self.assertEqual(told, [f"|yYour RSVP for '{ev.title}' has been cancelled.|n"])
                self.assertEqual(told_again, ["You don't have an active RSVP for that event."])
                self.assertEqual(self._snapshots(ev), after_first)
                going.refresh_from_db()
                waiting.refresh_from_db()
                self.assertEqual(going.status, RSVP.Status.RELEASED)
                self.assertEqual(notify.call_count, 0)
                if cancelled:
                    self.assertEqual(_rsvp_snapshot(waiting), before)
                    self.assertEqual(promoted.call_count, 0)
                else:
                    self.assertEqual(waiting.status, RSVP.Status.CONFIRMED)
                    self.assertEqual(promoted.call_count, 1)

    def test_no_promotion_when_cancelled_during_the_release(self):
        """The waitlist follows the saved event, not the one already loaded."""
        from evennia_calendar.signals import waitlist_promoted

        ev, going, waiting = self._full_event()
        before = _rsvp_snapshot(waiting)
        with (
            _event_changes_during_request(ev, is_cancelled=True) as fired,
            patch.object(waitlist_promoted, "send") as promoted,
        ):
            told = self._run_rsvp(self.char2, ["cancel"], str(ev.pk))
        self.assertEqual(len(fired), 1)
        self.assertEqual(told, [f"|yYour RSVP for '{ev.title}' has been cancelled.|n"])
        going.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(going.status, RSVP.Status.RELEASED)
        self.assertEqual(_rsvp_snapshot(waiting), before)
        self.assertEqual(promoted.call_count, 0)

        # A caller holding an event loaded before the cancellation.
        self.assertFalse(ev.is_cancelled)
        with patch.object(waitlist_promoted, "send") as promoted:
            promote_waitlist(ev, count=2)
        waiting.refresh_from_db()
        self.assertEqual(_rsvp_snapshot(waiting), before)
        self.assertEqual(promoted.call_count, 0)

    def test_a_restored_event_keeps_its_sign_ups(self):
        ev = _make_event(self.char1, hours=96, participant_cap=5)
        invited = self._sign_up(ev, self.char2, RSVP.Status.INVITED)
        waiting = self._sign_up(ev, self.char3, RSVP.Status.WAITLISTED)
        for status in RSVP.Status.values:
            self._sign_up(ev, None, status)
        before = self._snapshots(ev)
        ev.cancel()
        self.assertEqual(self._snapshots(ev), before)
        self._assert_refused(self.char2, "confirm", ev)

        ev.is_cancelled = False
        ev.save()
        self.assertEqual(self._snapshots(ev), before)
        self._run_rsvp(self.char2, ["confirm"], str(ev.pk))
        invited.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(invited.status, RSVP.Status.CONFIRMED)
        self.assertEqual(_rsvp_snapshot(waiting), before[waiting.pk])

    # -- viewing and clashes ------------------------------------------------

    def _run_calendar(self, switches, args):
        from evennia_calendar.commands import CmdCalendar

        return self._run(CmdCalendar, self.char2, switches, args)

    def test_event_view_marks_a_cancelled_event_in_both_layouts(self):
        from evennia_calendar.commands import _event_web_path

        for screenreader, staff in ((False, False), (False, True), (True, False), (True, True)):
            make = _make_staff_event if staff else _make_event
            ev = make(self.char1, hours=96)
            self._sign_up(ev, self.char3, RSVP.Status.CONFIRMED)
            link = f" |lu{_event_web_path(ev.pk)}|lt[↗]|le"
            if screenreader:
                tag = " [cancelled]"
                staff_tag = " [staff lottery event]" if staff else ""
                heading = f"Event #{ev.pk}: {ev.title}{staff_tag}{link}"
            else:
                tag = " |r[CANCELLED]|n"
                staff_tag = " |y[STAFF EVENT — Lottery]|n" if staff else ""
                heading = f" Event |w#{ev.pk}|n — {ev.title}{staff_tag}{link}"
            with patch("evennia_calendar.commands.uses_screenreader", return_value=screenreader):
                active = {}
                for switches in (["view"], []):
                    [active[len(switches)]] = self._run_calendar(switches, str(ev.pk))
                ev.cancel()
                for switches in (["view"], []):
                    with self.subTest(screenreader=screenreader, staff=staff, switches=switches):
                        before = active[len(switches)]
                        self.assertIn(heading, before.split("\n"))
                        self.assertEqual(
                            self._run_calendar(switches, str(ev.pk)),
                            [before.replace(link, tag + link)],
                        )

    def test_bare_command_opens_an_event_or_lists_upcoming_ones(self):
        ev = _make_event(self.char1, title="Lantern Walk", hours=96)
        self.assertEqual(
            self._run_calendar([], str(ev.pk)), self._run_calendar(["view"], str(ev.pk))
        )
        for args in ("", "  "):
            [listing] = self._run_calendar([], args)
            self.assertIn("Lantern Walk", listing)
            self.assertNotIn("Emphasis", listing)
        for args in ("nonsense", "²"):
            [refusal] = self._run_calendar([], args)
            self.assertIn("Event ID must be a number", refusal)

    def test_only_active_events_count_as_exclusion_conflicts(self):
        # The cancelled event sorts first, so the check must look past it.
        first = _make_event(self.char1, title="First Rite", hours=96)
        wanted = _make_event(self.char1, title="Wanted Rite", hours=96)
        last = _make_event(self.char1, title="Last Rite", hours=97)
        for other in (first, last):
            EventExclusion.objects.create(event_a=wanted, event_b=other)
            self._sign_up(other, self.char2, RSVP.Status.CONFIRMED)

        first.cancel()
        [refusal] = self._run_rsvp(self.char2, [], str(wanted.pk))
        self.assertIn("mutually exclusive", refusal)
        self.assertIn("Last Rite", refusal)
        self.assertNotIn("First Rite", refusal)
        self.assertFalse(wanted.rsvps.exists())

        last.cancel()
        self._run_rsvp(self.char2, [], str(wanted.pk))
        self.assertEqual(wanted.rsvps.get().status, RSVP.Status.CONFIRMED)
        self.assertEqual(set(EventExclusion.get_exclusions_for(wanted)), {first, last})


# ---------------------------------------------------------------------------
# Web: EventInviteView anti-favoritism gate
# ---------------------------------------------------------------------------


class TestEventInviteViewAntiCheating(EvenniaTest):
    def _make_request(self, user=None):
        from django.test import RequestFactory

        factory = RequestFactory()
        request = factory.post("/calendar/1/invite/")
        request.user = user or self.account
        return request

    def test_invite_view_raises_on_staff_event(self):
        from django.core.exceptions import PermissionDenied

        from evennia_calendar.views import EventInviteView

        ev = _make_staff_event(self.char1, hours=96)

        class MockRequest:
            user = type(
                "U",
                (),
                {
                    "is_authenticated": True,
                    "is_superuser": False,
                    "locks": type(
                        "L",
                        (),
                        {"check_lockstring": staticmethod(lambda a, b: False)},
                    )(),
                },
            )()

        view = EventInviteView()
        view.request = MockRequest()
        view.kwargs = {"pk": ev.pk}
        with self.assertRaises(PermissionDenied):
            view.check_permission(character_id=self.char1.pk, target=ev)


# ---------------------------------------------------------------------------
# Web: ClusterDetailView attaches a per-event RSVP count
# ---------------------------------------------------------------------------


class TestClusterDetailViewCounts(EvenniaTest):
    """The cluster page exposes a per-event RSVP count (event.rsvp_count).

    Regression: the count must be attached to each member event, not passed
    as a dict the template has to index (which needs a non-stdlib filter).
    """

    def _build_cluster(self):
        cluster = _make_cluster(self.char1)
        when = _future(100)
        ev1 = CalendarEvent.create_event(
            creator=self.char1,
            title="Alpha",
            scheduled_time=when,
            is_staff_event=True,
            cluster=cluster,
        )
        ev2 = CalendarEvent.create_event(
            creator=self.char1,
            title="Beta",
            scheduled_time=when,
            is_staff_event=True,
            cluster=cluster,
        )
        RSVP.objects.create(
            event=ev1,
            character=self.char1,
            character_name=self.char1.key,
            status=RSVP.Status.CONFIRMED,
        )
        RSVP.objects.create(
            event=ev1,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.CONFIRMED,
        )
        return cluster, ev1, ev2

    def test_per_event_counts_attached(self):
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory

        from evennia_calendar.views import ClusterDetailView

        cluster, ev1, ev2 = self._build_cluster()
        factory = RequestFactory()
        request = factory.get("/")
        request.user = AnonymousUser()
        response = ClusterDetailView.as_view()(request, pk=cluster.pk)
        self.assertEqual(response.status_code, 200)
        counts = {ev.pk: ev.rsvp_count for ev in response.context_data["member_events"]}
        self.assertEqual(counts[ev1.pk], 2)
        self.assertEqual(counts[ev2.pk], 0)


# ---------------------------------------------------------------------------
# Web: Template compile checks (12 templates)
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=__name__)
class TestWebPagesRender(EvenniaTest):
    """
    Render every calendar page for real.

    This class used to only call get_template() on each of the twelve files.
    Compiling a template resolves no {% extends %} or {% include %} target and
    reverses no URL, so it could not have caught the NoReverseMatch and
    unparseable-argument faults that shipped in sibling contribs — a page can
    be a guaranteed 500 with every template compiling cleanly. Each case here
    calls response.render() against this module's own URLconf.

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
        self.event = _make_event(self.char1, title="Harvest Revel", hours=48)
        self.cluster = _make_cluster(self.char1, title="Midwinter Slate")
        self.tag = EventTag.objects.create(name="Ritual")

    def _render(self, view, *, path_="/calendar/", user=None, puppet=None, **kwargs):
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
        response.render()
        html = response.content.decode()
        self.assertIn("evennia_calendar/css/evennia_calendar.css", html)
        return html

    def _dispatch_at(
        self,
        view,
        *,
        method,
        path_,
        when,
        user,
        puppet,
        data=None,
        **kwargs,
    ):
        if method == "post":
            request = self.factory.post(path_, data=data or {})
        else:
            request = self.factory.get(path_)
        request.user = user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        now_patch = (
            patch("django.utils.timezone.now", side_effect=when)
            if callable(when)
            else patch("django.utils.timezone.now", return_value=when)
        )
        with (
            patch.object(user, "get_all_puppets", return_value=[puppet]),
            now_patch,
        ):
            response = view.as_view()(request, **kwargs)
            if hasattr(response, "render"):
                response.render()
        return response

    def _as_owner(self, view, **kwargs):
        """Render an authoring page as account/char1, who created the fixtures."""
        return self._render(view, user=self.account, puppet=self.char1, **kwargs)

    # -- read-only pages ----------------------------------------------------

    def test_month_view_renders_the_grid_with_its_events(self):
        html = self._render(CalendarMonthView, path_="/calendar/")
        self.assertIn("Event Calendar", html)
        # The fixture event is 48h out, which may land in the next month.
        when = self.event.scheduled_time
        html = self._render(
            CalendarMonthView, path_=f"/calendar/?year={when.year}&month={when.month}"
        )
        self.assertIn("Harvest Revel", html)
        self.assertIn(self.event.scheduled_time.strftime("%H:%M"), html)
        self.assertIn("evennia-calendar-day-", html)

    def test_grid_times_stay_utc_with_a_local_timezone(self):
        when = self.event.scheduled_time
        with timezone.override("America/Los_Angeles"):
            html = self._render(
                CalendarMonthView, path_=f"/calendar/?year={when.year}&month={when.month}"
            )
        self.assertIn(f"{when:%H:%M} UTC", html)

    def test_month_view_survives_a_junk_year_and_month(self):
        html = self._render(CalendarMonthView, path_="/calendar/?year=abc&month=zz")
        self.assertIn("Event Calendar", html)

    def test_month_list_keeps_full_titles_and_selected_month_events(self):
        when = datetime.datetime(2026, 10, 2, 0, 30, tzinfo=datetime.UTC)
        self.event.scheduled_time = when
        self.event.title = "A long event title that must remain readable on a phone"
        self.event.save()
        other = _make_event(self.char1, title="Outside selected month")
        other.scheduled_time = when.replace(month=11)
        other.save()
        cancelled = _make_event(self.char1, title="Cancelled selected month event")
        cancelled.scheduled_time = when
        cancelled.is_cancelled = True
        cancelled.save()
        with timezone.override("America/Los_Angeles"):
            html = self._render(CalendarMonthView, path_="/calendar/?year=2026&month=10")
        self.assertIn("evennia-calendar-display-auto", html)
        self.assertIn(self.event.title, html)
        self.assertIn("Fri, Oct 02 at 00:30 UTC", html)
        self.assertNotIn("Outside selected month", html)
        self.assertNotIn("Cancelled selected month event", html)

    def test_month_list_renders_its_empty_state(self):
        CalendarEvent.objects.all().delete()
        html = self._render(CalendarMonthView, path_="/calendar/?year=2026&month=10")
        self.assertIn("No events are scheduled for October 2026.", html)
        self.assertIn("+calendar/create", html)

    def test_month_display_choice_and_navigation_survive_year_boundary(self):
        for mode in ("grid", "list"):
            with self.subTest(mode=mode):
                html = self._render(
                    CalendarMonthView, path_=f"/calendar/?year=2026&month=12&view={mode}"
                )
                self.assertIn(f"evennia-calendar-display-{mode}", html)
                self.assertIn(f"year=2027&month=1&view={mode}", html)
                self.assertIn(f"year=2026&month=11&view={mode}", html)
                self.assertIn("year=2026&month=12&view=auto", html)

    def test_unknown_month_display_uses_automatic(self):
        html = self._render(CalendarMonthView, path_="/calendar/?view=unknown")
        self.assertIn("evennia-calendar-display-auto", html)

    def test_list_view_renders_upcoming_events(self):
        html = self._render(CalendarListView, path_="/calendar/list/")
        self.assertIn("Harvest Revel", html)
        self.assertIn(f'href="/calendar/{self.event.pk}/"', html)

    def test_list_view_renders_its_empty_state(self):
        html = self._render(CalendarListView, path_="/calendar/list/?emphasis=combat")
        self.assertIn("No events found matching those filters.", html)

    def test_list_view_second_page_keeps_every_filter(self):
        tag = EventTag.objects.create(name="Fire & Ice")
        wanted = {"is_staff_event": True, "emphasis": "combat", "cluster": self.cluster}
        for number in range(21):
            _make_event(self.char1, f"Duel {number}", hours=-24 - number, **wanted).tags.add(tag)
        # Each of these misses one filter.
        for title, hours, changes in (
            ("Later", 24, {}),
            ("Player run", -24, {"is_staff_event": False}),
            ("Unclustered", -24, {"cluster": None}),
            ("Peaceful", -24, {"emphasis": "social"}),
        ):
            _make_event(self.char1, f"Miss: {title}", hours, **wanted | changes).tags.add(tag)
        _make_event(self.char1, "Miss: Untagged", -24, **wanted)
        filters = "past=1&staff=1&clustered=1&emphasis=combat&tag=Fire+%26+Ice"
        link = filters.replace("&", "&amp;")
        html = self._render(CalendarListView, path_=f"/calendar/list/?{filters}")
        self.assertIn(f'href="?{link}&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 events", html)
        self.assertEqual(html.count("Duel "), 20)
        for page in ("2", "99"):
            with self.subTest(page=page):
                html = self._render(
                    CalendarListView, path_=f"/calendar/list/?{filters}&page={page}"
                )
                self.assertIn("Page 2 of 2 · 21 events", html)
                self.assertEqual(html.count("Duel "), 1)
                self.assertNotIn("Miss:", html)
                self.assertIn(f'href="?{link}&page=1"', html)

    def test_event_detail_renders_description_and_rsvps(self):
        self.event.description = "A feast at the long tables."
        self.event.save()
        RSVP.objects.create(
            event=self.event,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.CONFIRMED,
        )
        html = self._render(
            CalendarEventDetailView, path_=f"/calendar/{self.event.pk}/", pk=self.event.pk
        )
        self.assertIn("Harvest Revel", html)
        self.assertIn("A feast at the long tables.", html)
        self.assertIn(self.char2.key, html)

    def test_event_detail_renders_without_rsvps(self):
        html = self._render(
            CalendarEventDetailView, path_=f"/calendar/{self.event.pk}/", pk=self.event.pk
        )
        self.assertIn("No RSVPs yet.", html)
        self.assertIn("help +rsvp", html)

    def test_event_detail_offers_authoring_links_to_the_creator(self):
        html = self._render(
            CalendarEventDetailView,
            path_=f"/calendar/{self.event.pk}/",
            user=self.account,
            puppet=self.char1,
            pk=self.event.pk,
        )
        self.assertIn(f'href="/calendar/{self.event.pk}/edit/"', html)
        self.assertIn(f'href="/calendar/{self.event.pk}/cancel/"', html)

    def test_cluster_detail_renders_its_ranked_choice_form(self):
        self.event.cluster = self.cluster
        self.event.save()
        html = self._render(
            ClusterDetailView,
            path_=f"/calendar/cluster/{self.cluster.pk}/",
            pk=self.cluster.pk,
        )
        self.assertIn("Midwinter Slate", html)
        self.assertIn("Member Events", html)
        self.assertIn("Harvest Revel", html)

    # -- event authoring ----------------------------------------------------

    def test_event_create_form_renders(self):
        html = self._as_owner(EventCreateView, path_="/calendar/new/")
        self.assertIn("Create New Event", html)
        self.assertIn("id_title", html)
        self.assertIn('name="csrfmiddlewaretoken"', html)

    def test_event_edit_form_renders_with_the_existing_event(self):
        html = self._as_owner(
            EventEditView, path_=f"/calendar/{self.event.pk}/edit/", pk=self.event.pk
        )
        self.assertIn("Edit Event: Harvest Revel", html)
        self.assertIn(f'action="/calendar/{self.event.pk}/edit/"', html)

    def test_cancel_confirmation_page_renders(self):
        html = self._as_owner(
            EventCancelView, path_=f"/calendar/{self.event.pk}/cancel/", pk=self.event.pk
        )
        self.assertIn("Cancel Event: Harvest Revel", html)
        self.assertIn(f'action="/calendar/{self.event.pk}/cancel/"', html)
        self.assertIn("No, go back", html)

    def test_invite_form_renders_its_empty_roster(self):
        html = self._as_owner(
            EventInviteView, path_=f"/calendar/{self.event.pk}/invite/", pk=self.event.pk
        )
        self.assertIn("Invite to: Harvest Revel", html)
        self.assertIn("No characters have been invited yet.", html)

    def test_invite_form_lists_existing_invitations(self):
        RSVP.objects.create(
            event=self.event,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.INVITED,
        )
        html = self._as_owner(
            EventInviteView, path_=f"/calendar/{self.event.pk}/invite/", pk=self.event.pk
        )
        self.assertIn(self.char2.key, html)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_detail_and_form_render_closed_state_at_and_after_deadline(self):
        """The rendered action disappears exactly when invitation closes."""
        from evennia.utils.create import create_object

        ev = _make_event(self.char2, title="Deadline Gathering", hours=96)
        char3 = create_object("typeclasses.characters.Character", key="Char3")
        deadline = ev.confirmation_deadline
        owner = self.account2

        with patch(
            "django.utils.timezone.now", return_value=deadline - datetime.timedelta(seconds=1)
        ):
            before_detail = self._render(
                CalendarEventDetailView,
                path_=f"/calendar/{ev.pk}/",
                user=owner,
                puppet=self.char2,
                pk=ev.pk,
            )
            before_form = self._render(
                EventInviteView,
                path_=f"/calendar/{ev.pk}/invite/",
                user=owner,
                puppet=self.char2,
                pk=ev.pk,
            )
        self.assertIn(f'href="/calendar/{ev.pk}/invite/"', before_detail)
        self.assertIn(f'action="/calendar/{ev.pk}/invite/"', before_form)
        self.assertIn("Send Invite", before_form)

        with patch("django.utils.timezone.now", return_value=deadline):
            at_detail = self._render(
                CalendarEventDetailView,
                path_=f"/calendar/{ev.pk}/",
                user=owner,
                puppet=self.char2,
                pk=ev.pk,
            )
            empty_closed_form = self._render(
                EventInviteView,
                path_=f"/calendar/{ev.pk}/invite/",
                user=owner,
                puppet=self.char2,
                pk=ev.pk,
            )
        self.assertNotIn(f'href="/calendar/{ev.pk}/invite/"', at_detail)
        for control in ("Edit", "Tags", "Cancel Event"):
            self.assertIn(control, at_detail)
        self.assertIn("No characters have been invited yet.", empty_closed_form)
        self.assertIn("Invitations close 48 hours before the event", empty_closed_form)
        self.assertIn('role="status"', empty_closed_form)
        self.assertIn(f'href="/calendar/{ev.pk}/"', empty_closed_form)
        self.assertNotIn(f'action="/calendar/{ev.pk}/invite/"', empty_closed_form)
        self.assertNotIn('name="character_name"', empty_closed_form)
        self.assertNotIn("Send Invite", empty_closed_form)

        RSVP.objects.create(
            event=ev,
            character=char3,
            character_name=char3.key,
            status=RSVP.Status.INVITED,
        )
        with patch(
            "django.utils.timezone.now", return_value=deadline + datetime.timedelta(seconds=1)
        ):
            after_detail = self._render(
                CalendarEventDetailView,
                path_=f"/calendar/{ev.pk}/",
                user=owner,
                puppet=self.char2,
                pk=ev.pk,
            )
            populated_closed_form = self._render(
                EventInviteView,
                path_=f"/calendar/{ev.pk}/invite/",
                user=owner,
                puppet=self.char2,
                pk=ev.pk,
            )
        self.assertNotIn(f'href="/calendar/{ev.pk}/invite/"', after_detail)
        for control in ("Edit", "Tags", "Cancel Event"):
            self.assertIn(control, after_detail)
        self.assertIn(char3.key, populated_closed_form)
        self.assertIn("Invitations close 48 hours before the event", populated_closed_form)
        self.assertNotIn(f'action="/calendar/{ev.pk}/invite/"', populated_closed_form)
        self.assertNotIn("Send Invite", populated_closed_form)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_rejects_stale_and_invalid_forms_at_the_deadline(self):
        """A form opened before close cannot create or change an RSVP later."""
        from evennia.utils.create import create_object

        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        ev = _make_event(self.char2, title="Stale Invite", hours=96, participant_cap=4)
        char3 = create_object("typeclasses.characters.Character", key="Char3")
        char4 = create_object("typeclasses.characters.Character", key="Char4")
        char5 = create_object("typeclasses.characters.Character", key="Char5")
        existing = RSVP.objects.create(
            event=ev,
            character=self.char1,
            character_name=self.char1.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=2,
        )
        existing_before = _rsvp_snapshot(existing)
        notice_count = CalendarNotice.objects.count()
        deadline = ev.confirmation_deadline

        before_form = self._dispatch_at(
            EventInviteView,
            method="get",
            path_=f"/calendar/{ev.pk}/invite/",
            when=deadline - datetime.timedelta(seconds=1),
            user=self.account2,
            puppet=self.char2,
            pk=ev.pk,
        )
        self.assertIn("Send Invite", before_form.content.decode())

        with (
            patch.object(notices, "notify") as notify,
            patch.object(rsvp_status_changed, "send") as send,
        ):
            pre_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline - datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": char3.key},
                pk=ev.pk,
            )
            duplicate_pre_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline - datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": char3.key},
                pk=ev.pk,
            )
            after_preinvited_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline + datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": char3.key},
                pk=ev.pk,
            )
            at_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline,
                user=self.account2,
                puppet=self.char2,
                data={"character_name": char4.key},
                pk=ev.pk,
            )
            after_existing_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline + datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": self.char1.key},
                pk=ev.pk,
            )
            after_new_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline + datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": char5.key},
                pk=ev.pk,
            )
            invalid_response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=deadline + datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={},
                pk=ev.pk,
            )

        self.assertEqual(pre_response.status_code, 302)
        self.assertEqual(duplicate_pre_response.status_code, 302)
        pre_invite = RSVP.objects.get(event=ev, character=char3)
        pre_invite_before = _rsvp_snapshot(pre_invite)
        self.assertEqual(pre_invite.status, RSVP.Status.INVITED)
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(send.call_count, 0)
        for response in (
            at_response,
            after_preinvited_response,
            after_existing_response,
            after_new_response,
            invalid_response,
        ):
            self.assertEqual(response.status_code, 200)
            html = response.content.decode()
            self.assertIn("Invitations close 48 hours before the event", html)
            self.assertNotIn("Send Invite", html)
            self.assertNotIn(f'action="/calendar/{ev.pk}/invite/"', html)
        self.assertFalse(RSVP.objects.filter(event=ev, character=char4).exists())
        self.assertFalse(RSVP.objects.filter(event=ev, character=char5).exists())
        existing.refresh_from_db()
        self.assertEqual(_rsvp_snapshot(existing), existing_before)
        pre_invite.refresh_from_db()
        self.assertEqual(_rsvp_snapshot(pre_invite), pre_invite_before)
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(send.call_count, 0)
        self.assertEqual(CalendarNotice.objects.count(), notice_count)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_rechecks_after_character_lookup(self):
        """A valid web submission crossing close during lookup gets the closed page."""
        from django.db.models.query import QuerySet
        from evennia.utils.create import create_object

        from evennia_calendar import notices
        from evennia_calendar.signals import rsvp_status_changed

        ev = _make_event(self.char2, title="Crossing Invite", hours=96)
        target = create_object("typeclasses.characters.Character", key="Char3")
        deadline = ev.confirmation_deadline
        clock = {"now": deadline - datetime.timedelta(seconds=1)}
        real_first = QuerySet.first

        def first_and_cross(queryset):
            result = real_first(queryset)
            if result is not None and result.pk == target.pk:
                clock["now"] = deadline
            return result

        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock["now"]),
            patch.object(QuerySet, "first", first_and_cross),
            patch.object(notices, "notify") as notify,
            patch.object(rsvp_status_changed, "send") as send,
        ):
            response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=lambda: clock["now"],
                user=self.account2,
                puppet=self.char2,
                data={"character_name": target.key},
                pk=ev.pk,
            )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Invitations close 48 hours before the event", html)
        self.assertNotIn("Send Invite", html)
        self.assertFalse(RSVP.objects.filter(event=ev, character=target).exists())
        self.assertEqual(notify.call_count, 0)
        self.assertEqual(send.call_count, 0)
        self.assertEqual(CalendarNotice.objects.count(), 0)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_is_undone_when_the_deadline_passes_during_the_write(self):
        """A web invitation whose insert ends late is removed and explained."""
        from evennia_calendar import notices

        ev = _make_event(self.char2, title="Slow Invite", hours=96)
        with (
            _deadline_passes_during_rsvp_write(ev) as clock,
            patch.object(notices, "notify") as notify,
        ):
            response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=lambda: clock["now"],
                user=self.account2,
                puppet=self.char2,
                data={"character_name": self.char1.key},
                pk=ev.pk,
            )

        self.assertEqual(clock["now"], ev.confirmation_deadline)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Invitations close 48 hours before the event", html)
        self.assertIn("No characters have been invited yet.", html)
        self.assertNotIn("Send Invite", html)
        self.assertFalse(RSVP.objects.filter(event=ev).exists())
        self.assertEqual(notify.call_count, 0)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_is_refused_when_the_event_is_moved_up_meanwhile(self):
        """A web invitation uses the saved schedule and shows the closed page."""
        from evennia_calendar import notices

        ev = _make_event(self.char2, title="Moved Invite", hours=96)
        with (
            _event_changes_during_request(ev, scheduled_time=_future(24)) as moved,
            patch.object(notices, "notify") as notify,
        ):
            response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=timezone.now(),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": self.char1.key},
                pk=ev.pk,
            )

        ev.refresh_from_db()
        self.assertEqual([{"scheduled_time": ev.scheduled_time}], moved)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Invitations close 48 hours before the event", html)
        self.assertIn("No characters have been invited yet.", html)
        self.assertNotIn("Send Invite", html)
        self.assertFalse(RSVP.objects.filter(event=ev).exists())
        self.assertEqual(notify.call_count, 0)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_is_refused_when_the_event_is_cancelled_meanwhile(self):
        """A web invitation follows the saved event and says it was cancelled."""
        self._check_invite_post_is_cancelled(is_cancelled=True)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_shows_cancelled_when_the_event_is_also_past_the_deadline(self):
        self._check_invite_post_is_cancelled(is_cancelled=True, scheduled_time=_future(24))

    def _check_invite_post_is_cancelled(self, **changes):
        from evennia_calendar import notices

        for on in ("lookup", "write"):
            with self.subTest(on=on):
                ev = _make_event(self.char2, title="Called Off", hours=96)
                with (
                    _event_changes_during_request(ev, on=on, **changes) as fired,
                    patch.object(notices, "notify") as notify,
                ):
                    response = self._dispatch_at(
                        EventInviteView,
                        method="post",
                        path_=f"/calendar/{ev.pk}/invite/",
                        when=timezone.now(),
                        user=self.account2,
                        puppet=self.char2,
                        data={"character_name": self.char1.key},
                        pk=ev.pk,
                    )

                self.assertEqual(len(fired), 1)
                self.assertFalse(RSVP.objects.filter(event=ev).exists())
                self.assertEqual(notify.call_count, 0)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context_data["form"].non_field_errors(),
                    ["That event has been cancelled."],
                )
                html = response.content.decode()
                self.assertIn("That event has been cancelled.", html)
                self.assertNotIn("Invitations close 48 hours", html)
                self.assertNotIn("Send Invite", html)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_page_is_not_found_for_a_cancelled_event(self):
        from django.http import Http404

        ev = _make_event(self.char2, title="Called Off", hours=96)
        ev.cancel()
        for method in ("get", "post"):
            with self.subTest(method=method), self.assertRaises(Http404):
                self._dispatch_at(
                    EventInviteView,
                    method=method,
                    path_=f"/calendar/{ev.pk}/invite/",
                    when=timezone.now(),
                    user=self.account2,
                    puppet=self.char2,
                    data={"character_name": self.char1.key},
                    pk=ev.pk,
                )
        self.assertFalse(RSVP.objects.filter(event=ev).exists())

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_post_keeps_an_rsvp_made_by_a_concurrent_request(self):
        """An RSVP arriving after the lookup wins, with no error and no notice."""
        from django.db.models.query import QuerySet

        from evennia_calendar import notices

        ev = _make_event(self.char2, title="Raced Invite", hours=96)
        real_exists = QuerySet.exists
        raced = []

        def exists_then_lose_race(queryset):
            found = real_exists(queryset)
            if queryset.model is RSVP and not raced:
                raced.append(found)
                RSVP.objects.create(
                    event=ev,
                    character=self.char1,
                    character_name=self.char1.key,
                    status=RSVP.Status.CONFIRMED,
                )
            return found

        with (
            patch.object(QuerySet, "exists", exists_then_lose_race),
            patch.object(notices, "notify") as notify,
        ):
            response = self._dispatch_at(
                EventInviteView,
                method="post",
                path_=f"/calendar/{ev.pk}/invite/",
                when=ev.confirmation_deadline - datetime.timedelta(seconds=1),
                user=self.account2,
                puppet=self.char2,
                data={"character_name": self.char1.key},
                pk=ev.pk,
            )

        self.assertEqual(raced, [False])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ev.rsvps.get().status, RSVP.Status.CONFIRMED)
        self.assertEqual(notify.call_count, 0)

    @override_settings(ROOT_URLCONF=__name__)
    def test_invite_permissions_precede_deadline_and_staff_event_stays_blocked(self):
        """Unauthorized visitors cannot use closure to learn an invite roster."""
        from django.core.exceptions import PermissionDenied
        from evennia.utils.create import create_object

        ev = _make_event(self.char1, title="Private Invite", hours=96)
        private_target = create_object("typeclasses.characters.Character", key="PrivateGuest")
        private_rsvp = RSVP.objects.create(
            event=ev,
            character=private_target,
            character_name=private_target.key,
            status=RSVP.Status.INVITED,
        )
        private_snapshot = _rsvp_snapshot(private_rsvp)
        notice_count = CalendarNotice.objects.count()
        times = (
            ev.confirmation_deadline - datetime.timedelta(seconds=1),
            ev.confirmation_deadline,
            ev.confirmation_deadline + datetime.timedelta(seconds=1),
        )
        for now in times:
            for method in ("get", "post"):
                with self.subTest(now=now, method=method), self.assertRaises(PermissionDenied):
                    self._dispatch_at(
                        EventInviteView,
                        method=method,
                        path_=f"/calendar/{ev.pk}/invite/",
                        when=now,
                        user=self.account2,
                        puppet=self.char2,
                        data={"character_name": self.char2.key},
                        pk=ev.pk,
                    )
                private_rsvp.refresh_from_db()
                self.assertEqual(_rsvp_snapshot(private_rsvp), private_snapshot)
                self.assertEqual(CalendarNotice.objects.count(), notice_count)

        staff_event = _make_staff_event(self.char2, hours=96)
        staff_notice_count = CalendarNotice.objects.count()
        for now in (
            staff_event.confirmation_deadline - datetime.timedelta(seconds=1),
            staff_event.confirmation_deadline,
            staff_event.confirmation_deadline + datetime.timedelta(seconds=1),
        ):
            for method in ("get", "post"):
                with (
                    self.subTest(method=method, staff_event=True, now=now),
                    self.assertRaises(PermissionDenied),
                ):
                    self._dispatch_at(
                        EventInviteView,
                        method=method,
                        path_=f"/calendar/{staff_event.pk}/invite/",
                        when=now,
                        user=self.account2,
                        puppet=self.char2,
                        data={"character_name": self.char1.key},
                        pk=staff_event.pk,
                    )
                self.assertFalse(RSVP.objects.filter(event=staff_event).exists())
                self.assertEqual(CalendarNotice.objects.count(), staff_notice_count)

    # -- tags ---------------------------------------------------------------

    def test_event_tag_form_renders_current_and_available_tags(self):
        html = self._as_owner(
            EventTagView, path_=f"/calendar/{self.event.pk}/tags/", pk=self.event.pk
        )
        self.assertIn("Manage Tags: Harvest Revel", html)
        self.assertIn("No tags applied.", html)
        self.assertIn("Ritual", html)

    def test_tag_create_form_renders_the_existing_tag_list(self):
        html = self._as_owner(EventTagCreateView, path_="/calendar/tags/new/")
        self.assertIn("Create Event Tag", html)
        self.assertIn("Ritual", html)

    # -- exclusions ---------------------------------------------------------

    def test_exclusion_form_renders_its_empty_state(self):
        html = self._as_owner(
            ExclusionManageView,
            path_=f"/calendar/{self.event.pk}/exclusions/",
            pk=self.event.pk,
        )
        self.assertIn("Manage Exclusions: Harvest Revel", html)
        self.assertIn("No exclusions set.", html)

    def test_exclusion_form_lists_excluded_events(self):
        other = _make_event(self.char1, title="Winter Vigil", hours=50)
        low, high = sorted([self.event.pk, other.pk])
        EventExclusion.objects.create(
            event_a_id=low, event_b_id=high, created_by=self.char1, creator_name=self.char1.key
        )
        html = self._as_owner(
            ExclusionManageView,
            path_=f"/calendar/{self.event.pk}/exclusions/",
            pk=self.event.pk,
        )
        self.assertIn("Winter Vigil", html)

    # -- clusters -----------------------------------------------------------

    def test_cluster_create_form_renders(self):
        html = self._as_owner(ClusterCreateView, path_="/calendar/cluster/new/")
        self.assertIn("Create New Cluster", html)
        self.assertIn('action="/calendar/cluster/new/"', html)

    def test_cluster_edit_form_renders_with_the_existing_cluster(self):
        html = self._as_owner(
            ClusterEditView,
            path_=f"/calendar/cluster/{self.cluster.pk}/edit/",
            pk=self.cluster.pk,
        )
        self.assertIn("Edit Cluster: Midwinter Slate", html)

    def test_cluster_membership_form_renders_its_empty_state(self):
        html = self._as_owner(
            ClusterMembershipView,
            path_=f"/calendar/cluster/{self.cluster.pk}/members/",
            pk=self.cluster.pk,
        )
        self.assertIn("Manage Events: Midwinter Slate", html)
        self.assertIn("No member events yet.", html)

    def test_cluster_membership_form_lists_member_events(self):
        self.event.cluster = self.cluster
        self.event.save()
        html = self._as_owner(
            ClusterMembershipView,
            path_=f"/calendar/cluster/{self.cluster.pk}/members/",
            pk=self.cluster.pk,
        )
        self.assertIn("Harvest Revel", html)


# ---------------------------------------------------------------------------
# API: CalendarEventViewSet excludes cancelled events + serializer field set
# ---------------------------------------------------------------------------


class TestCalendarEventViewSet(EvenniaTest):
    def setUp(self):
        super().setUp()
        # Minimal DRF import guard.
        try:
            from rest_framework.test import APIRequestFactory

            self._has_drf = True
        except ImportError:
            self._has_drf = False

    def test_viewset_excludes_cancelled(self):
        if not self._has_drf:
            self.skipTest("djangorestframework not installed")
        from rest_framework.test import APIRequestFactory

        from evennia_calendar.api.views import CalendarEventViewSet

        _make_event(self.char1, title="Active")
        ev_cancelled = _make_event(self.char1, title="Cancelled")
        ev_cancelled.cancel()

        factory = APIRequestFactory()
        request = factory.get("/api/v1/events/")
        request.user = self.account

        view = CalendarEventViewSet.as_view({"get": "list"})
        response = view(request)
        titles = [item["title"] for item in response.data.get("results", response.data)]
        self.assertIn("Active", titles)
        self.assertNotIn("Cancelled", titles)

    def test_serializer_required_fields_present(self):
        if not self._has_drf:
            self.skipTest("djangorestframework not installed")
        from evennia_calendar.api.serializers import CalendarEventSerializer

        required_fields = {
            "id",
            "title",
            "description",
            "scheduled_time",
            "emphasis",
            "emphasis_display",
            "creator_name",
            "is_staff_event",
            "is_cancelled",
            "cluster",
            "cluster_title",
        }
        declared = set(CalendarEventSerializer.Meta.fields)
        self.assertEqual(
            required_fields,
            declared,
            f"Serializer fields mismatch. Missing: {required_fields - declared}",
        )


# ---------------------------------------------------------------------------
# Maps integration: the upcoming_events tile overlay
# ---------------------------------------------------------------------------


@unittest.skipUnless(apps.is_installed("evennia_scenes"), "requires evennia_scenes")
class TestMapsOverlayProvider(EvenniaTest):
    """
    The upcoming_events overlay.

    Behaviour is tested by calling provide() directly, so these cases run
    whether or not evennia_maps is installed — the provider module imports
    nothing from it. They do need evennia_scenes: an event has no room of
    its own and reaches the map only through a linked scene, which is its
    own case below.
    """

    def _scene_in(self, room, *, title="Harbour Watch"):
        Scene = apps.get_model("evennia_scenes", "Scene")
        return Scene.objects.create(
            title=title,
            room=room,
            room_name=room.key,
            creator=self.char1,
            creator_name=self.char1.key,
        )

    def _linked_event(self, room, *, title="Midsummer Fair", **kwargs):
        event = _make_event(self.char1, title=title, **kwargs)
        SceneCalendarLink.objects.create(event=event, scene_id=self._scene_in(room).pk)
        return event

    def _provide(self, *rooms, staff=False):
        rooms = rooms or (self.room1,)
        return maps_overlays.provide(sender=None, room_ids=[room.id for room in rooms], staff=staff)

    def test_upcoming_event_reaches_the_room_through_its_scene(self):
        event = self._linked_event(self.room1)
        self.assertEqual(
            self._provide()["upcoming_events"][self.room1.id],
            [{"id": event.pk, "title": "Midsummer Fair"}],
        )

    def test_event_with_no_linked_scene_is_absent(self):
        _make_event(self.char1)
        self.assertEqual(self._provide()["upcoming_events"], {})

    def test_event_in_another_room_is_absent(self):
        self._linked_event(self.room2)
        self.assertEqual(self._provide(self.room1)["upcoming_events"], {})

    def test_past_event_is_absent(self):
        self._linked_event(self.room1, hours=-2)
        self.assertEqual(self._provide()["upcoming_events"], {})

    def test_cancelled_event_is_absent(self):
        event = self._linked_event(self.room1)
        event.is_cancelled = True
        event.save()
        self.assertEqual(self._provide()["upcoming_events"], {})

    def test_staff_event_is_public_lottery_mode_on_the_map(self):
        # is_staff_event selects lottery RSVP mode, not map visibility.
        event = _make_staff_event(self.char1)
        SceneCalendarLink.objects.create(event=event, scene_id=self._scene_in(self.room1).pk)
        expected = [{"id": event.pk, "title": "Staff Event"}]
        self.assertEqual(self._provide()["upcoming_events"][self.room1.id], expected)
        self.assertEqual(
            self._provide(staff=True)["upcoming_events"][self.room1.id],
            expected,
        )

    def test_events_are_listed_soonest_first(self):
        later = self._linked_event(self.room1, title="Later", hours=72)
        sooner = self._linked_event(self.room1, title="Sooner", hours=12)
        self.assertEqual(
            [entry["id"] for entry in self._provide()["upcoming_events"][self.room1.id]],
            [sooner.pk, later.pk],
        )

    def test_empty_room_ids_returns_nothing(self):
        self.assertEqual(maps_overlays.provide(sender=None, room_ids=[], staff=False), {})

    def test_query_count_is_flat_in_room_count(self):
        # The whole overlay design rests on this: one map render, a fixed
        # number of queries, no matter how big the plane.
        self._linked_event(self.room1)
        self._linked_event(self.room2, title="Elsewhere")
        with self.assertNumQueries(2):
            self._provide(self.room1)
        with self.assertNumQueries(2):
            self._provide(self.room1, self.room2)


class TestMapsOverlayWithoutScenes(EvenniaTest):
    """With no scenes app an event has no way to reach a room."""

    def test_provider_returns_an_empty_overlay(self):
        _make_event(self.char1)
        with patch.object(maps_overlays, "_scene_model", return_value=None):
            overlays = maps_overlays.provide(sender=None, room_ids=[self.room1.id], staff=False)
        self.assertEqual(overlays, {"upcoming_events": {}})


@unittest.skipUnless(
    apps.is_installed("evennia_maps") and apps.is_installed("evennia_scenes"),
    "requires evennia_maps and evennia_scenes",
)
class TestMapsOverlayWiring(EvenniaTest):
    """CalendarConfig.ready() connected the provider to the map's collector."""

    def test_map_collects_the_event_overlay(self):
        from evennia_maps.overlays import collect_overlays

        Scene = apps.get_model("evennia_scenes", "Scene")
        scene = Scene.objects.create(
            title="Harbour Watch",
            room=self.room1,
            room_name=self.room1.key,
            creator=self.char1,
            creator_name=self.char1.key,
        )
        event = _make_event(self.char1, title="Midsummer Fair")
        SceneCalendarLink.objects.create(event=event, scene_id=scene.pk)
        overlays = collect_overlays([self.room1.id], staff=False)
        self.assertEqual(
            overlays["upcoming_events"][self.room1.id],
            [{"id": event.pk, "title": "Midsummer Fair"}],
        )


class TestWebCharacterWithoutLiveSession(EvenniaTest):
    """Regression: a website visitor need not be connected in-game.

    The resolver returned the first live puppet, so an account browsing the
    site without a game session had no character and every write was denied.
    """

    def test_roster_character_resolves_without_a_live_puppet(self):
        from evennia_calendar.permissions import get_character_id, require_character

        self.account2.characters.add(self.char2)
        self.assertEqual(get_character_id(self.account2), self.char2.pk)
        from types import SimpleNamespace

        request = SimpleNamespace(user=self.account2)
        self.assertEqual(require_character(request), self.char2.pk)


@override_settings(ROOT_URLCONF=__name__)
class TestClusterPageWithoutLiveSession(EvenniaTest):
    """Regression: the cluster RSVP page kept its own first-live-puppet lookup.

    A visitor not connected in-game saw "Log in with a character to RSVP"
    instead of their ranked preferences, and could not RSVP from the website.
    """

    def setUp(self):
        super().setUp()
        self.account2.characters.add(self.char2)
        self.cluster = _make_cluster(self.char1, title="Midwinter Slate", locked=True)
        self.event = _make_event(self.char1, title="Harvest Revel", cluster=self.cluster)

    def _request(self, method="get", data=None):
        request = getattr(RequestFactory(), method)(f"/calendar/cluster/{self.cluster.pk}/", data)
        request.user = self.account2
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def test_existing_preferences_show_without_a_live_puppet(self):
        crsvp = ClusterRSVP.objects.create(
            cluster=self.cluster, character=self.char2, character_name=self.char2.key
        )
        ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=self.event, rank=1)
        response = ClusterDetailView.as_view()(self._request(), pk=self.cluster.pk)
        response.render()
        html = response.content.decode()
        self.assertEqual(response.context_data["existing_ranked_ids"], [self.event.pk])
        self.assertIn(f"Posting as <strong>{self.char2.key}</strong>", html)
        self.assertIn('aria-describedby="form-acting-as"', html)
        self.assertNotIn("to RSVP.</p>", html)

    def test_rsvp_without_a_live_puppet(self):
        request = self._request("post", {"preferences": [self.event.pk]})
        request._dont_enforce_csrf_checks = True
        response = ClusterDetailView.as_view()(request, pk=self.cluster.pk)
        self.assertEqual(response.status_code, 302)
        crsvp = ClusterRSVP.objects.get(cluster=self.cluster, character=self.char2)
        self.assertEqual([p.event_id for p in crsvp.get_ordered_preferences()], [self.event.pk])

    def test_authoring_form_names_the_acting_character(self):
        request = RequestFactory().get("/calendar/new/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        self.account.characters.add(self.char1)
        response = EventCreateView.as_view()(request)
        response.render()
        self.assertIn(f"Posting as <strong>{self.char1.key}</strong>", response.content.decode())


# ---------------------------------------------------------------------------
# Notices: draws, places, invites and reminders reach the player
# ---------------------------------------------------------------------------


@override_settings(NOTICES_ENABLED=False, LINKS_NOTICE_SOURCES={})
class TestNotices(EvenniaTest):
    """Each notice reaches a connected player now and an offline one at next puppet."""

    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)

    def _waiting(self, character, kind=None):
        from evennia_calendar.models import CalendarNotice

        rows = CalendarNotice.objects.filter(character=character, delivered_at__isnull=True)
        return rows.filter(kind=kind) if kind else rows

    def _deliver(self, character):
        """Puppet *character* through Evennia's signal and return what it was told."""
        from types import SimpleNamespace

        from evennia.server.signals import SIGNAL_OBJECT_POST_PUPPET

        account = self.account if character == self.char1 else self.account2
        session = SimpleNamespace(get_account=lambda: account, get_puppet=lambda: character)
        with (
            patch.object(character, "msg") as msg,
            patch("evennia_calendar.notices._connected_sessions", return_value=[session]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            SIGNAL_OBJECT_POST_PUPPET.send(sender=character, session=None)
        return "\n".join(str(call.args[0]) for call in msg.call_args_list)

    def _online(self, *characters):
        from contextlib import contextmanager
        from types import SimpleNamespace

        from evennia_calendar import notices

        @contextmanager
        def connections():
            def sessions(character):
                account = self.account if character == self.char1 else self.account2
                return (
                    [SimpleNamespace(get_account=lambda: account, get_puppet=lambda: character)]
                    if character in characters
                    else []
                )

            with (
                patch.object(notices, "is_online", side_effect=lambda char: char in characters),
                patch.object(notices, "_connected_sessions", side_effect=sessions),
                self.captureOnCommitCallbacks(execute=True),
            ):
                yield

        return connections()

    def _waitlisted(self, ev, character, position=1):
        return RSVP.objects.create(
            event=ev,
            character=character,
            character_name=character.key,
            status=RSVP.Status.WAITLISTED,
            waitlist_position=position,
        )

    def test_a_player_drawn_while_offline_is_told_at_next_puppet(self):
        ev = _make_staff_event(self.char1, cap=2, hours=96)
        _rsvp_lottery(ev, self.char2)
        with self._online():
            run_lottery(ev, rng=_seeded_rng())
        self.assertEqual(self._waiting(self.char2, "drawn").count(), 1)

        told = self._deliver(self.char2)
        self.assertIn("You were drawn for", told)
        self.assertIn(f"+rsvp/confirm {ev.pk}", told)
        self.assertFalse(self._waiting(self.char2).exists())
        self.assertEqual(self._deliver(self.char2), "")  # Shown once.

    def test_a_connected_player_is_told_at_once(self):
        ev = _make_staff_event(self.char1, cap=2, hours=96)
        _rsvp_lottery(ev, self.char2)
        with patch.object(self.char2, "msg") as msg, self._online(self.char2):
            run_lottery(ev, rng=_seeded_rng())
        msg.assert_called_once()
        self.assertIn("You were drawn for", msg.call_args.args[0])
        self.assertFalse(self._waiting(self.char2).exists())

    def test_a_waiting_notice_that_no_longer_applies_is_dropped(self):
        """Released before they logged in: no request to confirm a lost place."""
        ev = _make_staff_event(self.char1, cap=2, hours=96)
        _rsvp_lottery(ev, self.char2)
        with self._online():
            run_lottery(ev, rng=_seeded_rng())
            expire_unconfirmed(ev)
        self.assertEqual(self._deliver(self.char2), "")
        self.assertFalse(self._waiting(self.char2).exists())

    def test_a_cancelled_event_drops_its_waiting_notices(self):
        ev = _make_staff_event(self.char1, cap=2, hours=96)
        _rsvp_lottery(ev, self.char2)
        with self._online():
            run_lottery(ev, rng=_seeded_rng())
        ev.is_cancelled = True
        ev.save(update_fields=["is_cancelled"])
        self.assertEqual(self._deliver(self.char2), "")

    def test_a_cluster_draw_tells_each_seated_player(self):
        cluster = _make_cluster(self.char1, locked=True)
        ev = _make_staff_event(self.char1, cap=2, hours=100, cluster=cluster)
        crsvp = ClusterRSVP.objects.create(
            cluster=cluster, character=self.char2, character_name=self.char2.key
        )
        ClusterRSVPPreference.objects.create(cluster_rsvp=crsvp, event=ev, rank=1)
        with self._online():
            run_cluster_lottery(cluster, rng=_seeded_rng())
        self.assertIn("You were drawn for", self._deliver(self.char2))

    def test_moving_up_the_waitlist_says_the_place_is_yours(self):
        ev = _make_event(self.char1, participant_cap=1)
        self._waitlisted(ev, self.char2)
        with self._online():
            promote_waitlist(ev, count=1)
        told = self._deliver(self.char2)
        self.assertIn("you're confirmed", told)
        self.assertNotIn("+rsvp/confirm", told)

    def test_a_host_ping_offers_the_place_once(self):
        from evennia_calendar.commands import CmdRsvp

        ev = _make_event(self.char1, hours=96, participant_cap=1)
        self._waitlisted(ev, self.char2)
        cmd = CmdRsvp()
        cmd.caller, cmd.switches, cmd.args = self.char1, ["ping"], str(ev.pk)
        with patch.object(self.char2, "msg") as msg, self._online(self.char2):
            cmd.func()
        msg.assert_called_once()
        self.assertIn("A place has opened", msg.call_args.args[0])
        self.assertIn(f"+rsvp/confirm {ev.pk}", msg.call_args.args[0])

    def test_a_host_invite_names_the_host_and_waits_for_an_offline_guest(self):
        from evennia_calendar.commands import CmdRsvp

        ev = _make_event(self.char1, hours=96, participant_cap=3)
        cmd = CmdRsvp()
        cmd.caller, cmd.switches, cmd.args = self.char1, ["invite"], f"{ev.pk}={self.char2.key}"
        with self._online():
            cmd.func()
        told = self._deliver(self.char2)
        self.assertIn(f"{self.char1.key} has invited you", told)
        self.assertIn(f"+rsvp/confirm {ev.pk}", told)

    @override_settings(ROOT_URLCONF=__name__)
    def test_a_web_invite_tells_the_guest(self):
        ev = _make_event(self.char1, hours=96, participant_cap=3)
        view = EventInviteView()
        view.request = RequestFactory().post("/")
        view.kwargs = {"pk": ev.pk}
        view.get_character = lambda: self.char1.pk
        form = type("Form", (), {"cleaned_data": {"character_name": self.char2.key}})()
        with self._online():
            view.form_valid(form)
        self.assertIn(f"{self.char1.key} has invited you", self._deliver(self.char2))

    def test_the_sweep_reminds_each_confirmed_player_once(self):
        from evennia_calendar.scheduler import _sweep_events

        ev = _make_event(self.char1, hours=12)
        RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.CONFIRMED,
        )
        released = RSVP.objects.create(
            event=ev,
            character=self.char1,
            character_name=self.char1.key,
            status=RSVP.Status.RELEASED,
        )
        with self._online():
            _sweep_events()
            _sweep_events()
        told = self._deliver(self.char2)
        self.assertEqual(told.count("Reminder:"), 1)
        self.assertIn(ev.title, told)
        self.assertFalse(released.notices.exists())

        with self._online():
            _sweep_events()
        self.assertEqual(self._deliver(self.char2), "")

    def test_a_cancelled_event_sends_no_reminder(self):
        from evennia_calendar.scheduler import _sweep_events

        ev = _make_event(self.char1, hours=12)
        rsvp = RSVP.objects.create(
            event=ev,
            character=self.char2,
            character_name=self.char2.key,
            status=RSVP.Status.CONFIRMED,
        )
        ev.is_cancelled = True
        ev.save(update_fields=["is_cancelled"])
        with self._online():
            _sweep_events()
        self.assertFalse(rsvp.notices.exists())

    def test_a_failing_notice_never_breaks_the_draw(self):
        from evennia_calendar import notices

        ev = _make_staff_event(self.char1, cap=2, hours=96)
        _rsvp_lottery(ev, self.char2)
        with patch.object(notices, "notify", side_effect=RuntimeError("boom")):
            run_lottery(ev, rng=_seeded_rng())
        ev.refresh_from_db()
        self.assertIsNotNone(ev.lottery_drawn_at)
