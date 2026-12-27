# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
from django import forms
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.db import models, router
from django.utils.text import normalize_newlines

from evennia_links.topic_writers import TopicWriterAdmin
from evennia_plots.follows import reconcile, reconcile_mutes
from evennia_plots.models import (
    ArcCurrencyPeriod,
    PlotArc,
    PlotBoardLink,
    PlotBonusCredit,
    PlotCalendarLink,
    PlotOwner,
    PlotParticipant,
    PlotTag,
    PlotThread,
    PlotUpdate,
    ScenePlotLink,
    StoryThread,
    StoryThreadAnswerVersion,
    StoryThreadInterest,
    ThreadLink,
    with_plot_writer,
    with_plot_writers,
)


def _record_activity(obj, changed=None):
    """Record activity on the plot an admin write moved, by the same rules as play.

    Args:
        obj: The saved row.
        changed: Names of the changed fields, or None for a new row.
    """
    new = changed is None
    changed = set(changed or ())
    if isinstance(obj, PlotThread):
        plot, moved = obj, "status" in changed and obj.status == PlotThread.Status.ACTIVE
    elif isinstance(obj, StoryThread):
        live = (StoryThread.Status.OPEN, StoryThread.Status.RESOLVED, StoryThread.Status.DROPPED)
        plot, moved = obj.plot, new or ("status" in changed and obj.status in live)
    elif isinstance(obj, PlotUpdate):
        plot, moved = obj.thread, new or changed & {"content", "update_type", "thread"}
    elif isinstance(obj, (ScenePlotLink, PlotCalendarLink, PlotBoardLink)):
        plot, moved = obj.thread, new or changed & set(obj.link_fields)
    else:
        return
    if moved and plot is not None:
        plot.record_activity()


class PlotActivityAdmin:
    """Record plot activity for rows saved in a form or its inlines."""

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        _record_activity(obj, form.changed_data if change else None)

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        for obj in formset.new_objects:
            _record_activity(obj)
        for obj, changed in formset.changed_objects:
            _record_activity(obj, changed)


class UpdateTextField(forms.CharField):
    """Update text whose line endings don't count as a change, as in PlotUpdate.edit()."""

    def to_python(self, value):
        return normalize_newlines(super().to_python(value))

    def has_changed(self, initial, data):
        return super().has_changed(self.to_python(initial), data)


UPDATE_TEXT = {models.TextField: {"form_class": UpdateTextField}}


class PlotOwnerInline(admin.TabularInline):
    model = PlotOwner
    extra = 0
    readonly_fields = ["added_by_name", "added_at"]  # noqa: RUF012
    fields = ["character", "character_name", "added_by_name", "added_at"]  # noqa: RUF012
    raw_id_fields = ["character"]  # noqa: RUF012


class StoryThreadInline(admin.TabularInline):
    """Threads on the plot page; sealed answers are edited on the thread's own page."""

    model = StoryThread
    fk_name = "plot"
    extra = 0
    show_change_link = True
    readonly_fields = ["number", "created_by_name"]  # noqa: RUF012
    fields = ["number", "title", "status", "is_held", "created_by_name"]  # noqa: RUF012


class PlotUpdateInline(admin.TabularInline):
    model = PlotUpdate
    extra = 0
    formfield_overrides = UPDATE_TEXT
    readonly_fields = ["block_number", "author_name", "created_at", "edited_at"]  # noqa: RUF012
    fields = ["block_number", "update_type", "content", "author_name", "created_at", "edited_at"]  # noqa: RUF012


class PlotParticipantInline(admin.TabularInline):
    model = PlotParticipant
    extra = 0
    readonly_fields = ["joined_at"]  # noqa: RUF012
    fields = ["character_name", "is_active", "joined_at"]  # noqa: RUF012


class ThreadLinkInline(admin.TabularInline):
    model = ThreadLink
    fk_name = "from_thread"
    extra = 0
    readonly_fields = ["created_at"]  # noqa: RUF012
    fields = ["to_thread", "link_type", "is_accepted", "created_by_name", "created_at"]  # noqa: RUF012


class ScenePlotLinkInline(admin.TabularInline):
    model = ScenePlotLink
    extra = 0
    readonly_fields = ["scene_id", "created_by_name", "created_at"]  # noqa: RUF012
    fields = ["scene_id", "created_by_name", "created_at"]  # noqa: RUF012


class PlotCalendarLinkInline(admin.TabularInline):
    model = PlotCalendarLink
    extra = 0
    readonly_fields = ["event_id", "advance_notice_met", "created_by_name", "created_at"]  # noqa: RUF012
    fields = ["event_id", "advance_notice_met", "created_by_name", "created_at"]  # noqa: RUF012


class PlotBoardLinkInline(admin.TabularInline):
    model = PlotBoardLink
    extra = 0
    readonly_fields = ["post_id", "is_ic_post", "created_by_name", "created_at"]  # noqa: RUF012
    fields = ["post_id", "is_ic_post", "created_by_name", "created_at"]  # noqa: RUF012


@admin.register(PlotTag)
class PlotTagAdmin(TopicWriterAdmin, admin.ModelAdmin):
    list_display = ["name", "is_major", "created_by_name", "created_at"]  # noqa: RUF012
    list_filter = ["is_major"]  # noqa: RUF012
    search_fields = ["name"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012


class PlotWriterAdmin(admin.ModelAdmin):
    """Reserve the parent before Django reads the model or any inline forms."""

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        render = super().changeform_view
        if request.method != "POST" or object_id is None:
            return render(request, object_id, form_url, extra_context)
        obj = self.get_object(request, unquote(object_id))
        if obj is None:
            return render(request, object_id, form_url, extra_context)
        plot_id = obj.pk if isinstance(obj, PlotThread) else obj.plot_id
        using = router.db_for_write(PlotThread, instance=obj)

        def write(plot):
            request._plots_locked_plot_id = plot.pk
            response = render(request, object_id, form_url, extra_context)
            final_plot = PlotThread.objects.using(using).get(pk=plot.pk)
            reconcile(
                final_plot,
                using=using,
                include_mutes=getattr(request, "_plots_mute_save_validated", False),
            )
            return response

        return with_plot_writer(plot_id, write, using=using)

    def save_model(self, request, obj, form, change):
        """Prune stale mutes only after all admin forms validated, before a grant."""
        plot_id = getattr(request, "_plots_locked_plot_id", None)
        if plot_id is not None:
            using = router.db_for_write(PlotThread, instance=obj)
            plot = PlotThread.objects.using(using).get(pk=plot_id)
            reconcile_mutes(plot, using=using)
            request._plots_mute_save_validated = True
        super().save_model(request, obj, form, change)


class PlotRowAdmin(admin.ModelAdmin):
    """Lock the plots a row belongs to before Django reads or writes the row.

    Play locks the plot first, so saving in the other order could deadlock. Both
    plots are locked when a row moves. A row with no plot takes no lock.
    """

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        render = super().changeform_view
        if request.method != "POST":
            return render(request, object_id, form_url, extra_context)
        using = router.db_for_write(PlotThread)
        plot_ids = set()
        posted = request.POST.get("thread", "")
        if posted.isdecimal() and PlotThread.objects.using(using).filter(pk=posted).exists():
            plot_ids.add(int(posted))
        obj = self.get_object(request, unquote(object_id)) if object_id is not None else None
        if obj is not None and obj.thread_id is not None:
            plot_ids.add(obj.thread_id)
        if not plot_ids:
            return render(request, object_id, form_url, extra_context)
        return with_plot_writers(
            plot_ids,
            lambda plots: render(request, object_id, form_url, extra_context),
            using=using,
        )


@admin.register(PlotThread)
class PlotThreadAdmin(PlotActivityAdmin, TopicWriterAdmin, PlotWriterAdmin):
    list_display = [  # noqa: RUF012
        "plot_number",
        "name",
        "status",
        "privacy",
        "creator_name",
        "arc",
        "bonus_xp_computed",
        "bonus_xp_awarded",
        "created_at",
    ]
    list_filter = ["status", "privacy", "contribution_policy", "bonus_xp_awarded"]  # noqa: RUF012
    search_fields = ["name", "creator_name"]  # noqa: RUF012
    readonly_fields = [  # noqa: RUF012
        "plot_number",
        "story_so_far",  # evennia_plots.story writes it, with its history and checks
        "created_at",
        "last_activity_at",
        "concluded_at",
        "archived_at",
    ]
    filter_horizontal = ["tags", "invited_characters"]  # noqa: RUF012
    inlines = [  # noqa: RUF012
        PlotOwnerInline,
        StoryThreadInline,
        PlotUpdateInline,
        PlotParticipantInline,
        ThreadLinkInline,
        ScenePlotLinkInline,
        PlotCalendarLinkInline,
        PlotBoardLinkInline,
    ]
    ordering = ["-created_at"]  # noqa: RUF012


@admin.register(PlotArc)
class PlotArcAdmin(admin.ModelAdmin):
    list_display = ["arc_number", "name", "status", "creator_name", "created_at"]  # noqa: RUF012
    list_filter = ["status"]  # noqa: RUF012
    search_fields = ["name", "creator_name"]  # noqa: RUF012
    readonly_fields = ["arc_number", "created_at", "concluded_at"]  # noqa: RUF012
    filter_horizontal = ["tags"]  # noqa: RUF012
    inlines = [PlotUpdateInline]  # noqa: RUF012
    ordering = ["-created_at"]  # noqa: RUF012


@admin.register(ArcCurrencyPeriod)
class ArcCurrencyPeriodAdmin(admin.ModelAdmin):
    """A record of which arc was current when. Written by PlotArc, never by hand."""

    list_display = ["arc", "arc_type", "started_at", "ended_at"]  # noqa: RUF012
    list_filter = ["arc_type"]  # noqa: RUF012

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlotParticipant)
class PlotParticipantAdmin(admin.ModelAdmin):
    list_display = ["character_name", "thread", "is_active", "joined_at"]  # noqa: RUF012
    list_filter = ["is_active"]  # noqa: RUF012
    search_fields = ["character_name"]  # noqa: RUF012
    readonly_fields = ["joined_at"]  # noqa: RUF012


@admin.register(PlotUpdate)
class PlotUpdateAdmin(PlotActivityAdmin, PlotRowAdmin):
    formfield_overrides = UPDATE_TEXT
    list_display = ["block_number", "update_type", "author_name", "thread", "arc", "created_at"]  # noqa: RUF012
    list_filter = ["update_type"]  # noqa: RUF012
    search_fields = ["author_name", "content"]  # noqa: RUF012
    readonly_fields = ["block_number", "created_at", "edited_at"]  # noqa: RUF012


@admin.register(ThreadLink)
class ThreadLinkAdmin(admin.ModelAdmin):
    list_display = [  # noqa: RUF012
        "from_thread",
        "to_thread",
        "link_type",
        "is_accepted",
        "created_by_name",
        "created_at",
    ]
    list_filter = ["link_type", "is_accepted"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012


@admin.register(ScenePlotLink)
class ScenePlotLinkAdmin(PlotActivityAdmin, TopicWriterAdmin, PlotRowAdmin):
    list_display = ["scene_id", "thread", "created_by_name", "created_at"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012


@admin.register(PlotCalendarLink)
class PlotCalendarLinkAdmin(PlotActivityAdmin, PlotRowAdmin):
    list_display = ["thread", "event_id", "advance_notice_met", "created_at"]  # noqa: RUF012
    list_filter = ["advance_notice_met"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012


@admin.register(PlotBoardLink)
class PlotBoardLinkAdmin(PlotActivityAdmin, TopicWriterAdmin, PlotRowAdmin):
    list_display = ["thread", "post_id", "is_ic_post", "created_by_name", "created_at"]  # noqa: RUF012
    list_filter = ["is_ic_post"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012


class StoryThreadAnswerVersionInline(admin.TabularInline):
    model = StoryThreadAnswerVersion
    extra = 0
    can_delete = False
    readonly_fields = ["version_number", "content", "editor_name", "created_at"]  # noqa: RUF012
    fields = ["version_number", "content", "editor_name", "created_at"]  # noqa: RUF012


class StoryThreadInterestInline(admin.TabularInline):
    model = StoryThreadInterest
    extra = 0
    readonly_fields = ["character_name", "created_at"]  # noqa: RUF012
    fields = ["character_name", "is_lead", "created_at"]  # noqa: RUF012


@admin.register(StoryThread)
class StoryThreadAdmin(PlotActivityAdmin, PlotWriterAdmin):
    """Threads. Staff may read sealed answers here, as in game and on the web."""

    list_display = ["__str__", "plot", "status", "is_held", "created_by_name", "updated_at"]  # noqa: RUF012
    list_filter = ["status", "is_held", "sealed_answer_revealed"]  # noqa: RUF012
    search_fields = ["title", "plot__name"]  # noqa: RUF012
    readonly_fields = ["plot", "number", "sealed_at", "created_at", "updated_at"]  # noqa: RUF012
    inlines = [StoryThreadInterestInline, StoryThreadAnswerVersionInline]  # noqa: RUF012


@admin.register(PlotBonusCredit)
class PlotBonusCreditAdmin(admin.ModelAdmin):
    list_display = ["thread", "character_id", "character_name", "created_at"]  # noqa: RUF012
    search_fields = ["character_name"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012
