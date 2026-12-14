# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Owner-scoped account enrollment mutations for bulletin boards."""

from evennia_boards.models import Subscription


def unsubscribe(account, board):
    """Remove an account's enrollment for a native +bb/unsubscribe action."""
    if account is None:
        return False
    return delete_subscription(account.pk, board.pk)


def delete_subscription(account_id, board_id, *, using=None, expected=None):
    """Delete one account/board enrollment with the caller's routing semantics.

    ``using=None`` preserves the native command's model write router. Overview
    stops pass an explicit alias and identity after locking the exact row.
    """
    rows = Subscription.objects.using(using) if using else Subscription.objects
    rows = rows.filter(account_id=account_id, board_id=board_id)
    if expected is None:
        deleted, _ = rows.delete()
        return bool(deleted)
    row_id, created = expected
    row = rows.select_for_update().filter(pk=row_id, created_at=created).first()
    if row is None:
        return False
    row.delete(using=using or row._state.db)
    return True
