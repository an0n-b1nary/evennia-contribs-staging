# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Exercise Plots notices through shared source writes and real Inbox projection."""

from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.db import OperationalError, connection, transaction
from django.test import override_settings
from evennia.utils.create import create_account, create_object
from evennia.utils.test_resources import EvenniaTest

from evennia_links.ignoring import ignore_mode_requested, notify_ignore_policy_changing
from evennia_links.notices import NoticeContext, RouteResult, evaluate
from evennia_plots import notices, threads
from evennia_plots.integrations.notices import PlotNoticeSource, Witnesses, stored_event
from evennia_plots.models import PlotNoticeReceipt, PlotThread, StoryThread

REGISTRY = {"plots": "evennia_plots.integrations.notices.PlotNoticeSource"}
HAS_INBOX = find_spec("evennia_notices") is not None
HAS_SOCIAL = find_spec("evennia_social") is not None
SESSION_LIST = "evennia.server.sessionhandler.SESSIONS.get_sessions"
State = PlotNoticeReceipt.State
Kind = PlotNoticeReceipt.Kind


def connected(account, character):
    session = Mock(logged_in=True)
    session.get_account.return_value = account
    session.get_puppet.return_value = character
    return session


class PlotNoticeFixture(EvenniaTest):
    def setUp(self):
        super().setUp()
        sessions = patch(SESSION_LIST, return_value=[])
        sessions.start()
        self.addCleanup(sessions.stop)
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        self.char2.account = None
        self.requester = create_object(
            "evennia.objects.objects.DefaultCharacter", key="Notice requester", nohome=True
        )
        self.account2.characters.add(self.requester)
        # The default Evennia fixture configures the first character as staff.
        self.plot = PlotThread.create_thread(
            "Confidential plot name",
            self.char1,
            contribution_policy=PlotThread.ContributionPolicy.REQUEST,
        )
        self.plot.activate()

    def request(self, title="Original request"):
        with self.captureOnCommitCallbacks(execute=True):
            return threads.add_thread(self.plot, self.requester, title)

    def puppet(self, character, session):
        with self.captureOnCommitCallbacks(execute=True):
            notices._puppet(character, session=session)


@override_settings(LINKS_NOTICE_SOURCES={})
class StandalonePlotNoticeTests(PlotNoticeFixture):
    def test_follow_fallback_reaches_only_the_connected_exact_character(self):
        from evennia_plots.follows import change_follow
        from evennia_plots.models import PlotUpdate

        change_follow(self.plot, self.char2)
        exact = connected(self.account2, self.char2)
        sibling = connected(self.account2, self.requester)
        with (
            patch(SESSION_LIST, return_value=[exact, sibling]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PlotUpdate.create_update(self.plot, self.char1, "Fallback example")
        exact.msg.assert_called_once()
        sibling.msg.assert_not_called()
        self.assertIn("IC update", exact.msg.call_args.args[0])
        self.assertEqual(
            PlotNoticeReceipt.objects.get(character=self.char2, kind=Kind.FOLLOW).state,
            State.FALLBACK_DELIVERED,
        )

    def test_thread_mute_filters_native_fallback_without_optional_sources(self):
        from evennia.utils.create import create_account, create_object

        from evennia_plots.follows import change_follow, change_mute
        from evennia_plots.models import PlotActivity, PlotNoticeReceipt

        peer_account = create_account("Mute fallback peer", "", "thread-mute-fallback-test")
        peer = create_object("evennia.DefaultCharacter", key="Mute fallback peer", nohome=True)
        peer_account.characters.add(peer)
        change_follow(self.plot, self.char2)
        change_follow(self.plot, peer)
        muted_session = connected(self.account2, self.char2)
        peer_session = connected(peer_account, peer)
        sessions = [muted_session, peer_session]
        with (
            patch(SESSION_LIST, return_value=sessions),
            self.captureOnCommitCallbacks(execute=True),
        ):
            story = threads.add_thread(self.plot, self.char1, "Standalone mute target")
        self.assertEqual(change_mute(self.plot, self.char2, story.number), "muted")
        muted_sends = muted_session.msg.call_count
        peer_sends = peer_session.msg.call_count

        with (
            patch(SESSION_LIST, return_value=sessions),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.resolve(story, self.char1, "A standalone occurrence")

        [resolved] = PlotActivity.objects.filter(thread=story, kind=PlotActivity.Kind.RESOLVED)
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(activity=resolved, character=self.char2).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(activity=resolved, character=peer).exists()
        )
        self.assertEqual(muted_session.msg.call_count, muted_sends)
        self.assertGreater(peer_session.msg.call_count, peer_sends)

    @skipUnless(HAS_INBOX, "Inbox partner is absent")
    def test_disabled_off_snapshot_blocks_restored_transfer(self):
        from evennia_notices.models import DeliveryReceipt, SourcePreference
        from evennia_plots.follows import change_follow
        from evennia_plots.models import PlotUpdate

        change_follow(self.plot, self.char2)
        preference = SourcePreference.objects.create(
            account=self.account2, source="plots", mode="off"
        )
        with override_settings(NOTICES_ENABLED=False), self.captureOnCommitCallbacks(execute=True):
            PlotUpdate.create_update(self.plot, self.char1, "Suppressed follow")
        row = PlotNoticeReceipt.objects.get(character=self.char2, kind=Kind.FOLLOW)
        self.assertEqual(row.state, State.SUPPRESSED)
        self.assertEqual(row.suppressed_accounts, [self.account2.pk])
        preference.mode = "immediate"
        preference.save(update_fields=["mode"])
        with (
            override_settings(LINKS_NOTICE_SOURCES=REGISTRY, NOTICES_ENABLED=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            notices.prepare(NoticeContext(self.account2, self.char2))
        self.assertFalse(DeliveryReceipt.objects.filter(event_id=row.event_key).exists())

    def test_offline_standalone_is_terminal_and_rollback_is_silent(self):
        request = self.request()
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.STANDALONE_OFFLINE)
        puppet = connected(self.account, self.char1)
        with patch(SESSION_LIST, return_value=[puppet]):
            self.puppet(self.char1, puppet)
            with self.captureOnCommitCallbacks(execute=True) as callbacks, transaction.atomic():
                threads.accept(request, self.char1)
                transaction.set_rollback(True)
            self.assertEqual(callbacks, [])
        puppet.msg.assert_not_called()
        request.refresh_from_db()
        self.assertEqual(request.status, StoryThread.Status.REQUESTED)
        self.assertEqual(PlotNoticeReceipt.objects.count(), 1)

    def test_legacy_copy_goes_to_exact_puppet_only(self):
        puppet = connected(self.account, self.char1)
        account_select = connected(self.account, None)
        unrelated = connected(self.account2, self.char1)
        with patch(SESSION_LIST, return_value=[account_select, unrelated, puppet]):
            request = self.request()
            self.puppet(self.char1, puppet)
        puppet.msg.assert_called_once()
        self.assertIn(f"+thread/accept {request.ref}", puppet.msg.call_args.args[0])
        account_select.msg.assert_not_called()
        unrelated.msg.assert_not_called()
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.FALLBACK_DELIVERED)

    def test_session_leaves_after_claim_and_later_puppet_sends_once(self):
        first = connected(self.account, self.char1)
        second = connected(self.account, self.char1)
        presentation = Witnesses.presentation
        with patch(SESSION_LIST, return_value=[first]) as sessions:

            def disconnect(*args, **kwargs):
                sessions.return_value = []
                return presentation(*args, **kwargs)

            with patch.object(Witnesses, "presentation", autospec=True, side_effect=disconnect):
                self.request()
            first.msg.assert_not_called()
            self.assertEqual(PlotNoticeReceipt.objects.get().state, State.PENDING)
            sessions.return_value = [second]
            self.puppet(self.char1, second)
            self.puppet(self.char1, second)
        second.msg.assert_called_once()
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.FALLBACK_DELIVERED)

    def test_unpuppet_during_last_witness_load_does_not_reach_socket(self):
        first = connected(self.account, self.char1)
        replacement = connected(self.account, self.char1)
        boundary = notices._write_boundary
        status = Witnesses.status

        def race(*args):
            def unpuppet(*args):
                first.get_puppet.return_value = None
                return status(*args)

            with patch.object(Witnesses, "status", autospec=True, side_effect=unpuppet):
                return boundary(*args)

        with patch(SESSION_LIST, return_value=[first]) as sessions:
            with patch.object(notices, "_write_boundary", side_effect=race):
                self.request()
            first.msg.assert_not_called()
            self.assertEqual(PlotNoticeReceipt.objects.get().state, State.PENDING)
            sessions.return_value = [replacement]
            self.puppet(self.char1, replacement)
        replacement.msg.assert_called_once()
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.FALLBACK_DELIVERED)

    def test_missing_writer_can_retry_and_second_connection_can_succeed(self):
        first = connected(self.account, self.char1)
        first.msg = None
        with patch(SESSION_LIST, return_value=[first]) as sessions:
            self.request()
            self.assertEqual(PlotNoticeReceipt.objects.get().state, State.PENDING)
            first.msg = Mock(side_effect=OSError)
            second = connected(self.account, self.char1)
            sessions.return_value = [first, second]
            self.puppet(self.char1, second)
        first.msg.assert_called_once()
        second.msg.assert_called_once()
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.FALLBACK_DELIVERED)

    def test_uncertain_is_only_for_started_writes_and_finalizer_retries_without_send(self):
        first = connected(self.account, self.char1)
        first.msg.side_effect = OSError
        finalize = notices._finalize

        def locked_once(*args, **kwargs):
            if finalizer.call_count == 1 and connection.vendor == "sqlite":
                raise OperationalError("database is locked")
            return finalize(*args, **kwargs)

        with (
            patch(SESSION_LIST, return_value=[first]),
            patch.object(notices, "_finalize", side_effect=locked_once) as finalizer,
        ):
            self.request()
            self.puppet(self.char1, first)
        first.msg.assert_called_once()
        self.assertEqual(finalizer.call_count, 2 if connection.vendor == "sqlite" else 1)
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.UNCERTAIN)

    def test_exhausted_finalizer_retries_never_repeat_a_known_write(self):
        first = connected(self.account, self.char1)
        second = connected(self.account, self.char1)
        no_call = connected(self.account, self.char1)
        no_call.msg = None
        with (
            patch(SESSION_LIST, return_value=[no_call]) as sessions,
            patch.object(notices, "_finalize", side_effect=OperationalError("database is locked")),
        ):
            pending = self.request("No transport")
            self.assertEqual(PlotNoticeReceipt.objects.get(thread=pending).state, State.ATTEMPTING)
            sessions.return_value = [first]
            delivered = self.request("Known write")
            self.assertEqual(
                PlotNoticeReceipt.objects.get(thread=delivered).state, State.ATTEMPTING
            )
        first.msg.assert_called_once()
        with patch(SESSION_LIST, return_value=[second]):
            self.puppet(self.char1, second)
            self.puppet(self.char1, second)
        second.msg.assert_called_once()
        self.assertIn(pending.ref, second.msg.call_args.args[0])
        self.assertEqual(
            set(PlotNoticeReceipt.objects.values_list("state", flat=True)),
            {State.FALLBACK_DELIVERED},
        )

    def test_legacy_closed_but_requested_rows_can_be_declined_and_withdrawn(self):
        decline = self.request()
        withdraw = self.request("Withdraw this old request")
        PlotThread.objects.filter(pk=self.plot.pk).update(status=PlotThread.Status.ARCHIVED)
        with self.assertRaises(threads.ThreadError):
            threads.accept(decline, self.char1)
        with self.captureOnCommitCallbacks(execute=True):
            threads.decline(decline, self.char1)
            before = withdraw.ref
            self.assertEqual(threads.withdraw(withdraw, self.requester), before)
        self.assertEqual(decline.status, StoryThread.Status.DECLINED)
        self.assertEqual(PlotNoticeReceipt.objects.filter(kind=Kind.DECLINE).count(), 1)

    def test_transient_keeps_emission_and_pending_ignore_masks(self):
        target = create_object("evennia.DefaultCharacter", key="Ignored transient", nohome=True)
        puppet = connected(self.account2, target)
        ignored = True

        def ignore(sender, viewer, sender_object, kind, **kwargs):
            if ignored and viewer == self.account2 and sender_object == self.char1:
                return "hide"
            return None

        ignore_mode_requested.connect(ignore)
        self.addCleanup(ignore_mode_requested.disconnect, ignore)
        with patch(SESSION_LIST, return_value=[puppet]):
            with self.captureOnCommitCallbacks(execute=True):
                threads.add_owner(self.plot, self.char1, target)
                ignored = False
            puppet.msg.assert_not_called()
            threads.remove_owner(self.plot, self.char1, target)

            # The viewer was eligible at emission, but the socket could not
            # send; a later ignore and unignore must survive the pending retry.
            writer = puppet.msg
            puppet.msg = None
            with self.captureOnCommitCallbacks(execute=True):
                threads.add_owner(self.plot, self.char1, target)
            ignored = True
            with self.captureOnCommitCallbacks(execute=True):
                notify_ignore_policy_changing(self.account2, "notices")
                ignored = False
            puppet.msg = writer
            self.puppet(target, puppet)
        writer.assert_not_called()
        self.assertFalse(PlotNoticeReceipt.objects.exists())

    def test_transient_suppression_after_render_is_consumed_without_a_write(self):
        target = create_object("evennia.DefaultCharacter", key="Transient write gate", nohome=True)
        puppet = connected(self.account2, target)
        presentation = Witnesses.presentation
        ignored = False

        def ignore(sender, viewer, sender_object, kind, **kwargs):
            if ignored and viewer == self.account2:
                return "hide"
            return None

        def changed(*args, **kwargs):
            nonlocal ignored
            ignored = True
            return presentation(*args, **kwargs)

        ignore_mode_requested.connect(ignore)
        self.addCleanup(ignore_mode_requested.disconnect, ignore)
        with patch(SESSION_LIST, return_value=[puppet]):
            with (
                patch.object(Witnesses, "presentation", autospec=True, side_effect=changed),
                self.captureOnCommitCallbacks(execute=True),
            ):
                threads.add_owner(self.plot, self.char1, target)
            ignored = False
            self.puppet(target, puppet)
        puppet.msg.assert_not_called()

    def test_real_guest_is_transient_and_checks_latest_authenticated_identity(self):
        guest = create_account(
            "Plot guest",
            "plot-guest@fixture.test",
            "twenty-giant-falcons-83",
            typeclass="evennia.DefaultGuest",
        )
        target = create_object("evennia.DefaultCharacter", key="Guest target", nohome=True)
        target.account = guest
        puppet = connected(guest, target)
        with (
            patch(SESSION_LIST, return_value=[puppet]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.add_owner(self.plot, self.char1, target)
        puppet.msg.assert_called_once()
        self.assertFalse(PlotNoticeReceipt.objects.exists())

        threads.remove_owner(self.plot, self.char1, target)
        puppet.msg.reset_mock()
        with (
            patch(SESSION_LIST, return_value=[puppet]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.add_owner(self.plot, self.char1, target)
            puppet.get_account.return_value = self.account2
        puppet.msg.assert_not_called()
        self.assertFalse(PlotNoticeReceipt.objects.exists())

    def test_nonroster_puppet_is_transient_and_roster_appearance_aborts_send(self):
        target = create_object("evennia.DefaultCharacter", key="Nonroster target", nohome=True)
        puppet = connected(self.account, target)
        select = connected(self.account, None)
        with (
            patch(SESSION_LIST, return_value=[puppet, select]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.add_owner(self.plot, self.char1, target)
        puppet.msg.assert_called_once()
        select.msg.assert_not_called()
        self.assertFalse(PlotNoticeReceipt.objects.exists())

        threads.remove_owner(self.plot, self.char1, target)
        puppet.msg.reset_mock()
        with (
            patch(SESSION_LIST, return_value=[puppet]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.add_owner(self.plot, self.char1, target)
            self.account2.characters.add(target)
        puppet.msg.assert_not_called()
        self.assertFalse(PlotNoticeReceipt.objects.exists())


@skipUnless(HAS_INBOX, "Inbox physically absent")
@override_settings(LINKS_NOTICE_SOURCES=REGISTRY, NOTICES_ENABLED=True)
class InboxPlotNoticeTests(PlotNoticeFixture):
    def project(self, account=None, character=None):
        from evennia_notices.services import project

        return project(NoticeContext(account or self.account, character or self.char1))

    def test_request_fanout_records_owner_generation_and_exact_character(self):
        with self.captureOnCommitCallbacks(execute=True):
            second_owner = threads.add_owner(self.plot, self.char1, self.char2)
        request = self.request()
        rows = PlotNoticeReceipt.objects.filter(kind=Kind.REQUEST, thread=request)
        self.assertEqual(
            set(rows.values_list("character_id", flat=True)), {self.char1.pk, self.char2.pk}
        )
        self.assertTrue(rows.filter(owner=second_owner).exists())
        self.assertEqual(len(self.project()), 1)
        self.assertEqual(len(self.project(self.account2, self.char2)), 2)
        self.assertFalse(self.project(self.account2, self.requester))
        from evennia_notices.services import project

        self.assertFalse(project(NoticeContext(self.account)))
        threads.remove_owner(self.plot, self.char1, self.char2)
        with self.captureOnCommitCallbacks(execute=True):
            replacement = threads.add_owner(self.plot, self.char1, self.char2)
        self.assertNotEqual(second_owner.pk, replacement.pk)
        self.assertFalse(rows.filter(owner=replacement).exists())
        self.assertEqual(len(self.project(self.account2, self.char2)), 1)

    def test_explicit_decisions_follow_lifecycle_and_permission(self):
        accepted = self.request()
        declined = self.request("Other request")
        silent = self.request("Unanswered request")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertIs(threads.accept(accepted, self.char1), accepted)
            threads.decline(declined, self.char1, "Private decision prose")
        self.assertEqual(accepted.status, StoryThread.Status.OPEN)
        self.plot.archive()
        accepted.refresh_from_db()
        silent.refresh_from_db()
        self.assertEqual(accepted.status, StoryThread.Status.LOOSE_END)
        self.assertEqual(silent.status, StoryThread.Status.DECLINED)
        self.assertIsNone(silent.decided_by_id)
        self.assertFalse(
            [
                item
                for item in self.project()
                if any(event.payload["kind"] != Kind.FOLLOW for event in item.events)
            ]
        )
        projected = self.project(self.account2, self.requester)
        self.assertEqual(len(projected), 2)
        self.assertNotIn("Private decision prose", repr([item.text for item in projected]))
        self.plot.privacy = PlotThread.Privacy.PRIVATE
        self.plot.save(update_fields=["privacy"])
        self.assertFalse(self.project(self.account2, self.requester))

    def test_private_inbox_text_uses_only_safe_commands_and_rechecks_deleted_actor(self):
        request = self.request("Secret request title")
        self.plot.privacy = PlotThread.Privacy.PRIVATE
        self.plot.save(update_fields=["privacy"])
        [item] = self.project()
        self.assertIn("private plot", item.text)
        for secret in ("Confidential plot name", "Secret request title", self.requester.key):
            self.assertNotIn(secret, item.text)
        self.assertEqual(item.actions[0][1], f"+thread {request.ref}")
        self.assertIsNone(item.actions[0][2])
        self.account2.characters.remove(self.requester)
        self.requester.delete()
        self.assertFalse(self.project())

    def test_retry_transfers_quietly_and_offline_standalone_never_transfers(self):
        from evennia_notices.models import DeliveryReceipt, SourcePreference

        with override_settings(NOTICES_ENABLED=False):
            self.request("Offline with no backend")
        with patch.object(notices, "notify", return_value=RouteResult("retry")):
            request = self.request("Active backend deferred")
        SourcePreference.objects.create(account=self.account, source="plots", mode="immediate")
        puppet = connected(self.account, self.char1)
        with (
            patch(SESSION_LIST, return_value=[puppet]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            notices.prepare(NoticeContext(self.account, self.char1, puppet))
        puppet.msg.assert_not_called()
        receipt = DeliveryReceipt.objects.get(source="plots")
        self.assertEqual(receipt.event_id, PlotNoticeReceipt.objects.get(thread=request).event_key)
        self.assertEqual(receipt.transfer_id, receipt.event_id)
        self.assertEqual(
            set(PlotNoticeReceipt.objects.values_list("state", flat=True)),
            {State.INBOX, State.STANDALONE_OFFLINE},
        )

    def test_backend_restoration_between_claim_and_write_transfers_quietly(self):
        from django.conf import settings

        from evennia_notices.models import DeliveryReceipt

        puppet = connected(self.account, self.char1)
        presentation = Witnesses.presentation

        def restore(*args, **kwargs):
            settings.NOTICES_ENABLED = True
            return presentation(*args, **kwargs)

        with (
            override_settings(NOTICES_ENABLED=False),
            patch(SESSION_LIST, return_value=[puppet]),
        ):
            with patch.object(Witnesses, "presentation", autospec=True, side_effect=restore):
                request = self.request()
            puppet.msg.assert_not_called()
            self.assertEqual(PlotNoticeReceipt.objects.get(thread=request).state, State.PENDING)
            with self.captureOnCommitCallbacks(execute=True):
                notices.prepare(NoticeContext(self.account, self.char1, puppet))
        puppet.msg.assert_not_called()
        row = PlotNoticeReceipt.objects.get(thread=request)
        self.assertEqual(row.state, State.INBOX)
        self.assertEqual(DeliveryReceipt.objects.get(source="plots").transfer_id, row.event_key)

    def test_broken_binding_never_falls_back_even_with_connected_character(self):
        puppet = connected(self.account, self.char1)
        with (
            override_settings(LINKS_NOTICE_SOURCES={"plots": "missing.module.Plots"}),
            patch(SESSION_LIST, return_value=[puppet]),
        ):
            self.request()
        puppet.msg.assert_not_called()
        self.assertEqual(PlotNoticeReceipt.objects.get().state, State.PENDING)

    def test_live_immediate_off_and_clear_dont_change_source_state(self):
        from evennia_notices.models import DeliveryReceipt, SourcePreference
        from evennia_notices.services import mutate

        puppet = connected(self.account, self.char1)
        SourcePreference.objects.create(account=self.account, source="plots", mode="immediate")
        with patch(SESSION_LIST, return_value=[puppet]):
            request = self.request()
        puppet.msg.assert_called_once()
        [item] = self.project()
        mutate(NoticeContext(self.account, self.char1), item.notice.public_ref, "clear")
        self.assertFalse(self.project())
        self.assertEqual(PlotNoticeReceipt.objects.get(thread=request).state, State.INBOX)
        self.assertEqual(
            StoryThread.objects.get(pk=request.pk).status, StoryThread.Status.REQUESTED
        )
        SourcePreference.objects.filter(account=self.account).update(mode="off")
        self.request("Off preference")
        self.assertEqual(DeliveryReceipt.objects.filter(source="plots").count(), 2)
        self.assertEqual(PlotNoticeReceipt.objects.latest("pk").state, State.SUPPRESSED)

    def test_real_compactor_rolls_up_independent_requests_and_safe_survivors(self):
        with override_settings(NOTICES_ROUTINE_LIMIT=1):
            first = self.request("Compacted Secret A")
            second = self.request("Compacted Secret B")
            [item] = self.project()
            self.assertEqual(len(item.events), 2)
            self.assertEqual(item.text, "There is new plot activity.")
            threads.withdraw(first, self.requester)
            [item] = self.project()
            self.assertEqual(len(item.events), 1)
            self.assertIn(second.ref, item.text)

    def test_failed_fanout_route_keeps_other_owner_and_recovers_quietly(self):
        with self.captureOnCommitCallbacks(execute=True):
            threads.add_owner(self.plot, self.char1, self.char2)
        notify = notices.notify

        def fail_one(character, **kwargs):
            if character == self.char1:
                raise RuntimeError("One recipient deferred")
            return notify(character, **kwargs)

        with patch.object(notices, "notify", side_effect=fail_one):
            self.request()
        self.assertEqual(
            PlotNoticeReceipt.objects.get(kind=Kind.REQUEST, character=self.char1).state,
            State.PENDING,
        )
        self.assertEqual(
            PlotNoticeReceipt.objects.get(kind=Kind.REQUEST, character=self.char2).state,
            State.INBOX,
        )
        with self.captureOnCommitCallbacks(execute=True):
            notices.prepare(NoticeContext(self.account, self.char1))
        self.assertEqual(len(self.project()), 1)

    @skipUnless(HAS_SOCIAL, "Social physically absent")
    def test_ignore_snapshots_before_unignore_preserve_other_roster_viewer(self):
        from evennia_social import ignore

        shared = create_account(
            "Other plot viewer", "plot-viewer@fixture.test", "twenty-giant-falcons-83"
        )
        shared.characters.add(self.char1)
        self.account.permissions.clear()
        self.account2.permissions.clear()
        self.account.is_superuser = False
        self.account.save(update_fields=["is_superuser"])
        ignore.set_entry(self.account, self.requester)
        first = self.request("Ignored while emitted")
        ignore.remove_entry(self.account, self.requester)
        with patch.object(notices, "notify", return_value=RouteResult("retry")):
            pending = self.request("Ignored during pending")
        ignore.set_entry(self.account, self.requester)
        ignore.remove_entry(self.account, self.requester)
        with self.captureOnCommitCallbacks(execute=True):
            notices.prepare(NoticeContext(shared, self.char1))
        self.assertFalse(self.project())
        self.assertEqual(len(self.project(shared, self.char1)), 2)
        for request in (first, pending):
            self.assertEqual(
                PlotNoticeReceipt.objects.get(thread=request).suppressed_accounts, [self.account.pk]
            )

    def test_nonroster_with_inbox_uses_only_exact_transient_connection(self):
        from evennia_notices.models import DeliveryReceipt

        target = create_object("evennia.DefaultCharacter", key="Unrostered owner", nohome=True)
        puppet = connected(self.account, target)
        wrong_puppet = connected(self.account, self.char1)
        with (
            patch(SESSION_LIST, return_value=[puppet, wrong_puppet]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.add_owner(self.plot, self.char1, target)
        puppet.msg.assert_called_once()
        wrong_puppet.msg.assert_not_called()
        self.assertFalse(PlotNoticeReceipt.objects.exists())
        self.assertFalse(DeliveryReceipt.objects.filter(source="plots").exists())

        threads.remove_owner(self.plot, self.char1, target)
        self.account2.characters.add(target)
        puppet.msg.reset_mock()
        with (
            patch(SESSION_LIST, return_value=[puppet]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            threads.add_owner(self.plot, self.char1, target)
        puppet.msg.assert_not_called()
        self.assertEqual(len(self.project(self.account2, target)), 1)
        self.assertFalse(self.project(self.account2, self.char2))

    def test_policy_failure_defers_only_the_affected_actor_dispatch(self):
        failing_actor = self.requester

        def broken_actor(sender, viewer, sender_object, kind, **kwargs):
            if sender_object == failing_actor:
                return object()
            return None

        ignore_mode_requested.connect(broken_actor)
        self.addCleanup(ignore_mode_requested.disconnect, broken_actor)
        affected = self.request()
        with self.captureOnCommitCallbacks(execute=True):
            unaffected = threads.add_thread(self.plot, self.char2, "Other actor")
        self.assertEqual(PlotNoticeReceipt.objects.get(thread=affected).state, State.PENDING)
        self.assertEqual(PlotNoticeReceipt.objects.get(thread=unaffected).state, State.INBOX)
        [item] = self.project()
        self.assertIn(unaffected.ref, item.text)
        ignore_mode_requested.disconnect(broken_actor)
        with self.captureOnCommitCallbacks(execute=True):
            notices.prepare(NoticeContext(self.account, self.char1))
        self.assertEqual(len(self.project()), 2)

    def test_system_checks_missing_witness_individually(self):
        first = self.request()
        second = self.request()
        rows = list(PlotNoticeReceipt.objects.all())
        first.created_by = None
        first.save(update_fields=["created_by"])
        outcomes = evaluate(
            PlotNoticeSource(), [stored_event(row) for row in rows], NoticeContext(None)
        )
        self.assertEqual(outcomes[rows[0].event_key].status, "invalid")
        self.assertEqual(outcomes[rows[1].event_key].reason, "context")
        self.assertEqual(second.status, StoryThread.Status.REQUESTED)


@skipUnless(HAS_INBOX, "Inbox partner is absent")
@override_settings(LINKS_NOTICE_SOURCES=REGISTRY, NOTICES_ENABLED=True)
class PlotFollowInboxTests(PlotNoticeFixture):
    def setUp(self):
        super().setUp()
        from evennia_plots import follows

        follows.change_follow(self.plot, self.char2)

    def update(self, plot=None, *, note=False):
        from evennia_plots.models import PlotUpdate

        with self.captureOnCommitCallbacks(execute=True):
            return PlotUpdate.create_update(
                plot or self.plot,
                self.char1,
                "Private creative text",
                update_type="ooc" if note else "ic",
            )

    def test_a_story_edit_uses_the_plots_preference_and_groups(self):
        from evennia_notices.models import SourcePreference
        from evennia_notices.services import project
        from evennia_plots.story import save_story

        def save(text):
            with self.captureOnCommitCallbacks(execute=True):
                save_story(self.plot, self.char1, text)

        context = NoticeContext(self.account2, self.char2)
        preference = SourcePreference.objects.create(
            account=self.account2, source="plots", mode="off"
        )
        save("Private creative text")
        self.assertFalse(project(context, source="plots"))
        preference.mode = "summary"
        preference.save(update_fields=["mode"])
        save("More creative text")
        [item] = project(context, source="plots")
        self.assertIn("Story so far updated", item.text)
        self.assertNotIn("creative text", item.text)
        save("Yet more creative text")
        [item] = project(context, source="plots")
        self.assertEqual(item.text, f"2 new plot changes on #{self.plot.plot_number}.")

    def test_follow_batch_rechecks_each_constituent_and_hints_once(self):
        from datetime import timedelta

        from django.utils import timezone

        from evennia_notices.models import DeliveryReceipt, RoutineGroupWindow, SourcePreference
        from evennia_notices.services import mutate, project, summarize

        SourcePreference.objects.create(account=self.account2, source="plots", mode="immediate")
        first = connected(self.account2, self.char2)
        second = connected(self.account2, self.char2)
        sibling = connected(self.account2, self.requester)
        first.msg.side_effect = RuntimeError("first write failed")
        context = NoticeContext(self.account2, self.char2)
        with patch(SESSION_LIST, return_value=[first, second, sibling]):
            self.update()
            self.update(note=True)  # char2 does not have OOC access
            original = project(context)[0]
            mutate(context, original.notice.public_ref, "clear")
            self.update()
            [item] = project(context)
            self.assertEqual(item.notice.public_ref, original.notice.public_ref)
            self.assertEqual(len(item.events), 1)
            first.msg.assert_called_once()
            second.msg.assert_called_once()
            sibling.msg.assert_not_called()
            self.assertEqual(summarize(context), (1, 0))
            window = RoutineGroupWindow.objects.get(recipient__character=self.char2, source="plots")
            original_envelope = window.envelope
            original_envelope_id = original_envelope.pk
            original_envelope.delete()
            self.update()
            replacement = RoutineGroupWindow.objects.get(pk=window.pk)
            self.assertNotEqual(replacement.envelope_id, original_envelope_id)
            self.assertEqual(replacement.expires_at, window.expires_at)
            first.msg.assert_called_once()
            second.msg.assert_called_once()
            RoutineGroupWindow.objects.filter(pk=window.pk).update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
            self.update()
            self.assertEqual(second.msg.call_count, 2)
        self.assertEqual(
            DeliveryReceipt.objects.filter(source="plots", recipient__character=self.char2).count(),
            4,
        )

    def test_thread_mute_filters_new_claims_and_preserves_queued_delivery(self):
        from evennia_notices.models import DeliveryReceipt, NoticeEvent, SourcePreference
        from evennia_notices.services import project
        from evennia_plots.follows import change_follow, change_mute
        from evennia_plots.models import PlotActivity

        SourcePreference.objects.create(account=self.account2, source="plots", mode="immediate")
        with (
            patch("evennia_plots.notices._safe_route"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            story = threads.add_thread(self.plot, self.char1, "Mute lifecycle")
        [queued] = PlotNoticeReceipt.objects.filter(
            character=self.char2, thread=story, activity__kind="opened"
        )
        self.assertEqual(queued.state, State.PENDING)
        original_id, original_key = queued.pk, queued.event_key
        self.assertFalse(DeliveryReceipt.objects.filter(event_id=original_key).exists())

        self.assertEqual(change_mute(self.plot, self.char2, story.number), "muted")
        with self.captureOnCommitCallbacks(execute=True):
            threads.resolve(story, self.char1, "A new occurrence while muted")
            sibling = threads.add_thread(self.plot, self.char1, "Unmuted sibling")
        self.assertTrue(PlotActivity.objects.filter(thread=story, kind="resolved").exists())
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(
                character=self.char2, thread=story, activity__kind="resolved"
            ).exists()
        )

        override = threads.add_thread(self.plot, self.char1, "Explicit override")
        change_follow(self.plot, self.char2, override)
        change_mute(self.plot, self.char2, override.number)
        with self.captureOnCommitCallbacks(execute=True):
            threads.resolve(override, self.char1, "Explicit follow remains active")
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                character=self.char2, thread=override, activity__kind="resolved"
            ).exists()
        )
        change_follow(self.plot, self.char2, override, follow=False)
        with self.captureOnCommitCallbacks(execute=True):
            threads.reopen(override, self.char1)
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(
                character=self.char2, thread=override, activity__kind="reopened"
            ).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                character=self.char2, thread=sibling, activity__kind="opened"
            ).exists()
        )

        with self.captureOnCommitCallbacks(execute=True):
            notices.prepare(NoticeContext(self.account2, self.char2))
        queued.refresh_from_db()
        self.assertEqual(
            (queued.pk, queued.event_key, queued.state), (original_id, original_key, State.INBOX)
        )
        self.assertTrue(DeliveryReceipt.objects.filter(event_id=original_key).exists())
        self.assertTrue(
            NoticeEvent.objects.filter(
                event_id=original_key,
                notice__source="plots",
                notice__recipient__character=self.char2,
            ).exists()
        )
        queued_projection = project(NoticeContext(self.account2, self.char2), source="plots")
        self.assertTrue(
            any(
                event.event_id == original_key
                for item in queued_projection
                for event in item.events
            )
        )

        self.assertEqual(change_mute(self.plot, self.char2, story.number, mute=False), "unmuted")
        with self.captureOnCommitCallbacks(execute=True):
            threads.reopen(story, self.char1)
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                character=self.char2, thread=story, activity__kind="reopened"
            ).exists()
        )
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(
                character=self.char2, thread=story, activity__kind="resolved"
            ).exists()
        )

    @override_settings(NOTICES_ROUTINE_LIMIT=1)
    def test_off_snapshot_survives_a_protected_window_retry_and_quiet_transfer(self):
        from datetime import timedelta

        from django.utils import timezone

        from evennia_notices.models import DeliveryReceipt, RoutineGroupWindow, SourcePreference
        from evennia_notices.services import mutate, project, summarize
        from evennia_plots.follows import change_follow

        self.account.characters.add(self.char2)
        SourcePreference.objects.create(account=self.account, source="plots", mode="off")
        SourcePreference.objects.create(account=self.account2, source="plots", mode="summary")
        blocker = PlotThread.create_thread("Protected plot", self.char1)
        blocker.activate()
        change_follow(blocker, self.char2)
        self.update(blocker)
        self.update(self.plot)
        row = PlotNoticeReceipt.objects.get(plot=self.plot, character=self.char2, kind=Kind.FOLLOW)
        self.assertEqual(row.suppressed_accounts, [self.account.pk])
        self.assertEqual(row.state, State.PENDING)
        self.assertFalse(DeliveryReceipt.objects.filter(event_id=row.event_key).exists())

        SourcePreference.objects.filter(account=self.account, source="plots").update(
            mode="immediate"
        )
        RoutineGroupWindow.objects.filter(recipient__character=self.char2).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        # Free the existing slot by acknowledging the existing eligible plot.
        allowed = NoticeContext(self.account2, self.char2)
        [original] = project(allowed)
        mutate(allowed, original.notice.public_ref, "clear")
        denied = NoticeContext(self.account, self.char2)
        socket_a = connected(self.account, self.char2)
        socket_b = connected(self.account2, self.char2)
        with (
            patch(SESSION_LIST, return_value=[socket_a, socket_b]),
            self.captureOnCommitCallbacks(execute=True),
        ):
            notices.prepare(allowed)
        row.refresh_from_db()
        receipt = DeliveryReceipt.objects.get(event_id=row.event_key)
        self.assertEqual(receipt.transfer_id, receipt.event_id)
        self.assertEqual(row.state, State.INBOX)
        self.assertEqual(row.suppressed_accounts, [self.account.pk])
        [item] = project(allowed)
        self.assertEqual(len(item.events), 1)
        self.assertFalse(project(denied))
        self.assertEqual(summarize(denied), (0, 0))
        self.assertFalse(project(denied, public_ref=item.notice.public_ref))
        for verb in ("read", "clear"):
            with self.assertRaises(ValueError):
                mutate(denied, item.notice.public_ref, verb)
        socket_a.msg.assert_not_called()
        socket_b.msg.assert_not_called()

    def test_event_family_matrix_delivers_one_receipt_for_each_subscribed_character(self):
        from evennia_notices.services import project
        from evennia_plots.follows import change_follow
        from evennia_plots.models import PlotActivity, ThreadLink

        def apply(operation):
            with self.captureOnCommitCallbacks(execute=True):
                return operation()

        request = self.request("Private request subject")
        self.assertFalse(PlotActivity.objects.filter(thread=request).exists())
        story = apply(lambda: threads.add_thread(self.plot, self.char1, "Open subject"))
        unrelated = apply(lambda: threads.add_thread(self.plot, self.char1, "Other subject"))
        change_follow(self.plot, self.char2, story)
        change_follow(self.plot, self.requester, story)
        apply(lambda: threads.accept(request, self.char1))
        apply(lambda: threads.resolve(story, self.char1, "Resolution outside notices"))
        apply(lambda: threads.reopen(story, self.char1))
        apply(lambda: threads.drop(story, self.char1))
        apply(lambda: threads.reopen(story, self.char1))
        self.update()
        self.update(note=True)
        apply(lambda: self.plot.conclude(self.char1))
        sequel = PlotThread.create_thread("Continuation", self.char1)
        sequel.activate()
        apply(lambda: ThreadLink.create_sequel(sequel, self.plot, self.char1))
        apply(lambda: threads.carry(story, self.char1, sequel))
        apply(lambda: self.plot.archive(self.char1))

        expected = {
            "ic",
            "opened",
            "accepted",
            "reopened",
            "resolved",
            "dropped",
            "closed",
            "carried",
            "concluded",
            "archived",
            "sequel",
        }
        rows = PlotNoticeReceipt.objects.filter(
            kind=Kind.FOLLOW,
            character=self.char2,
            plot=self.plot,
        )
        self.assertEqual(set(rows.values_list("activity__kind", flat=True)), expected)
        self.assertEqual(rows.filter(thread=story, activity__kind="reopened").count(), 2)
        self.assertEqual(rows.filter(thread=unrelated, activity__kind="opened").count(), 1)
        story_only = PlotNoticeReceipt.objects.filter(kind=Kind.FOLLOW, character=self.requester)
        self.assertEqual(set(story_only.values_list("thread_id", flat=True)), {story.pk})
        self.assertFalse(rows.filter(activity__kind="ooc").exists())
        self.assertEqual(PlotActivity.objects.filter(plot=sequel, kind="opened").count(), 1)
        [inbox] = project(NoticeContext(self.account2, self.char2), source="plots")
        self.assertEqual(len(inbox.events), rows.count())
        self.assertNotIn("Resolution outside notices", inbox.text)

    def test_four_link_kinds_at_both_scopes_and_immutable_author_provenance(self):
        from django.apps import apps
        from django.utils import timezone

        for app in ("evennia_boards", "evennia_calendar", "evennia_lore", "evennia_scenes"):
            if not apps.is_installed(app):
                self.skipTest(f"Optional partner {app} is absent")
        from evennia_boards.models import Board, Post
        from evennia_calendar.models import CalendarEvent
        from evennia_lore.models import LoreEntry
        from evennia_lore.plot_links import create_link
        from evennia_notices.services import project
        from evennia_plots.follows import change_follow
        from evennia_plots.models import PlotBoardLink, PlotCalendarLink, ScenePlotLink
        from evennia_scenes.models import Scene

        story = threads.add_thread(self.plot, self.char1, "Scope")
        change_follow(self.plot, self.requester, story)
        scene = Scene.objects.create(title="Scoped scene", creator=self.requester)
        board = Board.objects.create(name="Activity board", board_type="ic")
        post = Post.create_post(board, self.requester, "Scoped post", "Subject body")
        calendar = CalendarEvent.objects.create(
            title="Scoped event",
            creator=self.requester,
            scheduled_time=timezone.now(),
        )
        lore = LoreEntry.objects.create(
            entry_number=65,
            title="Scoped lore",
            author=self.requester,
            status="published",
        )
        operations = (
            (
                "scene",
                lambda scope: ScenePlotLink.create_link(
                    scene, self.plot, self.char1, story_thread=scope
                ),
            ),
            (
                "post",
                lambda scope: PlotBoardLink.create_link(
                    self.plot, post, self.char1, story_thread=scope
                ),
            ),
            (
                "event",
                lambda scope: PlotCalendarLink.create_link(
                    self.plot, calendar, self.char1, story_thread=scope
                ),
            ),
            ("lore", lambda scope: create_link(lore, self.plot, self.char1, scope)),
        )
        with self.captureOnCommitCallbacks(execute=True):
            for _, create in operations:
                for scope in (None, story):
                    self.assertTrue(create(scope)[1])
                    self.assertFalse(create(scope)[1])
        receipts = PlotNoticeReceipt.objects.filter(
            plot=self.plot,
            character=self.char2,
            activity__kind__in=[kind for kind, _ in operations],
        )
        self.assertEqual(receipts.count(), 8)
        self.assertEqual(receipts.filter(thread=story).count(), 4)
        scene.creator = self.char1
        scene.save(update_fields=["creator"])
        self.assertEqual(
            receipts.filter(activity__kind="scene").first().activity.actor_ids,
            sorted([self.char1.pk, self.requester.pk]),
        )
        [item] = project(NoticeContext(self.account2, self.char2), source="plots")
        self.assertIn("8 new links", item.text)
        calendar.is_cancelled = True
        calendar.save(update_fields=["is_cancelled"])
        lore.is_archived = True
        lore.save(update_fields=["is_archived"])
        [item] = project(NoticeContext(self.account2, self.char2), source="plots")
        self.assertIn("4 new links", item.text)

    def test_follow_replay_keeps_original_link_provenance(self):
        if not HAS_SOCIAL:
            self.skipTest("real ignore transitions require Social")
        from django.apps import apps

        if not apps.is_installed("evennia_scenes"):
            self.skipTest("optional Scenes partner is absent")
        from evennia_notices.models import DeliveryReceipt
        from evennia_plots.models import ScenePlotLink
        from evennia_scenes.models import Scene

        scene = Scene.objects.create(title="Before replay", creator=self.requester)
        with (
            patch.object(notices, "notify", return_value=RouteResult("retry")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            ScenePlotLink.create_link(scene, self.plot, self.char1)
        row = PlotNoticeReceipt.objects.get(character=self.char2, activity__kind="scene")
        self.assertEqual(row.state, State.PENDING)
        scene.creator = self.char1
        scene.save(update_fields=["creator"])

        def ignoring(viewer, sender_object, kind, **kwargs):
            if viewer == self.account2 and sender_object == self.requester and kind == "notices":
                return "hide"
            return None

        ignore_mode_requested.connect(ignoring, weak=False)
        try:
            with transaction.atomic():
                notify_ignore_policy_changing(self.account2)
        finally:
            ignore_mode_requested.disconnect(ignoring)
        with self.captureOnCommitCallbacks(execute=True):
            notices.prepare(NoticeContext(self.account2, self.char2))
        row.refresh_from_db()
        self.assertEqual(row.activity.actor_ids, sorted([self.char1.pk, self.requester.pk]))
        self.assertEqual(row.state, State.SUPPRESSED)
        self.assertFalse(
            DeliveryReceipt.objects.filter(
                event_id=row.event_key, recipient__character=self.char2
            ).exists()
        )

    def test_carry_and_sequel_notice_actions_hide_unreadable_counterpart(self):
        from evennia_notices.services import project
        from evennia_plots.commands import _display_thread
        from evennia_plots.follows import change_follow, change_mute
        from evennia_plots.models import PlotActivity, ThreadLink

        threads.add_owner(self.plot, self.char1, self.char2)
        change_follow(self.plot, self.requester)

        with self.captureOnCommitCallbacks(execute=True):
            old = threads.add_thread(self.plot, self.char1, "Public loose end")
            sibling = threads.add_thread(self.plot, self.char1, "Unmuted sibling")
        self.assertEqual(change_mute(self.plot, self.char2, old.number), "muted")
        with self.captureOnCommitCallbacks(execute=True):
            self.plot.conclude(self.char1)
        closed_muted = PlotActivity.objects.get(plot=self.plot, thread=old, kind="closed")
        closed_sibling = PlotActivity.objects.get(plot=self.plot, thread=sibling, kind="closed")
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(activity=closed_muted, character=self.char2).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(activity=closed_sibling, character=self.char2).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                activity=closed_muted, character=self.requester
            ).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                activity=closed_sibling, character=self.requester
            ).exists()
        )
        old.refresh_from_db()
        sequel = PlotThread.create_thread("Secret sequel", self.char1)
        sequel.activate()
        with self.captureOnCommitCallbacks(execute=True):
            ThreadLink.create_sequel(sequel, self.plot, self.char1)
            carried_thread, _ = threads.carry(old, self.char1, sequel)
        sequel.edit(self.char1, privacy=PlotThread.Privacy.PRIVATE)
        self.plot.log_staff_action(
            self.char1, "carried thread", f"{old.ref} → {carried_thread.ref}"
        )
        self.assertIn(f"carried thread: {old.ref}", _display_thread(self.plot, self.char2))
        self.assertNotIn(carried_thread.ref, _display_thread(self.plot, self.char2))
        self.assertIn(carried_thread.ref, _display_thread(self.plot, self.char1))

        context = NoticeContext(self.account2, self.char2)
        active = [event for item in project(context) for event in item.events]
        sequel_row = PlotNoticeReceipt.objects.get(character=self.char2, activity__kind="sequel")
        carried_activity = PlotActivity.objects.get(plot=self.plot, thread=old, kind="carried")
        self.assertFalse(
            PlotNoticeReceipt.objects.filter(
                activity=carried_activity, character=self.char2
            ).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(
                activity=carried_activity, character=self.requester
            ).exists()
        )
        plot_close = PlotActivity.objects.get(plot=self.plot, thread__isnull=True, kind="concluded")
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(activity=plot_close, character=self.char2).exists()
        )
        self.assertTrue(
            PlotNoticeReceipt.objects.filter(activity=plot_close, character=self.requester).exists()
        )
        self.assertNotIn(sequel_row.event_key, {event.event_id for event in active})
        requester_context = NoticeContext(self.account2, self.requester)
        requester_projection = project(requester_context)
        requester_events = [event for item in requester_projection for event in item.events]
        requester_carry = PlotNoticeReceipt.objects.get(
            activity=carried_activity, character=self.requester
        )
        self.assertIn(requester_carry.event_key, {event.event_id for event in requester_events})
        self.assertNotIn(sequel_row.event_key, {event.event_id for event in requester_events})
        for item in requester_projection:
            self.assertNotIn("Secret sequel", item.text)
            self.assertNotIn(carried_thread.ref, repr(item.actions))
        for item in project(context):
            self.assertNotIn("Secret sequel", item.text)
            self.assertNotIn(carried_thread.ref, repr(item.actions))
