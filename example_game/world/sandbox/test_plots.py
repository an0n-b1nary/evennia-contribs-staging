# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Reference game seam: plot owners and threads with every partner installed.

The seeded Founding Storm runs "by request" under the first seeded speaker:
one held thread with a sealed answer, one open thread the second speaker
leads, the second speaker's pending request, and a loose end carried in from
its prequel, The Quiet Before. Pages render through the game's own URLconf and
website/base.html, so a broken reverse or include fails here.
"""

from datetime import date, timedelta
from importlib import import_module
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.utils import timezone
from evennia.utils.test_resources import EvenniaTest
from typeclasses.characters import Character
from typeclasses.rooms import Room

from world.sandbox import content
from world.sandbox.seeding import SeededSandboxMixin


class TestSeededPlotThreads(SeededSandboxMixin, EvenniaTest):
    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        from evennia_plots.models import PlotThread

        self.storm = PlotThread.objects.get(name=content.PLOT_THREAD["name"])
        self.prelude = PlotThread.objects.get(name=content.PLOT_PRELUDE["name"])
        self.owner = self.storm.owners.get().character

    def _render(self, view, user=None, puppet=None, **kwargs):
        request = RequestFactory().get("/")
        request.user = AnonymousUser() if user is None else user
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        if puppet is None:
            response = view.as_view()(request, **kwargs)
        else:
            with mock.patch.object(user, "get_all_puppets", return_value=[puppet]):
                response = view.as_view()(request, **kwargs)
        response.render()
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_the_seed_shows_every_kind_of_thread(self):
        from evennia_plots.models import StoryThread

        threads = {t.title: t for t in self.storm.story_threads.all()}
        held = threads[content.PLOT_STORM_THREADS[0]["title"]]
        led = threads[content.PLOT_STORM_THREADS[1]["title"]]
        request = threads[content.PLOT_STORM_REQUEST["title"]]
        carried = threads[content.PLOT_PRELUDE["loose_end"]]
        self.assertEqual(self.storm.contribution_policy, "request")
        self.assertTrue(held.is_held and held.answer_is_sealed)
        self.assertTrue(self.storm.is_owner_led)
        self.assertTrue(led.interests.filter(is_lead=True).exists())
        self.assertEqual(request.status, StoryThread.Status.REQUESTED)
        self.assertEqual(self.prelude.status, "concluded")
        self.assertEqual(carried.carried_from.plot, self.prelude)
        self.assertEqual(carried.carried_from.status, StoryThread.Status.CARRIED)

    def test_the_plot_page_renders_threads_through_the_site(self):
        from evennia_plots.views import PlotDetailView

        html = self._render(PlotDetailView, pk=self.storm.pk)
        self.assertIn(content.PLOT_STORM_THREADS[0]["title"], html)
        self.assertIn("Owner-led", html)
        self.assertIn(content.PLOT_PRELUDE["loose_end"], html)
        self.assertNotIn(content.PLOT_STORM_THREADS[0]["sealed_answer"], html)
        self.assertNotIn(content.PLOT_STORM_REQUEST["title"], html)

    def test_the_story_so_far_renders_first_and_its_owner_can_edit_it(self):
        from evennia_plots.views import (
            PlotDetailView,
            PlotStoryDiffView,
            PlotStoryEditView,
            PlotStoryHistoryView,
        )

        opening = content.PLOT_STORM_STORY.splitlines()[0]
        html = self._render(PlotDetailView, pk=self.storm.pk)
        self.assertLess(html.index(opening), html.index('id="threads"'))
        self.assertNotIn(f"/plots/{self.storm.pk}/story/", html)
        self.account2.characters.add(self.owner)
        owner = {"user": self.account2, "puppet": self.owner, "pk": self.storm.pk}
        html = self._render(PlotDetailView, **owner)
        for page in ("edit", "history"):
            self.assertIn(f"/plots/{self.storm.pk}/story/{page}/", html)
        self.assertIn(opening, self._render(PlotStoryEditView, **owner))
        self.assertIn("(empty)", self._render(PlotStoryHistoryView, **owner))
        self.assertIn(opening, self._render(PlotStoryDiffView, version_number=1, **owner))

    def test_the_owner_sees_requests_and_owner_actions(self):
        from evennia_plots.views import PlotDetailView

        self.account2.characters.add(self.owner)
        html = self._render(PlotDetailView, user=self.account2, puppet=self.owner, pk=self.storm.pk)
        self.assertIn(content.PLOT_STORM_REQUEST["title"], html)
        self.assertIn(f"/plots/{self.storm.pk}/threads/", html)
        self.assertIn("Manage Owners", html)
        self.assertNotIn(content.PLOT_STORM_THREADS[0]["sealed_answer"], html)

    def test_the_prelude_links_its_carried_thread(self):
        from evennia_plots.views import PlotDetailView

        html = self._render(PlotDetailView, pk=self.prelude.pk)
        self.assertIn("Carried to", html)
        self.assertIn(f"/plots/{self.storm.pk}/#threads", html)

    def test_the_answer_page_renders_for_the_owner(self):
        from evennia_plots.views import StoryThreadAnswerView

        held = self.storm.story_threads.get(title=content.PLOT_STORM_THREADS[0]["title"])
        self.account2.characters.add(self.owner)
        html = self._render(
            StoryThreadAnswerView,
            user=self.account2,
            puppet=self.owner,
            pk=self.storm.pk,
            number=held.number,
        )
        self.assertIn(content.PLOT_STORM_THREADS[0]["sealed_answer"], html)

    def test_concluding_the_storm_leaves_loose_ends_and_still_reminds_about_lore(self):
        from evennia_lore.models import LoreNotice
        from evennia_plots.models import StoryThread

        with mock.patch("evennia_lore.notices.is_online", return_value=False):
            self.storm.conclude(concluded_by=self.owner)
        statuses = set(self.storm.story_threads.values_list("status", flat=True))
        self.assertEqual(statuses, {StoryThread.Status.LOOSE_END, StoryThread.Status.DECLINED})
        self.assertTrue(LoreNotice.objects.filter(character=self.owner).exists())

    def test_plot_detail_follow_note_uses_the_selected_playable_character(self):
        from evennia_plots.follows import change_follow
        from evennia_plots.views import PlotDetailView

        self.account.characters.add(self.char1)
        self.account.characters.add(self.char2)
        change_follow(self.storm, self.char1, detail="First character's follow note")
        change_follow(self.storm, self.char2, detail="Second character's follow note")
        for puppet, own, other in (
            (self.char1, "First", "Second"),
            (self.char2, "Second", "First"),
        ):
            html = self._render(PlotDetailView, user=self.account, puppet=puppet, pk=self.storm.pk)
            self.assertIn(f"{own} character", html)
            self.assertNotIn(f"{other} character", html)
        for kwargs in ({}, {"user": self.account, "puppet": self.owner}):
            html = self._render(PlotDetailView, pk=self.storm.pk, **kwargs)
            self.assertNotIn("follow note", html)
            self.assertNotIn("+plot/mine", html)

    def test_plot_detail_thread_mutes_follow_the_selected_character_and_visible_scope(self):
        from evennia.utils.create import create_object

        from evennia_links.web import WebCharacterMiddleware
        from evennia_plots import threads
        from evennia_plots.follows import change_follow, change_mute
        from evennia_plots.views import PlotDetailView

        open_story = threads.add_thread(self.storm, self.owner, "Open mute example")
        finished_story = threads.add_thread(self.storm, self.owner, "Finished mute example")
        threads.resolve(finished_story, self.owner, "The clue was in the bell tower.")
        hidden_request = threads.add_thread(
            self.storm,
            create_object("evennia.objects.objects.DefaultCharacter", key="Requesting character"),
            "Private request example",
        )
        change_follow(self.storm, self.char2)
        change_follow(self.storm, self.owner, open_story)
        change_mute(self.storm, self.owner, open_story.number)
        change_mute(self.storm, self.owner, finished_story.number)
        change_mute(self.storm, self.owner, hidden_request.number)
        self.account.characters.add(self.owner)
        self.account.characters.add(self.char2)

        def render_selected(puppet, live, user=None, *, return_response=False):
            request = RequestFactory().get(f"/plots/{self.storm.pk}/")
            user = user or self.account
            request.user = user
            request.session = import_module(settings.SESSION_ENGINE).SessionStore()
            if puppet is not None:
                request.session["puppet"] = puppet.pk
            view = PlotDetailView.as_view()
            middleware = WebCharacterMiddleware(lambda current: view(current, pk=self.storm.pk))
            with mock.patch.object(user, "get_all_puppets", return_value=live):
                response = middleware(request)
            response.render()
            self.assertEqual(response.status_code, 200)
            return response if return_response else response.content.decode()

        from evennia_plots.models import with_plot_writer

        with mock.patch("evennia_plots.follows.with_plot_writer", wraps=with_plot_writer) as writer:
            owner_response = render_selected(self.owner, [self.char2], return_response=True)
        writer.assert_not_called()
        owner_page = owner_response.content.decode()
        self.assertEqual(owner_response["Cache-Control"], "private, no-store")
        self.assertIn(f"+plot/unmute {open_story.ref}", owner_page)
        self.assertIn(f"+plot/unmute {finished_story.ref}", owner_page)
        self.assertIn("Your saved mute is overridden by this explicit thread follow", owner_page)
        self.assertIn("The mute is active", owner_page)

        follower_page = render_selected(self.char2, [self.owner])
        self.assertNotIn(f"+plot/unmute {open_story.ref}", follower_page)
        self.assertNotIn("Private request example", follower_page)
        self.assertNotIn("The mute is active", follower_page)

        self.account2.characters.remove(self.char2)
        try:
            visitor_page = render_selected(None, [], user=self.account2)
        finally:
            self.account2.characters.add(self.char2)
        self.assertNotIn("+plot/mute", visitor_page)

    def test_ordinary_plot_seed_and_reset_preserve_legacy_effects_without_follow_activity(self):
        from django.core.management import call_command

        from evennia_notices.models import NoticeEvent
        from evennia_plots.models import PlotActivity, PlotNoticeReceipt, PlotThread

        self.assertFalse(PlotActivity.objects.exists())
        self.assertFalse(PlotNoticeReceipt.objects.filter(kind="follow").exists())
        call_command("seed_sandbox", verbosity=0)
        self.assertFalse(PlotActivity.objects.exists())
        self.assertFalse(PlotNoticeReceipt.objects.filter(kind="follow").exists())
        self.assertFalse(NoticeEvent.objects.filter(routine_grouped=True).exists())
        storm = PlotThread.objects.get(name=content.PLOT_THREAD["name"])
        self.assertTrue(storm.scene_links.exists())
        self.assertTrue(storm.story_threads.filter(status="requested").exists())
        self.assertTrue(storm.story_threads.filter(carried_from__status="carried").exists())

    def test_carry_and_sequel_relationships_hide_unreadable_endpoint(self):
        from evennia_plots import threads
        from evennia_plots.commands import _display_thread, _thread_line
        from evennia_plots.models import PlotThread, ThreadLink
        from evennia_plots.views import PlotDetailView

        source = PlotThread.create_thread("Public beginning", self.owner)
        source.activate()
        old = threads.add_thread(source, self.owner, "Loose end")
        source.conclude(self.owner)
        old.refresh_from_db()
        private = PlotThread.create_thread("Private continuation", self.owner, privacy="private")
        private.activate()
        ThreadLink.create_sequel(private, source, self.owner)
        destination, _ = threads.carry(old, self.owner, private)
        threads.add_owner(source, self.owner, self.char2)
        recorded = f"{old.ref} → {destination.ref}"
        source.log_staff_action(self.owner, "carried thread", recorded)
        source.log_staff_action(self.owner, "added owner", "Unrelated audit detail")
        self.account.characters.add(self.char2)
        public = PlotThread.create_thread("Public continuation", self.owner)
        public.activate()
        ThreadLink.create_sequel(public, private, self.owner)

        for screenreader in (False, True):
            with mock.patch("evennia_plots.commands.uses_screenreader", return_value=screenreader):
                self.assertNotIn(str(private), _display_thread(public, self.char2))
            self.assertNotIn(destination.ref, _thread_line(old, screenreader, viewer=self.char2))
            self.assertIn(destination.ref, _thread_line(old, screenreader, viewer=self.owner))
        self.assertNotIn(destination.ref, self._render(PlotDetailView, pk=source.pk))
        self.assertNotIn("Private continuation", self._render(PlotDetailView, pk=public.pk))

        restricted = self._render(
            PlotDetailView, user=self.account, puppet=self.char2, pk=source.pk
        )
        self.assertIn("carried thread", restricted)
        self.assertIn(old.ref, restricted)
        self.assertNotIn(destination.ref, restricted)
        self.assertIn("Unrelated audit detail", restricted)
        command = _display_thread(source, self.char2)
        self.assertIn(f"carried thread: {old.ref}", command)
        self.assertNotIn(destination.ref, command)
        self.assertIn(recorded, _display_thread(source, self.owner))
        source.refresh_from_db()
        self.assertEqual(source.staff_log[-2]["detail"], recorded)

        self.account2.characters.add(self.owner)
        html = self._render(PlotDetailView, user=self.account2, puppet=self.owner, pk=source.pk)
        self.assertIn(recorded, html)
        self.assertNotIn(f"/plots/{private.pk}/", html)
        html = self._render(PlotDetailView, user=self.account2, puppet=self.owner, pk=public.pk)
        self.assertIn("Private continuation", html)
        self.assertNotIn(f"/plots/{private.pk}/", html)


class TestSeededQuietPlot(SeededSandboxMixin, EvenniaTest):
    """The seeded Unlit Lighthouse has been still for 90 days."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        from evennia_plots.models import PlotThread

        self.name = content.PLOT_QUIET["name"]
        self.plot = PlotThread.objects.get(name=self.name)

    def _page(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_the_site_leaves_it_out_until_asked(self):
        storm = content.PLOT_THREAD["name"]
        page = self._page("/plots/")
        self.assertIn(storm, page)
        self.assertNotIn(self.name, page)
        for query in ("?quiet=1", f"?tag={content.PLOT_QUIET['tag']}"):
            page = self._page(f"/plots/{query}")
            self.assertIn(self.name, page)
            self.assertNotIn(storm, page)
        self.assertIn("No activity since", self._page(f"/plots/{self.plot.pk}/"))

    def test_the_front_page_leaves_it_out(self):
        # The front page shows plots created in the last 30 days, so quiet
        # matters there only when a game's quiet period is shorter.
        recent = timezone.now() - timedelta(days=20)
        type(self.plot).objects.filter(pk=self.plot.pk).update(
            created_at=recent, last_activity_at=recent
        )
        # Newer seeded activity would otherwise push it past the row limit.
        with mock.patch("web.website.views.index.ACTIVITY_LIMIT", 1000):
            with override_settings(PLOTS_QUIET_AFTER_DAYS=25):
                self.assertIn(self.name, self._page("/"))
            with override_settings(PLOTS_QUIET_AFTER_DAYS=10):
                self.assertNotIn(self.name, self._page("/"))

    def test_the_arc_page_counts_it(self):
        path = f"/plots/arc/{self.plot.arc_id}/"
        page = self._page(path)
        self.assertNotIn(self.name, page)
        self.assertIn('<a href="?quiet=1">1 quiet plot</a>', page)
        self.assertIn(self.name, self._page(f"{path}?quiet=1"))

    def test_an_upcoming_event_brings_it_back(self):
        from evennia_calendar.models import CalendarEvent
        from evennia_plots.models import PlotCalendarLink
        from evennia_plots.quiet import mark_quiet

        event = CalendarEvent.objects.create(
            title="Relighting", scheduled_time=timezone.now() + timedelta(days=3)
        )
        PlotCalendarLink.objects.create(thread=self.plot, event_id=event.pk)
        self.assertIn(self.name, self._page("/plots/"))
        event.cancel()
        self.assertNotIn(self.name, self._page("/plots/"))
        self.assertIsNotNone(mark_quiet([self.plot])[0].quiet_since)

    def test_lore_links_wake_it(self):
        from evennia_lore.models import LoreEntry
        from evennia_lore.plot_links import create_link

        create_link(LoreEntry.objects.first(), self.plot, self.char1)
        self.assertIn(self.name, self._page("/plots/"))

    def test_seeding_again_keeps_one_quiet_plot(self):
        from django.core.management import call_command

        from evennia_plots.models import ArcCurrencyPeriod, PlotThread
        from evennia_plots.quiet import only_quiet

        call_command("seed_sandbox", verbosity=0)
        quiet = only_quiet(PlotThread.objects.all())
        self.assertEqual([plot.name for plot in quiet], [self.name])
        self.assertEqual(ArcCurrencyPeriod.objects.filter(ended_at=None).count(), 1)


class TestArcEndings(SeededSandboxMixin, EvenniaTest):
    """Plots that join and end with their arc, with every partner installed."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        from evennia_plots.models import PlotArc, PlotThread

        self.arc = PlotArc.create_arc("The Long Night", self.char1)
        self.storm = PlotThread.objects.get(name=content.PLOT_THREAD["name"])
        self.storm.arc = self.arc
        self.storm.save(update_fields=["arc"])

    def _conclude_arc(self):
        """Conclude the arc and type yes, through the game's own command handler."""
        messages, resumed = [], []

        def record(text=None, **kwargs):
            messages.append(str(text[0] if isinstance(text, tuple) else text))

        with (
            mock.patch.object(self.char1, "msg", side_effect=record),
            mock.patch(
                "evennia.commands.cmdhandler.deferLater",
                side_effect=lambda clock, delay, call, *args, **kw: resumed.append(
                    (call, args, kw)
                ),
            ),
        ):
            self.char1.execute_cmd(f"+arc/conclude #{self.arc.arc_number}")
            question = "\n".join(messages)
            self.assertIn("Type yes to go ahead.", question)
            self.storm.refresh_from_db()
            self.assertEqual(self.storm.status, "active")
            messages.clear()
            self.char1.execute_cmd("yes")
            # The handler resumes on the next reactor tick, once the prompt is gone.
            [(call, args, kwargs)] = resumed
            call(*args, **kwargs)
        return question, "\n".join(messages)

    def test_both_settings_ship_off(self):
        self.assertIs(settings.PLOTS_JOIN_CURRENT_ARC, False)
        self.assertIs(settings.PLOTS_ARC_END_CONCLUDES_PLOTS, False)

    @override_settings(PLOTS_JOIN_CURRENT_ARC=True)
    def test_a_new_plot_joins_the_current_arc(self):
        from evennia_plots.models import PlotArc, PlotThread

        PlotArc.objects.filter(is_current=True).update(is_current=False)
        self.arc.is_current = True
        self.arc.save(update_fields=["is_current"])
        plot = PlotThread.create_thread("Salt and Iron", self.char1)
        plot.activate()
        plot.refresh_from_db()
        self.assertEqual(plot.arc, self.arc)

    @override_settings(PLOTS_ARC_END_CONCLUDES_PLOTS=True)
    def test_ending_an_arc_concludes_the_storm_and_reminds_about_lore(self):
        from evennia_lore.models import LoreNotice
        from evennia_plots.models import StoryThread

        with mock.patch("evennia_lore.notices.is_online", return_value=False):
            question, report = self._conclude_arc()
        self.assertIn(self.storm.name, question)
        self.assertIn("Concluded with it:", report)
        self.storm.refresh_from_db()
        self.assertEqual(self.storm.status, "concluded")
        statuses = set(self.storm.story_threads.values_list("status", flat=True))
        self.assertEqual(statuses, {StoryThread.Status.LOOSE_END, StoryThread.Status.DECLINED})
        self.assertTrue(LoreNotice.objects.filter(character=self.char1).exists())

    @override_settings(PLOTS_ARC_END_CONCLUDES_PLOTS=True)
    def test_an_unapproved_payout_keeps_only_its_own_plot_open(self):
        from evennia_plots.models import PlotThread
        from evennia_rp_resources.models import ResourceDefinition
        from evennia_rp_resources.payouts import propose

        unpaid = PlotThread.create_thread("Unpaid", self.char1)
        unpaid.activate()
        unpaid.arc = self.arc
        unpaid.save(update_fields=["arc"])
        resource = ResourceDefinition.objects.filter(archived=False).first()
        propose(self.char1, unpaid.pk, resource.key, 1)
        with self.assertLogs("evennia", "ERROR"):
            _, report = self._conclude_arc()
        self.assertIn(f"+plot/conclude #{unpaid.plot_number}", report)
        unpaid.refresh_from_db()
        self.storm.refresh_from_db()
        self.arc.refresh_from_db()
        self.assertEqual(
            (unpaid.status, self.storm.status, self.arc.status),
            ("active", "concluded", "concluded"),
        )

    def test_the_site_shows_the_planned_end(self):
        from evennia_plots.views import PlotArcEditView

        self.arc.ends_on = date(2027, 1, 15)
        self.arc.save(update_fields=["ends_on"])
        for path in (f"/plots/{self.storm.pk}/", f"/plots/arc/{self.arc.pk}/"):
            with self.subTest(path):
                response = self.client.get(path)
                self.assertContains(response, "Arc ends 15 January 2027")
        request = RequestFactory().get("/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        with mock.patch.object(self.account, "get_all_puppets", return_value=[self.char1]):
            response = PlotArcEditView.as_view()(request, pk=self.arc.pk)
        self.assertIn('value="2027-01-15"', response.render().content.decode())
