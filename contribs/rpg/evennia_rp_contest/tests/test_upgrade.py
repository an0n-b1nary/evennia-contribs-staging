# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""A populated 0001 database keeps ordinary and bound records intact."""

from unittest import skipUnless

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


@skipUnless(
    getattr(settings, "RP_CONTEST_UPGRADE_TESTS", False),
    "requires the serial populated-upgrade profile",
)
class PopulatedUpgradeTests(TransactionTestCase):
    def test_legacy_ordinary_and_bound_records_survive_opposed_migration(self):
        from evennia.utils.create import create_object

        actor = create_object("evennia.objects.objects.DefaultCharacter", key="Upgrade actor")
        bound_actor = create_object(
            "evennia.objects.objects.DefaultCharacter", key="Bound upgrade actor"
        )
        old_target = [("evennia_rp_contest", "0001_initial")]
        executor = MigrationExecutor(connection)
        new_target = executor.loader.graph.leaf_nodes("evennia_rp_contest")
        executor.migrate(old_target)
        try:
            old_apps = executor.loader.project_state(old_target).apps
            records = old_apps.get_model("evennia_rp_contest", "CheckRecord")
            ordinary = records.objects.create(
                character_id=actor.pk,
                actor_name=actor.key,
                room_name="Legacy room",
                stat="brawn",
                rating_display="Capable",
                difficulty="Mid",
                outcome_key="success",
                outcome_degree=1,
                is_success=True,
                comment="Original ordinary comment",
                detail={"outcome": {"key": "success"}, "resolution": {"grade": 1}},
            )
            bound = records.objects.create(
                character_id=bound_actor.pk,
                actor_name=bound_actor.key,
                room_name="Legacy room",
                stat="brains",
                tag="lore",
                rating_display="Skilled",
                difficulty="Hard",
                outcome_key="failure",
                outcome_degree=-1,
                is_success=False,
                comment="Original bound comment",
                detail={
                    "binding": {"party": 14, "slot": "scholar"},
                    "ruleset": "legacy-digest",
                    "outcome": {"key": "failure", "label": "Failure"},
                },
            )
            before = list(records.objects.filter(pk__in=(ordinary.pk, bound.pk)).values())
        finally:
            MigrationExecutor(connection).migrate(new_target)

        from evennia_rp_contest.models import CheckRecord

        defaults = {
            "record_type": "test",
            "opponent_id": None,
            "opponent_name": "",
            "opponent_stat": "",
            "opponent_tag": None,
            "opponent_rating_display": "",
            "opponent_comment": "",
            "actor_controller_id": None,
            "actor_controller_name": "",
            "actor_controller_account_id": None,
            "opponent_controller_id": None,
            "opponent_controller_name": "",
            "opponent_controller_account_id": None,
            "opposed_invitation_id": None,
        }
        self.assertEqual([snapshot["id"] for snapshot in before], [ordinary.pk, bound.pk])
        for legacy in before:
            current = CheckRecord.objects.filter(pk=legacy["id"]).values().get()
            self.assertEqual({key: current[key] for key in legacy}, legacy)
            for field, expected in defaults.items():
                self.assertEqual(current[field], expected)
        self.assertEqual(
            CheckRecord.objects.get(pk=bound.pk).detail["binding"],
            {"party": 14, "slot": "scholar"},
        )
        from evennia_rp_contest.bound import validate

        restored_bound = validate(
            {"record": bound.pk, "success": False},
            subject_id=bound_actor.pk,
            binding={"party": 14, "slot": "scholar"},
        )
        self.assertEqual(restored_bound.pk, bound.pk)
