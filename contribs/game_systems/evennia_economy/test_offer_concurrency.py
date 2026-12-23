# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Declines and acceptances commit one outcome; only a decline that took effect alerts."""

import sqlite3
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.db import connection, connections
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import TransactionTestCase
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_links.test_transactions import committed_race

from .exchange import accept_offer, create_offer, decline_offer
from .models import Offer
from .services import EconomyError, balance, credit
from .test_decline import ECONOMY, money


@ECONOMY
class OfferDeclineRaces(EvenniaTestMixin, TransactionTestCase):
    def setUp(self):
        original = connections["default"]
        if original.vendor == "sqlite":
            # Separate connections need a shared file, not the in-memory test DB.
            original.ensure_connection()
            config = original.settings_dict.copy()
            scratch = TemporaryDirectory()
            self.addCleanup(scratch.cleanup)
            self.addCleanup(self.restore_db, original, config)
            db_path = Path(scratch.name) / "economy-offers.sqlite3"
            with sqlite3.connect(db_path) as db:
                original.connection.backup(db)
            current = {**config, "NAME": str(db_path), "OPTIONS": {"timeout": 10}}
            connections.databases["default"] = current
            connections["default"] = DatabaseWrapper(current, "default")
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        credit(self.char1, 10)
        self.offer = create_offer(self.char1, self.char2, money(4))
        connected = patch("evennia_economy.exchange._connected", return_value=True)
        connected.start()
        self.addCleanup(connected.stop)
        msg = patch.object(type(self.char1), "msg", autospec=True)
        self.msg = msg.start()
        self.addCleanup(msg.stop)

    def tearDown(self):
        self.doCleanups()
        super().tearDown()

    @staticmethod
    def restore_db(original, config):
        connections.close_all()
        connections.databases["default"] = config
        connections["default"] = original

    def alerts(self):
        return [
            call.args[1]
            for call in self.msg.call_args_list
            if call.args[0].pk == self.char1.pk and "declined" in str(call.args[1:2])
        ]

    def state(self):
        return (
            Offer.objects.get(pk=self.offer.pk).status,
            balance(self.char1),
            balance(self.char2),
        )

    def test_committed_decline_beats_acceptance(self):
        with self.assertRaisesMessage(EconomyError, "That offer is no longer open."):
            committed_race(
                lambda: decline_offer(self.char2, self.offer.pk),
                lambda: accept_offer(self.char2, self.offer.pk),
            )
        self.assertEqual(self.state(), ("declined", 10, 0))
        self.assertEqual(len(self.alerts()), 1)

    def test_committed_acceptance_beats_decline(self):
        with self.assertRaisesMessage(EconomyError, "No open offer addressed to you."):
            committed_race(
                lambda: accept_offer(self.char2, self.offer.pk),
                lambda: decline_offer(self.char2, self.offer.pk),
            )
        self.assertEqual(self.state(), ("accepted", 6, 4))
        self.assertEqual(self.alerts(), [])

    def test_competing_declines_alert_once(self):
        with self.assertRaisesMessage(EconomyError, "No open offer addressed to you."):
            committed_race(
                lambda: decline_offer(self.char2, self.offer.pk),
                lambda: decline_offer(self.char2, self.offer.pk),
            )
        self.assertEqual(self.state(), ("declined", 10, 0))
        self.assertEqual(len(self.alerts()), 1)

    def test_offer_that_expires_while_decline_waits_is_refused(self):
        """The decline's timestamp is taken before it waits for the write lock."""
        expires = Offer.objects.get(pk=self.offer.pk).expires
        clock = [expires - timedelta(seconds=1)]

        def wait_past_expiry(execute, sql, params, many, context):
            # The update's timestamp is already bound; time passes while it waits.
            if sql.lstrip().upper().startswith("UPDATE"):
                clock[0] = expires + timedelta(seconds=1)
            return execute(sql, params, many, context)

        def decline():
            with connection.execute_wrapper(wait_past_expiry):
                return decline_offer(self.char2, self.offer.pk)

        def hold_write_lock():
            # Any write holds the database lock until this transaction commits.
            credit(self.char1, 1)

        with (
            patch("evennia_economy.exchange.timezone.now", lambda: clock[0]),
            self.assertRaisesMessage(EconomyError, "No open offer addressed to you."),
        ):
            committed_race(hold_write_lock, decline)
        self.assertEqual(self.state(), ("open", 11, 0))
        self.assertEqual(self.alerts(), [])
