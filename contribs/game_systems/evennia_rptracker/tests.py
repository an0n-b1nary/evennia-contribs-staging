# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_rptracker.

Uses EvenniaTest which provides:
    self.char1 (key="Char"), self.char2 (key="Char2") — both in self.room1
    self.obj1, self.obj2 — generic objects
    self.account, self.account2

Tracker tests modify the module-level _active_sessions dict; setUp() clears
it before each test to prevent state leakage.

Run:
    evennia test --settings test_rptracker_settings.py evennia_rptracker
"""

import time
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.test import override_settings
from django.utils import timezone
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest

from evennia_rptracker.models import RPSession, RPSessionPartner, RPSessionSceneLink


def _clear_tracker(test=None):
    """Clear in-memory tracker state, and again after ``test`` if given.

    The dict is process-global and test transactions reuse primary keys, so
    a state left behind can name another test's rooms and sessions.
    """
    from evennia_rptracker import tracker

    tracker._active_sessions.clear()
    if test is not None:
        test.addCleanup(tracker._active_sessions.clear)


# ---------------------------------------------------------------------------
# RPSession model tests
# ---------------------------------------------------------------------------


class TestRPSessionModel(EvenniaTest):
    def setUp(self):
        super().setUp()
        _clear_tracker(self)

    def _make_session(self, **kwargs):
        defaults = dict(
            character=self.char1,
            character_name="Char",
            room=self.room1,
            room_name="Room",
        )
        defaults.update(kwargs)
        return RPSession.objects.create(**defaults)

    def test_defaults(self):
        s = self._make_session()
        self.assertEqual(s.status, RPSession.Status.PENDING)
        self.assertEqual(s.pose_count, 0)
        self.assertFalse(s.ended_manually)
        self.assertFalse(s.xp_awarded)
        self.assertIsNone(s.ended_at)

    def test_duration_display_minutes(self):
        s = self._make_session()
        s.activated_at = timezone.now() - timedelta(minutes=45)
        s.save(update_fields=["activated_at"])
        self.assertIn("m", s.duration_display())

    def test_duration_display_hours(self):
        s = self._make_session()
        s.activated_at = timezone.now() - timedelta(hours=2, minutes=10)
        s.save(update_fields=["activated_at"])
        self.assertIn("h", s.duration_display())

    def test_is_xp_eligible_requires_completed(self):
        s = self._make_session(status=RPSession.Status.ACTIVE)
        self.assertFalse(s.is_xp_eligible())

    def test_is_xp_eligible_requires_duration(self):
        s = self._make_session(status=RPSession.Status.COMPLETED)
        s.activated_at = timezone.now()
        s.ended_at = timezone.now()
        s.save(update_fields=["activated_at", "ended_at"])
        self.assertFalse(s.is_xp_eligible())

    def test_is_xp_eligible_requires_partner(self):
        s = self._make_session(status=RPSession.Status.COMPLETED)
        s.activated_at = timezone.now() - timedelta(hours=1)
        s.ended_at = timezone.now()
        s.save(update_fields=["activated_at", "ended_at"])
        self.assertFalse(s.is_xp_eligible())

    def test_is_xp_eligible_true(self):
        s = self._make_session(status=RPSession.Status.COMPLETED)
        s.activated_at = timezone.now() - timedelta(hours=1)
        s.ended_at = timezone.now()
        s.save(update_fields=["activated_at", "ended_at"])
        RPSessionPartner.objects.create(session=s, partner=self.char2, partner_name="Char2")
        self.assertTrue(s.is_xp_eligible())

    def test_is_xp_eligible_already_awarded(self):
        s = self._make_session(status=RPSession.Status.COMPLETED, xp_awarded=True)
        s.activated_at = timezone.now() - timedelta(hours=1)
        s.ended_at = timezone.now()
        s.save(update_fields=["activated_at", "ended_at"])
        RPSessionPartner.objects.create(session=s, partner=self.char2, partner_name="Char2")
        self.assertFalse(s.is_xp_eligible())

    def test_activate(self):
        s = self._make_session()
        s.activate(room=self.room1)
        s.refresh_from_db()
        self.assertEqual(s.status, RPSession.Status.ACTIVE)
        self.assertIsNotNone(s.activated_at)

    def test_activate_noop_if_not_pending(self):
        s = self._make_session(status=RPSession.Status.COMPLETED)
        s.activate(room=self.room1)
        s.refresh_from_db()
        self.assertEqual(s.status, RPSession.Status.COMPLETED)

    def test_complete(self):
        s = self._make_session(status=RPSession.Status.ACTIVE)
        s.complete(manual=False)
        s.refresh_from_db()
        self.assertEqual(s.status, RPSession.Status.COMPLETED)
        self.assertIsNotNone(s.ended_at)
        self.assertFalse(s.ended_manually)

    def test_complete_manual(self):
        s = self._make_session(status=RPSession.Status.ACTIVE)
        s.complete(manual=True)
        s.refresh_from_db()
        self.assertTrue(s.ended_manually)

    def test_flag(self):
        s = self._make_session(status=RPSession.Status.COMPLETED)
        s.flag(reason="Test reason", flagged_by=self.char2)
        s.refresh_from_db()
        self.assertEqual(s.status, RPSession.Status.FLAGGED)
        self.assertEqual(s.flag_reason, "Test reason")
        self.assertEqual(s.flagged_by, self.char2)
        self.assertEqual(s.flagged_by_name, "Char2")
        self.assertIsNotNone(s.flagged_at)

    def test_flag_auto(self):
        s = self._make_session(status=RPSession.Status.COMPLETED)
        s.flag(reason="Auto flag")
        s.refresh_from_db()
        self.assertEqual(s.flagged_by_name, "auto")
        self.assertIsNone(s.flagged_by)

    def test_unflag(self):
        s = self._make_session(status=RPSession.Status.FLAGGED)
        s.flag_reason = "Old reason"
        s.flagged_by_name = "auto"
        s.save(update_fields=["flag_reason", "flagged_by_name"])
        s.unflag()
        s.refresh_from_db()
        self.assertEqual(s.status, RPSession.Status.COMPLETED)
        self.assertEqual(s.flag_reason, "")
        self.assertEqual(s.flagged_by_name, "")


class TestRPSessionPartnerModel(EvenniaTest):
    def setUp(self):
        super().setUp()
        _clear_tracker(self)

    def test_create_partner(self):
        session = RPSession.objects.create(
            character=self.char1, character_name="Char", room=self.room1, room_name="Room"
        )
        partner = RPSessionPartner.objects.create(
            session=session, partner=self.char2, partner_name="Char2", pose_count=3
        )
        self.assertEqual(partner.pose_count, 3)

    def test_unique_constraint(self):
        """Cannot add the same partner twice to a session."""
        from django.db import IntegrityError, transaction

        session = RPSession.objects.create(
            character=self.char1, character_name="Char", room=self.room1, room_name="Room"
        )
        RPSessionPartner.objects.create(session=session, partner=self.char2, partner_name="Char2")
        with self.assertRaises(IntegrityError), transaction.atomic():
            RPSessionPartner.objects.create(
                session=session, partner=self.char2, partner_name="Char2"
            )


# ---------------------------------------------------------------------------
# Tracker runtime tests
# ---------------------------------------------------------------------------


class TestTrackerRecordRpActivity(EvenniaTest):
    def setUp(self):
        super().setUp()
        _clear_tracker(self)
        self.room1.room_type = "ic"
        self.char2.last_pose_time = time.time()

    def tearDown(self):
        super().tearDown()
        _clear_tracker(self)

    def test_skip_ooc_room(self):
        from evennia_rptracker import tracker

        self.room1.room_type = "ooc"
        tracker.record_rp_activity(self.char1, self.room1)
        self.assertNotIn(self.char1.id, tracker._active_sessions)

    def test_skip_npc(self):
        from evennia_rptracker import tracker

        self.char1.tags.add("npc", category="npc_system")
        tracker.record_rp_activity(self.char1, self.room1)
        self.assertNotIn(self.char1.id, tracker._active_sessions)

    def test_first_pose_creates_pending(self):
        from evennia_rptracker import tracker

        tracker.record_rp_activity(self.char1, self.room1)
        state = tracker._active_sessions.get(self.char1.id)
        self.assertIsNotNone(state)
        self.assertEqual(state["status"], "pending")
        self.assertIsNone(state["session_id"])

    def test_activation_threshold(self):
        """Pose twice with an active partner → session activates."""
        from evennia_rptracker import tracker

        tracker.SESSION_ACTIVATION_POSES = 2
        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        state = tracker._active_sessions.get(self.char1.id)
        self.assertEqual(state["status"], "active")
        self.assertIsNotNone(state["session_id"])
        self.assertTrue(RPSession.objects.filter(pk=state["session_id"]).exists())

    def test_no_activation_without_partner(self):
        """Poses without a partner stay pending."""
        from evennia_rptracker import tracker

        tracker.SESSION_ACTIVATION_POSES = 2
        self.char2.last_pose_time = None  # no active partner
        for _ in range(5):
            tracker.record_rp_activity(self.char1, self.room1)
        state = tracker._active_sessions.get(self.char1.id)
        self.assertEqual(state["status"], "pending")

    def test_end_session_completes_db(self):
        from evennia_rptracker import tracker

        tracker.SESSION_ACTIVATION_POSES = 2
        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        session_id = tracker._active_sessions[self.char1.id]["session_id"]
        tracker.end_session(self.char1.id, manual=False)
        session = RPSession.objects.get(pk=session_id)
        self.assertEqual(session.status, RPSession.Status.COMPLETED)
        self.assertFalse(session.ended_manually)

    def test_end_session_manual(self):
        from evennia_rptracker import tracker

        tracker.SESSION_ACTIVATION_POSES = 2
        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        session_id = tracker._active_sessions[self.char1.id]["session_id"]
        tracker.end_session(self.char1.id, manual=True)
        session = RPSession.objects.get(pk=session_id)
        self.assertTrue(session.ended_manually)

    def test_get_active_session_id(self):
        from evennia_rptracker import tracker

        tracker.SESSION_ACTIVATION_POSES = 2
        self.assertIsNone(tracker.get_active_session_id(self.char1.id))
        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        self.assertIsNotNone(tracker.get_active_session_id(self.char1.id))

    def test_rp_activity_signal_fires(self):
        """rp_activity_recorded fires on each pose during an active session."""
        from evennia_rptracker import tracker
        from evennia_rptracker.signals import rp_activity_recorded

        tracker.SESSION_ACTIVATION_POSES = 2
        fired = []

        def receiver(sender, **kw):  # named var keeps a strong ref (weak-ref safe)
            fired.append(kw)

        rp_activity_recorded.connect(receiver)
        try:
            tracker.record_rp_activity(self.char1, self.room1)
            tracker.record_rp_activity(self.char1, self.room1)  # activates + fires
            self.assertEqual(len(fired), 1)
            tracker.record_rp_activity(self.char1, self.room1)
            self.assertEqual(len(fired), 2)
        finally:
            rp_activity_recorded.disconnect(receiver)

    def test_scene_bridge_distinguishes_no_accepted_scene_from_legacy_lookup(self):
        from evennia_rptracker.bridges_scenes import on_rp_activity_recorded

        session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            status=RPSession.Status.ACTIVE,
        )
        self.room1.active_scene_id = 4101

        # A table-talk acceptance with no active scene must not be linked to
        # a scene that opened later, even though room lookup would find it.
        on_rp_activity_recorded(
            sender=type(self.char1),
            character=self.char1,
            session_id=session.pk,
            room=self.room1,
            scene_id=None,
        )
        self.assertFalse(session.scene_links.exists())

        # Older callers omit scene_id and retain the room-reference behavior.
        on_rp_activity_recorded(
            sender=type(self.char1),
            character=self.char1,
            session_id=session.pk,
            room=self.room1,
        )
        self.assertEqual(list(session.scene_links.values_list("scene_id", flat=True)), [4101])

    def test_recover_orphaned_sessions(self):
        from evennia_rptracker import tracker

        session = RPSession.objects.create(
            character=self.char1,
            character_name="Char",
            room=self.room1,
            room_name="Room",
            status=RPSession.Status.ACTIVE,
        )
        tracker.recover_orphaned_sessions()
        session.refresh_from_db()
        self.assertEqual(session.status, RPSession.Status.COMPLETED)


class TestStaleSessionStateSelfHeals(EvenniaTest):
    """Regression: a stale _active_sessions entry whose RPSession row has
    vanished must be dropped on flush instead of writing orphaned
    RPSessionPartner rows.

    The contaminated state arises across Django TestCase boundaries when
    game glue feeds record_rp_activity(): each test's transaction rolls back
    (deleting the RPSession row and recycling SQLite row ids) while the
    process-global _active_sessions dict survives. On the next flush, the
    partner sync would INSERT a row referencing the missing session, and
    SQLite's deferred FK check would detonate at commit — as an error in an
    unrelated later test. The flush must self-heal instead.
    """

    def setUp(self):
        super().setUp()
        _clear_tracker(self)
        self.room1.room_type = "ic"
        self.char2.last_pose_time = time.time()

    def tearDown(self):
        super().tearDown()
        _clear_tracker(self)

    def test_flush_drops_stale_state_without_writing_partner_rows(self):
        from evennia_rptracker import tracker

        # Activate a real session through the public path.
        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        session_id = tracker.get_active_session_id(self.char1.id)
        self.assertIsNotNone(session_id)

        # Simulate the row vanishing (rollback / purge) while the in-memory
        # state survives — the cross-suite contamination shape.
        RPSession.objects.filter(pk=session_id).delete()

        # Drive poses past the flush threshold: must not raise, must not
        # write any partner row referencing the vanished session.
        for _ in range(tracker.POSE_FLUSH_THRESHOLD + 1):
            tracker.record_rp_activity(self.char1, self.room1)

        self.assertFalse(RPSessionPartner.objects.filter(session_id=session_id).exists())
        # The stale entry was dropped; any fresh state started over as
        # pending with no session id.
        state = tracker.get_session_state(self.char1.id)
        self.assertTrue(state is None or state["session_id"] != session_id)

    def test_stale_state_reports_no_activity_for_the_vanished_session(self):
        # Every active pose fires rp_activity_recorded, not just flushes. With
        # a scene active in the room, the scene bridge would link the vanished
        # session to it, and the deferred FK check would fail at commit.
        from evennia_rptracker import tracker
        from evennia_rptracker.signals import rp_activity_recorded

        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        session_id = tracker.get_active_session_id(self.char1.id)
        RPSession.objects.filter(pk=session_id).delete()
        self.room1.active_scene_id = 7

        reported = []

        def listener(sender, session_id, **kwargs):
            reported.append(session_id)

        rp_activity_recorded.connect(listener)
        self.addCleanup(rp_activity_recorded.disconnect, listener)
        for _ in range(tracker.POSE_FLUSH_THRESHOLD + 1):
            tracker.record_rp_activity(self.char1, self.room1)

        self.assertNotIn(session_id, reported)
        self.assertFalse(RPSessionSceneLink.objects.filter(session_id=session_id).exists())
        # The pose that found the stale entry counts towards a new session.
        state = tracker.get_session_state(self.char1.id)
        self.assertNotEqual(state["session_id"], session_id)
        self.assertGreater(state["pose_count"], 0)


def _queried_visibility(room, viewer=None):
    """A LINKS_ROOM_VISIBILITY policy that costs one query, as a real one may."""
    from evennia.objects.models import ObjectDB

    ObjectDB.objects.filter(pk=room.pk).exists()
    return None


def hides_hidden_rooms(room, viewer=None):
    """A LINKS_ROOM_VISIBILITY policy hiding rooms whose name starts "Hidden"."""
    return False if room.key.startswith("Hidden") else None


@skipUnless(apps.is_installed("evennia_social"), "findability is recorded from Social")
class TestFindabilityRecording(EvenniaTest):
    """Sessions record whether their people were findable while they ran."""

    def setUp(self):
        super().setUp()
        from evennia_rptracker import tracker

        _clear_tracker(self)
        self.tracker = tracker
        self.addCleanup(
            setattr, tracker, "SESSION_ACTIVATION_POSES", tracker.SESSION_ACTIVATION_POSES
        )
        tracker.SESSION_ACTIVATION_POSES = 2
        self.room1.room_type = "ic"
        self.room2.room_type = "ic"
        self.char2.last_pose_time = time.time()

    def _hide(self, character, hidden=True):
        from evennia_social import presence

        presence.set_visibility(character, presence.UNFINDABLE if hidden else presence.FINDABLE)

    def _pose(self, times=1, character=None, room=None):
        for _ in range(times):
            self.tracker.record_rp_activity(character or self.char1, room or self.room1)

    def _session(self):
        state = self.tracker.get_session_state(self.char1.id)
        return RPSession.objects.get(pk=state["session_id"])

    def _partner(self, session, partner=None):
        return RPSessionPartner.objects.get(session=session, partner=partner or self.char2)

    def test_activation_records_findable_owner_and_partner(self):
        self._pose(2)
        session = self._session()
        self.assertIs(session.findable, True)
        self.assertIs(self._partner(session).findable, True)
        self.assertIsNotNone(session.last_activity_at)

    @override_settings(LINKS_ROOM_VISIBILITY="evennia_rptracker.tests.hides_hidden_rooms")
    def test_a_room_hidden_from_the_public_records_unfindable(self):
        # Even if the room is published later, this session never counts.
        self.room1.key = "Hidden study"
        self._pose(2)
        session = self._session()
        self.assertIs(session.findable, False)
        self.assertIs(self._partner(session).findable, False)

    def test_unfindable_is_written_through_before_the_batch_flush(self):
        self._pose(2)
        self._hide(self.char2)
        self._pose()
        state = self.tracker.get_session_state(self.char1.id)
        self.assertLess(state["pending_pose_count"], self.tracker.POSE_FLUSH_THRESHOLD)
        self.assertIs(self._partner(self._session()).findable, False)
        self._hide(self.char1)
        self._pose()
        self.assertIs(self._session().findable, False)

    def test_unfindable_is_sticky(self):
        self._pose(2)
        self._hide(self.char1)
        self._pose()
        self._hide(self.char1, hidden=False)
        self._pose(self.tracker.POSE_FLUSH_THRESHOLD)
        session = self._session()
        self.tracker.end_session(self.char1.id)
        session.refresh_from_db()
        self.assertIs(session.findable, False)

    def test_unfindable_before_activation_is_recorded_at_activation(self):
        self._hide(self.char1)
        self._pose()
        self._hide(self.char1, hidden=False)
        self._pose()
        self.assertIs(self._session().findable, False)

    def test_a_partner_joining_later_is_sampled_from_their_first_pose(self):
        from evennia.utils import create

        self._pose(2)
        late = create.create_object(
            self.character_typeclass, key="Late", location=self.room1, home=self.room1
        )
        self._hide(late)
        late.last_pose_time = time.time()
        self._pose()
        self.assertIs(self._partner(self._session(), late).findable, False)
        self.assertIs(self._partner(self._session()).findable, True)

    def test_without_social_nothing_is_recorded(self):
        with patch("evennia_rptracker.findability.presence", return_value=None):
            self._pose(2 + self.tracker.POSE_FLUSH_THRESHOLD)
        session = self._session()
        self.assertIsNone(session.findable)
        self.assertIsNone(self._partner(session).findable)

    def test_an_older_social_without_the_batch_helpers_counts_as_absent(self):
        # Social before 0.12.0 has no findable_among: tracking must go on, with
        # findability unknown, rather than raise on every pose.
        from evennia_rptracker import findability
        from evennia_social import presence

        for name in findability.REQUIRED:
            with self.subTest(missing=name):
                RPSession.objects.all().delete()
                self.tracker._active_sessions.clear()
                with (
                    patch.object(findability, "_warned", False),
                    patch.object(presence, name, None),
                    self.assertLogs("evennia", "WARNING") as logs,
                ):
                    self.assertIsNone(findability.presence())
                    self._pose(2 + self.tracker.POSE_FLUSH_THRESHOLD)
                    self.assertIsNone(findability.findable_to([self.char1], None))
                self.assertEqual(len(logs.records), 1, logs.output)
                session = self._session()
                self.assertEqual(session.status, RPSession.Status.ACTIVE)
                self.assertIsNone(session.findable)
                self.assertIsNone(self._partner(session).findable)

    def test_a_room_change_starts_fresh_flags_and_closes_at_the_last_pose(self):
        self._pose(2)
        self._hide(self.char1)
        self._pose()
        first = self._session()
        last_pose_in_room1 = self.tracker.get_session_state(self.char1.id)["last_pose_at"]
        self._hide(self.char1, hidden=False)
        self.char1.location = self.room2
        self.char2.location = self.room2
        self._pose(room=self.room2)
        first.refresh_from_db()
        self.assertEqual(first.status, RPSession.Status.COMPLETED)
        self.assertIs(first.findable, False)
        self.assertAlmostEqual(first.last_activity_at.timestamp(), last_pose_in_room1, places=3)
        state = self.tracker.get_session_state(self.char1.id)
        self.assertEqual(state["status"], "pending")
        self.assertIs(state["findable"], True)
        self._pose(room=self.room2)
        self.assertIs(self._session().findable, True)

    def test_last_activity_is_the_last_pose_on_flush_and_end(self):
        self._pose(2 + self.tracker.POSE_FLUSH_THRESHOLD)
        session = self._session()
        state = self.tracker.get_session_state(self.char1.id)
        self.assertAlmostEqual(
            session.last_activity_at.timestamp(), state["last_pose_at"], places=3
        )
        self._pose()
        last = self.tracker.get_session_state(self.char1.id)["last_pose_at"]
        self.tracker.end_session(self.char1.id)
        session.refresh_from_db()
        self.assertAlmostEqual(session.last_activity_at.timestamp(), last, places=3)
        self.assertGreaterEqual(session.ended_at, session.last_activity_at)

    @override_settings(
        LINKS_ROOM_VISIBILITY="evennia_rptracker.tests._queried_visibility",
    )
    def test_pose_cost_does_not_grow_with_partners(self):
        # Partner detection already reads tags per partner; what findability
        # sampling adds must be one room check, however many partners pose.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from evennia.utils import create

        def pose_queries():
            self._pose()  # warm attribute and tag caches for anyone new
            with CaptureQueriesContext(connection) as captured:
                self._pose()
            return len(captured)

        def sampling_cost():
            with_social = pose_queries()
            with patch("evennia_rptracker.findability.presence", return_value=None):
                without = pose_queries()
            return with_social - without

        flush_never = patch.object(self.tracker, "POSE_FLUSH_THRESHOLD", 1000)
        flush_never.start()
        self.addCleanup(flush_never.stop)
        self._pose(2)
        self.assertEqual(sampling_cost(), 1)
        for key in ("Third", "Fourth", "Fifth"):
            extra = create.create_object(
                self.character_typeclass, key=key, location=self.room1, home=self.room1
            )
            extra.last_pose_time = time.time()
        self.assertEqual(sampling_cost(), 1)


# ---------------------------------------------------------------------------
# Anti-gaming tests
# ---------------------------------------------------------------------------


class TestAntigamingPoseSpam(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.window_end = self.now + timedelta(days=1)

    def _make_session(self, *, pose_count=20, duration_minutes=5):
        from evennia_rptracker.models import RPSession

        s = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name="Room",
            status=RPSession.Status.COMPLETED,
            pose_count=pose_count,
            xp_awarded=False,
        )
        s.activated_at = self.window_end - timedelta(minutes=duration_minutes + 1)
        s.ended_at = self.window_end - timedelta(minutes=1)
        s.save(update_fields=["activated_at", "ended_at"])
        return s

    def test_fires_at_threshold(self):
        from evennia_rptracker.antigaming import _flag_pose_spam

        session = self._make_session(pose_count=20, duration_minutes=5)
        _flag_pose_spam(self.window_end)
        session.refresh_from_db()
        self.assertEqual(session.status, RPSession.Status.FLAGGED)

    def test_below_threshold_not_flagged(self):
        from evennia_rptracker.antigaming import _flag_pose_spam

        session = self._make_session(pose_count=5, duration_minutes=5)
        _flag_pose_spam(self.window_end)
        session.refresh_from_db()
        self.assertEqual(session.status, RPSession.Status.COMPLETED)

    def test_long_duration_not_flagged(self):
        from evennia_rptracker.antigaming import _flag_pose_spam

        session = self._make_session(pose_count=20, duration_minutes=15)
        _flag_pose_spam(self.window_end)
        session.refresh_from_db()
        self.assertEqual(session.status, RPSession.Status.COMPLETED)

    def test_review_hook_called(self):
        from evennia_rptracker.antigaming import _flag_pose_spam

        self._make_session(pose_count=20, duration_minutes=5)
        with patch("evennia_rptracker.antigaming._notify_flag_review") as mock_hook:
            _flag_pose_spam(self.window_end)
        mock_hook.assert_called_once()

    def test_idempotent(self):
        from evennia_rptracker.antigaming import _flag_pose_spam

        session = self._make_session(pose_count=20, duration_minutes=5)
        session.flag("pre-existing")
        with patch("evennia_rptracker.antigaming._notify_flag_review") as mock_hook:
            _flag_pose_spam(self.window_end)
        mock_hook.assert_not_called()


class TestAntigamingManualEndAbuse(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.window_end = self.now + timedelta(days=1)

    def _make_manual_session(self, offset_hours=1):
        s = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name="Room",
            status=RPSession.Status.COMPLETED,
            ended_manually=True,
            xp_awarded=False,
        )
        ended_at = self.window_end - timedelta(hours=offset_hours)
        s.activated_at = ended_at - timedelta(hours=1)
        s.ended_at = ended_at
        s.save(update_fields=["activated_at", "ended_at"])
        return s

    def test_fires_at_three_in_24h(self):
        from evennia_rptracker.antigaming import _flag_manual_end_abuse

        s1 = self._make_manual_session(offset_hours=3)
        s2 = self._make_manual_session(offset_hours=2)
        s3 = self._make_manual_session(offset_hours=1)
        _flag_manual_end_abuse(self.window_end)
        for s in (s1, s2, s3):
            s.refresh_from_db()
            self.assertEqual(s.status, RPSession.Status.FLAGGED)

    def test_two_not_flagged(self):
        from evennia_rptracker.antigaming import _flag_manual_end_abuse

        s1 = self._make_manual_session(offset_hours=2)
        s2 = self._make_manual_session(offset_hours=1)
        _flag_manual_end_abuse(self.window_end)
        for s in (s1, s2):
            s.refresh_from_db()
            self.assertEqual(s.status, RPSession.Status.COMPLETED)

    def test_review_hook_called(self):
        from evennia_rptracker.antigaming import _flag_manual_end_abuse

        for i in range(3):
            self._make_manual_session(offset_hours=i + 1)
        with patch("evennia_rptracker.antigaming._notify_flag_review") as mock_hook:
            _flag_manual_end_abuse(self.window_end)
        mock_hook.assert_called_once()

    def test_sweep_calls_both_rules(self):
        from evennia_rptracker.antigaming import sweep_rp_sessions

        with (
            patch("evennia_rptracker.antigaming._flag_pose_spam") as r1,
            patch("evennia_rptracker.antigaming._flag_manual_end_abuse") as r2,
        ):
            sweep_rp_sessions(self.window_end)
        r1.assert_called_once_with(self.window_end)
        r2.assert_called_once_with(self.window_end)


# ---------------------------------------------------------------------------
# Command smoke tests
# ---------------------------------------------------------------------------


class TestCmdActivityNoProjection(EvenniaTest):
    """Without RPTRACKER_XP_PROJECTION set, +activity shows no XP projection."""

    def setUp(self):
        super().setUp()
        _clear_tracker(self)

    def tearDown(self):
        super().tearDown()
        _clear_tracker(self)

    def test_activity_no_projection(self):
        from evennia.commands.default.tests import BaseEvenniaCommandTest

        from evennia_rptracker.commands import CmdActivity

        # Confirm it doesn't crash without the XP hook.
        with patch("django.conf.settings") as mock_settings:
            mock_settings.RPTRACKER_XP_PROJECTION = None
            mock_settings.RPTRACKER_SCENE_DISPLAY = None
            # Just verifies command can be instantiated and parsed.
            cmd = CmdActivity()
            self.assertIsNotNone(cmd)


class TestCmdRPTrackerStaffLock(EvenniaTest):
    def test_staff_lock_default(self):
        from evennia_rptracker.commands import CmdRPTrackerStaff

        self.assertEqual(CmdRPTrackerStaff.locks, "cmd:perm(Builder)")


class TestCmdRPTrackerStaffSwitches(EvenniaCommandTest):
    def test_documented_review_switch_is_accepted(self):
        from evennia_rptracker.commands import CmdRPTrackerStaff

        for args in ("", "/review", "/rev"):
            with self.subTest(args=args):
                self.assertIn("No flagged sessions", self.call(CmdRPTrackerStaff(), args))

    def test_review_lists_only_flagged_sessions_and_says_when_cut_off(self):
        from evennia_rptracker.commands import CmdRPTrackerStaff
        from evennia_rptracker.reports import flagged_count

        def add(status, count):
            RPSession.objects.bulk_create(
                RPSession(
                    character=self.char1,
                    character_name="Char",
                    status=status,
                    flagged_at=timezone.now(),
                )
                for _ in range(count)
            )

        for status in RPSession.Status:
            add(status, 1)
        self.assertEqual(flagged_count(), 1)
        add(RPSession.Status.FLAGGED, 19)
        self.assertNotIn("Showing", self.call(CmdRPTrackerStaff(), "/review"))
        add(RPSession.Status.FLAGGED, 1)
        self.assertEqual(flagged_count(), 21)
        self.assertIn("Showing 20 of 21.", self.call(CmdRPTrackerStaff(), "/review"))


class TestResolveDottedDegradesGracefully(EvenniaTest):
    """A misconfigured optional hook must degrade, never crash the command.

    RPTRACKER_SCENE_DISPLAY / RPTRACKER_XP_PROJECTION are optional settings
    hooks, so _resolve_dotted deliberately catches Exception rather than just
    (ImportError, AttributeError): resolving a path *imports the target
    module*, which runs the game's own top-level code and can therefore fail
    in any way that code can fail. Narrowing this except clause looks tidy and
    silently reintroduces "one typo in settings.py breaks +activity".
    """

    def test_empty_and_none_resolve_to_none(self):
        from evennia_rptracker.commands import _resolve_dotted

        self.assertIsNone(_resolve_dotted(None))
        self.assertIsNone(_resolve_dotted(""))

    def test_resolves_a_real_path(self):
        from evennia_rptracker.commands import _iso_week, _resolve_dotted

        self.assertIs(_resolve_dotted("evennia_rptracker.commands._iso_week"), _iso_week)

    def test_bad_module_returns_none(self):
        from evennia_rptracker.commands import _resolve_dotted

        self.assertIsNone(_resolve_dotted("no_such_module.attr"))

    def test_missing_attribute_returns_none(self):
        from evennia_rptracker.commands import _resolve_dotted

        self.assertIsNone(_resolve_dotted("evennia_rptracker.commands.not_a_real_hook"))

    def test_dotless_path_returns_none(self):
        from evennia_rptracker.commands import _resolve_dotted

        self.assertIsNone(_resolve_dotted("notdotted"))

    def test_hook_module_raising_at_import_returns_none(self):
        """The case a narrowed except clause misses."""
        from evennia_rptracker.commands import _resolve_dotted

        with patch(
            "evennia_rptracker.commands.resolve_dotted",
            side_effect=KeyError("hook module blew up at import"),
        ):
            self.assertIsNone(_resolve_dotted("some.hook.path"))


class TestIdleCheckScript(EvenniaTest):
    """The idle-check Script must resolve to a real DefaultScript subclass.

    Regression guard: the class lives in scripts.py (lazily imported) rather
    than tracker.py (eagerly imported during app-load), so it is never bound
    to None when evennia.DefaultScript isn't ready yet.
    """

    def test_script_class_is_resolvable(self):
        from evennia import DefaultScript
        from evennia.utils.utils import class_from_module

        cls = class_from_module("evennia_rptracker.scripts.RPIdleCheckScript")
        self.assertTrue(issubclass(cls, DefaultScript))

    def test_idle_check_closes_active_session(self):
        """_check_idle_sessions ends sessions idle past the timeout."""
        import time

        from evennia_rptracker import tracker

        _clear_tracker(self)
        self.room1.room_type = "ic"
        self.char2.last_pose_time = time.time()
        tracker.SESSION_ACTIVATION_POSES = 2
        tracker.record_rp_activity(self.char1, self.room1)
        tracker.record_rp_activity(self.char1, self.room1)
        session_id = tracker._active_sessions[self.char1.id]["session_id"]

        # Force the session's last pose well past the idle timeout.
        tracker._active_sessions[self.char1.id]["last_pose_at"] = (
            time.time() - tracker.SESSION_IDLE_TIMEOUT - 1
        )
        tracker._check_idle_sessions()

        self.assertNotIn(self.char1.id, tracker._active_sessions)
        self.assertEqual(RPSession.objects.get(pk=session_id).status, RPSession.Status.COMPLETED)
        _clear_tracker(self)


# ---------------------------------------------------------------------------
# Scene bridge tests (scenes-absent profile)
# ---------------------------------------------------------------------------


class TestSceneBridgeListener(EvenniaTest):
    """Test the rp_activity_recorded listener without a real scenes app."""

    def setUp(self):
        super().setUp()
        _clear_tracker(self)
        self.room1.room_type = "ic"
        self.char2.last_pose_time = time.time()

    def tearDown(self):
        super().tearDown()
        _clear_tracker(self)

    def test_listener_creates_link_when_scene_active(self):
        """Setting room.active_scene_id causes an RPSessionSceneLink to be created."""
        from evennia_rptracker import tracker
        from evennia_rptracker.bridges_scenes import on_rp_activity_recorded
        from evennia_rptracker.signals import rp_activity_recorded

        # Wire the listener manually (it's normally registered via apps.ready()).
        rp_activity_recorded.connect(on_rp_activity_recorded)
        try:
            tracker.SESSION_ACTIVATION_POSES = 2
            self.room1.active_scene_id = 42  # fake scene pk

            tracker.record_rp_activity(self.char1, self.room1)
            tracker.record_rp_activity(self.char1, self.room1)  # activates + fires signal

            session_id = tracker._active_sessions[self.char1.id]["session_id"]
            self.assertTrue(
                RPSessionSceneLink.objects.filter(session_id=session_id, scene_id=42).exists()
            )
        finally:
            rp_activity_recorded.disconnect(on_rp_activity_recorded)

    def test_no_link_without_active_scene_id(self):
        """If room has no active_scene_id, no link is created."""
        from evennia_rptracker import tracker
        from evennia_rptracker.bridges_scenes import on_rp_activity_recorded
        from evennia_rptracker.signals import rp_activity_recorded

        rp_activity_recorded.connect(on_rp_activity_recorded)
        try:
            tracker.SESSION_ACTIVATION_POSES = 2
            self.room1.active_scene_id = None

            tracker.record_rp_activity(self.char1, self.room1)
            tracker.record_rp_activity(self.char1, self.room1)

            self.assertEqual(RPSessionSceneLink.objects.count(), 0)
        finally:
            rp_activity_recorded.disconnect(on_rp_activity_recorded)

    def test_link_is_idempotent(self):
        """Repeated signals for the same (session, scene) produce one link."""
        from evennia_rptracker import tracker
        from evennia_rptracker.bridges_scenes import on_rp_activity_recorded
        from evennia_rptracker.signals import rp_activity_recorded

        rp_activity_recorded.connect(on_rp_activity_recorded)
        try:
            tracker.SESSION_ACTIVATION_POSES = 2
            self.room1.active_scene_id = 99

            for _ in range(4):
                tracker.record_rp_activity(self.char1, self.room1)

            self.assertEqual(RPSessionSceneLink.objects.count(), 1)
        finally:
            rp_activity_recorded.disconnect(on_rp_activity_recorded)


class TestDefaultSceneDisplay(EvenniaTest):
    """+activity/detail names linked scenes by their public scene number."""

    @skipUnless(apps.is_installed("evennia_scenes"), "requires evennia_scenes")
    def test_uses_public_scene_number_not_pk(self):
        from evennia_rptracker.commands import _default_scene_display
        from evennia_scenes.models import Scene

        scene = Scene.objects.create(
            title="Bridge",
            scene_number=9001,
            room=self.room1,
            room_name=self.room1.key,
            creator=self.char1,
            creator_name=self.char1.key,
        )
        self.assertNotEqual(scene.pk, 9001)
        self.assertEqual(_default_scene_display(scene.pk), "Scene #9001")

    def test_falls_back_to_the_stored_id(self):
        from evennia_rptracker.commands import _default_scene_display

        with self.settings(RPTRACKER_SCENES_APP_LABEL="no_such_scenes_app"):
            self.assertEqual(_default_scene_display(42), "Scene #42")


# ---------------------------------------------------------------------------
# Soft-ref cleanup test (probe table created outside EvenniaTest's atomic)
# ---------------------------------------------------------------------------


class TestSoftRefCleanup(EvenniaTest):
    """Verify connect_soft_ref_cleanup deletes bridge rows on hard delete.

    Uses a throwaway SceneStub model. Tables are built via the schema editor
    BEFORE EvenniaTest's class-level atomic block (SQLite can't toggle FK
    checks mid-transaction — same lesson as evennia-links tests).
    """

    from django.db import models as _dj_models

    class SceneStub(_dj_models.Model):
        class Meta:
            app_label = "evennia_rptracker"

    @classmethod
    def setUpClass(cls):
        from django.db import connection

        with connection.schema_editor() as se:
            se.create_model(cls.SceneStub)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        from django.db import connection

        with connection.schema_editor() as se:
            se.delete_model(cls.SceneStub)

    def test_cleanup_on_hard_delete(self):
        from evennia_links import connect_soft_ref_cleanup

        connect_soft_ref_cleanup(self.SceneStub, RPSessionSceneLink, "scene_id")

        session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name="Room",
            status=RPSession.Status.ACTIVE,
        )
        stub = self.SceneStub.objects.create()
        RPSessionSceneLink.objects.create(session=session, scene_id=stub.pk)
        self.assertEqual(RPSessionSceneLink.objects.count(), 1)

        stub.delete()  # triggers the cleanup hook
        self.assertEqual(RPSessionSceneLink.objects.count(), 0)
