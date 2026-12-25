# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Shared bases for evennia_boards write views.

BoardsAuthoringMixin is for writing posts. BoardStaffMixin is for managing
boards, which needs staff but no character.

BoardsAuthoringMixin provides LoginRequiredMixin enforcement, cached character resolution, and
get_permission_target() / check_permission() hooks. Requires [web] extra.
"""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from evennia.objects.models import ObjectDB

from evennia_boards.permissions import is_staff_user, require_character


class BoardsAuthoringMixin(LoginRequiredMixin):
    """Mixin for all evennia_boards authoring (write) views.

    Combine with Django's ``FormView``, ``CreateView``, or ``UpdateView``.
    The permission gate runs in ``get()``/``post()`` *before* the parent
    view executes, so an unauthorised request never reaches ``form_valid``
    (and therefore never writes to the database).
    """

    login_url = "/accounts/login/"

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get_character(self) -> int:
        """Return the ObjectDB pk of the acting character (cached per request).

        Raises:
            PermissionDenied: if logged in but has no character.
        """
        if not hasattr(self, "_character_id"):
            self._character_id = require_character(self.request)
        return self._character_id

    def get_permission_target(self):
        """Return the object whose permissions should be checked.

        For create views this is typically the parent container (e.g. the
        board); for edit views it is the object being edited. Override in
        subclasses.
        """
        return None

    def check_permission(self, character_id, target):
        """Raise PermissionDenied if *character_id* may not act on *target*.

        The default implementation denies everything — subclasses MUST
        override this to declare their own access rules.

        Raises:
            PermissionDenied: always, in the base implementation.
        """
        raise PermissionDenied("This view has not declared its permission rules.")

    def get(self, request, *args, **kwargs):
        character_id = self.get_character()
        self.check_permission(character_id, self.get_permission_target())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        character_id = self.get_character()
        from evennia_links.communication import require_communication

        require_communication(ObjectDB.objects.get(pk=character_id), "board")
        self.check_permission(character_id, self.get_permission_target())
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        """Add ``acting_character``, which the form names beside its submit button."""
        context = super().get_context_data(**kwargs)
        context["acting_character"] = ObjectDB.objects.filter(pk=self.get_character()).first()
        return context


class BoardStaffMixin(LoginRequiredMixin):
    """Mixin for views that manage boards. Staff only; no character needed.

    Managing a board isn't posting on one, so a communication restriction
    doesn't apply either.
    """

    login_url = "/accounts/login/"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not is_staff_user(request):
            raise PermissionDenied("Only staff can manage boards.")
        response = super().dispatch(request, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response
