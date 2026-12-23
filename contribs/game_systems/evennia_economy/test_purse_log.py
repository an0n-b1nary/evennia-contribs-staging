# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""+balance/log lists a character's own money rows from structured fields, never notes."""

from datetime import datetime

from django.test import override_settings
from django.utils import timezone
from evennia.utils.create import create_object
from evennia.utils.test_resources import BaseEvenniaCommandTest

from . import stalls
from .batch import run_weekly_batch
from .commands import CmdBalance
from .exchange import accept_offer, create_offer, give
from .history import purse_movements
from .models import LedgerEntry, Listing, Offer, Storefront
from .services import balance, credit, debit, journal
from .test_decline import ECONOMY, money

USAGE = "Usage: +balance/log [<number from 1 to 50>]"
HEADER = "Your recent purse movements, newest first:"


def item(obj):
    return [{"kind": "item", "key": str(obj.pk), "quantity": 1}]


@ECONOMY
@override_settings(
    RP_ECONOMY_FEE_STALL_CLAIM=3,
    RP_ECONOMY_FEE_LISTING=2,
    RP_ECONOMY_FEE_SALE=1,
    RP_ECONOMY_FEE_TRADE=1,
    RP_ECONOMY_MAX_STALLS=1,
    RP_ECONOMY_STALL_SLOTS=2,
)
class PurseLogTests(BaseEvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.room1.tags.add("market", category="rp_economy")
        self.obj1.location = self.char2

    def tearDown(self):
        # Stall stock must be recovered before its room or owner goes away.
        for store in Storefront.objects.filter(status="open"):
            with self.captureOnCommitCallbacks(execute=True):
                stalls.close(self.char1, store.pk)
        super().tearDown()

    def lines(self, character, limit=50):
        return [
            f"{text}: {'+' if amount > 0 else '-'}{abs(amount)}"
            for _created, text, amount in purse_movements(character, limit)
        ]

    def log(self, args="", caller=None):
        return self.call(CmdBalance(), f"/log{args}", caller=caller or self.char2)

    def test_offers_gives_and_their_fees_from_both_sides(self):
        credit(self.char1, 20)
        offer = create_offer(self.char1, self.char2, money(4))
        accept_offer(self.char2, offer.pk)
        gift = give(self.char2, self.char1, money(2))
        n = offer.pk
        self.assertEqual(
            self.lines(self.char2),
            ["Gift to Char: -2", "Trade fee: -1", f"Trade #{n} with Char: +4"],
        )
        self.assertEqual(
            self.lines(self.char1),
            [
                "Gift from Char2: +2",
                f"Trade #{n} with Char2: -4",
                f"Trade fee, trade #{n}: -1",
                "Staff adjustment: +20",
            ],
        )
        self.assertEqual(LedgerEntry.objects.filter(exchange_id=gift.pk, kind="fee").count(), 1)
        # A fee alone in the window still tells a trade from a give.
        LedgerEntry.objects.filter(kind="exchange").update(amount=0)
        self.assertEqual(self.lines(self.char2), ["Trade fee: -1"])
        self.assertEqual(
            self.lines(self.char1), [f"Trade fee, trade #{n}: -1", "Staff adjustment: +20"]
        )

    def test_staff_income_stipend_and_other_kinds(self):
        credit(self.char2, 30, note="Secret staff reason")
        debit(self.char2, 5, note="Another staff reason")
        with override_settings(RP_ECONOMY_STARTING_STIPEND=7):
            result = run_weekly_batch("privacy-week-label", characters=[self.char2])
        self.assertEqual(result["errors"], [])
        credit(self.char2, 3, kind="reveal_stipend")
        journal("system_purchase", giver=self.char2, amount=4, note="System seller; removed.")
        journal("workshop", recipient=self.char2, amount=2, note="Workshop internals")
        journal("odd_custom_kind", giver=self.char2, amount=1)
        journal("fee", giver=self.char2, amount=1, fee=1, fee_kind="mystery_thing")
        journal("deleted", giver=self.char2, amount=1, note="Balance removed with its character.")
        journal("exchange", giver=self.char2, recipient=self.char1, amount=1)
        income = balance(self.char2) - 30 + 5 - 7 - 3
        self.assertEqual(
            self.lines(self.char2),
            [
                "Exchange: -1",
                "Balance removed: -1",
                "Mystery thing fee: -1",
                "Odd custom kind: -1",
                "Workshop: +2",
                "Bought from the system seller: -4",
                "Stipend: +3",
                f"Weekly income: +{income}",
                "Starting stipend: +7",
                "Staff adjustment: -5",
                "Staff adjustment: +30",
            ],
        )
        output = self.log()
        for private in ("Secret staff reason", "Another", "privacy-week-label", "System seller;"):
            self.assertNotIn(private, output)

    def test_stall_sale_names_the_listing_never_the_buyer(self):
        credit(self.char1, 50)
        credit(self.char2, 10)
        store = stalls.claim(self.char2)
        with self.captureOnCommitCallbacks(execute=True):
            listing = stalls.list_stock(self.char2, store.pk, item(self.obj1), 10)
        with self.captureOnCommitCallbacks(execute=True):
            stalls.buy(self.char1, listing.pk)
        n = listing.pk
        seller = [f"Stall sale, listing #{n}: +10", "Sale fee: -1", "Listing fee: -2"]
        seller += ["Stall claim fee: -3", "Staff adjustment: +10"]
        self.assertEqual(self.lines(self.char2), seller)
        self.assertEqual(
            self.lines(self.char1), [f"Stall purchase, listing #{n}: -10", "Staff adjustment: +50"]
        )
        # The amount-0 claim, listing and item legs are rows, but never lines.
        self.assertEqual(
            LedgerEntry.objects.filter(kind__in=("stall_claim", "listing"), amount=0).count(), 2
        )
        output = self.log()
        self.assertNotIn("Char", output)
        self.assertEqual(output.count("Stall claim fee: -3 coins"), 1)
        self.assertEqual(output.count("Listing fee: -2 coins"), 1)

        Storefront.objects.filter(pk=store.pk).update(kind="shop")
        self.assertIn(f"Shop sale, listing #{n}: +10", self.lines(self.char2))
        self.assertIn(f"Shop purchase, listing #{n}: -10", self.lines(self.char1))
        Listing.objects.filter(pk=n).delete()
        self.assertIn(f"Sale, listing #{n}: +10", self.lines(self.char2))
        self.assertIn(f"Purchase, listing #{n}: -10", self.lines(self.char1))
        self.assertNotIn("Char", self.log())

    def test_item_only_exchanges_are_left_out(self):
        give(self.char2, self.char1, item(self.obj1))
        self.assertTrue(LedgerEntry.objects.filter(kind="exchange", amount=0).exists())
        self.assertEqual(self.lines(self.char1), [])
        self.assertEqual(self.log(), "No purse movements yet.")

    def test_deleted_counterparty_keeps_its_snapshot_name(self):
        char3 = create_object(
            "evennia.DefaultCharacter", key="Char3", location=self.room1, nohome=True
        )
        credit(char3, 5)
        offer = create_offer(char3, self.char2, money(3))
        accept_offer(self.char2, offer.pk)
        char3.delete()
        self.assertFalse(Offer.objects.filter(pk=offer.pk).exists())
        self.assertEqual(self.lines(self.char2), ["Exchange with Char3: +3"])

    def test_newest_first_with_pk_tiebreak_and_dates(self):
        rows = [credit(self.char2, amount) for amount in (1, 2, 3)]
        same = timezone.make_aware(datetime(2026, 3, 4, 12))
        LedgerEntry.objects.filter(pk__in=[rows[0].pk, rows[2].pk]).update(created=same)
        LedgerEntry.objects.filter(pk=rows[1].pk).update(
            created=timezone.make_aware(datetime(2026, 3, 5, 12))
        )
        self.assertEqual(
            self.log(),
            "\n".join(
                [
                    HEADER,
                    "2026-03-05 Staff adjustment: +2 coins",
                    "2026-03-04 Staff adjustment: +3 coins",
                    "2026-03-04 Staff adjustment: +1 coin",
                ]
            ),
        )

    def test_default_explicit_and_refused_lengths(self):
        for amount in range(1, 26):
            credit(self.char2, amount)
        self.assertEqual(len(self.log().splitlines()), 21)
        newest = self.log(" 1").splitlines()
        self.assertEqual(len(newest), 2)
        self.assertIn("Staff adjustment: +25 coins", newest[1])
        self.assertEqual(len(self.log(" 50").splitlines()), 26)
        # 4,301 digits is past Python's limit for converting text to a number.
        for bad in ("0", "51", "-1", "2.5", "abc", "Char2", "#5", "+5", "٣", "9" * 4301):
            with self.subTest(bad=bad):
                self.assertEqual(self.log(f" {bad}"), USAGE)

    def test_log_reads_while_frozen(self):
        credit(self.char2, 12)
        with override_settings(RP_ECONOMY_FROZEN=True):
            self.assertIn("Staff adjustment: +12 coins", self.log())

    def test_only_your_own_rows_and_no_targeting(self):
        credit(self.char1, 9, note="Only for Char")
        self.assertEqual(self.log(), "No purse movements yet.")
        credit(self.char2, 4)
        for caller in (self.char1, self.char2):
            with self.subTest(caller=caller.key):
                self.assertEqual(self.log(" Char2", caller=caller), USAGE)
        self.assertNotIn("+9", self.log())

    def test_bare_balance_unchanged_and_bad_switches_refused_before_queries(self):
        credit(self.char2, 12)
        expected = "Purse: 12 coins; income cap 500 coins."
        self.assertEqual(self.call(CmdBalance(), "", caller=self.char2), expected)
        self.assertEqual(self.call(CmdBalance(), "Char2", caller=self.char2), expected)
        self.assertIn("+12 coins", self.call(CmdBalance(), "/l", caller=self.char2))
        for args in ("/log/log", "/typo", "/balance"):
            with self.subTest(args=args), self.assertNumQueries(0):
                output = self.call(CmdBalance(), args, caller=self.char2)
            self.assertNotIn(HEADER, output)
            self.assertNotIn("Purse:", output)

    def test_query_counts(self):
        credit(self.char1, 50)
        credit(self.char2, 10)
        with self.assertNumQueries(1):
            purse_movements(self.char2)
        offer = create_offer(self.char1, self.char2, money(4))
        accept_offer(self.char2, offer.pk)
        store = stalls.claim(self.char2)
        with self.captureOnCommitCallbacks(execute=True):
            listing = stalls.list_stock(self.char2, store.pk, item(self.obj1), 10)
        with self.captureOnCommitCallbacks(execute=True):
            stalls.buy(self.char1, listing.pk)
        with self.assertNumQueries(3):
            movements = purse_movements(self.char2)
        self.assertEqual(len(movements), 6)
