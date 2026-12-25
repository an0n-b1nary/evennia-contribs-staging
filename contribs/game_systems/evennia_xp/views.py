# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Web views for XP: a balance, by-source breakdown, and paginated history.

XPSummaryView   — the visitor's own character. Login required. The account's
                  playable-character roster selects the identity; accounts
                  without a playable character receive an empty state. Staff
                  also get a character search here.
XPCharacterView — any one character, by id. Staff only (403 otherwise), using
                  the shared ``evennia_links.is_staff_user`` policy.
"""

from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.views.generic import ListView

from evennia_xp.history import (
    earned_by_source,
    find_subject,
    history_keys,
    load_entries,
    search_characters,
)
from evennia_xp.models import CharacterXP, XPLog
from evennia_xp.permissions import get_character_id, is_staff_user

try:
    from evennia_accessibility import uses_screenreader as _accessibility_sr
except ImportError:
    _accessibility_sr = None


class _XPPage(LoginRequiredMixin, ListView):
    """One character's balance, lifetime breakdown and paginated history.

    Subclasses say whose with ``_character_id`` (None for nobody) and
    ``_subject`` (its ``XPSubject``, or None).
    """

    template_name = "evennia_xp/xp_summary.html"
    context_object_name = "logs"
    paginate_by = 50

    def get_queryset(self):
        character_id = self._character_id()
        if not character_id:
            return XPLog.objects.none()
        return history_keys(character_id)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        character_id = self._character_id()
        subject = self._subject()
        xp_row = CharacterXP.objects.filter(character_id=character_id).first() or CharacterXP()

        # Screen-reader flag — passed to template for linear-list branch.
        sr = False
        if _accessibility_sr is not None:
            try:
                account = getattr(self.request.user, "account", None) or self.request.user
                sr = bool(_accessibility_sr(account))
            except Exception:
                pass

        # Arc banner via gating seam — shown when multiplier < 1.0.
        downtime_active = False
        xp_mult = Decimal("1.0")
        try:
            from evennia_xp.gating import resolve_xp_multiplier

            xp_mult = resolve_xp_multiplier("rp_session")
            downtime_active = xp_mult < Decimal("1.0")
        except Exception:
            pass

        context.update(
            {
                "page_title": "My XP",
                "character_id": character_id,
                "has_character": bool(character_id),
                "character_name": subject.name if subject else "",
                "logs": load_entries(context["logs"]),
                "balance": xp_row.current_balance,
                "total_earned": xp_row.total_earned,
                "total_spent": xp_row.total_spent,
                "last_payout_week": xp_row.last_payout_week,
                "by_source": earned_by_source(character_id),
                "screenreader_mode": sr,
                "downtime_active": downtime_active,
                "xp_mult": xp_mult,
            }
        )
        return context


class XPSummaryView(_XPPage):
    """The requesting character's own XP.

    Uses the account's persistent playable-character roster. Anonymous users
    are redirected by LoginRequiredMixin; authenticated accounts without a
    playable character receive an explanatory empty state.
    """

    login_url = "/accounts/login/"

    def _character_id(self):
        if not hasattr(self, "_resolved_character_id"):
            self._resolved_character_id = get_character_id(self.request.user)
        return self._resolved_character_id

    def _subject(self):
        character_id = self._character_id()
        return find_subject(character_id) if character_id else None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_staff"] = is_staff_user(self.request)
        if context["is_staff"]:
            # PostgreSQL rejects NUL bytes; 255 is the longest name an object can have.
            query = self.request.GET.get("character", "").replace("\x00", "").strip()[:255]
            context["search_query"] = query
            if query:
                context["search_results"], context["search_more"] = search_characters(query)
                context["extra_params"] = urlencode({"character": query})
        return context


class XPCharacterView(_XPPage):
    """One character's XP, for staff.

    Staff policy is checked before the id is looked up, so a player gets the
    same 403 whether or not the character exists. For staff, an id that is
    neither a character nor in the XP records is a 404.
    """

    def get(self, request, *args, **kwargs):
        if not is_staff_user(request):
            raise PermissionDenied
        self.subject = find_subject(kwargs["character_id"])
        if self.subject is None:
            raise Http404("No such character.")
        return super().get(request, *args, **kwargs)

    def _character_id(self):
        return self.subject.character_id

    def _subject(self):
        return self.subject

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"XP: {self.subject.name}"
        context["staff_view"] = True
        context["character_deleted"] = self.subject.deleted
        return context
