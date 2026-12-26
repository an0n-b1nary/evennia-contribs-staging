# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Topic-linked Board post projection with the viewer's actual account."""

from evennia_boards.models import Board, Post
from evennia_boards.presentation import PolicyContext
from evennia_links.notices import NoticeAction, RenderedNotice
from evennia_links.topic_writers import guard_save
from evennia_links.topics import subject_display, subject_transitions


def render(sender, instance, context, **kwargs):
    # An archived board's alerts come back after a restore.
    if instance.is_archived or instance.board.is_archived:
        return None
    post = PolicyContext(context.account).project_many([instance], persist_hidden=False)[
        instance.pk
    ]
    if post is None or post.is_placeholder:
        return None
    board_name = post.board.name
    if (
        any(character.isdigit() for character in board_name)
        or "/" in board_name
        or "\\" in board_name
        or board_name != board_name.strip()
    ):
        board_ids = list(Board.objects.order_by("order", "name").values_list("pk", flat=True))
        try:
            board_selector = str(board_ids.index(post.board_id) + 1)
        except ValueError:
            board_selector = board_name
    else:
        board_selector = board_name
    return RenderedNotice(
        post.title,
        (
            NoticeAction(
                "Read post on board",
                command=f"+bb {board_selector}/{post.post_number}",
                route_name="evennia_boards:post-detail",
                route_args=(post.board_id, post.pk),
            ),
        ),
    )


def post_paths(using, ids):
    return [
        path
        for _, paths in subject_transitions.send(sender=Post, using=using, ids=ids)
        for path in paths
    ]


def register():
    subject_display.connect(render, sender=Post, dispatch_uid="topics.subject.boards")
    guard_save(Post, post_paths, fields=("is_archived", "board", "parent_post"))
