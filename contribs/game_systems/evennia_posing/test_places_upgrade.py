# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Exercise Places and partner successor migrations against populated data."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from evennia.objects.objects import DefaultCharacter, DefaultRoom
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_posing import PosingCharacterMixin, PosingRoomMixin
from evennia_posing.models import Place


class UpgradeCharacter(PosingCharacterMixin, DefaultCharacter):
    pass


class UpgradeRoom(PosingRoomMixin, DefaultRoom):
    pass


_PREDECESSORS = [
    ("evennia_posing", None),
    ("evennia_building", "0007_single_inward_trigger"),
    ("evennia_scenes", "0004_recount_participation"),
    ("evennia_npcs", "0001_initial"),
]


class PlacesInitialMigrationTests(EvenniaTestMixin, TransactionTestCase):
    character_typeclass = UpgradeCharacter
    room_typeclass = UpgradeRoom

    def test_existing_objects_survive_places_schema_install(self):
        room_id = self.room1.pk
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))

        executor.migrate([("evennia_posing", None)])
        self.assertNotIn(Place._meta.db_table, connection.introspection.table_names())
        self.assertTrue(self._object_exists(room_id))

        MigrationExecutor(connection).migrate([("evennia_posing", "0001_initial")])
        self.assertTrue(self._object_exists(room_id))
        self.assertEqual(Place.objects.count(), 0)

    @override_settings(BUILDING_REVEALED=True)
    def test_populated_partner_predecessors_install_places_defaults(self):
        """Keep Building, Scenes and NPC rows through their approved successors."""
        from django.utils import timezone
        from evennia.objects.models import ObjectDB

        room_id = self.room1.pk
        builder_id, resident_id = self.char1.pk, self.char2.pk
        npc_id = self.obj1.pk
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(_PREDECESSORS)
        # A None target means "unapplied" to migrate(); it isn't a graph node.
        nodes = [node for node in _PREDECESSORS if node[1]]
        historical_apps = MigrationExecutor(connection).loader.project_state(nodes).apps

        BuildingProject = historical_apps.get_model("evennia_building", "BuildProject")
        BuildingSubmission = historical_apps.get_model("evennia_building", "BuildSubmission")
        Property = historical_apps.get_model("evennia_building", "Property")
        RoomOwnership = historical_apps.get_model("evennia_building", "RoomOwnership")
        Resident = historical_apps.get_model("evennia_building", "Resident")
        project = BuildingProject.objects.create(
            owner_id=builder_id,
            owner_name=self.char1.key,
            name="Pre-Places property project",
            anchor_id=room_id,
            state="submitted",
        )
        submission = BuildingSubmission.objects.create(
            project_id=project.pk,
            revision=1,
            snapshot={"legacy": "pending review"},
            fingerprint="b" * 64,
        )
        property_row = Property.objects.create(
            owner_id=builder_id,
            owner_name=self.char1.key,
            name="Pre-Places property",
            promotion_id=submission.pk,
            anchor_id=room_id,
            entrance_id=room_id,
            departure_id=room_id,
            state="live",
        )
        RoomOwnership.objects.create(
            room_id=room_id,
            object_id=room_id,
            property_id=property_row.pk,
            owner_id=builder_id,
        )
        resident = Resident.objects.create(
            property_id=property_row.pk,
            character_id=resident_id,
            can_install=True,
        )

        HistoricalScene = historical_apps.get_model("evennia_scenes", "Scene")
        HistoricalParticipant = historical_apps.get_model("evennia_scenes", "SceneParticipant")
        HistoricalEntry = historical_apps.get_model("evennia_scenes", "LogEntry")
        active_scene = HistoricalScene.all_objects.create(
            scene_number=1,
            title="Legacy active scene",
            room_id=room_id,
            room_name=self.room1.key,
            creator_id=builder_id,
            creator_name=self.char1.key,
            status="active",
        )
        closed_scene = HistoricalScene.all_objects.create(
            scene_number=2,
            title="Legacy closed scene",
            room_id=room_id,
            room_name=self.room1.key,
            creator_id=builder_id,
            creator_name=self.char1.key,
            status="closed",
            ended_at=timezone.now(),
        )
        participant = HistoricalParticipant.objects.create(
            scene_id=active_scene.pk,
            character_id=resident_id,
            character_name=self.char2.key,
            role="participant",
            is_active=True,
            pose_count=3,
        )
        legacy_entry = HistoricalEntry.objects.create(
            scene_id=active_scene.pk,
            author_id=resident_id,
            author_name=self.char2.key,
            content="A saved pre-Places pose.",
            log_type="pose",
            order=7,
        )

        Blueprint = historical_apps.get_model("evennia_npcs", "NPCBlueprint")
        Spawn = historical_apps.get_model("evennia_npcs", "NPCSpawnRecord")
        blueprint = Blueprint.objects.create(
            name="Legacy controlled NPC",
            kind="template",
            creator_id=builder_id,
            creator_name=self.char1.key,
            stat_block={"brawn": "Mid"},
        )
        spawn = Spawn.objects.create(
            blueprint_id=blueprint.pk,
            spawned_object_id=npc_id,
            spawned_object_name=self.obj1.key,
            spawner_id=builder_id,
            spawner_name=self.char1.key,
            controller_id=builder_id,
            controller_name=self.char1.key,
            room_id_snapshot=room_id,
            last_active_at=timezone.now(),
        )

        MigrationExecutor(connection).migrate(latest)

        from evennia_building import services as building_services
        from evennia_building.access import room_permission
        from evennia_building.models import BuildReview, BuildSubmission
        from evennia_building.models import Resident as CurrentResident
        from evennia_npcs.models import NPCSpawnRecord
        from evennia_posing.models import Place, PlaceSeat
        from evennia_posing.places import create_place, join_place
        from evennia_scenes.models import LogEntry, Scene, SceneParticipant

        current_resident = CurrentResident.objects.get(pk=resident.pk)
        self.assertTrue(current_resident.can_install)
        self.assertFalse(current_resident.can_manage_places)
        self.assertTrue(room_permission(self.char2, self.room1, "install"))
        self.assertFalse(room_permission(self.char2, self.room1, "manage_places"))

        pending = BuildSubmission.objects.get(pk=submission.pk)
        review = building_services.review(
            self.char1,
            pending,
            expected_revision=1,
            outcome="declined",
            reason="Reviewed after the Places schema upgrade.",
        )
        self.assertEqual(BuildReview.objects.get(pk=review.pk).outcome, "declined")
        self.assertEqual(pending.snapshot, {"legacy": "pending review"})

        self.assertEqual(Place.objects.count(), 0)
        self.assertEqual(PlaceSeat.objects.count(), 0)
        place = create_place(self.char1, self.room1, "Upgrade test table")
        join_place(self.char1, self.room1, place.name)
        self.assertEqual(PlaceSeat.objects.get(character_id=builder_id).place_id, place.pk)

        self.assertEqual(Scene.objects.get(pk=active_scene.pk).run_revision, 1)
        self.assertEqual(Scene.objects.get(pk=closed_scene.pk).run_revision, 1)
        current_participant = SceneParticipant.objects.get(pk=participant.pk)
        self.assertEqual(
            (
                current_participant.role,
                current_participant.is_active,
                current_participant.pose_count,
            ),
            ("participant", True, 3),
        )
        current_entry = LogEntry.objects.get(pk=legacy_entry.pk)
        self.assertEqual(current_entry.content, "A saved pre-Places pose.")
        self.assertEqual(current_entry.place_name, "")
        resumed = Scene.objects.get(pk=closed_scene.pk)
        resumed.resume()
        resumed.refresh_from_db()
        self.assertEqual((resumed.status, resumed.run_revision), (Scene.Status.ACTIVE, 2))

        current_spawn = NPCSpawnRecord.objects.get(pk=spawn.pk)
        self.assertEqual(current_spawn.spawned_object_id, npc_id)
        self.assertEqual(current_spawn.controller_id, builder_id)
        self.assertEqual((current_spawn.control_epoch, current_spawn.control_mode), (0, ""))
        self.assertTrue(ObjectDB.objects.filter(pk=room_id).exists())

    @staticmethod
    def _object_exists(pk):
        from evennia.objects.models import ObjectDB

        return ObjectDB.objects.filter(pk=pk).exists()
