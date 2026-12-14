# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Account-owned Boards contribution to the optional Following overview."""

from django.db import DEFAULT_DB_ALIAS, router, transaction
from evennia.accounts.models import AccountDB

from evennia_boards.models import Board, Subscription
from evennia_notices.following import FollowingCandidate, register_provider


def _identity(row):
    return (row.pk, row.created_at.isoformat(), row.board_id)


def stop_subscription(context, identity):
    """Remove only the current account/board enrollment matching this identity."""
    from evennia_boards.notices import _account_lock
    from evennia_links.notices import NoticeContext, authorize_context

    account = context.account
    using = account._state.db or DEFAULT_DB_ALIAS
    if router.db_for_write(AccountDB, instance=account) != using:
        return False
    if not authorize_context(NoticeContext(account, session=context.session)):
        return False
    row_id, created, board_id = identity
    with transaction.atomic(using=using):
        fresh = _account_lock(account.pk, using=using)
        if context.session is not None and context.session.get_account() != fresh:
            return False
        row = (
            Subscription.objects.using(using)
            .select_for_update()
            .filter(
                pk=row_id,
                account_id=fresh.pk,
                board_id=board_id,
                created_at=created,
            )
            .first()
        )
        if row is None:
            return False
        row.delete(using=using)
        return True


def provide(sender, context, provider=None, **kwargs):
    """Return current public Board subscriptions for this account."""
    if provider not in (None, "boards"):
        return {}
    account = context.account
    using = account._state.db or DEFAULT_DB_ALIAS
    if any(router.db_for_read(model, instance=account) != using for model in (Board, Subscription)):
        return {"boards": []}
    from evennia_links.notices import NoticeContext, authorize_context

    if not authorize_context(NoticeContext(account, session=context.session)):
        return {"boards": []}
    with transaction.atomic(using=using):
        rows = (
            Subscription.objects.using(using)
            .filter(account_id=account.pk)
            .select_related("board")
            .order_by("board__order", "board__name", "pk")
        )
        candidates = []
        for row in rows:
            identity = _identity(row)
            candidates.append(
                FollowingCandidate(
                    "boards",
                    "account",
                    "Board",
                    row.board.name,
                    account.pk,
                    identity,
                    lambda fresh, identity=identity: stop_subscription(fresh, identity),
                )
            )
        return {"boards": candidates}


def register():
    """Connect once without creating a hard dependency on Notices."""
    register_provider("boards", provide, "evennia_boards.following")
