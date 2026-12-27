# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Website views for evennia_lore (requires [web] extra).

Views:
    LoreListView           — /lore/       paginated PUBLISHED entries + filters
    LoreDetailView         — /lore/<pk>/  full body or stub based on access
    LoreCompendiumView     — /lore/mine/  character's acquired entries
    LoreApprovalQueueView  — /lore/queue/ publication and affirmation review (staff only)
    LoreCreateView         — /lore/new/   submit new entry
    LoreEditView           — /lore/<pk>/edit/   edit body/title/summary/privacy
    LoreVersionHistoryView — /lore/<pk>/history/  list LoreVersion snapshots
    LoreVersionDiffView    — /lore/<pk>/diff/<v>/  unified diff
    LoreLeanView           — /lore/lean/  set/clear +investigate lean
    LoreApproveView        — /lore/<pk>/approve/  POST; staff only
    LoreRejectView         — /lore/<pk>/reject/   POST; staff only
    LoreAffirmView         — /lore/<pk>/affirm/   POST; author requests, staff affirm
    LoreDeclineView        — /lore/<pk>/decline/  POST; staff only, with a note

Wire into your URL config::

    from django.urls import include, path
    urlpatterns += [path("lore/", include("evennia_lore.urls"))]
"""

import difflib

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.generic import DetailView, FormView, ListView, TemplateView, View
from evennia.objects.models import ObjectDB

from evennia_links.web_paging import SITE_PAGE_SIZE, PagedListMixin
from evennia_lore import layers, queues
from evennia_lore.authoring import AuthoringMixin
from evennia_lore.forms import (
    LoreAffirmationDeclineForm,
    LoreEntryCreateForm,
    LoreEntryEditForm,
    LoreLeanForm,
)
from evennia_lore.layers import LoreLayerError
from evennia_lore.models import (
    LoreAcquisition,
    LoreEntry,
    LoreRegionLink,
    LoreTag,
    LoreVersion,
)
from evennia_lore.permissions import get_character_id, is_staff_user


class LoreListView(PagedListMixin, ListView):
    """Paginated list of PUBLISHED lore entries with tag/theme/region/search filters."""

    model = LoreEntry
    template_name = "evennia_lore/lore_list.html"
    context_object_name = "entries"
    paginate_by = SITE_PAGE_SIZE
    page_noun = "entries"

    def get_queryset(self):
        qs = (
            LoreEntry.objects.filter(
                status=LoreEntry.Status.PUBLISHED,
                is_archived=False,
            )
            .prefetch_related("tags")
            .order_by("-created_at")
        )

        tag = self.request.GET.get("tag", "").strip()
        if tag:
            qs = qs.filter(tags__name__iexact=tag).distinct()

        theme = self.request.GET.get("theme", "").strip()
        if theme:
            qs = qs.filter(tags__name__iexact=theme, tags__is_major=True).distinct()

        region = self.request.GET.get("region", "").strip()
        if region:
            from django.apps import apps as django_apps
            from django.conf import settings

            try:
                regions_label = getattr(settings, "LORE_REGIONS_APP_LABEL", "evennia_regions")
                Region = django_apps.get_model(regions_label, "Region")
                region_ids = Region.objects.filter(name__icontains=region).values_list(
                    "pk", flat=True
                )
                entry_ids = LoreRegionLink.objects.filter(region_id__in=region_ids).values_list(
                    "entry_id", flat=True
                )
                qs = qs.filter(pk__in=entry_ids).distinct()
            except Exception:
                pass

        search = self.request.GET.get("search", "").strip()
        if search:
            qs = qs.filter(Q(title__icontains=search) | Q(body__icontains=search)).distinct()

        kind = self.request.GET.get("kind", "").strip()
        if kind:
            qs = qs.filter(kind=kind)

        # Only the states everyone can see: a decline is the author's business.
        affirmation = self.request.GET.get("affirmation", "").strip()
        if affirmation in (LoreEntry.Affirmation.AFFIRMED, LoreEntry.Affirmation.REQUESTED):
            qs = qs.filter(affirmation=affirmation)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Lore Compendium"
        context["tag_filter"] = self.request.GET.get("tag", "")
        context["theme_filter"] = self.request.GET.get("theme", "")
        context["region_filter"] = self.request.GET.get("region", "")
        context["search_filter"] = self.request.GET.get("search", "")
        context["kind_filter"] = self.request.GET.get("kind", "")
        context["affirmation_filter"] = self.request.GET.get("affirmation", "")
        context["kind_choices"] = list(layers.kinds().items())
        context["all_major_tags"] = LoreTag.objects.filter(is_major=True).order_by("name")
        context["is_staff"] = is_staff_user(self.request)
        character_id = get_character_id(self.request.user)
        context["character_id"] = character_id
        if character_id:
            context["acquired_pks"] = set(
                LoreAcquisition.objects.filter(character_id=character_id).values_list(
                    "entry_id", flat=True
                )
            )
        else:
            context["acquired_pks"] = set()
        return context


class LoreDetailView(DetailView):
    """Detail view for a single lore entry."""

    model = LoreEntry
    template_name = "evennia_lore/lore_detail.html"
    context_object_name = "entry"

    def get_queryset(self):
        if is_staff_user(self.request):
            return LoreEntry.objects.all()
        return LoreEntry.objects.filter(status=LoreEntry.Status.PUBLISHED, is_archived=False)

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entry = self.object
        context["page_title"] = entry.title
        context["is_staff"] = is_staff_user(self.request)
        character_id = get_character_id(self.request.user)
        context["character_id"] = character_id

        character = None
        if character_id:
            character = ObjectDB.objects.filter(pk=character_id).first()
        context["is_accessible"] = is_staff_user(self.request) or entry.is_accessible_to(character)
        context["has_acquired"] = (
            LoreAcquisition.objects.filter(entry=entry, character_id=character_id).exists()
            if character_id
            else False
        )

        # Resolve scene/plot soft-refs into real objects for the template.
        from django.apps import apps as django_apps
        from django.conf import settings

        scene_ids = list(
            entry.scene_links.order_by("created_at").values_list("scene_id", flat=True)
        )
        linked_scenes = []
        try:
            scenes_label = getattr(settings, "LORE_SCENES_APP_LABEL", "evennia_scenes")
            Scene = django_apps.get_model(scenes_label, "Scene")
            scenes_by_id = {s.pk: s for s in Scene.all_objects.filter(pk__in=scene_ids)}
            linked_scenes = [scenes_by_id[sid] for sid in scene_ids if sid in scenes_by_id]
        except Exception:
            pass
        context["linked_scenes"] = linked_scenes

        from evennia_links.characters import web_character, web_roster
        from evennia_lore.plot_links import visible_parents

        viewer = web_character(self.request.user)
        if viewer not in web_roster(self.request.user):
            viewer = None
        context["linked_plots"] = (
            visible_parents(entry, viewer)
            if context["is_staff"] or entry.is_accessible_to(viewer)
            else []
        )

        region_ids = LoreRegionLink.objects.filter(entry=entry).values_list("region_id", flat=True)
        region_list = []
        try:
            regions_label = getattr(settings, "LORE_REGIONS_APP_LABEL", "evennia_regions")
            Region = django_apps.get_model(regions_label, "Region")
            region_list = list(Region.objects.filter(pk__in=list(region_ids)).order_by("name"))
        except Exception:
            pass
        context["region_list"] = region_list
        context["versions"] = entry.versions.order_by("-version_number")[:5]

        # The two layers and affirmation. A decline shows only to the author and staff.
        staff = context["is_staff"]
        is_author = bool(character_id and entry.author_id == character_id)
        published = entry.status == LoreEntry.Status.PUBLISHED
        context["is_author"] = is_author
        context["show_decline"] = staff or is_author
        context["show_history"] = staff or is_author
        context["affirmation_label"] = entry.affirmation_label(show_decline=staff or is_author)
        context["accuracy_label"] = layers.accuracy_label(entry.accuracy)
        context["can_request_affirmation"] = (
            published
            and is_author
            and not staff
            and (
                entry.affirmation in (LoreEntry.Affirmation.NONE, LoreEntry.Affirmation.DECLINED)
                or entry.edited_since_affirmation
            )
        )
        context["can_review_affirmation"] = published and staff
        if staff:
            context["decline_form"] = LoreAffirmationDeclineForm()
        affirmed_body_version = None
        if staff and entry.edited_since_affirmation and entry.affirmed_version is not None:
            candidate = entry.affirmed_version + 1
            if entry.versions.filter(version_number=candidate).exists():
                affirmed_body_version = candidate
        context["affirmed_body_version"] = affirmed_body_version
        return context


class LoreCompendiumView(LoginRequiredMixin, PagedListMixin, ListView):
    """The requesting character's acquired lore entries (/lore/mine/)."""

    template_name = "evennia_lore/lore_compendium.html"
    context_object_name = "acquisitions"
    paginate_by = SITE_PAGE_SIZE
    page_noun = "entries"
    login_url = "/accounts/login/"

    def get_queryset(self):
        character_id = get_character_id(self.request.user)
        if not character_id:
            return LoreAcquisition.objects.none()
        return (
            LoreAcquisition.objects.filter(character_id=character_id, entry__is_archived=False)
            .select_related("entry")
            .order_by("-acquired_at")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "My Lore Compendium"
        context["character_id"] = get_character_id(self.request.user)
        return context


class LoreApprovalQueueView(LoginRequiredMixin, ListView):
    """Affirmation requests and, when required, publication approvals. Staff only."""

    template_name = "evennia_lore/lore_queue.html"
    context_object_name = "entries"
    login_url = "/accounts/login/"

    def get_queryset(self):
        if not is_staff_user(self.request):
            raise PermissionDenied
        return queues.review_submissions()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Lore Review"
        context["approval_required"] = getattr(settings, "LORE_REQUIRE_APPROVAL", False)
        context["is_staff"] = True
        context["affirmation_requests"] = queues.affirmation_requests()
        return context


class LoreCreateView(AuthoringMixin, FormView):
    """Submit a new lore entry. Any logged-in puppeted character may create."""

    form_class = LoreEntryCreateForm
    template_name = "evennia_lore/lore_form.html"

    def check_permission(self, character_id, target):
        pass

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Submit Lore Entry"
        context["form_action"] = reverse("lore-create")
        context["is_edit"] = False
        return context

    def form_valid(self, form):
        character_id = self.get_character()
        character = get_object_or_404(ObjectDB, pk=character_id)
        entry = LoreEntry.create_entry(
            title=form.cleaned_data["title"],
            author=character,
            body=form.cleaned_data.get("body", ""),
            summary=form.cleaned_data.get("summary", ""),
            privacy=form.cleaned_data.get("privacy", LoreEntry.Privacy.PUBLIC),
            kind=form.cleaned_data["kind"],
            accuracy=form.cleaned_data["accuracy"],
            ooc_notes=form.cleaned_data.get("ooc_notes", ""),
        )
        return HttpResponseRedirect(reverse("lore-detail", kwargs={"pk": entry.pk}))

    def form_invalid(self, form):
        return self.render_to_response(self.get_context_data(form=form))


class LoreEditView(AuthoringMixin, FormView):
    """Edit an existing lore entry. Permission: author or staff."""

    form_class = LoreEntryEditForm
    template_name = "evennia_lore/lore_form.html"

    def _get_entry(self):
        if not hasattr(self, "_entry"):
            self._entry = get_object_or_404(LoreEntry, pk=self.kwargs["pk"])
        return self._entry

    def get_permission_target(self):
        return self._get_entry()

    def check_permission(self, character_id, target):
        entry = target
        if is_staff_user(self.request):
            return
        if entry.author_id and entry.author_id == character_id:
            return
        raise PermissionDenied

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["instance"] = self._get_entry()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entry = self._get_entry()
        context["page_title"] = f"Edit: {entry.title}"
        context["entry"] = entry
        context["form_action"] = reverse("lore-edit", kwargs={"pk": entry.pk})
        context["is_edit"] = True
        return context

    def form_valid(self, form):
        from django.utils import timezone

        character_id = self.get_character()
        character = get_object_or_404(ObjectDB, pk=character_id)
        entry = self._get_entry()
        old_body = LoreEntry.objects.values_list("body", flat=True).get(pk=entry.pk)
        LoreVersion.create_version(parent=entry, content=old_body, editor=character)
        entry.body = form.cleaned_data["body"]
        entry.title = form.cleaned_data["title"]
        entry.summary = form.cleaned_data.get("summary", entry.summary)
        entry.privacy = form.cleaned_data.get("privacy", entry.privacy)
        entry.kind = form.cleaned_data["kind"]
        entry.accuracy = form.cleaned_data["accuracy"]
        entry.ooc_notes = form.cleaned_data.get("ooc_notes", "")
        entry.updated_at = timezone.now()
        entry.save(
            update_fields=[
                "body",
                "title",
                "summary",
                "privacy",
                "kind",
                "accuracy",
                "ooc_notes",
                "updated_at",
            ]
        )
        return HttpResponseRedirect(reverse("lore-detail", kwargs={"pk": entry.pk}))

    def form_invalid(self, form):
        return self.render_to_response(self.get_context_data(form=form))


class _EntryHistoryMixin:
    """Look up an entry whose past text the visitor may read, or raise 404.

    Versions don't record the entry's privacy or status when they were saved, so
    a public entry's history can hold text from when it was restricted or a
    draft. Only its author and staff read it, however public it is now.
    """

    def _get_entry(self):
        if not hasattr(self, "_entry"):
            entry = get_object_or_404(LoreEntry, pk=self.kwargs["pk"])
            if not is_staff_user(self.request):
                character_id = get_character_id(self.request.user)
                if not character_id or entry.author_id != character_id:
                    raise Http404
            self._entry = entry
        return self._entry

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class LoreVersionHistoryView(_EntryHistoryMixin, TemplateView):
    """List all version snapshots for a lore entry."""

    template_name = "evennia_lore/lore_history.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entry = self._get_entry()
        context["page_title"] = f"Edit History — {entry.title}"
        context["entry"] = entry
        context["versions"] = LoreVersion.objects.filter(parent=entry).order_by("-version_number")
        return context


class LoreVersionDiffView(_EntryHistoryMixin, TemplateView):
    """Unified diff between a LoreVersion snapshot and the current body."""

    template_name = "evennia_lore/lore_diff.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        entry = self._get_entry()
        version = get_object_or_404(
            LoreVersion,
            parent=entry,
            version_number=self.kwargs["version_number"],
        )

        old_lines = version.content.splitlines(keepends=True)
        new_lines = entry.body.splitlines(keepends=True)
        raw_diff = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"v{version.version_number}",
                tofile="current",
            )
        )

        diff_lines = []
        for line in raw_diff:
            if line.startswith("+++") or line.startswith("---"):
                diff_lines.append(("evennia-lore-diff-header", line))
            elif line.startswith("@@"):
                diff_lines.append(("evennia-lore-diff-hunk", line))
            elif line.startswith("+"):
                diff_lines.append(("evennia-lore-diff-add", line))
            elif line.startswith("-"):
                diff_lines.append(("evennia-lore-diff-remove", line))
            else:
                diff_lines.append(("evennia-lore-diff-context", line))

        context["page_title"] = f"Diff v{version.version_number} — {entry.title}"
        context["entry"] = entry
        context["version"] = version
        context["diff_lines"] = diff_lines
        return context


class LoreLeanView(AuthoringMixin, FormView):
    """Set or clear the +investigate lean from the web (/lore/lean/)."""

    form_class = LoreLeanForm
    template_name = "evennia_lore/lore_lean_form.html"

    def check_permission(self, character_id, target):
        pass

    def get_initial(self):
        character_id = self.get_character()
        character = ObjectDB.objects.filter(pk=character_id).first()
        if character is None:
            return {}
        return {
            "lean_type": character.db.lore_lean_type or "",
            "lean_value": character.db.lore_lean_value or "",
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Set Investigation Lean"
        context["form_action"] = reverse("lore-lean")
        return context

    def form_valid(self, form):
        character_id = self.get_character()
        character = get_object_or_404(ObjectDB, pk=character_id)
        lean_type = form.cleaned_data.get("lean_type") or None
        lean_value = form.cleaned_data.get("lean_value") or None
        character.db.lore_lean_type = lean_type
        character.db.lore_lean_value = lean_value
        return HttpResponseRedirect(reverse("lore-lean"))

    def form_invalid(self, form):
        return self.render_to_response(self.get_context_data(form=form))


class LoreApproveView(LoginRequiredMixin, View):
    """POST-only: approve a SUBMITTED entry. Staff only."""

    login_url = "/accounts/login/"

    def post(self, request, pk):
        if not is_staff_user(request):
            raise PermissionDenied
        entry = get_object_or_404(LoreEntry, pk=pk)
        character_id = get_character_id(request.user)
        character = ObjectDB.objects.filter(pk=character_id).first() if character_id else None
        entry.publish(reviewed_by=character)
        return HttpResponseRedirect(reverse("lore-detail", kwargs={"pk": entry.pk}))


class LoreRejectView(LoginRequiredMixin, View):
    """POST-only: reject a SUBMITTED entry. Staff only."""

    login_url = "/accounts/login/"

    def post(self, request, pk):
        if not is_staff_user(request):
            raise PermissionDenied
        entry = get_object_or_404(LoreEntry, pk=pk)
        character_id = get_character_id(request.user)
        character = ObjectDB.objects.filter(pk=character_id).first() if character_id else None
        entry.reject(reviewed_by=character, editor=character)
        return HttpResponseRedirect(reverse("lore-queue"))


class LoreAffirmView(LoginRequiredMixin, View):
    """POST-only: the author asks for affirmation; staff affirm the entry as it stands."""

    login_url = "/accounts/login/"

    def post(self, request, pk):
        entry = get_object_or_404(LoreEntry, pk=pk)
        character_id = get_character_id(request.user)
        character = ObjectDB.objects.filter(pk=character_id).first() if character_id else None
        try:
            if is_staff_user(request):
                entry.affirm(affirmed_by=character)
                messages.success(
                    request, f"#{entry.entry_number} affirmed as it stands.", fail_silently=True
                )
            elif character is not None and entry.author_id == character.pk:
                entry.request_affirmation(requested_by=character)
                messages.success(
                    request,
                    "Affirmation requested. Staff will affirm it or reply.",
                    fail_silently=True,
                )
            else:
                raise PermissionDenied
        except LoreLayerError as err:
            messages.error(request, str(err), fail_silently=True)
        return HttpResponseRedirect(reverse("lore-detail", kwargs={"pk": entry.pk}))


class LoreDeclineView(LoginRequiredMixin, View):
    """POST-only: decline to affirm, with a note for the author. Staff only."""

    login_url = "/accounts/login/"

    def post(self, request, pk):
        if not is_staff_user(request):
            raise PermissionDenied
        entry = get_object_or_404(LoreEntry, pk=pk)
        form = LoreAffirmationDeclineForm(request.POST)
        if not form.is_valid():
            messages.error(request, "A decline needs a note to the author.", fail_silently=True)
            return HttpResponseRedirect(reverse("lore-detail", kwargs={"pk": entry.pk}))
        character_id = get_character_id(request.user)
        character = ObjectDB.objects.filter(pk=character_id).first() if character_id else None
        try:
            entry.decline(declined_by=character, note=form.cleaned_data["note"])
            messages.success(
                request,
                f"#{entry.entry_number} declined. Only its author sees it.",
                fail_silently=True,
            )
        except LoreLayerError as err:
            messages.error(request, str(err), fail_silently=True)
        return HttpResponseRedirect(reverse("lore-detail", kwargs={"pk": entry.pk}))
