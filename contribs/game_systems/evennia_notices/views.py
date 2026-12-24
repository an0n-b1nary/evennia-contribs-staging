# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Authenticated explicit-scope views; GET never acknowledges activity."""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from .context import from_web
from .following import (
    from_web as following_from_web,
)
from .following import (
    list_following,
)
from .following import (
    stop_following as stop_following_action,
)
from .forms import PreferenceForm
from .services import UnknownPreference, mutate, project, set_preference


def _page(request, template, **context):
    return TemplateResponse(request, f"evennia_notices/{template}.html", context)


@login_required
def inbox(request, history=False):
    """List only account and explicitly selected character projections."""
    context = from_web(request)
    cursor = request.GET.get("cursor")
    page = project(context, "history" if history else "unread", cursor=cursor)
    notices = page if history else [item for item in page if not item.outstanding]
    pending = [] if history else [item for item in page if item.outstanding]
    unread_count = decision_count = 0
    if not history:
        current = project(context, "unread", render=False, page_size=None, reconcile=False)
        unread_count = sum(item.unread for item in current if not item.outstanding)
        decision_count = sum(
            evaluation.outstanding for item in current for evaluation in item.evaluations
        )
    return _page(
        request,
        "list",
        notices=notices,
        pending=pending,
        next_cursor=getattr(page, "next_cursor", None),
        history=history,
        selected_character=context.character,
        unread_count=unread_count,
        decision_count=decision_count,
    )


@login_required
def detail(request, public_ref):
    """Display a safe detail without modifying read state."""
    context = from_web(request)
    item = next(iter(project(context, "all", public_ref=public_ref)), None)
    if item is None:
        raise Http404
    return _page(request, "detail", item=item)


@login_required
@require_POST
def change(request, public_ref, operation):
    """Recheck ownership, visibility and live outstanding state on every POST."""
    try:
        mutate(from_web(request), public_ref, operation)
    except ValueError as exc:
        raise Http404 from exc
    return redirect("evennia_notices:inbox")


@login_required
def preferences(request):
    """Edit the shared account preference using a closed validated form."""
    context = from_web(request)
    form = PreferenceForm(request.POST if request.method == "POST" else None, context=context)
    if request.method == "POST" and form.is_valid():
        source = form.cleaned_data["source"]
        try:
            set_preference(context, **form.cleaned_data)
        except UnknownPreference:
            # The source became unavailable after validation: refuse it like an unknown choice.
            form.add_error(
                "source",
                ValidationError(
                    form.fields["source"].error_messages["invalid_choice"],
                    code="invalid_choice",
                    params={"value": source},
                ),
            )
        else:
            return redirect("evennia_notices:preferences")
    return _page(request, "preferences", form=form)


class _Roster:
    """Small read-only iterable compatible with stock and reference menus."""

    def __init__(self, values):
        self.values = tuple(values)

    def __iter__(self):
        return iter(self.values)

    def __len__(self):
        return len(self.values)

    def __getitem__(self, index):
        return self.values[index]

    def all(self):
        return self


class _TemplateAccount:
    """Delegate account behavior while supplying the checked persisted roster."""

    def __init__(self, account, roster):
        self._account = account
        self.characters = _Roster(roster)

    def __getattr__(self, name):
        return getattr(self._account, name)


def _following_render_request(request, account, roster, character):
    """Mask untrusted puppet state only for template context processors."""
    import copy

    render_request = copy.copy(request)
    render_request.META = request.META
    render_request.session = dict(request.session)
    if character is None:
        render_request.session.pop("puppet", None)
    else:
        render_request.session["puppet"] = int(character.pk)
    facade = _TemplateAccount(account, roster)
    render_request.user = facade
    return render_request, facade


@login_required
def following(request):
    """Render the same exact account and selected-character overview as +following."""
    try:
        context, roster = following_from_web(request)
    except ValueError:
        return HttpResponse("Following is unavailable.", status=404)
    rows = list_following(context)
    render_request, facade = _following_render_request(
        request, context.account, roster, context.character
    )
    return TemplateResponse(
        render_request,
        "evennia_notices/following.html",
        {
            "account": facade,
            "puppet": context.character,
            "web_character": context.character,
            "web_roster": _Roster(roster),
            "selected_character": context.character,
            "following": rows,
        },
    )


@login_required
@require_POST
@csrf_protect
def stop_following(request):
    """Stop one posted reference; malformed and stale actions share one response."""
    try:
        context, _roster = following_from_web(request)
        stopped = stop_following_action(context, request.POST.get("reference", ""))
    except (ValueError, TypeError):
        stopped = False
    if stopped is None:
        return HttpResponse("The follow could not be stopped. Please try again.", status=503)
    if not stopped:
        return HttpResponse("That follow is no longer available.", status=404)
    return redirect("evennia_notices:following")
