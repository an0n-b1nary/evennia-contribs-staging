# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Django AppConfig for evennia_posing.

The app owns the durable Place and PlaceSeat models. Optional partner imports
remain lazy in the command and recipient seams, so there is no startup wiring.
"""

from django.apps import AppConfig


class EvenniaPosingConfig(AppConfig):
    """AppConfig for the evennia_posing contrib."""

    name = "evennia_posing"
    default_auto_field = "django.db.models.BigAutoField"
