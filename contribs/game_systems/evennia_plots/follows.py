# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Private subscriptions and thread mutes with their live access boundaries."""

from django.core.exceptions import PermissionDenied
from django.db import router
from evennia.objects.models import ObjectDB

from evennia_plots.models import (
    PlotFollow,
    PlotOwner,
    PlotThread,
    StoryThread,
    StoryThreadInterest,
    StoryThreadMute,
    _story_thread_mute_schema_ready,
    with_plot_writer,
)
from evennia_plots.threads import can_view_thread

MAX_PLOT_FOLLOWS = 20


def _on_alias(instance, using):
    """Fail closed when an instance's stored identity belongs to another DB."""
    return getattr(getattr(instance, "_state", None), "db", None) == using


def _characters_on_alias(character_ids, using):
    """Reuse safe cached characters and batch-load detached alias witnesses."""
    character_ids = sorted({pk for pk in character_ids if type(pk) is int and pk > 0})
    if not character_ids:
        return {}
    characters = {}
    for character_id in character_ids:
        cached = ObjectDB.get_cached_instance(character_id)
        if cached is not None and _on_alias(cached, using):
            characters[character_id] = cached
    missing = [character_id for character_id in character_ids if character_id not in characters]
    if not missing:
        return characters
    fields = [field.attname for field in ObjectDB._meta.concrete_fields]
    for values in ObjectDB.objects.using(using).filter(pk__in=missing).values(*fields):
        # Evennia's idmapper cache is PK-only across aliases. Construct detached
        # row witnesses so background checks cannot borrow or retag that cache.
        character = type.__call__(ObjectDB, **values)
        character._state.adding = False
        character._state.db = using
        characters[character.pk] = character
    return characters


def _character_on_alias(character_id, using):
    """Load one detached permission witness from the requested database."""
    return _characters_on_alias((character_id,), using).get(character_id)


def can_view_scope(plot, story_thread, character):
    """Return whether a character can currently view one plot or exact thread."""
    return plot.can_view(character) and (
        story_thread is None
        or (story_thread.plot_id == plot.pk and can_view_thread(story_thread, character))
    )


def mute_storage_ready(using, *, instance=None):
    """Return whether the mute table exists on its own routed source alias.

    A missing migration is a normal rollout state. Once the migration is recorded,
    a missing table is a broken schema and fails loudly. Positive readiness is
    cached per live database connection. Tests that deliberately rewind
    migrations must discard that connection-scoped cache.
    """
    if instance is not None and not _on_alias(instance, using):
        return False
    for operation in (router.db_for_read, router.db_for_write):
        if operation(StoryThreadMute, instance=instance) != using:
            return False
    if not router.allow_migrate_model(using, StoryThreadMute):
        return False
    return _story_thread_mute_schema_ready(using)


def can_mute_scope(plot, story_thread, character, *, using=None):
    """Return whether inherited plot activity currently qualifies for a mute."""
    if (
        character is None
        or story_thread is None
        or not can_view_scope(plot, story_thread, character)
    ):
        return False
    using = using or plot._state.db or router.db_for_read(PlotThread, instance=plot)
    if (
        not _on_alias(plot, using)
        or not _on_alias(story_thread, using)
        or not _on_alias(character, using)
    ):
        return False
    if PlotOwner.objects.using(using).filter(plot_id=plot.pk, character_id=character.pk).exists():
        return True
    if not can_view_scope(plot, None, character):
        return False
    return (
        PlotFollow.objects.using(using)
        .filter(plot_id=plot.pk, character_id=character.pk, story_thread__isnull=True)
        .exists()
    )


def reconcile_mutes(plot, *, character=None, using=None):
    """Delete saved mutes that no longer have a visible inherited parent route."""
    using = using or plot._state.db or router.db_for_write(PlotThread, instance=plot)
    if not _on_alias(plot, using) or (character is not None and not _on_alias(character, using)):
        return 0
    if any(
        router.db_for_read(model, instance=plot) != using
        for model in (StoryThread, PlotOwner, PlotFollow)
    ):
        return 0
    if not mute_storage_ready(using, instance=character or plot):
        return 0
    rows = StoryThreadMute.objects.using(using).filter(thread__plot_id=plot.pk)
    if character is not None:
        rows = rows.filter(character_id=character.pk)
    stale = []
    for row in rows.select_related("thread__plot"):
        row.thread.plot = plot
        row_character = character or _character_on_alias(row.character_id, using)
        if row_character is None:
            continue
        if not can_mute_scope(plot, row.thread, row_character, using=using):
            stale.append(row.pk)
    if stale:
        StoryThreadMute.objects.using(using).filter(pk__in=stale).delete()
    return len(stale)


def reconcile(plot, *, character=None, using=None, include_mutes=True):
    """Prune denied subscriptions and saved mutes under the locked parent."""
    using = using or plot._state.db or router.db_for_write(PlotThread, instance=plot)
    rows = plot.follows.using(using).select_related("story_thread__plot")
    if character is not None:
        rows = rows.filter(character=character)
    stale = []
    for row in rows:
        row_character = character or _character_on_alias(row.character_id, using)
        if row_character is None:
            continue
        if row.story_thread_id:
            row.story_thread.plot = plot
        if not can_view_scope(plot, row.story_thread, row_character):
            stale.append(row.pk)
    if stale:
        PlotFollow.objects.using(using).filter(pk__in=stale).delete()
    if include_mutes:
        reconcile_mutes(plot, character=character, using=using)


def subscriptions(character, plot=None, *, prune=True, using=None):
    """Read exact-character subscriptions; optionally prune denied legacy rows."""
    using = using or character._state.db or router.db_for_read(ObjectDB, instance=character)
    if not _on_alias(character, using) or any(
        route(model, instance=character) != using
        for model in (PlotFollow, PlotOwner, PlotThread, StoryThread)
        for route in (router.db_for_read, router.db_for_write)
    ):
        return []
    rows = PlotFollow.objects.using(using).filter(character_id=character.pk)
    if plot is not None:
        rows = rows.filter(plot=plot)
    visible = []
    denied = set()
    for row in rows.select_related("plot", "story_thread__plot").order_by(
        "plot__plot_number", "story_thread__number"
    ):
        if router.db_for_read(PlotOwner, instance=row.plot) != using:
            denied.add(row.plot_id)
            continue
        if can_view_scope(row.plot, row.story_thread, character):
            visible.append(row)
        else:
            denied.add(row.plot_id)
    if prune:
        for plot_id in sorted(denied):
            with_plot_writer(
                plot_id,
                lambda current: reconcile(current, character=character, using=using),
                using=using,
            )
    return visible


def mute_page_state(character, plot, threads, *, using=None):
    """Return eligible thread IDs and saved mute states for one private page view."""
    using = using or plot._state.db or router.db_for_read(PlotThread, instance=plot)
    if (
        character is None
        or not _on_alias(character, using)
        or not _on_alias(plot, using)
        or not mute_storage_ready(using, instance=character)
    ):
        return set(), {}
    for model in (ObjectDB, PlotThread, StoryThread, PlotOwner, PlotFollow, StoryThreadMute):
        if (
            router.db_for_read(model, instance=character if model is ObjectDB else plot) != using
            or router.db_for_write(model, instance=character if model is ObjectDB else plot)
            != using
        ):
            return set(), {}

    thread_ids = {thread.pk for thread in threads if thread.plot_id == plot.pk}

    def state(current):
        if not can_view_scope(current, None, character):
            return set(), {}, []
        owns = (
            PlotOwner.objects.using(using)
            .filter(plot_id=current.pk, character_id=character.pk)
            .exists()
        )
        follows_parent = (
            PlotFollow.objects.using(using)
            .filter(plot_id=current.pk, character_id=character.pk, story_thread__isnull=True)
            .exists()
        )
        if not owns and not follows_parent:
            eligible = set()
        else:
            eligible = {
                thread.pk
                for thread in StoryThread.objects.using(using)
                .filter(pk__in=thread_ids, plot_id=current.pk)
                .select_related("plot")
                if can_view_scope(current, thread, character)
            }
        rows = list(
            StoryThreadMute.objects.using(using)
            .filter(character_id=character.pk, thread__plot_id=current.pk)
            .select_related("thread__plot")
        )
        exact = set()
        statuses = {}
        stale = []
        if eligible:
            exact = set(
                PlotFollow.objects.using(using)
                .filter(
                    character_id=character.pk,
                    plot_id=current.pk,
                    story_thread_id__in=eligible,
                )
                .values_list("story_thread_id", flat=True)
            )
        for row in rows:
            row.thread.plot = current
            if not can_mute_scope(current, row.thread, character, using=using):
                stale.append(row.pk)
            elif row.thread_id in eligible:
                statuses[row.thread_id] = "overridden" if row.thread_id in exact else "active"
        return eligible, statuses, stale

    try:
        current = PlotThread.objects.using(using).filter(pk=plot.pk).first()
        if current is None:
            return set(), {}
        eligible, statuses, stale = state(current)
        if not stale:
            return eligible, statuses

        def write(locked):
            eligible, statuses, stale = state(locked)
            if stale:
                StoryThreadMute.objects.using(using).filter(pk__in=stale).delete()
                eligible, statuses, _ = state(locked)
            return eligible, statuses

        return with_plot_writer(plot.pk, write, using=using)
    except PlotThread.DoesNotExist:
        return set(), {}


def mute_statuses(character, plot, *, using=None):
    """Return this viewer's visible saved mutes as ``thread_id: active|overridden``."""
    using = using or plot._state.db or router.db_for_read(PlotThread, instance=plot)
    threads = StoryThread.objects.using(using).filter(plot_id=plot.pk)
    return mute_page_state(character, plot, threads, using=using)[1]


def mute_listing(character, *, using=None):
    """Return this character's visible saved mutes in plot and thread order."""
    if character is None:
        return None
    using = using or character._state.db or router.db_for_read(ObjectDB, instance=character)
    if not _on_alias(character, using) or not mute_storage_ready(using, instance=character):
        return None
    if (
        router.db_for_read(PlotThread, instance=character) != using
        or router.db_for_write(PlotThread, instance=character) != using
        or router.db_for_read(StoryThread, instance=character) != using
        or router.db_for_read(PlotOwner, instance=character) != using
        or router.db_for_write(PlotOwner, instance=character) != using
        or router.db_for_read(PlotFollow, instance=character) != using
        or router.db_for_write(PlotFollow, instance=character) != using
        or router.db_for_read(StoryThreadMute, instance=character) != using
        or router.db_for_write(StoryThreadMute, instance=character) != using
    ):
        return None
    plot_ids = list(
        StoryThreadMute.objects.using(using)
        .filter(character_id=character.pk)
        .order_by("thread__plot__plot_number")
        .values_list("thread__plot_id", flat=True)
        .distinct()
    )
    result = []
    for plot_id in plot_ids:

        def read(plot):
            reconcile_mutes(plot, character=character, using=using)
            rows = (
                StoryThreadMute.objects.using(using)
                .filter(character_id=character.pk, thread__plot_id=plot.pk)
                .select_related("thread__plot")
            )
            exact = set(
                PlotFollow.objects.using(using)
                .filter(
                    character_id=character.pk,
                    plot_id=plot.pk,
                    story_thread__isnull=False,
                )
                .values_list("story_thread_id", flat=True)
            )
            visible = []
            for row in rows.order_by("thread__number"):
                row.thread.plot = plot
                if can_mute_scope(plot, row.thread, character, using=using):
                    state = "overridden" if row.thread_id in exact else "active"
                    visible.append((row.thread.ref, row.thread.title, state))
            return visible

        try:
            result.extend(with_plot_writer(plot_id, read, using=using))
        except PlotThread.DoesNotExist:
            continue
    return result


def change_mute(plot, character, thread_number, *, mute=True, authorize=None):
    """Change one exact thread mute after rechecking access under the parent writer."""
    using = router.db_for_write(PlotThread, instance=plot)
    if not _on_alias(plot, using) or not _on_alias(character, using):
        return "unavailable"
    for model, instance in (
        (ObjectDB, character),
        (StoryThread, plot),
        (PlotOwner, plot),
        (PlotFollow, character),
        (StoryThreadMute, character),
    ):
        if (
            router.db_for_read(model, instance=instance) != using
            or router.db_for_write(model, instance=instance) != using
        ):
            return "unavailable"
    if not mute_storage_ready(using, instance=character):
        return "unavailable"
    target_id = (
        StoryThread.objects.using(using)
        .filter(plot_id=plot.pk, number=thread_number)
        .values_list("pk", flat=True)
        .first()
    )
    if target_id is None:
        return "not_found"

    def write(current):
        if authorize is not None and not authorize():
            return "unauthorized"
        locked_character_id = (
            ObjectDB.objects.using(using)
            .select_for_update()
            .filter(pk=character.pk)
            .values_list("pk", flat=True)
            .first()
        )
        if locked_character_id is None:
            return "not_found"
        if authorize is not None and not authorize():
            return "unauthorized"
        scope = (
            StoryThread.objects.using(using)
            .select_for_update()
            .filter(pk=target_id, plot_id=current.pk, number=thread_number)
            .first()
        )
        if scope is None:
            return "not_found"
        scope.plot = current
        saved = (
            StoryThreadMute.objects.using(using)
            .select_for_update()
            .filter(character_id=locked_character_id, thread_id=scope.pk)
            .first()
        )
        if not can_view_scope(current, scope, character):
            if saved is not None:
                saved.delete(using=using)
            return "not_found"
        if not can_mute_scope(current, scope, character, using=using):
            if saved is not None:
                saved.delete(using=using)
            return "follow_parent"
        if mute:
            _, created = StoryThreadMute.objects.using(using).get_or_create(
                character_id=locked_character_id, thread_id=scope.pk
            )
            return "muted" if created else "already_muted"
        if saved is None:
            return "not_muted"
        saved.delete(using=using)
        return "unmuted"

    try:
        return with_plot_writer(plot.pk, write, using=using)
    except PlotThread.DoesNotExist:
        return "not_found"


def interests(character, *, using=None):
    using = using or character._state.db or router.db_for_read(ObjectDB, instance=character)
    if (
        not _on_alias(character, using)
        or router.db_for_read(StoryThreadInterest, instance=character) != using
        or router.db_for_read(StoryThread, instance=character) != using
    ):
        return []
    return [
        role
        for role in StoryThreadInterest.objects.using(using)
        .filter(character_id=character.pk)
        .select_related("thread__plot")
        .order_by("thread__plot__plot_number", "thread__number")
        if can_view_scope(role.thread.plot, role.thread, character)
    ]


def change_follow(plot, character, story_thread=None, *, follow=True, detail=""):
    """Serialize explicit whole-plot capacity per character across plot writers."""
    using = router.db_for_write(PlotThread, instance=plot)
    if (
        not _on_alias(plot, using)
        or not _on_alias(character, using)
        or (story_thread is not None and not _on_alias(story_thread, using))
    ):
        raise PermissionDenied("No such plot or thread.")
    for model, instance in (
        (ObjectDB, character),
        (StoryThread, plot),
        (PlotOwner, plot),
        (PlotFollow, character),
    ):
        if (
            router.db_for_read(model, instance=instance) != using
            or router.db_for_write(model, instance=instance) != using
        ):
            raise PermissionDenied("No such plot or thread.")

    def write(current):
        scope = None
        if story_thread is not None:
            scope = (
                StoryThread.objects.using(using).filter(pk=story_thread.pk, plot=current).first()
            )
            if scope is None:
                raise PermissionDenied("No such thread.")
        if not can_view_scope(current, scope, character):
            raise PermissionDenied("No such plot or thread.")

        locked_character_id = (
            ObjectDB.objects.using(using)
            .select_for_update()
            .filter(pk=character.pk)
            .values_list("pk", flat=True)
            .first()
        )
        if locked_character_id is None:
            raise PermissionDenied("No such plot or thread.")
        rows = PlotFollow.objects.using(using).filter(character_id=locked_character_id)
        existing = rows.filter(plot_id=current.pk, story_thread=scope).first()
        if not follow:
            if (
                scope is None
                and PlotOwner.objects.using(using)
                .filter(plot_id=current.pk, character_id=locked_character_id)
                .exists()
            ):
                return "owner"
            if existing is None:
                return "missing"
            existing.delete(using=using)
            if scope is None:
                reconcile(current, character=character, using=using)
            return "removed"
        if existing is not None:
            if detail and existing.detail != detail:
                existing.detail = detail
                existing.save(using=using, update_fields=["detail", "updated_at"])
            return "following"
        if scope is None and rows.filter(story_thread__isnull=True).count() >= MAX_PLOT_FOLLOWS:
            return "limit"
        if scope is None:
            reconcile_mutes(current, character=character, using=using)
        rows.create(
            character_id=locked_character_id,
            plot_id=current.pk,
            story_thread_id=scope.pk if scope else None,
            detail=detail,
        )
        return "following"

    return with_plot_writer(plot.pk, write, using=using)


def stop_exact(context, identity):
    """Remove one captured enrollment after a fresh locked scope check."""
    from django.db import DEFAULT_DB_ALIAS, router
    from evennia.objects.models import ObjectDB

    from evennia_notices.following import character_authorized
    from evennia_plots.models import PlotThread

    account, character = context.account, context.character
    using = account._state.db or DEFAULT_DB_ALIAS
    if (
        not character_authorized(context)
        or character._state.db != using
        or router.db_for_read(ObjectDB) != using
        or router.db_for_read(PlotFollow, instance=character) != using
        or router.db_for_write(PlotFollow, instance=character) != using
        or router.db_for_write(ObjectDB, instance=character) != using
        or router.db_for_write(PlotThread) != using
    ):
        return False
    row_id, created, plot_id, thread_id = identity

    def write(plot):
        if (
            not character_authorized(context, strict=True)
            or router.db_for_read(PlotOwner, instance=plot) != using
        ):
            return False
        character_id = (
            ObjectDB.objects.using(using)
            .select_for_update()
            .filter(pk=character.pk)
            .values_list("pk", flat=True)
            .first()
        )
        if character_id is None:
            return False
        if not character_authorized(context, strict=True):
            return False
        thread = None
        if thread_id is not None:
            thread = StoryThread.objects.using(using).filter(pk=thread_id, plot=plot).first()
            if thread is None:
                return False
            thread.plot = plot
        if not can_view_scope(plot, thread, character):
            return False
        row = (
            PlotFollow.objects.using(using)
            .select_for_update()
            .filter(
                pk=row_id,
                character_id=character_id,
                plot_id=plot.pk,
                story_thread_id=thread_id,
                created_at=created,
            )
            .first()
        )
        if row is None:
            return False
        row.delete(using=using)
        if thread_id is None:
            reconcile(plot, character=character, using=using)
        return True

    try:
        return with_plot_writer(plot_id, write, using=using)
    except PlotThread.DoesNotExist:
        return False
