# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Rows from before 0.8.9 are recounted from IC entries; seatless walk-ins become observers."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from evennia.utils.test_resources import EvenniaTestMixin

_APP = "evennia_scenes"
_BEFORE = [(_APP, "0002_scene_scene_number")]


class RecountParticipationUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def _leaf(self, executor):
        return executor.loader.graph.leaf_nodes(_APP)

    def _populate(self, apps):
        Scene = apps.get_model(_APP, "Scene")._default_manager
        Row = apps.get_model(_APP, "SceneParticipant")._default_manager
        Entry = apps.get_model(_APP, "LogEntry")._default_manager
        creator, invited, poser, walker = self.char1, self.char2, self.obj1, self.obj2
        emitter = self.room2

        scene = Scene.create(
            scene_number=1,
            title="Before",
            room_id=self.room1.pk,
            room_name="Room",
            creator_id=creator.pk,
            creator_name=creator.key,
            status="active",
        )
        rows = {
            "creator": Row.create(scene=scene, character_id=creator.pk, character_name="C"),
            "invited": Row.create(
                scene=scene, character_id=invited.pk, character_name="I", is_invited=True
            ),
            "poser": Row.create(scene=scene, character_id=poser.pk, character_name="P"),
            "walker": Row.create(
                scene=scene, character_id=walker.pk, character_name="W", pose_count=3
            ),
            "ghost": Row.create(scene=scene, character_id=None, character_name="Ghost"),
            "emitter": Row.create(scene=scene, character_id=emitter.pk, character_name="E"),
        }
        order = iter(range(1, 100))

        def log(author_id, log_type, *, name="x", deleted=False):
            Entry.create(
                scene=scene,
                author_id=author_id,
                author_name=name,
                content="...",
                log_type=log_type,
                is_deleted=deleted,
                order=next(order),
            )

        log(poser.pk, "pose")
        log(poser.pk, "say")
        log(poser.pk, "ooc")
        log(poser.pk, "pose", deleted=True)
        log(poser.pk, "system")
        for _ in range(3):
            log(walker.pk, "ooc")
        log(None, "pose", name="Ghost")
        log(None, "system", name="Ghost")
        # A pre-0.8.9 room event (counts_as_activity=False) is indistinguishable
        # from an emit, so it counts: the accepted recount behavior.
        log(emitter.pk, "emit")

        gone = Scene.create(
            scene_number=2,
            title="Creator gone",
            room_id=self.room1.pk,
            room_name="Room",
            creator_id=None,
            creator_name="Founder",
        )
        rows["gone_creator"] = Row.create(scene=gone, character_id=None, character_name="Founder")
        rows["gone_walker"] = Row.create(scene=gone, character_id=None, character_name="Passer")
        return {key: row.pk for key, row in rows.items()}

    def _state(self, model, pks):
        return {
            key: tuple(model.objects.filter(pk=pk).values_list("role", "pose_count").get())
            for key, pk in pks.items()
        }

    def test_populated_upgrade_recounts_and_moves_walk_ins_to_observer(self):
        executor = MigrationExecutor(connection)
        target = self._leaf(executor)
        executor.migrate(_BEFORE)
        try:
            pks = self._populate(executor.loader.project_state(_BEFORE).apps)
        finally:
            MigrationExecutor(connection).migrate(target)

        from evennia_scenes.models import SceneParticipant

        expected = {
            "creator": ("participant", 0),
            "invited": ("participant", 0),
            "poser": ("participant", 2),
            "walker": ("observer", 0),
            "ghost": ("participant", 1),
            "emitter": ("participant", 1),
            "gone_creator": ("participant", 0),
            "gone_walker": ("observer", 0),
        }
        self.assertEqual(self._state(SceneParticipant, pks), expected)
        self.assertFalse(SceneParticipant.objects.filter(runner_notified_at__isnull=False).exists())

        # Migrating to the leaf again has nothing to do.
        self.assertEqual(MigrationExecutor(connection).migration_plan(target), [])

        # Back to 0002 and forward again reproduces the same values.
        MigrationExecutor(connection).migrate(_BEFORE)
        MigrationExecutor(connection).migrate(target)
        self.assertEqual(self._state(SceneParticipant, pks), expected)
