# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The admin app entry for ``INSTALLED_APPS``.

Django loads this before any models, so it must not import ``site.py``.
"""

from evennia.web.utils.adminsite import EvenniaAdminApp


class SandboxAdminApp(EvenniaAdminApp):
    """Evennia's admin app, using this game's admin site."""

    default_site = "web.admin.site.SandboxAdminSite"
