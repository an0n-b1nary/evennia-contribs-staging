# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Topic-linked Board post projection with the viewer's actual account."""

from evennia_boards.models import Post
from evennia_boards.presentation import PolicyContext
from evennia_links.notices import NoticeAction, RenderedNotice
from evennia_links.topic_writers import guard_save
from evennia_links.topics import subject_display, subject_transitions


def render(sender, instance, context, **kwargs):
    if instance.is_archived:
        return None
    post = PolicyContext(context.account).project_many([instance], persist_hidden=False)[
        instance.pk
    ]
    if post is None or post.is_placeholder:
        return None
    return RenderedNotice(post.title, (NoticeAction("Read board", command="+bb"),))


def post_paths(using, ids):
    return [
        path
        for _, paths in subject_transitions.send(sender=Post, using=using, ids=ids)
        for path in paths
    ]


def register():
    subject_display.connect(render, sender=Post, dispatch_uid="topics.subject.boards")
    guard_save(Post, post_paths, fields=("is_archived", "board", "parent_post"))
