# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
from django.db.models import Q
from django.utils import timezone
from evennia import CmdSet
from evennia.commands.default.muxcommand import MuxCommand

from evennia_links.command_syntax import StrictSwitchMixin, whole_number

from . import assets, conf, history
from .batch import money_cap, run_stipends, run_weekly_batch
from .command_syntax import split_comment
from .exchange import (
    accept_offer,
    cancel_offer,
    create_offer,
    decline_offer,
    expire_offers,
    give,
)
from .models import LedgerEntry, Listing, Offer, ReviewFlag, Storefront
from .reports import account_accrual, reconciliation
from .review import unreviewed_count, unreviewed_flags
from .services import EconomyError, balance, credit, debit


class EconomyCommand(StrictSwitchMixin, MuxCommand):
    locks = "cmd:all()"
    help_category = "Economy"

    def access(self, srcobj, access_type="cmd", default=False, **kwargs):
        return super().access(srcobj, access_type, default, **kwargs) and conf.visible(srcobj)

    def func(self):
        if not conf.visible(self.caller):
            return
        try:
            self.run()
        except (EconomyError, ValueError) as exc:
            self.msg(str(exc))


class CmdBalance(EconomyCommand):
    """View your purse and where its money came from or went.

    +balance                  (your purse and the soft cap on passive income)
    +balance/log [<number>]   (your latest purse movements, newest first)
    The log shows 20 movements unless you ask for 1 to 50. Fees have their own
    lines. Staff notes stay with staff.
    """

    key = "+balance"
    aliases = ("+purse",)
    switch_options = ("log",)

    def run(self):
        if self.switches:
            self.log()
            return
        self.msg(
            f"Purse: {conf.currency(balance(self.caller))}; income cap {conf.currency(money_cap(self.caller))}."
        )

    def log(self):
        value = self.args.strip()
        limit = history.LOG_DEFAULT
        if value:
            try:
                limit = int(value) if value.isascii() and value.isdigit() else 0
            except ValueError:  # Too many digits for Python to convert.
                limit = 0
            if not 1 <= limit <= history.LOG_MAX:
                raise EconomyError(f"Usage: +balance/log [<number from 1 to {history.LOG_MAX}>]")
        movements = history.purse_movements(self.caller, limit)
        if not movements:
            self.msg("No purse movements yet.")
            return
        self.msg(
            "Your recent purse movements, newest first:\n"
            + "\n".join(
                f"{timezone.localtime(created).strftime('%Y-%m-%d')} {text}: "
                f"{'+' if amount > 0 else '-'}{conf.currency(abs(amount))}"
                for created, text, amount in movements
            )
        )


class CmdOffer(EconomyCommand):
    """Offer an atomic swap or gift in the same room.

    +offer[/secret] character = give [for want]
    +offer                       (list your sent and received offers)
    +offer/cancel <number>       (either of you closes it without telling the other)
    +offer/decline <number>      (turn down an offer made to you; its sender is told if online)
    Assets: 40 coins, 3 grain, #12, or a carried item's name.
    Nothing is reserved. Acceptance rechecks all stock and permissions.
    """

    switch_options = ("secret", "cancel", "decline")

    key = "+offer"

    def run(self):
        if "cancel" in self.switches or "decline" in self.switches:
            if len(self.switches) != 1:
                raise EconomyError("Use one offer switch.")
            number = whole_number(self.args.strip().lstrip("#"))
            if self.switches == ["cancel"]:
                cancel_offer(self.caller, number)
                self.msg("Offer cancelled.")
            else:
                offer = decline_offer(self.caller, number)
                self.msg(f"Offer #{offer.pk} declined.")
            return
        if set(self.switches) - {"secret"}:
            raise EconomyError("Usage: +offer[/secret] character=give [for want]")
        expire_offers()
        if not self.args.strip():
            offers = Offer.objects.filter(
                Q(giver=self.caller) | Q(recipient=self.caller), status="open"
            )
            self.msg(
                "\n".join(
                    f"#{o.pk}: {o.giver.key} to {o.recipient.key}: {assets.describe(o.give)} for {assets.describe(o.want)}"
                    for o in offers
                )
                or "No open offers."
            )
            return
        if not self.rhs:
            raise EconomyError("Usage: +offer[/secret] character=give [for want]")
        target = self.caller.search(self.lhs)
        if not target:
            return
        give_text, separator, want_text = self.rhs.partition(" for ")
        give = assets.parse_spec(self.caller, give_text)
        want = assets.parse_spec(target, want_text) if separator else []
        offer = create_offer(self.caller, target, give, want, secret="secret" in self.switches)
        self.msg(f"Offer #{offer.pk} sent to {target.key}.")
        target.msg(
            f"Offer #{offer.pk} from {self.caller.key}: {assets.describe(give)} for {assets.describe(want)}. Use +accept {offer.pk} or +offer/decline {offer.pk}."
        )


class CmdAccept(EconomyCommand):
    """Accept an offer addressed to you: +accept[/secret] <number>."""

    switch_options = ("secret",)

    key = "+accept"

    def run(self):
        if set(self.switches) - {"secret"}:
            raise EconomyError("Usage: +accept[/secret] number")
        offer = accept_offer(
            self.caller,
            whole_number(self.args.strip().lstrip("#")),
            secret="secret" in self.switches,
        )
        self.msg(f"Offer #{offer.pk} accepted.")


class CmdGive(EconomyCommand):
    """Give something you carry to someone here.

    give <things> = <character>
    give <things> to <character>

    Separate several things with commas. Giving to your own other characters
    isn't allowed.
    """

    # Replaces Evennia's give, so it stays available while the economy is hidden:
    # then (for non-staff) it hands over carried items only, and says nothing of
    # money or other assets. Coins and resources follow the market's freeze and fees.
    key = "give"
    rhs_split = ("=", " to ")
    arg_regex = r"\s|$"
    help_category = "General"

    def access(self, srcobj, access_type="cmd", default=False, **kwargs):
        return super(EconomyCommand, self).access(srcobj, access_type, default, **kwargs)

    def func(self):
        try:
            self.run()
        except (EconomyError, ValueError) as exc:
            self.msg(str(exc))

    def run(self):
        if not self.lhs or not self.rhs or self.switches:
            raise EconomyError("Usage: give <things> = <character>")
        target = self.caller.search(self.rhs)
        if not target:
            return
        spec = assets.parse_spec(self.caller, self.lhs, items_only=not conf.visible(self.caller))
        offer = give(self.caller, target, spec)
        described = assets.describe(offer.give)
        self.msg(f"You give {described} to {target.key}.")
        target.msg(f"{self.caller.key} gives you {described}.")


class CmdEconomy(EconomyCommand):
    """Staff economy reconciliation, adjustments and review queue.

    +economy                     (money/partner totals and per-account accrual)
    +economy/run [dry]            (weekly UBI preview/payment)
    +economy/stipends             (reconcile first eligibility/reveal stipends)
    +economy/credit character=amount [# note]
    +economy/debit character=amount [# note]
    +economy/audit [character]    (last 50 journal entries)
    +economy/flags                (unreviewed round trips, floor transfers, quiet stalls)
    +economy/reviewed number
    Freeze and reveal: +runtime RP_ECONOMY_FROZEN=true, etc.
    """

    key = "+economy"
    switch_options = ("run", "stipends", "credit", "debit", "audit", "flags", "reviewed")

    def run(self):
        if not conf.is_staff(self.caller):
            raise EconomyError("Only staff may use +economy. Use +balance for your purse.")
        if len(self.switches) > 1:
            raise EconomyError("Use one economy switch at a time.")
        switch = self.switches[0] if self.switches else ""
        if not switch:
            self.msg(
                f"Economy: {reconciliation()}\n"
                + "\n".join(
                    f"Account #{r['id']} {r['name']}: {r['characters']} characters; balance {r['balance']}; UBI {r['ubi']}; stipends {r['stipends']}"
                    for r in account_accrual()
                )
            )
        elif switch == "run":
            if self.args.strip() not in ("", "dry"):
                raise EconomyError("Usage: +economy/run [dry]")
            result = run_weekly_batch(dry_run=self.args.strip() == "dry")
            ubi = sum(row["ubi"] for row in result["characters"].values())
            stipends = sum(sum(row["stipends"].values()) for row in result["characters"].values())
            self.msg(
                f"{'Preview' if self.args.strip() else 'Batch'} {result['week']}: {len(result['characters'])} characters; UBI {conf.currency(ubi)}; stipends {conf.currency(stipends)}; frozen={result['frozen']}; errors={result['errors']}"
            )
        elif switch == "stipends":
            self.msg(f"Stipends: {run_stipends()}")
        elif switch in ("credit", "debit"):
            text, note = split_comment(self.args)
            target_text, separator, amount = text.partition("=")
            usage = f"Usage: +economy/{switch} <character>=<amount> [# note]"
            if not separator or not target_text.strip() or not amount.strip():
                raise EconomyError(usage)
            try:
                amount = whole_number(amount)
            except ValueError as exc:
                raise EconomyError(usage) from exc
            target = self.caller.search(target_text.strip(), global_search=True)
            if not target:
                return
            (credit if switch == "credit" else debit)(target, amount, by=self.caller, note=note)
            self.msg(f"Purse updated for {target.key}.")
        elif switch == "audit":
            rows = LedgerEntry.objects.all()
            if self.args.strip():
                target = self.caller.search(self.args, global_search=True)
                if not target:
                    return
                rows = rows.filter(Q(from_id=target.pk) | Q(to_id=target.pk))
            self.msg(
                "\n".join(
                    f"#{r.pk} {r.kind}: {r.from_name or '(mint)'} -> {r.to_name or '(sink)'}; amount {r.amount}; fee {r.fee} {r.fee_kind}; assets {r.assets}; {r.note}"
                    for r in rows.order_by("-pk")[:50]
                )
                or "No ledger entries."
            )
        elif switch == "flags":
            lines = [f"#{r.pk} {r.title}: {r.description}" for r in unreviewed_flags()[:50]]
            total = unreviewed_count()
            if total > len(lines):
                lines.append(f"Showing {len(lines)} of {total}.")
            self.msg("\n".join(lines) or "No review flags.")
        elif switch == "reviewed":
            if not ReviewFlag.objects.filter(pk=whole_number(self.args.strip().lstrip("#"))).update(
                reviewed=True
            ):
                raise EconomyError("No such flag.")
            self.msg("Flag marked reviewed.")
        else:
            raise EconomyError("Unknown economy switch. See help +economy.")


class CmdStall(EconomyCommand):
    """Manage a stall in a market room.

    +stall                       (your stalls)
    +stall/claim [name]
    +stall/name [stall number] = name
    +stall/desc [stall number] = description
    +stall/list [stall number/]item or lot = price
    +stall/unlist listing number
    +stall/close [stall number]

    Listing reserves the stock. Buyers must visit, but you can be offline.
    Staff can close any stall remotely to return its stock, even while frozen.
    """

    switch_options = ("claim", "name", "desc", "list", "unlist", "close")

    key = "+stall"
    store_kind = "stall"

    def run(self):
        from . import stalls

        noun = self.store_kind
        if len(self.switches) > 1:
            raise EconomyError("Use one stall switch at a time.")
        switch = self.switches[0] if self.switches else ""
        if not switch:
            own = Storefront.objects.filter(
                owner=self.caller, status="open", kind=self.store_kind
            ).order_by("pk")
            self.msg(
                "\n".join(f"#{s.pk} {s.name} in {s.room.key}" for s in own)
                or (
                    "You hold no shops. Submit a shop build with +build."
                    if noun == "shop"
                    else "You hold no stalls. Use +stall/claim in a market room."
                )
            )
            return
        if switch == "claim":
            store = stalls.claim(self.caller, name=self.args.strip() or None)
            self.msg(f"Claimed stall #{store.pk}: {store.name}.")
            return
        if switch == "unlist":
            if not Listing.objects.filter(
                pk=whole_number(self.args.strip().lstrip("#")), storefront__kind=noun
            ).exists():
                raise EconomyError(f"No such {noun} listing.")
            listing = stalls.unlist(self.caller, whole_number(self.args.strip().lstrip("#")))
            self.msg(f"Listing #{listing.pk} returned to your inventory.")
            return
        if switch not in ("name", "desc", "list", "close"):
            raise EconomyError("Unknown stall switch. See help +stall.")
        if switch == "list":
            if not self.rhs:
                raise EconomyError("Usage: +stall/list item or lot = price")
            stores = Storefront.objects.filter(
                owner=self.caller,
                room_id=stalls.place(self.caller),
                status="open",
                kind=self.store_kind,
            )
            asset_text = self.lhs
            number, separator, stock = self.lhs.partition("/")
            if separator and number.strip().lstrip("#").isdecimal():
                stores = stores.filter(pk=whole_number(number.strip().lstrip("#")))
                asset_text = stock
        else:
            target = self.args.strip() if switch == "close" else self.lhs.strip()
            stores = Storefront.objects.filter(status="open", kind=self.store_kind)
            if target:
                stores = stores.filter(pk=whole_number(target.lstrip("#")))
            else:
                stores = stores.filter(owner=self.caller, room_id=stalls.place(self.caller))
        choices = list(stores[:2])
        if len(choices) != 1:
            raise EconomyError(
                f"Choose a {noun} by number, or visit your only {noun} in this room."
            )
        store = choices[0]
        if switch == "list":
            listing = stalls.list_stock(
                self.caller,
                store.pk,
                assets.parse_spec(self.caller, asset_text),
                whole_number(self.rhs.strip()),
            )
            self.msg(
                f"Listing #{listing.pk}: {assets.describe(listing.assets)} for {conf.currency(listing.price)}."
            )
        elif switch == "close":
            stalls.close(self.caller, store.pk)
            self.msg(f"{noun.title()} #{store.pk} closed; reserved stock returned to its owner.")
        else:
            if self.rhs is None:
                raise EconomyError(f"Usage: +stall/{switch} [number] = text")
            stalls.edit(
                self.caller, store.pk, **{"name" if switch == "name" else "description": self.rhs}
            )
            self.msg(f"{noun.title()} updated.")


class CmdShop(CmdStall):
    """Manage an approved property shop.

    +shop
    +shop/name [shop]=text
    +shop/desc [shop]=text
    +shop/list [shop/]item or lot=price
    +shop/unlist listing
    +shop/close [shop]
    +shop/reopen shop
    +shop/reconcile property (staff: explicitly open a previously approved shop)
    """

    key = "+shop"
    store_kind = "shop"
    switch_options = ("name", "desc", "list", "unlist", "close", "reopen", "reconcile", "claim")

    def run(self):
        from . import shops

        if self.switches == ["reconcile"]:
            store = shops.reconcile(self.caller, whole_number(self.args.strip().lstrip("#")))
            self.msg(f"Shop #{store.pk}: {store.name}.")
        elif self.switches == ["reopen"]:
            store = shops.reopen(self.caller, whole_number(self.args.strip().lstrip("#")))
            self.msg(f"Shop #{store.pk} reopened.")
        elif self.switches == ["claim"]:
            raise EconomyError("Submit a shop build for staff approval with +build.")
        else:
            super().run()


class CmdBrowse(EconomyCommand):
    """Browse nearby stalls: +browse [stall number]. Discovery is also global via +market."""

    key = "+browse"
    switch_options = ("system",)

    def run(self):
        from . import stalls

        if self.switches == ["system"]:
            from .seller import local_catalog

            self.msg(
                "\n".join(
                    f"{r.key}: {r.name} — {conf.currency(price)} per unit"
                    for r, price in local_catalog(self.caller)
                )
                or "No system resources for sale."
            )
            return
        if self.switches:
            raise EconomyError("Usage: +browse [storefront number] or +browse/system")

        stores = stalls.directory(self.caller, room=stalls.place(self.caller))
        if self.args.strip():
            number = whole_number(self.args.strip().lstrip("#"))
            stores = [(s, rows) for s, rows in stores if s.pk == number]
        lines = []
        for store, listings in stores:
            lines.append(f"{store.kind.title()} #{store.pk}: {store.name} ({store.owner.key})")
            if store.description:
                lines.append(store.description)
            lines.extend(
                f"  Listing #{r.pk}: {assets.describe(r.assets)} — {conf.currency(r.price)}"
                for r in listings
            )
            if not listings:
                lines.append("  No stock for sale.")
        self.msg("\n".join(lines) or "No open stalls here.")


class CmdBuy(EconomyCommand):
    """Buy a reserved listing in this room: +buy listing number."""

    key = "+buy"
    switch_options = ("system",)

    def run(self):
        from .stalls import buy

        if self.switches == ["system"]:
            from .seller import buy as buy_system

            amount = (self.rhs or "").strip()
            if not amount.isdigit():
                raise EconomyError("Usage: +buy/system resource=quantity")
            total = buy_system(self.caller, self.lhs.strip(), whole_number(amount))
            self.msg(f"Bought {amount} {self.lhs.strip()} for {conf.currency(total)}.")
            return
        if self.switches:
            raise EconomyError("Usage: +buy listing number")
        listing = buy(self.caller, whole_number(self.args.strip().lstrip("#")))
        self.msg(
            f"Bought listing #{listing.pk}: {assets.describe(listing.assets)} for {conf.currency(listing.price)}."
        )


class CmdMarket(EconomyCommand):
    """Find open stalls by name, description or listed stock: +market [search text].

    Discovery is global. Visit the stall's room to buy.
    """

    key = "+market"

    def run(self):
        from .stalls import directory

        self.msg(
            "\n".join(
                f"#{s.pk} {s.name} — {s.room.key} ({len(rows)} listings)"
                for s, rows in directory(self.caller, self.args.strip())
            )
            or "No matching open stalls."
        )


class EconomyCmdSet(CmdSet):
    key = "EconomyCmdSet"

    def at_cmdset_creation(self):
        for command in (
            CmdBalance,
            CmdOffer,
            CmdAccept,
            CmdGive,
            CmdEconomy,
            CmdStall,
            CmdShop,
            CmdBrowse,
            CmdBuy,
            CmdMarket,
        ):
            self.add(command)
