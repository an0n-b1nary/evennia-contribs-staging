# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for plots joining the current arc, plots ending with their arc, and end dates.

The views need the web extra, so they are imported inside the tests that use them.
Races between writers are in test_notice_concurrency.py.

EvenniaTest defaults: account/char1 is staff (Developer); account2/char2 isn't.
"""

from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from types import GeneratorType
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.db import DatabaseError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from evennia.utils.ansi import strip_ansi
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest

from evennia_plots import signals, threads
from evennia_plots.commands import CmdArc, CmdPlot
from evennia_plots.integrations.gating import resolve_xp_multiplier
from evennia_plots.models import (
    ArcOutcome,
    ArcPlots,
    ArcPlotsChanged,
    PlotArc,
    PlotParticipant,
    PlotThread,
    StoryThread,
)
from evennia_plots.test_follow_admin import AdminFormMixin
from evennia_plots.test_quiet import WebMixin, backdate

URLS = "evennia_plots.tests"
JOIN = override_settings(PLOTS_JOIN_CURRENT_ARC=True)
CASCADE = override_settings(PLOTS_ARC_END_CONCLUDES_PLOTS=True)
Status = PlotThread.Status


@contextmanager
def receiving(signal, receiver):
    signal.connect(receiver, weak=False)
    try:
        yield
    finally:
        signal.disconnect(receiver)


class ArcMixin:
    def make_arc(self, name="The Long Night", *, current=False, **fields):
        arc = PlotArc.create_arc(name, self.char1)
        for field, value in {"is_current": current, **fields}.items():
            setattr(arc, field, value)
        arc.save()
        return arc

    def make_plot(self, name="The Drowned Bell", arc=None, status=Status.ACTIVE, owner=None):
        """Create a plot in *arc*, reaching *status* with the settings off."""
        plot = PlotThread.create_thread(name, owner or self.char2)
        with override_settings(PLOTS_JOIN_CURRENT_ARC=False):
            if status != Status.PROPOSED:
                plot.activate()
            if status == Status.CONCLUDED:
                plot.conclude()
            elif status == Status.ARCHIVED:
                plot.archive()
        if arc is not None:
            plot.arc = arc
            plot.save(update_fields=["arc"])
        return plot

    def saved(self, plot):
        return PlotThread.objects.get(pk=plot.pk)

    def statuses(self, *plots):
        return [self.saved(plot).status for plot in plots]

    def actions(self, plot):
        return [entry["action"] for entry in self.saved(plot).staff_log]

    def ask(self, args, *answers, before=None):
        """Run +arc and return (questions, messages). before(n) runs before answer n is sent.

        EvenniaCommandTest.call() never shows the question and can't answer two.
        """
        command = CmdArc()
        command.caller = self.char1
        command.session = self.session
        command.account = self.account
        command.cmdstring = "+arc"
        command.raw_string = f"+arc{args}"
        command.args = args
        command.obj = self.char1
        questions, messages = [], []

        def record(text=None, **kwargs):
            messages.append(strip_ansi(text[0] if isinstance(text, tuple) else text))

        with patch.object(self.char1, "msg", side_effect=record):
            self.assertFalse(command.at_pre_cmd())
            command.parse()
            running = command.func()
            if isinstance(running, GeneratorType):
                try:
                    questions.append(next(running))
                    for number, answer in enumerate(answers):
                        if before is not None:
                            before(number)
                        questions.append(running.send(answer))
                except StopIteration:
                    pass
        return questions, messages


# ---------------------------------------------------------------------------
# Joining the current arc
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=URLS)
class JoinCurrentArcTests(ArcMixin, WebMixin, EvenniaCommandTest):
    def activate(self, plot, caller=None):
        return self.call(CmdPlot(), f"/activate #{plot.plot_number}", caller=caller or self.char2)

    def test_off_by_default(self):
        self.make_arc(current=True)
        plot = self.make_plot(status=Status.PROPOSED)
        with CaptureQueriesContext(connection) as queries:
            plot.activate()
        self.assertFalse([q for q in queries if PlotArc._meta.db_table in q["sql"]])
        self.assertIsNone(self.saved(plot).arc)
        other = self.make_plot("Salt and Iron", status=Status.PROPOSED)
        self.assertEqual(
            self.activate(other), f"Plot #{other.plot_number} 'Salt and Iron' is now active."
        )

    def test_off_says_nothing_about_a_linked_arc(self):
        plot = self.make_plot(arc=self.make_arc(), status=Status.PROPOSED)
        self.assertTrue(self.activate(plot).endswith("is now active."))

    @JOIN
    def test_a_new_plot_joins_and_every_surface_names_the_arc(self):
        from evennia_plots.views import PlotDetailView

        arc = self.make_arc(current=True)
        plot = self.make_plot(status=Status.PROPOSED)
        seen = []
        with receiving(
            signals.plot_thread_activated, lambda thread, **kwargs: seen.append(thread.arc)
        ):
            output = self.activate(plot)
        self.assertEqual(seen, [arc])
        self.assertEqual(
            output,
            f"Plot #{plot.plot_number} 'The Drowned Bell' is now active. "
            f"It's part of arc #{arc.arc_number} 'The Long Night'.",
        )
        self.assertEqual(self.saved(plot).arc, arc)
        self.assertIn(
            "The Long Night", self.call(CmdPlot(), f"#{plot.plot_number}", caller=self.char2)
        )
        self.assertIn("The Long Night", self.html(PlotDetailView, pk=plot.pk))

    @JOIN
    def test_only_an_active_story_arc_is_joined(self):
        downtime = PlotArc.ArcType.DOWNTIME
        for name, fields in (
            ("no current arc", {"current": False}),
            ("downtime", {"current": True, "arc_type": downtime}),
            ("archived but still current", {"current": True, "status": PlotArc.Status.ARCHIVED}),
        ):
            with self.subTest(name):
                arc = self.make_arc(**fields)
                plot = self.make_plot(status=Status.PROPOSED)
                self.assertTrue(self.activate(plot).endswith("is now active."))
                self.assertIsNone(self.saved(plot).arc)
                arc.delete()

    @JOIN
    def test_an_unaffiliated_plot_never_joins_later(self):
        plot = self.make_plot(status=Status.PROPOSED)
        plot.activate()
        self.make_arc(current=True)
        self.assertIsNone(self.saved(plot).arc)
        plot.activate()
        self.assertIsNone(self.saved(plot).arc)

    @JOIN
    def test_a_stale_copy_does_not_override_a_linked_arc(self):
        chosen = self.make_arc("Chosen by staff")
        self.make_arc(current=True)
        stale = self.make_plot(status=Status.PROPOSED)
        linked = self.saved(stale)
        linked.arc = chosen
        linked.save(update_fields=["arc"])
        stale.activate()
        self.assertEqual(self.saved(stale).arc, chosen)
        self.assertEqual(stale.arc, chosen)

    def test_a_plot_that_just_ended_is_not_reactivated(self):
        for status in (Status.ARCHIVED, Status.CONCLUDED):
            with self.subTest(status):
                plot = self.make_plot(status=Status.PROPOSED)
                stale = self.saved(plot)
                plot.archive() if status == Status.ARCHIVED else plot.conclude()
                with patch("evennia_plots.commands._resolve_thread", return_value=(stale, None)):
                    output = self.activate(plot)
                self.assertEqual(output, f"Plot is already {status.label}.")
                self.assertEqual(self.statuses(plot), [status])


# ---------------------------------------------------------------------------
# Ending an arc's plots with it
# ---------------------------------------------------------------------------


class CascadeOffTests(ArcMixin, EvenniaCommandTest):
    def test_concluding_an_arc_leaves_its_plots_alone(self):
        arc = self.make_arc(current=True)
        active = self.make_plot(arc=arc)
        proposed = self.make_plot("Salt Road", arc, Status.PROPOSED)
        questions, messages = self.ask(f"/conclude #{arc.arc_number}")
        self.assertEqual(questions, [])
        self.assertEqual(
            messages,
            [
                f"Arc #{arc.arc_number} 'The Long Night' concluded.\n"
                "Plots in this arc that are still active:\n"
                f"  #{active.plot_number} The Drowned Bell"
            ],
        )
        self.assertEqual(self.statuses(active, proposed), [Status.ACTIVE, Status.PROPOSED])
        self.assertEqual(self.actions(active), [])

    def test_the_model_reports_nothing_to_end(self):
        arc = self.make_arc()
        self.make_plot(arc=arc)
        self.assertEqual(arc.plots_to_end(), ArcPlots())
        self.assertEqual(arc.conclude(), ArcOutcome([], [], [], []))


@CASCADE
class CascadeTests(ArcMixin, EvenniaTest):
    def test_each_plot_ends_as_its_status_calls_for(self):
        arc = self.make_arc(current=True)
        active = self.make_plot("Active", arc)
        quiet = backdate(self.make_plot("Quiet", arc), 100)
        proposed = self.make_plot("Proposed", arc, Status.PROPOSED)
        finished = self.make_plot("Finished", arc, Status.CONCLUDED)
        archived = self.make_plot("Archived", arc, Status.ARCHIVED)
        elsewhere = self.make_plot("Elsewhere", self.make_arc("Another arc"))
        untouched = PlotThread.objects.filter(
            pk__in=[finished.pk, archived.pk, elsewhere.pk]
        ).order_by("pk")
        before = list(untouched.values())
        opened = threads.add_thread(active, self.char2, "Open")
        asked = StoryThread.objects.create(
            plot=active, number=9, title="Asked", status=StoryThread.Status.REQUESTED
        )
        active.log_staff_action(self.char1, "earlier entry")
        concluded, retired, currency = [], [], []
        with (
            receiving(
                signals.plot_thread_concluded,
                lambda thread, concluded_by, **kw: concluded.append((thread.pk, concluded_by)),
            ),
            receiving(signals.plot_thread_archived, lambda thread, **kw: retired.append(thread.pk)),
            receiving(
                signals.arc_currency_changed,
                lambda arc, became_current, **kw: currency.append((arc.pk, became_current)),
            ),
        ):
            outcome = arc.conclude(concluded_by=self.char1)

        self.assertEqual(outcome, ArcOutcome([active, quiet], [proposed], [], []))
        self.assertEqual(concluded, [(active.pk, self.char1), (quiet.pk, self.char1)])
        self.assertEqual(retired, [proposed.pk])
        self.assertEqual(currency, [(arc.pk, False)])
        self.assertEqual(arc.status, PlotArc.Status.CONCLUDED)
        arc.refresh_from_db()
        self.assertEqual(arc.status, PlotArc.Status.CONCLUDED)
        self.assertFalse(arc.is_current)
        self.assertEqual(
            self.statuses(active, quiet, proposed),
            [Status.CONCLUDED, Status.CONCLUDED, Status.ARCHIVED],
        )
        self.assertIsNotNone(self.saved(active).concluded_at)
        self.assertEqual(self.saved(active).arc, arc)
        opened.refresh_from_db()
        asked.refresh_from_db()
        self.assertEqual(opened.status, StoryThread.Status.LOOSE_END)
        self.assertEqual(asked.status, StoryThread.Status.DECLINED)
        number = arc.arc_number
        self.assertEqual(self.actions(active), ["earlier entry", f"concluded with arc #{number}"])
        self.assertEqual(self.actions(quiet), [f"concluded with arc #{number}"])
        self.assertEqual(self.actions(proposed), [f"archived with arc #{number}"])
        self.assertEqual(self.saved(active).staff_log[-1]["staff"], self.char1.key)
        self.assertEqual(list(untouched.values()), before)

    def test_a_log_entry_added_by_a_receiver_is_kept(self):
        arc = self.make_arc()
        plot = self.make_plot(arc=arc)

        def add_entry(thread, concluded_by, **kwargs):
            thread.log_staff_action(concluded_by, "partner entry")

        with receiving(signals.plot_thread_concluded, add_entry):
            arc.conclude(self.char1)
        self.assertEqual(
            self.actions(plot), [f"concluded with arc #{arc.arc_number}", "partner entry"]
        )

    def test_a_concluded_plot_keeps_its_arcs_multiplier(self):
        arc = self.make_arc(current=True, xp_mult_thread_bonus=Decimal("2"))
        plot = self.make_plot(arc=arc)
        arc.conclude(self.char1)
        self.make_arc("Next", current=True, xp_mult_thread_bonus=Decimal("0.5"))
        self.assertEqual(resolve_xp_multiplier("thread_bonus", thread=self.saved(plot)), 2)

    @skipUnless(apps.is_installed("evennia_xp"), "Needs evennia-xp")
    @override_settings(
        XP_MULTIPLIER_RESOLVER="evennia_plots.integrations.gating.resolve_xp_multiplier"
    )
    def test_the_weekly_batch_pays_the_arcs_multiplier(self):
        from evennia_plots.integrations.xp import collect_thread_bonuses

        arc = self.make_arc(current=True, xp_mult_thread_bonus=Decimal("2"))
        plot = self.make_plot(arc=arc)
        PlotParticipant.objects.create(
            thread=plot, character=self.char2, character_name=self.char2.key
        )
        with patch.object(PlotThread, "_bonus_xp_checklist", return_value=[(3, "notice")]):
            arc.conclude(self.char1)
        self.make_arc("Next", current=True, xp_mult_thread_bonus=Decimal("0.5"))
        [award] = collect_thread_bonuses(timezone.now() + timedelta(minutes=1))
        self.assertEqual((award.character_id, award.amount), (self.char2.pk, 6))

    def test_a_plot_under_a_day_old_is_still_flagged(self):
        from evennia_plots.integrations import antigaming

        arc = self.make_arc()
        plot = self.make_plot(arc=arc)
        with patch.object(PlotThread, "_bonus_xp_checklist", return_value=[(3, "notice")]):
            arc.conclude(self.char1)
        self.assertEqual(self.saved(plot).bonus_xp_computed, 3)
        with patch.object(antigaming, "_create_job"):
            antigaming.sweep(timezone.now() + timedelta(minutes=1))
        self.assertTrue(self.saved(plot).bonus_xp_flag_reason)

    def test_no_bonus_needs_a_zero_multiplier_and_an_active_plot(self):
        downtime = PlotArc.ArcType.DOWNTIME
        for name, fields, status, expected in (
            ("downtime", {"arc_type": downtime}, Status.ACTIVE, True),
            (
                "downtime at 1x",
                {"arc_type": downtime, "xp_mult_thread_bonus": Decimal("1")},
                Status.ACTIVE,
                False,
            ),
            ("downtime, proposed only", {"arc_type": downtime}, Status.PROPOSED, False),
            ("story at 0x", {"xp_mult_thread_bonus": Decimal("0")}, Status.ACTIVE, True),
            ("story", {}, Status.ACTIVE, False),
        ):
            with self.subTest(name):
                arc = self.make_arc(**fields)
                plot = self.make_plot(arc=arc, status=status)
                self.assertIs(arc.plots_to_end().no_bonus, expected)
                arc.conclude(self.char1)
                self.assertNotEqual(self.statuses(plot), [status])

    def test_changed_plots_refuse_the_whole_conclusion(self):
        arc = self.make_arc(current=True)
        first = self.make_plot("First", arc)
        agreed = arc.plots_to_end()
        second = self.make_plot("Second", arc)
        with self.assertRaises(ArcPlotsChanged) as raised:
            arc.conclude(self.char1, confirmed=agreed)
        self.assertEqual(raised.exception.plots.concluding, (first, second))
        self.assertEqual(self.statuses(first, second), [Status.ACTIVE] * 2)
        arc.refresh_from_db()
        self.assertEqual((arc.status, arc.is_current), (PlotArc.Status.ACTIVE, True))

    def test_only_plots_this_call_concluded_are_returned(self):
        arc = self.make_arc()
        self.make_plot("Earlier", arc, Status.CONCLUDED)
        plot = self.make_plot("Now", arc)
        self.assertEqual(arc.conclude(self.char1).concluded, [plot])
        with self.assertRaisesMessage(ValueError, "is already concluded."):
            arc.conclude(self.char1)
        self.assertEqual(len(self.actions(plot)), 1)

    def test_a_plot_that_ends_or_leaves_before_its_turn_is_left_alone(self):
        arc = self.make_arc()
        first, ended, moved = (self.make_plot(name, arc) for name in ("First", "Ended", "Moved"))

        def interfere(thread, **kwargs):
            if thread.pk == first.pk:
                self.saved(ended).conclude(self.char2)
                PlotThread.objects.filter(pk=moved.pk).update(arc=None)

        with receiving(signals.plot_thread_concluded, interfere):
            outcome = arc.conclude(self.char1)
        self.assertEqual(outcome, ArcOutcome([first], [], [], []))
        self.assertEqual(self.statuses(ended, moved), [Status.CONCLUDED, Status.ACTIVE])
        self.assertEqual(self.actions(ended), [])

    def test_a_plot_that_changes_group_before_its_turn_is_left_alone(self):
        for asked in (True, False):
            with self.subTest(asked=asked):
                arc = self.make_arc(current=True)
                started = self.make_plot("Started", arc, Status.PROPOSED)
                reset = self.make_plot("Reset", arc)
                last = self.make_plot("Last", arc, Status.PROPOSED)

                def interfere(started=started, reset=reset, **kwargs):
                    self.saved(started).activate()
                    PlotThread.objects.filter(pk=reset.pk).update(status=Status.PROPOSED)

                kwargs = {"confirmed": arc.plots_to_end()} if asked else {}
                with receiving(signals.arc_currency_changed, interfere):
                    outcome = arc.conclude(self.char1, **kwargs)
                self.assertEqual(outcome, ArcOutcome([], [last], [], [reset, started]))
                self.assertEqual(
                    [plot.status for plot in outcome.changed], [Status.PROPOSED, Status.ACTIVE]
                )
                self.assertEqual(
                    self.statuses(started, reset, last),
                    [Status.ACTIVE, Status.PROPOSED, Status.ARCHIVED],
                )
                self.assertEqual(self.actions(started) + self.actions(reset), [])
                self.assertEqual(self.saved(started).arc, arc)

    def test_a_failure_rolls_back_only_its_own_plot(self):
        arc = self.make_arc()
        plots = [self.make_plot(name, arc) for name in ("First", "Middle", "Last")]
        opened = threads.add_thread(plots[1], self.char2, "Open")
        road = self.make_plot("Road", arc, Status.PROPOSED)

        def refuse(thread, **kwargs):
            if thread.pk in (plots[1].pk, road.pk):
                raise RuntimeError("Partner refused")

        with (
            receiving(signals.plot_thread_concluded, refuse),
            receiving(signals.plot_thread_archived, refuse),
            self.assertLogs("evennia", "ERROR") as logs,
        ):
            outcome = arc.conclude(self.char1)
        self.assertEqual(outcome, ArcOutcome([plots[0], plots[2]], [], [plots[1], road], []))
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(
            self.statuses(*plots, road),
            [Status.CONCLUDED, Status.ACTIVE, Status.CONCLUDED, Status.PROPOSED],
        )
        self.assertEqual(self.actions(plots[1]) + self.actions(road), [])
        opened.refresh_from_db()
        self.assertEqual(opened.status, StoryThread.Status.OPEN)
        arc.refresh_from_db()
        self.assertEqual(arc.status, PlotArc.Status.CONCLUDED)

    def test_a_failing_currency_receiver_does_not_stop_the_plots(self):
        arc = self.make_arc(current=True)
        plot = self.make_plot(arc=arc)

        def refuse(**kwargs):
            raise RuntimeError("Host receiver failed")

        with receiving(signals.arc_currency_changed, refuse):
            outcome = arc.conclude(self.char1)
        self.assertEqual(outcome.concluded, [plot])

    def test_archiving_an_arc_leaves_its_plots_alone(self):
        arc = self.make_arc()
        active = self.make_plot(arc=arc)
        proposed = self.make_plot("Salt Road", arc, Status.PROPOSED)
        arc.archive()
        self.assertEqual(self.statuses(active, proposed), [Status.ACTIVE, Status.PROPOSED])


@override_settings(PLOTS_JOIN_CURRENT_ARC=True, PLOTS_ARC_END_CONCLUDES_PLOTS=True)
@override_settings(ROOT_URLCONF="evennia_plots.test_follow_admin")
class AdminStatusTests(ArcMixin, AdminFormMixin, EvenniaTest):
    def test_status_edits_trigger_neither_setting(self):
        arc = self.make_arc(current=True)
        member = self.make_plot(arc=arc)
        proposed = self.make_plot("Salt Road", status=Status.PROPOSED)
        self._change(proposed, {"status": Status.ACTIVE})
        self.assertEqual(self.statuses(proposed), [Status.ACTIVE])
        self.assertIsNone(self.saved(proposed).arc)
        self._change(arc, {"status": PlotArc.Status.CONCLUDED})
        arc.refresh_from_db()
        self.assertEqual(arc.status, PlotArc.Status.CONCLUDED)
        self.assertEqual(self.statuses(member), [Status.ACTIVE])


# ---------------------------------------------------------------------------
# Asking staff first
# ---------------------------------------------------------------------------


@CASCADE
class ConfirmationTests(ArcMixin, EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.arc = self.make_arc(current=True)
        self.args = f"/conclude #{self.arc.arc_number}"

    def assertNothingEnded(self, *plots):
        self.arc.refresh_from_db()
        self.assertEqual(self.arc.status, PlotArc.Status.ACTIVE)
        self.assertTrue(self.arc.is_current)
        for plot in plots:
            self.assertEqual(self.saved(plot).status, plot.status)
            self.assertEqual(self.actions(plot), [])

    def test_the_question_lists_every_plot(self):
        bell = self.make_plot("The Drowned Bell", self.arc)
        salt = backdate(self.make_plot("Salt and Iron", self.arc), 100)
        road = self.make_plot("The Salt Road", self.arc, Status.PROPOSED)
        self.make_plot("Finished", self.arc, Status.CONCLUDED)
        [question], messages = self.ask(self.args, "no")
        number = self.arc.arc_number
        since = timezone.localdate(salt.last_activity_at)
        self.assertEqual(
            question,
            f"Concluding arc #{number} 'The Long Night' also ends its plots.\n\n"
            "These 2 active plots will conclude:\n"
            f"  #{bell.plot_number} The Drowned Bell\n"
            f"  #{salt.plot_number} Salt and Iron (quiet, no activity since {since:%Y-%m-%d})\n\n"
            "This proposed plot never started and will be archived:\n"
            f"  #{road.plot_number} The Salt Road\n\n"
            f"To leave a plot out, cancel and use +arc/unlink #{number}=<plot#> first.\n"
            "Type yes to go ahead. Anything else cancels.",
        )
        self.assertEqual(messages, [f"Cancelled. Arc #{number} was not concluded."])
        self.assertNothingEnded(bell, salt, road)

    def test_the_question_warns_when_there_is_no_bonus(self):
        PlotArc.objects.filter(pk=self.arc.pk).update(xp_mult_thread_bonus=0)
        self.make_plot("The Drowned Bell", self.arc)
        [question], _ = self.ask(self.args, "no")
        self.assertIn("This active plot will conclude:", question)
        self.assertIn(
            "It will earn no conclusion bonus, because this arc's Plot Bonus multiplier is 0x.",
            question,
        )
        self.assertNotIn("proposed", question)
        self.make_plot("Salt and Iron", self.arc)
        self.assertIn("They will earn no conclusion bonus", self.ask(self.args, "no")[0][0])

    def test_only_an_explicit_yes_goes_ahead(self):
        plot = self.make_plot(arc=self.arc)
        concluded = []
        with receiving(
            signals.plot_thread_concluded, lambda thread, **kw: concluded.append(thread)
        ):
            for answer in ("no", "", "yep", "yes please", None, "+plot"):
                with self.subTest(answer=answer):
                    _, messages = self.ask(self.args, answer)
                    self.assertEqual(
                        messages, [f"Cancelled. Arc #{self.arc.arc_number} was not concluded."]
                    )
                    self.assertNothingEnded(plot)
        self.assertEqual(concluded, [])

    def test_every_spelling_of_yes(self):
        for answer in ("yes", "Y", " YES "):
            with self.subTest(answer=answer):
                arc = self.make_arc()
                plot = self.make_plot(arc=arc)
                _, messages = self.ask(f"/conclude #{arc.arc_number}", answer)
                self.assertEqual(
                    messages,
                    [
                        f"Arc #{arc.arc_number} 'The Long Night' concluded.\n"
                        f"Concluded with it:\n  #{plot.plot_number} The Drowned Bell"
                    ],
                )
                self.assertEqual(self.statuses(plot), [Status.CONCLUDED])

    def test_through_evennias_own_prompt_helper(self):
        plot = self.make_plot(arc=self.arc)
        output = self.call(CmdArc(), self.args, caller=self.char1, inputs=["yes"])
        self.assertIn("Concluded with it:", output)
        self.assertEqual(self.statuses(plot), [Status.CONCLUDED])

    def test_nothing_to_end_asks_nothing(self):
        self.make_plot("Finished", self.arc, Status.CONCLUDED)
        questions, messages = self.ask(self.args)
        self.assertEqual(questions, [])
        self.assertEqual(messages, [f"Arc #{self.arc.arc_number} 'The Long Night' concluded."])

    def test_a_new_plot_is_shown_before_anything_ends(self):
        plot = self.make_plot(arc=self.arc)
        late = []

        def before(number):
            if number == 0:
                late.append(self.make_plot("Late", self.arc))
            else:
                self.assertNothingEnded(plot, *late)

        questions, messages = self.ask(self.args, "yes", "yes", before=before)
        self.assertEqual(len(questions), 2)
        self.assertNotIn("Late", questions[0])
        self.assertTrue(
            questions[1].startswith(
                "The plots in this arc have changed since you were asked, so nothing has "
                "been done yet.\n\nConcluding arc"
            )
        )
        self.assertIn("Late", questions[1])
        self.assertEqual(len(messages), 1)
        self.assertEqual(self.statuses(plot, *late), [Status.CONCLUDED] * 2)

    def test_a_plot_that_changes_group_is_shown_again(self):
        plot = self.make_plot(arc=self.arc, status=Status.PROPOSED)

        def before(number):
            if number == 0:
                self.saved(plot).activate()

        questions, _ = self.ask(self.args, "yes", "no", before=before)
        self.assertIn("will be archived", questions[0])
        self.assertIn("will conclude", questions[1])
        self.assertEqual(self.statuses(plot), [Status.ACTIVE])

    def test_no_second_question_once_every_plot_has_gone(self):
        plot = self.make_plot(arc=self.arc)
        questions, messages = self.ask(
            self.args,
            "yes",
            before=lambda number: PlotThread.objects.filter(pk=plot.pk).update(arc=None),
        )
        self.assertEqual(len(questions), 1)
        self.assertEqual(messages, [f"Arc #{self.arc.arc_number} 'The Long Night' concluded."])
        self.assertEqual(self.statuses(plot), [Status.ACTIVE])

    def test_everything_is_checked_again_after_the_answer(self):
        number = self.arc.arc_number
        plot = self.make_plot(arc=self.arc)
        with patch("evennia_plots.commands.is_plot_staff", side_effect=[True, False]):
            _, messages = self.ask(self.args, "yes")
        self.assertEqual(messages, ["You do not have permission to use +arc."])
        self.assertNothingEnded(plot)

        with patch.object(PlotArc, "conclude", side_effect=DatabaseError("busy")):
            _, messages = self.ask(self.args, "yes")
        self.assertEqual(
            messages,
            [f"Arc #{number} could not be concluded just now, and nothing has changed. Try again."],
        )
        self.assertNothingEnded(plot)

        concluded = PlotArc.objects.filter(pk=self.arc.pk)
        _, messages = self.ask(
            self.args, "yes", before=lambda _: concluded.update(status="concluded")
        )
        self.assertEqual(messages, [f"Arc #{number} is already concluded."])
        concluded.update(status="active")

        _, messages = self.ask(
            self.args, "yes", before=lambda _: PlotArc.objects.get(pk=self.arc.pk).delete()
        )
        self.assertEqual(messages, [f"Arc #{number} no longer exists."])
        self.assertEqual(self.statuses(plot), [Status.ACTIVE])

    def test_a_plot_activated_after_the_yes_is_reported_not_concluded(self):
        good = self.make_plot("Good", self.arc)
        road = self.make_plot("The Salt Road", self.arc, Status.PROPOSED)
        with receiving(signals.arc_currency_changed, lambda **kw: self.saved(road).activate()):
            [question], [report] = self.ask(self.args, "yes")
        self.assertIn(f"will be archived:\n  #{road.plot_number} The Salt Road", question)
        self.assertEqual(
            report,
            f"Arc #{self.arc.arc_number} 'The Long Night' concluded.\n"
            f"Concluded with it:\n  #{good.plot_number} Good\n"
            "These plots changed status after you said yes, so they were left as they are. "
            "To end one, use the command shown:\n"
            f"  #{road.plot_number} The Salt Road (now Active): "
            f"+plot/conclude #{road.plot_number}",
        )
        self.assertEqual(self.statuses(good, road), [Status.CONCLUDED, Status.ACTIVE])

    def test_the_report_says_how_to_finish_a_failed_plot(self):
        good = self.make_plot("Good", self.arc)
        bad = self.make_plot("Bell Tower", self.arc)
        retired = self.make_plot("Retired", self.arc, Status.PROPOSED)
        stuck = self.make_plot("Stuck", self.arc, Status.PROPOSED)

        def refuse(thread, **kwargs):
            if thread.pk in (bad.pk, stuck.pk):
                raise RuntimeError("Partner refused")

        with (
            receiving(signals.plot_thread_concluded, refuse),
            receiving(signals.plot_thread_archived, refuse),
            self.assertLogs("evennia", "ERROR"),
        ):
            _, [report] = self.ask(self.args, "yes")
        self.assertEqual(
            report,
            f"Arc #{self.arc.arc_number} 'The Long Night' concluded.\n"
            f"Concluded with it:\n  #{good.plot_number} Good\n"
            f"Archived, because they never started:\n  #{retired.plot_number} Retired\n"
            "These plots could not be ended and are unchanged. Try each one with the "
            "command shown, which will say what's wrong:\n"
            f"  #{bad.plot_number} Bell Tower: +plot/conclude #{bad.plot_number}\n"
            f"  #{stuck.plot_number} Stuck: +plot/archive #{stuck.plot_number}",
        )


# ---------------------------------------------------------------------------
# Planned end dates
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=URLS)
class PlannedEndTests(ArcMixin, WebMixin, EvenniaCommandTest):
    def setUp(self):
        super().setUp()
        self.arc = self.make_arc()
        self.plot = self.make_plot(arc=self.arc)
        self.ref = f"#{self.arc.arc_number}"

    def ends(self, value, caller=None):
        return self.call(CmdArc(), f"/ends {self.ref}={value}", caller=caller or self.char1)

    def date(self):
        return PlotArc.objects.get(pk=self.arc.pk).ends_on

    def surfaces(self):
        """Return the text of every page and command that shows the date."""
        from evennia_plots.views import PlotArcDetailView, PlotDetailView

        plot = f"#{self.plot.plot_number}"
        with patch("evennia_plots.commands.uses_screenreader", return_value=True):
            spoken = self.call(CmdPlot(), plot, caller=self.char2)
        return {
            "+arc": self.call(CmdArc(), self.ref, caller=self.char1),
            "+plot": self.call(CmdPlot(), plot, caller=self.char2),
            "+plot (screenreader)": spoken,
            "arc page": self.html(PlotArcDetailView, pk=self.arc.pk),
            "plot page": self.html(PlotDetailView, pk=self.plot.pk),
        }

    def test_the_command_sets_and_clears_the_date(self):
        self.assertEqual(
            self.ends("2027-01-15"),
            f"Arc {self.ref}'s planned end date is 15 January 2027. "
            "It's shown until the arc concludes, and nothing happens on its own.",
        )
        self.assertEqual(self.date(), date(2027, 1, 15))
        self.assertEqual(self.ends("None"), f"Arc {self.ref} has no planned end date.")
        self.assertIsNone(self.date())

    def test_the_command_refuses_anything_else(self):
        self.ends("2027-01-15")
        for value in ("15 January", "2027-02-30", "soon"):
            with self.subTest(value):
                self.assertEqual(
                    self.ends(value),
                    f"'{value}' is not a date. Use YYYY-MM-DD, such as 2027-01-15.",
                )
        usage = "Usage: +arc/ends <#N>=<YYYY-MM-DD>, or +arc/ends <#N>=none to clear the date."
        self.assertEqual(self.ends(""), usage)
        self.assertEqual(self.call(CmdArc(), f"/ends {self.ref}", caller=self.char1), usage)
        self.assertIn("do not have permission", self.ends("none", caller=self.char2))
        with patch("evennia_plots.commands.can_manage_arc", return_value=False):
            self.assertEqual(
                self.ends("none"), "You do not have permission to change this arc's end date."
            )
        self.assertEqual(self.date(), date(2027, 1, 15))

    def test_an_ended_arc_says_the_date_is_not_shown(self):
        for status in (PlotArc.Status.CONCLUDED, PlotArc.Status.ARCHIVED):
            with self.subTest(status):
                PlotArc.objects.filter(pk=self.arc.pk).update(status=status)
                self.assertEqual(
                    self.ends("2027-01-15"),
                    f"Arc {self.ref}'s planned end date is 15 January 2027. "
                    f"It isn't shown, because the arc is {status.label}.",
                )

    def test_the_date_shows_everywhere_until_the_arc_ends(self):
        for name, text in self.surfaces().items():
            with self.subTest(name, date="unset"):
                self.assertNotIn("Arc ends", text)
        PlotArc.objects.filter(pk=self.arc.pk).update(ends_on=date(2027, 1, 15))
        for name, text in self.surfaces().items():
            with self.subTest(name, date="set"):
                self.assertIn("Arc ends 15 January 2027", text)
        for status in (PlotArc.Status.CONCLUDED, PlotArc.Status.ARCHIVED):
            PlotArc.objects.filter(pk=self.arc.pk).update(status=status)
            for name, text in self.surfaces().items():
                with self.subTest(name, status=status):
                    self.assertNotIn("Arc ends", text)

    def test_a_past_date_changes_nothing(self):
        self.ends("2020-01-15")
        self.assertIn("Arc ends 15 January 2020", self.surfaces()["+arc"])
        self.arc.refresh_from_db()
        self.assertEqual(self.arc.status, PlotArc.Status.ACTIVE)
        self.assertEqual(self.statuses(self.plot), [Status.ACTIVE])

    def test_the_create_form_saves_the_date(self):
        from evennia_plots.views import PlotArcCreateView

        fields = {"name": "Spring", "description": "", "arc_type": "story"}
        for value, expected in (("2027-01-15", date(2027, 1, 15)), ("", None)):
            with self.subTest(value):
                response = self.web(
                    PlotArcCreateView,
                    user=self.account,
                    puppet=self.char1,
                    data={**fields, "ends_on": value},
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(PlotArc.objects.order_by("-pk").first().ends_on, expected)

    def test_the_edit_form_shows_keeps_and_clears_the_date(self):
        from evennia_plots.views import PlotArcEditView

        PlotArc.objects.filter(pk=self.arc.pk).update(ends_on=date(2027, 1, 15))
        page = {"user": self.account, "puppet": self.char1, "pk": self.arc.pk}
        html = self.html(PlotArcEditView, **page)
        self.assertRegex(html, r'<input type="date" name="ends_on" value="2027-01-15"')
        fields = {"name": "Renamed", "description": "", "arc_type": "story"}
        self.web(PlotArcEditView, data={**fields, "ends_on": "2027-01-15"}, **page)
        self.arc.refresh_from_db()
        self.assertEqual((self.arc.name, self.arc.ends_on), ("Renamed", date(2027, 1, 15)))
        self.web(PlotArcEditView, data={**fields, "ends_on": ""}, **page)
        self.assertIsNone(self.date())
