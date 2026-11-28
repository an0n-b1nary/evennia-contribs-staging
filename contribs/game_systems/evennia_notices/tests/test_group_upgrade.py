# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Old envelope and event identities retain their clocks and fingerprints."""

from dataclasses import asdict

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_links.notices import NoticeEvent
from evennia_notices.services import _fingerprint, route

from .test_services import SOURCES


@override_settings(LINKS_NOTICE_SOURCES=SOURCES)
class RoutineGroupUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def test_upgrade_keeps_receipt_fingerprint_and_legacy_replacement(self):
        executor = MigrationExecutor(connection)
        target = executor.loader.graph.leaf_nodes("evennia_notices")
        old_target = [("evennia_notices", "0001_initial")]
        executor.migrate(old_target)
        event = NoticeEvent("prior", timezone.now(), replacement_key="previous")
        try:
            models = executor.loader.project_state(old_target).apps
            owner = models.get_model("evennia_notices", "Recipient").objects.create(
                account_id=self.account.pk
            )
            notice = models.get_model("evennia_notices", "Notice").objects.create(
                recipient=owner,
                source="test",
                replacement_key=event.replacement_key,
            )
            value = asdict(event)
            previous = models.get_model("evennia_notices", "NoticeEvent").objects.create(
                notice=notice,
                read_at=event.occurred_at,
                cleared_at=event.occurred_at,
                **value,
            )
            fingerprint = _fingerprint(event)
            receipt = models.get_model("evennia_notices", "DeliveryReceipt").objects.create(
                recipient=owner,
                source="test",
                event_id=event.event_id,
                fingerprint=fingerprint,
                disposition="retained",
                stored_event=previous,
            )
            models.get_model("evennia_notices", "SourcePreference").objects.create(
                account_id=self.account.pk,
                source="test",
                mode="summary",
            )
        finally:
            MigrationExecutor(connection).migrate(target)

        from evennia_notices.models import DeliveryReceipt, Notice
        from evennia_notices.models import NoticeEvent as Stored

        self.assertEqual(Notice.objects.get(pk=notice.pk).public_ref, notice.public_ref)
        row = Stored.objects.get(pk=previous.pk)
        self.assertEqual((row.read_at, row.cleared_at), (event.occurred_at, event.occurred_at))
        self.assertFalse(row.routine_grouped)
        self.assertEqual(DeliveryReceipt.objects.get(pk=receipt.pk).fingerprint, fingerprint)
        self.assertEqual(route(self.account, source="test", event=event).status, "duplicate")
        new = NoticeEvent("new", timezone.now(), replacement_key=event.replacement_key)
        self.assertEqual(route(self.account, source="test", event=new).status, "retained")
        row.refresh_from_db()
        self.assertEqual(row.inactive_reason, "replaced")
