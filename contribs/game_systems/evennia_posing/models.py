# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Durable room-local places and character membership."""

from django.db import models


class Place(models.Model):
    """A named, room-local spot characters can gather at."""

    room = models.ForeignKey(
        "objects.ObjectDB", on_delete=models.CASCADE, related_name="evennia_places"
    )
    # Casefold can expand a Unicode codepoint, so keep the indexed key wider
    # than the normalized display spelling.
    name = models.CharField(max_length=100)
    name_key = models.CharField(max_length=300)
    description = models.CharField(max_length=400, blank=True, default="")
    capacity = models.PositiveIntegerField(null=True, blank=True)
    show_murmur = models.BooleanField(default=False)

    class Meta:
        ordering = ["name_key", "pk"]  # noqa: RUF012
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(fields=["room", "name_key"], name="posing_place_room_name")
        ]

    def __str__(self):
        return f"{self.name} ({self.room_id})"


class PlaceSeat(models.Model):
    """One character's current membership in a Place."""

    place = models.ForeignKey(Place, on_delete=models.CASCADE, related_name="seats")
    character = models.OneToOneField(
        "objects.ObjectDB", on_delete=models.CASCADE, related_name="evennia_place_seat"
    )
    # A virtual NPC seat is tied to the controller that originated it. Full
    # puppets retain the generation but do not retain the controller here.
    virtual_controller = models.ForeignKey(
        "objects.ObjectDB",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    portrayal_epoch = models.PositiveBigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["place_id", "character_id"]  # noqa: RUF012

    def __str__(self):
        return f"{self.character_id} at {self.place}"
