# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Subject-only generic seed and explicit self opt-in notice fixtures."""

import uuid
from collections.abc import Mapping
from datetime import timedelta

from django.apps import apps
from django.db import transaction
from django.utils import timezone
from evennia.objects.models import ObjectDB
from evennia.server.models import ServerConfig
from evennia.utils.create import create_object

from evennia_links.characters import web_roster
from evennia_links.guests import is_guest
from evennia_links.notices import NoticeContext, NoticeEvent, SubjectRef, notify

from .content import TOPIC_DEMO_BOARD_NAME
from .notices import CATEGORY, TAG

PLOT_DEMO_NAME = "Example Plot Inbox"
PLOT_DEMO_REQUESTER_TAG = "example-plot-requester"


def seed_subject_templates(reset=False):
    """Create synthetic templates only; never choose a recipient or emit an alert."""
    generation = ServerConfig.objects.conf("sandbox_notice_generation", default=0)
    if reset or not generation:
        generation += 1
        ServerConfig.objects.conf("sandbox_notice_generation", generation)
    for kind in ("account", "character", "history", "offer"):
        tag = f"notice-template-{kind}"
        if not ObjectDB.objects.filter(db_tags__db_key=tag, db_tags__db_category=CATEGORY).exists():
            subject = create_object(
                "evennia.objects.objects.DefaultObject",
                key=f"Example notice template: {kind}",
                nohome=True,
            )
            subject.tags.add([tag, "sandbox_default"], category=CATEGORY)
            subject.db.notice_template = kind
    return generation


def emit_demo_notices(account, character):
    """Opt in only the supplied account and owned current character, idempotently."""
    if not apps.is_installed("evennia_notices"):
        raise ValueError("The example inbox is unavailable")
    if (
        is_guest(account)
        or not getattr(account, "is_authenticated", False)
        or character not in web_roster(account)
    ):
        raise ValueError("Choose your own playable character before opting in")
    from evennia_notices.models import DeliveryReceipt
    from evennia_notices.services import mutate

    generation = seed_subject_templates()
    context = NoticeContext(account, character)
    results = []
    with transaction.atomic():
        for kind in ("account", "character", "history", "offer"):
            recipient = account if kind == "account" else character
            owner_kind = "account" if kind == "account" else "character"
            identity = f"example-{generation}-{owner_kind}-{recipient.pk}-{kind}"
            matches = ObjectDB.objects.filter(
                db_tags__db_key=identity, db_tags__db_category=CATEGORY
            )
            subject = matches.first()
            if subject is not None and not subject.tags.has(TAG, category=CATEGORY):
                raise ValueError("Example subject identity is not synthetic")
            if subject is None:
                subject = create_object(
                    "evennia.objects.objects.DefaultObject",
                    key=f"Example notice subject: {kind}",
                    nohome=True,
                )
                subject.tags.add([identity, TAG, "sandbox_default"], category=CATEGORY)
                subject.db.notice_token = uuid.uuid4().hex[:12]
                subject.db.notice_owner_kind, subject.db.notice_owner_id = owner_kind, recipient.pk
                subject.db.notice_state = "offered" if kind == "offer" else "visible"
                subject.db.notice_deadline = timezone.now() + timedelta(days=7)
                subject.db.notice_occurred_at = timezone.now()
            event = NoticeEvent(
                identity,
                subject.db.notice_occurred_at,
                subject=SubjectRef("example", subject.db.notice_token),
                payload={
                    "text": "A simulated waitlist place needs your decision."
                    if kind == "offer"
                    else f"Synthetic {kind} activity for exploring the inbox."
                },
                action_kind="waitlist_offer" if kind == "offer" else None,
            )
            result = notify(recipient, source="sandbox-notices", event=event, context=context)
            results.append(result)
            if kind == "history" and result.status == "retained":
                receipt = DeliveryReceipt.objects.get(pk=result.receipt)
                mutate(context, receipt.stored_event.notice.public_ref, "read")
    return results


def resolve_demo_offer(account, character, token, accepted):
    """Recheck synthetic ownership/deadline before resolving this simulated offer."""
    if character not in web_roster(account) or is_guest(account):
        raise ValueError("Choose your own playable character")
    with transaction.atomic():
        matches = ObjectDB.objects.filter(
            db_tags__db_key=TAG, db_tags__db_category=CATEGORY
        ).distinct()
        subject = next((o for o in matches if o.db.notice_token == token), None)
        if (
            subject is None
            or subject.db.notice_owner_kind != "character"
            or subject.db.notice_owner_id != character.pk
        ):
            raise ValueError("Example offer not available")
        # SQLite writer before reading the live state again.
        ObjectDB.objects.filter(pk=subject.pk).update(db_key=subject.key)
        subject.refresh_from_db()
        subject.attributes.reset_cache()
        if subject.db.notice_state in {"confirmed", "declined"}:
            return subject.db.notice_state
        if subject.db.notice_state != "offered" or subject.db.notice_deadline <= timezone.now():
            raise ValueError("Example offer is no longer available")
        subject.db.notice_state = "confirmed" if accepted else "declined"
        return subject.db.notice_state


def emit_calendar_demo_notices(account, character):
    """Explicit self opt-in to real Calendar alerts on labelled synthetic events."""
    if is_guest(account) or character not in web_roster(account):
        raise ValueError("Choose your own playable character before opting in")
    from evennia_calendar import notices as calendar_notices
    from evennia_calendar.models import RSVP, CalendarEvent

    rows = []
    for kind, status in (
        ("selection", RSVP.Status.LOTTERY_SELECTED),
        ("invitation", RSVP.Status.INVITED),
    ):
        event, _ = CalendarEvent.objects.get_or_create(
            creator=character,
            title=f"Example Calendar {kind}",
            defaults={
                "scheduled_time": timezone.now() + timedelta(days=7),
                "description": "Synthetic personal inbox example; no live event or real seat.",
                "participant_cap": 1,
                "is_staff_event": kind == "selection",
            },
        )
        rsvp, _ = RSVP.objects.get_or_create(
            event=event,
            character=character,
            defaults={"status": status, "character_name": character.key},
        )
        if kind == "selection":
            calendar_notices.on_lottery_selected(None, event=event, rsvp=rsvp)
        else:
            calendar_notices.notify(
                rsvp,
                "invited",
                calendar_notices.invited_message(event),
                origin="invitation",
                actor=character,
            )
        rows.append(rsvp)
    return rows


def _lore_demo_content(entry):
    """Snapshot only content/ownership invariants; the server owns provenance."""
    return {
        field: getattr(entry, field)
        for field in (
            "author_id",
            "title",
            "body",
            "summary",
            "kind",
            "accuracy",
            "ooc_notes",
            "sealed_notes",
            "privacy",
            "status",
            "is_archived",
        )
    }


def emit_lore_demo_notices(account, character):
    """Opt in only trusted unchanged synthetic Lore, never title-matched content."""
    from django.db.models import F
    from evennia.accounts.models import AccountDB

    from evennia_lore.models import LoreEntry
    from evennia_lore.notices import transfer_pending

    if is_guest(account) or is_guest(character) or character not in web_roster(account):
        raise ValueError("Choose your own playable character before opting in")
    key = f"sandbox_lore_notice_example_{character.pk}"
    provenance = ServerConfig.objects.conf(key, default=None)
    if provenance is None:
        with transaction.atomic():
            # Serialize first allocation before any provenance/row creation.
            # Only a new, unexposed synthetic entry is mutated under this lock;
            # existing entries are never row-locked or affirmed in this path.
            AccountDB.objects.filter(pk=account.pk).update(username=F("username"))
            AccountDB.objects.select_for_update().get(pk=account.pk)
            provenance = ServerConfig.objects.conf(key, default=None)
            if provenance is None:
                if character not in web_roster(account):
                    raise ValueError("Choose your own playable character before opting in")
                expected = {
                    "author_id": character.pk,
                    "title": f"Example Lore decision: {character.key}",
                    "body": "A labelled synthetic example used only to explore personal notices.",
                    "summary": "",
                    "kind": "fact",
                    "accuracy": "accurate",
                    "ooc_notes": "",
                    "sealed_notes": "",
                    "privacy": LoreEntry.Privacy.PUBLIC.value,
                    "status": LoreEntry.Status.PUBLISHED.value,
                    "is_archived": False,
                }
                if LoreEntry.all_objects.filter(title=expected["title"]).exists():
                    raise ValueError(
                        "That example title is already in use; existing lore was left unchanged"
                    )
                entry = LoreEntry.create_entry(
                    expected["title"],
                    author=character,
                    body=expected["body"],
                    kind="fact",
                    accuracy="accurate",
                    privacy=LoreEntry.Privacy.PUBLIC,
                )
                entry.refresh_from_db()
                if (
                    _lore_demo_content(entry) != expected
                    or entry.affirmation != LoreEntry.Affirmation.NONE
                ):
                    raise ValueError(
                        "The example could not be prepared; your lore was left unchanged"
                    )
                entry.affirm()
                provenance = {"entry": entry.pk, "character": character.pk, "content": expected}
                ServerConfig.objects.conf(key, provenance)
    if (
        not isinstance(provenance, Mapping)
        or type(provenance.get("entry")) is not int
        or provenance.get("character") != character.pk
        or not isinstance(provenance.get("content"), Mapping)
    ):
        raise ValueError("This example is unavailable; your lore was left unchanged")
    entry = LoreEntry.all_objects.filter(pk=provenance["entry"]).first()
    if (
        entry is None
        or entry.author_id != character.pk
        or _lore_demo_content(entry) != provenance["content"]
        or entry.affirmation != LoreEntry.Affirmation.AFFIRMED
        or entry.edited_since_affirmation
    ):
        raise ValueError("The example has changed; lore was left unchanged")
    # Repeats never affirm again, and routing starts after allocation commits.
    transfer_pending(character)
    return entry


def emit_moderation_demo_notices(account, character=None):
    """Opt in the owning account to one simulation, never review real admissions."""
    from django.db.models import F
    from evennia.accounts.models import AccountDB

    from evennia_moderation.integrations.notices import event_for
    from evennia_moderation.models import Notice
    from evennia_moderation.notices import record_example, transfer_pending

    if is_guest(account) or not getattr(account, "is_authenticated", False):
        raise ValueError("Choose an ordinary account before opting in")
    if character is not None and character not in web_roster(account):
        raise ValueError("Choose your own playable character before opting in")
    key = f"sandbox_moderation_notice_example_{account.pk}"
    with transaction.atomic():
        AccountDB.objects.filter(pk=account.pk).update(last_login=F("last_login"))
        AccountDB.objects.select_for_update().get(pk=account.pk)
        marker = ServerConfig.objects.conf(key, default=None)
        if marker is None:
            row = record_example(account, uuid.uuid4().hex)
            row.refresh_from_db(fields=["envelope"])
            marker = {"notice": row.pk, "account": account.pk, "envelope": row.envelope}
            ServerConfig.objects.conf(key, marker)
        if (
            not isinstance(marker, Mapping)
            or type(marker.get("notice")) is not int
            or marker.get("account") != account.pk
            or not isinstance(marker.get("envelope"), Mapping)
        ):
            raise ValueError("The example has changed; admissions were left unchanged")
        row = Notice.objects.filter(pk=marker["notice"]).first()
        if (
            row is None
            or row.account_id != account.pk
            or row.kind != "example"
            or not row.provenance_known
            or row.envelope != marker["envelope"]
        ):
            raise ValueError("The example has changed; admissions were left unchanged")
    event_for(row)  # Refuse malformed synthetic provenance before reporting success.
    transfer_pending(account)
    return row


def emit_social_demo_notice(account, character, *, session=None, golden=False):
    """Allocate one labelled, quietly transferred page for the exact opted-in character."""
    from evennia.comms.models import Msg
    from evennia.server.sessionhandler import SESSIONS
    from evennia.utils.create import create_message

    from evennia_links.notices import authorize_context
    from evennia_social.integrations.notices import GENERATION_TAG, page_actor, page_subjects
    from evennia_social.notices import lock_recipient_owners, record_offline, retry_recorded_page

    def eligible():
        if session is None:
            if not (golden and getattr(account, "pk", None) == 1 and account.is_superuser):
                return False
        elif not any(current is session for current in SESSIONS.get_sessions()):
            return False
        return (
            character is not None
            and not is_guest(character)
            and authorize_context(NoticeContext(account, character, session))
        )

    if not eligible():
        raise ValueError("Choose your own playable character before opting in")

    with transaction.atomic():
        owners = lock_recipient_owners([character])
        if not eligible() or account.pk not in {owner.pk for owner in owners.get(character.pk, ())}:
            raise ValueError("Choose your own playable character before opting in")
        generation = seed_subject_templates()
        marker = f"social-page-{generation}-{character.pk}"
        matches = page_subjects(character.pk).filter(
            db_tags__db_category=CATEGORY, db_tags__db_key=marker
        )
        page = matches.first()
        if page is not None:
            actor = page_actor(page)
            if (
                actor
                and actor.kind == "character"
                and ObjectDB.objects.filter(
                    pk=actor.id,
                    db_tags__db_category=CATEGORY,
                    db_tags__db_key="example-social-page-sender",
                ).exists()
            ):
                retry_recorded_page(character, page.pk)
                return page.pk
            raise ValueError("The example page identity is unavailable")
        if Msg.objects.filter(db_tags__db_category=CATEGORY, db_tags__db_key=marker).exists():
            raise ValueError("The example page identity is unavailable")
        sender = ObjectDB.objects.filter(
            db_tags__db_key="example-social-page-sender", db_tags__db_category=CATEGORY
        ).first()
        if sender is None:
            sender = create_object(
                "evennia.objects.objects.DefaultCharacter",
                key="Example Page Sender",
                nohome=True,
            )
            sender.tags.add(["example-social-page-sender", "sandbox_default"], category=CATEGORY)
        page = create_message(
            sender,
            "[Sandbox example] This simulated page shows how to find offline pages.",
            receivers=[character],
            locks=f"read:id({character.pk})",
            tags=[("page", "comms"), GENERATION_TAG, (marker, CATEGORY)],
        )
        record_offline(page, sender, [character], owners, fresh=False)
        return page.pk


def emit_plot_demo_notice(account, character, *, session=None, golden=False):
    """Open one labelled demonstration request for the exact opted-in character."""
    from django.db.models import F
    from evennia.server.sessionhandler import SESSIONS

    from evennia_links.notices import authorize_context
    from evennia_plots import threads
    from evennia_plots.models import PlotThread

    def eligible():
        return (
            character is not None
            and not is_guest(character)
            and (
                (golden and session is None and account.pk == 1 and account.is_superuser)
                or any(current is session for current in SESSIONS.get_sessions())
            )
            and authorize_context(NoticeContext(account, character, session))
        )

    if not eligible():
        raise ValueError("Choose your own playable character before opting in")

    with transaction.atomic():
        ObjectDB.objects.filter(pk=character.pk).update(db_key=F("db_key"))
        account.attributes.reset_cache()
        if not eligible():
            raise ValueError("Choose your own playable character before opting in")
        generation = seed_subject_templates()
        marker = f"sandbox_plot_notice_{generation}_{character.pk}"
        if ServerConfig.objects.conf(marker, default=None) is not None:
            return
        sender = create_object(
            "evennia.objects.objects.DefaultCharacter",
            key="Example Plot Requester",
            nohome=True,
        )
        sender.tags.add([PLOT_DEMO_REQUESTER_TAG, "sandbox_default"], category=CATEGORY)
        plot = PlotThread.create_thread(
            PLOT_DEMO_NAME,
            creator=character,
            description="Synthetic example for exploring personal notices.",
            contribution_policy=PlotThread.ContributionPolicy.REQUEST,
        )
        plot.activate()
        request = threads.add_thread(
            plot, sender, "Example thread request", "This is a simulated plot thread request."
        )
        plot.privacy = PlotThread.Privacy.PRIVATE
        plot.save(update_fields=["privacy"])
        ServerConfig.objects.conf(marker, request.pk)


def plot_demo_ids():
    """Plots the opt-in example made: its name plus a request from its tagged requester."""
    from evennia_plots.models import PlotThread

    requesters = ObjectDB.objects.filter(
        db_tags__db_key=PLOT_DEMO_REQUESTER_TAG, db_tags__db_category=CATEGORY
    )
    return list(
        PlotThread.objects.filter(
            name__in=(PLOT_DEMO_NAME, FOLLOW_DEMO_NAME), story_threads__created_by__in=requesters
        )
        .values_list("pk", flat=True)
        .distinct()
    )


FOLLOW_DEMO_NAME = "Example Plot Follow"


def emit_plot_follow_demo(account, character):
    """Opt-in fixture for the synthetic golden builder and sandbox render tests."""
    from django.apps import apps
    from django.db.models import F

    from evennia_links.notices import authorize_context
    from evennia_plots import threads
    from evennia_plots.follows import change_follow
    from evennia_plots.models import PlotThread, PlotUpdate, ScenePlotLink

    if not authorize_context(NoticeContext(account, character)) or is_guest(character):
        raise ValueError("The example requires the fixture's playable character")
    with transaction.atomic():
        ObjectDB.objects.filter(pk=character.pk).update(db_key=F("db_key"))
        generation = seed_subject_templates()
        marker = f"sandbox_plot_follow_{generation}_{character.pk}"
        existing = ServerConfig.objects.conf(marker, default=None)
        if existing is not None:
            return PlotThread.objects.get(pk=existing, name=FOLLOW_DEMO_NAME)
        sender = create_object(
            "evennia.objects.objects.DefaultCharacter",
            key="Example Plot Follow Owner",
            nohome=True,
        )
        sender.tags.add([PLOT_DEMO_REQUESTER_TAG, "sandbox_default"], category=CATEGORY)
        plot = PlotThread.create_thread(FOLLOW_DEMO_NAME, sender)
        plot.activate()
        change_follow(plot, character, detail="Example private follow note")
        story = threads.add_thread(plot, sender, "Example followed thread")
        change_follow(plot, character, story)
        PlotUpdate.create_update(plot, sender, "Example plot update")
        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            # Use the synthetic owner's identity as both linker and scene creator.
            scene = Scene.objects.create(title="Example scoped scene", creator=sender)
            ScenePlotLink.create_link(scene, plot, linked_by=sender, story_thread=story)
        ServerConfig.objects.conf(marker, plot.pk)
        return plot


def prune_follow_demo(plots):
    """Remove only the Inbox envelopes and subjects that this opt-in fixture made."""
    from django.apps import apps

    from evennia_plots.models import PlotActivity, PlotNoticeReceipt

    demos = plots.filter(name=FOLLOW_DEMO_NAME)
    if not demos.exists():
        return
    signals = PlotNoticeReceipt.objects.filter(plot__in=demos)
    if apps.is_installed("evennia_notices"):
        from evennia_notices.models import DeliveryReceipt, Notice, RoutineGroupWindow

        receipts = DeliveryReceipt.objects.filter(
            source="plots", event_id__in=signals.values("event_key")
        )
        windows = RoutineGroupWindow.objects.filter(
            source="plots", key__in=[str(p.pk) for p in demos]
        )
        notice_ids = list(receipts.values_list("stored_event__notice_id", flat=True))
        # A read/clear compaction can have merged fixture events into another
        # envelope. Remove exactly this fixture's constituents and receipts.
        event_ids = list(receipts.values_list("stored_event_id", flat=True))
        receipts.delete()
        from evennia_notices.models import NoticeEvent

        NoticeEvent.objects.filter(pk__in=[pk for pk in event_ids if pk]).delete()
        Notice.objects.filter(pk__in=[pk for pk in notice_ids if pk], events__isnull=True).delete()
        windows.delete()
        if apps.is_installed("evennia_boards"):
            _prune_topic_board_demo(demos)
    if apps.is_installed("evennia_scenes"):
        from evennia_scenes.models import Scene

        Scene.objects.filter(
            title="Example scoped scene", creator_id__in=demos.values("creator_id")
        ).delete()
    PlotActivity.objects.filter(plot__in=demos).delete()


def _prune_topic_board_demo(demos):
    """Remove exact Board/Topics ledger rows made by the linked-post example."""
    from datetime import datetime

    from django.db.models import Q

    from evennia_boards.models import Post, Subscription
    from evennia_boards.subscriptions import delete_subscription
    from evennia_notices.models import (
        DeliveryReceipt,
        Notice,
        NoticeEvent,
        TopicItemReceipt,
        TopicOccurrenceReceipt,
        TopicOutbox,
    )

    demo_plots = dict(demos.values_list("pk", "creator_id"))
    for record in ServerConfig.objects.filter(db_key__startswith="sandbox_topics_"):
        detail = record.value
        if not isinstance(detail, Mapping) or detail.get("plot_id") not in demo_plots:
            continue
        try:
            account_id = int(detail["account_id"])
            character_id = int(detail["character_id"])
            board_id = int(detail["board_id"])
            post_id = int(detail["post_id"])
            subscription_id = int(detail["subscription_id"])
            post_created_at = datetime.fromisoformat(detail["post_created_at"])
            subscription_created_at = datetime.fromisoformat(detail["subscription_created_at"])
        except (KeyError, TypeError, ValueError):
            continue
        post = Post.all_objects.filter(
            pk=post_id,
            board_id=board_id,
            created_at=post_created_at,
            author_id=demo_plots[detail["plot_id"]],
            title=f"Example Coast linked post {character_id}",
            board__name__iexact=TOPIC_DEMO_BOARD_NAME,
        ).first()
        subscription = Subscription.objects.filter(
            pk=subscription_id,
            account_id=account_id,
            board_id=board_id,
            created_at=subscription_created_at,
        ).first()
        if post is None:
            continue

        subject = f"evennia_boards.post:{post.pk}:{post.created_at.isoformat()}"
        outboxes = TopicOutbox.objects.filter(
            subject=subject,
            recipient__character_id=character_id,
        )
        outbox_ids = list(outboxes.values_list("pk", flat=True))
        occurrences = list(outboxes.exclude(occurrence="").values_list("occurrence", flat=True))
        topic_event_ids = [f"topic-follow-{pk}" for pk in outbox_ids]
        event_ids = [f"boards-{subscription_id}-{post_id}", *topic_event_ids]
        receipt_ids = []
        activity_ids = []
        try:
            from evennia_notices.models import BoardPostActivity, BoardPostDelivery

            activity_ids = list(
                BoardPostActivity.objects.filter(
                    account_id=account_id,
                    post_id=post_id,
                    post_created_at=post_created_at,
                ).values_list("pk", flat=True)
            )
            receipt_ids = list(
                BoardPostDelivery.objects.filter(activity_id__in=activity_ids)
                .exclude(receipt_id__isnull=True)
                .values_list("receipt_id", flat=True)
            )
        except LookupError:
            pass
        receipts = DeliveryReceipt.objects.filter(
            Q(pk__in=receipt_ids) | Q(source__in=("boards", "topics"), event_id__in=event_ids)
        )
        stored_ids = list(
            receipts.exclude(stored_event_id__isnull=True).values_list("stored_event_id", flat=True)
        )
        notice_ids = list(
            NoticeEvent.objects.filter(pk__in=stored_ids).values_list("notice_id", flat=True)
        )
        if activity_ids:
            BoardPostActivity.objects.filter(pk__in=activity_ids).delete()
        if outbox_ids:
            TopicOccurrenceReceipt.objects.filter(
                recipient__character_id=character_id,
                occurrence__in=occurrences,
            ).delete()
            TopicItemReceipt.objects.filter(
                recipient__character_id=character_id,
                subject=subject,
            ).delete()
            outboxes.delete()
        receipts.delete()
        NoticeEvent.objects.filter(pk__in=stored_ids).delete()
        Notice.objects.filter(pk__in=notice_ids, events__isnull=True).delete()
        if subscription is not None:
            delete_subscription(
                account_id,
                board_id,
                expected=(subscription_id, subscription_created_at),
            )
        record.delete()


def emit_topic_demo(account, character):
    """Opt in only the explicitly chosen sandbox character."""
    from django.apps import apps

    from evennia_boards.models import Board, Post, Subscription
    from evennia_boards.services import create_board, restore_board
    from evennia_links.topics import make_topic, producer_unit
    from evennia_lore.models import LoreEntry, LoreRegionLink, LoreTag
    from evennia_notices.services import set_preference
    from evennia_notices.topics import change_follow
    from evennia_plots.models import PlotBoardLink, PlotTag, ScenePlotLink

    plot = emit_plot_follow_demo(account, character)
    using = character._state.db
    key = make_topic("tag", "Example Coast").key
    marker = f"sandbox_topics_{seed_subject_templates()}_{character.pk}"
    existing = ServerConfig.objects.conf(marker, default=None)
    if existing:
        return
    tag, _ = LoreTag.objects.get_or_create(name="Example Coast", defaults={"is_major": True})
    change_follow(NoticeContext(account, character), key)
    context = NoticeContext(account, character)
    set_preference(context, "boards", "summary")
    set_preference(context, "topics", "immediate")
    set_preference(context, "plots", "summary")
    with producer_unit(using):
        plot_tag, _ = PlotTag.objects.get_or_create(name=tag.name, defaults={"is_major": True})
        sender = plot.creator
        entry = LoreEntry.create_entry(
            f"Example Coast Gazette {plot.plot_number}",
            sender,
            summary="An example of public Lore metadata in a topic notice.",
        )
        entry.tags.add(tag)
        plot.tags.add(plot_tag)
        # Board names are unique whatever their case, archived boards included.
        board = Board.all_objects.filter(name__iexact=TOPIC_DEMO_BOARD_NAME).first()
        if board is None:
            board = create_board(
                TOPIC_DEMO_BOARD_NAME, "Synthetic posts linked from the Topics demo."
            )
        elif board.is_archived:
            board = restore_board(board)
        subscription, _ = Subscription.objects.get_or_create(account=account, board=board)
        post_title = f"Example Coast linked post {character.pk}"
        post_body = "A synthetic Board post linked to the Example Coast topic."
        post = Post.objects.filter(board=board, title=post_title).first()
        if post is None:
            post = Post.create_post(board, sender, post_title, post_body)
        elif post.author_id != sender.pk or post.content != post_body:
            raise ValueError("The synthetic Topics Board post identity is already in use")
        PlotBoardLink.create_link(plot, post, linked_by=sender)
        if apps.is_installed("evennia_regions"):
            from evennia_regions.models import Region

            region, _ = Region.objects.get_or_create(
                name="Example Coast", defaults={"created_by": sender}
            )
            LoreRegionLink.create_link(entry, region.pk, linked_by=sender)
        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scene = Scene.objects.create(title="Example Coast gathering", creator=sender)
            ScenePlotLink.create_link(scene, plot, linked_by=sender)
        ServerConfig.objects.conf(
            marker,
            {
                "account_id": account.pk,
                "character_id": character.pk,
                "plot_id": plot.pk,
                "board_id": board.pk,
                "post_id": post.pk,
                "post_created_at": post.created_at.isoformat(),
                "subscription_id": subscription.pk,
                "subscription_created_at": subscription.created_at.isoformat(),
            },
        )
