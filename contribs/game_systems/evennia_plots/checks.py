# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""System checks for evennia_plots settings."""

from django.conf import settings
from django.core.checks import Warning


def check_quiet_setting(app_configs=None, **kwargs):
    """Warn when PLOTS_QUIET_AFTER_DAYS is unusable, which turns quiet plots off."""
    from .quiet import DEFAULT_DAYS, MAX_DAYS, valid_setting

    value = getattr(settings, "PLOTS_QUIET_AFTER_DAYS", DEFAULT_DAYS)
    if valid_setting(value):
        return []
    return [
        Warning(
            f"PLOTS_QUIET_AFTER_DAYS is {value!r}, so quiet plots are turned off.",
            hint=f"Use a whole number of days from 1 to {MAX_DAYS}, or None to turn them off.",
            id="evennia_plots.W001",
        )
    ]
