# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The admin site: Evennia's, with the index grouped by staff task.

The groups are the ``ADMIN_*`` tables in ``web/website/staff_dashboard.py``.
"""

from django.utils.text import slugify
from evennia.web.utils.adminsite import EvenniaAdminSite

from web.website import staff_dashboard


def group_app_list(app_list):
    """Regroup Django's list of apps by staff task.

    Args:
        app_list: The apps from ``get_app_list``, holding only the models this
            viewer may see.

    Returns:
        list: One dict per group with any models, in the shape of Django's app
            dicts plus ``collapsed``. ``app_url`` is empty: a group has no page.
    """
    remaining = {model["model"]._meta.label: model for app in app_list for model in app["models"]}

    def group(name, labels, collapsed=False):
        return {
            "name": name,
            "app_label": slugify(name),
            "app_url": "",
            "has_module_perms": True,
            "models": [remaining.pop(label) for label in labels if label in remaining],
            "collapsed": collapsed,
        }

    groups = [group(name, labels) for name, labels in staff_dashboard.ADMIN_GROUPS]
    groups.append(group("History and audit", staff_dashboard.ADMIN_HISTORY, collapsed=True))
    groups.append(group("Other", list(remaining)))
    return [entry for entry in groups if entry["models"]]


class SandboxAdminSite(EvenniaAdminSite):
    """Evennia's admin site, with the index and sidebar grouped by staff task."""

    def get_app_list(self, request, app_label=None):
        """Group the full list. One app's own page asks for its label and is left alone."""
        app_list = super().get_app_list(request, app_label)
        return app_list if app_label is not None else group_app_list(app_list)
