# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Owner-scoped account enrollment mutations for bulletin boards."""

from django.db import DEFAULT_DB_ALIAS, transaction

from evennia_boards.models import Subscription


def unsubscribe(account, board):
    """Remove an account's enrollment for a native +bb/unsubscribe action."""
    from evennia_boards.notices import _account_lock

    using = account._state.db or DEFAULT_DB_ALIAS
    with transaction.atomic(using=using):
        fresh = _account_lock(account.pk, using=using)
        row = (
            Subscription.objects.using(using).filter(account_id=fresh.pk, board_id=board.pk).first()
        )
        if row is None:
            return False
        row.delete(using=using)
        return True
