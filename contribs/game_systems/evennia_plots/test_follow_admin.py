# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Admin writes reconcile private subscriptions before access can be restored."""

from unittest.mock import patch

from django.contrib import admin
from django.forms.widgets import CheckboxInput, MultiWidget
from django.test import RequestFactory, override_settings
from django.urls import path
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaTest

from . import threads
from .follows import change_follow, change_mute
from .models import PlotActivity, PlotFollow, PlotThread, StoryThread, StoryThreadMute

urlpatterns = [path("admin/", admin.site.urls)]


def _form_values(form):
    data = {}
    for field in form:
        value = field.value()
        if value is None:
            continue
        widget = field.field.widget
        if isinstance(widget, MultiWidget):
            for index, part in enumerate(widget.decompress(value)):
                data[f"{field.html_name}_{index}"] = str(part) if part is not None else ""
        elif isinstance(widget, CheckboxInput):
            if value:
                data[field.html_name] = "on"
        else:
            data[field.html_name] = value
    return data


class AdminFormMixin:
    """Submit an admin change form with every current value plus some changes."""

    def setUp(self):
        super().setUp()
        self.account.is_staff = self.account.is_superuser = True
        self.account.save(update_fields=["is_staff", "is_superuser"])
        self.factory = RequestFactory()

    def _change(self, obj, changes):
        self._save(obj._meta.model, obj, changes)

    def _add(self, model, changes):
        self._save(model, None, changes)

    def _save(self, model, obj, changes):
        result = self._post(obj, changes, model)
        if result.status_code != 302:
            self.fail(
                str(result.context_data["adminform"].form.errors)
                + str(
                    [item.formset.errors for item in result.context_data["inline_admin_formsets"]]
                )
            )

    def _post(self, obj, changes, model=None):
        model = model or obj._meta.model
        view = admin.site._registry[model]
        object_id = str(obj.pk) if obj else None
        page = f"{object_id}/change" if obj else "add"
        uri = f"/admin/{model._meta.app_label}/{model._meta.model_name}/{page}/"
        request = self.factory.get(uri)
        request.user = self.account
        form = view.changeform_view(request, object_id).context_data
        data = _form_values(form["adminform"].form)
        for inline in form["inline_admin_formsets"]:
            formset = inline.formset
            data.update(_form_values(formset.management_form))
            for item in formset.forms:
                data.update(_form_values(item))
        data.update(changes)
        data["_save"] = "Save"
        request = self.factory.post(uri, data=data)
        request.user = self.account
        request._dont_enforce_csrf_checks = True
        with patch.object(view, "message_user"):
            return view.changeform_view(request, object_id)


@override_settings(ROOT_URLCONF=__name__)
class FollowAdminTests(AdminFormMixin, EvenniaTest):
    def test_admin_story_visibility_round_trip_prunes_lost_follows(self):
        plot = PlotThread.create_thread("Story administration", self.char1)
        plot.activate()
        thread = threads.add_thread(plot, self.char1, "Story to moderate")
        change_follow(plot, self.char1, thread)
        change_follow(plot, self.char2, thread)
        before = PlotActivity.objects.count()
        self._change(plot, {"story_threads-0-status": StoryThread.Status.DECLINED})
        self._change(plot, {"story_threads-0-status": StoryThread.Status.OPEN})
        subscriptions = PlotFollow.objects.filter(plot=plot, story_thread=thread)
        self.assertEqual(
            list(subscriptions.values_list("character_id", flat=True)), [self.char1.pk]
        )

        self._change(thread, {"created_by": self.char2.pk, "status": StoryThread.Status.DECLINED})
        thread.refresh_from_db()
        change_follow(plot, self.char2, thread)
        self._change(thread, {"created_by": self.char1.pk})
        self._change(thread, {"created_by": self.char2.pk})
        self.assertEqual(
            list(subscriptions.values_list("character_id", flat=True)), [self.char1.pk]
        )
        self.assertEqual(PlotActivity.objects.count(), before)

    def test_admin_owner_reassignment_prunes_former_private_owner(self):
        plot = PlotThread.create_thread("Owner administration", self.char1, privacy="private")
        plot.activate()
        replacement = create_object("evennia.DefaultCharacter", key="Replacement", nohome=True)
        threads.add_owner(plot, self.char1, self.char2)
        change_follow(plot, self.char2)
        before = PlotActivity.objects.count()
        self._change(
            plot, {"owners-1-character": replacement.pk, "owners-1-character_name": replacement.key}
        )
        self.assertFalse(plot.can_view(self.char2))
        self.assertTrue(plot.is_owner(replacement))
        self.assertFalse(PlotFollow.objects.filter(plot=plot).exists())
        self.assertEqual(PlotActivity.objects.count(), before)

    def test_admin_privacy_restore_prunes_a_stale_mute_before_access_returns(self):
        plot = PlotThread.create_thread("Mute administration", self.char1)
        plot.activate()
        story = threads.add_thread(plot, self.char1, "Muted story")
        change_follow(plot, self.char2)
        self.assertEqual(change_mute(plot, self.char2, story.number), "muted")
        PlotThread.objects.filter(pk=plot.pk).update(privacy=PlotThread.Privacy.PRIVATE)
        plot.refresh_from_db()

        self._change(plot, {"privacy": PlotThread.Privacy.PUBLIC})
        self.assertTrue(PlotFollow.objects.filter(plot=plot, character=self.char2).exists())
        self.assertFalse(
            StoryThreadMute.objects.filter(thread=story, character=self.char2).exists()
        )

    def test_invalid_admin_form_does_not_add_mute_cleanup_side_effects(self):
        plot = PlotThread.create_thread("Invalid mute administration", self.char1)
        plot.activate()
        story = threads.add_thread(plot, self.char1, "Muted story")
        change_follow(plot, self.char2)
        change_mute(plot, self.char2, story.number)
        PlotThread.objects.filter(pk=plot.pk).update(privacy=PlotThread.Privacy.PRIVATE)
        plot.refresh_from_db()

        response = self._post(plot, {"privacy": "invalid"})
        self.assertNotEqual(response.status_code, 302)
        self.assertTrue(StoryThreadMute.objects.filter(thread=story, character=self.char2).exists())
