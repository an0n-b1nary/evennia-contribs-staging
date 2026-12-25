# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Website URL patterns for evennia_xp.

Include at a path of your choice, without a namespace. The pages link to each
other by the bare names below::

    from django.urls import include, path
    urlpatterns += [path("xp/", include("evennia_xp.urls"))]

URL names: xp-summary, xp-character (staff only)
"""

from django.urls import path

from evennia_xp.views import XPCharacterView, XPSummaryView

urlpatterns = [
    path("", XPSummaryView.as_view(), name="xp-summary"),
    path("character/<int:character_id>/", XPCharacterView.as_view(), name="xp-character"),
]
