# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""A character's own purse movements, labeled from structured ledger fields only.

The free-text ``note`` (and ``by_id``, account snapshots and assets) never
reaches a player: notes mix staff-only and internal text. Stall and shop sales
name the listing, never the buyer.
"""

from django.db.models import Q

from .models import LedgerEntry, Listing, Offer

LOG_DEFAULT = 20
LOG_MAX = 50

FIXED = {
    "ubi": "Weekly income",
    "starting_stipend": "Starting stipend",
    "reveal_stipend": "Stipend",
    "staff": "Staff adjustment",
    "system_purchase": "Bought from the system seller",
    "deleted": "Balance removed",
}
FEES = {
    "stall_claim": "Stall claim fee",
    "stall_upkeep": "Stall upkeep",
    "listing": "Listing fee",
    "sale": "Sale fee",
    "trade": "Trade fee",
    "shop_approval": "Shop approval fee",
    "shop_upkeep": "Shop upkeep",
    "craft": "Crafting fee",
}


def _humanize(kind):
    return kind.replace("_", " ").capitalize()


def label(entry, character, offers, listings):
    """Describe one ledger row from `character`'s side.

    `offers` maps offer id -> True for a give, False for a trade offer;
    `listings` maps listing id -> storefront kind. Missing ids fall back to
    labels that name no one new.
    """
    incoming = entry.to_id == character.pk
    other = entry.from_name if incoming else entry.to_name
    if entry.kind in FIXED:
        return FIXED[entry.kind]
    if entry.kind == "fee":
        text = FEES.get(entry.fee_kind) or f"{_humanize(entry.fee_kind or 'other')} fee"
        if entry.fee_kind == "trade" and offers.get(entry.exchange_id) is False:
            text += f", trade #{entry.exchange_id}"
        return text
    if entry.kind == "exchange":
        if entry.listing_id is not None:
            action = "sale" if incoming else "purchase"
            store = listings.get(entry.listing_id)
            if store is None:
                return f"{action.capitalize()}, listing #{entry.listing_id}"
            return f"{'Shop' if store == 'shop' else 'Stall'} {action}, listing #{entry.listing_id}"
        if entry.exchange_id is not None:
            is_give = offers.get(entry.exchange_id)
            if is_give is None:
                return f"Exchange with {other}"
            if is_give:
                return f"Gift {'from' if incoming else 'to'} {other}"
            return f"Trade #{entry.exchange_id} with {other}"
        return "Exchange"
    return _humanize(entry.kind)


def purse_movements(character, limit=LOG_DEFAULT):
    """Return `(created, label, signed amount)` for `character`'s latest money rows."""
    rows = list(
        LedgerEntry.objects.filter(
            Q(from_id=character.pk) | Q(to_id=character.pk), amount__gt=0
        ).order_by("-created", "-pk")[:limit]
    )
    exchange_ids = {
        row.exchange_id
        for row in rows
        if row.kind in ("exchange", "fee") and row.exchange_id is not None
    }
    listing_ids = {row.listing_id for row in rows if row.listing_id is not None}
    offers = (
        {
            offer.pk: offer.expires <= offer.created
            for offer in Offer.objects.filter(pk__in=exchange_ids).only("pk", "created", "expires")
        }
        if exchange_ids
        else {}
    )
    listings = (
        dict(Listing.objects.filter(pk__in=listing_ids).values_list("pk", "storefront__kind"))
        if listing_ids
        else {}
    )
    return [
        (
            row.created,
            label(row, character, offers, listings),
            row.amount if row.to_id == character.pk else -row.amount,
        )
        for row in rows
    ]
