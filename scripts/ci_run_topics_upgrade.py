# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Verify a populated pre-Topics host through Inbox removal and restoration."""

import argparse
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from datetime import timedelta
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from ci_install_contribs import pip_install_command
from ci_run_notices_upgrade import ROOT, install
from ci_run_plots_notices_upgrade import SESSIONS, _session, prior_history


def checkout_distribution_version(distribution):
    """Read a current contrib version from its checkout manifest, not site-packages."""
    package = distribution.replace("-", "_")
    manifest = ROOT / "contribs" / "game_systems" / package / "pyproject.toml"
    with manifest.open("rb") as stream:
        project = tomllib.load(stream)["project"]
    if project.get("name") != distribution:
        raise ValueError(f"{manifest} declares an unexpected distribution name")
    return project["version"]


def worker(game, phase):
    os.chdir(game)
    sys.path.insert(0, str(game))
    os.environ["DJANGO_SETTINGS_MODULE"] = "server.conf.settings"
    import django

    django.setup()
    import evennia

    evennia._init()
    from django.core.management import call_command
    from django.utils import timezone
    from evennia.accounts.models import AccountDB
    from evennia.objects.models import ObjectDB

    from evennia_boards.models import Board, Post
    from evennia_calendar.models import CalendarEvent, EventTag
    from evennia_links.notices import NoticeContext
    from evennia_lore.models import LoreEntry, LoreTag
    from evennia_plots.follows import change_follow as follow_plot
    from evennia_plots.models import (
        PlotNoticeReceipt,
        PlotTag,
        PlotThread,
        PlotUpdate,
        ScenePlotLink,
    )
    from evennia_regions.models import Region
    from evennia_scenes.models import Scene

    if phase.startswith("modern-"):
        from evennia_boards.models import Board, Post, Subscription

        modern_state_path = game / "modern-wheel-state.json"
        if phase == "modern-boards-restored":
            call_command("migrate", "evennia_boards", interactive=False, verbosity=0)
        if phase == "modern-prepare":
            from evennia.utils.create import create_account, create_object

            from evennia_links.notices import NoticeContext
            from evennia_links.topics import make_topic
            from evennia_notices.services import set_preference
            from evennia_notices.topics import change_follow
            from evennia_plots.models import PlotTag, PlotThread

            call_command("migrate", interactive=False, verbosity=0)
            viewer_account = create_account("Modern wheel viewer", None, secrets.token_urlsafe(48))
            author_account = create_account("Modern wheel author", None, secrets.token_urlsafe(48))
            room = create_object(
                "evennia.objects.objects.DefaultRoom", key="Modern wheel room", nohome=True
            )
            viewer = create_object(
                "evennia.objects.objects.DefaultCharacter",
                key="Modern wheel viewer character",
                location=room,
                home=room,
            )
            author = create_object(
                "evennia.objects.objects.DefaultCharacter",
                key="Modern wheel author character",
                location=room,
                home=room,
            )
            viewer_account.characters.add(viewer)
            author_account.characters.add(author)
            board = Board.objects.create(name="Modern wheel linked board")
            subscription = Subscription.objects.create(
                account=viewer_account,
                board=board,
                last_notified_at=timezone.now() - timedelta(days=1),
            )
            plot = PlotThread.create_thread("Modern wheel linked plot", author)
            plot.activate()
            topic_name = "Modern wheel unique topic"
            plot.tags.add(PlotTag.objects.create(name=topic_name, is_major=True))
            follow_plot(plot, viewer)
            context = NoticeContext(viewer_account, viewer)
            change_follow(context, make_topic("tag", topic_name).key)
            set_preference(NoticeContext(viewer_account), "boards", "summary")
            set_preference(context, "topics", "immediate")
            set_preference(NoticeContext(viewer_account), "plots", "off")
            modern_state_path.write_text(
                json.dumps(
                    {
                        "account": viewer_account.pk,
                        "author_account": author_account.pk,
                        "viewer": viewer.pk,
                        "author": author.pk,
                        "board": board.pk,
                        "subscription": subscription.pk,
                        "plot": plot.pk,
                        "topic_name": topic_name,
                    }
                )
            )
            print("Prepared modern prior-wheel Board and Topic fixture")
            # The prior Boards wheel can't add a board while 0008's columns are there.
            call_command("migrate", "evennia_boards", "0007", interactive=False, verbosity=0)
            return

        state = json.loads(modern_state_path.read_text())
        account = AccountDB.objects.get(pk=state["account"])
        viewer = ObjectDB.objects.get(pk=state["viewer"])
        author = ObjectDB.objects.get(pk=state["author"])
        board = Board.objects.get(pk=state["board"])

        if phase == "modern-old-boards":
            from evennia_notices.models import DeliveryReceipt, TopicOutbox
            from evennia_notices.services import project
            from evennia_notices.topics import drain
            from evennia_plots.models import PlotBoardLink, PlotThread

            assert version("evennia-boards") == "0.6.4"
            assert version("evennia-notices") == checkout_distribution_version("evennia-notices")
            post = Post.create_post(
                board, author, "Modern prior Boards receipt", "Retained legacy source event"
            )
            receipt = DeliveryReceipt.objects.get(
                recipient__account=account,
                source="boards",
                event_id=f"boards-{state['subscription']}-{post.pk}",
                disposition="retained",
            )
            # Use independent subscription slots so the old wheel's one-witness
            # replacement behavior cannot retire the Board receipt tested below.
            fallback_board = Board.objects.create(name="Modern prior Boards fallback board")
            Subscription.objects.create(
                account=account,
                board=fallback_board,
                last_notified_at=timezone.now() - timedelta(days=1),
            )
            fallback_post = Post.create_post(
                fallback_board,
                author,
                "Modern prior Boards Topic fallback",
                "Old Boards capability path",
            )
            plot = PlotThread.objects.get(pk=state["plot"])
            PlotBoardLink.create_link(plot, fallback_post, linked_by=author)
            drain(viewer)
            context = NoticeContext(account, viewer)
            fallback_subject = (
                f"evennia_boards.post:{fallback_post.pk}:{fallback_post.created_at.isoformat()}"
            )
            fallback_outbox = TopicOutbox.objects.get(
                recipient__character=viewer,
                subject=fallback_subject,
                settled_at__isnull=False,
            )
            fallback_event_id = f"topic-follow-{fallback_outbox.pk}"
            fallback_receipt = DeliveryReceipt.objects.get(
                recipient__character=viewer,
                source="topics",
                event_id=fallback_event_id,
                disposition="retained",
            )
            assert any(
                event.event_id == fallback_event_id
                for item in project(context, source="topics")
                for event in item.events
            )
            assert isinstance(fallback_receipt.stored_event.payload.get("claim"), int)
            readback_board = Board.objects.create(name="Modern prior Board readback board")
            readback_subscription = Subscription.objects.create(
                account=account,
                board=readback_board,
                last_notified_at=timezone.now() - timedelta(days=1),
            )
            readback_post = Post.create_post(
                readback_board,
                author,
                "Modern prior Board readback",
                "A prior-wheel receipt later read by Boards",
            )
            readback_receipt = DeliveryReceipt.objects.get(
                recipient__account=account,
                source="boards",
                event_id=f"boards-{readback_subscription.pk}-{readback_post.pk}",
                disposition="retained",
            )
            state.update(
                board_post=post.pk,
                board_receipt=receipt.pk,
                fallback_post=fallback_post.pk,
                fallback_receipt=fallback_receipt.pk,
                fallback_event=fallback_receipt.event_id,
                readback_post=readback_post.pk,
                readback_subscription=readback_subscription.pk,
                readback_receipt=readback_receipt.pk,
            )
            modern_state_path.write_text(json.dumps(state))
            print(
                "Prior Boards wheel retained both a Board receipt and exact legacy Topic fallback"
            )
            return

        if phase == "modern-boards-restored":
            from evennia_boards.notices import prepare_account
            from evennia_links.notices import NoticeContext
            from evennia_notices.models import BoardPostActivity, BoardPostDelivery, DeliveryReceipt
            from evennia_notices.services import project

            assert version("evennia-boards") == checkout_distribution_version("evennia-boards")
            prepare_account(account.pk)
            activity = BoardPostActivity.objects.get(account=account, post_id=state["board_post"])
            delivery = BoardPostDelivery.objects.get(activity=activity, source="boards")
            assert activity.current_source == "boards"
            assert str(delivery.receipt_id) == str(state["board_receipt"])
            fallback_activity = BoardPostActivity.objects.get(
                account=account, post_id=state["fallback_post"]
            )
            fallback_delivery = BoardPostDelivery.objects.get(
                activity=fallback_activity,
                source="topics",
                event_id=state["fallback_event"],
            )
            assert fallback_activity.current_source == "topics"
            assert str(fallback_delivery.receipt_id) == str(state["fallback_receipt"])
            assert DeliveryReceipt.objects.filter(pk=state["fallback_receipt"]).exists()
            assert any(
                event.event_id == state["fallback_event"]
                for item in project(NoticeContext(account, viewer), source="topics")
                for event in item.events
            )
            state["board_activity"] = activity.pk
            modern_state_path.write_text(json.dumps(state))
            print("Restored Boards wheel reconciled the retained prior receipt")
            return

        if phase == "modern-scoped-prepare":
            from evennia.utils.create import create_account

            from evennia_notices.models import BoardPostActivity, BoardPostDelivery, NoticeEvent
            from evennia_plots.models import PlotBoardLink, PlotThread

            scoped_board = Board.objects.create(name="Modern unsubscribed scoped Board")
            post = Post.create_post(
                scoped_board,
                author,
                "Modern scoped Board topic",
                "Scoped receipt before rollback without a Board subscription",
            )
            plot = PlotThread.objects.get(pk=state["plot"])
            PlotBoardLink.create_link(plot, post, linked_by=author)
            activity = BoardPostActivity.objects.get(account=account, post_id=post.pk)
            delivery = BoardPostDelivery.objects.get(
                activity=activity,
                source="topics",
                state=BoardPostDelivery.State.ACTIVE,
            )
            event = NoticeEvent.objects.get(pk=delivery.receipt.stored_event_id)
            assert event.payload.get("scope") == "board-post-v1"
            assert event.payload.get("claim") is None
            late_account = create_account(
                "Modern later scoped owner", None, secrets.token_urlsafe(48)
            )
            late_account.characters.add(viewer)
            state.update(
                scoped_post=post.pk,
                scoped_activity=activity.pk,
                scoped_delivery=delivery.pk,
                scoped_receipt=delivery.receipt_id,
                scoped_event=event.pk,
                scoped_event_id=event.event_id,
                late_account=late_account.pk,
            )
            modern_state_path.write_text(json.dumps(state))
            print("Created a positively granted scoped Board-topic event before rollback")
            return

        if phase == "modern-old-notices":
            from django.test import override_settings

            from evennia_boards.models import PostReadReceipt
            from evennia_boards.presentation import commit_rendered_state
            from evennia_links.notices import NoticeContext
            from evennia_notices.models import DeliveryReceipt, RoutineGroupWindow, TopicOutbox
            from evennia_notices.services import project
            from evennia_notices.topics import drain
            from evennia_plots.models import PlotBoardLink, PlotThread

            assert version("evennia-boards") == checkout_distribution_version("evennia-boards")
            assert version("evennia-notices") == "0.1.6"
            context = NoticeContext(account, viewer)
            assert not any(
                state["scoped_event_id"] in {event.event_id for event in item.events}
                for item in project(context, source="topics")
            )
            late_context = NoticeContext(AccountDB.objects.get(pk=state["late_account"]), viewer)
            assert not any(
                state["scoped_event_id"] in {event.event_id for event in item.events}
                for item in project(late_context, source="topics")
            )
            commit_rendered_state(account, opened_ids={state["scoped_post"]})
            commit_rendered_state(account, opened_ids={state["readback_post"]})
            assert PostReadReceipt.objects.filter(
                account=account, post_id=state["readback_post"]
            ).exists()
            assert PostReadReceipt.objects.filter(
                account=account, post_id=state["scoped_post"]
            ).exists()
            post = Post.objects.get(pk=state["board_post"])
            plot = PlotThread.objects.get(pk=state["plot"])
            # Advance the prior Topics hint window so this new legacy receipt
            # records an actual attempt independently of earlier fixture alerts.
            RoutineGroupWindow.objects.filter(recipient__character=viewer, source="topics").update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
            # Exercise the old Topics reader while Boards is deliberately
            # unconfigured; restoration must still recognize the original
            # source evidence without disclosing it to a later owner.
            with override_settings(
                LINKS_NOTICE_SOURCES={"topics": "evennia_notices.topics.TopicsSource"}
            ):
                PlotBoardLink.create_link(plot, post, linked_by=author)
                drain(viewer)
            subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
            outbox = TopicOutbox.objects.get(recipient__character=viewer, subject=subject)
            receipt = DeliveryReceipt.objects.get(
                recipient__character=viewer,
                source="topics",
                event_id=f"topic-follow-{outbox.pk}",
                disposition="retained",
            )
            assert receipt.stored_event.hint_attempted_at is not None
            state.update(topic_receipt=receipt.pk, topic_event=receipt.event_id)
            modern_state_path.write_text(json.dumps(state))
            print(
                "Prior Notices hid scoped state, accepted a Board read, and wrote legacy Topic history"
            )
            return

        if phase == "modern-notices-restored":
            from evennia_boards.notices import prepare_account
            from evennia_links.notices import NoticeContext
            from evennia_notices.models import BoardPostActivity, BoardPostDelivery, DeliveryReceipt
            from evennia_notices.services import project

            assert version("evennia-notices") == checkout_distribution_version("evennia-notices")
            before = DeliveryReceipt.objects.filter(
                event_id__in=(
                    f"boards-{state['subscription']}-{state['board_post']}",
                    f"boards-{state['readback_subscription']}-{state['readback_post']}",
                    state["topic_event"],
                )
            ).count()
            prepare_account(account.pk)
            prepare_account(account.pk)
            activity = BoardPostActivity.objects.get(pk=state["board_activity"])
            board_delivery = BoardPostDelivery.objects.get(activity=activity, source="boards")
            topic_delivery = BoardPostDelivery.objects.get(activity=activity, source="topics")
            assert activity.current_source == "topics"
            assert board_delivery.state == BoardPostDelivery.State.TRANSFERRED
            assert topic_delivery.state == BoardPostDelivery.State.ACTIVE
            assert str(topic_delivery.receipt_id) == str(state["topic_receipt"])
            assert (
                DeliveryReceipt.objects.filter(
                    event_id__in=(
                        f"boards-{state['subscription']}-{state['board_post']}",
                        f"boards-{state['readback_subscription']}-{state['readback_post']}",
                        state["topic_event"],
                    )
                ).count()
                == before
            )
            context = NoticeContext(account, viewer)
            assert any(
                "Modern prior Boards receipt" in item.text
                for item in project(context, source="topics")
            )
            assert not any(
                event.payload.get("post") in {state["board_post"], state["readback_post"]}
                for item in project(context, source="boards")
                for event in item.events
            )
            readback_activity = BoardPostActivity.objects.get(
                account=account, post_id=state["readback_post"]
            )
            readback_delivery = BoardPostDelivery.objects.get(
                activity=readback_activity, source="boards"
            )
            assert readback_activity.state == BoardPostActivity.State.RESOLVED
            assert readback_delivery.state == BoardPostDelivery.State.RESOLVED
            assert str(readback_delivery.receipt_id) == str(state["readback_receipt"])
            assert readback_delivery.receipt.stored_event.read_at is not None
            assert not any(
                "Modern prior Board readback" in item.text
                for item in project(context, source="boards")
            )
            scoped_activity = BoardPostActivity.objects.get(pk=state["scoped_activity"])
            scoped_delivery = BoardPostDelivery.objects.get(pk=state["scoped_delivery"])
            assert scoped_activity.state == BoardPostActivity.State.RESOLVED
            assert scoped_delivery.state == BoardPostDelivery.State.RESOLVED
            assert str(scoped_delivery.receipt_id) == str(state["scoped_receipt"])
            scoped_events = project(context, source="topics", status="history")
            assert any(
                state["scoped_event_id"] in {event.event_id for event in item.events}
                for item in scoped_events
            )
            late_context = NoticeContext(AccountDB.objects.get(pk=state["late_account"]), viewer)
            assert not any(
                state["scoped_event_id"] in {event.event_id for event in item.events}
                for item in project(late_context, source="topics", status="all")
            )
            assert not any(
                state["scoped_event_id"] in {event.event_id for event in item.events}
                for item in project(context, source="topics")
            )
            print("Restored Notices reconciled and replayed neither modern prior-wheel receipt")
            return

    if phase in {"before", "after"}:
        call_command("migrate", interactive=False, verbosity=0)
    elif phase == "pre-schema":
        # Only the Topics and Notices tables are meant to be old here. Current Plots
        # code can't read plots until its own migrations run, and this phase creates
        # a scene, so Scenes' columns must match its installed code too.
        call_command("migrate", "evennia_plots", interactive=False, verbosity=0)
        call_command("migrate", "evennia_scenes", interactive=False, verbosity=0)
    elif phase == "notices-only":
        call_command("migrate", "evennia_notices", interactive=False, verbosity=0)
    elif phase == "managed-restored":
        call_command("migrate", "evennia_plots", interactive=False, verbosity=0)
    state_path = game / "topic-upgrade-state.json"
    if phase == "before":
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import mutate, project

        state = prior_history()
        account = AccountDB.objects.get(pk=state["account"])
        viewer = ObjectDB.objects.get(pk=state["characters"][0])
        author = ObjectDB.objects.get(pk=state["characters"][1])
        context = NoticeContext(account, viewer)
        plot = PlotThread.create_thread("Pre-Topics public", author)
        plot.activate()
        follow_plot(plot, viewer)
        plot.tags.add(PlotTag.objects.create(name="Harbor", is_major=True))
        PlotUpdate.create_update(plot, author, "Historical plot update")
        item = next(iter(project(context, source="plots", status="unread")))
        mutate(context, item.notice.public_ref, "clear")
        lore = LoreEntry.create_entry("Historical Lore", author, summary="Preserve this metadata")
        lore.tags.add(LoreTag.objects.create(name="Harbor", is_major=True))
        event = CalendarEvent.create_event(author, "Historical event", timezone.now())
        event.tags.add(EventTag.objects.create(name="Harbor"))
        post = Post.create_post(Board.objects.create(name="Historical board"), author, "First", "")
        region = Region.create_region("Harbor", author)
        scene = Scene.objects.create(title="Historical scene", creator=author)
        ScenePlotLink.create_link(scene, plot, linked_by=author)
        state.update(
            plot=plot.pk,
            old_receipts=list(DeliveryReceipt.objects.order_by("pk").values_list("pk", flat=True)),
            lore=lore.pk,
            event=event.pk,
            post=post.pk,
            region=region.pk,
            scene=scene.pk,
        )
        state_path.write_text(json.dumps(state))
        print("Populated baseline inbox, public plot follow and all Topics subject packages")
        return

    state = json.loads(state_path.read_text())
    account = AccountDB.objects.get(pk=state["account"])
    viewer = ObjectDB.objects.get(pk=state["characters"][0])
    author = ObjectDB.objects.get(pk=state["characters"][1])
    plot = PlotThread.objects.get(pk=state["plot"])
    context = NoticeContext(account, viewer)
    if phase in {"pre-schema", "notices-only"}:
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import project

        scene = Scene.objects.create(title=f"Native during {phase}", creator=author)
        ScenePlotLink.create_link(scene, plot, linked_by=author)
        assert project(context, source="plots")
        assert LoreTag.objects.create(name=f"Tag during {phase}", is_major=True)
        state["old_receipts"] = list(
            DeliveryReceipt.objects.order_by("pk").values_list("pk", flat=True)
        )
        state_path.write_text(json.dumps(state))
        print(f"Native writers and projection survived {phase} with Plots and Scenes migrated")
        return
    if phase in {"old-notices", "old-plots", "managed-restored"}:
        from evennia_notices.models import DeliveryReceipt
        from evennia_notices.services import maintain, project

        author_account = AccountDB.objects.get(pk=state["author_account"])
        other = NoticeContext(author_account, viewer)
        occurrence = state["split"]
        native = DeliveryReceipt.objects.get(
            recipient__character=viewer, source="plots", event_id=occurrence
        )
        assert native.stored_event_id
        if phase == "old-notices":
            assert version("evennia-notices") == "0.1.3"
        elif phase == "old-plots":
            assert version("evennia-plots") == "0.8.3"
        else:
            assert version("evennia-notices") == checkout_distribution_version("evennia-notices")
            assert version("evennia-plots") == checkout_distribution_version("evennia-plots")
        assert not any(
            occurrence in {event.event_id for event in item.events}
            for item in project(context, source="plots")
        )
        winning = any(
            occurrence in {event.event_id for event in item.events}
            for item in project(other, source="plots")
        )
        assert winning is (phase == "managed-restored")
        maintain()
        native.refresh_from_db()
        assert native.stored_event_id
        if phase == "managed-restored":
            assert any(
                "Split winner scene" in item.text for item in project(context, source="topics")
            )
            # Plots 0.8.3 can't read plots once 0013 has renamed a column.
            call_command("migrate", "evennia_plots", "0012", interactive=False, verbosity=0)
        print(f"Split winners preserved in {phase}")
        return
    if phase == "absent":
        from evennia_boards.models import StandaloneNoticeClaim, Subscription
        from evennia_boards.notices import _legacy_activity, notify_login
        from evennia_plots import notices
        from evennia_social import ignore

        assert find_spec("evennia_notices") is None
        subscription = Subscription.objects.get(pk=state["absent_gap_subscription"])
        gap = StandaloneNoticeClaim.objects.get(pk=state["absent_gap_claim"])
        scope = gap.ranges[str(subscription.pk)]
        assert subscription.unread_count() == 1
        assert _legacy_activity(account, {str(subscription.pk): scope}) == [(subscription.board, 1)]
        board_session = _session(account, viewer)
        with patch(SESSIONS, return_value=[board_session]):
            notify_login(account, board_session)
        board_session.msg.assert_called_once()
        assert "1 new post" in board_session.msg.call_args.args[0]

        pending = PlotNoticeReceipt.objects.get(pk=state["pending"])
        session = _session(account, viewer)
        with patch(SESSIONS, return_value=[session]):
            notices._puppet(viewer, session=session)
        pending.refresh_from_db()
        assert pending.state == pending.State.MANAGED_FALLBACK_DELIVERED
        session.msg.assert_called_once()
        ignore.set_entry(account, author)
        ignore.remove_entry(account, author)
        retained = PlotNoticeReceipt.objects.get(pk=state["ignore_history"])
        assert account.pk in retained.suppressed_accounts
        print("Inbox absence preserved managed Ignore history and delivered native fallback once")
        return

    from evennia_links.topics import make_topic
    from evennia_notices.models import (
        DeliveryReceipt,
        TopicFollow,
        TopicItemReceipt,
        TopicOccurrenceReceipt,
        TopicOutbox,
    )
    from evennia_notices.topics import change_follow, drain

    if phase == "after":
        from evennia_boards.models import Board, StandaloneNoticeClaim, Subscription

        assert not TopicFollow.objects.exists() and not TopicOutbox.objects.exists()
        assert state["old_receipts"] == list(
            DeliveryReceipt.objects.order_by("pk").values_list("pk", flat=True)
        )
        assert LoreEntry.objects.filter(pk=state["lore"], title="Historical Lore").exists()
        assert CalendarEvent.objects.filter(pk=state["event"], title="Historical event").exists()
        assert Post.objects.filter(pk=state["post"], title="First").exists()
        assert Region.objects.filter(pk=state["region"], name="Harbor").exists()
        assert Scene.objects.filter(pk=state["scene"], title="Historical scene").exists()
        change_follow(NoticeContext(account, viewer), make_topic("tag", "Harbor").key)
        drain(viewer)
        assert not TopicItemReceipt.objects.exists()
        from evennia_notices.services import project

        scene = Scene.objects.create(title="Managed Ignore history", creator=author)
        history_link, _ = ScenePlotLink.create_link(scene, plot, linked_by=author)
        drain(viewer)
        history = PlotNoticeReceipt.objects.get(
            character=viewer, activity__subject_id=history_link.pk, state="managed_inbox"
        )
        assert any(
            event.event_id == history.event_key
            for item in project(context, source="plots")
            for event in item.events
        )
        state["ignore_history"] = history.pk
        state["item_claims"] = list(
            TopicItemReceipt.objects.order_by("pk").values_list("pk", flat=True)
        )
        scene = Scene.objects.create(title="New mixed occurrence", creator=author)
        with patch("evennia_notices.topics._dispatch"):
            ScenePlotLink.create_link(scene, plot, linked_by=author)
        pending = PlotNoticeReceipt.objects.get(character=viewer, state="managed_pending")
        state["pending"] = pending.pk

        # Make a handled newer post sit behind a genuinely unresolved older
        # post. The physical-absence phase below must preserve the older
        # fallback while suppressing the newer Topics winner.
        from evennia_boards.models import SubscriptionPostHandling
        from evennia_boards.notices import RetryDiscovery, prepare_account
        from evennia_notices import board_activity

        board = Board.objects.create(name="Frozen fallback gap board")
        subscription = Subscription.objects.create(
            account=account,
            board=board,
            last_notified_at=timezone.now() - timedelta(days=1),
        )
        with patch("evennia_boards.notices.post_committed"):
            older_post = Post.create_post(board, author, "Earlier unresolved post", "")
            handled_post = Post.create_post(board, author, "Newer handled post", "")
        route_board_post = board_activity.route_board_post

        def hold_older(account_arg, subscription_arg, post_row, event, **kwargs):
            if post_row[0] == older_post.pk:
                raise RetryDiscovery("preserved older Inbox gap")
            return route_board_post(account_arg, subscription_arg, post_row, event, **kwargs)

        with patch.object(board_activity, "route_board_post", side_effect=hold_older):
            prepare_account(account.pk, board_id=board.pk, fresh_post=handled_post.pk)
        marker = SubscriptionPostHandling.objects.get(
            subscription=subscription,
            post_id=handled_post.pk,
        )
        assert marker.reason == SubscriptionPostHandling.Reason.BOARDS
        assert not SubscriptionPostHandling.objects.filter(
            subscription=subscription,
            post_id=older_post.pk,
        ).exists()
        gap = StandaloneNoticeClaim.objects.get(account=account, status="pending")
        assert gap.ranges[str(subscription.pk)][1] == handled_post.pk
        state.update(
            absent_gap_subscription=subscription.pk,
            absent_gap_claim=gap.pk,
            absent_gap_old=older_post.pk,
            absent_gap_handled=handled_post.pk,
        )
        state_path.write_text(json.dumps(state))
        print("No backfill after upgrade. Persisted one deferred mixed occurrence")
    else:
        pending = PlotNoticeReceipt.objects.get(pk=state["pending"])
        drain(viewer)
        drain(viewer)
        assert not TopicOutbox.objects.filter(settled_at__isnull=True).exists()
        assert state["item_claims"] == list(
            TopicItemReceipt.objects.order_by("pk").values_list("pk", flat=True)
        )
        receipts = DeliveryReceipt.objects.filter(event_id=pending.event_key, source="plots")
        assert not receipts.filter(recipient__character=viewer).exists()
        assert receipts.filter(recipient__character=author, disposition="retained").count() == 1
        canonical = TopicOccurrenceReceipt.objects.get(
            recipient__character=viewer, occurrence=pending.event_key
        )
        assert canonical.grants == {} and canonical.plots_id is None and canonical.topics_id is None
        assert set(state["old_receipts"]) <= set(
            DeliveryReceipt.objects.values_list("pk", flat=True)
        )
        print("Restored Inbox without replaying the native send or changing prior receipts")

        from evennia_links.characters import account_ids
        from evennia_notices.services import project, set_preference

        history = PlotNoticeReceipt.objects.get(pk=state["ignore_history"])
        assert not any(
            event.event_id == history.event_key
            for item in project(context, source="plots")
            for event in item.events
        )

        author_account = AccountDB.objects.get(pk=account_ids(author)[0])
        author_account.characters.add(viewer)
        other = NoticeContext(author_account, viewer)
        set_preference(context, "topics", "immediate")
        set_preference(other, "plots", "immediate")
        scene = Scene.objects.create(title="Split winner scene", creator=author)
        ScenePlotLink.create_link(scene, plot, linked_by=author)
        split = TopicOccurrenceReceipt.objects.filter(recipient__character=viewer).latest("pk")
        assert split.grants == {str(account.pk): "topics", str(author_account.pk): "plots"}
        state.update(author_account=author_account.pk, split=split.occurrence)
        state_path.write_text(json.dumps(state))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument(
        "--worker",
        choices=(
            "before",
            "pre-schema",
            "notices-only",
            "after",
            "absent",
            "restored",
            "old-notices",
            "old-plots",
            "managed-restored",
            "modern-prepare",
            "modern-old-boards",
            "modern-boards-restored",
            "modern-scoped-prepare",
            "modern-old-notices",
            "modern-notices-restored",
        ),
    )
    args = parser.parse_args()
    if args.worker:
        worker(args.game, args.worker)
        return
    with tempfile.TemporaryDirectory(prefix="topics-upgrade-", dir=args.game.parent) as temporary:
        base, game = Path(temporary) / "base", Path(temporary) / "host"
        base.mkdir()
        archive = subprocess.check_output(["git", "archive", "--format=tar", args.base], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(base, filter="data")
        modern_base = Path(temporary) / "modern-prior"
        modern_base.mkdir()
        modern_archive = subprocess.check_output(
            ["git", "archive", "--format=tar", "8848cf4074199b20fbbe10add85ec93f112a1695"],
            cwd=ROOT,
        )
        with tarfile.open(fileobj=io.BytesIO(modern_archive)) as tar:
            tar.extractall(modern_base, filter="data")
        shutil.copytree(
            base / "example_game",
            game,
            ignore=shutil.ignore_patterns("*.db3*", "secret_settings.py", "__pycache__"),
        )
        settings = game / "server/conf/settings.py"
        suffix = "\nPASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n"
        current = (ROOT / "example_game/server/conf/settings.py").read_text() + suffix

        def run(phase):
            subprocess.run(
                [sys.executable, __file__, str(game), "--base", args.base, "--worker", phase],
                check=True,
                stdin=subprocess.DEVNULL,
            )

        def partner(tree, name):
            package = tree / f"contribs/game_systems/evennia_{name}"
            wheel_dir = Path(temporary) / f"{tree.name}-{name}-wheel"
            wheel_dir.mkdir(exist_ok=True)
            uv = shutil.which("uv")
            if not tuple(wheel_dir.glob("*.whl")):
                command = (
                    [uv, "build", "--wheel", "--out-dir", str(wheel_dir), str(package)]
                    if uv
                    else [
                        sys.executable,
                        "-m",
                        "pip",
                        "wheel",
                        "--no-deps",
                        "--no-build-isolation",
                        "-w",
                        str(wheel_dir),
                        str(package),
                    ]
                )
                subprocess.run(command, check=True, stdin=subprocess.DEVNULL)
            (wheel,) = wheel_dir.glob("*.whl")
            subprocess.run(
                [
                    *pip_install_command(),
                    "--no-deps",
                    "--reinstall" if uv else "--force-reinstall",
                    str(wheel),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
            )

        try:
            install(base)
            settings.write_text(settings.read_text() + suffix)
            run("before")
            install(ROOT)
            settings.write_text(current)
            run("pre-schema")
            run("notices-only")
            run("after")
            uninstall = pip_install_command()
            uninstall[uninstall.index("install")] = "uninstall"
            if "-m" in uninstall:
                uninstall.append("-y")
            subprocess.run([*uninstall, "evennia-notices"], check=True, stdin=subprocess.DEVNULL)
            settings.write_text(current + "\nINSTALLED_APPS.remove('evennia_notices')\n")
            run("absent")
            install(ROOT)
            settings.write_text(current)
            run("restored")
            for name in ("notices", "plots"):
                partner(base, name)
                run(f"old-{name}")
                partner(ROOT, name)
                run("managed-restored")
            run("modern-prepare")
            partner(modern_base, "boards")
            run("modern-old-boards")
            partner(ROOT, "boards")
            run("modern-boards-restored")
            run("modern-scoped-prepare")
            partner(modern_base, "notices")
            run("modern-old-notices")
            partner(ROOT, "notices")
            run("modern-notices-restored")
        finally:
            install(ROOT)


if __name__ == "__main__":
    main()
