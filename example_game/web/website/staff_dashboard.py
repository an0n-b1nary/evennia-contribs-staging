"""The staff dashboard table: what is waiting in each staff queue.

Groups follow the ``staff-start-here`` guide page. Each line names a contrib's
own count function, so this file holds no filters: a line's number is the number
of rows on the page or command it sends staff to. The indented lines
(``part=True``) are the exception: each counts some of the tickets on the page it
links to. One item can be in two queues, so the lines are not meant to add up and
there is no page total.

Like ``nav.py``, a missing contrib costs one line and not the page. A line is
left out when:

- its contrib is not installed, or its page is not mounted;
- its count returns None, meaning the queue does not apply in this game (sheet
  review with approval off, or no character to be assigned anything);
- its count fails, which is logged. It never shows zero, which would look like
  an empty queue.

The count functions do not check permissions. The view does, before building.

``ADMIN_GROUPS`` and the tables after it sort the Django admin index under the
same headings; ``web/admin/site.py`` reads them.
"""

import logging
from typing import NamedTuple

from django.apps import apps
from django.db import transaction

from evennia_links.characters import web_character
from evennia_links.collect import resolve_dotted
from web.website.nav import DJANGO_STAFF, STAFF, _build_entries, _passes_gate, _resolve

logger = logging.getLogger("evennia")


class Entry(NamedTuple):
    """One queue. Set `route` when it has a page, or `command` when it does not."""

    label: str
    count: str  # dotted path to the contrib's count function
    route: str = ""
    command: str = ""
    gate: str = STAFF
    note: str = ""
    viewer: bool = False  # the count takes the character the viewer is playing
    part: bool = False  # part of the line above it, shown indented


# (group label, (entry, ...))
QUEUE_GROUPS = (
    (
        "Moderation and safety",
        (
            Entry(
                "Admissions applications",
                "evennia_moderation.admissions.pending_count",
                command="+admissions",
            ),
            Entry(
                "Flagged RP sessions",
                "evennia_rptracker.reports.flagged_count",
                command="+rptracker/review",
            ),
        ),
    ),
    (
        "Requests and review queues",
        (
            Entry(
                "Open jobs",
                "evennia_jobs.queues.open_count",
                route="job-all",
                note="Includes tickets from other queues, such as admissions, building "
                "submissions and Pattern proposals.",
            ),
            Entry(
                "Unassigned jobs",
                "evennia_jobs.queues.unassigned_count",
                route="job-all",
                part=True,
            ),
            Entry(
                "Jobs assigned to you",
                "evennia_jobs.queues.assigned_count",
                route="job-all",
                note="Tickets assigned to the character you are playing as.",
                viewer=True,
                part=True,
            ),
            Entry(
                "Request forms awaiting a decision",
                "evennia_jobs.queues.pending_request_count",
                route="job-all",
                part=True,
            ),
            Entry(
                "Pattern proposals awaiting a decision",
                "evennia_rp_crafting.proposals.pending_count",
                route="job-all",
                part=True,
            ),
        ),
    ),
    (
        "Story and events",
        (
            Entry(
                "Lore submissions and affirmation requests",
                "evennia_lore.queues.review_count",
                route="lore-queue",
            ),
        ),
    ),
    (
        "World and places",
        (
            Entry(
                "Building submissions",
                "evennia_building.services.pending_submission_count",
                route="evennia_building:index",
                note="If the Building page does not list these, use +buildadmin in the game.",
            ),
            Entry(
                "NPC permission requests",
                "evennia_npcs.services.pending_request_count",
                command="+npc/requests",
            ),
        ),
    ),
    (
        "Characters and conflict",
        (
            Entry(
                "Character sheets awaiting review",
                "evennia_rp_chargen.services.awaiting_review_count",
                command="+chargen/list finalized",
            ),
        ),
    ),
    (
        "Economy and making",
        (
            Entry(
                "Economy review flags",
                "evennia_economy.review.unreviewed_count",
                command="+economy/flags",
            ),
            Entry(
                "Plots with payouts awaiting approval",
                "evennia_rp_resources.payouts.awaiting_approval_count",
                command="+resources/payouts",
            ),
        ),
    ),
)

# (label, route name, gate), as in nav.py. Django's own flag opens the admin.
ADMIN_LINKS = (("Django admin", "admin:index", DJANGO_STAFF),)

# The Django admin index: (group label, ("app_label.ModelName", ...)). The first six
# labels match QUEUE_GROUPS. A model that is not registered is skipped, and a group with
# nothing to show is left out. The two empty groups have no registered models yet, apart
# from those in ADMIN_HISTORY.
ADMIN_GROUPS = (
    ("Moderation and safety", ()),
    (
        "Requests and review queues",
        (
            "evennia_jobs.Job",
            "evennia_jobs.JobComment",
        ),
    ),
    (
        "Story and events",
        (
            "evennia_plots.PlotArc",
            "evennia_plots.PlotThread",
            "evennia_plots.StoryThread",
            "evennia_plots.PlotUpdate",
            "evennia_plots.PlotParticipant",
            "evennia_plots.PlotTag",
            "evennia_plots.ThreadLink",
            "evennia_plots.ScenePlotLink",
            "evennia_plots.PlotCalendarLink",
            "evennia_plots.PlotBoardLink",
            "evennia_lore.LoreEntry",
            "evennia_lore.LoreTag",
            "evennia_lore.LoreAcquisition",
            "evennia_scenes.Scene",
            "evennia_scenes.LogEntry",
            "evennia_scenes.SceneParticipant",
            "evennia_calendar.CalendarEvent",
            "evennia_calendar.EventCluster",
            "evennia_calendar.RSVP",
            "evennia_calendar.ClusterRSVP",
            "evennia_calendar.EventTag",
            "evennia_calendar.EventExclusion",
            "evennia_calendar.PriorityToken",
            "evennia_calendar.SceneCalendarLink",
            "evennia_boards.Board",
            "evennia_boards.Post",
            "evennia_boards.Subscription",
            "evennia_boards.PostCalendarLink",
            "evennia_xp.CharacterXP",
        ),
    ),
    (
        "World and places",
        (
            "evennia_building.BuildProject",
            "evennia_building.BuildSubmission",
            "evennia_building.BuildPart",
            "evennia_building.ProjectContributor",
            "evennia_building.ProjectAgreement",
            "evennia_building.AttachmentConsent",
            "evennia_building.AttachmentAgreement",
            "evennia_building.PassageChange",
            "evennia_building.Property",
            "evennia_building.RoomOwnership",
            "evennia_building.Resident",
            "evennia_building.GuestInvitation",
            "evennia_building.RoomOverride",
            "evennia_building.RegionBuildPolicy",
            "evennia_building.Frontier",
            "evennia_building.FrontierRoom",
            "evennia_building.FrontierConnection",
            "evennia_building.QuietFlag",
            "evennia_building.StewardQuietFlag",
            "evennia_building.BuildingClock",
            "evennia_maps.MapPlane",
            "evennia_maps.RoomTile",
            "evennia_regions.Region",
        ),
    ),
    (
        "Characters and conflict",
        (
            "evennia_rp_chargen.CharacterBuild",
            "evennia_rp_chargen.CharacterAbility",
            "evennia_rp_chargen.AbilityDefinition",
            "evennia_rp_chargen.TagDefinition",
        ),
    ),
    ("Economy and making", ()),
    (
        "Accounts and game system",
        (
            "accounts.AccountDB",
            "auth.Group",
            "objects.ObjectDB",
            "scripts.ScriptDB",
            "comms.ChannelDB",
            "comms.Msg",
            "help.HelpEntry",
            "typeclasses.Tag",
            "server.ServerConfig",
            "sites.Site",
            "flatpages.FlatPage",
        ),
    ),
)

# Shown after the task groups as "History and audit", closed on the index: rows that
# record what already happened and that staff do not work on.
ADMIN_HISTORY = (
    "evennia_scenes.LogEntryVersion",
    "evennia_boards.PostVersion",
    "evennia_xp.XPLog",
    "evennia_xp.XPSpend",
    "evennia_jobs.RequestDecision",
    "evennia_jobs.RequestWithdrawal",
    "evennia_rptracker.RPSession",
    "evennia_rptracker.RPSessionPartner",
    "evennia_plots.ArcCurrencyPeriod",
    "evennia_plots.PlotBonusCredit",
    "evennia_lore.LoreInspirationCredit",
    "evennia_lore.LoreNotice",
    "evennia_rp_chargen.AbilityTransaction",
    "evennia_building.BuildAudit",
    "evennia_building.BuildReview",
    "evennia_building.EnvironmentApproval",
    "evennia_building.GeometryApproval",
)

# Models left under "Other" on purpose. Any model not listed here or above also shows
# there, and fails world/sandbox/test_admin_index.py until it is given a place.
ADMIN_OTHER = ()


def _build_row(request, entry, character):
    """The template's row for *entry*, or None when its line is left out."""
    if not _passes_gate(request, entry.gate):
        return None
    app_label = entry.count.partition(".")[0]
    if not apps.is_installed(app_label):
        logger.debug("staff dashboard: %s is not installed; omitting %r", app_label, entry.label)
        return None
    url = _resolve(entry.route) if entry.route else ""
    if url is None:
        return None
    try:
        # A savepoint, so that inside a transaction a database error here cannot
        # make every later count fail too, as it would on PostgreSQL.
        with transaction.atomic():
            count = resolve_dotted(entry.count)
            number = count(character) if entry.viewer else count()
    except Exception:
        logger.exception("staff dashboard: %s failed; hiding its line", entry.count)
        return None
    if number is None:
        return None
    return {
        "label": entry.label,
        "count": number,
        "url": url,
        "command": entry.command,
        "note": entry.note,
        "part": entry.part,
    }


def build_dashboard(request):
    """The whole page: ``{"groups": [...], "admin": [(label, url), ...]}``.

    A group with no lines left is dropped. ``waiting`` is False for a group whose
    lines are all zero, so the template can say so.
    """
    character = web_character(request.user)
    groups = []
    for label, entries in QUEUE_GROUPS:
        rows = [row for entry in entries if (row := _build_row(request, entry, character))]
        if rows:
            groups.append(
                {"label": label, "rows": rows, "waiting": any(row["count"] for row in rows)}
            )
    return {"groups": groups, "admin": _build_entries(request, ADMIN_LINKS)}
