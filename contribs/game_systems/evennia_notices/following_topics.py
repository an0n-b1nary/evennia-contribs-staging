# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Saved Topics contribution to the Following overview."""

from django.db import DEFAULT_DB_ALIAS, transaction

from evennia_links.guests import is_guest
from evennia_links.topics import Topic, TopicKey, catalog, topic_address

from .following import FollowingCandidate, register_provider
from .topics import following_rows, stop_following_exact


def provide(sender, context, provider=None, character_ok=False, **kwargs):
    """Project only saved keys and use normalized labels when a catalog is absent."""
    if provider not in (None, "topics"):
        return {}
    character = context.character
    if character is None or not character_ok:
        return {"topics": []}
    using = character._state.db or DEFAULT_DB_ALIAS
    with transaction.atomic(using=using):
        if is_guest(context.account) or is_guest(character):
            return {"topics": []}
        rows = following_rows(character, using=using)
    if provider is None:
        try:
            with transaction.atomic(using=using):
                known = catalog(using)
        except Exception:
            known = {}
    else:
        known = {}
    candidates = []
    for row in rows:
        kind = "Lore region" if row.namespace == "region" else "Topic tag"
        identity = (row.pk, str(row.generation), row.namespace, row.name)
        if provider is not None:
            title = row.name
        else:
            key = TopicKey(row.namespace, row.name)
            topic = known.get(key, Topic(key, key.name))
            title = topic_address(topic)
        candidates.append(
            FollowingCandidate(
                "topics",
                "character",
                kind,
                title,
                character.pk,
                identity,
                lambda fresh, identity=identity: stop_following_exact(fresh, identity),
            )
        )
    return {"topics": candidates}


def register():
    """Connect to the local collector with a stable dispatch UID."""
    register_provider("topics", provide, "evennia_notices.topics_following")
