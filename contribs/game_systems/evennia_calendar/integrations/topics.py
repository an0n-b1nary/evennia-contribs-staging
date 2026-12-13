# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Canonical Calendar event topics."""

from django.conf import settings

from evennia_calendar.models import CalendarEvent, SceneCalendarLink
from evennia_links.notices import NoticeAction, RenderedNotice
from evennia_links.topic_providers import LinkedTopicProvider, TagTopicProvider, partner_model


class CalendarTopics(TagTopicProvider):
    watched = ("is_cancelled",)
    author_field = "creator"
    allow_automation = True

    def items(self, using):
        return super().items(using).filter(is_cancelled=False)

    def render_item(self, item, context):
        return RenderedNotice(item.title, (NoticeAction("Browse calendar", command="+calendar"),))


def register():
    provider = CalendarTopics(CalendarEvent)
    provider.register()
    LinkedTopicProvider(
        provider,
        SceneCalendarLink,
        "event_id",
        lambda: partner_model("CALENDAR_SCENES_APP_LABEL", "evennia_scenes", "Scene"),
        "scene_id",
        visibility_relations=("participants",),
    ).register()
    model = partner_model("CALENDAR_BOARDS_APP_LABEL", "evennia_boards", "PostCalendarLink")
    if model is not None:
        LinkedTopicProvider(
            provider,
            model,
            "event_id",
            lambda: partner_model("CALENDAR_BOARDS_APP_LABEL", "evennia_boards", "Post"),
            "post_id",
            visibility_relations=("board", "author", "parent_post"),
            enabled=lambda: (
                getattr(settings, "BOARDS_CALENDAR_APP_LABEL", None)
                == CalendarEvent._meta.app_label
            ),
        ).register()
