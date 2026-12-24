# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Owner-scoped account enrollment mutations for bulletin boards."""

from django.db import router, transaction
from django.db.models import F
from evennia.accounts.models import AccountDB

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
    db = using or router.db_for_write(Subscription)
    rows = Subscription.objects.using(db).filter(account_id=account_id, board_id=board_id)
    with transaction.atomic(using=db):
        # Keep marker FK creation and generation deletion under the same
        # account-first lock used by Inbox discovery. Following's exact stop
        # already owns this account lock; reacquiring it is harmless there.
        accounts = AccountDB.objects.using(db)
        accounts.filter(pk=account_id).update(last_login=F("last_login"))
        accounts.select_for_update().get(pk=account_id)
        if expected is None:
            row = rows.select_for_update().order_by("pk").first()
        else:
            row_id, created = expected
            row = rows.select_for_update().filter(pk=row_id, created_at=created).first()
        if row is None:
            return False
        row.delete(using=db)
        return True
