# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Focused Places behavior in fresh partner profiles."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from importlib.util import find_spec
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

import evennia
from django.apps import apps
from django.conf import settings
from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase
from evennia.objects.objects import DefaultCharacter, DefaultRoom
from evennia.server.serversession import ServerSession
from evennia.typeclasses.attributes import AttributeProperty
from evennia.utils.test_resources import EvenniaTest, EvenniaTestMixin

from evennia_posing import PosingCharacterMixin, PosingRoomMixin
from evennia_posing.places import create_place, join_place, table_talk, update_place


def contest_stat_adapter(obj):
    """Provide deterministic test ratings for the hosted PostgreSQL probes."""
    from evennia_rp_rules import DictStatSource, get_ruleset

    ratings = obj.attributes.get("rp_stat_block", category="sandbox")
    if not ratings:
        ratings = {key: stat.scale.rungs[0].label for key, stat in get_ruleset().stats.items()}
    return DictStatSource(ratings, name=obj.key)


if apps.is_installed("evennia_social"):
    from evennia_social import SocialCharacterMixin

    class PlacesCharacter(SocialCharacterMixin, PosingCharacterMixin, DefaultCharacter):
        pass

else:

    class PlacesCharacter(PosingCharacterMixin, DefaultCharacter):
        pass


class PlacesRoom(PosingRoomMixin, DefaultRoom):
    active_scene_id = AttributeProperty(default=None, autocreate=False)


if apps.is_installed("evennia_npcs"):
    from evennia_npcs.typeclasses import NPCCharacterMixin

    class PlacesNPC(NPCCharacterMixin, PlacesCharacter):
        pass


def _messages_for(session):
    return [
        str(call.kwargs["text"])
        for call in evennia.SESSION_HANDLER.data_out.call_args_list
        if call.args and call.args[0] is session and "text" in call.kwargs
    ]


class PlacePartnerSeams(EvenniaTest):
    character_typeclass = PlacesCharacter
    room_typeclass = PlacesRoom

    def setUp(self):
        super().setUp()
        if apps.is_installed("evennia_rptracker"):
            from evennia_rptracker import tracker

            tracker._active_sessions.clear()
            self.addCleanup(tracker._active_sessions.clear)
        self.account.permissions.add("Builder")
        self.account.puppet_object(self.session, self.char1)
        second = ServerSession()
        second.init_session("telnet", ("localhost", "places-peer"), evennia.SESSION_HANDLER)
        second.sessid = 2
        evennia.SESSION_HANDLER.portal_connect(second.get_sync_data())
        self.peer_session = evennia.SESSION_HANDLER.session_from_sessid(2)
        evennia.SESSION_HANDLER.login(self.peer_session, self.account2, testmode=True)
        self.char2.locks.add(f"puppet:pid({self.account2.pk})")
        self.account2.puppet_object(self.peer_session, self.char2)
        self.place = create_place(self.char1, self.room1, "Corner Table")
        join_place(self.char1, self.room1, self.place.name)
        join_place(self.char2, self.room1, self.place.name)

    def tearDown(self):
        evennia.SESSION_HANDLER.pop(2, None)
        super().tearDown()

    def test_selected_partners_are_physically_absent_and_unregistered(self):
        for label in settings.PLACES_ABSENT_PARTNERS:
            with self.subTest(label=label):
                self.assertIsNone(find_spec(label), f"{label} is importable")
                self.assertFalse(apps.is_installed(label), f"{label} is registered")

    def test_table_talk_uses_seat_audience_and_fixed_murmur(self):
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "A quiet aside.", session=self.session)
        self.assertTrue(any("A quiet aside." in line for line in _messages_for(self.session)))
        self.assertTrue(any("A quiet aside." in line for line in _messages_for(self.peer_session)))

        from evennia_posing.places import leave_place

        leave_place(self.char2, self.room1)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "Still private.", session=self.session)
        self.assertEqual(_messages_for(self.peer_session), [])

        update_place(self.char1, self.room1, self.place.name, show_murmur=True)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "Another aside.", session=self.session)
        outside = " ".join(_messages_for(self.peer_session))
        self.assertIn("murmurs at the Corner Table", outside)
        self.assertNotIn("Another aside.", outside)

    def test_scene_capture_and_tracker_follow_the_accepted_scene(self):
        scene = None
        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(
                title="A quiet evening",
                room=self.room1,
                room_name=self.room1.key,
                creator=self.char1,
                creator_name=self.char1.key,
            )
            self.room1.active_scene_id = scene.pk
        evennia.SESSION_HANDLER.data_out.reset_mock()
        table_talk(self.char1, "The tea is ready.", session=self.session)
        if scene:
            entry = scene.log_entries.get(log_type="table_talk")
            self.assertEqual(entry.place_name, "Corner Table")
            self.assertIn("The tea is ready.", entry.content)
        if apps.is_installed("evennia_rptracker"):
            from evennia_rptracker import tracker

            self.assertEqual(tracker._active_sessions[self.char1.pk]["pose_count"], 1)

    def test_virtual_and_full_npc_commands_use_matching_session_receipt(self):
        if not apps.is_installed("evennia_npcs"):
            self.skipTest("NPCs physically absent")

        from evennia_npcs import services
        from evennia_npcs.commands import CmdNPCPlace, CmdNPCTableTalk
        from evennia_posing.models import PlaceSeat

        def run(command_type, caller, args, switches=()):
            command = command_type()
            command.caller = caller
            command.session = self.session
            command.account = self.session.get_account()
            command.args = args
            command.switches = list(switches)
            command.func()

        blueprint = services.create_blueprint(
            self.char1, "Table visitor", "template", stat_block={}
        )
        spawn = services.spawn(self.char1, blueprint)
        npc = spawn.spawned_object
        services.control(self.char1, spawn)
        run(CmdNPCPlace, self.char1, self.place.name, ("join",))
        self.assertEqual(PlaceSeat.objects.get(character=npc).virtual_controller_id, self.char1.pk)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        run(CmdNPCTableTalk, self.char1, "The virtual NPC speaks.")
        self.assertIn("The virtual NPC speaks.", " ".join(_messages_for(self.peer_session)))

        full_npc = services.full_puppet(self.char1, spawn, self.session)
        run(CmdNPCPlace, full_npc, self.place.name, ("join",))
        full_seat = PlaceSeat.objects.get(character=full_npc)
        self.assertIsNone(full_seat.virtual_controller_id)
        evennia.SESSION_HANDLER.data_out.reset_mock()
        run(CmdNPCTableTalk, full_npc, "The full NPC speaks.")
        self.assertIn("The full NPC speaks.", " ".join(_messages_for(self.peer_session)))
        with self.captureOnCommitCallbacks(execute=True):
            services.return_from_full(full_npc, self.session)
        self.assertIs(self.session.puppet, self.char1)


@skipUnless(connection.vendor == "postgresql", "PostgreSQL lock behavior only")
class PostgresRoomReservationSeams(EvenniaTestMixin, TransactionTestCase):
    """Real PostgreSQL lock-order probes for Building, NPCs, Scenes and Contest."""

    character_typeclass = PlacesCharacter
    room_typeclass = PlacesRoom

    def setUp(self):
        super().setUp()
        self.char1.permissions.add("Builder")
        self.place = create_place(self.char1, self.room1, "Locked Table")
        self.account.puppet_object(self.session, self.char1)
        second = ServerSession()
        second.init_session(
            "telnet", ("localhost", "places-postgres-peer"), evennia.SESSION_HANDLER
        )
        second.sessid = 2
        evennia.SESSION_HANDLER.portal_connect(second.get_sync_data())
        self.peer_session = evennia.SESSION_HANDLER.session_from_sessid(2)
        evennia.SESSION_HANDLER.login(self.peer_session, self.account2, testmode=True)
        self.char2.locks.add(f"puppet:pid({self.account2.pk})")
        self.account2.puppet_object(self.peer_session, self.char2)
        # Contest accepts a session only for one of its account's characters.
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)

    def tearDown(self):
        # Base teardown disconnects every session it still finds.
        evennia.SESSION_HANDLER.pop(2, None)
        super().tearDown()

    def _scene(self, title):
        from evennia_scenes.models import Scene

        scene = Scene.objects.create(
            title=title,
            room=self.room1,
            room_name=self.room1.key,
            creator=self.char1,
            creator_name=self.char1.key,
        )
        self.room1.active_scene_id = scene.pk
        return scene

    def _npc(self, name):
        from evennia_npcs import services

        blueprint = services.create_blueprint(
            self.char1, name, "template", stat_block=self._ratings()
        )
        spawn = services.spawn(self.char1, blueprint)
        services.control(self.char1, spawn)
        spawn.refresh_from_db()
        self.assertEqual(spawn.control_mode, "virtual")
        self.assertEqual(spawn.controller_id, self.char1.pk)
        self.assertGreater(spawn.control_epoch, 0)
        return spawn, spawn.spawned_object

    @staticmethod
    def _ratings():
        from evennia_rp_rules import get_ruleset

        return {key: stat.scale.rungs[0].label for key, stat in get_ruleset().stats.items()}

    def _set_stats(self):
        stats = self._ratings()
        for character in (self.char1, self.char2):
            character.attributes.add("rp_stat_block", stats, category="sandbox")

    def _issue(self, challenger=None, challenged=None, *, session=None):
        from evennia_rp_contest import opposed

        self._set_stats()
        return opposed.issue(
            challenger or self.char1,
            challenged or self.char2,
            "might",
            session=session or self.session,
        )

    @staticmethod
    def _wait(event, label):
        if not event.wait(10):
            raise AssertionError(f"Timed out waiting for {label}.")

    @staticmethod
    def _thread_call(function, *args, **kwargs):
        close_old_connections()
        try:
            return function(*args, **kwargs)
        finally:
            connections.close_all()

    def test_building_anchor_first_reservation_releases_property_on_place_busy(self):
        from evennia_building import attachments
        from evennia_building import services as building_services
        from evennia_building.models import (
            AttachmentConsent,
            BuildProject,
            BuildSubmission,
            Property,
            RoomOwnership,
        )
        from evennia_posing.places import PlaceError

        project = BuildProject.objects.create(
            owner=self.char1,
            owner_name=self.char1.key,
            name="Anchor reservation",
            anchor=self.room1,
        )
        submission = BuildSubmission.objects.create(
            project=project,
            revision=1,
            snapshot={},
            fingerprint="a" * 64,
        )
        property = Property.objects.create(
            owner=self.char1,
            owner_name=self.char1.key,
            name="Anchor property",
            promotion=submission,
            anchor=self.room1,
            entrance=self.room1,
            departure=self.room1,
            state="live",
        )
        RoomOwnership.objects.create(
            room=self.room1, object_id=self.room1.pk, property=property, owner=self.char1
        )
        candidate = {"test": "stable decline candidate"}
        consent = AttachmentConsent.objects.create(
            project=project,
            parent=property,
            owner=self.char1,
            owner_name=self.char1.key,
            owner_object_id=self.char1.pk,
            applicant_object_id=self.char2.pk,
            candidate=candidate,
            fingerprint=building_services.fingerprint(candidate),
            wording="I decline this exact attachment candidate.",
            wording_version="1",
            state="requested",
        )

        room_locked = Event()
        allow_property = Event()

        def building_anchor_first():
            close_old_connections()
            try:
                original_lock_rooms = attachments.lock_rooms

                def pause_after_anchor_lock(room_ids):
                    result = original_lock_rooms(room_ids)
                    room_locked.set()
                    self._wait(allow_property, "Places to release the Property")
                    return result

                with patch.object(attachments, "lock_rooms", pause_after_anchor_lock):
                    answered = attachments.answer_consent(self.char1, consent, action="decline")
                self.assertEqual(answered.state, "declined")
                return answered.state
            finally:
                connections.close_all()

        with (
            patch.object(building_services, "snapshot", return_value=candidate),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            future = pool.submit(building_anchor_first)
            place_future = None
            refused_without_wait = False
            try:
                self._wait(room_locked, "Building anchor reservation")
                place_future = pool.submit(
                    self._thread_call,
                    update_place,
                    self.char1,
                    self.room1,
                    self.place.name,
                    description="blocked write",
                )
                try:
                    place_future.result(timeout=5)
                except PlaceError as exc:
                    self.assertEqual(str(exc), "That room is busy. Please try again.")
                    refused_without_wait = True
                except FutureTimeoutError:
                    pass
            finally:
                allow_property.set()
            self.assertEqual(future.result(timeout=10), "declined")
            if not refused_without_wait:
                place_future.result(timeout=10)
                self.fail("Places waited for Building's anchor lock instead of refusing NOWAIT.")

        self.place.refresh_from_db()
        self.assertEqual(self.place.description, "")
        consent.refresh_from_db()
        self.assertEqual(consent.state, "declined")

    def test_real_npc_control_and_first_scene_appearance_allow_no_key_capture(self):
        from evennia_npcs.models import NPCSceneAppearance, NPCSpawnRecord
        from evennia_scenes.models import Scene

        spawn, npc = self._npc("First appearance table guest")
        scene = self._scene("First NPC table appearance")
        self.assertFalse(NPCSceneAppearance.objects.filter(spawn=spawn, scene_id=scene.pk).exists())

        spawn_locked = Event()
        release_spawn = Event()

        def hold_real_spawn_reservation():
            close_old_connections()
            try:
                with transaction.atomic():
                    list(
                        NPCSpawnRecord.objects.filter(pk=spawn.pk)
                        .select_for_update(no_key=True)
                        .values_list("pk", flat=True)
                    )
                    spawn_locked.set()
                    self._wait(release_spawn, "first appearance insertion")
                return "spawn reservation committed"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(hold_real_spawn_reservation)
            capture_future = None
            capture_completed_under_reservation = False
            try:
                self._wait(spawn_locked, "NPC binding NO KEY UPDATE")
                capture_future = pool.submit(
                    self._thread_call,
                    npc.record_table_talk,
                    "A first line at the table.",
                    place_name="Locked Table",
                    location=self.room1,
                    controller=self.char1,
                    scene_context=(scene.pk, scene.run_revision),
                    npc_context={"spawn_id": spawn.pk, "epoch": spawn.control_epoch},
                )
                try:
                    capture_future.result(timeout=5)
                    capture_completed_under_reservation = True
                except FutureTimeoutError:
                    pass
            finally:
                release_spawn.set()
            self.assertEqual(future.result(timeout=10), "spawn reservation committed")
            capture_future.result(timeout=10)
            self.assertTrue(
                capture_completed_under_reservation,
                "First appearance waited on a binding row reserved with NO KEY UPDATE.",
            )

        self.assertTrue(
            Scene.objects.filter(pk=scene.pk, log_entries__log_type="table_talk").exists()
        )
        self.assertTrue(NPCSceneAppearance.objects.filter(spawn=spawn, scene_id=scene.pk).exists())

    def test_opposed_identity_reservation_allows_pc_table_capture(self):
        from evennia_rp_contest import opposed
        from evennia_rp_contest.models import CheckRecord
        from evennia_scenes.capture import capture_table_talk
        from evennia_scenes.models import Scene

        scene = self._scene("PC opposed capture")
        invitation = self._issue()
        self.assertEqual(invitation.scene_id, scene.pk)

        answer_at_scene = Event()
        release_answer = Event()
        original_lock_scenes = opposed._lock_scene_rows

        def pause_before_scene_lock(scene_ids):
            answer_at_scene.set()
            self._wait(release_answer, "PC table capture")
            return original_lock_scenes(scene_ids)

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(opposed, "_lock_scene_rows", pause_before_scene_lock),
        ):
            answer_future = pool.submit(
                self._thread_call,
                opposed.answer,
                self.char2,
                invitation.pk,
                "might",
                session=self.peer_session,
            )
            capture_future = None
            capture_completed_while_contest_reserved_identities = False
            try:
                self._wait(answer_at_scene, "opposed identity reservation")
                capture_future = pool.submit(
                    self._thread_call,
                    capture_table_talk,
                    self.char2,
                    self.room1,
                    "An accepted PC aside.",
                    place_name="Locked Table",
                    scene_context=(scene.pk, scene.run_revision),
                )
                try:
                    entry = capture_future.result(timeout=5)
                    capture_completed_while_contest_reserved_identities = entry is not None
                except FutureTimeoutError:
                    pass
            finally:
                release_answer.set()
            self.assertIsNotNone(capture_future)
            entry = capture_future.result(timeout=10)
            self.assertTrue(
                capture_completed_while_contest_reserved_identities,
                "PC table capture waited on opposed identity reservations.",
            )
            record = answer_future.result(timeout=10)

        self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)
        current_scene = Scene.objects.get(pk=scene.pk)
        entry = current_scene.log_entries.get(
            log_type="table_talk", content__contains="accepted PC aside"
        )
        system = current_scene.log_entries.get(log_type="system")
        self.assertGreater(system.order, entry.order)
        self.assertIsNotNone(record.pk)

    def test_opposed_npc_identity_reservation_allows_first_appearance_capture(self):
        from evennia_npcs.models import NPCSceneAppearance
        from evennia_rp_contest import opposed
        from evennia_rp_contest.models import CheckRecord
        from evennia_scenes.models import Scene

        spawn, npc = self._npc("Opposed NPC table guest")
        scene = self._scene("NPC opposed capture")
        invitation = self._issue(self.char2, npc, session=self.peer_session)
        self.assertEqual(invitation.scene_id, scene.pk)
        self.assertFalse(NPCSceneAppearance.objects.filter(spawn=spawn, scene_id=scene.pk).exists())

        answer_at_scene = Event()
        release_answer = Event()
        original_lock_scenes = opposed._lock_scene_rows

        def pause_before_scene_lock(scene_ids):
            answer_at_scene.set()
            self._wait(release_answer, "NPC table capture")
            return original_lock_scenes(scene_ids)

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(opposed, "_lock_scene_rows", pause_before_scene_lock),
        ):
            answer_future = pool.submit(
                self._thread_call,
                opposed.answer,
                self.char1,
                invitation.pk,
                "might",
                session=self.session,
            )
            capture_future = None
            capture_completed_while_contest_reserved_identities = False
            try:
                self._wait(answer_at_scene, "opposed NPC identity reservation")
                capture_future = pool.submit(
                    self._thread_call,
                    npc.record_table_talk,
                    "The NPC's first contested aside.",
                    place_name="Locked Table",
                    location=self.room1,
                    controller=self.char1,
                    scene_context=(scene.pk, scene.run_revision),
                    npc_context={"spawn_id": spawn.pk, "epoch": spawn.control_epoch},
                )
                try:
                    capture_future.result(timeout=5)
                    capture_completed_while_contest_reserved_identities = True
                except FutureTimeoutError:
                    pass
            finally:
                release_answer.set()
            self.assertIsNotNone(capture_future)
            capture_future.result(timeout=10)
            self.assertTrue(
                capture_completed_while_contest_reserved_identities,
                "NPC first appearance waited on opposed identity reservations.",
            )
            record = answer_future.result(timeout=10)

        self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)
        current_scene = Scene.objects.get(pk=scene.pk)
        self.assertTrue(NPCSceneAppearance.objects.filter(spawn=spawn, scene_id=scene.pk).exists())
        self.assertEqual(
            current_scene.log_entries.filter(
                log_type="table_talk", content__contains="first contested aside"
            ).count(),
            1,
        )
        self.assertEqual(current_scene.log_entries.filter(log_type="system").count(), 1)
        self.assertIsNotNone(record.pk)

    def test_persisted_scene_close_expires_opposed_answer_at_scene_lock(self):
        from evennia_rp_contest import opposed
        from evennia_rp_contest.models import CheckRecord, OpposedInvitation
        from evennia_rp_contest.parsing import ContestError
        from evennia_scenes.models import Scene

        scene = self._scene("Close versus consent")
        invitation = self._issue()
        close_locked = Event()
        allow_close = Event()
        answer_at_scene = Event()
        original_lock_scenes = opposed._lock_scene_rows

        def close_scene():
            close_old_connections()
            try:
                with transaction.atomic():
                    locked = Scene.objects.select_for_update().get(pk=scene.pk)
                    close_locked.set()
                    self._wait(allow_close, "opposed answer to queue on the Scene")
                    locked.close(self.char1)
                return "scene closed"
            finally:
                connections.close_all()

        def pause_before_scene_lock(scene_ids):
            answer_at_scene.set()
            return original_lock_scenes(scene_ids)

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(opposed, "_lock_scene_rows", pause_before_scene_lock),
        ):
            close_future = pool.submit(close_scene)
            answer_future = None
            try:
                self._wait(close_locked, "persisted Scene close lock")
                answer_future = pool.submit(
                    self._thread_call,
                    opposed.answer,
                    self.char2,
                    invitation.pk,
                    "might",
                    session=self.peer_session,
                )
                self._wait(answer_at_scene, "opposed Scene lock attempt")
            finally:
                allow_close.set()
            self.assertEqual(close_future.result(timeout=10), "scene closed")
            self.assertIsNotNone(answer_future)
            with self.assertRaisesRegex(ContestError, "expired"):
                answer_future.result(timeout=10)

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.EXPIRED)
        self.assertFalse(CheckRecord.objects.filter(opposed_invitation=invitation).exists())
        self.assertEqual(Scene.objects.get(pk=scene.pk).status, Scene.Status.CLOSED)
