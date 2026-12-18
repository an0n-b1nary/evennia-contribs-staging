# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Copy 0.6.3 website read markers into BoardReadMark rows.

0.6.3 kept the website high-water marks in an Account Attribute named
``boards_web_read`` holding ``{str(board_id): post_number}``. This copies every
well-formed entry for an existing board into ``BoardReadMark``. Replays only
ever raise a mark. The Attribute itself is kept as rollback data; nothing reads
it after this release.
"""

from collections.abc import Mapping

from django.db import migrations

ATTRIBUTE_KEY = "boards_web_read"


def _positive_int(value):
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        try:
            return int(value) or None
        except ValueError:
            # Python limits the number of digits in an integer conversion.
            return None
    return None


def copy_web_read_marks(apps, schema_editor):
    from evennia.utils.dbserialize import deserialize

    alias = schema_editor.connection.alias
    Account = apps.get_model("accounts", "AccountDB")
    Board = apps.get_model("evennia_boards", "Board")
    Mark = apps.get_model("evennia_boards", "BoardReadMark")
    _, maximum = schema_editor.connection.ops.integer_field_range("PositiveIntegerField")
    through = Account._meta.get_field("db_attributes").remote_field.through
    associations = through.objects.using(alias).filter(
        attribute__db_key__iexact=ATTRIBUTE_KEY,
        attribute__db_category=None,
        attribute__db_attrtype=None,
        attribute__db_model__iexact="accountdb",
    )
    boards = set(Board.objects.using(alias).values_list("pk", flat=True))
    for association in associations.select_related("attribute"):
        # The Attribute field already unpickled the value. Strip Evennia's
        # container wrappers without resolving any packed object references.
        raw = deserialize(association.attribute.db_value)
        if not isinstance(raw, Mapping):
            continue
        account_id = association.accountdb_id
        for key, value in raw.items():
            board_id = _positive_int(key)
            number = _positive_int(value)
            if board_id not in boards or number is None or number > maximum:
                continue
            Mark.objects.using(alias).bulk_create(
                [Mark(account_id=account_id, board_id=board_id, post_number=0)],
                ignore_conflicts=True,
            )
            Mark.objects.using(alias).filter(
                account_id=account_id, board_id=board_id, post_number__lt=number
            ).update(post_number=number)


def forget_opened_receipts(apps, schema_editor):
    """Leave only 0.6.3-meaning (ignore) receipts before 0004 drops ``reason``."""
    alias = schema_editor.connection.alias
    Receipt = apps.get_model("evennia_boards", "PostReadReceipt")
    Receipt.objects.using(alias).filter(reason="opened").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("evennia_boards", "0004_read_state"),
        ("typeclasses", "0017_use_index_instead_of_index_together_in_tags"),
    ]
    operations = [migrations.RunPython(copy_web_read_marks, forget_opened_receipts)]
