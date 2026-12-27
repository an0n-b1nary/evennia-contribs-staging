# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Story so far: who may read and write it, its history, and lost-update checks.

The in-game editor's own behaviour is in ``test_editor_persistence.py`` and the
two-connection race in ``test_notice_concurrency.py``.
"""

import re
from itertools import product
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.db import OperationalError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.http import Http404
from django.test import TransactionTestCase, override_settings
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTestMixin

from evennia_plots import signals
from evennia_plots.commands import CmdPlot
from evennia_plots.models import (
    PlotActivity,
    PlotNoticeReceipt,
    PlotParticipant,
    PlotStoryVersion,
    PlotThread,
    PlotUpdate,
)
from evennia_plots.story import (
    STORY_MAX,
    StoryChanged,
    StoryError,
    read_story,
    refusal,
    save_story,
)
from evennia_plots.test_quiet import URLS, WebMixin, backdate


def _character(key):
    return create_object("evennia.DefaultCharacter", key=key, nohome=True)


class StoryFixture(WebMixin):
    """A plot owned by char2, who isn't staff. char1 is staff and owns nothing."""

    def setUp(self):
        super().setUp()
        self.owner, self.staff = self.char2, self.char1
        self.invited, self.participant, self.stranger = (
            _character(key) for key in ("Invited", "Participant", "Stranger")
        )
        self.account.characters.add(self.staff)
        for character in (self.owner, self.invited, self.participant, self.stranger):
            self.account2.characters.add(character)
        self.plot = PlotThread.create_thread("The Drowned Bell", self.owner)
        self.plot.activate()
        self.plot.invited_characters.add(self.invited)
        PlotParticipant.objects.create(thread=self.plot, character=self.participant)
        self.ref = f"#{self.plot.plot_number}"

    def set(self, **fields):
        PlotThread.objects.filter(pk=self.plot.pk).update(**fields)
        self.plot.refresh_from_db()

    def stored(self):
        return read_story(self.plot)

    def command(self, args, caller=None):
        return self.call(CmdPlot(), args, caller=caller or self.owner)

    def page(self, view, character=None, **kwargs):
        user = self.account if character is self.staff else self.account2
        return self.web(
            view, user=user if character else None, puppet=character, pk=self.plot.pk, **kwargs
        )

    def post(self, character, story, seen=None):
        from evennia_plots.views import PlotStoryEditView

        data = {"story": story, "seen": self.stored()[1] if seen is None else seen}
        return self.page(PlotStoryEditView, character, data=data)

    def html_of(self, view, character=None, **kwargs):
        return self.page(view, character, **kwargs).render().content.decode()


@override_settings(ROOT_URLCONF=URLS)
class StoryServiceTests(StoryFixture, EvenniaCommandTest):
    def test_each_changed_save_keeps_the_old_text(self):
        first = save_story(self.plot, self.owner, "The bell rang.")
        self.assertEqual(tuple(first), (True, "The bell rang.", 1))
        self.assertEqual(self.plot.story_so_far, "The bell rang.")
        second = save_story(self.plot, self.invited, "The bell fell.")
        self.assertEqual(second.version, 2)
        self.assertEqual(self.stored(), ("The bell fell.", 2))
        self.assertEqual(
            list(self.plot.story_versions.values_list("version_number", "content", "editor_name")),
            [(2, "The bell rang.", "Invited"), (1, "", self.owner.key)],
        )

    def test_clearing_is_a_change_and_keeps_the_old_text(self):
        save_story(self.plot, self.owner, "The bell rang.")
        self.assertTrue(save_story(self.plot, self.owner, " \r\n ").changed)
        self.assertEqual(self.stored(), ("", 2))
        self.assertEqual(self.plot.story_versions.first().content, "The bell rang.")

    def test_an_unchanged_save_writes_nothing(self):
        save_story(self.plot, self.owner, "The bell rang.\nTwice.")
        for text in ("The bell rang.\nTwice.", "  The bell rang.\r\nTwice.\r\n"):
            before = backdate(self.plot, 100).last_activity_at
            activities = PlotActivity.objects.count()
            with self.subTest(text), patch.object(signals.plot_thread_edited, "send") as send:
                self.assertFalse(save_story(self.plot, self.staff, text).changed)
                send.assert_not_called()
            self.plot.refresh_from_db()
            self.assertEqual(self.plot.last_activity_at, before)
            self.assertEqual(self.plot.staff_log, [])
            self.assertEqual(self.stored(), ("The bell rang.\nTwice.", 1))
            self.assertEqual(PlotActivity.objects.count(), activities)

    def test_a_save_wakes_a_quiet_plot(self):
        backdate(self.plot, 100)
        self.assertNotIn("The Drowned Bell", self.command("/list active"))
        self.command(f"/story {self.ref}=The bell rang.")
        self.assertIn("The Drowned Bell", self.command("/list active"))
        backdate(self.plot, 100)
        self.command(f"/story {self.ref}=The bell rang.")
        self.assertNotIn("The Drowned Bell", self.command("/list active"))

    def test_the_limit_counts_what_would_be_stored(self):
        exact = "a" * 1000 + "\r\n" + "b" * (STORY_MAX - 1001)
        save_story(self.plot, self.owner, exact)
        self.assertEqual(len(self.stored()[0]), STORY_MAX)
        with self.assertRaisesRegex(StoryError, r"at most 2,000 characters; this is 2,001"):
            save_story(self.plot, self.owner, exact + "c")
        self.assertEqual(self.stored()[1], 1)

    def test_the_length_limit_on_the_command_and_the_web(self):
        for surface, send in (
            ("command", lambda text: self.command(f"/story {self.ref}={text}")),
            ("web", lambda text: self.post(self.owner, text)),
        ):
            with self.subTest(surface):
                self.set(story_so_far="")
                send("x" * STORY_MAX)
                self.assertEqual(self.stored()[0], "x" * STORY_MAX)
                send("y" * (STORY_MAX + 1))
                self.assertEqual(self.stored()[0], "x" * STORY_MAX)

    def test_the_version_decides_whether_a_save_is_stale(self):
        save_story(self.plot, self.owner, "A")
        _, seen = self.stored()
        save_story(self.plot, self.invited, "B")
        save_story(self.plot, self.invited, "A")
        with self.assertRaises(StoryChanged) as caught:
            save_story(self.plot, self.owner, "C", seen=seen)
        self.assertEqual((caught.exception.text, caught.exception.version), ("A", 3))
        self.assertEqual(self.stored(), ("A", 3))
        save_story(self.plot, self.owner, "C", seen=caught.exception.version)
        self.assertEqual(self.stored(), ("C", 4))

    def test_the_first_save_makes_an_earlier_opening_stale(self):
        _, seen = self.stored()
        save_story(self.plot, self.owner, "A")
        with self.assertRaises(StoryChanged):
            save_story(self.plot, self.invited, "B", seen=seen)

    def test_sending_the_same_save_twice_is_harmless(self):
        _, seen = self.stored()
        self.assertTrue(save_story(self.plot, self.owner, "A", seen=seen).changed)
        self.assertFalse(save_story(self.plot, self.owner, "A", seen=seen).changed)
        self.assertEqual(self.stored(), ("A", 1))

    def test_the_locked_row_decides_not_the_copy_passed_in(self):
        for fields in (
            {"status": "archived"},
            {"contribution_policy": "request"},
            {"privacy": "private"},
        ):
            with self.subTest(fields), transaction.atomic():
                stale = PlotThread.objects.get(pk=self.plot.pk)
                PlotThread.objects.filter(pk=self.plot.pk).update(**fields)
                self.assertEqual(refusal(stale, self.participant), "")
                with self.assertRaises(StoryError):
                    save_story(stale, self.participant, "Too late")
                self.assertEqual(self.stored(), ("", 0))
                transaction.set_rollback(True)

    def test_a_deleted_plot_is_refused(self):
        stale = PlotThread.objects.get(pk=self.plot.pk)
        self.plot.delete()
        with self.assertRaisesRegex(StoryError, "no longer exists"):
            save_story(stale, self.owner, "Lost")

    def test_a_failure_leaves_nothing_behind(self):
        def fail(**kwargs):
            raise RuntimeError

        before = backdate(self.plot, 100).last_activity_at
        signals.plot_thread_edited.connect(fail)
        self.addCleanup(signals.plot_thread_edited.disconnect, fail)
        with self.assertRaises(RuntimeError):
            save_story(self.plot, self.staff, "Lost")
        self.plot.refresh_from_db()
        self.assertEqual(self.stored(), ("", 0))
        self.assertEqual((self.plot.last_activity_at, self.plot.staff_log), (before, []))
        self.assertFalse(PlotActivity.objects.filter(kind="story").exists())

    def test_staff_who_do_not_own_the_plot_are_logged(self):
        save_story(self.plot, self.owner, "Mine")
        self.assertEqual(PlotThread.objects.get(pk=self.plot.pk).staff_log, [])
        save_story(self.plot, self.staff, "Tidied")
        # Later code that saves the same copy must not drop the entry.
        self.assertEqual(len(self.plot.staff_log), 1)
        [entry] = PlotThread.objects.get(pk=self.plot.pk).staff_log
        self.assertEqual((entry["staff"], entry["action"]), (self.staff.key, "edited Story so far"))


@override_settings(ROOT_URLCONF=URLS)
class StoryPermissionTests(StoryFixture, EvenniaCommandTest):
    def test_who_may_edit_on_every_surface(self):
        from evennia_plots.views import PlotStoryEditView

        roles = {
            "owner": self.owner,
            "staff": self.staff,
            "invited": self.invited,
            "participant": self.participant,
            "stranger": self.stranger,
        }
        statuses, policies = PlotThread.Status.values, PlotThread.ContributionPolicy.values
        allowed_count = 0
        for number, (status, policy, role) in enumerate(product(statuses, policies, roles)):
            self.set(status=status, contribution_policy=policy)
            character = roles[role]
            allowed = status != "archived" and (
                role in ("owner", "staff")
                or (role != "stranger" and status == "active" and policy == "open")
            )
            allowed_count += allowed
            with self.subTest(status=status, policy=policy, role=role):
                self.command(f"/story {self.ref}=Command {number}", character)
                self.assertEqual(self.stored()[0] == f"Command {number}", allowed)

                self.command(f"/story {self.ref}", character)
                editor = character.ndb._eveditor
                self.assertEqual(editor is not None, allowed)
                if editor:
                    editor.quit()

                response = self.post(character, f"Web {number}")
                self.assertEqual(self.stored()[0] == f"Web {number}", allowed)
                self.assertEqual(response.status_code, 302 if allowed else 200)
                if allowed:
                    self.assertEqual(self.page(PlotStoryEditView, character).status_code, 200)
                else:
                    with self.assertRaises(PermissionDenied):
                        self.page(PlotStoryEditView, character)
        # Owner and staff on 9 combinations each, two others on one each.
        self.assertEqual(allowed_count, 20)

    def test_a_refusal_suggests_a_note_only_to_someone_who_can_post_one(self):
        for policy in ("request", "owners"):
            self.set(contribution_policy=policy)
            for character, offered in ((self.participant, True), (self.stranger, False)):
                with self.subTest(policy=policy, character=character.key):
                    out = self.command(f"/story {self.ref}=Mine", character)
                    self.assertIn("Only the owners of", out)
                    self.assertEqual(f"+plot/note {self.ref}=" in out, offered)
        self.set(status="concluded")
        self.assertNotIn("+plot/note", self.command(f"/story {self.ref}=Mine", self.participant))
        self.set(status="active", contribution_policy="open")
        self.assertIn("participants", self.command(f"/story {self.ref}=Mine", self.stranger))

    def test_a_private_plot_is_its_owners_and_staffs_only(self):
        save_story(self.plot, self.owner, "A secret.")
        self.set(privacy="private")
        for character in (self.invited, self.participant, self.stranger):
            with self.subTest(character.key):
                out = self.command(f"/story {self.ref}=Mine", character)
                self.assertIn(f"No plot {self.ref} found.", out)
                self.assertNotIn("A secret.", self.command(self.ref, character))
                # The service refuses too, without saying the plot exists.
                self.assertEqual(refusal(self.plot, character), f"No plot {self.ref} found.")
        for character in (self.owner, self.staff):
            self.assertIn("A secret.", self.command(self.ref, character))
        self.command(f"/story {self.ref}=Still ours.")
        self.assertEqual(self.stored()[0], "Still ours.")

    def test_a_private_plot_is_not_found_by_name(self):
        save_story(self.plot, self.owner, "A secret.")
        for name in ("The Drowned Choir", "The Drowned Crown"):
            PlotThread.create_thread(name, self.stranger).activate()
        self.set(privacy="private")
        # An exact name, one that fits several plots, and a near miss.
        names = {
            "The Drowned Bell": "",
            "Drowned": "Multiple plots match",
            "The Drownd Bell": "Did you mean",
        }
        for character in (self.invited, self.participant):
            for (name, reply), args in product(names.items(), ("{}", "/story {}=Mine")):
                with self.subTest(character=character.key, args=args.format(name)):
                    out = self.command(args.format(name), character)
                    self.assertIn(reply, out)
                    self.assertNotIn(self.ref, out)
                    self.assertNotIn("A secret.", out)
        self.assertEqual(self.stored(), ("A secret.", 1))
        for character in (self.owner, self.staff):
            for name, reply in names.items():
                with self.subTest(character=character.key, name=name):
                    out = self.command(name, character)
                    self.assertIn(reply, out)
                    self.assertIn(self.ref, out)
            self.command(f"/story The Drowned Bell={character.key} wrote this.", character)
            self.assertEqual(self.stored()[0], f"{character.key} wrote this.")

    def test_an_invited_character_finds_a_proposed_plot_by_name(self):
        self.set(status="proposed", privacy="invite_only")
        self.assertIn(self.ref, self.command("Drowned", self.invited))
        self.assertNotIn(self.ref, self.command("Drowned", self.stranger))

    def test_nothing_after_the_equals_sign_opens_the_editor(self):
        save_story(self.plot, self.owner, "The bell rang.")
        self.command(f"/story {self.ref}=")
        self.assertEqual(self.owner.ndb._eveditor.get_buffer(), "The bell rang.")
        self.assertEqual(self.stored(), ("The bell rang.", 1))
        self.owner.ndb._eveditor.quit()

    def test_a_missing_plot_shows_the_usage(self):
        self.assertIn("Usage: +plot/story", self.command("/story"))


class StoryDisplayTests(StoryFixture, EvenniaCommandTest):
    def test_it_comes_before_threads_and_updates(self):
        from evennia_plots.commands import _display_thread
        from evennia_plots.threads import add_thread

        add_thread(self.plot, self.owner, "Who rang it?")
        PlotUpdate.create_update(self.plot, self.owner, "An update.")
        self.assertNotIn("Story so far", _display_thread(self.plot, self.stranger))
        save_story(self.plot, self.owner, "|rThe bell rang.")
        for screenreader in (False, True):
            with (
                self.subTest(screenreader=screenreader),
                patch("evennia_plots.commands.uses_screenreader", return_value=screenreader),
            ):
                out = _display_thread(self.plot, self.stranger)
                places = [
                    out.index(text)
                    for text in ("Story so far", "|rThe bell rang.|n", "Threads (", "An update.")
                ]
                self.assertEqual(places, sorted(places))


@override_settings(ROOT_URLCONF=URLS)
class StoryWebTests(StoryFixture, EvenniaCommandTest):
    def test_the_plot_page_shows_it_first_and_escaped(self):
        from evennia_plots.views import PlotDetailView

        PlotUpdate.create_update(self.plot, self.owner, "An update.")
        save_story(self.plot, self.owner, "<b>The bell</b> rang.\nTwice.")
        html = self.html_of(PlotDetailView)
        story = html.index("&lt;b&gt;The bell&lt;/b&gt; rang.\nTwice.")
        self.assertLess(story, html.index('id="threads"'))
        self.assertLess(story, html.index("An update."))
        self.assertNotIn("<b>The bell</b>", html)

    def test_the_plot_page_offers_only_what_the_visitor_may_do(self):
        from evennia_plots.views import PlotDetailView

        edit, history = "/story/edit/", "/story/history/"
        self.assertNotIn('id="story"', self.html_of(PlotDetailView, self.stranger))
        html = self.html_of(PlotDetailView, self.owner)
        self.assertIn(f"+plot/story {self.ref}", html)
        self.assertIn(edit, html)
        self.assertNotIn(history, html)  # nothing to show yet
        save_story(self.plot, self.owner, "The bell rang.")
        self.set(contribution_policy="request")
        for character, may_edit, may_read_history in (
            (None, False, False),
            (self.stranger, False, False),
            (self.participant, False, True),
            (self.owner, True, True),
            (self.staff, True, True),
        ):
            with self.subTest(character and character.key):
                html = self.html_of(PlotDetailView, character)
                self.assertIn("The bell rang.", html)
                self.assertEqual((edit in html, history in html), (may_edit, may_read_history))

    def test_the_form_opens_on_the_current_story(self):
        from evennia_plots.views import PlotStoryEditView

        save_story(self.plot, self.owner, "The bell rang.")
        html = self.html_of(PlotStoryEditView, self.owner)
        self.assertRegex(html, r'<input type="hidden" name="seen" value="1"')
        self.assertIn("The bell rang.</textarea>", html)
        # Or a reload can pair text typed earlier with the newest version number.
        self.assertRegex(html, r'<textarea[^>]*autocomplete="off"')
        self.assertIn("At most 2,000 characters", html)
        self.assertNotIn("maxlength", html)
        self.assertIn("Save Story", html)

    def test_a_stale_save_comes_back_with_both_texts_and_can_be_finished(self):
        save_story(self.plot, self.owner, "Opened here.")
        response = None
        for version, theirs in ((2, "<i>Theirs.</i>"), (3, "Theirs again.")):
            save_story(self.plot, self.invited, theirs)
            response = self.post(self.owner, "Mine.", seen=version - 1)
            html = response.render().content.decode()
            with self.subTest(version):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.stored(), (theirs, version))
                self.assertIn("The story changed while you were writing", html)
                self.assertIn(theirs.replace("<", "&lt;").replace(">", "&gt;"), html)
                self.assertIn("Mine.</textarea>", html)
                self.assertRegex(html, rf'<input type="hidden" name="seen" value="{version}"')
                self.assertIn("Save merged story", html)
        self.assertEqual(self.post(self.owner, "Merged.", seen=3).status_code, 302)
        self.assertEqual(self.stored(), ("Merged.", 4))

    def test_a_merge_refused_for_length_keeps_the_current_story_in_view(self):
        from evennia_plots.views import PlotStoryEditView

        def resubmit(html, story):
            """Send the form as the browser would, with the hidden fields it was given."""
            hidden = dict(
                re.findall(r'<input type="hidden" name="(seen|merging)" value="(\d+)"', html)
            )
            return self.page(PlotStoryEditView, self.owner, data={"story": story, **hidden})

        def panel(html):
            return html.partition("The current story")[2].partition("<form")[0]

        save_story(self.plot, self.invited, "Theirs.")
        html = self.post(self.owner, "Mine.", seen=0).render().content.decode()
        for theirs in ("Theirs.", "Theirs again."):
            save_story(self.plot, self.invited, theirs)
            html = resubmit(html, "x" * 2001).render().content.decode()
            with self.subTest(theirs):
                self.assertIn("this is 2,001", html)
                self.assertIn(theirs, panel(html))
                self.assertIn("Save merged story", html)
                self.assertRegex(html, r'name="seen" value="1"')
        # They were never told of the second change, so it isn't replaced yet.
        html = resubmit(html, "Merged.").render().content.decode()
        self.assertIn("The story changed while you were writing", html)
        self.assertIn("Theirs again.", panel(html))
        self.assertEqual(self.stored(), ("Theirs again.", 2))
        self.assertEqual(resubmit(html, "Merged.").status_code, 302)
        self.assertEqual(self.stored(), ("Merged.", 3))

    def test_a_merge_shows_no_story_once_the_plot_is_private_or_gone(self):
        from evennia_plots import views

        def hide():
            self.set(privacy="private")
            save_story(self.plot, self.owner, "A secret.")

        def delete():
            PlotThread.objects.get(pk=self.plot.pk).delete()

        save_story(self.plot, self.owner, "Theirs.")
        for change, reason in ((hide, f"No plot {self.ref} found."), (delete, "no longer exists")):

            def save_after_change(*args, change=change, **kwargs):
                change()
                return save_story(*args, **kwargs)

            self.set(privacy="public")
            with (
                self.subTest(change.__name__),
                patch.object(views.story_services, "save_story", save_after_change),
            ):
                response = self.page(
                    views.PlotStoryEditView,
                    self.participant,
                    data={"story": "Mine.", "seen": 1, "merging": 1},
                )
                html = response.render().content.decode()
                self.assertEqual(response.status_code, 200)
                self.assertIn(reason, html)
                self.assertIn("Mine.</textarea>", html)
                self.assertNotIn("A secret.", html)
                self.assertNotIn("The current story", html)

    def test_a_double_submit_saves_once(self):
        for _ in range(2):
            response = self.post(self.owner, "The bell rang.", seen=0)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, f"/plots/{self.plot.pk}/")
        self.assertEqual(self.stored(), ("The bell rang.", 1))

    def test_a_missing_or_altered_version_never_replaces_the_story(self):
        from evennia_plots.views import PlotStoryEditView

        save_story(self.plot, self.owner, "Theirs.")
        for data in ({}, {"seen": ""}, {"seen": "-1"}, {"seen": "x"}):
            with self.subTest(data):
                html = self.html_of(PlotStoryEditView, self.owner, data={"story": "Mine.", **data})
                self.assertIn("Reopen this form before saving.", html)
                self.assertIn("Mine.</textarea>", html)
                self.assertEqual(self.stored(), ("Theirs.", 1))
        self.assertEqual(self.post(self.owner, "Mine.", seen=99).status_code, 200)
        self.assertEqual(self.stored(), ("Theirs.", 1))

    def test_a_refused_save_keeps_the_text(self):
        self.set(status="archived")
        for story, reason in (("Mine.", "is archived"), ("x" * 2001, "this is 2,001")):
            html = self.post(self.owner, story).render().content.decode()
            self.assertIn(reason, html)
            self.assertIn(f"{story}</textarea>", html)
        self.assertEqual(self.stored(), ("", 0))

    def test_an_empty_form_clears_the_story(self):
        save_story(self.plot, self.owner, "The bell rang.")
        self.assertEqual(self.post(self.owner, "").status_code, 302)
        self.assertEqual(self.stored(), ("", 2))

    def test_history_shows_who_replaced_what(self):
        from evennia_plots.views import PlotStoryDiffView, PlotStoryHistoryView

        self.assertIn("No edits recorded yet.", self.html_of(PlotStoryHistoryView, self.owner))
        save_story(self.plot, self.owner, "The bell rang.")
        save_story(self.plot, self.invited, "The bell <fell>.")
        html = self.html_of(PlotStoryHistoryView, self.owner)
        self.assertIn("(empty)", html)
        self.assertIn("Invited", html)
        self.assertIn(f"/plots/{self.plot.pk}/story/diff/2/", html)
        html = self.html_of(PlotStoryDiffView, self.owner, version_number=2)
        self.assertIn("-The bell rang.", html)
        self.assertIn("+The bell &lt;fell&gt;.", html)
        with self.assertRaises(Http404):
            self.page(PlotStoryDiffView, self.owner, version_number=3)

    def test_history_is_for_those_who_take_part_and_staff(self):
        from evennia_plots.views import PlotStoryDiffView, PlotStoryHistoryView

        save_story(self.plot, self.owner, "The bell rang.")
        for view, kwargs in (
            (PlotStoryHistoryView, {}),
            (PlotStoryDiffView, {"version_number": 1}),
        ):
            for character in (None, self.stranger):
                with (
                    self.subTest(view=view.__name__, character=character),
                    self.assertRaises(Http404),
                ):
                    self.page(view, character, **kwargs)
            for character in (self.owner, self.invited, self.participant, self.staff):
                with self.subTest(view=view.__name__, character=character.key):
                    response = self.page(view, character, **kwargs)
                    self.assertEqual(response.render().status_code, 200)
                    self.assertEqual(response["Cache-Control"], "private, no-store")
            self.plot.participants.update(is_active=False)
            with self.assertRaises(Http404):
                self.page(view, self.participant, **kwargs)
            self.plot.participants.update(is_active=True)

    def test_a_private_plot_has_no_story_pages(self):
        from evennia_plots import views

        save_story(self.plot, self.owner, "A secret.")
        self.set(privacy="private")
        for view, kwargs in (
            (views.PlotStoryEditView, {}),
            (views.PlotStoryHistoryView, {}),
            (views.PlotStoryDiffView, {"version_number": 1}),
        ):
            for character in (self.owner, self.staff, self.invited):
                with (
                    self.subTest(view=view.__name__, character=character.key),
                    self.assertRaises(Http404),
                ):
                    self.page(view, character, **kwargs)
        with self.assertRaises(Http404):
            self.post(self.owner, "Mine.")

    def test_a_staff_account_playing_someone_else_is_staff_and_logged(self):
        plain = _character("Plain")
        self.account.characters.add(plain)
        self.set(contribution_policy="owners")
        self.assertNotEqual(refusal(self.plot, plain), "")
        from evennia_plots.views import PlotStoryEditView

        response = self.web(
            PlotStoryEditView,
            user=self.account,
            puppet=plain,
            data={"story": "Tidied.", "seen": 0},
            pk=self.plot.pk,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(), ("Tidied.", 1))
        self.plot.refresh_from_db()
        self.assertEqual(
            [(e["staff"], e["action"]) for e in self.plot.staff_log],
            [("Plain", "edited Story so far")],
        )


class StoryNoticeTests(StoryFixture, EvenniaCommandTest):
    def receivers(self, kind="story"):
        return set(
            PlotNoticeReceipt.objects.filter(activity__kind=kind).values_list(
                "character__db_key", flat=True
            )
        )

    def test_only_those_following_the_whole_plot_hear_of_a_changed_save(self):
        from evennia_plots.activity import valid_shape
        from evennia_plots.follows import change_follow
        from evennia_plots.threads import add_thread

        thread = add_thread(self.plot, self.owner, "Who rang it?")
        change_follow(self.plot, self.stranger)
        change_follow(self.plot, self.participant, thread)
        change_follow(self.plot, self.invited)
        save_story(self.plot, self.invited, "The bell rang.")
        # The owner follows by owning. The writer follows too, as for an update.
        self.assertEqual(self.receivers(), {self.owner.key, "Stranger", "Invited"})
        PlotUpdate.create_update(self.plot, self.invited, "The bell rang.")
        self.assertEqual(self.receivers(), self.receivers("ic"))
        activity = PlotActivity.objects.get(kind="story")
        self.assertTrue(valid_shape(activity))
        self.assertEqual((activity.thread_id, activity.actor_ids), (None, [self.invited.pk]))
        save_story(self.plot, self.invited, "The bell rang.")
        self.assertEqual(PlotActivity.objects.filter(kind="story").count(), 1)

    def test_a_follower_who_can_no_longer_see_the_plot_is_not_told(self):
        from evennia_plots.follows import change_follow

        change_follow(self.plot, self.stranger)
        self.set(privacy="private")
        save_story(self.plot, self.staff, "A secret.")
        self.assertEqual(self.receivers(), {self.owner.key})


class StoryRetryTests(EvenniaTestMixin, TransactionTestCase):
    """The plot writer retries only outside a transaction, so these need real commits."""

    def setUp(self):
        super().setUp()
        if connection.vendor != "sqlite":
            self.skipTest("SQLite writer retries")
        self.plot = PlotThread.create_thread("The Drowned Bell", self.char2)
        self.plot.activate()

    def fail_once(self, fail):
        calls = []

        def receiver(**kwargs):
            calls.append(1)
            if len(calls) == 1:
                fail()

        signals.plot_thread_edited.connect(receiver, weak=False)
        self.addCleanup(signals.plot_thread_edited.disconnect, receiver)
        return calls

    def assertSavedOnce(self):
        self.assertEqual(read_story(self.plot), ("The bell rang.", 1))
        self.assertEqual(PlotStoryVersion.objects.count(), 1)
        self.assertEqual(PlotActivity.objects.filter(kind="story").count(), 1)
        self.plot.refresh_from_db()
        self.assertEqual(len(self.plot.staff_log), 1)

    @staticmethod
    def locked():
        raise OperationalError("database is locked")

    def test_a_locked_database_is_retried_without_doubling_the_save(self):
        calls = self.fail_once(self.locked)
        saved = save_story(self.plot, self.char1, "The bell rang.", seen=0)
        self.assertTrue(saved.changed)
        self.assertEqual(len(calls), 2)
        self.assertSavedOnce()

    def test_a_lock_error_after_the_commit_does_not_save_twice(self):
        calls = self.fail_once(lambda: transaction.on_commit(self.locked))
        saved = save_story(self.plot, self.char1, "The bell rang.", seen=0)
        self.assertFalse(saved.changed)  # the second try found it already saved
        self.assertEqual(len(calls), 1)
        self.assertSavedOnce()


class StoryUpgradeTests(EvenniaTestMixin, TransactionTestCase):
    def test_every_setting_survives_the_rename_and_its_reversal(self):
        old = [("evennia_plots", "0012_plotarc_ends_on")]
        target = MigrationExecutor(connection).loader.graph.leaf_nodes("evennia_plots")
        MigrationExecutor(connection).migrate(old)
        try:
            before = MigrationExecutor(connection).loader.project_state(old).apps
            rows = before.get_model("evennia_plots", "PlotThread").objects
            for number, policy in enumerate(("owners", "request", "open"), 800):
                rows.create(plot_number=number, name=policy, thread_policy=policy)
        finally:
            MigrationExecutor(connection).migrate(target)
        plots = PlotThread.objects.filter(plot_number__gte=800).order_by("plot_number")
        self.assertEqual(
            list(plots.values_list("contribution_policy", "story_so_far")),
            [("owners", ""), ("request", ""), ("open", "")],
        )
        self.assertFalse(PlotStoryVersion.objects.exists())
        try:
            MigrationExecutor(connection).migrate(old)
            self.assertEqual(
                list(rows.order_by("plot_number").values_list("thread_policy", flat=True)),
                ["owners", "request", "open"],
            )
        finally:
            MigrationExecutor(connection).migrate(target)
