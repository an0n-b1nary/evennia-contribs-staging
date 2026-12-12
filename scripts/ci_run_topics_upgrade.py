# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Verify a populated pre-Topics host through Inbox removal and restoration."""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from ci_install_contribs import pip_install_command
from ci_run_notices_upgrade import ROOT, install
from ci_run_plots_notices_upgrade import SESSIONS, _session, prior_history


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

    if phase in {"before", "after"}:
        call_command("migrate", interactive=False, verbosity=0)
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
    if phase == "absent":
        from evennia_plots.notices import _safe_route

        assert find_spec("evennia_notices") is None
        pending = PlotNoticeReceipt.objects.get(pk=state["pending"])
        session = _session(account, viewer)
        with patch(SESSIONS, return_value=[session]):
            _safe_route(pending, fresh=True)
        pending.refresh_from_db()
        assert pending.state == pending.State.MANAGED_FALLBACK_DELIVERED
        session.msg.assert_called_once()
        print("Managed native fallback delivered once with Inbox physically absent")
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
        scene = Scene.objects.create(title="New mixed occurrence", creator=author)
        with patch("evennia_notices.topics._dispatch"):
            ScenePlotLink.create_link(scene, plot, linked_by=author)
        pending = PlotNoticeReceipt.objects.get(character=viewer, state="managed_pending")
        state["pending"] = pending.pk
        state_path.write_text(json.dumps(state))
        print("No backfill after upgrade. Persisted one deferred mixed occurrence")
    else:
        pending = PlotNoticeReceipt.objects.get(pk=state["pending"])
        drain(viewer)
        drain(viewer)
        assert not TopicOutbox.objects.filter(settled_at__isnull=True).exists()
        assert not TopicItemReceipt.objects.exists()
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--worker", choices=("before", "after", "absent", "restored"))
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

        try:
            install(base)
            settings.write_text(settings.read_text() + suffix)
            run("before")
            install(ROOT)
            settings.write_text(current)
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
        finally:
            install(ROOT)


if __name__ == "__main__":
    main()
