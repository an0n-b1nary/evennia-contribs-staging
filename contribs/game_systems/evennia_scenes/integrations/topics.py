# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Topic-linked scene visibility using the scene reader's policy."""

from evennia_links.notices import NoticeAction, RenderedNotice
from evennia_links.topic_writers import guard_save
from evennia_links.topics import subject_display, subject_transitions
from evennia_scenes.models import Scene, SceneParticipant
from evennia_scenes.permissions import can_view_scene


def render(sender, instance, context, **kwargs):
    from evennia_scenes.commands import _is_staff

    if can_view_scene(instance, context.character.pk, staff=_is_staff(context.character)):
        return RenderedNotice(
            instance.title,
            (NoticeAction("View scene", command=f"+scene/info {instance.scene_number}"),),
        )
    return None


def scene_paths(using, ids):
    return [
        path
        for _, paths in subject_transitions.send(sender=Scene, using=using, ids=ids)
        for path in paths
    ]


def participant_paths(using, ids):
    return scene_paths(
        using,
        SceneParticipant.objects.using(using).filter(pk__in=ids).values_list("scene_id", flat=True),
    )


def register():
    subject_display.connect(render, sender=Scene, dispatch_uid="topics.subject.scenes")
    guard_save(Scene, scene_paths, fields=("privacy", "is_archived"))
    guard_save(
        SceneParticipant,
        participant_paths,
        fields=("is_invited", "scene", "scene_id", "character", "character_id"),
    )
