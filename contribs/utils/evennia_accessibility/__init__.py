# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Read mode, screen-reader helpers, accessible form bases, and MXP utilities for Evennia.

Public API:

    from evennia_accessibility import (
        uses_screenreader,
        plain_list,
        describe_icon,
        describe_priority,
        AccessibleForm,
        AccessibleModelForm,
        absolute_web_url,
        mxp_link,
    )

Commands (import explicitly — not re-exported, so importing the package
never pulls in Evennia's command machinery)::

    from evennia_accessibility.commands import CmdScreenreader

Typeclass mixins for ``+readmode`` (import explicitly, from typeclass modules)::

    from evennia_accessibility.typeclasses import ReadModeCharacterMixin, ReadModeRoomMixin

See `README.md` for installation, settings, and usage examples.
"""

from .accessibility import (
    describe_icon,
    describe_priority,
    mutes_ambient,
    plain_list,
    uses_screenreader,
)
from .forms import AccessibleForm, AccessibleModelForm
from .mxp import absolute_web_url, mxp_link

__version__ = "0.4.0"

__all__ = [
    "AccessibleForm",
    "AccessibleModelForm",
    "absolute_web_url",
    "describe_icon",
    "describe_priority",
    "mutes_ambient",
    "mxp_link",
    "plain_list",
    "uses_screenreader",
]
