# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Typed Plots events, current witnesses and shared Inbox presentation."""

from collections import Counter
from contextvars import ContextVar

from evennia.accounts.models import AccountDB
from evennia.objects.models import ObjectDB

from evennia_links.notices import (
    ActorRef,
    Evaluation,
    NoticeAction,
    NoticeEvent,
    RenderedNotice,
    StoredEvent,
    SubjectRef,
    authorize_context,
    evaluate,
    normalize_rendered,
    notice_db,
)
from evennia_links.topics import managed_view

from ..models import PlotActivity, PlotNoticeReceipt, PlotOwner, PlotThread, StoryThread

SOURCE = "plots"
Kind = PlotNoticeReceipt.Kind
State = PlotNoticeReceipt.State
MANAGED_STATES = (State.MANAGED_PENDING, State.MANAGED_ATTEMPTING, State.MANAGED_INBOX)
LIVE_PLOT = (PlotThread.Status.PROPOSED, PlotThread.Status.ACTIVE)
ACCEPTED_THREAD = (
    StoryThread.Status.OPEN,
    StoryThread.Status.RESOLVED,
    StoryThread.Status.DROPPED,
    StoryThread.Status.LOOSE_END,
    StoryThread.Status.CARRIED,
)


def event_key(row):
    if row.kind == Kind.FOLLOW:
        return f"plot-follow-{row.activity_id}"
    if row.kind == Kind.REQUEST:
        return f"plot-request-{row.thread_id}-{row.owner_id}"
    if row.kind == Kind.GRANT:
        return f"plot-owner-grant-{row.owner_id}"
    return f"plot-thread-decision-{row.thread_id}"


def event_for(row):
    if row.kind == Kind.FOLLOW:
        return NoticeEvent(
            event_key(row),
            row.occurred_at,
            SubjectRef("plot-activity", str(row.activity_id)),
            tuple(ActorRef("character", actor_id) for actor_id in row.activity.actor_ids),
            {"character": row.character_id, "plot": row.plot_id, "kind": "follow"},
        )
    grant = row.kind == Kind.GRANT
    subject = (
        SubjectRef("plot-owner", str(row.owner_id))
        if grant
        else SubjectRef("story-thread", str(row.thread_id))
    )
    return NoticeEvent(
        event_key(row),
        row.occurred_at,
        subject,
        (ActorRef("character", row.actor_id),),
        {
            "character": row.character_id,
            "plot": row.plot_id,
            "kind": row.kind,
            "owner": row.owner_id,
        },
        replacement_key=f"plot-owner-{row.plot_id}-{row.character_id}" if grant else None,
    )


def stored_event(row):
    return StoredEvent(
        **vars(event_for(row)), recipient_kind="character", recipient_id=row.character_id
    )


class Witnesses:
    """Load mutable subjects separately from source state and its writer locks."""

    def __init__(self, rows, using=None, *, actors_only=False):
        rows = tuple(rows)
        using = using or next((row._state.db for row in rows if row._state.db), None)
        activities = PlotActivity.objects.using(using)
        if not actors_only:
            activities = activities.select_related("plot", "thread__plot")
        self.activities = activities.in_bulk({row.activity_id for row in rows if row.activity_id})
        self.objects = ObjectDB.objects.using(using).in_bulk(
            {pk for row in rows for pk in (row.actor_id, row.character_id) if pk}
            | {
                actor
                for activity in self.activities.values()
                if isinstance(activity.actor_ids, list)
                for actor in activity.actor_ids
                if type(actor) is int and actor > 0
            }
        )
        if actors_only:
            return
        self._visible_plots = {}
        self.plots = PlotThread.objects.using(using).in_bulk({row.plot_id for row in rows})
        self.threads = StoryThread.objects.using(using).in_bulk(
            {row.thread_id for row in rows if row.thread_id}
        )
        self.owners = PlotOwner.objects.using(using).in_bulk(
            {row.owner_id for row in rows if row.owner_id}
        )
        from ..linked_subjects import activity_subject_key, load_activity_subjects
        from .topics import checked_link_subject

        managed_ids = {row.activity_id for row in rows if row.state in MANAGED_STATES}
        legacy_ids = {row.activity_id for row in rows if row.state not in MANAGED_STATES}
        self.subjects = load_activity_subjects(
            (self.activities[pk] for pk in legacy_ids.intersection(self.activities)),
            using=using,
        )
        self.managed_status = {}
        self.managed_subjects = {}
        for activity_id in managed_ids.intersection(self.activities):
            activity = self.activities[activity_id]
            status, subject = checked_link_subject(activity, using)
            self.managed_status[activity_id] = status
            if subject is not None:
                self.managed_subjects[activity_id] = {activity_subject_key(activity): subject}

    def actors(self, row):
        activity = self.activities.get(row.activity_id)
        ids = activity.actor_ids if activity else [row.actor_id]
        if not isinstance(ids, list) or any(
            type(actor) is not int or actor not in self.objects for actor in ids
        ):
            return None
        return tuple(self.objects[actor] for actor in ids)

    def status(self, row, *, account=None):
        from ..threads import can_view_thread

        plot = self.plots.get(row.plot_id)
        actor = self.objects.get(row.actor_id)
        character = self.objects.get(row.character_id)
        if row.kind == Kind.FOLLOW:
            from ..activity import is_visible, valid_shape

            activity = self.activities.get(row.activity_id)
            if (
                activity is None
                or plot is None
                or character is None
                or activity.plot_id != row.plot_id
                or activity.thread_id != row.thread_id
                or activity.occurred_at != row.occurred_at
                or row.event_key != event_key(row)
                or not valid_shape(activity)
                or self.actors(row) is None
            ):
                return "invalid"
            subjects = self.subjects
            if row.state in MANAGED_STATES:
                status = self.managed_status.get(row.activity_id, "invalid")
                if status != "visible":
                    return status
                subjects = self.managed_subjects.get(row.activity_id, {})
            return (
                "visible"
                if is_visible(activity, character, account=account, subjects=subjects)
                else "hidden"
            )
        if (
            plot is None
            or actor is None
            or character is None
            or row.actor_id == row.character_id
            or row.event_key != event_key(row)
        ):
            return "invalid"

        thread = self.threads.get(row.thread_id)
        owner = self.owners.get(row.owner_id)
        if row.kind in (Kind.REQUEST, Kind.GRANT) and (
            owner is None or owner.plot_id != row.plot_id or owner.character_id != character.pk
        ):
            return "invalid"
        if row.kind == Kind.GRANT:
            if row.thread_id is not None or owner.added_by_id != actor.pk:
                return "invalid"
        else:
            if thread is None or thread.plot_id != row.plot_id:
                return "invalid"
            if row.kind == Kind.REQUEST:
                if (
                    thread.created_by_id != actor.pk
                    or thread.status != StoryThread.Status.REQUESTED
                ):
                    return "invalid"
                if plot.status not in LIVE_PLOT:
                    return "hidden"
            else:
                if (
                    row.kind not in (Kind.ACCEPT, Kind.DECLINE)
                    or row.owner_id is not None
                    or thread.created_by_id != character.pk
                    or thread.decided_by_id != actor.pk
                ):
                    return "invalid"
                statuses = (
                    ACCEPTED_THREAD if row.kind == Kind.ACCEPT else (StoryThread.Status.DECLINED,)
                )
                if thread.status not in statuses:
                    return "invalid"
            thread.plot = plot
            if not can_view_thread(thread, character, manages=row.kind == Kind.REQUEST):
                return "hidden"
        viewer = row.plot_id, row.character_id
        if viewer not in self._visible_plots:
            self._visible_plots[viewer] = plot.can_view(character)
        return "visible" if self._visible_plots[viewer] else "hidden"

    def presentation(self, row, *, standalone=False):
        plot = self.plots[row.plot_id]
        thread = self.threads.get(row.thread_id)
        ref = thread.ref if thread else f"#{plot.plot_number}"
        action = NoticeAction(
            "View thread" if thread else "View plot",
            command=f"+thread {ref}" if thread else f"+plot {ref}",
        )
        if row.kind == Kind.FOLLOW:
            activity = self.activities[row.activity_id]
            location = (
                "a private plot"
                if plot.privacy == PlotThread.Privacy.PRIVATE
                else f"plot #{plot.plot_number}"
            )
            text = f"{activity.get_kind_display()} on {location} ({ref})."
            return normalize_rendered(RenderedNotice(text, (action,)))
        if row.kind == Kind.REQUEST:
            action = NoticeAction("Review thread request", command=f"+thread {ref}")
            text = f"A thread request is ready for review ({ref})."
        elif row.kind == Kind.ACCEPT:
            text = f"Your thread request {ref} was accepted."
        elif row.kind == Kind.DECLINE:
            text = f"Your thread request {ref} was declined."
        else:
            text = f"You were made an owner of plot {ref}."

        if standalone:
            if row.kind == Kind.REQUEST:
                actor = self.objects[row.actor_id]
                text = (
                    f"{actor.key} asks to open thread {ref} on {plot.name}: {thread.title}\n"
                    f"Accept with +thread/accept {ref} or decline with "
                    f"+thread/decline {ref}=<reason>."
                )
            elif row.kind == Kind.ACCEPT:
                text = f"Your thread {ref} on {plot.name} was accepted: {thread.title}"
            elif row.kind == Kind.DECLINE:
                because = f" ({thread.decline_reason})" if thread.decline_reason else ""
                text = f"Your thread request {ref} on {plot.name} was declined{because}."
            else:
                actor = self.objects[row.actor_id]
                text = f"{actor.key} made you an owner of {plot.name} ({ref})."
            text = f"[Plot] {text}"
        elif plot.privacy == PlotThread.Privacy.PRIVATE:
            text = {
                Kind.REQUEST: f"A private plot has a thread request for review ({ref}).",
                Kind.ACCEPT: f"Your thread request on a private plot was accepted ({ref}).",
                Kind.DECLINE: f"Your thread request on a private plot was declined ({ref}).",
                Kind.GRANT: f"You were made an owner of a private plot ({ref}).",
            }[row.kind]
        return normalize_rendered(RenderedNotice(text, (action,)))


def _matches(row, event):
    try:
        if stored_event(row) != event:
            return False
    except (AttributeError, TypeError, ValueError):
        return False
    if row.kind == Kind.FOLLOW:
        return (
            type(event.payload["character"]) is int
            and type(event.payload["plot"]) is int
            and all(type(actor.id) is int for actor in event.actors)
        )
    # Equality alone conflates boolean payload values with integer IDs.
    return (
        type(event.payload["character"]) is int
        and type(event.payload["plot"]) is int
        and (event.payload["owner"] is None or type(event.payload["owner"]) is int)
        and type(event.actors[0].id) is int
    )


_managed_route = ContextVar("managed_plot_route", default=None)


def _load_rows(events, using=None):
    recipients = {event.recipient_id for event in events if type(event.recipient_id) is int}
    keys = {event.event_id for event in events if isinstance(event.event_id, str)}
    return {
        (row.character_id, row.event_key): row
        for row in PlotNoticeReceipt.objects.using(using)
        .select_related("activity")
        .filter(
            character_id__in=recipients,
            event_key__in=keys,
            state__in=(State.PENDING, State.INBOX, State.MANAGED_PENDING, State.MANAGED_INBOX),
        )
    }


def _authorized_character(context):
    if context.character is None or not isinstance(context.account, AccountDB):
        return False
    context.account.attributes.reset_cache()
    return authorize_context(context)


def _managed_status(row, account_id, witnesses):
    status = witnesses.managed_status.get(row.activity_id, "invalid")
    if status != "visible":
        return status
    if account_id is None:
        return "defer"
    if (row._state.db, row.character_id, row.event_key) == _managed_route.get():
        return "visible"
    if row.state == State.MANAGED_PENDING:
        return "defer"
    granted = managed_view(row.character_id, row.event_key, account_id, row._state.db)
    if granted is None:
        return "defer"
    return "visible" if granted else "hidden"


class PlotNoticeSource:
    label = "Plots"
    supports_managed_topics = True

    def routine_group_key(self, event):
        if event.payload.get("kind") == Kind.FOLLOW:
            plot_id = event.payload.get("plot")
            if type(plot_id) is int and plot_id > 0:
                return str(plot_id)
        return None

    def prepare(self, context):
        from ..notices import prepare

        prepare(context)

    def evaluate(self, events, context):
        rows = _load_rows(events, notice_db(context))
        witnesses = Witnesses(rows.values())
        return self._evaluate(events, context, rows, witnesses)

    def _evaluate(self, events, context, rows, witnesses):
        character_id = getattr(context.character, "pk", None)
        account_id = getattr(context.account, "pk", None)
        authorized = _authorized_character(context)
        outcomes = {}
        for event in events:
            row = None
            if type(event.recipient_id) is int and isinstance(event.event_id, str):
                row = rows.get((event.recipient_id, event.event_id))
            if row is None or not _matches(row, event):
                outcome = Evaluation("invalid")
            elif (
                row.state in MANAGED_STATES
                and (status := _managed_status(row, account_id, witnesses)) != "visible"
            ):
                outcome = Evaluation(status, reason="unavailable" if status == "defer" else None)
            else:
                status = witnesses.status(row, account=context.account)
                if status != "visible":
                    outcome = Evaluation(status)
                elif context.account is None:
                    outcome = Evaluation("defer", reason="context")
                elif (
                    not authorized
                    or row.character_id != character_id
                    or account_id in row.suppressed_accounts
                ):
                    outcome = Evaluation("hidden")
                else:
                    outcome = Evaluation("visible")
            outcomes[event.event_id] = outcome
        return outcomes

    def render(self, events, context):
        outcomes = evaluate(self, events, context)
        visible = [event for event in events if outcomes[event.event_id].status == "visible"]
        rows = _load_rows(visible, notice_db(context))
        witnesses = Witnesses(rows.values())
        outcomes = self._evaluate(visible, context, rows, witnesses)
        eligible = [
            rows[(event.recipient_id, event.event_id)]
            for event in visible
            if outcomes[event.event_id].status == "visible"
        ]
        if not eligible:
            raise ValueError("No current plot notice to render")
        if len(eligible) == 1:
            return witnesses.presentation(eligible[0])
        if any(row.kind == Kind.FOLLOW for row in eligible):
            from ..activity import Kind as ActivityKind

            counts = Counter()
            texts = []
            actions = []
            link_kinds = {
                ActivityKind.SCENE,
                ActivityKind.POST,
                ActivityKind.EVENT,
                ActivityKind.LORE,
            }
            for row in eligible:
                if row.kind == Kind.FOLLOW:
                    activity = witnesses.activities[row.activity_id]
                    category = (
                        "link"
                        if activity.kind in link_kinds
                        else {
                            ActivityKind.IC: "IC update",
                            ActivityKind.OOC: "OOC note",
                        }.get(activity.kind, "plot change")
                    )
                    counts[(row.plot_id, category)] += 1
                else:
                    item = witnesses.presentation(row)
                    texts.append(item.text)
                    actions.extend(item.actions)
            for (plot_id, category), count in counts.items():
                plot = witnesses.plots[plot_id]
                ref = f"#{plot.plot_number}"
                label = (
                    f"a private plot ({ref})" if plot.privacy == PlotThread.Privacy.PRIVATE else ref
                )
                noun = f"{category}s" if count != 1 else category
                texts.append(f"{count} new {noun} on {label}.")
                actions.append(NoticeAction(f"View plot {ref}", command=f"+plot {ref}"))
            return normalize_rendered(
                RenderedNotice(" ".join(texts), tuple(dict.fromkeys(actions)))
            )
        return normalize_rendered(
            RenderedNotice(
                "There is new plot activity.", (NoticeAction("View plots", "+plot/list"),)
            )
        )
