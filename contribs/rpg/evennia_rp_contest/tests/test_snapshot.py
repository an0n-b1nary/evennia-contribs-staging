# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The downstream fixture snapshot includes both sides of opposed checks."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import skipUnless

from django.apps import apps

from .base import ContestTest

SNAPSHOT_APPS = (
    "evennia_building",
    "evennia_calendar",
    "evennia_economy",
    "evennia_npcs",
    "evennia_plots",
    "evennia_rp_chargen",
    "evennia_rp_contest",
    "evennia_rp_crafting",
    "evennia_rp_resources",
    "evennia_rptracker",
    "evennia_scenes",
    "evennia_xp",
)


@skipUnless(all(apps.is_installed(app) for app in SNAPSHOT_APPS), "playtest partners absent")
class PlaytestSnapshotTests(ContestTest):
    def test_snapshot_projects_opposed_records_for_either_subject_once(self):
        from evennia_rp_contest.models import CheckRecord

        snapshot_path = (
            Path(__file__).resolve().parents[4] / "scripts/playtesting/support/snapshot.py"
        )
        spec = spec_from_file_location("issue_188_playtest_snapshot", snapshot_path)
        snapshot_support = module_from_spec(spec)
        spec.loader.exec_module(snapshot_support)

        ordinary = CheckRecord.objects.create(
            character=self.char1,
            actor_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            stat="brawn",
            rating_display="Capable",
            difficulty="Mid",
            outcome_key="success",
            outcome_degree=1,
            is_success=True,
            detail={"grade": "success"},
        )
        opposed = CheckRecord.objects.create(
            record_type=CheckRecord.RecordType.OPPOSED,
            character=self.char1,
            actor_name=self.char1.key,
            opponent=self.char2,
            opponent_name=self.char2.key,
            opponent_stat="brains",
            opponent_rating_display="Skilled",
            room=self.room1,
            room_name=self.room1.key,
            stat="brawn",
            rating_display="Capable",
            difficulty="Skilled",
            outcome_key="win",
            outcome_degree=1,
            is_success=True,
            detail={"contest_verdict": "win"},
        )

        recipient_only = snapshot_support.check_rows([self.char2.pk])
        both_subjects = snapshot_support.check_rows([self.char1.pk, self.char2.pk])

        self.assertEqual([row["id"] for row in recipient_only], [opposed.pk])
        self.assertEqual([row["id"] for row in both_subjects], [ordinary.pk, opposed.pk])
        self.assertEqual(both_subjects[1]["record_type"], CheckRecord.RecordType.OPPOSED)
        self.assertEqual(both_subjects[1]["opponent_id"], self.char2.pk)
