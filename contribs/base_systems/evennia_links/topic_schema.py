# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Distinguish a feature migration awaiting rollout from broken storage."""

from django.db import connections
from django.db.migrations.recorder import MigrationRecorder


def topic_schema_ready(using, app_label, migration, models):
    """Read readiness before writer entry, caching only a verified applied schema."""
    connection = connections[using]
    key = (app_label, migration)
    cache = getattr(connection, "_topic_schema_checked", {})
    connection.ensure_connection()
    if cache.get(key) is connection.connection:
        return True

    recorder = MigrationRecorder(connection)
    if (app_label, migration) not in recorder.applied_migrations():
        return False
    tables = set(connection.introspection.table_names())
    missing = {model._meta.db_table for model in models} - tables
    if missing:
        raise RuntimeError(f"{app_label} Topics migration is applied but storage is missing")
    if not connection.in_atomic_block:
        connection._topic_schema_checked = {**cache, key: connection.connection}
    return True


def topic_models_colocated(using, *models):
    """Require each edge model to be readable and writable on the producer alias."""
    from django.db import router

    for model in models:
        if not router.allow_migrate_model(using, model):
            return False
        for operation in ("db_for_read", "db_for_write"):
            for configured in router.routers:
                choose = getattr(configured, operation, None)
                if choose is not None and (alias := choose(model)):
                    if alias != using:
                        return False
                    break
    return True
