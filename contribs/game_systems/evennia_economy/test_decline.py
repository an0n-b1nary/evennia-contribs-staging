# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""A recipient declines an open offer; its sender alone is told, once, after commit."""

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from evennia.utils.create import create_object
from evennia.utils.test_resources import BaseEvenniaCommandTest, EvenniaTest

from .commands import CmdOffer
from .exchange import accept_offer, cancel_offer, create_offer, decline_offer
from .models import Offer
from .services import EconomyError, balance, credit

ECONOMY = override_settings(
    # BaseEvenniaCommandTest resets INSTALLED_APPS to Evennia's own. Without
    # Economy in the app registry, deleting a character skips its cascades.
    INSTALLED_APPS=settings.INSTALLED_APPS,
    DEFAULT_HOME="#1",
    RP_ECONOMY_REVEALED=True,
    RP_ECONOMY_FROZEN=False,
    RP_ECONOMY_WEEKLY_AMOUNT=100,
    RP_ECONOMY_BASE_CAP_WEEKS=5,
    RP_ECONOMY_STARTING_STIPEND=0,
    RP_ECONOMY_REVEAL_STIPEND=0,
    RP_ECONOMY_FEE_POLICY=None,
    RP_ECONOMY_FLAG_REVIEW_HOOK=None,
    RP_ECONOMY_ELIGIBLE=None,
    RP_ECONOMY_TAPER_FRACTION=0.8,
)
NOT_YOURS = "No open offer addressed to you."
SENDER_HINT = "Only its recipient can decline an offer; use +offer/cancel to withdraw yours."


def money(amount):
    return [{"kind": "money", "key": "", "quantity": amount}]


@ECONOMY
class OfferDeclineTests(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        credit(self.char1, 20)
        self.offer = create_offer(self.char1, self.char2, money(4))
        connected = patch("evennia_economy.exchange._connected", return_value=True)
        self.connected = connected.start()
        self.addCleanup(connected.stop)
        msg = patch.object(type(self.char1), "msg", autospec=True)
        self.msg = msg.start()
        self.addCleanup(msg.stop)

    def alerts(self):
        return [
            call.args[1]
            for call in self.msg.call_args_list
            if call.args[0].pk == self.char1.pk and "declined" in str(call.args[1:2])
        ]

    def status(self):
        return Offer.objects.get(pk=self.offer.pk).status

    def decline(self, character=None, offer_id=None):
        with self.captureOnCommitCallbacks(execute=True):
            return decline_offer(character or self.char2, offer_id or self.offer.pk)

    def test_recipient_declines_and_sender_is_told_once_after_commit(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            offer = decline_offer(self.char2, self.offer.pk)
            self.assertEqual(self.alerts(), [])
        self.assertEqual((offer.pk, self.status()), (self.offer.pk, "declined"))
        for callback in callbacks:
            callback()
        self.assertEqual(self.alerts(), [f"Char2 declined your offer #{self.offer.pk}."])

    def test_rolled_back_decline_sends_nothing(self):
        with (
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            self.assertRaises(RuntimeError),
            transaction.atomic(),
        ):
            decline_offer(self.char2, self.offer.pk)
            raise RuntimeError("roll back")
        self.assertEqual((callbacks, self.alerts(), self.status()), ([], [], "open"))

    def test_only_the_recipient_can_decline(self):
        with self.assertRaisesMessage(EconomyError, SENDER_HINT):
            self.decline(self.char1)
        stranger = create_object(
            "evennia.DefaultCharacter", key="Char3", location=self.room1, nohome=True
        )
        refusals = []
        for character, offer_id in ((stranger, self.offer.pk), (self.char2, self.offer.pk + 99)):
            with self.assertRaises(EconomyError) as raised:
                self.decline(character, offer_id)
            refusals.append(str(raised.exception))
        self.assertEqual(refusals, [NOT_YOURS, NOT_YOURS])
        self.assertEqual((self.status(), self.alerts()), ("open", []))

    def test_either_party_still_cancels_quietly(self):
        second = create_offer(self.char1, self.char2, money(1))
        with self.captureOnCommitCallbacks(execute=True):
            cancel_offer(self.char1, self.offer.pk)
            cancel_offer(self.char2, second.pk)
        self.assertEqual(
            list(
                Offer.objects.filter(pk__in=[self.offer.pk, second.pk]).values_list(
                    "status", flat=True
                )
            ),
            ["cancelled", "cancelled"],
        )
        self.assertEqual(self.alerts(), [])

    def test_offline_sender_is_not_told_but_offer_is_declined(self):
        self.connected.return_value = False
        self.decline()
        self.assertEqual((self.status(), self.alerts()), ("declined", []))

    def test_lapsed_or_expired_offers_cannot_be_declined(self):
        Offer.objects.filter(pk=self.offer.pk).update(expires=timezone.now() - timedelta(seconds=1))
        with self.assertRaisesMessage(EconomyError, NOT_YOURS):
            self.decline()
        self.assertEqual((self.status(), self.alerts()), ("open", []))
        moved = create_offer(self.char1, self.char2, money(1))
        self.char1.location = self.room2
        self.assertEqual(Offer.objects.get(pk=moved.pk).status, "expired")
        with self.assertRaisesMessage(EconomyError, NOT_YOURS):
            self.decline(offer_id=moved.pk)
        self.assertEqual(self.alerts(), [])

    def test_closed_offers_cannot_be_declined_again_or_reopened(self):
        self.decline()
        with self.assertRaisesMessage(EconomyError, NOT_YOURS):
            self.decline()
        self.assertEqual(len(self.alerts()), 1)
        with self.assertRaisesMessage(EconomyError, "No open offer belonging to you."):
            cancel_offer(self.char1, self.offer.pk)
        with self.assertRaisesMessage(EconomyError, "That offer is no longer open."):
            accept_offer(self.char2, self.offer.pk)
        self.assertEqual(
            (balance(self.char1), balance(self.char2), self.status()), (20, 0, "declined")
        )

        cancelled = create_offer(self.char1, self.char2, money(1))
        cancel_offer(self.char2, cancelled.pk)
        accepted = create_offer(self.char1, self.char2, money(1))
        accept_offer(self.char2, accepted.pk)
        for closed in (cancelled, accepted):
            with (
                self.subTest(status=closed.status),
                self.assertRaisesMessage(EconomyError, NOT_YOURS),
            ):
                self.decline(offer_id=closed.pk)
        self.assertEqual(len(self.alerts()), 1)

    def test_decline_works_while_frozen(self):
        with override_settings(RP_ECONOMY_FROZEN=True):
            self.decline()
        self.assertEqual((self.status(), len(self.alerts())), ("declined", 1))

    @override_settings(RP_ECONOMY_MAX_OPEN_OFFERS=2)
    def test_decline_frees_an_open_offer_slot(self):
        create_offer(self.char1, self.char2, money(1))
        with self.assertRaisesMessage(EconomyError, "too many open offers"):
            create_offer(self.char1, self.char2, money(1))
        self.decline()
        create_offer(self.char1, self.char2, money(1))


@ECONOMY
class OfferDeclineSessionTests(EvenniaTest):
    """The real connected check and message chain, with nothing patched."""

    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        credit(self.char1, 5)
        self.offer = create_offer(self.char1, self.char2, money(4))

    def test_connected_sender_receives_the_alert(self):
        if not self.char1.sessions.count():
            self.char1.sessions.add(self.session)
        with (
            patch.object(self.session, "data_out") as data_out,
            self.captureOnCommitCallbacks(execute=True),
        ):
            decline_offer(self.char2, self.offer.pk)
        texts = [str(call.kwargs.get("text")) for call in data_out.call_args_list]
        self.assertTrue(
            any(f"Char2 declined your offer #{self.offer.pk}." in text for text in texts), texts
        )

    def test_unpuppeted_sender_receives_nothing(self):
        for session in self.char1.sessions.all():
            self.char1.sessions.remove(session)
        self.assertEqual(self.char1.sessions.count(), 0)
        with (
            patch.object(type(self.char1), "msg", autospec=True) as msg,
            self.captureOnCommitCallbacks(execute=True),
        ):
            decline_offer(self.char2, self.offer.pk)
        told = [
            call
            for call in msg.call_args_list
            if call.args[0].pk == self.char1.pk and "declined" in str(call.args[1:])
        ]
        self.assertEqual(told, [])
        self.assertEqual(Offer.objects.get(pk=self.offer.pk).status, "declined")


@ECONOMY
class OfferDeclineCommandTests(BaseEvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        credit(self.char1, 10)

    def test_recipient_hears_how_to_decline_and_declines(self):
        with patch.object(self.char2, "msg") as msg:
            self.call(CmdOffer(), "Char2=4 coins", "Offer #")
        offer = Offer.objects.get()
        self.assertIn(
            f"Use +accept {offer.pk} or +offer/decline {offer.pk}.", msg.call_args.args[0]
        )
        self.call(CmdOffer(), "/decline", "Give a whole number.", caller=self.char2)
        self.call(
            CmdOffer(), f"/decline #{offer.pk}", f"Offer #{offer.pk} declined.", caller=self.char2
        )
        self.assertEqual(Offer.objects.get().status, "declined")

    def test_bad_switches_are_refused_before_any_query(self):
        offer = create_offer(self.char1, self.char2, money(4))
        for args in (f"/decline/cancel {offer.pk}", f"/decl/x {offer.pk}", f"/typo {offer.pk}"):
            with self.subTest(args=args), self.assertNumQueries(0):
                self.call(CmdOffer(), args, caller=self.char2)
        self.assertEqual(Offer.objects.get().status, "open")
        self.call(CmdOffer(), f"/d {offer.pk}", f"Offer #{offer.pk} declined.", caller=self.char2)
