# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Identity, authorization, durable configuration and lifecycle contracts."""

from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

import evennia
from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from evennia.utils.test_resources import BaseEvenniaCommandTest, EvenniaTest

from evennia_links import room_lines, runtime
from evennia_rp_rules.ruleset import get_ruleset

from . import services as svc
from .commands import CmdNPC, CmdNPCEmit, CmdNPCPose, CmdNPCSay, CmdNPCSemipose
from .models import (
    NPCBlueprint,
    NPCCombatProfile,
    NPCPermission,
    NPCPermissionRequest,
    NPCSpawnRecord,
)


@override_settings(
    NPCS_REVEALED=True,
    NPCS_FROZEN=False,
    NPCS_TYPECLASS="evennia_npcs.typeclasses.NPCCharacter",
    DEFAULT_HOME="#1",
)
class NPCTests(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.char1.permissions.clear()
        self.char2.permissions.clear()
        self.account.permissions.clear()
        self.account2.permissions.clear()
        self.account.db._quell = True
        self.account2.db._quell = True
        self.blueprint = svc.create_blueprint(self.char1, "Porter", "unique")

    def spawned(self, *, template=False):
        blueprint = (
            svc.create_blueprint(self.char1, "Extra", "template") if template else self.blueprint
        )
        return svc.spawn(self.char1, blueprint)

    def test_unique_permission_and_template_open_access(self):
        with self.assertRaisesMessage(svc.NPCError, "permission"):
            svc.spawn(self.char2, self.blueprint)
        template = svc.create_blueprint(self.char1, "Guard", "template")
        a, b = svc.spawn(self.char1, template), svc.spawn(self.char2, template)
        self.assertNotEqual(a.spawned_object_id, b.spawned_object_id)
        with self.assertRaises(svc.NPCError):
            svc.edit_blueprint(self.char2, template, description="Mine")

    def test_unique_spawn_database_constraint(self):
        first = self.spawned()
        with self.assertRaisesMessage(svc.NPCError, "already spawned"):
            svc.spawn(self.char1, self.blueprint)
        with self.assertRaises(IntegrityError), transaction.atomic():
            NPCSpawnRecord.objects.create(
                blueprint=self.blueprint,
                unique_blueprint=self.blueprint,
                last_active_at=timezone.now(),
            )
        self.assertEqual(self.blueprint.spawns.count(), 1)
        svc.despawn(self.char1, first)
        self.assertIsNotNone(svc.spawn(self.char1, self.blueprint).spawned_object_id)

    def test_case_insensitive_identity_and_database_constraint(self):
        with self.assertRaises(svc.NPCError):
            svc.create_blueprint(self.char2, "pOrTeR", "template")
        with self.assertRaises(IntegrityError), transaction.atomic():
            NPCBlueprint.objects.create(name="PORTER", kind="unique", creator_name="Someone")

    def test_object_or_npc_cannot_receive_player_permissions(self):
        record = self.spawned()
        for obj in (self.obj1, record.spawned_object):
            with self.subTest(obj=obj), self.assertRaises(svc.NPCError):
                svc.permit(self.char1, self.blueprint, obj)

    def test_stats_validated_against_host_ruleset(self):
        stat = next(iter(get_ruleset().stats.values()))
        rating = stat.scale.rungs[0].key
        svc.edit_blueprint(self.char1, self.blueprint, stat_block={stat.key: rating})
        npc = self.spawned().spawned_object
        self.assertEqual(npc.get_rating(stat.key).rung.key, rating)
        with self.assertRaises(svc.NPCError):
            svc.edit_blueprint(self.char1, self.blueprint, stat_block={"missing_stat": rating})
        with self.assertRaises(svc.NPCError):
            svc.edit_blueprint(self.char1, self.blueprint, stat_block={stat.key: "invalid grade"})

    def test_blueprint_changes_are_live_without_stale_stat_copies(self):
        npc = self.spawned().spawned_object
        stat = next(iter(get_ruleset().stats.values()))
        svc.edit_blueprint(
            self.char1,
            self.blueprint,
            description="New description",
            stat_block={stat.key: stat.scale.rungs[-1].key},
        )
        self.assertEqual(npc.db.desc, "New description")
        self.assertEqual(npc.get_rating(stat.key).rung.key, stat.scale.rungs[-1].key)

    def test_markup_and_control_characters_refused(self):
        for name in ("|rPorter", "<send>Porter", "Porter\nStaff", "Porter\x1b[31m"):
            with self.subTest(name=name), self.assertRaises(svc.NPCError):
                svc.create_blueprint(self.char1, name)

    def test_permission_request_owner_resolution(self):
        request = svc.request_permission(self.char2, self.blueprint, "A cameo")
        with self.assertRaises(svc.NPCError):
            svc.request_permission(self.char2, self.blueprint)
        with self.assertRaises(svc.NPCError):
            svc.resolve_request(self.char2, request.pk, approved=True)
        svc.resolve_request(self.char1, request.pk, approved=True)
        self.assertTrue(svc.can_play(self.char2, self.blueprint))
        with self.assertRaises(svc.NPCError):
            svc.resolve_request(self.char1, request.pk, approved=False)

    def test_denial_is_retained_and_can_be_requested_again(self):
        request = svc.request_permission(self.char2, self.blueprint)
        svc.resolve_request(self.char1, request.pk, approved=False)
        request.refresh_from_db()
        self.assertEqual(request.status, "denied")
        self.assertIsNotNone(request.resolved_at)
        self.assertEqual(svc.request_permission(self.char2, self.blueprint).status, "pending")

    def test_idle_owner_auto_approval_preserves_ownership(self):
        NPCPermission.objects.filter(blueprint=self.blueprint).update(
            granted_at=timezone.now() - timedelta(days=61)
        )
        request = svc.request_permission(self.char2, self.blueprint)
        self.assertEqual(request.status, "auto_approved")
        self.assertTrue(svc.can_play(self.char2, self.blueprint))
        self.assertFalse(svc.can_manage(self.char2, self.blueprint))

    @override_settings(NPCS_IDLE_OWNER_DAYS=None)
    def test_idle_approval_can_be_disabled(self):
        NPCPermission.objects.filter(blueprint=self.blueprint).update(
            granted_at=timezone.now() - timedelta(days=100)
        )
        self.assertEqual(svc.request_permission(self.char2, self.blueprint).status, "pending")

    def test_recent_owner_play_restarts_idle_window(self):
        NPCPermission.objects.filter(blueprint=self.blueprint).update(
            granted_at=timezone.now() - timedelta(days=100)
        )
        self.spawned()
        self.assertEqual(svc.request_permission(self.char2, self.blueprint).status, "pending")

    def test_deleted_owner_does_not_make_unique_open(self):
        self.char1.delete()
        self.assertFalse(svc.can_play(self.char2, self.blueprint))
        self.assertEqual(svc.request_permission(self.char2, self.blueprint).status, "pending")

    def test_transfer_changes_edit_rights_but_preserves_old_player(self):
        svc.transfer(self.char1, self.blueprint, self.char2)
        self.assertTrue(svc.can_manage(self.char2, self.blueprint))
        self.assertFalse(svc.can_manage(self.char1, self.blueprint))
        self.assertTrue(svc.can_play(self.char1, self.blueprint))

    def test_controller_exclusive_and_revoke_releases(self):
        record = self.spawned()
        svc.permit(self.char1, self.blueprint, self.char2)
        svc.control(self.char2, record)
        with self.assertRaises(svc.NPCError):
            svc.control(self.char1, record)
        svc.permit(self.char1, self.blueprint, self.char2, revoke=True)
        self.assertEqual(svc.controlled(self.char2), (None, self.char2))
        svc.control(self.char1, record)

    def test_one_virtual_npc_per_player(self):
        first, second = self.spawned(), self.spawned(template=True)
        svc.control(self.char1, first)
        svc.control(self.char1, second)
        first.refresh_from_db()
        self.assertIsNone(first.controller_id)
        self.assertEqual(svc.controlled(self.char1)[0], second.spawned_object)

    def test_movement_clears_portrayal_and_does_not_fallback_to_pc_pose(self):
        record = self.spawned()
        svc.control(self.char1, record)
        self.char1.location = self.room2
        with self.assertRaisesMessage(svc.NPCError, "location or permission changed"):
            svc.portray(self.char1, "waves")
        record.refresh_from_db()
        self.assertIsNone(record.controller_id)

    def test_remote_control_refused_even_with_play_permission(self):
        record = self.spawned()
        self.char1.location = self.room2
        with self.assertRaises(svc.NPCError):
            svc.control(self.char1, record)

    def test_portrayal_attributes_actor_and_skips_pc_pose_hook(self):
        record = self.spawned()
        svc.control(self.char1, record)
        with patch.object(self.char1, "record_pose", create=True) as record_pc:
            for kind in ("pose", "say", "emit", "semipose"):
                result = svc.portray(self.char1, "waves", pose_type=kind)
                self.assertIn(f"Porter (NPC, played by {self.char1.key})", result)
            record_pc.assert_not_called()

    def test_portrayal_concerns_the_player_portraying(self):
        svc.control(self.char1, self.spawned())
        marks = []
        with patch.object(
            self.char2, "msg", side_effect=lambda **kwargs: marks.append(room_lines.current())
        ):
            svc.portray(self.char1, "waves")
        self.assertEqual([(mark.by, mark.about) for mark in marks], [(set(), {self.char1.pk})])

    def test_npc_marker_and_direct_puppeting_denied(self):
        npc = self.spawned().spawned_object
        self.assertTrue(npc.tags.has("npc", category="npc_system"))
        self.assertFalse(npc.access(self.account, "puppet"))
        with self.assertRaises(svc.NPCError):
            npc.at_pre_puppet(self.account, session=self.session)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=False)
    def test_full_puppet_disabled_by_default(self):
        with self.assertRaisesMessage(svc.NPCError, "disabled"):
            svc.full_puppet(self.char1, self.spawned(), self.session)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_rejects_foreign_session(self):
        with (
            patch.object(self.session, "get_account", return_value=self.account2),
            self.assertRaises(svc.NPCError),
        ):
            svc.full_puppet(self.char1, self.spawned(), self.session)

    def test_single_use_token_checks_session_and_actor(self):
        record = self.spawned()
        npc = svc.control(self.char1, record)
        _, ticket = svc._begin_full_handoff(self.char1, npc, self.account, self.session)
        self.addCleanup(svc._FULL_TICKETS.pop, ticket["ticket_id"], None)
        npc.ndb.npc_puppet_token = {**ticket, "sessid": self.session.sessid + 1}
        self.assertFalse(svc.consume_full_puppet_token(npc, self.account, self.session))
        npc.ndb.npc_puppet_token = dict(ticket)
        self.assertFalse(svc.consume_full_puppet_token(npc, self.account2, self.session))
        self.assertTrue(svc.consume_full_puppet_token(npc, self.account, self.session))
        npc.ndb.npc_puppet_token = dict(ticket)
        self.assertFalse(svc.consume_full_puppet_token(npc, self.account, self.session))

    def full(self):
        """Hand this test's session to a freshly spawned NPC."""
        self.char1.locks.add(f"puppet:pid({self.account.pk})")
        self.account.puppet_object(self.session, self.char1)
        record = self.spawned()
        npc = svc.full_puppet(self.char1, record, self.session)
        record.refresh_from_db()
        self.assertIs(self.session.puppet, npc)
        self.assertEqual(record.control_mode, "full")
        return record, npc

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_is_controlled_with_or_without_a_named_session(self):
        """Combat resolves its subject from the character alone."""
        _, npc = self.full()
        self.assertEqual(svc.controlled(npc, self.session), (npc, self.char1))
        self.assertEqual(svc.controlled(npc), (npc, self.char1))
        receipt = svc._receipt(self.session)
        svc._clear_receipt(self.session, receipt["ticket_id"])
        for session in (self.session, None):
            with self.assertRaisesMessage(svc.NPCError, "no matching session receipt"):
                svc.controlled(npc, session)

    def portal_sync(self, **data):
        """Deliver what the Portal sends when a client resizes its window."""
        data = {"server_data": {}, "conn_time": 1.0, "protocol_flags": {}, **data}
        evennia.SESSION_HANDLER.portal_session_sync({"sessid": self.session.sessid, **data})

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_survives_a_window_resize(self):
        _, npc = self.full()
        self.portal_sync()
        self.assertEqual(svc.controlled(npc, self.session), (npc, self.char1))
        with self.captureOnCommitCallbacks(execute=True):
            svc.return_from_full(npc, self.session)
        self.assertIs(self.session.puppet, self.char1)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_full_puppet_receipt_is_carried_across_a_restart(self):
        record, npc = self.full()
        for hook in ("at_server_reload", "at_server_shutdown"):
            with self.subTest(hook=hook):
                if self.session.puppet != npc:
                    svc.full_puppet(self.char1, record, self.session)
                self.portal_sync()
                getattr(npc, hook)()
                carried = self.session.get_sync_data()["server_data"]
                # The restarted Server builds its sessions from this data alone.
                self.session.nattributes.clear()
                self.portal_sync(server_data=carried)
                self.assertEqual(svc.reconcile_full_bindings(), 0)
                self.assertEqual(svc.controlled(npc, self.session), (npc, self.char1))
                with self.captureOnCommitCallbacks(execute=True):
                    svc.return_from_full(npc, self.session)
                self.portal_sync(server_data=carried)
                self.assertIsNone(svc._receipt(self.session))

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_a_freeze_refuses_a_full_puppet_without_removing_it(self):
        record, npc = self.full()
        with override_settings(NPCS_FROZEN=True), self.assertRaises(svc.NPCError):
            svc.controlled(npc, self.session)
        self.assertIs(self.session.puppet, npc)
        record.refresh_from_db()
        self.assertEqual((record.control_mode, record.controller_id), ("full", self.char1.pk))
        self.assertEqual(svc.controlled(npc, self.session), (npc, self.char1))

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_return_from_full_restores_the_character_once(self):
        record, npc = self.full()
        with self.captureOnCommitCallbacks(execute=True):
            svc.return_from_full(npc, self.session)
        self.assertIs(self.session.puppet, self.char1)
        self.assertIsNone(svc._receipt(self.session))
        record.refresh_from_db()
        self.assertEqual((record.controller_id, record.control_mode), (None, ""))
        with self.assertRaises(svc.NPCError):
            svc.return_from_full(npc, self.session)
        self.assertIs(self.session.puppet, self.char1)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_despawning_a_full_puppet_returns_its_player(self):
        record, _ = self.full()
        with self.captureOnCommitCallbacks(execute=True):
            svc.despawn(self.char1, record)
        self.assertIs(self.session.puppet, self.char1)
        record.refresh_from_db()
        self.assertIsNotNone(record.despawned_at)
        self.assertIsNone(record.controller_id)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_failed_handoff_returns_the_player_and_retires_the_binding(self):
        self.char1.locks.add(f"puppet:pid({self.account.pk})")
        self.account.puppet_object(self.session, self.char1)
        record = self.spawned()
        with (
            patch.object(svc, "_finalize_full_handoff", side_effect=svc.NPCError("lost")),
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaisesMessage(svc.NPCError, "lost"),
        ):
            svc.full_puppet(self.char1, record, self.session)
        self.assertIs(self.session.puppet, self.char1)
        self.assertIsNone(svc._receipt(self.session))
        record.refresh_from_db()
        self.assertEqual((record.controller_id, record.control_mode), (None, ""))
        self.assertNotIn(record.pk, svc._FULL_IN_FLIGHT)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_player_can_leave_after_their_own_character_is_deleted(self):
        record, npc = self.full()
        self.char1.delete()
        with self.assertRaises(svc.NPCError):
            svc.controlled(npc, self.session)
        with self.captureOnCommitCallbacks(execute=True):
            svc.return_from_full(npc, self.session)
        self.assertIsNone(self.session.puppet)
        self.assertIsNone(svc._receipt(self.session))
        record.refresh_from_db()
        self.assertEqual(record.control_mode, "")

    @skipUnless(connection.vendor == "sqlite", "SQLite's single writer only")
    def test_resolving_a_request_writes_before_it_reads(self):
        """A transaction that reads first fails with "database is locked"."""
        request = svc.request_permission(self.char2, self.blueprint)
        with CaptureQueriesContext(connection) as queries:
            svc.resolve_request(self.char1, request.pk, approved=True)
        statements = [query["sql"] for query in queries]
        begin = next(i for i, sql in enumerate(statements) if sql.startswith("SAVEPOINT"))
        self.assertTrue(statements[begin + 1].startswith("UPDATE"), statements[begin + 1])

    def test_a_stale_binding_cannot_retire_its_successor(self):
        record = self.spawned()
        svc.control(self.char1, record)
        record.refresh_from_db()
        stale = svc._snapshot(record)
        svc.release(self.char1)
        svc.control(self.char1, record)
        record.refresh_from_db()
        self.assertGreater(record.control_epoch, stale[3])
        self.assertFalse(svc._retire_snapshot(stale))
        record.refresh_from_db()
        self.assertEqual(record.controller_id, self.char1.pk)
        self.assertEqual(record.control_mode, "virtual")

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_startup_keeps_matching_receipts_and_finishes_pending_ones(self):
        record, npc = self.full()
        self.assertEqual(svc.reconcile_full_bindings(), 0)
        NPCSpawnRecord.objects.filter(pk=record.pk).update(control_mode="entering_full")
        self.assertEqual(svc.reconcile_full_bindings(), 0)
        record.refresh_from_db()
        self.assertEqual((record.control_mode, record.controller_id), ("full", self.char1.pk))
        self.assertIs(self.session.puppet, npc)

    @override_settings(NPCS_ALLOW_FULL_PUPPET=True)
    def test_startup_retires_full_bindings_without_a_session(self):
        for mode in ("full", "entering_full"):
            with self.subTest(mode=mode):
                self.account.puppet_object(self.session, self.char1)
                template = svc.create_blueprint(self.char1, f"Stranded {mode}", "template")
                record = svc.spawn(self.char1, template)
                svc.control(self.char1, record)
                # The restored session still plays the character: the server
                # stopped before Evennia synchronized the handoff.
                NPCSpawnRecord.objects.filter(pk=record.pk).update(control_mode=mode)
                self.assertEqual(svc.reconcile_full_bindings(), 1)
                record.refresh_from_db()
                self.assertEqual((record.controller_id, record.control_mode), (None, ""))
                self.assertIs(self.session.puppet, self.char1)

    def test_freeze_and_hide_allow_release_and_despawn_only(self):
        record = self.spawned()
        svc.control(self.char1, record)
        runtime.set("NPCS_FROZEN", True)
        with self.assertRaises(svc.NPCError):
            svc.portray(self.char1, "waves")
        runtime.set("NPCS_REVEALED", False)
        svc.release(self.char1)
        self.assertEqual(
            svc.find_spawn(self.char1, f"#{record.spawned_object_id}", cleanup=True), record
        )
        svc.despawn(self.char1, record)
        with self.assertRaises(svc.NPCError):
            svc.create_blueprint(self.char1, "Hidden")

    def test_archive_despawns_but_preserves_records(self):
        record = self.spawned()
        svc.archive(self.char1, self.blueprint)
        record.refresh_from_db()
        self.assertIsNotNone(record.despawned_at)
        self.assertIsNone(record.spawned_object_id)
        self.assertFalse(svc.can_play(self.char1, svc.find_blueprint("Porter")))
        svc.archive(self.char1, self.blueprint, archived=False)
        svc.spawn(self.char1, self.blueprint)

    def test_direct_object_deletion_releases_unique_reservation(self):
        record = self.spawned()
        record.spawned_object.delete()
        record.refresh_from_db()
        self.assertIsNotNone(record.despawned_at)
        self.assertIsNone(record.unique_blueprint_id)
        svc.spawn(self.char1, self.blueprint)

    def test_failed_spawn_is_atomic(self):
        with (
            patch.object(
                NPCSpawnRecord.objects, "create", side_effect=RuntimeError("storage failed")
            ),
            self.assertRaises(RuntimeError),
        ):
            self.spawned()
        from evennia.objects.models import ObjectDB

        self.assertFalse(ObjectDB.objects.filter(db_key="Porter").exists())

    def test_despawn_by_unrelated_player_refused(self):
        with self.assertRaises(svc.NPCError):
            svc.despawn(self.char2, self.spawned())

    def test_expiry_preserves_history_and_allows_respawn(self):
        record = self.spawned()
        NPCSpawnRecord.objects.filter(pk=record.pk).update(
            last_active_at=timezone.now() - timedelta(days=2)
        )
        with patch.object(self.char1.sessions, "all", return_value=[]):
            self.assertEqual(svc.maintain(), 1)
        record.refresh_from_db()
        self.assertIsNotNone(record.despawned_at)
        self.assertIn("despawned", "\n".join(svc.history(self.char1, self.blueprint)))

    @override_settings(NPCS_SPAWN_IDLE_SECONDS=None)
    def test_expiry_can_be_disabled(self):
        record = self.spawned()
        NPCSpawnRecord.objects.filter(pk=record.pk).update(
            last_active_at=timezone.now() - timedelta(days=2)
        )
        self.assertEqual(svc.maintain(), 0)

    def test_profile_ships_dark_and_enforces_permission_and_types(self):
        self.assertTrue(NPCCombatProfile.objects.filter(blueprint=self.blueprint).exists())
        with self.assertRaises(svc.NPCError):
            svc.edit_profile(self.char1, self.blueprint, {"target_policy": "random"})
        runtime.set("NPCS_COMBAT_PROFILES_REVEALED", True)
        with self.assertRaises(svc.NPCError):
            svc.edit_profile(self.char2, self.blueprint, {"target_policy": "random"})
        for data in (
            {"action_weights": {"standard": True}},
            {"action_weights": {"standard": 0}},
            {"boss_check_schedule": [0]},
            {"reaction_policy": []},
            {"unknown": 1},
        ):
            with self.subTest(data=data), self.assertRaises(svc.NPCError):
                svc.edit_profile(self.char1, self.blueprint, data)
        profile = svc.edit_profile(
            self.char1,
            self.blueprint,
            {
                "target_policy": "lowest",
                "action_weights": {"standard": 2},
                "boss_check_schedule": [4, 2, 2],
            },
        )
        self.assertEqual(profile.boss_check_schedule, [2, 4])

    def test_capture_pose_tells_scenes_the_pose_is_seated(self):
        # Stubbed partner, so this holds with Scenes absent as well.
        from types import SimpleNamespace
        from unittest.mock import Mock

        from . import integrations

        capture = Mock()
        model = SimpleNamespace(
            _meta=SimpleNamespace(app_config=SimpleNamespace(name="evennia_scenes"))
        )
        with (
            patch.object(integrations.services, "partner_model", return_value=model),
            patch.object(
                integrations,
                "import_module",
                return_value=SimpleNamespace(capture_to_scene=capture),
            ) as importer,
        ):
            integrations.capture_pose(sender=None, npc=self.char2, text="bows", pose_type="pose")
        importer.assert_called_once_with("evennia_scenes.capture")
        capture.assert_called_once_with(self.char2, "bows", log_type="pose", seated=True)


@override_settings(
    NPCS_REVEALED=True,
    NPCS_FROZEN=False,
    NPCS_TYPECLASS="evennia_npcs.typeclasses.NPCCharacter",
    DEFAULT_HOME="#1",
)
class NPCCommandTests(BaseEvenniaCommandTest):
    def expect(self, command, args, text=None, **kwargs):
        output = self.call(command, args, **kwargs)
        if text is not None:
            self.assertIn(text, output)
        return output

    def test_requests_lists_only_undecided_requests(self):
        blueprint = svc.create_blueprint(self.char1, "Field Guard")
        request = svc.request_permission(self.char2, blueprint, "A cameo")
        self.assertEqual(svc.pending_request_count(), 1)
        self.assertNotIn("Showing", self.expect(CmdNPC(), "/requests", "A cameo"))
        svc.resolve_request(self.char1, request.pk, approved=False)
        self.assertEqual(svc.pending_request_count(), 0)
        self.expect(CmdNPC(), "/requests", "No pending NPC requests.")

    def test_requests_says_when_rows_are_cut_off(self):
        def fill(owner, name, count):
            blueprint = svc.create_blueprint(owner, name)
            NPCPermissionRequest.objects.bulk_create(
                NPCPermissionRequest(blueprint=blueprint, requester_name=f"Player {number}")
                for number in range(count)
            )

        fill(self.char2, "Owned", 50)
        owned = self.expect(CmdNPC(), "/requests", "Player 49", caller=self.char2)
        self.assertNotIn("Showing", owned)
        fill(self.char2, "Also owned", 2)
        fill(self.char1, "Not theirs", 3)
        self.assertEqual(svc.pending_request_count(), 55)
        self.expect(CmdNPC(), "/requests", "Showing 50 of 55.")
        self.expect(CmdNPC(), "/requests", "Showing 50 of 52.", caller=self.char2)

    def test_single_stat_updates_preserve_other_stats_and_require_management(self):
        blueprint = svc.create_blueprint(self.char1, "Field Guard")
        first, second = list(get_ruleset().stats.values())[:2]
        rating = first.scale.rungs[-1].key
        other = second.scale.rungs[0].key
        self.expect(CmdNPC(), f"/StA Field Guard/{first.key}={rating}", "updated")
        self.expect(CmdNPC(), f"/stat #{blueprint.pk}/{second.key}={other}", "updated")
        blueprint.refresh_from_db()
        expected = {first.key: rating, second.key: other}
        self.assertEqual(blueprint.stat_block, expected)
        self.expect(CmdNPC(), f"/stat Field Guard/{first.key}={other}", caller=self.char2)
        blueprint.refresh_from_db()
        self.assertEqual(blueprint.stat_block, expected)

    def test_old_bulk_stats_and_raw_switch_stacks_are_refused(self):
        blueprint = svc.create_blueprint(self.char1, "Field Guard")
        stat = next(iter(get_ruleset().stats.values()))
        rating = stat.scale.rungs[0].key
        for args in (
            f"/stats Field Guard={stat.key}:{rating}",
            f"/stat/unknown Field Guard/{stat.key}={rating}",
            f"/unknown/stat Field Guard/{stat.key}={rating}",
            "/de Field Guard=Replaced",
        ):
            with self.subTest(args=args):
                self.expect(CmdNPC(), args)
                blueprint.refresh_from_db()
                self.assertEqual((blueprint.stat_block, blueprint.description), ({}, ""))

    @override_settings(NPCS_COMBAT_PROFILES_REVEALED=True)
    def test_profile_fields_mapping_entries_and_lists_without_json(self):
        blueprint = svc.create_blueprint(self.char1, "Field Guard")
        for field, value in (
            ("target_policy", "lowest_vitality"),
            ("action_weights.standard", "3"),
            ("action_weights.special", "1"),
            ("reaction_policy.appetite", "cautious"),
            ("reaction_policy.preferred_reaction", "evade"),
            ("special_moves", "shield,shout"),
            ("boss_check_schedule", "4,2,2"),
        ):
            self.expect(CmdNPC(), f"/ProF #{blueprint.pk}/{field}={value}", "saved")
        profile = NPCCombatProfile.objects.get(blueprint=blueprint)
        self.assertEqual(profile.target_policy, "lowest_vitality")
        self.assertEqual(profile.action_weights, {"standard": 3, "special": 1})
        self.assertEqual(
            profile.reaction_policy, {"appetite": "cautious", "preferred_reaction": "evade"}
        )
        self.assertEqual(profile.special_moves, ["shield", "shout"])
        self.assertEqual(profile.boss_check_schedule, [2, 4])
        for args in (
            '/profile Field Guard={"target_policy":"random"}',
            '/profile Field Guard/target_policy={"x":1}',
            "/profile Field Guard/action_weights.standard=-1",
            "/profile Field Guard/boss_check_schedule=0,2",
            "/profile Field Guard/reaction_policy.appetite=reckless",
            "/profile/unknown Field Guard/target_policy=random",
        ):
            with self.subTest(args=args):
                self.expect(CmdNPC(), args)
                profile.refresh_from_db()
                self.assertEqual(profile.target_policy, "lowest_vitality")
                self.assertEqual(profile.action_weights, {"standard": 3, "special": 1})
                self.assertEqual(profile.boss_check_schedule, [2, 4])
                self.assertEqual(profile.reaction_policy["appetite"], "cautious")
        self.expect(CmdNPC(), "/profile Field Guard/target_policy=random", caller=self.char2)
        profile.refresh_from_db()
        self.assertEqual(profile.target_policy, "lowest_vitality")
        self.expect(CmdNPC(), "/profile Field Guard/special_moves=", "saved")
        profile.refresh_from_db()
        self.assertEqual(profile.special_moves, [])

    def test_profile_fields_still_require_reveal(self):
        blueprint = svc.create_blueprint(self.char1, "Field Guard")
        self.expect(CmdNPC(), "/profile Field Guard/target_policy=lowest_vitality", "not available")
        self.assertEqual(NPCCombatProfile.objects.get(blueprint=blueprint).target_policy, "random")

    def test_create_spawn_control_and_release(self):
        self.call(CmdNPC(), "/create Cameo=template", "Created NPC blueprint")
        blueprint = svc.find_blueprint("Cameo")
        self.call(CmdNPC(), "/spawn Cameo", "Spawned Cameo")
        record = blueprint.spawns.get()
        self.call(CmdNPC(), f"/puppet #{record.spawned_object_id}", "Now portraying Cameo")
        self.call(CmdNPCPose(), "waves.", f"Cameo (NPC, played by {self.char1.key}) waves.")
        self.call(CmdNPCSay(), "Hello", f'Cameo (NPC, played by {self.char1.key}) says, "Hello"')
        self.call(
            CmdNPCEmit(), "A bell rings.", f"Cameo (NPC, played by {self.char1.key}): A bell rings."
        )
        self.call(
            CmdNPCSemipose(),
            "'s eyes narrow.",
            f"Cameo (NPC, played by {self.char1.key})'s eyes narrow.",
        )
        self.call(CmdNPC(), "/unpuppet", "NPC portrayal released.")

    def test_poses_without_a_pose_recorder_are_typed(self):
        """Ignores and read mode decide on the type, so every fallback needs one."""
        for command, args, line in (
            (CmdNPCPose, "waves.", "Char waves."),
            (CmdNPCEmit, "A bell rings.", "A bell rings."),
            (CmdNPCSemipose, "'s eyes narrow.", "Char's eyes narrow."),
        ):
            with self.subTest(line=line), patch.object(self.char2, "msg") as witness:
                self.call(command(), args)
                self.assertEqual(
                    witness.call_args.kwargs,
                    {"text": (line, {"type": "pose"}), "from_obj": self.char1},
                )

    @skipUnless(apps.is_installed("evennia_rp_contest"), "needs evennia_rp_contest")
    def test_an_npc_test_concerns_the_player(self):
        from evennia_rp_contest.commands import CmdTest

        from .commands import contest_command

        marks = []

        def func(command):
            marks.append((command.caller, room_lines.current().about))

        record = svc.spawn(self.char1, svc.create_blueprint(self.char1, "Porter"))
        with patch.object(CmdTest, "func", func):
            self.call(contest_command()(), "brawn")
            svc.control(self.char1, record)
            self.call(contest_command()(), "brawn")
        self.assertEqual(marks, [(self.char1, set()), (record.spawned_object, {self.char1.pk})])

    def test_invalid_switch_and_json_report_refusal(self):
        svc.create_blueprint(self.char1, "Porter")
        self.call(CmdNPC(), "/unknown Porter", "Unknown or ambiguous switch")
        self.call(CmdNPC(), "/profile Porter={", "Usage: +npc/profile")

    def test_plain_pc_pose_and_say_still_work(self):
        self.call(CmdNPCPose(), "waves.", f"{self.char1.key} waves.")
        self.call(CmdNPCSay(), "Hello", 'You say, "Hello"')
