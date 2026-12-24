# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Forms for evennia_boards web views.

Requires the [web] extra (evennia-accessibility). Falls back to plain
Django forms when evennia-accessibility is not installed so that the
models are importable even without the [web] extra.
"""

from django import forms

try:
    from evennia_accessibility.forms import AccessibleForm as _BaseForm
    from evennia_accessibility.forms import AccessibleModelForm as _BaseModelForm
except ImportError:
    from django.forms import Form as _BaseForm
    from django.forms import ModelForm as _BaseModelForm

from evennia_boards.models import Board, Post
from evennia_boards.services import NAME_BLANK, NAME_LENGTH, NAME_TOO_LONG


class PostForm(_BaseModelForm):
    """Create a new board post or reply.

    parent_post (for replies) is set by the view from the URL kwargs, not
    by this form.
    """

    class Meta:
        model = Post
        fields = ["title", "content"]  # noqa: RUF012
        widgets = {  # noqa: RUF012
            "content": forms.Textarea(attrs={"rows": "10"}),
        }

    def clean_content(self):
        content = self.cleaned_data.get("content", "").strip()
        if not content:
            raise forms.ValidationError("Post content cannot be empty.")
        return content


class PostEditForm(PostForm):
    """Edit an existing board post.

    Identical field set to PostForm; kept separate for future extensibility.
    Requires ``instance=<post>`` to pre-populate on GET.
    """


class BoardForm(_BaseForm):
    """Create a board. ``evennia_boards.services`` checks and saves the values."""

    name = forms.CharField(
        max_length=NAME_LENGTH,
        error_messages={"required": NAME_BLANK, "max_length": NAME_TOO_LONG},
    )
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": "3"}))
    board_type = forms.ChoiceField(label="Type", choices=Board.BoardType.choices)
    is_read_only = forms.BooleanField(label="Only staff can post", required=False)
    position = forms.IntegerField(
        label="Number in +bb", required=False, help_text="Leave blank to put it last."
    )


class BoardEditForm(BoardForm):
    """Edit a board. ``changed_data`` compares with what the page showed.

    The hidden initial values keep an old page from putting back a value
    someone else has changed since.
    """

    position = forms.IntegerField(label="Number in +bb")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.show_hidden_initial = True
