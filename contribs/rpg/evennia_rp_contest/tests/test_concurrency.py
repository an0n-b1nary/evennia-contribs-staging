# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""File-backed consent races; run serially by the Contest partner gate."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections, transaction
from django.db.backends.sqlite3.creation import DatabaseCreation
from django.test import TransactionTestCase
from evennia.objects.models import ObjectDB
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_rp_contest import opposed
from evennia_rp_contest.models import CheckRecord, OpposedInvitation
from evennia_rp_contest.parsing import ContestError
from evennia_rp_rules.dice import ScriptedRoller

from .base import ContestMixin

FILE_BACKED_SKIP = (
    "Needs a file-backed test database: SQLite in memory fails competing writers at once"
)


def file_backed_database():
    if connection.vendor != "sqlite":
        return True
    name = connection.settings_dict.get("TEST", {}).get("NAME") or ":memory:"
    return not DatabaseCreation.is_in_memory_db(name)


def committed_race(first, second):
    """Hold the first commit until a second connection reaches its first write."""
    ready, attempted, release = Event(), Event(), Event()

    def winner():
        connections.close_all()
        try:
            with transaction.atomic():
                result = first()
                ready.set()
                if not release.wait(20):
                    raise AssertionError("Competing writer did not start")
            return result
        finally:
            connections.close_all()

    def loser():
        connections.close_all()

        def observe(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith("UPDATE"):
                attempted.set()
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(observe):
                return second()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winning = pool.submit(winner)
        if not ready.wait(20):
            release.set()
            winning.result(timeout=20)
            raise AssertionError("First transaction did not start")
        losing = pool.submit(loser)
        try:
            if not attempted.wait(20):
                raise AssertionError("Second transaction did not attempt a write")
        finally:
            release.set()
        return winning.result(timeout=20), losing.result(timeout=20)


@skipUnless(file_backed_database(), FILE_BACKED_SKIP)
class ContestRaceTests(ContestMixin, EvenniaTestMixin, TransactionTestCase):
    def _invite(self):
        with patch("evennia_rp_contest.opposed._has_live_session", return_value=True):
            return opposed.issue(self.char2, self.char1, "brawn")

    def _answer(self, invitation_id):
        caller = ObjectDB.objects.get(pk=self.char1.pk)
        return opposed.answer(caller, invitation_id, "brains", roller=ScriptedRoller([0]))

    def test_answer_race_commits_one_resolution(self):
        invitation = self._invite()

        def winner():
            return self._answer(invitation.pk).pk

        def loser():
            try:
                self._answer(invitation.pk)
            except ContestError as exc:
                return str(exc)
            raise AssertionError("The second answer unexpectedly resolved")

        _record_id, loser_result = committed_race(winner, loser)
        self.assertIn("pending", loser_result)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
        self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)

    def test_scene_close_racing_answer_has_one_ordered_result(self):
        from evennia_scenes.models import LogEntry, Scene

        scene = Scene.objects.create(room=self.room1, room_name=self.room1.key, creator=self.char2)
        self.room1.active_scene_id = scene.pk
        invitation = self._invite()

        def close_scene():
            Scene.objects.get(pk=scene.pk).close(self.char2)

        def losing_answer():
            try:
                self._answer(invitation.pk)
            except ContestError as exc:
                return str(exc)
            raise AssertionError("The answer unexpectedly beat the committed close")

        _closed, loser_result = committed_race(close_scene, losing_answer)
        self.assertIn("expired", loser_result)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.EXPIRED)

        scene.refresh_from_db()
        scene.resume()
        scene.refresh_from_db()
        scene.room.active_scene_id = scene.pk
        invitation = self._invite()
        record_id, _closed = committed_race(
            lambda: self._answer(invitation.pk).pk,
            close_scene,
        )
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
        self.assertEqual(CheckRecord.objects.filter(opposed_invitation=invitation).count(), 1)
        self.assertEqual(LogEntry.objects.filter(scene=scene, log_type="system").count(), 1)
        self.assertTrue(CheckRecord.objects.filter(pk=record_id).exists())

    def test_ignore_writer_racing_answer_has_one_ordered_result(self):
        from django.db.utils import OperationalError

        from evennia_social import ignore

        invitation = self._invite()

        def set_ignore():
            for _attempt in range(3):
                try:
                    return ignore.set_entry(self.account, self.char2)
                except OperationalError:
                    connections.close_all()
            raise AssertionError("Ignore writer could not retry after the contest commit")

        def losing_answer():
            try:
                self._answer(invitation.pk)
            except ContestError as exc:
                return str(exc)
            raise AssertionError("The answer unexpectedly beat the committed Ignore change")

        _ignored, loser_result = committed_race(set_ignore, losing_answer)
        self.assertIn("cannot answer", loser_result)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.PENDING)
        self.assertFalse(CheckRecord.objects.filter(opposed_invitation=invitation).exists())

        ignore.remove_entry(self.account, self.char2)
        # The refused answer left the invitation pending; one pair has one at a time.
        record_id, changed = committed_race(
            lambda: self._answer(invitation.pk).pk,
            set_ignore,
        )
        self.assertTrue(changed)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
        self.assertTrue(CheckRecord.objects.filter(pk=record_id).exists())
