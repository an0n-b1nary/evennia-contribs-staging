# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Major-tag topic evidence from publicly readable plots."""

from datetime import datetime
from typing import ClassVar

from evennia_links.notices import NoticeAction, RenderedNotice
from evennia_links.topic_providers import LinkedTopicProvider, TagTopicProvider, partner_model
from evennia_plots.models import PlotActivity, PlotBoardLink, PlotThread, ScenePlotLink


class PlotTopics(TagTopicProvider):
    major_filter: ClassVar = {"is_major": True}
    watched = ("privacy", "status")
    author_field = "creator"

    def items(self, using):
        return (
            super()
            .items(using)
            .exclude(privacy=PlotThread.Privacy.PRIVATE)
            .exclude(status=PlotThread.Status.ARCHIVED)
        )

    def render_item(self, item, context):
        return RenderedNotice(
            item.name, (NoticeAction("View plot", command=f"+plot #{item.plot_number}"),)
        )


provider = PlotTopics(PlotThread)


def register():
    provider.register()
    LinkedTopicProvider(
        provider,
        ScenePlotLink,
        "thread_id",
        lambda: partner_model("PLOTS_SCENES_APP_LABEL", "evennia_scenes", "Scene"),
        "scene_id",
    ).register()
    LinkedTopicProvider(
        provider,
        PlotBoardLink,
        "thread_id",
        lambda: partner_model("PLOTS_BOARDS_APP_LABEL", "evennia_boards", "Post"),
        "post_id",
    ).register()


def paths_for_activity(activity, using):
    if activity.thread_id or activity.kind not in (PlotActivity.Kind.SCENE, PlotActivity.Kind.POST):
        return ()
    bridge = ScenePlotLink if activity.kind == PlotActivity.Kind.SCENE else PlotBoardLink
    for provider_link in provider.links:
        if provider_link.bridge is bridge:
            return tuple(provider_link.capture_links(using, (activity.subject_id,)))
    return ()


def record_link_witness(activity, paths, using):
    from evennia_plots.models import TopicLinkWitness

    path = paths[0]
    bridge = ScenePlotLink if activity.kind == PlotActivity.Kind.SCENE else PlotBoardLink
    link = bridge.objects.using(using).get(pk=activity.subject_id)
    TopicLinkWitness.objects.using(using).create(
        activity=activity,
        bridge=path.provider,
        bridge_created_at=link.created_at,
        subject=path.subject.model,
        subject_id=path.subject.pk,
        subject_created_at=datetime.fromisoformat(path.subject.anchor),
        actor_ids=activity.actor_ids,
    )


def link_witness_matches(activity, using):
    from evennia_plots.models import TopicLinkWitness

    witness = TopicLinkWitness.objects.using(using).filter(activity=activity).first()
    if witness is None or witness.actor_ids != activity.actor_ids:
        return False
    for link_provider in provider.links:
        if link_provider.key != witness.bridge:
            continue
        subject = link_provider.subject_model()
        if subject is None or subject._meta.label_lower != witness.subject:
            return False
        link = (
            link_provider.bridge.objects.using(using)
            .filter(
                pk=activity.subject_id,
                created_at=witness.bridge_created_at,
                **{
                    link_provider.parent_field: activity.plot_id,
                    link_provider.subject_field: witness.subject_id,
                },
            )
            .first()
        )
        return bool(
            link
            and subject._default_manager.using(using)
            .filter(pk=witness.subject_id, created_at=witness.subject_created_at)
            .exists()
        )
    return False
