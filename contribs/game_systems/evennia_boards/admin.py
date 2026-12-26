# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
from django import forms
from django.contrib import admin

from evennia_boards.models import Board, Post, PostCalendarLink, PostVersion, Subscription
from evennia_boards.services import (
    NAME_BLANK,
    NAME_TOO_LONG,
    BoardError,
    board_position,
    create_board,
    update_board,
    validate,
)
from evennia_links.topic_writers import TopicWriterAdmin


class BoardAdminForm(forms.ModelForm):
    """Edit a board through ``evennia_boards.services``, like ``+bb`` and the website."""

    class Meta:
        model = Board
        fields = ["name", "description", "board_type", "order", "is_read_only"]  # noqa: RUF012
        labels = {"order": "Number in +bb"}  # noqa: RUF012
        help_texts = {  # noqa: RUF012
            "board_type": (
                "Set this when adding a board. To change it later, use +bb/type or "
                "Edit board on the website."
            ),
            "order": "Moving a board renumbers the others.",
        }
        error_messages = {  # noqa: RUF012
            "name": {"required": NAME_BLANK, "max_length": NAME_TOO_LONG},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Someone with only view permission gets a form with no fields.
        for field in self.fields.values():
            field.show_hidden_initial = True
        if "order" in self.fields:
            adding = self.instance._state.adding
            self.fields["order"].required = not adding
            self.initial["order"] = (
                Board.objects.count() + 1 if adding else board_position(self.instance)
            )

    def clean(self):
        cleaned = super().clean()
        adding = self.instance._state.adding
        # A new board takes every value, as an add link can fill some in. Its
        # number counts only when changed, so it otherwise goes last.
        fields = [
            field
            for field in self.fields
            if field in self.changed_data or (adding and field != "order")
        ]
        # A field with its own error is not cleaned.
        self.board_values = {
            {"order": "position"}.get(field, field): cleaned[field]
            for field in fields
            if field in cleaned
        }
        if adding and "name" not in self.board_values:
            return cleaned
        try:
            validate(None if adding else self.instance, self.board_values)
        except BoardError as error:
            self.add_error("order" if error.field == "position" else error.field, str(error))
        return cleaned


@admin.register(Board)
class BoardAdmin(admin.ModelAdmin):
    form = BoardAdminForm
    list_display = [  # noqa: RUF012
        "pk",
        "name",
        "board_type",
        "number",
        "is_read_only",
        "is_archived",
        "created_at",
    ]
    list_filter = ["board_type", "is_read_only", "is_archived"]  # noqa: RUF012
    search_fields = ["name", "description"]  # noqa: RUF012
    ordering = ["order", "name"]  # noqa: RUF012

    @admin.display(description="Number in +bb")
    def number(self, obj):
        return board_position(obj)

    def has_change_permission(self, request, obj=None):
        """An archived board opens read-only. Restore it with ``+bb`` or on the website."""
        return super().has_change_permission(request, obj) and not (obj and obj.is_archived)

    def get_readonly_fields(self, request, obj=None):
        """Leave type changes to the places that confirm them."""
        fields = super().get_readonly_fields(request, obj)
        if not obj:
            return fields
        if obj.is_archived:
            fields = [*fields, "archived_at", "archived_by_name"]
        return [*fields, "board_type"]

    def get_fields(self, request, obj=None):
        """Leave out an archived board's order, which isn't a number in ``+bb``."""
        fields = super().get_fields(request, obj)
        if obj and obj.is_archived:
            return [field for field in fields if field != "order"]
        return fields

    def save_model(self, request, obj, form, change):
        """Save through the service. The admin's transaction still holds clean()'s locks."""
        if change:
            update_board(obj, form.board_values)
        else:
            obj.pk = create_board(**form.board_values).pk
            obj._state.adding = False
        obj.refresh_from_db()


@admin.register(Post)
class PostAdmin(TopicWriterAdmin, admin.ModelAdmin):
    list_display = [  # noqa: RUF012
        "pk",
        "board",
        "post_number",
        "title",
        "author_name",
        "xp_flagged",
        "created_at",
        "is_archived",
    ]
    list_filter = ["board", "is_archived", "xp_flagged"]  # noqa: RUF012
    search_fields = ["title", "author_name", "content"]  # noqa: RUF012
    readonly_fields = ["post_number", "created_at", "updated_at"]  # noqa: RUF012
    raw_id_fields = ["author", "parent_post"]  # noqa: RUF012

    def get_readonly_fields(self, request, obj=None):
        """On an archived board, allow only archiving a post and clearing an XP flag."""
        fields = super().get_readonly_fields(request, obj)
        if not obj or not obj.board.is_archived:
            return fields
        still_open = {"is_archived", "xp_flagged", "xp_flag_reason", *fields}
        return [
            *fields,
            *(
                field.name
                for field in self.opts.fields
                if field.editable and not field.primary_key and field.name not in still_open
            ),
        ]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        """Offer only boards that are open to posts."""
        if db_field.name == "board":
            kwargs["queryset"] = Board.objects.all()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ["pk", "account", "board", "last_notified_at", "created_at"]  # noqa: RUF012
    list_filter = ["board"]  # noqa: RUF012
    search_fields = ["account__username"]  # noqa: RUF012
    raw_id_fields = ["account"]  # noqa: RUF012

    def get_form(self, request, obj=None, **kwargs):
        """Offer only boards in use for a new subscription. Old ones may stay as they are."""
        form = super().get_form(request, obj, **kwargs)
        if obj is None and "board" in form.base_fields:
            form.base_fields["board"].queryset = Board.objects.all()
        return form


@admin.register(PostVersion)
class PostVersionAdmin(admin.ModelAdmin):
    list_display = [  # noqa: RUF012
        "pk",
        "parent",
        "version_number",
        "editor_name",
        "is_rollback",
        "created_at",
    ]
    list_filter = ["is_rollback"]  # noqa: RUF012
    search_fields = ["editor_name"]  # noqa: RUF012
    raw_id_fields = ["parent", "editor"]  # noqa: RUF012
    readonly_fields = ["version_number", "created_at"]  # noqa: RUF012


@admin.register(PostCalendarLink)
class PostCalendarLinkAdmin(TopicWriterAdmin, admin.ModelAdmin):
    list_display = ["pk", "post", "event_id", "created_by_name", "created_at"]  # noqa: RUF012
    search_fields = ["created_by_name"]  # noqa: RUF012
    raw_id_fields = ["post", "created_by"]  # noqa: RUF012
    readonly_fields = ["created_at"]  # noqa: RUF012
