# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Major-tag topic evidence from publicly readable plots."""

from contextlib import contextmanager
from datetime import datetime
from typing import ClassVar

from evennia_links.notices import NoticeAction, RenderedNotice
from evennia_links.topic_providers import (
    LinkedTopicProvider,
    TagTopicProvider,
    partner_model,
    subject_authors,
)
from evennia_plots.models import PlotActivity, PlotBoardLink, PlotThread, ScenePlotLink


class PlotTopics(TagTopicProvider):
    major_filter: ClassVar = {"is_major": True}
    watched = ("privacy", "status")
    author_field = "creator"

    def items(self, using):
        if not storage_ready(using):
            return super().items(using).none()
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


@contextmanager
def _lock_bridge_parents(link, using):
    from evennia_plots.models import lock_plot_parents

    ids = {link.thread_id}
    if link.pk:
        old = (
            type(link)
            .objects.using(using)
            .filter(pk=link.pk)
            .values_list("thread_id", flat=True)
            .first()
        )
        ids.add(old)
    lock_plot_parents(ids - {None}, using)
    yield


def register():
    provider.register()
    LinkedTopicProvider(
        provider,
        ScenePlotLink,
        "thread_id",
        lambda: partner_model("PLOTS_SCENES_APP_LABEL", "evennia_scenes", "Scene"),
        "scene_id",
        visibility_relations=("participants",),
    ).register(bridge_guard=_lock_bridge_parents)
    LinkedTopicProvider(
        provider,
        PlotBoardLink,
        "thread_id",
        lambda: partner_model("PLOTS_BOARDS_APP_LABEL", "evennia_boards", "Post"),
        "post_id",
        visibility_relations=("board", "author", "parent_post"),
    ).register(bridge_guard=_lock_bridge_parents)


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
    link_source = next(candidate for candidate in provider.links if candidate.bridge is bridge)
    item = link_source.model._base_manager.using(using).get(pk=path.subject.pk)
    TopicLinkWitness.objects.using(using).create(
        activity=activity,
        bridge=path.provider,
        bridge_created_at=link.created_at,
        subject=path.subject.model,
        subject_id=path.subject.pk,
        subject_created_at=datetime.fromisoformat(path.subject.anchor),
        actor_ids={
            "activity": activity.actor_ids,
            "linker": link.created_by_id,
            "subject": list(subject_authors(item)),
        },
    )


def checked_link_subject(activity, using):
    from evennia_plots.models import TopicLinkWitness

    if not storage_ready(using):
        return "defer", None
    witness = TopicLinkWitness.objects.using(using).filter(activity=activity).first()
    if (
        witness is None
        or not isinstance(witness.actor_ids, dict)
        or witness.actor_ids.get("activity") != activity.actor_ids
    ):
        return "invalid", None
    for link_provider in provider.links:
        if link_provider.key != witness.bridge:
            continue
        subject = link_provider.subject_model()
        if not link_provider.available(using) or subject._meta.label_lower != witness.subject:
            return "defer", None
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
        if link is None or link.created_by_id != witness.actor_ids.get("linker"):
            return "invalid", None
        item = (
            subject._base_manager.using(using)
            .filter(pk=witness.subject_id, created_at=witness.subject_created_at)
            .first()
        )
        authors = subject_authors(item) if item else None
        if authors is not None and list(authors) == witness.actor_ids.get("subject"):
            return "visible", item
        return "invalid", None

    return "defer", None


def storage_ready(using):
    from evennia_links.topic_schema import topic_models_colocated, topic_schema_ready
    from evennia_plots.models import PlotNoticeReceipt, TopicLinkWitness

    models = PlotActivity, PlotNoticeReceipt, TopicLinkWitness
    return topic_models_colocated(using, PlotThread, *models) and topic_schema_ready(
        using,
        "evennia_plots",
        "0008_alter_plotnoticereceipt_state_topiclinkwitness",
        models,
    )
