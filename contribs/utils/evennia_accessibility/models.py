# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Unread lines and follows for ``+readmode``.

Both belong to one account playing one character, so whoever plays that
character next sees neither. The rows hold private room text: they are kept out
of Django admin and of Attributes, which builders can examine.
"""

from typing import ClassVar

from django.conf import settings
from django.db import models


class ReadingQueue(models.Model):
    """One account's unread lines as one character."""

    account = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    character = models.ForeignKey("objects.ObjectDB", on_delete=models.CASCADE, related_name="+")
    # Lines lost to the size limit since the last read.
    dropped = models.PositiveIntegerField(default=0)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=("account", "character"), name="a11y_one_reading_queue")
        ]


class QueuedLine(models.Model):
    """One line exactly as it would have been shown. The pk is the reading order."""

    queue = models.ForeignKey(ReadingQueue, on_delete=models.CASCADE, related_name="lines")
    # Plain ids: the line outlives its room and its scene.
    room_ref = models.PositiveBigIntegerField(null=True)
    room_name = models.CharField(max_length=255, blank=True)
    scene_ref = models.PositiveBigIntegerField(null=True)
    text = models.TextField()
    options = models.JSONField(default=dict)

    class Meta:
        ordering: ClassVar = ["pk"]


class ReadingFollow(models.Model):
    """A character whose lines this account, as this character, reads at once."""

    account = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    character = models.ForeignKey("objects.ObjectDB", on_delete=models.CASCADE, related_name="+")
    target = models.ForeignKey("objects.ObjectDB", on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=("account", "character", "target"), name="a11y_one_reading_follow"
            )
        ]
