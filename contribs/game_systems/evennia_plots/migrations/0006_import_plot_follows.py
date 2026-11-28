# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
from collections.abc import Mapping
from contextlib import ExitStack

from django.conf import settings
from django.db import connections, migrations


class AliasTags:
    """Read the historical relation rather than Evennia's implicit through manager."""

    def __init__(self, row, alias, kind):
        self.rows = row.db_tags.using(alias).filter(db_tagtype=kind, db_model=row._meta.model_name)

    def all(self):
        return list(self.rows.values_list("db_key", flat=True))

    def get(self, key, category=None):
        return (
            self.rows.filter(db_key__iexact=key, db_category=category)
            .values_list("db_key", flat=True)
            .first()
        )


class AliasAttributes:
    def __init__(self, row, alias):
        self.rows = row.db_attributes.using(alias).filter(
            db_attrtype=None, db_category=None, db_model=row._meta.model_name
        )

    def has(self, key):
        return self.rows.filter(db_key__iexact=key).exists()

    def get(self, key, default=None):
        from evennia.utils.dbserialize import from_pickle

        row = self.rows.filter(db_key__iexact=key).values_list("db_value")[:1]
        for (value,) in row:
            # Lock inputs in this migration may only resolve primitive data.
            # A packed reference would otherwise invoke Evennia's default-db resolver.
            if value is None or type(value) in (str, bool, int, float, bytes):
                return from_pickle(value)
            raise ValueError("Unresolved migration lock attribute")
        return default


def _fresh_instance(row, model, alias):
    # Avoid Evennia's PK-only class cache. The lock still receives an Evennia
    # object so perm()/pperm() and typeclass-sensitive functions behave normally.
    value = object.__new__(model)
    fields = {field.attname: getattr(row, field.attname) for field in model._meta.concrete_fields}
    model.__init__(value, **fields)
    value._state.db = alias
    value._state.adding = False
    value.__dict__.update(
        attributes=AliasAttributes(row, alias),
        permissions=AliasTags(row, alias, "permission"),
        tags=AliasTags(row, alias, None),
    )
    return value


def _deny_other_database(execute, sql, params, many, context):
    raise ValueError("Unresolved database lookup in migration lock")


def _staff_access(row, alias):
    from evennia.accounts.models import AccountDB
    from evennia.locks.lockhandler import validate_lockstring
    from evennia.objects.models import ObjectDB

    expression = getattr(settings, "PLOTS_STAFF_LOCK", "cmd:perm(Builder)")
    try:
        # A host lock that implicitly reads another connection must fail closed.
        with ExitStack() as stack:
            for other in connections:
                if other != alias:
                    stack.enter_context(connections[other].execute_wrapper(_deny_other_database))
            character = _fresh_instance(row, ObjectDB, alias)
            account = row.db_account
            ObjectDB._meta.get_field("db_account").set_cached_value(
                character, _fresh_instance(account, AccountDB, alias) if account else None
            )
            expression = expression.removeprefix("cmd:")
            complete = expression if ":" in expression else f"cmd:{expression}"
            if not validate_lockstring(complete)[0]:
                return False
            return bool(character.locks.check_lockstring(character, expression))
    except Exception:
        return False


def import_follows(apps, schema_editor):
    from evennia.utils.dbserialize import deserialize

    alias = schema_editor.connection.alias
    Object = apps.get_model("objects", "ObjectDB")
    Follow = apps.get_model("evennia_plots", "PlotFollow")
    Plot = apps.get_model("evennia_plots", "PlotThread")
    Owner = apps.get_model("evennia_plots", "PlotOwner")
    through = Object._meta.get_field("db_attributes").remote_field.through
    attributes = through.objects.using(alias).filter(
        attribute__db_key="plot_follows",
        attribute__db_category=None,
        attribute__db_attrtype=None,
        attribute__db_model="objectdb",
    )
    plots = {
        number: (pk, privacy)
        for number, pk, privacy in Plot.objects.using(alias).values_list(
            "plot_number", "pk", "privacy"
        )
    }
    for association in attributes.select_related("objectdb", "objectdb__db_account", "attribute"):
        # The stored value is already unpickled by the Attribute field. Strip any
        # Evennia container wrappers without resolving packed object references.
        raw = deserialize(association.attribute.db_value)
        if not isinstance(raw, Mapping):
            continue
        character = association.objectdb
        staff = None
        for number, entry in raw.items():
            if type(number) is not int or not isinstance(entry, Mapping) or number not in plots:
                continue
            detail = entry.get("detail", "")
            if not isinstance(detail, str):
                continue
            plot_id, privacy = plots[number]
            if privacy == "private" and not Owner.objects.using(alias).filter(
                plot_id=plot_id, character_id=character.pk
            ).exists():
                if staff is None:
                    staff = _staff_access(character, alias)
                if not staff:
                    continue
            Follow.objects.using(alias).get_or_create(
                character_id=character.pk, plot_id=plot_id, story_thread_id=None,
                defaults={"detail": detail},
            )


class Migration(migrations.Migration):
    dependencies = [("evennia_plots", "0005_plotfollow")]
    operations = [migrations.RunPython(import_follows, migrations.RunPython.noop)]
