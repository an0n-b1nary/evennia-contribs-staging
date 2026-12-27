# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Plot thread and plot arc management commands for evennia_plots.

Commands for creating, linking, and following plots and arcs.
Includes a staff nudge command for connecting players to storylines.

Commands:
    CmdPlot  (+plot) — create, manage, view, and follow plots
    CmdThread (+thread) — manage questions, problems and leads inside plots
    CmdArc   (+arc)  — manage plot arcs (PLOTS_STAFF_LOCK)
    CmdHook  (+hook) — nudge a player toward a plot (PLOTS_STAFF_LOCK)

**Accessibility shim:** If the ``evennia-accessibility`` package is installed,
``uses_screenreader(caller)`` is imported from it; otherwise it is a no-op
that always returns False.

**Web URL shim:** ``_plot_web_path(pk)`` constructs ``/plots/<pk>/`` relative
URLs. Set ``SITE_URL = "https://yourdomain.com"`` in your settings to emit
absolute URLs for MXP telnet clients.

**Optional dependencies (imported lazily):**
- ``evennia_scenes`` — scene lookup in ``+plot/scene``
- ``evennia_calendar`` — event lookup in ``+plot/event``
- ``evennia_boards`` — board/post lookup in ``+plot/post``
- ``evennia_jobs`` — job ticket creation in ``+plot/request-conclude``
- ``evennia_xp`` — XP award in ``+arc/award``
"""

import difflib
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.text import normalize_newlines
from evennia.commands.cmdset import CmdSet
from evennia.commands.command import InterruptCommand
from evennia.commands.default.muxcommand import MuxCommand
from evennia.utils import logger
from evennia.utils.ansi import raw
from evennia.utils.eveditor import CmdEditorGroup, EvEditor, EvEditorCmdSet

from evennia_links.command_syntax import StrictSwitchMixin
from evennia_plots.command_syntax import split_comment
from evennia_plots.models import ArcPlotsChanged, PlotArc, _setting_on
from evennia_plots.permissions import can_manage_arc, is_plot_staff
from evennia_plots.signals import arc_currency_changed, arc_type_changed

try:
    from evennia_accessibility import uses_screenreader
except ImportError:

    def uses_screenreader(caller):
        return False


try:
    from evennia_boards.commands import _lookup_board, _lookup_post
except ImportError:
    _lookup_board = None
    _lookup_post = None

# ---------------------------------------------------------------------------
# Web URL helper
# ---------------------------------------------------------------------------


def _plot_web_path(pk):
    """Return a web path for a plot. Absolute if SITE_URL is set."""
    from django.conf import settings

    base = getattr(settings, "SITE_URL", "").rstrip("/")
    return f"{base}/plots/{pk}/"


# ---------------------------------------------------------------------------
# EvEditor callbacks for PlotUpdate block creation / editing
# ---------------------------------------------------------------------------


def _update_load(caller):
    """EvEditor load: return existing block content (edit mode) or empty (new)."""
    ctx = caller.attributes.get("plots_update_editor")
    if not ctx:
        return ""
    if ctx.get("mode") == "edit":
        from evennia_plots.models import PlotUpdate

        try:
            block = PlotUpdate.objects.get(pk=ctx["block_pk"])
            return block.content
        except PlotUpdate.DoesNotExist:
            caller.msg("|rError: that update block no longer exists.|n")
            return ""
    return ""


def _update_save(caller, buffer):
    """EvEditor save: create a new block or update an existing one."""
    ctx = caller.attributes.get("plots_update_editor")
    if not ctx:
        caller.msg("|rError: no editing context found.|n")
        return False

    content = buffer.strip()
    if not content:
        caller.msg("Nothing to save — buffer is empty.")
        return False

    if ctx.get("mode") == "edit":
        from evennia_plots.models import PlotUpdate

        try:
            block = PlotUpdate.objects.get(pk=ctx["block_pk"])
            changed = block.edit(content)
        except ObjectDoesNotExist:
            caller.msg("|rError: that update block no longer exists.|n")
            return False
        if not changed:
            caller.msg("No changes detected.")
            return True
        caller.msg(f"|gUpdate block {block.block_number} saved.|n")
    else:
        from evennia_plots.models import PlotParticipant, PlotUpdate

        parent_model = apps.get_model("evennia_plots", ctx["parent_model"])
        try:
            parent = parent_model.objects.get(pk=ctx["parent_pk"])
        except parent_model.DoesNotExist:
            caller.msg("|rError: the plot or arc no longer exists.|n")
            return False
        update_type = ctx.get("update_type", PlotUpdate.UpdateType.IC)
        try:
            block = PlotUpdate.create_update(
                parent=parent,
                author=caller,
                content=content,
                update_type=update_type,
            )
        except PermissionDenied as exc:
            caller.msg(str(exc))
            return False
        label = "OOC note" if update_type == PlotUpdate.UpdateType.OOC else "IC update"
        caller.msg(f"|gAdded {label} (block {block.block_number}).|n")
        # Auto-register poster as participant on thread updates
        if hasattr(parent, "plot_number"):
            PlotParticipant.objects.get_or_create(
                thread=parent,
                character=caller,
                defaults={"character_name": caller.key},
            )
    return True


def _update_quit(caller):
    """EvEditor quit: clean up context."""
    caller.attributes.remove("plots_update_editor")
    caller.msg("Editor closed.")


# ---------------------------------------------------------------------------
# EvEditor callbacks and commands for Story so far
# ---------------------------------------------------------------------------


def _story_load(caller):
    """EvEditor load: the story as it was when the editor opened.

    Evennia loads again after every server reload. Reading the plot here would
    show someone else's later text while the save still checks the old version.
    """
    ctx = caller.attributes.get("plots_story_editor")
    return ctx["text"] if ctx else ""


def _story_save(caller, buffer):
    """EvEditor save: replace the story unless it changed since the editor opened."""
    from evennia_plots.models import PlotThread
    from evennia_plots.story import StoryChanged, StoryError, save_story

    ctx = caller.attributes.get("plots_story_editor")
    if not ctx:
        caller.msg("|rError: no editing context found.|n")
        return False

    def remember(text, version):
        caller.attributes.add(
            "plots_story_editor", {"plot_pk": ctx["plot_pk"], "text": text, "version": version}
        )

    try:
        plot = PlotThread.objects.get(pk=ctx["plot_pk"])
        saved = save_story(plot, caller, buffer, seen=ctx["version"])
    except PlotThread.DoesNotExist:
        caller.msg("That plot no longer exists. Your text is still in the editor.")
        return False
    except StoryChanged as exc:
        # They have now been shown this version, so the next save may replace it.
        remember(exc.text, exc.version)
        caller.msg(
            f"|wStory so far as it is now:|n\n{raw(exc.text) or '(empty)'}\n\n"
            f"{exc} Your text is still in the editor. Merge what you need, then save with "
            "|w:w|n. |w:q!|n quits without saving."
        )
        return False
    except StoryError as exc:
        caller.msg(f"{exc} Your text is still in the editor.")
        return False
    remember(saved.text, saved.version)
    if not saved.changed:
        caller.msg("No changes detected.")
    elif saved.text:
        caller.msg(f"|gStory so far saved for plot #{plot.plot_number}.|n")
    else:
        caller.msg(f"|gStory so far cleared for plot #{plot.plot_number}.|n")
    return True


def _story_quit(caller):
    """EvEditor quit: clean up context."""
    caller.attributes.remove("plots_story_editor")
    caller.cmdset.remove(StoryEditorCmdSet)
    caller.msg("Editor closed.")


class CmdStoryEditor(CmdEditorGroup):
    """Evennia's editor commands, but ``:wq`` and ``:q`` never lose unsaved text."""

    def parse(self):
        caller = self.caller
        if not (caller.ndb._eveditor or caller.attributes.has("_eveditor_saved")):
            # The editor itself is gone; don't hold on to the character.
            caller.cmdset.remove(StoryEditorCmdSet)
            caller.cmdset.remove(EvEditorCmdSet)
            caller.attributes.remove("plots_story_editor")
            caller.msg("That editor has already closed.")
            raise InterruptCommand
        super().parse()
        if self.editor._key != "plot_story":
            # Left behind by a story editor that vanished; this one isn't ours.
            caller.cmdset.remove(StoryEditorCmdSet)
            caller.attributes.remove("plots_story_editor")
            return
        # Evennia's flag is lost after a second reload and ignores undo.
        if ctx := caller.attributes.get("plots_story_editor"):
            buffer = normalize_newlines(self.editor.get_buffer()).strip()
            self.editor._unsaved = buffer != ctx["text"]

    def func(self):
        cmd = self.raw_string[: len(self.cmdstring)]
        if self.editor._key != "plot_story":
            super().func()
        elif cmd == ":wq":
            # Evennia quits here even when the save was refused.
            self.editor.save_buffer()
            if not self.editor._unsaved:
                self.editor.quit()
        elif cmd == ":q" and self.editor._unsaved:
            self.caller.msg(
                "You have unsaved text. |w:wq|n saves and quits; |w:q!|n quits without saving."
            )
        else:
            super().func()


class StoryEditorCmdSet(CmdSet):
    """Adds ``CmdStoryEditor`` on top of Evennia's own editor commands."""

    key = "storyeditorcmdset"
    priority = 151
    mergetype = "Union"

    def at_cmdset_creation(self):
        self.add(CmdStoryEditor())


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _resolve_thread(arg, caller):
    """
    Resolve a PlotThread from a '#N' id or partial name match.

    Visibility rules:
    - Staff (PLOTS_STAFF_LOCK) see threads of any status.
    - Players see: active public threads, threads they own, and invite-only threads
      they are invited to. A private thread is for its owners alone.

    Returns:
        (PlotThread, None) on unambiguous match.
        (None, error_str) on failure or ambiguity.
    """
    from evennia_plots.models import PlotThread

    arg = arg.strip()
    staff = is_plot_staff(caller)

    if arg.startswith("#"):
        num_str = arg[1:]
        if not num_str.isdigit():
            return None, f"'{arg}' is not a valid plot ID. Use #N (e.g. #5)."
        try:
            t = PlotThread.objects.get(plot_number=int(num_str))
        except PlotThread.DoesNotExist:
            return None, f"No plot #{num_str} found."
        if not staff and not t.can_view(caller):
            return None, f"No plot #{num_str} found."
        return t, None

    # Partial name match — build candidate pool
    qs = (
        PlotThread.objects.all()
        if staff
        else PlotThread.objects.filter(
            status=PlotThread.Status.ACTIVE, privacy__in=["public", "invite_only"]
        )
    )
    threads = list(qs)

    # For non-staff, also include plots the caller owns or is invited to
    if not staff:
        extra = (
            PlotThread.objects.filter(
                status__in=[PlotThread.Status.PROPOSED, PlotThread.Status.ACTIVE]
            )
            .filter(
                Q(owners__character=caller)
                | Q(invited_characters=caller) & ~Q(privacy=PlotThread.Privacy.PRIVATE)
            )
            .exclude(id__in=[t.id for t in threads])
            .distinct()
        )
        threads.extend(extra)

    name_map = {t.name: t for t in threads}
    for name, thread in name_map.items():
        if name.lower() == arg.lower():
            return thread, None
    matches = [t for name, t in name_map.items() if arg.lower() in name.lower()]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(f"#{t.plot_number} {t.name}" for t in matches[:5])
        return None, f"Multiple plots match '{arg}': {names}. Use #N to be specific."
    close = difflib.get_close_matches(arg, name_map.keys(), n=3, cutoff=0.5)
    if close:
        suggestions = ", ".join(f"#{name_map[n].plot_number} {n}" for n in close)
        return None, f"No plot '{arg}' found. Did you mean: {suggestions}?"
    return None, f"No plot matching '{arg}' found."


def _resolve_arc(arg, caller):
    """
    Resolve a PlotArc from a '#N' id or partial name match.

    Returns:
        (PlotArc, None) on success.
        (None, error_str) on failure.
    """
    from evennia_plots.models import PlotArc

    arg = arg.strip()

    if arg.startswith("#"):
        num_str = arg[1:]
        if not num_str.isdigit():
            return None, f"'{arg}' is not a valid arc ID. Use #N (e.g. #2)."
        try:
            return PlotArc.objects.get(arc_number=int(num_str)), None
        except PlotArc.DoesNotExist:
            return None, f"No plot arc #{num_str} found."

    try:
        return PlotArc.objects.get(name__iexact=arg), None
    except PlotArc.DoesNotExist:
        pass
    except PlotArc.MultipleObjectsReturned:
        return None, f"Multiple arcs match '{arg}'. Use #N to be specific."

    matches = list(PlotArc.objects.filter(name__icontains=arg))
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(f"#{a.arc_number} {a.name}" for a in matches[:5])
        return None, f"Multiple arcs match '{arg}': {names}. Use #N to be specific."
    return None, f"No plot arc matching '{arg}' found."


def _owner_names(plot):
    names = [o.character_name for o in plot.owners.all() if o.character_name]
    return ", ".join(names) or "none (staff manage it)"


def _format_thread_header(thread, caller):
    """Return a formatted header line for a plot."""
    tags = " ".join(f"|c[{t.name}]|n" for t in thread.tags.all()) or "|x(no tags)|n"
    status_color = {
        "proposed": "|y",
        "active": "|g",
        "concluded": "|b",
        "archived": "|x",
    }.get(thread.status, "")
    arc_str = f" | Arc: {thread.arc}" if thread.arc else ""
    if thread.arc and thread.arc.ends_notice:
        arc_str += f" | {thread.arc.ends_notice}"
    web_link = f" |lu{_plot_web_path(thread.pk)}|lt[↗]|le"
    led = " |y[Owner-led]|n" if thread.is_owner_led else ""
    return (
        f"|w== Plot #{thread.plot_number}: {thread.name} ==|n{web_link}{led}\n"
        f"Tags: {tags}\n"
        f"Status: {status_color}{thread.get_status_display()}|n"
        f" | Privacy: {thread.get_privacy_display()}"
        f" | Owners: {_owner_names(thread)}{arc_str}"
    )


def _day(moment):
    """Return the date of *moment* in the game's time zone."""
    return f"{timezone.localdate(moment):%Y-%m-%d}"


def _quiet_note(plot):
    """Status suffix for a plot marked by quiet.mark_quiet; empty unless it's quiet."""
    if plot.quiet_since is None:
        return ""
    return f" (quiet, no activity since {plot.quiet_since:%Y-%m-%d})"


def _arc_end_question(arc, plots):
    """Ask staff to confirm that concluding *arc* should end *plots*."""
    from evennia_plots.quiet import mark_quiet

    lines = [f"Concluding arc #{arc.arc_number} '{arc.name}' also ends its plots.", ""]
    count = len(plots.concluding)
    if count:
        lines.append(
            "This active plot will conclude:"
            if count == 1
            else f"These {count} active plots will conclude:"
        )
        for plot in mark_quiet(plots.concluding):
            lines.append(f"  #{plot.plot_number} {plot.name}{_quiet_note(plot)}")
        if plots.no_bonus:
            lines.append(
                f"{'It' if count == 1 else 'They'} will earn no conclusion bonus, because "
                "this arc's Plot Bonus multiplier is 0x."
            )
        lines.append("")
    count = len(plots.archiving)
    if count:
        lines.append(
            "This proposed plot never started and will be archived:"
            if count == 1
            else f"These {count} proposed plots never started and will be archived:"
        )
        lines.extend(f"  #{plot.plot_number} {plot.name}" for plot in plots.archiving)
        lines.append("")
    lines.append(
        f"To leave a plot out, cancel and use +arc/unlink #{arc.arc_number}=<plot#> first."
    )
    lines.append("Type yes to go ahead. Anything else cancels.")
    return "\n".join(lines)


def _arc_end_report(arc, outcome):
    """Say what concluding *arc* did to its plots."""
    lines = [f"|gArc #{arc.arc_number} '{arc.name}' concluded.|n"]
    if outcome.concluded:
        lines.append("Concluded with it:")
        lines.extend(f"  #{plot.plot_number} {plot.name}" for plot in outcome.concluded)
    if outcome.archived:
        lines.append("Archived, because they never started:")
        lines.extend(f"  #{plot.plot_number} {plot.name}" for plot in outcome.archived)
    if outcome.failed:
        lines.append(
            "These plots could not be ended and are unchanged. Try each one with the "
            "command shown, which will say what's wrong:"
        )
        for plot in outcome.failed:
            switch = "archive" if plot.status == "proposed" else "conclude"
            lines.append(f"  #{plot.plot_number} {plot.name}: +plot/{switch} #{plot.plot_number}")
    if outcome.changed:
        lines.append(
            "These plots changed status after you said yes, so they were left as they are. "
            "To end one, use the command shown:"
        )
        for plot in outcome.changed:
            switch = "archive" if plot.status == "proposed" else "conclude"
            lines.append(
                f"  #{plot.plot_number} {plot.name} (now {plot.get_status_display()}): "
                f"+plot/{switch} #{plot.plot_number}"
            )
    return "\n".join(lines)


def _thread_counts(plot, caller):
    """List suffix: open threads, Owner-led, and (for managers) waiting requests."""
    from evennia_plots.models import StoryThread

    counts = []
    open_count = plot.story_threads.filter(status=StoryThread.Status.OPEN).count()
    if open_count:
        counts.append(f"{open_count} open thread{'s' if open_count != 1 else ''}")
    if plot.is_owner_led:
        counts.append("Owner-led")
    if plot.can_manage(caller):
        waiting = plot.story_threads.filter(status=StoryThread.Status.REQUESTED).count()
        if waiting:
            counts.append(f"{waiting} request{'s' if waiting != 1 else ''} waiting")
    return "".join(f", {c}" for c in counts)


def _owner_characters(plot, skip=None):
    """The plot's owner characters, optionally leaving one out."""
    return [
        o.character
        for o in plot.owners.select_related("character")
        if o.character is not None and (skip is None or o.character.pk != skip.pk)
    ]


def _loose_end_note(plot):
    """After conclude/archive: name the threads left as loose ends, if any."""
    from evennia_plots.models import StoryThread

    loose = list(plot.story_threads.filter(status=StoryThread.Status.LOOSE_END))
    if not loose:
        return ""
    refs = ", ".join(t.ref for t in loose)
    return (
        f"\nLoose ends: {refs}. Leaving threads open is fine. To pick one up in a sequel, "
        f"use |w+thread/carry <#N.T>=<#sequel>|n."
    )


def _seal_note(thread):
    """After resolve/drop: say what happened to a sealed answer."""
    if not thread.has_sealed_answer:
        return ""
    if thread.sealed_answer_revealed:
        return "\nThe planned answer is now revealed."
    return (
        f"\nThe sealed answer stays sealed. Reveal it later with |w+thread/reveal {thread.ref}|n."
    )


def _last_thread_note(plot, caller):
    """After resolve/drop: point out /conclude once no thread is open."""
    from evennia_plots.models import StoryThread

    if plot.status not in ("active", "proposed") or not _can_edit_thread(plot, caller):
        return ""
    if plot.story_threads.filter(status=StoryThread.Status.OPEN).exists():
        return ""
    return f"\nThat was the last open thread. |w+plot/conclude #{plot.plot_number}|n ends the plot."


def _can_edit_thread(thread, caller):
    """Return True if caller is one of the plot's owners, or staff."""
    return thread.can_manage(caller)


def _resolve_story_thread(arg, caller):
    """Resolve a thread from ``#N.T`` (plot number, thread number).

    Returns:
        (StoryThread, None) on success, (None, error_str) otherwise.
    """
    from evennia_plots.models import StoryThread
    from evennia_plots.threads import visible_threads

    ref = arg.strip().lstrip("#")
    plot_part, dot, thread_part = ref.partition(".")
    if not dot or not plot_part.isdigit() or not thread_part.isdigit():
        return None, f"'{arg.strip()}' is not a thread reference. Use #<plot>.<thread>, e.g. #12.3."
    plot, err = _resolve_thread(f"#{plot_part}", caller)
    if err:
        return None, err
    thread = StoryThread.objects.filter(plot=plot, number=int(thread_part)).first()
    if thread is None or thread not in visible_threads(plot, caller):
        return None, f"No thread #{plot.plot_number}.{thread_part} found."
    return thread, None


def _resolve_plot_scope(arg, caller):
    """Resolve a plot or a scoped #N.M destination."""
    if arg.startswith("#") and "." in arg:
        scope, error = _resolve_story_thread(arg, caller)
        return (scope.plot, scope, None) if scope else (None, None, error)
    plot, error = _resolve_thread(arg, caller)
    return plot, None, error


def _exact_story_thread_numbers(reference):
    """Parse one entire positive ``#N.M`` address without unbounded integers."""
    if len(reference) > 64:
        return None
    match = re.fullmatch(r"#([0-9]+)\.([0-9]+)", reference)
    if match is None:
        return None
    plot_text, thread_text = (part.lstrip("0") for part in match.groups())
    if not plot_text or not thread_text:
        return None
    if len(plot_text) > 10 or len(thread_text) > 5:
        return None
    plot_number, thread_number = int(plot_text), int(thread_text)
    if plot_number > 2_147_483_647 or thread_number > 32_767:
        return None
    return plot_number, thread_number


def _same_db_identity(left, right):
    """Compare model identity without treating same-PK objects on other DBs as equal."""
    if left is None or right is None or not getattr(left, "pk", None):
        return False
    left_meta, right_meta = getattr(left, "_meta", None), getattr(right, "_meta", None)
    if left_meta is None or right_meta is None:
        return False
    return (
        left_meta.concrete_model is right_meta.concrete_model
        and left.pk == right.pk
        and left._state.db == right._state.db
    )


def _thread_line(thread, screenreader=False, *, viewer=None):
    """One line describing a thread for +plot <#N>."""
    from evennia_plots.models import StoryThread

    status = thread.status
    interests = list(thread.interests.all())
    leads = [i.character_name for i in interests if i.is_lead]
    others = sum(1 for i in interests if not i.is_lead)
    extras = []
    if leads:
        extras.append(f"led by {', '.join(leads)}")
    if others:
        extras.append(f"{others} interested")
    if status == StoryThread.Status.REQUESTED:
        extras.append(f"requested by {thread.created_by_name}")
    if status == StoryThread.Status.DECLINED and thread.decline_reason:
        extras.append(f"declined: {thread.decline_reason}")
    if status == StoryThread.Status.CARRIED:
        from evennia_plots.relationships import visible_carry

        destination = visible_carry(thread, viewer)
        if destination:
            extras.append(f"carried to {destination.ref}")
    tail = f" ({'; '.join(extras)})" if extras else ""
    if screenreader:
        held = ", held" if thread.is_held else ""
        return f"  {thread.ref} {thread.title} - {thread.get_status_display()}{held}{tail}"
    held = " |y[Held]|n" if thread.is_held else ""
    label = "" if status == StoryThread.Status.OPEN else f" |x[{thread.get_status_display()}]|n"
    return f"  |w{thread.ref}|n {thread.title}{held}{label}{tail}"


def _thread_section(plot, caller, screenreader=False):
    """Lines for the Threads section of +plot <#N>; empty when there are none.

    Open threads come first, held ones leading, then requests; finished
    threads follow with their resolutions. A sealed answer appears only once
    it has been revealed.
    """
    from evennia_plots.models import StoryThread
    from evennia_plots.threads import visible_threads

    threads = visible_threads(plot, caller)
    if not threads:
        return []
    live = (StoryThread.Status.OPEN, StoryThread.Status.REQUESTED)
    current = sorted(
        (t for t in threads if t.status in live),
        key=lambda t: (t.status != StoryThread.Status.OPEN, not t.is_held, t.number),
    )
    finished = [t for t in threads if t.status not in live]
    heading = f"Threads (contributions: {plot.get_contribution_policy_display().lower()})"
    lines = [f"{heading}:" if screenreader else f"\n|w--- {heading} ---|n"]
    for thread in current:
        lines.append(_thread_line(thread, screenreader, viewer=caller))
        if thread.detail:
            lines.append(f"      {thread.detail}")
    for thread in finished:
        lines.append(_thread_line(thread, screenreader, viewer=caller))
        if thread.status == StoryThread.Status.RESOLVED and thread.resolution:
            lines.append(f"      Resolved: {thread.resolution}")
        if thread.sealed_answer_revealed and thread.has_sealed_answer:
            lines.append(f"      The planned answer: {thread.sealed_answer}")
    return lines


def _story_section(plot, screenreader=False):
    """Lines for Story so far in +plot <#N>; empty when there is none."""
    if not plot.story_so_far:
        return []
    heading = "Story so far:" if screenreader else "\n|w--- Story so far ---|n"
    # The closing |n stops an unclosed colour code from running on.
    return [heading, f"{plot.story_so_far}|n"]


def _display_thread(thread, caller):
    """Return full plot detail text for +plot <#N>."""
    from evennia_plots.linked_subjects import Kind, project_links
    from evennia_plots.quiet import mark_quiet
    from evennia_plots.relationships import visible_sequels, visible_staff_log

    mark_quiet([thread])
    quiet_line = (
        f"Quiet: no activity since {thread.quiet_since:%Y-%m-%d}." if thread.quiet_since else ""
    )
    is_participant = thread.is_participant(caller)
    show_ooc = is_participant or is_plot_staff(caller)
    updates = thread.updates.all()

    if uses_screenreader(caller):
        tags_str = ", ".join(tag.name for tag in thread.tags.all()) or "none"
        arc_str = f", Arc #{thread.arc.arc_number} {thread.arc.name}" if thread.arc else ""
        lines = [
            f"Plot #{thread.plot_number}: {thread.name}",
            f"  Status: {thread.get_status_display()}"
            f" | Privacy: {thread.get_privacy_display()}"
            f" | Owners: {_owner_names(thread)}{arc_str}",
            f"  Tags: {tags_str}",
        ]
        if thread.arc and thread.arc.ends_notice:
            lines.append(f"  {thread.arc.ends_notice}")
        if quiet_line:
            lines.insert(2, f"  {quiet_line}")
        if thread.is_owner_led:
            lines.append("  Owner-led: its owners hold the answer to an open thread.")
        if thread.description:
            lines.append(f"  Tagline: {thread.description}")
        lines.extend(_story_section(thread, screenreader=True))
        lines.extend(_thread_section(thread, caller, screenreader=True))

        if updates:
            lines.append("Updates:")
            for u in updates:
                if u.update_type == "ooc" and not show_ooc:
                    continue
                label = "OOC Note" if u.update_type == "ooc" else "IC Update"
                date_str = _day(u.created_at)
                edited = f" (edited {_day(u.edited_at)})" if u.edited_at else ""
                lines.append(
                    f"  {label} block {u.block_number} by {u.author_name}, {date_str}{edited}:"
                )
                lines.append(f"    {u.content}")
        else:
            lines.append("  No updates yet. Use +plot/update to add IC narrative.")

        scene_count = len(project_links(thread, Kind.SCENE, caller))
        event_count = len(project_links(thread, Kind.EVENT, caller))
        post_count = len(project_links(thread, Kind.POST, caller))
        lines.append(
            f"Linked: {scene_count} scene(s), {event_count} event(s), {post_count} post(s)"
        )

        participants = thread.participants.filter(is_active=True).order_by("character_name")
        if participants:
            names = ", ".join(p.character_name for p in participants)
            lines.append(f"Participants: {names}")

        sequels = visible_sequels(thread, caller)
        related = thread.outgoing_links.filter(link_type="related", is_accepted=True)
        incoming_related = thread.incoming_links.filter(link_type="related", is_accepted=True)
        if sequels:
            names = ", ".join(str(plot) for plot in sequels)
            lines.append(f"Sequels to: {names}")
        if related.exists() or incoming_related.exists():
            rel_set = set()
            for lk in related:
                rel_set.add(f"#{lk.to_thread.plot_number} {lk.to_thread.name}")
            for lk in incoming_related:
                rel_set.add(f"#{lk.from_thread.plot_number} {lk.from_thread.name}")
            lines.append(f"Related: {', '.join(sorted(rel_set))}")
        return "\n".join(lines)

    lines = [_format_thread_header(thread, caller)]
    if quiet_line:
        lines.append(quiet_line)

    if thread.description:
        lines.append(f"\n|wTagline:|n {thread.description}")

    lines.extend(_story_section(thread))
    lines.extend(_thread_section(thread, caller))

    if updates:
        lines.append("\n|w--- Updates ---")
        for u in updates:
            if u.update_type == "ooc" and not show_ooc:
                continue
            label = "OOC Note" if u.update_type == "ooc" else "IC Update"
            date_str = _day(u.created_at)
            edited = f" |y[Last edited: {_day(u.edited_at)}]|n" if u.edited_at else ""
            lines.append(
                f"|n--- {label} (Block {u.block_number}) by {u.author_name} — {date_str} ---{edited}"
            )
            lines.append(u.content)
    else:
        lines.append("\n|x(No updates yet. Use +plot/update to add IC narrative.)|n")

    scene_count = len(project_links(thread, Kind.SCENE, caller))
    event_count = len(project_links(thread, Kind.EVENT, caller))
    post_count = len(project_links(thread, Kind.POST, caller))
    lines.append(
        f"\n|wLinked:|n {scene_count} scene(s), {event_count} event(s), {post_count} post(s)"
    )

    participants = thread.participants.filter(is_active=True).order_by("character_name")
    if participants:
        names = ", ".join(p.character_name for p in participants)
        lines.append(f"|wParticipants:|n {names}")

    sequels = visible_sequels(thread, caller)
    related = thread.outgoing_links.filter(link_type="related", is_accepted=True)
    incoming_related = thread.incoming_links.filter(link_type="related", is_accepted=True)
    pending_related = thread.incoming_links.filter(link_type="related", is_accepted=False)
    if sequels:
        names = ", ".join(str(plot) for plot in sequels)
        lines.append(f"|wSequels to:|n {names}")
    if related.exists() or incoming_related.exists():
        rel_set = set()
        for lk in related:
            rel_set.add(f"#{lk.to_thread.plot_number} {lk.to_thread.name}")
        for lk in incoming_related:
            rel_set.add(f"#{lk.from_thread.plot_number} {lk.from_thread.name}")
        lines.append(f"|wRelated:|n {', '.join(sorted(rel_set))}")
    if pending_related.exists() and _can_edit_thread(thread, caller):
        pend = ", ".join(
            f"#{lk.from_thread.plot_number} {lk.from_thread.name}" for lk in pending_related
        )
        lines.append(f"|y[Pending related links from: {pend} — use +plot/accept]|n")

    if is_plot_staff(caller) and thread.hook_log:
        lines.append("\n|w[Staff] Hook log:|n")
        for entry in thread.hook_log[-5:]:
            lines.append(f"  {entry['at'][:10]}: {entry['staff']} → {entry['target']}")

    if thread.staff_log and _can_edit_thread(thread, caller):
        lines.append("\n|w[Staff actions]|n")
        for entry in visible_staff_log(thread, caller, limit=5):
            detail = f": {entry['detail']}" if entry.get("detail") else ""
            lines.append(f"  {entry['at'][:10]}: {entry['staff']} {entry['action']}{detail}")

    lines.append("|w" + "=" * 50 + "|n")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CmdPlot
# ---------------------------------------------------------------------------


class CmdPlot(StrictSwitchMixin, MuxCommand):
    """
    Manage plots and their threads.

    Usage:
        +plot                              List active public plots
        +plot <#N|name>                    View a plot's details and threads
        +plot/list [<status>]              List plots by status, or quiet ones
        +plot/create <name>[=<tagline>]    Create a new plot (proposed)
        +plot/activate <#N>               Proposed → active
        +plot/desc <#N>=<tagline>          Edit the brief tagline
        +plot/story <#N>[=<text>]          Write Story so far
        +plot/update <#N>[=<text>]         Append an IC narrative update
        +plot/note <#N>[=<text>]     Append an OOC note (participants only)
        +plot/revise <#N>/<block#>    Edit an existing update block
        +plot/tag <#N>=<tag>               Add a tag to the plot
        +plot/major <#N>=<tag>         Add a major tag (staff only)
        +plot/untag <#N>=<tag>             Remove a tag
        +plot/tags [<tag>]                 List tags, or filter plots by a tag
        +plot/privacy <#N>=<public|private|invite>
        +plot/invite <#N>=<character>      Add to invite list
        +plot/owner <#N>=<character>       Add an owner
        +plot/unowner <#N>=<character>  Remove an owner
        +plot/contribute <#N>=<setting>    Who may contribute: owners, request or open
        +plot/follow <#N|#N.M>[=<detail>]  Follow privately for updates
        +plot/unfollow <#N|#N.M>          Stop following
        +plot/mute #N.M                   Mute inherited activity for one story thread
        +plot/unmute #N.M                 Restore inherited activity for one story thread
        +plot/mine                        Show your follows, mutes, ownership and interests
        +plot/scene <#N|#N.M>=<scene#>     Link a scene to this plot
        +plot/post <#N|#N.M>=<board>/<post>  Link a board post
        +plot/event <#N|#N.M>=<event#>     Link a calendar event
        +plot/sequel <#N>=<#M>            Declare #N as sequel to #M
        +plot/relate <#N>=<#M>            Propose a related link (requires acceptance)
        +plot/accept <#N>=<#M>     Accept a pending related link from #M
        +plot/conclude <#N>               Conclude a plot (computes bonus XP)
        +plot/request-conclude <#N>       Ask staff to conclude or archive a plot
        +plot/archive <#N>               Archive a plot (staff only)

    Use +thread to view and manage questions, problems and leads inside a plot.

    A plot links scenes, board posts and calendar events into a storyline.
    Concluding a plot awards up to 5 bonus XP to all participants. Threads are
    a tool for running a plot together; they never affect XP. A held thread is
    one whose answer the owners already know; its sealed answer stays sealed
    until an owner reveals it. Mutes apply to future inherited routine activity.
    An explicit thread follow overrides its saved mute.

    Story so far says where the plot stands, in at most 2,000 characters. With
    =<text> you replace it; without, you open an editor on it. Owners and staff
    can edit it. If +plot/contribute is open, so can invited characters and
    participants while the plot is active. Old versions are kept.

    An active plot with no recent activity goes quiet and leaves +plot and
    +plot/list active. Use +plot/list quiet to see quiet plots. A quiet plot
    works as before, and any update, story edit, link or thread change brings
    it back.
    """

    key = "+plot"
    aliases = []  # noqa: RUF012
    help_category = "Storytelling"
    locks = "cmd:all()"

    switch_options = (
        "list",
        "create",
        "activate",
        "desc",
        "update",
        "note",
        "revise",
        "tag",
        "major",
        "untag",
        "tags",
        "privacy",
        "invite",
        "owner",
        "unowner",
        "follow",
        "unfollow",
        "mute",
        "unmute",
        "mine",
        "scene",
        "post",
        "event",
        "sequel",
        "relate",
        "accept",
        "conclude",
        "request-conclude",
        "archive",
        "contribute",
        "story",
    )

    def func(self):
        sw = self.switches
        caller = self.caller
        args = self.args.strip()
        lhs = self.lhs.strip() if self.lhs else ""
        rhs = self.rhs.strip() if self.rhs else ""

        if not sw:
            if not args:
                return self._do_list(status_filter="active", tag_filter=None)
            thread, err = _resolve_thread(args, caller)
            if err:
                caller.msg(err)
                return
            caller.msg(_display_thread(thread, caller))
            return

        if "contribute" in sw:
            if not lhs or not rhs:
                # Words, because "|r" and "|o" would be read as colour codes.
                caller.msg(
                    "Usage: +plot/contribute <#N>=<setting>, where setting is owners, request "
                    "or open."
                )
                return
            return self._do_contribution_policy(lhs, rhs)

        if "owner" in sw or "unowner" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+plot/owner <#N>=<character>|n")
                return
            return self._do_owner(lhs, rhs, remove="unowner" in sw)

        if "list" in sw:
            status = args.lower() or "active"
            if status not in ("active", "quiet", "proposed", "concluded", "archived"):
                # Commas, because "|c" and "|a" would be read as colour codes.
                caller.msg(
                    "Usage: +plot/list [<status>], where status is active, quiet, proposed, "
                    "concluded or archived."
                )
                return
            return self._do_list(status_filter=status)

        if "create" in sw:
            if not lhs:
                caller.msg("Usage: |w+plot/create <name>[=<tagline>]|n")
                return
            from evennia_plots.models import PlotThread

            thread = PlotThread.create_thread(name=lhs, creator=caller, description=rhs)
            caller.msg(
                f"|gCreated plot #{thread.plot_number}: {thread.name}|n (proposed)\n"
                f"Use |w+plot/activate #{thread.plot_number}|n to open it for contributions."
            )
            return

        if "activate" in sw:
            thread, err = _resolve_thread(lhs or args, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_thread(thread, caller):
                caller.msg("Only the plot's owners (or staff) can activate it.")
                return
            if thread.status != "proposed":
                caller.msg(f"Plot is already {thread.get_status_display()}.")
                return
            try:
                thread.activate(require_proposed=True)
            except ValueError as exc:
                caller.msg(str(exc))
                return
            joined = ""
            if _setting_on("PLOTS_JOIN_CURRENT_ARC") and thread.arc:
                joined = f" It's part of arc #{thread.arc.arc_number} '{thread.arc.name}'."
            caller.msg(f"|gPlot #{thread.plot_number} '{thread.name}' is now active.|n{joined}")
            return

        if "desc" in sw:
            thread, err = _resolve_thread(lhs or args, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_thread(thread, caller):
                caller.msg("Only the plot's owners (or staff) can edit the tagline.")
                return
            if not rhs:
                caller.msg("Usage: |w+plot/desc <#N>=<tagline>|n")
                return
            if len(rhs) > 500:
                caller.msg("Tagline must be 500 characters or fewer.")
                return
            thread.description = rhs
            thread.save(update_fields=["description"])
            caller.msg(f"Tagline updated for #{thread.plot_number}.")
            return

        if "story" in sw:
            if not lhs:
                caller.msg("Usage: |w+plot/story <#N>[=<text>]|n")
                return
            return self._do_story(lhs, rhs)

        if "revise" in sw:
            return self._do_update_edit(args)

        if "update" in sw or "note" in sw:
            return self._do_update(lhs or args, rhs, "ooc" if "note" in sw else "ic")

        if "tag" in sw or "major" in sw:
            if not lhs or not rhs:
                caller.msg(f"Usage: +plot/{sw[0]} <#N>=<tag>")
                return
            return self._do_tag(lhs, rhs, make_major="major" in sw)

        if "tags" in sw:
            if args:
                return self._do_list(tag_filter=args)
            return self._do_tags()

        if "untag" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+plot/untag <#N>=<tag>|n")
                return
            return self._do_untag(lhs, rhs)

        if "privacy" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+plot/privacy <#N>=<public|private|invite>|n")
                return
            return self._do_privacy(lhs, rhs)

        if "invite" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+plot/invite <#N>=<character>|n")
                return
            return self._do_invite(lhs, rhs)

        if "follow" in sw and "unfollow" not in sw:
            if not lhs and not args:
                caller.msg("Usage: |w+plot/follow <#N|#N.M>[=<detail>]|n")
                return
            return self._do_follow(lhs or args, rhs)

        if "unfollow" in sw:
            if not lhs and not args:
                caller.msg("Usage: |w+plot/unfollow <#N|#N.M>|n")
                return
            return self._do_unfollow(lhs or args)

        if "mute" in sw or "unmute" in sw:
            return self._do_mute(args, mute="mute" in sw)

        if "mine" in sw:
            return self._do_mine()

        if sw[0] in ("scene", "post", "event"):
            if not lhs or not rhs:
                caller.msg(f"Usage: +plot/{sw[0]} <#N>=<reference>")
                return
            return getattr(self, f"_do_link_{sw[0]}")(lhs, rhs)

        if "sequel" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+plot/sequel <#N>=<#M>|n  (makes #N a sequel to #M)")
                return
            return self._do_sequel(lhs, rhs)

        if "relate" in sw or "accept" in sw:
            if not lhs or not rhs:
                caller.msg(f"Usage: +plot/{sw[0]} <#N>=<#M>")
                return
            if "accept" in sw:
                return self._do_relate_accept(lhs, rhs)
            return self._do_relate(lhs, rhs)

        if "conclude" in sw:
            if not lhs and not args:
                caller.msg("Usage: |w+plot/conclude <#N>|n")
                return
            return self._do_conclude(lhs or args)

        if "request-conclude" in sw:
            if not lhs and not args:
                caller.msg("Usage: |w+plot/request-conclude <#N>|n")
                return
            return self._do_request_conclude(lhs or args)

        if "archive" in sw:
            if not is_plot_staff(caller):
                caller.msg("Only staff can archive plots.")
                return
            if not lhs and not args:
                caller.msg("Usage: |w+plot/archive <#N>|n")
                return
            return self._do_archive(lhs or args)

        caller.msg("Unknown switch. See |w+help +plot|n for options.")

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _do_list(self, status_filter=None, tag_filter=None):
        from evennia_plots.linked_subjects import Kind, project_links
        from evennia_plots.models import PlotThread
        from evennia_plots.quiet import exclude_quiet, mark_quiet, only_quiet, quiet_after_days

        caller = self.caller
        staff = is_plot_staff(caller)
        quiet = status_filter == "quiet"
        if quiet and quiet_after_days() is None:
            caller.msg("Quiet plots are turned off in this game.")
            return

        qs = (
            PlotThread.objects.all()
            if staff
            else PlotThread.objects.filter(
                status=PlotThread.Status.ACTIVE, privacy__in=["public", "invite_only"]
            )
        )

        if quiet:
            qs = only_quiet(qs)
        elif status_filter:
            qs = (
                PlotThread.objects.all().filter(status=status_filter)
                if staff
                else qs.filter(status=status_filter)
            )
            if status_filter == "active":
                qs = exclude_quiet(qs)

        if tag_filter:
            qs = qs.filter(tags__name__icontains=tag_filter).distinct()

        threads = mark_quiet(qs.prefetch_related("tags").order_by("-created_at"))

        if not threads:
            filter_desc = ""
            if tag_filter:
                filter_desc = f" with tag '{tag_filter}'"
            self.caller.msg(f"No plots found{filter_desc}.")
            return

        if uses_screenreader(caller):
            filter_label = f" (status: {status_filter})" if status_filter else ""
            filter_label += f" (tag: {tag_filter})" if tag_filter else ""
            count = len(threads)
            lines = [f"Plots{filter_label}: {count} plot{'s' if count != 1 else ''}"]
            for t in threads:
                tags_str = ", ".join(tag.name for tag in t.tags.all()) or "none"
                arc_str = f", Arc #{t.arc.arc_number} {t.arc.name}" if t.arc else ""
                scene_count = len(project_links(t, Kind.SCENE, caller))
                lines.append(
                    f"  #{t.plot_number} {t.name}"
                    f" |lu{_plot_web_path(t.pk)}|lt[↗]|le"
                    f" — {t.get_status_display()}{_quiet_note(t)}, Owners: {_owner_names(t)}"
                    f", Tags: {tags_str}{arc_str}, {scene_count} scene(s)"
                    f"{_thread_counts(t, caller)}"
                )
                if t.description:
                    lines.append(f"    {t.description}")
            caller.msg("\n".join(lines))
            return

        lines = ["|w== Plots ==|n"]
        for t in threads:
            tags_str = " ".join(f"|c[{tag.name}]|n" for tag in t.tags.all())
            status_color = {
                "proposed": "|y",
                "active": "|g",
                "concluded": "|b",
                "archived": "|x",
            }.get(t.status, "")
            arc_str = f" [Arc #{t.arc.arc_number}]" if t.arc else ""
            scene_count = len(project_links(t, Kind.SCENE, caller))
            lines.append(
                f"  |w#{t.plot_number}|n {t.name}"
                f" |lu{_plot_web_path(t.pk)}|lt[↗]|le {tags_str}\n"
                f"       {status_color}{t.get_status_display()}|n{_quiet_note(t)}"
                f" | {_owner_names(t)}{arc_str} | {scene_count} scene(s)"
                f"{_thread_counts(t, caller)}"
            )
            if t.description:
                lines.append(f"       {t.description}")
        caller.msg("\n".join(lines))

    def _do_update(self, thread_arg, inline_text, update_type):
        from evennia_plots.models import PlotUpdate

        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        if not thread.can_update(caller):
            if thread.status != "active":
                caller.msg(
                    f"Plot #{thread.plot_number} is {thread.get_status_display()} and not accepting updates."
                )
            else:
                caller.msg("You must be a participant or an owner to post updates.")
            return
        if update_type == "ooc" and not thread.is_participant(caller) and not is_plot_staff(caller):
            caller.msg("Only participants and staff can post OOC notes.")
            return

        if inline_text:
            try:
                block = PlotUpdate.create_update(
                    parent=thread,
                    author=caller,
                    content=inline_text,
                    update_type=update_type,
                )
            except PermissionDenied as exc:
                caller.msg(str(exc))
                return
            label = "OOC note" if update_type == "ooc" else "IC update"
            caller.msg(f"|gAdded {label} (block {block.block_number}) to #{thread.plot_number}.|n")
            from evennia_plots.models import PlotParticipant

            PlotParticipant.objects.get_or_create(
                thread=thread,
                character=caller,
                defaults={"character_name": caller.key},
            )
        else:
            if caller.attributes.get("plots_update_editor"):
                caller.msg("You already have an editor open. Finish it first (|w:q|n or |w:wq|n).")
                return
            caller.attributes.add(
                "plots_update_editor",
                {
                    "mode": "new",
                    "parent_model": "PlotThread",
                    "parent_pk": thread.pk,
                    "update_type": str(update_type),
                },
            )
            EvEditor(
                caller,
                loadfunc=_update_load,
                savefunc=_update_save,
                quitfunc=_update_quit,
                key="plot_update",
                persistent=True,
            )

    def _do_update_edit(self, arg):
        caller = self.caller
        if "/" not in arg:
            caller.msg("Usage: |w+plot/revise <#N>/<block#>|n")
            return
        thread_arg, _, block_str = arg.partition("/")
        if not block_str.isdigit():
            caller.msg("Block number must be an integer.")
            return
        thread, err = _resolve_thread(thread_arg.strip(), caller)
        if err:
            caller.msg(err)
            return
        from evennia_plots.models import PlotUpdate

        try:
            block = PlotUpdate.objects.get(thread=thread, block_number=int(block_str))
        except PlotUpdate.DoesNotExist:
            caller.msg(f"Block {block_str} not found on plot #{thread.plot_number}.")
            return
        if not is_plot_staff(caller) and (block.author_id is None or block.author_id != caller.id):
            caller.msg("You can only edit your own update blocks.")
            return
        if caller.attributes.get("plots_update_editor"):
            caller.msg("You already have an editor open. Finish it first (|w:q|n or |w:wq|n).")
            return
        caller.attributes.add("plots_update_editor", {"mode": "edit", "block_pk": block.pk})
        EvEditor(
            caller,
            loadfunc=_update_load,
            savefunc=_update_save,
            quitfunc=_update_quit,
            key="plot_update_edit",
            persistent=True,
        )

    def _do_story(self, plot_arg, text):
        from evennia_plots.story import StoryError, read_story, refusal, save_story

        caller = self.caller
        plot, err = _resolve_thread(plot_arg, caller)
        if err:
            caller.msg(err)
            return
        if text:
            try:
                saved = save_story(plot, caller, text)
            except StoryError as exc:
                caller.msg(str(exc))
                return
            if saved.changed:
                caller.msg(f"|gStory so far saved for plot #{plot.plot_number}.|n")
            else:
                caller.msg("No changes detected.")
            return

        if reason := refusal(plot, caller):
            caller.msg(reason)
            return
        if caller.ndb._eveditor or caller.attributes.has("_eveditor_saved"):
            caller.msg("You already have an editor open. Finish it first (|w:q|n or |w:wq|n).")
            return
        current, version = read_story(plot)
        caller.attributes.add(
            "plots_story_editor", {"plot_pk": plot.pk, "text": current, "version": version}
        )
        EvEditor(
            caller,
            loadfunc=_story_load,
            savefunc=_story_save,
            quitfunc=_story_quit,
            key="plot_story",
            persistent=True,
        )
        caller.cmdset.add(StoryEditorCmdSet, persistent=True)

    def _do_tag(self, thread_arg, tag_name, make_major=False):
        from evennia_links.topics import topic_write
        from evennia_plots.models import PlotThread

        with topic_write(PlotThread, self.caller):
            caller = self.caller
            if make_major and not is_plot_staff(caller):
                caller.msg("Only staff can create major tags.")
                return
            thread, err = _resolve_thread(thread_arg, caller)
            if err:
                caller.msg(err)
                return
            from evennia_plots.models import PlotTag

            tag, created = PlotTag.objects.get_or_create(
                name__iexact=tag_name,
                defaults={
                    "name": tag_name,
                    "is_major": make_major,
                    "created_by": caller,
                    "created_by_name": caller.key,
                },
            )
            if not created and make_major and not tag.is_major:
                tag.is_major = True
                tag.save(update_fields=["is_major"])
                caller.msg(f"Tag '{tag.name}' upgraded to major.")
            thread.tags.add(tag)
            action = "created and added" if created else "added"
            caller.msg(f"|gTag '{tag.name}' {action} to #{thread.plot_number}.|n")

    def _do_tags(self):
        from evennia_plots.models import PlotTag

        tags = list(PlotTag.objects.all())
        if not tags:
            self.caller.msg("No plot tags yet.")
            return
        lines = ["|w== Plot Tags ==|n", "|yMajor tags:|n"]
        major = [t for t in tags if t.is_major]
        minor = [t for t in tags if not t.is_major]
        if major:
            for t in major:
                count = t.threads.count() + t.arcs.count()
                lines.append(f"  |w{t.name}|n ({count} plot/arc(s))")
        else:
            lines.append("  (none)")
        lines.append("|wMinor tags:|n")
        if minor:
            for t in minor:
                count = t.threads.count() + t.arcs.count()
                lines.append(f"  {t.name} ({count})")
        else:
            lines.append("  (none)")
        self.caller.msg("\n".join(lines))

    def _do_untag(self, thread_arg, tag_name):
        from evennia_links.topics import topic_write
        from evennia_plots.models import PlotThread

        with topic_write(PlotThread, self.caller):
            caller = self.caller
            thread, err = _resolve_thread(thread_arg, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_thread(thread, caller):
                caller.msg("Only the plot's owners (or staff) can remove tags.")
                return
            from evennia_plots.models import PlotTag

            try:
                tag = PlotTag.objects.get(name__iexact=tag_name)
            except PlotTag.DoesNotExist:
                caller.msg(f"Tag '{tag_name}' not found.")
                return
            thread.tags.remove(tag)
            caller.msg(f"Removed tag '{tag.name}' from #{thread.plot_number}.")

    def _do_privacy(self, thread_arg, privacy_val):
        from evennia_links.topics import topic_write
        from evennia_plots.models import PlotThread

        with topic_write(PlotThread, self.caller):
            caller = self.caller
            thread, err = _resolve_thread(thread_arg, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_thread(thread, caller):
                caller.msg("Only the plot's owners (or staff) can change privacy.")
                return
            from evennia_plots.follows import reconcile, reconcile_mutes
            from evennia_plots.models import with_topic_plot_writer

            mapping = {
                "public": PlotThread.Privacy.PUBLIC,
                "private": PlotThread.Privacy.PRIVATE,
                "invite": PlotThread.Privacy.INVITE_ONLY,
                "invite_only": PlotThread.Privacy.INVITE_ONLY,
            }
            choice = mapping.get(privacy_val.lower())
            if not choice:
                caller.msg("Privacy must be |wpublic|n, |wprivate|n, or |winvite|n.")
                return

            def write(current):
                if not current.can_manage(caller):
                    raise PermissionDenied
                reconcile_mutes(current, using=current._state.db)
                current.privacy = choice
                current.save(update_fields=["privacy"])
                reconcile(current, using=current._state.db)
                return current.get_privacy_display()

            try:
                privacy = with_topic_plot_writer(thread, write)
            except PermissionDenied:
                caller.msg("Only the plot's owners (or staff) can change privacy.")
                return
            caller.msg(f"Plot #{thread.plot_number} privacy set to {privacy}.")

    def _do_invite(self, thread_arg, char_name):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_thread(thread, caller):
            caller.msg("Only the plot's owners (or staff) can manage invitations.")
            return
        target = caller.search(char_name, global_search=True)
        if not target:
            return
        thread.invited_characters.add(target)
        caller.msg(f"|g{target.key} invited to #{thread.plot_number}.|n")
        target.msg(
            f"|y[Plot]|n {caller.key} has invited you to contribute to: "
            f"|w{thread.name}|n (#{thread.plot_number})"
        )

    def _do_follow(self, reference, detail):
        self._change_follow(reference, follow=True, detail=detail)

    def _do_unfollow(self, reference):
        self._change_follow(reference, follow=False)

    def _change_follow(self, reference, *, follow, detail=""):
        from evennia_plots.follows import MAX_PLOT_FOLLOWS, change_follow

        plot, scope, error = _resolve_plot_scope(reference, self.caller)
        if error:
            self.caller.msg(error)
            return
        try:
            result = change_follow(plot, self.caller, scope, follow=follow, detail=detail)
        except PermissionDenied as exc:
            self.caller.msg(str(exc))
            return
        label = f"{scope.ref}: {scope.title}" if scope else str(plot)
        messages = {
            "following": f"Now following {label} privately.",
            "removed": f"Unfollowed {label}.",
            "missing": f"You are not following {label}.",
            "owner": "You follow this plot automatically while you own it.",
            "limit": f"You can explicitly follow at most {MAX_PLOT_FOLLOWS} plots.",
        }
        self.caller.msg(messages[result])

    def _origin_authorized(self):
        """Authorize this character and, when present, its exact originating session."""
        from evennia.objects.models import ObjectDB

        caller = self.caller
        if not isinstance(caller, ObjectDB) or not caller.pk:
            return False
        session = getattr(self, "session", None)
        if session is None:
            return True
        try:
            puppet = session.get_puppet()
            account = session.get_account()
        except Exception:
            return False
        return _same_db_identity(caller, puppet) and _same_db_identity(
            getattr(caller, "account", None), account
        )

    def _private_reply(self, text):
        """Send private preference output only to the exact command session."""
        session = getattr(self, "session", None)
        if session is None:
            self.caller.msg(text)
        elif not self._origin_authorized():
            self.msg(
                "Use this command from the character controlled by this session.",
                session=session,
            )
        else:
            self.msg(text, session=session)

    def _do_mute(self, reference, *, mute):
        from django.db import router
        from evennia.objects.models import ObjectDB

        from evennia_plots.follows import change_mute, mute_storage_ready
        from evennia_plots.models import PlotThread

        usage = "Usage: +plot/mute #N.M" if mute else "Usage: +plot/unmute #N.M"
        if getattr(self, "rhs", None) is not None:
            self._private_reply(f"{usage} (do not use = with this command).")
            return
        parsed = _exact_story_thread_numbers(reference)
        if parsed is None:
            self._private_reply(usage)
            return
        if not self._origin_authorized():
            self._private_reply("Use this command from the character controlled by this session.")
            return
        plot_number, thread_number = parsed
        using = router.db_for_read(PlotThread, instance=self.caller)
        if (
            router.db_for_write(PlotThread, instance=self.caller) != using
            or router.db_for_read(ObjectDB, instance=self.caller) != using
            or router.db_for_write(ObjectDB, instance=self.caller) != using
            or not mute_storage_ready(using, instance=self.caller)
        ):
            result = "unavailable"
        else:
            plot = PlotThread.objects.using(using).filter(plot_number=plot_number).first()
            if plot is None:
                result = "not_found"
            else:
                authorize = (
                    self._origin_authorized if getattr(self, "session", None) is not None else None
                )
                result = change_mute(
                    plot,
                    self.caller,
                    thread_number,
                    mute=mute,
                    authorize=authorize,
                )
        if result == "not_found":
            message = "No such thread, or you cannot view it."
        elif result == "unavailable":
            message = "Thread mutes are unavailable on this database until Plots migration 0009 is applied."
        elif result == "unauthorized":
            message = "Use this command from the character controlled by this session."
        elif result == "follow_parent":
            if mute:
                message = f"Follow the parent plot with +plot/follow #{plot_number} before muting this thread."
            else:
                message = "Follow the parent plot to manage this thread mute."
        elif result == "muted":
            message = f"Saved a mute for inherited activity on #{plot_number}.{thread_number}."
        elif result == "already_muted":
            message = (
                f"The inherited activity mute for #{plot_number}.{thread_number} is already saved."
            )
        elif result == "unmuted":
            message = (
                f"Removed the saved mute for #{plot_number}.{thread_number}. "
                "New activity can reach you. Missed activity is not replayed."
            )
        else:
            message = f"No saved mute for #{plot_number}.{thread_number}."
        self._private_reply(message)

    def _do_mine(self):
        from django.db import router
        from evennia.objects.models import ObjectDB

        from evennia_plots.follows import interests, subscriptions
        from evennia_plots.models import PlotThread

        character = self.caller
        if not self._origin_authorized():
            self._private_reply("Use +plot/mine from the character controlled by this session.")
            return
        using = character._state.db or router.db_for_read(ObjectDB, instance=character)
        groups = {
            "Explicit follows": [],
            "Owned plots": [],
            "Thread leads": [],
            "Thread interests": [],
        }
        for row in subscriptions(character, using=using):
            scope = row.story_thread
            label = f"{scope.ref}: {scope.title}" if scope else str(row.plot)
            groups["Explicit follows"].append(f"{label} — {row.detail}" if row.detail else label)
        from evennia_plots.follows import mute_listing

        mute_rows = mute_listing(character, using=using)
        if mute_rows is not None:
            groups["Thread mutes"] = [
                f"{reference}: {title} — "
                + (
                    "saved, overridden by an explicit thread follow"
                    if state == "overridden"
                    else "active"
                )
                for reference, title, state in mute_rows
            ]
        groups["Owned plots"] = [
            str(plot)
            for plot in PlotThread.objects.using(using)
            .filter(owners__character_id=character.pk)
            .order_by("plot_number")
        ]
        for role in interests(character, using=using):
            title = "Thread leads" if role.is_lead else "Thread interests"
            groups[title].append(f"{role.thread.ref}: {role.thread.title}")
        lines = ["Your plots and threads"]
        for title, items in groups.items():
            lines.extend((title, *(items or ["None."])))
        lines.append("Use +plot/unfollow #N or +plot/unfollow #N.M to remove an explicit follow.")
        lines.append("You follow owned plots automatically while you own them.")
        if mute_rows is not None:
            lines.append("Use +plot/mute #N.M or +plot/unmute #N.M to manage a thread mute.")
        self._private_reply("\n".join(lines))

    def _do_link_scene(self, thread_arg, scene_arg):
        caller = self.caller
        thread, scope, err = _resolve_plot_scope(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        destination = scope.ref if scope else f"#{thread.plot_number}"
        if not thread.can_link(caller):
            caller.msg(f"You don't have permission to link content to {destination}.")
            return
        try:
            from evennia_scenes.models import Scene
        except ImportError:
            caller.msg("Scene linking requires the evennia_scenes app to be installed.")
            return
        if not scene_arg.isdecimal():
            caller.msg("Scene ID must be an integer.")
            return
        try:
            scene = Scene.objects.get(pk=int(scene_arg))
        except Scene.DoesNotExist:
            caller.msg("No accessible scene found.")
            return
        from evennia_plots.models import ScenePlotLink

        try:
            _, created = ScenePlotLink.create_link(
                scene=scene, thread=thread, linked_by=caller, story_thread=scope
            )
        except (ObjectDoesNotExist, PermissionDenied):
            caller.msg("No accessible scene found.")
            return
        if created:
            caller.msg(f"|gLinked scene #{scene_arg} to plot {destination}.|n")
        else:
            caller.msg(f"Scene #{scene_arg} is already linked to {destination}.")

    def _do_link_post(self, thread_arg, post_arg):
        caller = self.caller
        thread, scope, err = _resolve_plot_scope(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        destination = scope.ref if scope else f"#{thread.plot_number}"
        if not thread.can_link(caller):
            caller.msg(f"You don't have permission to link content to {destination}.")
            return
        if _lookup_board is None:
            caller.msg("Board post linking requires the evennia_boards app to be installed.")
            return
        if "/" not in post_arg:
            caller.msg("Usage: |w+plot/post <#N|#N.M>=<board#>/<post#>|n")
            return
        board_str, _, post_str = post_arg.partition("/")
        if not post_str.strip().isdecimal():
            caller.msg("Post number must be an integer.")
            return
        board, err = _lookup_board(board_str.strip())
        if err:
            caller.msg("No accessible board post found.")
            return
        post, err = _lookup_post(board, post_str.strip())
        if err:
            caller.msg("No accessible board post found.")
            return
        from evennia_plots.models import PlotBoardLink

        try:
            _, created = PlotBoardLink.create_link(
                thread, post, linked_by=caller, story_thread=scope
            )
        except (ObjectDoesNotExist, PermissionDenied):
            caller.msg("No accessible board post found.")
            return
        if created:
            caller.msg(f"|gLinked post {board.name}/{post.post_number} to {destination}.|n")
        else:
            caller.msg(f"That post is already linked to {destination}.")

    def _do_link_event(self, thread_arg, event_arg):
        caller = self.caller
        thread, scope, err = _resolve_plot_scope(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        destination = scope.ref if scope else f"#{thread.plot_number}"
        if not thread.can_link(caller):
            caller.msg(f"You don't have permission to link content to {destination}.")
            return
        if not event_arg.isdecimal():
            caller.msg("Event ID must be an integer.")
            return
        try:
            from evennia_calendar.models import CalendarEvent
        except ImportError:
            caller.msg("Calendar event linking requires the evennia_calendar app to be installed.")
            return
        try:
            event = CalendarEvent.objects.get(pk=int(event_arg))
        except CalendarEvent.DoesNotExist:
            caller.msg("No accessible calendar event found.")
            return
        from evennia_plots.models import PlotCalendarLink

        try:
            link, created = PlotCalendarLink.create_link(
                thread=thread, event=event, linked_by=caller, story_thread=scope
            )
        except (ObjectDoesNotExist, PermissionDenied):
            caller.msg("No accessible calendar event found.")
            return
        if created:
            notice = " |g(advance notice bonus met!)|n" if link.advance_notice_met else ""
            caller.msg(f"|gLinked event #{event_arg} ({event.title}) to {destination}.{notice}|n")
        else:
            caller.msg(f"Event #{event_arg} is already linked to {destination}.")

    def _do_sequel(self, thread_arg, target_arg):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        target, err = _resolve_thread(target_arg, caller)
        if err:
            caller.msg(err)
            return
        if thread == target:
            caller.msg("A plot cannot be a sequel to itself.")
            return
        if not _can_edit_thread(thread, caller):
            caller.msg("Only the plot's owners (or staff) can add sequel links.")
            return
        from evennia_plots.models import ThreadLink

        try:
            _, created = ThreadLink.create_sequel(thread, target, caller)
        except PermissionDenied as exc:
            caller.msg(str(exc))
            return
        if created:
            caller.msg(
                f"|gMarked #{thread.plot_number} '{thread.name}' as a sequel to "
                f"#{target.plot_number} '{target.name}'.|n"
            )
        else:
            caller.msg("A link between those plots already exists.")

    def _do_relate(self, thread_arg, target_arg):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        target, err = _resolve_thread(target_arg, caller)
        if err:
            caller.msg(err)
            return
        if thread == target:
            caller.msg("A plot cannot be related to itself.")
            return
        if not _can_edit_thread(thread, caller):
            caller.msg("Only the plot's owners (or staff) can propose related links.")
            return
        from evennia_plots.models import ThreadLink

        _, created = ThreadLink.objects.get_or_create(
            from_thread=thread,
            to_thread=target,
            defaults={
                "link_type": ThreadLink.LinkType.RELATED,
                "created_by": caller,
                "created_by_name": caller.key,
                "is_accepted": False,
            },
        )
        if created:
            caller.msg(
                f"|gProposed a related link: #{thread.plot_number} ↔ #{target.plot_number}.|n\n"
                f"An owner of '{target.name}' must accept with "
                f"|w+plot/accept #{target.plot_number}=#{thread.plot_number}|n."
            )
            for owner in _owner_characters(target, skip=caller):
                owner.msg(
                    f"|y[Plot]|n {caller.key} has proposed a 'related' link between "
                    f"#{thread.plot_number} '{thread.name}' and your plot "
                    f"#{target.plot_number} '{target.name}'.\n"
                    f"Accept with: |w+plot/accept #{target.plot_number}=#{thread.plot_number}|n"
                )
        else:
            caller.msg("A link between those plots already exists (or is pending).")

    def _do_relate_accept(self, thread_arg, from_arg):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        from_thread, err = _resolve_thread(from_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_thread(thread, caller):
            caller.msg("Only the plot's owners (or staff) can accept related links.")
            return
        from evennia_plots.models import ThreadLink

        try:
            link = ThreadLink.objects.get(
                from_thread=from_thread,
                to_thread=thread,
                link_type=ThreadLink.LinkType.RELATED,
                is_accepted=False,
            )
        except ThreadLink.DoesNotExist:
            caller.msg(
                f"No pending related link from #{from_thread.plot_number} to #{thread.plot_number}."
            )
            return
        link.accept(accepted_by=caller)
        caller.msg(
            f"|gAccepted related link: #{thread.plot_number} ↔ #{from_thread.plot_number}.|n"
        )
        for owner in _owner_characters(from_thread, skip=caller):
            owner.msg(
                f"|y[Plot]|n {caller.key} accepted the related link between "
                f"#{from_thread.plot_number} '{from_thread.name}' and "
                f"#{thread.plot_number} '{thread.name}'."
            )

    def _do_conclude(self, thread_arg):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_thread(thread, caller):
            caller.msg("Only the plot's owners (or staff) can conclude it.")
            return
        if thread.status not in ("active", "proposed"):
            caller.msg(f"Plot #{thread.plot_number} is already {thread.get_status_display()}.")
            return
        try:
            bonus, criteria = thread.conclude_with_checklist(
                concluded_by=caller, authorize=lambda current: _can_edit_thread(current, caller)
            )
        except (PermissionDenied, ValueError) as exc:
            caller.msg(str(exc))
            return
        checklist = (
            "\n  ".join(f"+{points} XP: {reason}" for points, reason in criteria) or "(none)"
        )
        caller.msg(
            f"|gPlot #{thread.plot_number} '{thread.name}' concluded.|n\n"
            f"Bonus XP computed: |w{bonus}/5|n\n"
            f"Checklist:\n  {checklist}\n"
            f"|xBonus will be distributed in the next XP batch.|n"
            f"{_loose_end_note(thread)}"
        )

    def _do_request_conclude(self, thread_arg):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        # An importable package that isn't in INSTALLED_APPS raises RuntimeError
        # when its models load, so check the registry first.
        try:
            if not apps.is_installed("evennia_jobs"):
                raise ImportError
            from evennia_jobs.models import Job, JobType
        except ImportError:
            caller.msg(
                f"This game has no request queue. Contact staff to ask for plot "
                f"#{thread.plot_number} to be concluded or archived."
            )
            return
        job = Job.create_job(
            job_type=JobType.REQUEST,
            author=caller,
            title=f"Conclude/Archive Plot #{thread.plot_number}",
            description=(
                f"Requesting that staff conclude or archive plot "
                f"#{thread.plot_number}: '{thread.name}'.\n\n"
                f"Current status: {thread.get_status_display()}\n"
                f"Creator: {thread.creator_name}"
            ),
        )
        caller.msg(
            f"|gRequest submitted as job #{job.job_number}.|n\n"
            f"Staff will review plot #{thread.plot_number} for conclusion or archival."
        )

    def _do_archive(self, thread_arg):
        caller = self.caller
        thread, err = _resolve_thread(thread_arg, caller)
        if err:
            caller.msg(err)
            return
        if thread.status == "archived":
            caller.msg(f"Plot #{thread.plot_number} is already archived.")
            return
        try:
            thread.archive(archived_by=caller, authorize=lambda _current: is_plot_staff(caller))
        except (PermissionDenied, ValueError) as exc:
            caller.msg(str(exc))
            return
        caller.msg(
            f"|yPlot #{thread.plot_number} '{thread.name}' archived.|n{_loose_end_note(thread)}"
        )

    # ------------------------------------------------------------------
    # Owners and contributions
    # ------------------------------------------------------------------

    def _do_owner(self, plot_arg, char_name, remove=False):
        from evennia_plots.threads import ThreadError, add_owner, remove_owner

        caller = self.caller
        plot, err = _resolve_thread(plot_arg, caller)
        if err:
            caller.msg(err)
            return
        target = caller.search(char_name, global_search=True)
        if not target:
            return
        try:
            if remove:
                remove_owner(plot, caller, target)
                caller.msg(f"{target.key} no longer owns plot #{plot.plot_number}.")
            else:
                add_owner(plot, caller, target)
                caller.msg(f"|g{target.key} now owns plot #{plot.plot_number}.|n")
        except ThreadError as exc:
            caller.msg(str(exc))

    def _do_contribution_policy(self, plot_arg, policy):
        from evennia_plots.threads import ThreadError, set_contribution_policy

        caller = self.caller
        plot, err = _resolve_thread(plot_arg, caller)
        if err:
            caller.msg(err)
            return
        try:
            set_contribution_policy(plot, caller, policy.strip().lower())
        except ThreadError as exc:
            caller.msg(str(exc))
            return
        caller.msg(
            f"Contributions to plot #{plot.plot_number} (threads and Story so far): |w{plot.get_contribution_policy_display().lower()}|n."
        )


# ---------------------------------------------------------------------------
# CmdThread
# ---------------------------------------------------------------------------


class CmdThread(StrictSwitchMixin, MuxCommand):
    """
    Manage questions, problems and leads inside a plot.

    Usage:
        +thread <#N.T>                    View a thread
        +thread/new <#N>=<title>           Add a thread or request one
        +thread/detail <#N.T>=<text>       Set OOC detail
        +thread/accept <#N.T>              Accept a requested thread
        +thread/decline <#N.T>[=<reason>]  Decline a request
        +thread/withdraw <#N.T>            Withdraw your request
        +thread/hold <#N.T>                Toggle held status
        +thread/seal <#N.T>=<answer>       Seal an answer (empty clears it)
        +thread/answer <#N.T>              Read an answer and its history
        +thread/resolve <#N.T>=<summary>   Resolve without revealing an answer
        +thread/drop <#N.T>                Drop without revealing an answer
        +thread/reveal <#N.T>              Reveal an answer after closing
        +thread/reopen <#N.T>              Reopen a resolved or dropped thread
        +thread/lead <#N.T>                Toggle yourself as a lead
        +thread/interest <#N.T>            Toggle your interest
        +thread/carry <#N.T>=<#M>          Carry a loose end into a sequel

    Plot owners decide who may add threads, and edit Story so far, with
    +plot/contribute. Sealed answers stay private until an owner explicitly
    uses /reveal on a closed thread.
    """

    key = "+thread"
    aliases = []  # noqa: RUF012
    help_category = "Storytelling"
    locks = "cmd:all()"

    switch_options = (
        "new",
        "detail",
        "accept",
        "decline",
        "withdraw",
        "hold",
        "seal",
        "answer",
        "resolve",
        "drop",
        "reveal",
        "reopen",
        "lead",
        "interest",
        "carry",
    )

    def func(self):
        from evennia_plots import threads as svc

        caller = self.caller
        args = self.args.strip()
        lhs = self.lhs.strip() if self.lhs else ""
        rhs = self.rhs.strip() if self.rhs else ""
        action = self.switches[0] if self.switches else None
        if action == "new":
            return self._do_thread_add(lhs, rhs)
        if action is None:
            thread, err = _resolve_story_thread(args, caller)
            if err:
                caller.msg(err)
                return
            lines = [_thread_line(thread, uses_screenreader(caller), viewer=caller)]
            if thread.detail:
                lines.append(thread.detail)
            if thread.resolution:
                lines.append(f"Resolved: {thread.resolution}")
            if thread.sealed_answer_revealed and thread.has_sealed_answer:
                lines.append(f"The planned answer: {thread.sealed_answer}")
            caller.msg("\n".join(lines))
            return

        target = lhs or args
        if not target:
            caller.msg(f"Usage: |w+thread/{action} <#N.T>|n")
            return
        thread, err = _resolve_story_thread(target, caller)
        if err:
            caller.msg(err)
            return
        try:
            if action == "detail":
                svc.set_detail(thread, caller, rhs)
                caller.msg(f"Detail updated for {thread.ref}.")
            elif action == "accept":
                svc.accept(thread, caller)
                caller.msg(f"|gThread {thread.ref} is open: {thread.title}|n")
            elif action == "decline":
                svc.decline(thread, caller, rhs)
                caller.msg(f"Declined thread request {thread.ref}.")
            elif action == "withdraw":
                ref = svc.withdraw(thread, caller)
                caller.msg(f"Withdrew your request {ref}.")
            elif action == "hold":
                svc.set_held(thread, caller, not thread.is_held)
                state = "held: its owners know the answer" if thread.is_held else "no longer held"
                caller.msg(f"Thread {thread.ref} is {state}.")
            elif action == "seal":
                svc.seal(thread, caller, rhs)
                if thread.has_sealed_answer:
                    caller.msg(
                        f"|gSealed the answer to {thread.ref}.|n Only owners and staff can read "
                        f"it until it's revealed. The thread is now held."
                    )
                else:
                    caller.msg(f"Cleared the sealed answer to {thread.ref}.")
            elif action == "answer":
                self._show_answer(thread)
            elif action == "resolve":
                if not rhs:
                    caller.msg("Usage: |w+thread/resolve <#N.T>=<summary>|n")
                    return
                svc.resolve(thread, caller, rhs, reveal_answer=False)
                caller.msg(
                    f"|gResolved {thread.ref}: {thread.title}|n{_seal_note(thread)}"
                    f"{_last_thread_note(thread.plot, caller)}"
                )
            elif action == "drop":
                svc.drop(thread, caller, reveal_answer=False)
                caller.msg(
                    f"Dropped {thread.ref}: {thread.title}{_seal_note(thread)}"
                    f"{_last_thread_note(thread.plot, caller)}"
                )
            elif action == "reveal":
                svc.reveal(thread, caller)
                caller.msg(f"|gRevealed the planned answer to {thread.ref}.|n")
            elif action == "reopen":
                svc.reopen(thread, caller)
                caller.msg(f"Reopened {thread.ref}: {thread.title}")
            elif action == "lead":
                leading = svc.toggle_lead(thread, caller)
                caller.msg(
                    f"You're now leading {thread.ref}."
                    if leading
                    else f"You're no longer leading {thread.ref}."
                )
            elif action == "interest":
                interested = svc.toggle_interest(thread, caller)
                caller.msg(
                    f"Marked your interest in {thread.ref}."
                    if interested
                    else f"Removed your interest in {thread.ref}."
                )
            elif action == "carry":
                self._do_thread_carry(thread, rhs)
        except svc.ThreadError as exc:
            caller.msg(str(exc))

    def _do_thread_add(self, plot_arg, title):
        from evennia_plots.models import StoryThread
        from evennia_plots.threads import ThreadError, add_thread

        caller = self.caller
        if not plot_arg or not title:
            caller.msg("Usage: |w+thread/new <#N>=<title>|n")
            return
        plot, err = _resolve_thread(plot_arg, caller)
        if err:
            caller.msg(err)
            return
        try:
            thread = add_thread(plot, caller, title)
        except ThreadError as exc:
            caller.msg(str(exc))
            return
        if thread.status == StoryThread.Status.REQUESTED:
            caller.msg(
                f"|gRequested thread {thread.ref}: {thread.title}|n\n"
                f"The plot's owners decide whether to open it."
            )
        else:
            caller.msg(f"|gAdded thread {thread.ref}: {thread.title}|n")

    def _do_thread_carry(self, thread, target_arg):
        from evennia_plots.threads import carry, carry_targets

        caller = self.caller
        if not target_arg:
            options = ", ".join(f"#{p.plot_number} {p.name}" for p in carry_targets(thread, caller))
            caller.msg(
                "Usage: |w+thread/carry <#N.T>=<#sequel>|n"
                + (f"\nSequels you could carry it into: {options}" if options else "")
            )
            return
        target, err = _resolve_thread(target_arg, caller)
        if err:
            caller.msg(err)
            return
        new, answer_carried = carry(thread, caller, target)
        note = ""
        if thread.has_sealed_answer and not answer_carried:
            note = (
                "\nThe sealed answer stayed behind: the sequel has owners who don't own "
                f"#{thread.plot.plot_number}."
            )
        caller.msg(f"|gCarried {thread.ref} into plot #{target.plot_number} as {new.ref}.|n{note}")

    def _show_answer(self, thread):
        from evennia_plots.threads import can_read_answer

        caller = self.caller
        if not can_read_answer(thread, caller):
            caller.msg(f"There's no answer to {thread.ref} you can read.")
            return
        state = "revealed" if thread.sealed_answer_revealed else "sealed"
        sealed_on = f", first sealed {thread.sealed_at:%Y-%m-%d}" if thread.sealed_at else ""
        lines = [
            f"|wAnswer to {thread.ref} {thread.title}|n ({state}{sealed_on})",
            thread.sealed_answer,
        ]
        versions = list(thread.answer_versions.order_by("-version_number"))
        if versions:
            lines.append("|wEarlier wordings:|n")
            for version in versions:
                lines.append(
                    f"  v{version.version_number} ({version.created_at:%Y-%m-%d}, "
                    f"replaced by {version.editor_name}): {version.content}"
                )
        caller.msg("\n".join(lines))


# ---------------------------------------------------------------------------
# CmdArc
# ---------------------------------------------------------------------------


class CmdArc(StrictSwitchMixin, MuxCommand):
    """
    Manage plot arcs (staff only).

    Usage:
        +arc                           List all plot arcs
        +arc <#N|name>                 View arc details
        +arc/create <name>[=<tagline>] Create a new arc (defaults to Story type)
        +arc/type <#N>=<story|downtime> Change arc type
        +arc/xp <#N>                   List XP multipliers for arc
        +arc/xp <#N>/<source>=<value>  Set per-source XP multiplier (0.0–99.99)  # noqa: RUF002
        +arc/xp <#N>/<source>=default  Clear override (revert to type default)
        +arc/current <#N>              Mark arc as the global current arc
        +arc/uncurrent                 Clear the current arc
        +arc/desc <#N>=<tagline>       Edit arc tagline
        +arc/update <#N>[=<text>]      Append an IC update block
        +arc/note <#N>[=<text>]  Append an OOC note block
        +arc/revise <#N>/<block#> Edit an existing block
        +arc/tag <#N>=<tag>            Add a tag to the arc
        +arc/untag <#N>=<tag>          Remove a tag
        +arc/link <#N>=<plot#>         Add a plot to this arc
        +arc/unlink <#N>=<plot#>       Remove a plot from this arc
        +arc/ends <#N>=<YYYY-MM-DD>    Set the date you plan to end the arc
        +arc/ends <#N>=none            Clear that date
        +arc/conclude <#N>             Conclude the arc
        +arc/award <#N>=<amt> # <reason>  Distribute manual XP to all arc participants
        +arc/list [<tag>]          List arcs, optional tag filter

    Plot arcs group multiple plots into a higher-level storyline.
    A Downtime arc pauses XP gain while it is active (all sources 0.0x by
    default). Use +arc/xp to override any source per arc.
    XP sources: rp_session, cutscene, lore, thread_bonus.
    Exactly one arc may be 'current' at a time.
    Some games end an arc's plots along with it. If so, +arc/conclude lists them
    and asks you before doing anything.
    """  # noqa: RUF002

    key = "+arc"
    aliases = []  # noqa: RUF012
    help_category = "Storytelling"
    locks = "cmd:all()"

    switch_options = (
        "list",
        "create",
        "type",
        "xp",
        "current",
        "uncurrent",
        "desc",
        "update",
        "note",
        "revise",
        "tag",
        "untag",
        "link",
        "unlink",
        "ends",
        "conclude",
        "award",
    )

    def func(self):
        caller = self.caller
        if not is_plot_staff(caller):
            caller.msg("You do not have permission to use +arc.")
            return
        sw = self.switches
        args = self.args.strip()
        lhs = self.lhs.strip() if self.lhs else ""
        rhs = self.rhs.strip() if self.rhs else ""

        if not sw:
            if not args:
                return self._do_list(tag_filter=None)
            arc, err = _resolve_arc(args, caller)
            if err:
                caller.msg(err)
                return
            caller.msg(self._display_arc(arc))
            return

        if "list" in sw:
            tag_filter = args or None
            return self._do_list(tag_filter=tag_filter)

        if "create" in sw:
            if not lhs:
                caller.msg("Usage: |w+arc/create <name>[=<tagline>]|n")
                return
            if not can_manage_arc(caller):
                caller.msg("You do not have permission to create arcs.")
                return
            arc = PlotArc.create_arc(name=lhs, creator=caller, description=rhs)
            caller.msg(f"|gCreated arc #{arc.arc_number}: {arc.name} [Story]|n")
            return

        if "type" in sw:
            arc, err = _resolve_arc(lhs or args, caller)
            if err:
                caller.msg(err)
                return
            if not can_manage_arc(caller, arc):
                caller.msg("You do not have permission to change this arc's type.")
                return
            if not rhs:
                caller.msg("Usage: |w+arc/type <#N>=<story|downtime>|n")
                return
            valid = [v for v, _ in PlotArc.ArcType.choices]
            if rhs.lower() not in valid:
                caller.msg(f"Unknown arc type '{rhs}'. Valid values: {', '.join(valid)}.")
                return
            old_type = arc.arc_type
            new_type = rhs.lower()
            if old_type == new_type:
                caller.msg(f"Arc #{arc.arc_number} is already type '{new_type}'.")
                return
            arc.arc_type = new_type
            arc.save(update_fields=["arc_type"])
            arc_type_changed.send(sender=type(arc), arc=arc, old_type=old_type, new_type=new_type)
            xp_note = " |y(XP now paused)|n" if arc.pauses_xp else ""
            caller.msg(f"|gArc #{arc.arc_number} type changed to '{new_type}'.{xp_note}|n")
            return

        if "xp" in sw:
            arc_arg, address, source = (lhs or args).partition("/")
            if (self.rhs is not None and not address) or (address and not rhs):
                caller.msg("Usage: +arc/xp <#N>/<source>=<value|default>, or +arc/xp <#N> to list.")
                return
            arc, err = _resolve_arc(arc_arg, caller)
            if err:
                caller.msg(err)
                return
            if not can_manage_arc(caller, arc):
                caller.msg("You do not have permission to set XP multipliers.")
                return
            source_labels = PlotArc.XP_SOURCE_LABELS
            if not address:
                lines = [
                    f"|wXP multipliers for arc #{arc.arc_number} ({arc.get_arc_type_display()} defaults):|n"
                ]
                for source in PlotArc.XP_SOURCES:
                    override = getattr(arc, f"xp_mult_{source}")
                    effective = arc.get_xp_multiplier(source)
                    if override is not None:
                        lines.append(
                            f"  {source_labels[source]}: |c{override}x|n |y(override; type default {PlotArc.TYPE_DEFAULT_MULTIPLIERS[arc.arc_type][source]}x)|n"
                        )
                    else:
                        lines.append(f"  {source_labels[source]}: {effective}x (type default)")
                caller.msg("\n".join(lines))
                return
            source = source.strip().lower()
            value_str = rhs
            if source not in PlotArc.XP_SOURCES:
                caller.msg(f"Unknown source '{source}'. Valid: {', '.join(PlotArc.XP_SOURCES)}.")
                return
            field = f"xp_mult_{source}"
            if value_str.lower() in ("default", "none", "clear"):
                setattr(arc, field, None)
                arc.save(update_fields=[field])
                caller.msg(
                    f"|gArc #{arc.arc_number} {source_labels[source]} XP multiplier cleared (reverts to type default).|n"
                )
                return
            try:
                value = Decimal(value_str)
            except InvalidOperation:
                caller.msg(f"'{value_str}' is not a valid decimal number.")
                return
            if not value.is_finite():
                caller.msg("Multiplier must be a finite decimal number.")
                return
            if value < 0:
                caller.msg("Multiplier cannot be negative.")
                return
            if value > Decimal("99.99"):
                caller.msg("Multiplier cannot exceed 99.99.")
                return
            setattr(arc, field, value)
            arc.save(update_fields=[field])
            caller.msg(
                f"|gArc #{arc.arc_number} {source_labels[source]} XP multiplier set to {value}x.|n"
            )
            return

        if "uncurrent" in sw:
            if not can_manage_arc(caller):
                caller.msg("You do not have permission to change the current arc.")
                return
            if args or lhs:
                caller.msg(
                    "|y+arc/uncurrent takes no arguments — it always clears the global current arc.|n"
                )
                return
            current = PlotArc.objects.filter(is_current=True).first()
            if not current:
                caller.msg("There is no current arc to clear.")
                return
            current.is_current = False
            current.save(update_fields=["is_current"])
            arc_currency_changed.send(sender=type(current), arc=current, became_current=False)
            caller.msg(f"|gArc #{current.arc_number} is no longer the current arc.|n")
            return

        if "current" in sw:
            arc, err = _resolve_arc(lhs or args, caller)
            if err:
                caller.msg(err)
                return
            if not can_manage_arc(caller, arc):
                caller.msg("You do not have permission to set the current arc.")
                return
            if arc.status != PlotArc.Status.ACTIVE:
                caller.msg("Only an Active arc can be made current.")
                return
            if arc.is_current:
                caller.msg(f"Arc #{arc.arc_number} is already the current arc.")
                return
            # Defer both signals to on_commit so listeners only see committed state.
            with transaction.atomic():
                demoted = (
                    PlotArc.objects.select_for_update()
                    .filter(is_current=True)
                    .exclude(pk=arc.pk)
                    .first()
                )
                if demoted:
                    demoted.is_current = False
                    demoted.save(update_fields=["is_current"])
                    transaction.on_commit(
                        lambda d=demoted: arc_currency_changed.send(
                            sender=type(d), arc=d, became_current=False
                        )
                    )
                arc.is_current = True
                arc.save(update_fields=["is_current"])
                transaction.on_commit(
                    lambda: arc_currency_changed.send(
                        sender=type(arc), arc=arc, became_current=True
                    )
                )
            xp_note = " |y(XP paused — Downtime arc)|n" if arc.pauses_xp else ""
            caller.msg(f"|gArc #{arc.arc_number} '{arc.name}' is now the current arc.{xp_note}|n")
            return

        if "desc" in sw:
            arc, err = _resolve_arc(lhs or args, caller)
            if err:
                caller.msg(err)
                return
            if not rhs:
                caller.msg("Usage: |w+arc/desc <#N>=<tagline>|n")
                return
            if len(rhs) > 500:
                caller.msg("Tagline must be 500 characters or fewer.")
                return
            arc.description = rhs
            arc.save(update_fields=["description"])
            caller.msg(f"Tagline updated for arc #{arc.arc_number}.")
            return

        if "revise" in sw:
            return self._do_update_edit(args)

        if "update" in sw or "note" in sw:
            return self._do_update(lhs or args, rhs, "ooc" if "note" in sw else "ic")

        if "tag" in sw and "untag" not in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+arc/tag <#N>=<tag>|n")
                return
            arc, err = _resolve_arc(lhs, caller)
            if err:
                caller.msg(err)
                return
            from evennia_plots.models import PlotTag

            tag, _ = PlotTag.objects.get_or_create(
                name__iexact=rhs,
                defaults={
                    "name": rhs,
                    "created_by": caller,
                    "created_by_name": caller.key,
                },
            )
            arc.tags.add(tag)
            caller.msg(f"|gTag '{tag.name}' added to arc #{arc.arc_number}.|n")
            return

        if "untag" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+arc/untag <#N>=<tag>|n")
                return
            arc, err = _resolve_arc(lhs, caller)
            if err:
                caller.msg(err)
                return
            from evennia_plots.models import PlotTag

            try:
                tag = PlotTag.objects.get(name__iexact=rhs)
            except PlotTag.DoesNotExist:
                caller.msg(f"Tag '{rhs}' not found.")
                return
            arc.tags.remove(tag)
            caller.msg(f"Removed tag '{tag.name}' from arc #{arc.arc_number}.")
            return

        if "link" in sw and "unlink" not in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+arc/link <arc#>=<plot#>|n")
                return
            arc, err = _resolve_arc(lhs, caller)
            if err:
                caller.msg(err)
                return
            thread, err = _resolve_thread(rhs, caller)
            if err:
                caller.msg(err)
                return
            thread.arc = arc
            thread.save(update_fields=["arc"])
            caller.msg(f"|gPlot #{thread.plot_number} added to arc #{arc.arc_number}.|n")
            return

        if "unlink" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+arc/unlink <arc#>=<plot#>|n")
                return
            arc, err = _resolve_arc(lhs, caller)
            if err:
                caller.msg(err)
                return
            thread, err = _resolve_thread(rhs, caller)
            if err:
                caller.msg(err)
                return
            if thread.arc_id != arc.id:
                caller.msg(f"Plot #{thread.plot_number} is not in arc #{arc.arc_number}.")
                return
            thread.arc = None
            thread.save(update_fields=["arc"])
            caller.msg(f"Plot #{thread.plot_number} removed from arc #{arc.arc_number}.")
            return

        if "ends" in sw:
            return self._do_ends(lhs, rhs)

        if "conclude" in sw:
            from evennia_plots.quiet import mark_quiet

            arc, err = _resolve_arc(lhs or args, caller)
            if err:
                caller.msg(err)
                return
            if arc.status == "concluded":
                caller.msg(f"Arc #{arc.arc_number} is already concluded.")
                return
            if _setting_on("PLOTS_ARC_END_CONCLUDES_PLOTS"):
                return self._conclude_with_plots(arc)
            arc.conclude()
            lines = [f"|gArc #{arc.arc_number} '{arc.name}' concluded.|n"]
            active = arc.threads.filter(status="active").order_by("plot_number")
            for plot in mark_quiet(active):
                lines.append(f"  #{plot.plot_number} {plot.name}{_quiet_note(plot)}")
            if len(lines) > 1:
                lines.insert(1, "Plots in this arc that are still active:")
            caller.msg("\n".join(lines))
            return

        if "award" in sw:
            return self._do_award(lhs or args, rhs)

        caller.msg("Unknown switch. See |w+help +arc|n for options.")

    def _do_ends(self, arc_arg, rhs):
        """Set or clear an arc's planned end date."""
        caller = self.caller
        if not arc_arg or not rhs:
            caller.msg(
                "Usage: +arc/ends <#N>=<YYYY-MM-DD>, or +arc/ends <#N>=none to clear the date."
            )
            return
        arc, err = _resolve_arc(arc_arg, caller)
        if err:
            caller.msg(err)
            return
        if not can_manage_arc(caller, arc):
            caller.msg("You do not have permission to change this arc's end date.")
            return
        if rhs.lower() == "none":
            arc.ends_on = None
            arc.save(update_fields=["ends_on"])
            caller.msg(f"Arc #{arc.arc_number} has no planned end date.")
            return
        try:
            ends_on = datetime.strptime(rhs, "%Y-%m-%d").date()
        except ValueError:
            caller.msg(f"'{rhs}' is not a date. Use YYYY-MM-DD, such as 2027-01-15.")
            return
        arc.ends_on = ends_on
        arc.save(update_fields=["ends_on"])
        if arc.status == PlotArc.Status.ACTIVE:
            shown = "It's shown until the arc concludes, and nothing happens on its own."
        else:
            shown = f"It isn't shown, because the arc is {arc.get_status_display()}."
        caller.msg(
            f"Arc #{arc.arc_number}'s planned end date is {date_format(ends_on, 'j F Y')}. {shown}"
        )

    def _conclude_with_plots(self, arc):
        """Conclude *arc*, asking first if that would end plots.

        A generator, which Evennia resumes with the answer to each question. func()
        returns it rather than yielding, so the other switches still run as usual.
        """
        caller = self.caller
        number = arc.arc_number
        plots, lead = arc.plots_to_end(), ""
        while True:
            if plots.concluding or plots.archiving:
                answer = yield lead + _arc_end_question(arc, plots)
                if (answer or "").strip().lower() not in ("y", "yes"):
                    caller.msg(f"Cancelled. Arc #{number} was not concluded.")
                    return
                if not is_plot_staff(caller):
                    caller.msg("You do not have permission to use +arc.")
                    return
            # An error raised after the answer reaches only the log, so report each one.
            try:
                outcome = arc.conclude(concluded_by=caller, confirmed=plots)
            except ArcPlotsChanged as exc:
                plots = exc.plots
                lead = (
                    "The plots in this arc have changed since you were asked, "
                    "so nothing has been done yet.\n\n"
                )
            except PlotArc.DoesNotExist:
                caller.msg(f"Arc #{number} no longer exists.")
                return
            except ValueError as exc:
                caller.msg(str(exc))
                return
            except DatabaseError:
                logger.log_trace(f"Arc #{number} could not be concluded")
                caller.msg(
                    f"Arc #{number} could not be concluded just now, and nothing has "
                    "changed. Try again."
                )
                return
            else:
                caller.msg(_arc_end_report(arc, outcome))
                return

    def _do_award(self, arc_arg, rhs):
        """Distribute a manual XP grant to every PlotParticipant in arc's threads.

        Each participant receives a MANUAL_GRANT XPLog row tagged with the arc
        number in the reason, attributed to the calling staff member. The
        command can be re-run for staged payouts at multi-stage arc milestones;
        no idempotency lock per (arc, character) — by design, this is a manual
        staff tool (collect_arc_bonuses is a no-op stub).
        """
        caller = self.caller
        arc, err = _resolve_arc(arc_arg, caller)
        if err:
            caller.msg(err)
            return
        if not can_manage_arc(caller, arc):
            caller.msg("You do not have permission to award arc XP.")
            return
        if not rhs:
            caller.msg(
                "Usage: |w+arc/award <#N>=<amount> # <reason>|n  "
                "(distributes manually to every participant)"
            )
            return

        try:
            from evennia_xp.awards import record_xp
            from evennia_xp.models import XPLog
        except ImportError:
            caller.msg("XP award requires the evennia_xp app to be installed.")
            return

        from evennia_plots.models import PlotParticipant

        amt_str, extra_reason = split_comment(rhs)
        try:
            amount = Decimal(amt_str)
        except InvalidOperation:
            caller.msg(f"|r'{amt_str}' is not a valid XP amount.|n")
            return
        if not amount.is_finite() or amount <= 0:
            caller.msg("|rArc award amount must be positive.|n")
            return

        thread_ids = list(arc.threads.values_list("pk", flat=True))
        if not thread_ids:
            caller.msg(f"Arc #{arc.arc_number} has no plots — nothing to award.")
            return

        recipient_ids = sorted(
            set(
                PlotParticipant.objects.filter(
                    thread_id__in=thread_ids,
                    character_id__isnull=False,
                ).values_list("character_id", flat=True)
            )
        )
        if not recipient_ids:
            caller.msg(f"Arc #{arc.arc_number} has no participants to award.")
            return

        base_reason = f"plot_arc_#{arc.arc_number}"
        full_reason = f"{base_reason}: {extra_reason}" if extra_reason else base_reason

        from evennia.utils.search import search_object

        granted = 0
        for char_id in recipient_ids:
            results = search_object(f"#{char_id}")
            char_name = results[0].key if results else ""
            log = record_xp(
                character_id=char_id,
                amount=amount,
                source_type=XPLog.SourceType.MANUAL_GRANT,
                source_ref_id=0,
                reason=full_reason,
                character_name=char_name,
                granted_by=caller,
            )
            if log is not None:
                granted += 1

        total_xp = amount * granted
        caller.msg(
            f"|gArc #{arc.arc_number}: awarded {amount} XP to {granted} "
            f"participant(s) ({total_xp} XP total).|n  Reason: {full_reason}"
        )

    def _do_list(self, tag_filter=None):
        from evennia_plots.models import PlotArc

        qs = PlotArc.objects.prefetch_related("tags")
        if tag_filter:
            qs = qs.filter(tags__name__icontains=tag_filter).distinct()
        arcs = list(qs)
        if not arcs:
            self.caller.msg("No plot arcs found.")
            return
        lines = ["|w== Plot Arcs ==|n"]
        for a in arcs:
            tags_str = " ".join(f"|c[{t.name}]|n" for t in a.tags.all()) or ""
            thread_count = a.threads.count()
            current_marker = " |y[Current]|n" if a.is_current else ""
            type_badge = f"|m{a.get_arc_type_display()}|n"
            lines.append(
                f"  |w#{a.arc_number}|n {a.name} {type_badge}{current_marker} {tags_str} "
                f"[{a.get_status_display()}] {thread_count} plot(s)"
            )
            if a.description:
                lines.append(f"       {a.description}")
        self.caller.msg("\n".join(lines))

    def _display_arc(self, arc):
        tags = " ".join(f"|c[{t.name}]|n" for t in arc.tags.all()) or "|x(no tags)|n"
        current_marker = " |y[Current]|n" if arc.is_current else ""
        type_badge = f"|m{arc.get_arc_type_display()}|n"
        lines = [
            f"|w== Arc #{arc.arc_number}: {arc.name} ==|n",
            f"Tags: {tags}",
            f"Status: {arc.get_status_display()} | Type: {type_badge}{current_marker} | Creator: {arc.creator_name}",
        ]
        if arc.ends_notice:
            lines.append(arc.ends_notice)
        if arc.pauses_xp:
            lines.append("|y** XP gain paused (Downtime arc) **|n")
        overrides = {
            s: getattr(arc, f"xp_mult_{s}")
            for s in PlotArc.XP_SOURCES
            if getattr(arc, f"xp_mult_{s}") is not None
        }
        if overrides:
            override_parts = [f"{PlotArc.XP_SOURCE_LABELS[s]}: {v}x" for s, v in overrides.items()]
            lines.append(f"|cXP overrides:|n {', '.join(override_parts)}")
        if arc.description:
            lines.append(f"\n|wTagline:|n {arc.description}")

        caller = self.caller
        show_ooc = is_plot_staff(caller)
        updates = arc.updates.all()
        if updates:
            lines.append("\n|w--- Updates ---")
            for u in updates:
                if u.update_type == "ooc" and not show_ooc:
                    continue
                label = "OOC Note" if u.update_type == "ooc" else "IC Update"
                date_str = _day(u.created_at)
                edited = f" |y[Last edited: {_day(u.edited_at)}]|n" if u.edited_at else ""
                lines.append(
                    f"|n--- {label} (Block {u.block_number}) by {u.author_name} — {date_str} ---{edited}"
                )
                lines.append(u.content)

        from evennia_plots.quiet import mark_quiet

        threads = mark_quiet(arc.threads.order_by("status", "-created_at"))
        lines.append(f"\n|wPlots ({len(threads)}):|n")
        for t in threads:
            lines.append(f"  #{t.plot_number} {t.name} [{t.get_status_display()}]{_quiet_note(t)}")
        if not threads:
            lines.append("  (none)")

        lines.append("|w" + "=" * 50 + "|n")
        return "\n".join(lines)

    def _do_update(self, arc_arg, inline_text, update_type):
        from evennia_plots.models import PlotUpdate

        caller = self.caller
        arc, err = _resolve_arc(arc_arg, caller)
        if err:
            caller.msg(err)
            return
        if inline_text:
            block = PlotUpdate.create_update(
                parent=arc, author=caller, content=inline_text, update_type=update_type
            )
            label = "OOC note" if update_type == "ooc" else "IC update"
            caller.msg(f"|gAdded {label} (block {block.block_number}) to arc #{arc.arc_number}.|n")
        else:
            if caller.attributes.get("plots_update_editor"):
                caller.msg("You already have an editor open. Finish it first.")
                return
            caller.attributes.add(
                "plots_update_editor",
                {
                    "mode": "new",
                    "parent_model": "PlotArc",
                    "parent_pk": arc.pk,
                    "update_type": str(update_type),
                },
            )
            EvEditor(
                caller,
                loadfunc=_update_load,
                savefunc=_update_save,
                quitfunc=_update_quit,
                key="arc_update",
                persistent=True,
            )

    def _do_update_edit(self, arg):
        caller = self.caller
        if "/" not in arg:
            caller.msg("Usage: |w+arc/revise <#N>/<block#>|n")
            return
        arc_arg, _, block_str = arg.partition("/")
        if not block_str.isdigit():
            caller.msg("Block number must be an integer.")
            return
        arc, err = _resolve_arc(arc_arg.strip(), caller)
        if err:
            caller.msg(err)
            return
        from evennia_plots.models import PlotUpdate

        try:
            block = PlotUpdate.objects.get(arc=arc, block_number=int(block_str))
        except PlotUpdate.DoesNotExist:
            caller.msg(f"Block {block_str} not found on arc #{arc.arc_number}.")
            return
        if caller.attributes.get("plots_update_editor"):
            caller.msg("You already have an editor open. Finish it first.")
            return
        caller.attributes.add("plots_update_editor", {"mode": "edit", "block_pk": block.pk})
        EvEditor(
            caller,
            loadfunc=_update_load,
            savefunc=_update_save,
            quitfunc=_update_quit,
            key="arc_update_edit",
            persistent=True,
        )


# ---------------------------------------------------------------------------
# CmdHook
# ---------------------------------------------------------------------------


class CmdHook(StrictSwitchMixin, MuxCommand):
    """
    Nudge a player toward a plot (staff only).

    Usage:
        +hook <#N|name>=<character>

    Sends a suggestion to a specific player encouraging them to look into
    an existing plot. Cannot be used for private plots.

    A staff-visible record is kept in the plot's hook_log to prevent
    favoritism tracking (visible via +plot <#N> when logged in as staff).
    """

    key = "+hook"
    aliases = ["+prompt", "+nudge"]  # noqa: RUF012
    help_category = "Storytelling"
    locks = "cmd:all()"

    def func(self):
        caller = self.caller
        if not is_plot_staff(caller):
            caller.msg("You do not have permission to use +hook.")
            return
        if not self.lhs or not self.rhs:
            caller.msg("Usage: |w+hook <#N|name>=<character>|n")
            return

        thread, err = _resolve_thread(self.lhs.strip(), caller)
        if err:
            caller.msg(err)
            return

        if thread.privacy == "private":
            caller.msg("You cannot hook players toward a private plot.")
            return

        target = caller.search(self.rhs.strip(), global_search=True)
        if not target:
            return

        target.msg(
            f"|y[Staff Hook]|n {caller.key} suggests you look into: "
            f"|w{thread.name}|n (#{thread.plot_number})"
        )

        # Capped at 50 entries to prevent unbounded growth.
        log = thread.hook_log or []
        log.append(
            {
                "staff": caller.key,
                "target": target.key,
                "at": timezone.now().isoformat(),
            }
        )
        thread.hook_log = log[-50:]
        thread.save(update_fields=["hook_log"])

        caller.msg(f"|gHook sent to {target.key} for plot #{thread.plot_number}.|n")
