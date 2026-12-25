# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""One character's XP history, shared by ``+xp`` and the web pages.

Awards (``XPLog``) and spends (``XPSpend``) are separate ledgers. This module
reads them as one list, newest first, and says whose history it is.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.db.models import F, Sum, Value
from evennia.objects.models import ObjectDB
from evennia.objects.objects import DefaultCharacter
from evennia.utils.utils import class_from_module

from .models import CharacterXP, XPLog, XPSpend

SEARCH_LIMIT = 25


@dataclass(frozen=True)
class XPSubject:
    """The character whose XP is shown. It may have been deleted since."""

    character_id: int
    name: str
    deleted: bool = False


@dataclass(frozen=True)
class XPEntry:
    """One line of history: an award, or a spend that may have been refunded."""

    at: datetime
    label: str
    amount: str  # signed, e.g. "+2.00" or "-3.00"
    week: str = ""
    reason: str = ""
    granted_by: str = ""
    refunded_at: datetime | None = None


def find_subject(character_id):
    """Return the ``XPSubject`` for an object id, or None if it has no XP to show.

    Any character qualifies, with or without XP. So does any other id that has
    XP records, which is how a deleted character's history stays readable.
    """
    obj = ObjectDB.objects.filter(pk=character_id).first()
    if not isinstance(obj, DefaultCharacter) and not any(
        model.objects.filter(character_id=character_id).exists()
        for model in (CharacterXP, XPLog, XPSpend)
    ):
        return None
    if obj:
        return XPSubject(character_id, obj.key)
    # CharacterXP keeps the name from the first award, so the newest log is fresher.
    saved_name = (
        XPLog.objects.filter(character_id=character_id)
        .exclude(character_name="")
        .order_by("-awarded_at", "-pk")
        .values_list("character_name", flat=True)
        .first()
        or CharacterXP.objects.filter(character_id=character_id)
        .values_list("character_name", flat=True)
        .first()
    )
    return XPSubject(character_id, saved_name or f"Character #{character_id}", deleted=True)


def history_keys(character_id):
    """Return a queryset of ``(at, spent, pk)`` keys, newest first.

    Slice or paginate it, then pass the result to ``load_entries``, so that only
    the rows on show are loaded. A spend sorts above an award made at the same
    instant; the pk settles any other tie, so pages never overlap.
    """
    # A UNION can't contain ordered halves, so clear each model's default order.
    awards = (
        XPLog.objects.filter(character_id=character_id)
        .order_by()
        .annotate(at=F("awarded_at"), spent=Value(0))
        .values_list("at", "spent", "pk")
    )
    spends = (
        XPSpend.objects.filter(character_id=character_id)
        .order_by()
        .annotate(at=F("created_at"), spent=Value(1))
        .values_list("at", "spent", "pk")
    )
    return awards.union(spends, all=True).order_by("-at", "-spent", "-pk")


def load_entries(keys):
    """Return an ``XPEntry`` for each ``history_keys`` key, in the same order."""
    keys = list(keys)
    awards = XPLog.objects.in_bulk([pk for _at, spent, pk in keys if not spent])
    spends = XPSpend.objects.in_bulk([pk for _at, spent, pk in keys if spent])
    entries = []
    for _at, spent, pk in keys:
        row = (spends if spent else awards).get(pk)
        if row is None:  # deleted since the keys were read
            continue
        entries.append(_spend_entry(row) if spent else _award_entry(row))
    return entries


def _award_entry(row):
    return XPEntry(
        at=row.awarded_at,
        label=row.get_source_type_display(),
        amount=f"{row.amount:+}",
        week=row.week,
        reason=row.reason,
        granted_by=row.granted_by_name,
    )


def _spend_entry(row):
    return XPEntry(
        at=row.created_at,
        label=f"Spent: {row.category.replace('_', ' ').title()}",
        amount=f"{-row.amount:+}",
        reason=row.reason,
        refunded_at=row.refunded_at,
    )


def earned_by_source(character_id):
    """Return sorted ``(source label, lifetime XP)`` pairs. Awards only."""
    labels = dict(XPLog.SourceType.choices)
    rows = (
        XPLog.objects.filter(character_id=character_id)
        .order_by()
        .values("source_type")
        .annotate(total=Sum("amount"))
    )
    return sorted(
        # SQLite sums decimals as floats, so restore the two places.
        (labels.get(row["source_type"], row["source_type"]), row["total"].quantize(Decimal("0.01")))
        for row in rows
    )


def search_characters(query, limit=SEARCH_LIMIT):
    """Find characters whose name contains *query*, ignoring case.

    Returns:
        tuple: up to *limit* ``(id, name)`` pairs, and whether there are more.
    """
    matches = ObjectDB.objects.filter(db_key__icontains=query)
    # Resolve the stored typeclass paths rather than asking DefaultCharacter for
    # its subclasses, which would miss any this process hasn't imported yet.
    paths = [
        path
        for path in matches.order_by().values_list("db_typeclass_path", flat=True).distinct()
        if _is_character_path(path)
    ]
    rows = list(
        matches.filter(db_typeclass_path__in=paths)
        .order_by("db_key", "pk")
        .values_list("pk", "db_key")[: limit + 1]
    )
    return rows[:limit], len(rows) > limit


def _is_character_path(path):
    try:
        return issubclass(class_from_module(path), DefaultCharacter)
    except Exception:  # a typeclass that was removed or no longer imports
        return False
