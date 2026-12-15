# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Durable occurrences produced inside a plot writer transaction."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from django.db import router
from django.db.models import Q

from evennia_links.topics import backend, native_stage

from .follows import _characters_on_alias, can_view_scope, mute_storage_ready
from .models import (
    PlotActivity,
    PlotFollow,
    PlotNoticeReceipt,
    PlotOwner,
    PlotUpdate,
    StoryThreadMute,
)

Kind = PlotActivity.Kind
_suppressed = ContextVar("plots_follow_activity_fixture_suppression", default=False)
_LINK_KINDS = {Kind.SCENE, Kind.POST, Kind.EVENT, Kind.LORE}
_THREAD_KINDS = {
    Kind.OPENED,
    Kind.ACCEPTED,
    Kind.REOPENED,
    Kind.RESOLVED,
    Kind.DROPPED,
    Kind.CLOSED,
    Kind.CARRIED,
}
_SUBJECT_KINDS = {Kind.IC, Kind.OOC, Kind.SEQUEL, Kind.CARRIED, *_LINK_KINDS}
_SYSTEM_KINDS = {Kind.CLOSED, Kind.CONCLUDED, Kind.ARCHIVED, Kind.POST}


def valid_shape(item):
    if item.kind not in Kind.values or not isinstance(item.actor_ids, list):
        return False
    if any(type(pk) is not int or pk <= 0 for pk in item.actor_ids):
        return False
    if item.actor_ids != sorted(set(item.actor_ids)):
        return False
    if not item.actor_ids and item.kind not in _SYSTEM_KINDS:
        return False
    if item.kind not in _LINK_KINDS and bool(item.thread_id) != (item.kind in _THREAD_KINDS):
        return False
    if bool(item.subject_id) != (item.kind in _SUBJECT_KINDS):
        return False
    return bool(item.subject_app) == (item.kind == Kind.LORE)


@contextmanager
def suppress_fixture_activity():
    token = _suppressed.set(True)
    try:
        yield
    finally:
        _suppressed.reset(token)


def enabled():
    return not _suppressed.get()


def occurrence(kind, plot, actor, *, thread=None, subject_id=None, subject_app="", authors=()):
    """Build an uncommitted witness; a missing canonical author is ambiguous."""
    if _suppressed.get() or None in authors:
        return None
    actors = {actor.pk} if actor is not None else set()
    actors.update(authors)
    return PlotActivity(
        kind=kind,
        plot=plot,
        thread=thread,
        subject_id=subject_id,
        subject_app=subject_app,
        actor_ids=sorted(actors),
    )


def _audiences(items, subjects, using):
    plots = {item.plot_id: item.plot for item in items}
    scopes = {item.thread_id for item in items if item.thread_id}
    owner_rows = list(
        PlotOwner.objects.using(using)
        .filter(plot_id__in=plots, character__isnull=False)
        .values_list("plot_id", "character_id")
    )
    follow_rows = list(
        PlotFollow.objects.using(using)
        .filter(plot_id__in=plots)
        .filter(Q(story_thread__isnull=True) | Q(story_thread_id__in=scopes))
        .select_related("story_thread__plot")
    )
    mute_rows = []
    if mute_storage_ready(using, instance=items[0].plot):
        mute_rows = list(
            StoryThreadMute.objects.using(using)
            .filter(thread__plot_id__in=plots)
            .select_related("thread__plot")
        )
    characters = _characters_on_alias(
        {character_id for _, character_id in owner_rows}
        | {follow.character_id for follow in follow_rows}
        | {saved.character_id for saved in mute_rows},
        using,
    )
    owners = defaultdict(dict)
    for plot_id, character_id in owner_rows:
        character = characters.get(character_id)
        if character is not None:
            owners[plot_id][character_id] = character
    followers = defaultdict(dict)
    denied = []
    for follow in follow_rows:
        character = characters.get(follow.character_id)
        if character is None:
            continue
        if can_view_scope(plots[follow.plot_id], follow.story_thread, character):
            followers[(follow.plot_id, follow.story_thread_id)][follow.character_id] = character
        else:
            denied.append(follow.pk)
    if denied:
        PlotFollow.objects.using(using).filter(pk__in=denied).delete()
    mutes = defaultdict(set)
    if mute_rows:
        stale_mutes = []
        for saved in mute_rows:
            plot = plots[saved.thread.plot_id]
            saved.thread.plot = plot
            inherited = owners[saved.thread.plot_id] | followers[(saved.thread.plot_id, None)]
            character = characters.get(saved.character_id)
            if character is None:
                continue
            if can_view_scope(plot, saved.thread, character) and saved.character_id in inherited:
                mutes[(saved.thread.plot_id, saved.thread_id)].add(saved.character_id)
            else:
                stale_mutes.append(saved.pk)
        if stale_mutes:
            StoryThreadMute.objects.using(using).filter(pk__in=stale_mutes).delete()
    for item in items:
        inherited = owners[item.plot_id] | followers[(item.plot_id, None)]
        if item.thread_id:
            for character_id in mutes[(item.plot_id, item.thread_id)]:
                inherited.pop(character_id, None)
            inherited.update(followers[(item.plot_id, item.thread_id)])
        yield (
            item,
            [
                character
                for character in inherited.values()
                if is_visible(item, character, subjects=subjects)
            ],
        )


def stage(*items, legacy=None):
    """Lock the union of all exact viewers once, before staging any receipts."""
    from . import notices

    items = [item for item in items if item is not None]
    if not items:
        if legacy is not None:
            args, kwargs = legacy
            notices.record(*args, **kwargs)
        return
    from .linked_subjects import load_activity_subjects

    using = router.db_for_write(PlotActivity, instance=items[0])
    subjects = load_activity_subjects(items, using=using)
    activities = list(_audiences(items, subjects, using))
    characters = {
        character.pk: character for _, recipients in activities for character in recipients
    }
    if legacy is not None:
        args, kwargs = legacy
        _, _, actor, recipients = args
        characters.update(
            (character.pk, character)
            for character, _ in recipients
            if character is not None and actor is not None and character.pk != actor.pk
        )
    if provider := backend(using):
        from .integrations.topics import paths_for_activity, record_link_witness, storage_ready

        for item, _ in activities:
            paths = paths_for_activity(item, using) if storage_ready(using) else ()
            contenders = provider.eligible(paths, using)
            if any(contenders.values()):
                item.save(using=using)
                record_link_witness(item, paths, using)
                provider.stage_delta({}, contenders, using, occurrence=f"plot-follow-{item.pk}")

    def write(accounts, managed):
        if legacy is not None:
            notices.record(*args, **kwargs, accounts=accounts)
        for item, recipients in activities:
            if not recipients:
                continue
            if not item.pk:
                item.save(using=using)
            notices.record(
                PlotNoticeReceipt.Kind.FOLLOW,
                item.plot,
                None,
                [(character, None) for character in recipients],
                thread=item.thread,
                activity=item,
                accounts=accounts,
                managed=managed.get(f"plot-follow-{item.pk}", ()),
            )

    if not native_stage(characters.values(), write, using):
        write(notices._lock_recipient_accounts(characters.values(), using=using), {})


def is_visible(item, character, *, account=None, subjects=None):
    """Read live evidence without taking locks or mutating subscriptions."""
    from .models import ThreadLink
    from .permissions import is_plot_staff

    plot = item.plot
    if not can_view_scope(plot, item.thread, character):
        return False
    if item.kind in (Kind.IC, Kind.OOC):
        expected = "ic" if item.kind == Kind.IC else "ooc"
        if not PlotUpdate.objects.filter(
            pk=item.subject_id, thread_id=plot.pk, update_type=expected
        ).exists():
            return False
        return expected == "ic" or plot.is_participant(character) or is_plot_staff(character)
    if item.kind == Kind.SEQUEL:
        link = (
            ThreadLink.objects.filter(
                pk=item.subject_id,
                to_thread=plot,
                link_type=ThreadLink.LinkType.SEQUEL,
                is_accepted=True,
            )
            .select_related("from_thread")
            .first()
        )
        from .relationships import can_view_sequel

        return link is not None and can_view_sequel(link, character)
    if item.kind == Kind.CARRIED:
        return item.thread is not None and item.thread.carried_to_id == item.subject_id
    if item.kind in _LINK_KINDS:
        from .linked_subjects import activity_subject

        return activity_subject(item, character, account=account, subjects=subjects) is not None
    return True
