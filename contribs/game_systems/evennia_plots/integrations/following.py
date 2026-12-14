# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Character-owned Plots contribution to the optional Following overview."""

from django.db import DEFAULT_DB_ALIAS, router, transaction
from evennia.objects.models import ObjectDB

from evennia_notices.following import FollowingCandidate, register_provider
from evennia_plots.follows import stop_exact, subscriptions
from evennia_plots.models import PlotFollow, PlotOwner, PlotThread, StoryThread


def provide(sender, context, provider=None, character_ok=False, **kwargs):
    """Return current explicit follows and independently derived owner roles."""
    if provider not in (None, "plots"):
        return {}
    character = context.character
    if character is None or not character_ok:
        return {"plots": []}
    using = context.account._state.db or DEFAULT_DB_ALIAS
    models = (ObjectDB, PlotThread, StoryThread, PlotFollow, PlotOwner)
    if any(router.db_for_read(model) != using for model in models):
        return {"plots": []}
    with transaction.atomic(using=using):
        candidates = []
        for follow in subscriptions(character, prune=False, using=using):
            plot = follow.plot
            thread = follow.story_thread
            identity = (
                follow.pk,
                follow.created_at.isoformat(),
                plot.pk,
                thread.pk if thread else None,
            )
            if thread:
                title = f"Plot #{plot.plot_number}: {plot.name} — thread #{thread.number}: {thread.title}"
                kind = "Story thread"
            else:
                title = f"Plot #{plot.plot_number}: {plot.name}"
                kind = "Plot"
            candidates.append(
                FollowingCandidate(
                    "plots",
                    "character",
                    kind,
                    title,
                    character.pk,
                    identity,
                    lambda fresh, identity=identity: stop_exact(fresh, identity),
                )
            )
        owners = (
            PlotOwner.objects.using(using)
            .filter(character_id=character.pk)
            .select_related("plot")
            .order_by("plot__plot_number", "pk")
        )
        for role in owners:
            plot = role.plot
            if router.db_for_read(PlotOwner, instance=plot) != using or not plot.can_view(
                character
            ):
                continue
            candidates.append(
                FollowingCandidate(
                    "plots",
                    "character",
                    "Plot owner role",
                    f"Plot #{plot.plot_number}: {plot.name}",
                    character.pk,
                    (role.pk, role.character_id, plot.pk),
                )
            )
        return {"plots": candidates}


def register():
    """Connect once without a hard dependency on Notices."""
    register_provider("plots", provide, "evennia_plots.following")
