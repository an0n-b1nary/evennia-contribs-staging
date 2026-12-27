# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Live projections and transactional creation of optional plot subjects."""

from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldError, PermissionDenied
from django.db import router

from evennia_links.topic_writers import preserve_native_link
from evennia_links.topics import producer_unit

from .activity import Kind, enabled, occurrence, stage
from .follows import can_view_scope
from .models import (
    PlotBoardLink,
    PlotCalendarLink,
    ScenePlotLink,
    StoryBoardLink,
    StoryCalendarLink,
    StorySceneLink,
    StoryThread,
    with_plot_writer,
)

_LINKS = {
    Kind.SCENE: (ScenePlotLink, StorySceneLink, "scene_id", "Scene", "SCENES"),
    Kind.POST: (PlotBoardLink, StoryBoardLink, "post_id", "Post", "BOARDS"),
    Kind.EVENT: (PlotCalendarLink, StoryCalendarLink, "event_id", "CalendarEvent", "CALENDAR"),
}


def _model(partner, name):
    try:
        label = getattr(settings, f"PLOTS_{partner}_APP_LABEL", f"evennia_{partner.lower()}")
        return apps.get_model(label, name)
    except LookupError:
        return None


def _can_view_scene(scene, character, *, staff):
    if getattr(scene, "is_archived", None) is not False:
        return False

    config = getattr(getattr(scene, "_meta", None), "app_config", None)
    if getattr(config, "name", None) == "evennia_scenes":
        from evennia_scenes import permissions

        if staff is None and character is not None:
            from evennia_scenes.commands import _is_staff

            staff = _is_staff(character)
        check = getattr(permissions, "can_view_scene", None)
        if check is not None:
            return check(scene, getattr(character, "pk", None), staff=bool(staff))
        return (
            scene.is_web_readable(scene.privacy)
            or bool(staff)
            or (
                character is not None
                and scene.participants.filter(character_id=character.pk, is_invited=True).exists()
            )
        )

    privacy = getattr(scene, "privacy", None)
    if privacy is None:
        return False
    readable = getattr(scene, "is_web_readable", None)
    if callable(readable):
        if readable(privacy):
            return True
    else:
        public = getattr(scene, "WEB_READABLE_PRIVACY", None)
        if isinstance(public, (tuple, list, set, frozenset)) and privacy in public:
            return True

    private = getattr(getattr(scene, "Privacy", None), "VIEW_PRIVATE", None)
    if privacy != private:
        return False
    if staff:
        return True
    filter_invites = getattr(getattr(scene, "participants", None), "filter", None)
    if character is None or not callable(filter_invites):
        return False
    try:
        invites = filter_invites(character_id=character.pk, is_invited=True)
        exists = getattr(invites, "exists", None)
        return callable(exists) and exists() is True
    except (AttributeError, FieldError, TypeError):
        return False


def subject_value(
    kind,
    subject,
    character,
    *,
    account=None,
    staff=None,
    placeholders=False,
    legacy_web=False,
    board_viewer=None,
):
    """Return the safely projected subject for this viewer, or None."""
    if kind == Kind.SCENE:
        return subject if _can_view_scene(subject, character, staff=staff) else None
    if kind == Kind.POST:
        if subject.is_archived and not legacy_web:
            return None
        from evennia_boards.presentation import PolicyContext

        safe = PolicyContext(board_viewer or account or character, staff=staff).project_many(
            [subject], persist_hidden=False
        )[subject.pk]
        if safe is None or (safe.is_placeholder and not placeholders):
            return None
        return safe
    if kind == Kind.EVENT:
        return None if subject.is_cancelled else subject
    if kind == Kind.LORE:
        from evennia_lore.commands import is_staff

        if (
            subject.is_archived
            or subject.status != subject.Status.PUBLISHED
            or not (subject.is_accessible_to(character) or is_staff(character))
        ):
            return None
        return subject
    return None


def activity_subject_key(item):
    return item.kind, item.plot_id, item.thread_id, item.subject_id, item.subject_app


def load_activity_subjects(items, using=None):
    """Batch-read canonical bridge rows and partner subjects for activity witnesses."""
    items = tuple(items)
    using = using or next((item._state.db for item in items if item._state.db), None)
    batches = {}
    objects = {}
    for item in items:
        if item.kind in (*_LINKS, Kind.LORE):
            batches.setdefault((item.kind, bool(item.thread_id)), []).append(item)
    for (kind, scoped), batch in batches.items():
        if kind == Kind.LORE:
            bridge = _model("LORE", "StoryLoreLink" if scoped else "PlotLoreLink")
            if bridge is None:
                continue
            links = (
                bridge.objects.using(using)
                .select_related("entry")
                .in_bulk({item.subject_id for item in batch if item.subject_id})
            )
            for item in batch:
                link = links.get(item.subject_id)
                if link is None or bridge._meta.app_label != item.subject_app:
                    continue
                if scoped:
                    matches = (
                        link.plot_id == item.plot_id and link.story_thread_id == item.thread_id
                    )
                else:
                    matches = link.thread_id == item.plot_id
                if matches:
                    objects[activity_subject_key(item)] = link.entry
            continue
        legacy, story, field, name, partner = _LINKS[kind]
        model = _model(partner, name)
        if model is None:
            continue
        link_rows = (story.objects if scoped else legacy.objects).using(using)
        links = link_rows.in_bulk({item.subject_id for item in batch if item.subject_id})
        subjects = model.objects.using(using)
        if kind == Kind.POST:
            subjects = subjects.select_related("board", "author", "parent_post__author")
        subjects_by_id = subjects.in_bulk({getattr(link, field) for link in links.values()})
        for item in batch:
            link = links.get(item.subject_id)
            if link is None or item.subject_app:
                continue
            matches = (
                link.story_thread_id == item.thread_id if scoped else link.thread_id == item.plot_id
            )
            if matches and (subject := subjects_by_id.get(getattr(link, field))) is not None:
                objects[activity_subject_key(item)] = subject
    return objects


def activity_subject(item, character, *, account=None, subjects=None):
    if subjects is None:
        subjects = load_activity_subjects((item,))
    subject = subjects.get(activity_subject_key(item))
    if subject is None:
        return None
    # Fanout without resolved account ownership checks canonical board existence.
    # Each exact account runs its board policy separately before delivery.
    if item.kind == Kind.POST and account is None:
        return None if subject.is_archived else subject
    return subject_value(item.kind, subject, character, account=account)


def _initial_scope(plot, story_thread, linked_by):
    if plot.status == plot.Status.ARCHIVED:
        raise PermissionDenied("This plot is not accepting links.")
    scope = None
    if story_thread is not None:
        scope = (
            StoryThread.objects.using(plot._state.db).filter(pk=story_thread.pk, plot=plot).first()
        )
        if scope is None or not can_view_scope(plot, scope, linked_by):
            raise PermissionDenied("No such thread.")
    if story_thread is not None and plot.status != plot.Status.ACTIVE:
        raise PermissionDenied("This plot is not accepting links.")
    if linked_by is not None and not plot.can_link(linked_by):
        raise PermissionDenied("You don't have permission to link content to this plot.")
    return scope


def create_link(kind, subject, plot, linked_by, story_thread, *, legacy_create, flags, signal):
    """Create one canonical edge and stage its occurrence in the same transaction."""
    _, scoped_model, _, name, partner = _LINKS[kind]
    using = router.db_for_write(type(plot), instance=plot)

    def write(current):
        scope = _initial_scope(current, story_thread, linked_by)
        model = _model(partner, name)
        live = (
            model.objects.using(using).filter(pk=subject.pk).first()
            if model is not None and (enabled() or linked_by is not None or scope is not None)
            else None
        )
        if (linked_by is not None or scope is not None) and (
            live is None or subject_value(kind, live, linked_by) is None
        ):
            raise PermissionDenied("No accessible linked subject found.")
        value = live if live is not None else subject
        values = flags(value)
        if scope is None:
            if (
                kind in (Kind.SCENE, Kind.POST)
                and current.status == current.Status.ACTIVE
                and enabled()
                and live is not None
            ):
                with preserve_native_link(_LINKS[kind][0]):
                    link, created = legacy_create(current, value, values)
            else:
                link, created = legacy_create(current, value, values)
        else:
            link, created = scoped_model.create_link(scope, value.pk, linked_by=linked_by, **values)
        if created:
            # Every new link counts, including ones nobody is notified about.
            current.record_activity()
            if scope is None:
                signal(plot, subject)
            if enabled() and live is not None and current.status == current.Status.ACTIVE:
                # Board system authorship is explicitly attested by the canonical flag.
                if kind == Kind.POST:
                    authors = (
                        () if live.is_system_post and live.author_id is None else (live.author_id,)
                    )
                else:
                    authors = (live.creator_id,)
                stage(
                    occurrence(
                        kind, current, linked_by, thread=scope, subject_id=link.pk, authors=authors
                    )
                )
        return link, created

    if story_thread is None and kind in (Kind.SCENE, Kind.POST):
        with producer_unit(using):
            return with_plot_writer(plot.pk, write, using=using)
    return with_plot_writer(plot.pk, write, using=using)


def visible_scene_scopes(scene_ids, character):
    """Return story scopes with readable scenes and authorized plot access."""
    model = _model("SCENES", "Scene")
    if model is None:
        return []
    scenes = {
        scene.pk
        for scene in model.objects.filter(pk__in=scene_ids)
        if subject_value(Kind.SCENE, scene, character) is not None
    }
    scopes = StoryThread.objects.filter(scene_links__scene_id__in=scenes).select_related("plot")
    return [scope for scope in scopes.distinct() if can_view_scope(scope.plot, scope, character)]


def scoped_scene_plot_ids(scene_id, character):
    """Newer Scenes readers recognize scoped edges without exposing private plots."""
    return {
        scope.plot_id
        for scope in visible_scene_scopes((scene_id,), character)
        if scope.plot.privacy != "private"
    }


def _readable_links(plot, kind, character, *, staff=False):
    """The plot's links of one kind that this viewer may know of, by subject id.

    A whole-plot link wins over a scoped one. `staff` skips the plot and thread
    checks, for web staff without a character of their own.
    """
    if not staff and not plot.can_view(character):
        return {}
    whole, scoped, field, _, _ = _LINKS[kind]
    links = {getattr(link, field): link for link in whole.objects.filter(thread=plot)}
    for link in scoped.objects.filter(story_thread__plot=plot).select_related("story_thread__plot"):
        if staff or can_view_scope(plot, link.story_thread, character):
            links.setdefault(getattr(link, field), link)
    return links


def linked_subject_ids(plot, kind, character, *, staff=False):
    """Ids of the subjects linked to `plot`, or none without a plot or access to it.

    The caller still applies the subject's own visibility.
    """
    return [] if plot is None else list(_readable_links(plot, kind, character, staff=staff))


def project_links(
    plot,
    kind,
    character,
    *,
    account=None,
    staff=None,
    placeholders=False,
    board_viewer=None,
):
    """Deduplicate subjects visible through either whole-plot or scoped links."""
    _, _, _, name, partner = _LINKS[kind]
    model = _model(partner, name)
    if model is None:
        return []
    links = _readable_links(plot, kind, character)
    subject_rows = model.objects
    if kind == Kind.POST and placeholders:
        subject_rows = getattr(model, "all_objects", subject_rows)
    if kind == Kind.POST:
        subject_rows = subject_rows.select_related("board", "author", "parent_post__author")
    subjects = subject_rows.in_bulk(links)
    visible = []
    for pk, link in links.items():
        if pk not in subjects:
            continue
        value = subject_value(
            kind,
            subjects[pk],
            character,
            account=account,
            staff=staff,
            placeholders=placeholders,
            legacy_web=placeholders and not hasattr(link, "story_thread_id"),
            board_viewer=board_viewer,
        )
        if value is not None:
            visible.append((link, value))
    return visible


def create_lore_link(plot, story_thread, actor, create):
    """Optional Lore adapter. Lore owns validation and persistence of its entry."""

    def write(current):
        scope = _initial_scope(current, story_thread, actor)
        link, created = create(current, scope)
        if created:
            current.record_activity()
        if created and enabled():
            bridge = _model("LORE", "StoryLoreLink" if scope else "PlotLoreLink")
            if (
                bridge is not None
                and isinstance(link, bridge)
                and link.entry.status == link.entry.Status.PUBLISHED
                and not link.entry.is_archived
            ):
                stage(
                    occurrence(
                        Kind.LORE,
                        current,
                        actor,
                        thread=scope,
                        subject_id=link.pk,
                        subject_app=bridge._meta.app_label,
                        authors=(link.entry.author_id,),
                    )
                )
        return link, created

    return with_plot_writer(plot.pk, write)
