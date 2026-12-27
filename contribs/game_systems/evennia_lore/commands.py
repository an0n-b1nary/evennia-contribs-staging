# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Lore compendium commands for evennia_lore.

Add to your CharacterCmdSet::

    from evennia_lore.commands import (
        CmdLore, CmdInvestigate, CmdShare, CmdHint, CmdForget
    )

Settings:
  LORE_STAFF_LOCK — lock string for staff operations (default "cmd:perm(Builder)").
  LORE_SCENES_APP_LABEL  — app label for the scenes model (default "evennia_scenes").
  LORE_PLOTS_APP_LABEL   — app label for the plots/PlotThread model (default "evennia_plots").
  LORE_REGIONS_APP_LABEL — app label for the regions model (default "evennia_regions").
"""

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import Q
from evennia.commands.default.muxcommand import MuxCommand
from evennia.utils.eveditor import EvEditor

from evennia_links import EditingMixin
from evennia_links.command_syntax import StrictSwitchMixin
from evennia_links.game_paging import page_list
from evennia_lore import layers, queues
from evennia_lore.item_commands import CmdLoreCraft as CmdLoreCraft
from evennia_lore.item_commands import CmdReadTome as CmdReadTome
from evennia_lore.item_commands import CmdTome as CmdTome
from evennia_lore.layers import LoreLayerError
from evennia_lore.models import (
    LoreAcquisition,
    LoreEntry,
    LoreRegionLink,
    LoreSceneLink,
    LoreTag,
    LoreVersion,
)
from evennia_lore.regions import region_id_for_room

try:
    from evennia_accessibility import uses_screenreader
except ImportError:

    def uses_screenreader(_):
        """Fallback when evennia-accessibility is not installed."""
        return False


def is_staff(character):
    """Return True if *character* has lore staff permission level (LORE_STAFF_LOCK)."""
    lock_expr = getattr(settings, "LORE_STAFF_LOCK", "cmd:perm(Builder)")
    expr = lock_expr[4:] if lock_expr.startswith("cmd:") else lock_expr
    try:
        return bool(character.locks.check_lockstring(character, expr))
    except Exception:
        return False


def _web_link(entry):
    """Return an MXP web link for a lore entry, or empty string if not available."""
    try:
        path = f"/lore/{entry.pk}/"
        return f" |lu{path}|lt[↗]|le"
    except Exception:
        return ""


def _browse_rows(entries, plain):
    """Return one page of ``+lore``. *plain* is for a screen reader."""
    rule = [] if plain else ["-" * 50]
    lines = [*rule]
    for e in entries:
        tags_str = " ".join(f"|c[{t.name}]|n" for t in e.tags.all()[:3]) or ""
        lock_badge = " |r[RESTRICTED]|n" if e.privacy == LoreEntry.Privacy.RESTRICTED else ""
        lines.append(
            f"  |w#{e.entry_number}|n {e.title}{_badges(e)}{lock_badge}{_web_link(e)} {tags_str}"
        )
        if e.summary:
            lines.append(f"      {e.summary[:80]}{'...' if len(e.summary) > 80 else ''}")
    lines += [*rule, "Use |w+lore/read #N|n to read an entry."]
    return "\n".join(lines)


def _resolve_entry(arg, caller, require_published=False):
    """Resolve a LoreEntry by entry_number (#N) or title substring.

    Returns:
        (LoreEntry, None) on success.
        (None, error_str) on failure.
    """
    arg = arg.strip()
    staff = is_staff(caller)

    qs = (
        LoreEntry.objects.all()
        if staff
        else LoreEntry.objects.filter(Q(status=LoreEntry.Status.PUBLISHED) | Q(author=caller))
    )
    if require_published:
        qs = LoreEntry.objects.filter(status=LoreEntry.Status.PUBLISHED)

    if arg.startswith("#"):
        num_str = arg[1:]
        if not num_str.isdigit():
            return None, f"'{arg}' is not a valid entry ID. Use #N (e.g. #5)."
        try:
            return qs.get(entry_number=int(num_str)), None
        except LoreEntry.DoesNotExist:
            return None, f"No lore entry #{num_str} found."

    try:
        return qs.get(title__iexact=arg), None
    except LoreEntry.DoesNotExist:
        pass
    except LoreEntry.MultipleObjectsReturned:
        return None, f"Multiple entries match '{arg}'. Use #N to be specific."

    matches = list(qs.filter(title__icontains=arg))
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        titles = ", ".join(f"#{e.entry_number} {e.title}" for e in matches[:5])
        return None, f"Multiple entries match '{arg}': {titles}. Use #N to be specific."

    return None, f"No lore entry matching '{arg}' found."


def _can_edit_entry(entry, caller):
    """Return True if caller is the entry author or staff."""
    if is_staff(caller):
        return True
    return entry.author_id and caller.id == entry.author_id


def _plot_target(plot_part, story_part, caller):
    """(plot, thread or None, None) if *caller* may link there, else (None, None, reply)."""
    from evennia_lore.plot_links import visible_plot, visible_story

    plot = visible_plot(plot_part, caller)
    if plot is None:
        return None, None, f"No plot #{plot_part} found."
    scope, ref = None, f"#{plot.plot_number}"
    if story_part:
        scope = visible_story(plot, story_part, caller)
        if scope is None:
            return None, None, f"No thread {ref}.{story_part} found."
        ref = scope.ref
    if not plot.can_link(caller):
        return None, None, f"You don't have permission to link content to {ref}."
    return plot, scope, None


def _badges(entry, show_decline=False):
    """Kind and affirmation badges, e.g. " |c[Legend]|n |g[Affirmed by staff]|n"."""
    text = f" |c[{entry.kind_label}]|n"
    label = entry.affirmation_label(show_decline=show_decline)
    if label:
        colour = "|g" if entry.affirmation == LoreEntry.Affirmation.AFFIRMED else "|y"
        text += f" {colour}[{label}]|n"
    return text


def _format_entry_row(entry):
    """One-line compendium list row for a LoreEntry."""
    lock_badge = " |r[RESTRICTED]|n" if entry.privacy == LoreEntry.Privacy.RESTRICTED else ""
    return (
        f"  |w#{entry.entry_number}|n {entry.title}{_badges(entry)}{lock_badge}{_web_link(entry)}"
    )


def _is_author(entry, caller):
    return bool(entry.author_id and caller.id == entry.author_id)


def _layer_summary(entry):
    """Kind and accuracy after a submission, with where to go next."""
    n = entry.entry_number
    return (
        f"\nKind: {entry.kind_label} | Accuracy: {layers.accuracy_label(entry.accuracy)}\n"
        f"Change them with |w+lore/kind #{n}=<kind>|n and |w+lore/accuracy #{n}=<accuracy>|n; "
        f"add OOC notes with |w+lore/ooc #{n}|n."
    )


# ---------------------------------------------------------------------------
# EvEditor callbacks for the OOC notes and sealed notes (no length limit)
# ---------------------------------------------------------------------------


def _layer_load(caller):
    ctx = caller.attributes.get("lore_layer_editor") or {}
    entry = LoreEntry.all_objects.filter(pk=ctx.get("pk")).first()
    return getattr(entry, ctx.get("field", ""), "") if entry else ""


def _layer_save(caller, buffer):
    ctx = caller.attributes.get("lore_layer_editor") or {}
    entry = LoreEntry.all_objects.filter(pk=ctx.get("pk")).first()
    if entry is None:
        caller.msg("|rThat lore entry no longer exists.|n")
        return False
    return _apply_layer_text(caller, entry, ctx.get("field"), buffer.strip())


def _layer_quit(caller):
    caller.attributes.remove("lore_layer_editor")
    caller.msg("Editor closed.")


def _apply_layer_text(caller, entry, field, text):
    """Save OOC notes or sealed notes, reporting a broken rule instead of saving."""
    try:
        if field == "sealed_notes":
            entry.seal(text)
        else:
            entry.update_layers(ooc_notes=text)
    except LoreLayerError as err:
        caller.msg(f"|r{err}|n")
        return False
    if field == "sealed_notes":
        if text:
            caller.msg(f"|gSealed notes saved on #{entry.entry_number}. Only staff can see them.|n")
        else:
            caller.msg(f"Sealed notes removed from #{entry.entry_number}. Nothing was published.")
    else:
        caller.msg(f"|gOOC notes saved on #{entry.entry_number}.|n")
    return True


def _get_model(label_setting_key, model_name, default_label):
    """Lazily load a model from a settings-configured app label."""
    from django.apps import apps

    label = getattr(settings, label_setting_key, default_label)
    return apps.get_model(label, model_name)


# ---------------------------------------------------------------------------
# CmdLore
# ---------------------------------------------------------------------------


class CmdLore(StrictSwitchMixin, EditingMixin, MuxCommand):
    """
    View and manage the lore compendium.

    Usage:
        +lore                              Browse published entries, a page at a time
        +lore/read <id>                    Read an entry's full body
        +lore/search <term>                Search by title or body text
        +lore/submit <title>               Open editor to write a new entry
        +lore/edit <id>                    Edit your entry's IC content (EvEditor)
        +lore/kind <id>=<kind>             Fact, Rumor or Legend (your game may differ)
        +lore/ooc <id>[=<text>]            Edit the OOC notes (EvEditor without text)
        +lore/accuracy <id>=<accuracy>     accurate, inaccurate, partly or open
        +lore/affirm <id>                  Ask staff to affirm your entry (staff: affirm)
        +lore/decline <id>=<note>          Decline to affirm, with a note (staff only)
        +lore/seal <id>[=<text>]           Edit sealed OOC notes (staff only)
        +lore/unseal <id>=<accuracy>       Publish sealed notes, settle accuracy (staff)
        +lore/tag <id>=<tag>               Add a tag (creates if new)
        +lore/major <id>=<tag>             Add a major tag (staff only)
        +lore/untag <id>=<tag>             Remove a tag
        +lore/region <id>=<region>         Associate entry with a region
        +lore/unregion <id>=<region>       Remove a region association
        +lore/object <id>=<#objref>        Tag entry to an in-game object
        +lore/unobject <id>=<#objref>      Remove object tag
        +lore/scene <id>=<scene#>          Link entry to a scene
        +lore/plot <id>=<plot#>            Link entry to a plot
        +lore/approve <id>                 Approve a submitted entry (staff only)
        +lore/reject <id>=<reason>         Reject a submitted entry (staff only)
        +lore/flag <id>=<reason>           Flag an entry for staff review
        +lore/unflag <id>                  Clear a flag (staff only)
        +lore/history <id>                 View your entry's edit history
        +lore/diff <id>=<version#>         Compare a version of your entry with now
        +lore/acquired                     List entries you have acquired
        +lore/queue                        Entries awaiting approval or affirmation (staff)

    Every entry has two layers. Its IC content is what characters know, and
    it may be false: rumors and legends can be. Its OOC layer, the accuracy
    and OOC notes, is what players know about it, and it is never false.

    Affirmation is a visible staff mark that an entry is canon as described,
    OOC notes included. Affirming a rumor never makes its claim true; it says
    the rumor really circulates and its OOC notes are right. A decline is
    shown only to the author. An edit after affirmation shows as "edited
    since" until staff look again.

    Sealed notes are OOC truths staff keep until the story settles them.
    Accuracy stays open while notes are sealed, and holders are told when
    staff unseal them.
    """

    key = "+lore"
    aliases = []  # noqa: RUF012
    help_category = "Lore"
    locks = "cmd:all()"

    switch_options = (
        "read",
        "search",
        "submit",
        "edit",
        "kind",
        "ooc",
        "accuracy",
        "affirm",
        "decline",
        "seal",
        "unseal",
        "tag",
        "major",
        "untag",
        "region",
        "unregion",
        "object",
        "unobject",
        "scene",
        "plot",
        "approve",
        "reject",
        "flag",
        "unflag",
        "history",
        "diff",
        "acquired",
        "queue",
    )

    def func(self):
        sw = self.switches
        caller = self.caller
        args = self.args.strip()
        lhs = self.lhs.strip() if self.lhs else ""
        rhs = self.rhs.strip() if self.rhs else ""

        if not sw:
            if args:
                caller.msg(
                    "Use |w+lore|n to browse, |w+lore/read <id>|n to read an entry, "
                    "or |w+lore/search <term>|n to search."
                )
                return
            return self._do_browse()

        if "read" in sw:
            if not args and not lhs:
                caller.msg("Usage: |w+lore/read <id>|n")
                return
            return self._do_read(lhs or args)

        if "search" in sw:
            if not args and not lhs:
                caller.msg("Usage: |w+lore/search <term>|n")
                return
            return self._do_search(lhs or args)

        if "submit" in sw:
            if not args:
                caller.msg("Usage: |w+lore/submit <title>|n")
                return
            return self._do_submit(args)

        if "edit" in sw:
            if not lhs and not args:
                caller.msg("Usage: |w+lore/edit <id>|n")
                return
            return self._do_edit(lhs or args)

        if "kind" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/kind <id>=<kind>|n")
                return
            return self._do_kind(lhs, rhs)

        if "ooc" in sw:
            if not lhs:
                caller.msg("Usage: |w+lore/ooc <id>[=<text>]|n")
                return
            text = rhs if "=" in self.args else None
            return self._do_layer_text(lhs, "ooc_notes", text)

        if "accuracy" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/accuracy <id>=<accurate|inaccurate|partly|open>|n")
                return
            return self._do_accuracy(lhs, rhs)

        if "affirm" in sw:
            if not lhs:
                caller.msg("Usage: |w+lore/affirm <id>|n")
                return
            return self._do_affirm(lhs)

        if "decline" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can decline affirmation.")
                return
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/decline <id>=<note to the author>|n")
                return
            return self._do_decline(lhs, rhs)

        if "unseal" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can unseal notes.")
                return
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/unseal <id>=<accurate|inaccurate|partly|open>|n")
                return
            return self._do_unseal(lhs, rhs)

        if "seal" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can seal notes.")
                return
            if not lhs:
                caller.msg("Usage: |w+lore/seal <id>[=<text>]|n")
                return
            text = rhs if "=" in self.args else None
            return self._do_layer_text(lhs, "sealed_notes", text)

        if "tag" in sw or "major" in sw:
            make_major = "major" in sw
            if not lhs or not rhs:
                caller.msg(f"Usage: |w+lore/{'major' if make_major else 'tag'} <id>=<tag>|n")
                return
            return self._do_tag(lhs, rhs, make_major=make_major)

        if "untag" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/untag <id>=<tag>|n")
                return
            return self._do_untag(lhs, rhs)

        if "region" in sw and "unregion" not in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/region <id>=<region name>|n")
                return
            return self._do_region(lhs, rhs)

        if "unregion" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/unregion <id>=<region name>|n")
                return
            return self._do_unregion(lhs, rhs)

        if "object" in sw and "unobject" not in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/object <id>=<#objref>|n")
                return
            return self._do_object(lhs, rhs)

        if "unobject" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/unobject <id>=<#objref>|n")
                return
            return self._do_unobject(lhs, rhs)

        if "scene" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/scene <id>=<scene#>|n")
                return
            return self._do_link_scene(lhs, rhs)

        if "plot" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/plot <id>=<plot#>|n")
                return
            return self._do_link_plot(lhs, rhs)

        if "approve" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can approve entries.")
                return
            if not lhs and not args:
                caller.msg("Usage: |w+lore/approve <id>|n")
                return
            return self._do_approve(lhs or args)

        if "reject" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can reject entries.")
                return
            if not lhs:
                caller.msg("Usage: |w+lore/reject <id>=<reason>|n")
                return
            return self._do_reject(lhs, rhs)

        if "flag" in sw and "unflag" not in sw:
            if not lhs:
                caller.msg("Usage: |w+lore/flag <id>=<reason>|n")
                return
            return self._do_flag(lhs, rhs)

        if "unflag" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can clear flags.")
                return
            if not lhs and not args:
                caller.msg("Usage: |w+lore/unflag <id>|n")
                return
            return self._do_unflag(lhs or args)

        if "history" in sw:
            if not lhs and not args:
                caller.msg("Usage: |w+lore/history <id>|n")
                return
            return self._do_history(lhs or args)

        if "diff" in sw:
            if not lhs or not rhs:
                caller.msg("Usage: |w+lore/diff <id>=<version#>|n")
                return
            return self._do_diff(lhs, rhs)

        if "acquired" in sw:
            return self._do_acquired()

        if "queue" in sw:
            if not is_staff(caller):
                caller.msg("Only staff can view the approval queue.")
                return
            return self._do_queue()

        caller.msg("Unknown switch. See |w+help +lore|n for options.")

    def _do_browse(self):
        page_list(
            self.caller,
            # The pk settles ties, so separately loaded pages can't overlap.
            LoreEntry.objects.filter(status=LoreEntry.Status.PUBLISHED).order_by(
                "-created_at", "-pk"
            ),
            _browse_rows,
            title="Lore Compendium",
            noun=("entry", "entries"),
            empty="The lore compendium is empty.",
            session=self.session,
        )

    def _do_read(self, arg):
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return

        staff = is_staff(caller)
        badges = _badges(entry, show_decline=staff or _is_author(entry, caller))

        if (
            entry.privacy == LoreEntry.Privacy.RESTRICTED
            and not staff
            and not entry.is_accessible_to(caller)
        ):
            # The OOC layer follows the IC content: hidden until acquired.
            tags_str = ", ".join(t.name for t in entry.tags.all()) or "none"
            caller.msg(
                f"|w== #{entry.entry_number}: {entry.title} ==|n{badges}\n"
                f"|r[RESTRICTED]|n — Full contents require a storyteller to share this with you.\n"
                f"Tags: {tags_str}\n"
                + (f"Hint: {entry.summary}" if entry.summary else "(No hint available.)")
            )
            return

        tags_str = ", ".join(t.name for t in entry.tags.all()) or "none"
        # Region display via soft-ref bridge
        region_ids = LoreRegionLink.objects.filter(entry=entry).values_list("region_id", flat=True)
        regions_str = "none"
        try:
            Region = _get_model("LORE_REGIONS_APP_LABEL", "Region", "evennia_regions")
            regions_str = (
                ", ".join(
                    Region.objects.filter(pk__in=list(region_ids))
                    .order_by("name")
                    .values_list("name", flat=True)
                )
                or "none"
            )
        except Exception:
            pass

        # Labelled sections rather than rules alone, so a screen reader announces
        # where the IC content ends and the always-true OOC layer begins.
        rule = [] if uses_screenreader(caller) else ["-" * 50]
        lines = [
            f"|w== #{entry.entry_number}: {entry.title} ==|n{badges}{_web_link(entry)}",
            f"Author: {entry.author_name} | Tags: {tags_str} | Regions: {regions_str}",
            f"Written: {entry.created_at.strftime('%Y-%m-%d')}",
            *rule,
            "|wIn character:|n",
            entry.body if entry.body else "|x(No content yet.)|n",
            *rule,
            "|wOut of character (always true):|n",
            f"Accuracy: {layers.accuracy_label(entry.accuracy)}",
        ]
        if entry.ooc_notes:
            lines.append(entry.ooc_notes)
        if entry.has_sealed_notes:
            if staff:
                lines.append(f"|ySealed notes (staff only):|n\n{entry.sealed_notes}")
            else:
                lines.append("Some OOC notes are sealed until the story settles this.")
        if entry.affirmation == LoreEntry.Affirmation.DECLINED and (
            staff or _is_author(entry, caller)
        ):
            lines.append(
                f"|yAffirmation declined (only you and staff see this):|n {entry.affirmation_note}"
            )
        if staff and entry.edited_since_affirmation and entry.affirmed_version is not None:
            affirmed_body = entry.affirmed_version + 1
            if entry.versions.filter(version_number=affirmed_body).exists():
                lines.append(
                    f"|yEdited since affirmation.|n The affirmed IC content is "
                    f"|w+lore/diff #{entry.entry_number}={affirmed_body}|n."
                )
            else:
                lines.append(
                    "|yEdited since affirmation.|n No IC content edit was recorded; "
                    "check the OOC layer, title and summary."
                )
        lines += rule
        if entry.summary:
            lines.append(f"|wSummary:|n {entry.summary}")
        if staff and entry.is_flagged:
            lines.append(f"|r[FLAGGED]|n {entry.flag_reason}")
        caller.msg("\n".join(lines))

    def _do_search(self, term):
        caller = self.caller
        qs = (
            LoreEntry.objects.filter(status=LoreEntry.Status.PUBLISHED).filter(
                title__icontains=term
            )
        ) | (
            LoreEntry.objects.filter(status=LoreEntry.Status.PUBLISHED).filter(body__icontains=term)
        )
        entries = list(qs.distinct().order_by("-created_at")[:20])
        if not entries:
            caller.msg(f"No lore entries found matching '{term}'.")
            return
        lines = [f"|wSearch results for '{term}':|n"]
        for e in entries:
            lines.append(_format_entry_row(e))
        caller.msg("\n".join(lines))

    def _do_submit(self, title):
        caller = self.caller
        if LoreEntry.objects.filter(
            title__iexact=title, status=LoreEntry.Status.PUBLISHED
        ).exists():
            caller.msg(
                f"|rA PUBLISHED entry titled '{title}' already exists.|n Use a different title."
            )
            return
        self.start_new_edit(_lore_submit_save, context={"title": title})

    def _do_edit(self, arg):
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_entry(entry, caller):
            caller.msg("You can only edit your own lore entries.")
            return
        self.start_edit(entry, field_name="body", version_model_class=LoreVersion)

    def _editable(self, arg, action):
        """Resolve an entry the caller may edit, or message why not and return None."""
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return None
        if not _can_edit_entry(entry, caller):
            caller.msg(f"Only the entry author (or staff) can {action}.")
            return None
        return entry

    def _do_kind(self, entry_arg, kind_text):
        caller = self.caller
        entry = self._editable(entry_arg, "change its kind")
        if entry is None:
            return
        kind = layers.match_kind(kind_text)
        if kind is None:
            names = ", ".join(layers.kinds().values())
            caller.msg(f"Unknown kind '{kind_text}'. Choose from: {names}.")
            return
        try:
            entry.update_layers(kind=kind)
        except LoreLayerError as err:
            caller.msg(f"|r{err}|n")
            return
        caller.msg(
            f"|g#{entry.entry_number} is now a {entry.kind_label}.|n "
            f"Accuracy: {layers.accuracy_label(entry.accuracy)}."
        )

    def _do_accuracy(self, entry_arg, accuracy_text):
        caller = self.caller
        entry = self._editable(entry_arg, "change its accuracy")
        if entry is None:
            return
        accuracy = layers.match_accuracy(accuracy_text)
        if accuracy is None:
            caller.msg("Accuracy is one of: accurate, inaccurate, partly, open.")
            return
        try:
            entry.update_layers(accuracy=accuracy)
        except LoreLayerError as err:
            hint = ""
            if accuracy in layers.NEEDS_NOTES and not entry.ooc_notes.strip():
                hint = f" Add them with |w+lore/ooc #{entry.entry_number}|n first."
            caller.msg(f"|r{err}|n{hint}")
            return
        caller.msg(
            f"|g#{entry.entry_number}'s accuracy is now {layers.accuracy_label(accuracy)}.|n"
        )

    def _do_layer_text(self, entry_arg, field, text):
        """Set OOC or sealed notes inline, or open the editor when no text is given."""
        caller = self.caller
        if field == "sealed_notes":
            entry, err = _resolve_entry(entry_arg, caller)
            if err:
                caller.msg(err)
                return
            if text is None and not entry.has_sealed_notes:
                # Say now, not after the editor closes, that the entry can't be sealed.
                try:
                    layers.validate(
                        entry.kind, entry.accuracy, entry.ooc_notes, "sealed", check_kind=False
                    )
                except LoreLayerError as err:
                    caller.msg(
                        f"|r{err}|n Set it with |w+lore/accuracy #{entry.entry_number}=open|n."
                    )
                    return
        else:
            entry = self._editable(entry_arg, "edit its OOC notes")
            if entry is None:
                return
        if text is not None:
            _apply_layer_text(caller, entry, field, text.strip())
            return
        if caller.attributes.get("links_editing_context") or caller.attributes.get(
            "lore_layer_editor"
        ):
            caller.msg(
                "You already have an editing session open. "
                "Finish or quit it first (|w:q|n or |w:wq|n)."
            )
            return
        caller.attributes.add("lore_layer_editor", {"pk": entry.pk, "field": field})
        EvEditor(
            caller,
            loadfunc=_layer_load,
            savefunc=_layer_save,
            quitfunc=_layer_quit,
            key="lore_notes",
            persistent=True,
        )

    def _do_affirm(self, arg):
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return
        try:
            if is_staff(caller):
                entry.affirm(affirmed_by=caller)
                caller.msg(
                    f"|g#{entry.entry_number} '{entry.title}' affirmed as it stands, "
                    f"OOC notes included.|n"
                )
                return
            if not _is_author(entry, caller):
                caller.msg("Only an entry's author can ask staff to affirm it.")
                return
            entry.request_affirmation(requested_by=caller)
        except LoreLayerError as err:
            caller.msg(f"|r{err}|n")
            return
        caller.msg(
            f"|gAffirmation requested for #{entry.entry_number}.|n Everyone sees the request; "
            "staff will affirm the entry or tell you what they'd change."
        )

    def _do_decline(self, entry_arg, note):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        try:
            entry.decline(declined_by=caller, note=note)
        except LoreLayerError as err:
            caller.msg(f"|r{err}|n")
            return
        caller.msg(
            f"|y#{entry.entry_number} declined.|n Only its author and staff see the decline "
            "and your note."
        )

    def _do_unseal(self, entry_arg, accuracy_text):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        accuracy = layers.match_accuracy(accuracy_text)
        if accuracy is None:
            caller.msg("Accuracy is one of: accurate, inaccurate, partly, open.")
            return
        try:
            holders = entry.unseal(accuracy, unsealed_by=caller)
        except LoreLayerError as err:
            caller.msg(f"|r{err}|n")
            return
        plural = "" if holders == 1 else "s"
        caller.msg(
            f"|gUnsealed #{entry.entry_number}.|n Its notes are now public and its accuracy "
            f"is {layers.accuracy_label(accuracy)}. {holders} holder{plural} told."
        )

    def _do_tag(self, entry_arg, tag_name, make_major=False):
        from evennia_links.topics import topic_write

        with topic_write(LoreEntry, self.caller):
            caller = self.caller
            if make_major and not is_staff(caller):
                caller.msg("Only staff can create major tags.")
                return
            entry, err = _resolve_entry(entry_arg, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_entry(entry, caller):
                caller.msg("Only the entry author (or staff) can add tags.")
                return
            tag, created = LoreTag.objects.get_or_create(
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
            entry.tags.add(tag)
            action = "created and added" if created else "added"
            caller.msg(f"|gTag '{tag.name}' {action} to #{entry.entry_number}.|n")

    def _do_untag(self, entry_arg, tag_name):
        from evennia_links.topics import topic_write

        with topic_write(LoreEntry, self.caller):
            caller = self.caller
            entry, err = _resolve_entry(entry_arg, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_entry(entry, caller):
                caller.msg("Only the entry author (or staff) can remove tags.")
                return
            try:
                tag = LoreTag.objects.get(name__iexact=tag_name)
            except LoreTag.DoesNotExist:
                caller.msg(f"Tag '{tag_name}' not found.")
                return
            entry.tags.remove(tag)
            caller.msg(f"Removed tag '{tag.name}' from #{entry.entry_number}.")

    def _do_region(self, entry_arg, region_name):
        from evennia_links.topics import topic_write

        with topic_write(LoreEntry, self.caller):
            caller = self.caller
            entry, err = _resolve_entry(entry_arg, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_entry(entry, caller):
                caller.msg("Only the entry author (or staff) can associate regions.")
                return
            try:
                Region = _get_model("LORE_REGIONS_APP_LABEL", "Region", "evennia_regions")
                region = Region.objects.get(name__iexact=region_name)
            except Exception:
                caller.msg(f"No region named '{region_name}' found.")
                return
            _, created = LoreRegionLink.objects.get_or_create(
                entry=entry,
                region_id=region.pk,
                defaults={"created_by": caller, "created_by_name": caller.key},
            )
            if created:
                caller.msg(f"|gLinked region '{region.name}' to #{entry.entry_number}.|n")
            else:
                caller.msg(f"Region '{region.name}' is already linked to #{entry.entry_number}.")

    def _do_unregion(self, entry_arg, region_name):
        from evennia_links.topics import topic_write

        with topic_write(LoreEntry, self.caller):
            caller = self.caller
            entry, err = _resolve_entry(entry_arg, caller)
            if err:
                caller.msg(err)
                return
            if not _can_edit_entry(entry, caller):
                caller.msg("Only the entry author (or staff) can modify region associations.")
                return
            try:
                Region = _get_model("LORE_REGIONS_APP_LABEL", "Region", "evennia_regions")
                region = Region.objects.get(name__iexact=region_name)
            except Exception:
                caller.msg(f"No region named '{region_name}' found.")
                return
            deleted, _ = LoreRegionLink.objects.filter(entry=entry, region_id=region.pk).delete()
            if deleted:
                caller.msg(f"Removed region '{region.name}' from #{entry.entry_number}.")
            else:
                caller.msg(f"Region '{region.name}' is not linked to #{entry.entry_number}.")

    def _do_object(self, entry_arg, obj_ref):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_entry(entry, caller):
            caller.msg("Only the entry author (or staff) can tag objects.")
            return
        target = caller.search(obj_ref, global_search=True)
        if not target:
            return
        if not is_staff(caller) and not target.access(caller, "control", default=False):
            caller.msg("Only staff or an object controller can change its lore tags.")
            return
        entry.objects_tagged.add(target)
        caller.msg(f"|gTagged '{target.key}' on #{entry.entry_number}.|n")

    def _do_unobject(self, entry_arg, obj_ref):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_entry(entry, caller):
            caller.msg("Only the entry author (or staff) can modify object tags.")
            return
        target = caller.search(obj_ref, global_search=True)
        if not target:
            return
        if not is_staff(caller) and not target.access(caller, "control", default=False):
            caller.msg("Only staff or an object controller can change its lore tags.")
            return
        entry.objects_tagged.remove(target)
        caller.msg(f"Removed '{target.key}' from #{entry.entry_number}.")

    def _do_link_scene(self, entry_arg, scene_arg):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_entry(entry, caller):
            caller.msg("Only the entry author (or staff) can link scenes.")
            return
        if not scene_arg.isdigit():
            caller.msg("Scene number must be an integer.")
            return
        try:
            Scene = _get_model("LORE_SCENES_APP_LABEL", "Scene", "evennia_scenes")
            scene = Scene.objects.get(scene_number=int(scene_arg))
        except Exception:
            caller.msg(f"No scene #{scene_arg} found.")
            return
        _, created = LoreSceneLink.objects.get_or_create(
            entry=entry,
            scene_id=scene.pk,
            defaults={"created_by": caller, "created_by_name": caller.key},
        )
        if created:
            caller.msg(f"|gLinked scene #{scene_arg} to entry #{entry.entry_number}.|n")
        else:
            caller.msg(f"Scene #{scene_arg} is already linked to #{entry.entry_number}.")

    def _do_link_plot(self, entry_arg, plot_arg):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if not _can_edit_entry(entry, caller):
            caller.msg("Only the entry author (or staff) can link plots.")
            return
        from evennia_lore.plot_links import (
            ScopedLinkUnavailable,
            create_link,
            plot_model,
            writable_story_model,
        )

        plot_part, dot, story_part = plot_arg.removeprefix("#").partition(".")
        if not plot_part.isdecimal() or (dot and not story_part.isdecimal()):
            caller.msg("Use a plot or thread reference such as #5 or #5.2.")
            return
        if plot_model() is None:
            caller.msg("Plot linking requires an installed Plots partner.")
            return
        if dot and writable_story_model() is None:
            caller.msg("Story thread linking is unavailable.")
            return
        plot, scope, err = _plot_target(plot_part, story_part, caller)
        if err:
            caller.msg(err)
            return
        try:
            _, created = create_link(entry, plot, caller, scope)
        except ScopedLinkUnavailable as exc:
            caller.msg(str(exc))
            return
        except (ObjectDoesNotExist, PermissionDenied):
            # Something changed after the checks above. Answer from what is true now.
            err = _plot_target(plot_part, story_part, caller)[2]
            if not err:
                current, err = _resolve_entry(f"#{entry.entry_number}", caller)
                if not err and not _can_edit_entry(current, caller):
                    err = "Only the entry author (or staff) can link plots."
            caller.msg(err or "Nothing was linked. Try again.")
            return
        ref = scope.ref if scope else f"#{plot.plot_number}"
        if created:
            caller.msg(f"|gLinked entry #{entry.entry_number} to plot {ref}.|n")
        else:
            caller.msg(f"Entry #{entry.entry_number} is already linked to {ref}.")

    def _do_approve(self, arg):
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return
        if entry.status != LoreEntry.Status.SUBMITTED:
            caller.msg(
                f"Entry #{entry.entry_number} is {entry.get_status_display()}, not Submitted."
            )
            return
        entry.publish(reviewed_by=caller)
        caller.msg(f"|gEntry #{entry.entry_number} '{entry.title}' approved and published.|n")

    def _do_reject(self, entry_arg, reason):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if entry.status not in (LoreEntry.Status.SUBMITTED, LoreEntry.Status.DRAFT):
            caller.msg(
                f"Entry #{entry.entry_number} is {entry.get_status_display()} — cannot reject."
            )
            return
        entry.reject(reviewed_by=caller)
        caller.msg(
            f"|yEntry #{entry.entry_number} '{entry.title}' rejected and archived.|n"
            + (f"\nReason: {reason}" if reason else "")
        )

    def _do_flag(self, entry_arg, reason):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if entry.is_flagged:
            caller.msg(f"Entry #{entry.entry_number} is already flagged.")
            return
        entry.flag(flagged_by=caller, reason=reason)
        caller.msg(
            f"|yEntry #{entry.entry_number} flagged for staff review.|n"
            + (f" Reason: {reason}" if reason else "")
        )

    def _do_unflag(self, arg):
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return
        if not entry.is_flagged:
            caller.msg(f"Entry #{entry.entry_number} is not flagged.")
            return
        entry.unflag()
        caller.msg(f"|gEntry #{entry.entry_number} flag cleared.|n")

    def _may_read_history(self, entry):
        """True for the author and staff; tells anyone else why not.

        Old versions may date from when the entry was restricted or a draft, so
        this doesn't depend on whether the caller can read the entry now.
        """
        if _can_edit_entry(entry, self.caller):
            return True
        self.caller.msg("Only an entry's author and staff can see its edit history.")
        return False

    def _do_history(self, arg):
        caller = self.caller
        entry, err = _resolve_entry(arg, caller)
        if err:
            caller.msg(err)
            return
        if not self._may_read_history(entry):
            return
        self.view_versions(entry, LoreVersion)

    def _do_diff(self, entry_arg, version_str):
        caller = self.caller
        entry, err = _resolve_entry(entry_arg, caller)
        if err:
            caller.msg(err)
            return
        if not self._may_read_history(entry):
            return
        if not version_str.isdigit():
            caller.msg("Version number must be an integer.")
            return
        self.view_diff(entry, LoreVersion, int(version_str), field_name="body")

    def _do_acquired(self):
        caller = self.caller
        acquisitions = (
            LoreAcquisition.objects.filter(character=caller, entry__is_archived=False)
            .select_related("entry")
            .order_by("-acquired_at")
        )
        if not acquisitions.exists():
            caller.msg("You have not yet acquired any lore entries.")
            return
        lines = ["|w== Your Acquired Lore ==|n"]
        for acq in acquisitions[:30]:
            e = acq.entry
            source_badge = f" |x[{acq.get_source_display()}]|n"
            lines.append(f"  |w#{e.entry_number}|n {e.title}{_web_link(e)}{source_badge}")
        count = acquisitions.count()
        if count > 30:
            lines.append(f"  ... and {count - 30} more. Visit the web compendium.")
        caller.msg("\n".join(lines))

    def _do_queue(self):
        entries = queues.submissions()
        requests = queues.affirmation_requests()
        if not entries.exists() and not requests.exists():
            self.caller.msg("No entries awaiting approval or affirmation.")
            return
        lines = []
        if entries.exists():
            lines.append("|w== Approval Queue ==|n")
            for e in entries:
                flag_badge = " |r[FLAGGED]|n" if e.is_flagged else ""
                lines.append(
                    f"  #{e.entry_number} {e.title} — by {e.author_name} "
                    f"({e.created_at.strftime('%Y-%m-%d')}){flag_badge}"
                )
            lines.append("Use |w+lore/approve #N|n or |w+lore/reject #N=<reason>|n to action.")
        if requests.exists():
            if lines:
                lines.append("")
            lines.append("|w== Affirmation Requests ==|n")
            for e in requests:
                lines.append(
                    f"  #{e.entry_number} {e.title} — by {e.author_name} "
                    f"({e.kind_label}, {layers.accuracy_label(e.accuracy)})"
                )
            lines.append(
                "Read each with |w+lore/read #N|n, then |w+lore/affirm #N|n or "
                "|w+lore/decline #N=<note>|n."
            )
        self.caller.msg("\n".join(lines))


def _lore_submit_save(caller, content):
    """Called by EditingMixin.start_new_edit when the user saves a new entry."""
    ctx = caller.attributes.get("links_editing_context")
    if not ctx or not ctx.get("create_context"):
        caller.msg("|rError: no lore submission context found.|n")
        return False
    title = ctx["create_context"]["title"]
    entry = LoreEntry.create_entry(title=title, author=caller, body=content)

    caller.msg(
        f"|gLore entry #{entry.entry_number} '{entry.title}' submitted.|n\n"
        f"Status: {entry.get_status_display()}"
        f"{_layer_summary(entry)}"
    )


# ---------------------------------------------------------------------------
# CmdInvestigate
# ---------------------------------------------------------------------------


class CmdInvestigate(StrictSwitchMixin, MuxCommand):
    """
    Declare a lore investigation focus (lean).

    Usage:
        +investigate                       Show your current lean
        +investigate/theme <name>          Lean toward a major theme tag
        +investigate/tag <name>            Lean toward any tag
        +investigate/region <name>         Lean toward a region
        +investigate/entry <id>            Lean toward a specific entry
        +investigate/plot <id>             Lean toward a plot's lore
        +investigate/clear                 Clear your current lean

    Sets a persistent preference tilting your passive lore acquisition toward
    entries matching the specified topic.
    """

    switch_options = ("theme", "tag", "region", "entry", "plot", "clear")

    key = "+investigate"
    aliases = ["+inv"]  # noqa: RUF012
    help_category = "Lore"
    locks = "cmd:all()"

    _VALID_TYPES = ("theme", "tag", "region", "entry", "plot")

    def func(self):
        sw = self.switches
        caller = self.caller
        args = self.args.strip()

        if not sw:
            return self._do_show()

        if "clear" in sw:
            caller.db.lore_lean_type = None
            caller.db.lore_lean_value = None
            caller.msg("Your lore lean has been cleared.")
            return

        for lean_type in self._VALID_TYPES:
            if lean_type in sw:
                value = args
                if not value:
                    caller.msg(f"Usage: |w+investigate/{lean_type} <value>|n")
                    return
                return self._do_set_lean(lean_type, value)

        caller.msg("Unknown switch. Valid lean types: theme, tag, region, entry, plot, clear.")

    def _do_show(self):
        caller = self.caller
        lean_type = caller.db.lore_lean_type
        lean_value = caller.db.lore_lean_value
        if not lean_type:
            caller.msg(
                "You have no active lore lean. Use |w+investigate/<type> <value>|n to set one."
            )
            return
        caller.msg(
            f"|wCurrent lean:|n {lean_type.capitalize()} — {lean_value}\n"
            f"Use |w+investigate/clear|n to remove it."
        )

    def _do_set_lean(self, lean_type, value):
        caller = self.caller

        if lean_type == "entry":
            val = value.lstrip("#")
            if not val.isdigit():
                caller.msg("Entry lean requires a numeric ID (e.g. +investigate/entry #12).")
                return
            entry, err = _resolve_entry(f"#{val}", caller)
            if err:
                caller.msg(err)
                return
            caller.db.lore_lean_type = lean_type
            caller.db.lore_lean_value = entry.entry_number
            caller.msg(
                f"|gLean set:|n investigating {lean_type} — #{entry.entry_number} {entry.title}"
            )
            return

        if lean_type == "plot":
            val = value.lstrip("#")
            if not val.isdigit():
                caller.msg("Plot lean requires a numeric ID (e.g. +investigate/plot #3).")
                return
            from evennia_lore.plot_links import visible_plot

            thread = visible_plot(val, caller)
            if thread is None:
                caller.msg(f"No plot #{val} found.")
                return
            caller.db.lore_lean_type = lean_type
            caller.db.lore_lean_value = thread.plot_number
            caller.msg(
                f"|gLean set:|n investigating {lean_type} — #{thread.plot_number} {thread.name}"
            )
            return

        if lean_type == "region":
            try:
                Region = _get_model("LORE_REGIONS_APP_LABEL", "Region", "evennia_regions")
                region = Region.objects.get(name__iexact=value)
            except Exception:
                caller.msg(f"No region named '{value}' found.")
                return
            caller.db.lore_lean_type = lean_type
            caller.db.lore_lean_value = region.name
            caller.msg(f"|gLean set:|n investigating {lean_type} — {region.name}")
            return

        if lean_type in ("theme", "tag"):
            filter_kwargs = {"name__iexact": value}
            if lean_type == "theme":
                filter_kwargs["is_major"] = True
            try:
                tag = LoreTag.objects.get(**filter_kwargs)
            except LoreTag.DoesNotExist:
                if lean_type == "theme":
                    caller.msg(
                        f"No major theme tag named '{value}' found. "
                        f"Use |w+investigate/tag|n for minor tags."
                    )
                else:
                    caller.msg(f"No tag named '{value}' found.")
                return
            caller.db.lore_lean_type = lean_type
            caller.db.lore_lean_value = tag.name
            caller.msg(f"|gLean set:|n investigating {lean_type} — {tag.name}")
            return

        caller.msg(f"Unknown lean type '{lean_type}'.")


# ---------------------------------------------------------------------------
# CmdShare
# ---------------------------------------------------------------------------


class CmdShare(StrictSwitchMixin, MuxCommand):
    """
    Share a lore entry with another character.

    Usage:
        +share <id>=<character>

    Gives a lore entry you possess to another character. Creates a
    LoreAcquisition(source=SHARED) for the recipient.
    """

    key = "+share"
    aliases = []  # noqa: RUF012
    help_category = "Lore"
    locks = "cmd:all()"

    def func(self):
        caller = self.caller
        if not self.lhs or not self.rhs:
            caller.msg("Usage: |w+share <id>=<character>|n")
            return

        entry, err = _resolve_entry(self.lhs.strip(), caller, require_published=True)
        if err:
            caller.msg(err)
            return

        target = caller.search(self.rhs.strip(), global_search=True)
        if not target:
            return

        if target == caller:
            caller.msg("You cannot share lore with yourself.")
            return

        if (
            not is_staff(caller)
            and not LoreAcquisition.objects.filter(entry=entry, character=caller).exists()
        ):
            caller.msg(f"You don't have '#{entry.entry_number} {entry.title}' in your compendium.")
            return

        from evennia_lore.signals import lore_acquired

        acq, created = LoreAcquisition.objects.get_or_create(
            entry=entry,
            character=target,
            defaults={
                "character_name": target.key,
                "source": LoreAcquisition.Source.SHARED,
                "shared_by": caller,
                "shared_by_name": caller.key,
            },
        )

        if not created:
            caller.msg(
                f"{target.key} already has '#{entry.entry_number} {entry.title}' "
                f"in their compendium."
            )
            return

        lore_acquired.send(
            sender=LoreAcquisition,
            acquisition=acq,
            entry=entry,
            character=target,
            shared_by=caller,
        )
        caller.msg(f"|gShared '#{entry.entry_number} {entry.title}' with {target.key}.|n")
        target.msg(
            f"|y[Lore]|n {caller.key} has shared a lore entry with you: "
            f"|w{entry.title}|n (#{entry.entry_number}). "
            f"Use |w+lore/read #{entry.entry_number}|n to read it."
        )


# ---------------------------------------------------------------------------
# CmdHint
# ---------------------------------------------------------------------------


class CmdHint(StrictSwitchMixin, MuxCommand):
    """
    Reveal hints for restricted lore in your current location.

    Usage:
        +hint [topic]

    Shows the summary/hint text for RESTRICTED lore entries linked to
    your current room or region. An optional topic shows only entries
    with that tag; give the tag's whole name.
    """

    key = "+hint"
    aliases = []  # noqa: RUF012
    help_category = "Lore"
    locks = "cmd:all()"

    def func(self):
        caller = self.caller
        topic = self.args.strip()

        room = caller.location
        if not room:
            caller.msg("You are not in a room.")
            return

        qs = LoreEntry.objects.filter(
            status=LoreEntry.Status.PUBLISHED,
            privacy=LoreEntry.Privacy.RESTRICTED,
        )

        room_entries = qs.filter(rooms=room)

        region_entries = LoreEntry.objects.none()
        region_id = region_id_for_room(room.pk)
        if region_id is not None:
            region_entries = qs.filter(
                pk__in=LoreRegionLink.objects.filter(region_id=region_id).values("entry_id")
            )

        combined = (room_entries | region_entries).distinct()

        if topic:
            combined = combined.filter(tags__name__iexact=topic)

        entries = list(combined.order_by("entry_number"))
        if not entries:
            msg = "No restricted lore hints found"
            if topic:
                msg += f" matching '{topic}'"
            msg += " in this area."
            caller.msg(msg)
            return

        lines = ["|w== Lore Hints ==|n (restricted entries — ask a storyteller to +share)"]
        for e in entries:
            tags_str = ", ".join(t.name for t in e.tags.all()) or "none"
            lines.append(f"\n|w{e.title}|n [#{e.entry_number}]")
            lines.append(f"  Tags: {tags_str}")
            lines.append(f"  Hint: {e.summary}" if e.summary else "  Hint: (No hint text.)")
        caller.msg("\n".join(lines))


# ---------------------------------------------------------------------------
# CmdForget
# ---------------------------------------------------------------------------


class CmdForget(StrictSwitchMixin, MuxCommand):
    """
    Remove a lore entry from your compendium.

    Usage:
        +forget <id>

    Deletes your LoreAcquisition for this entry so you can re-discover it
    later. Useful for testing passive trickle or for IC memory-loss RP.
    The entry itself is not deleted.
    """

    key = "+forget"
    aliases = []  # noqa: RUF012
    help_category = "Lore"
    locks = "cmd:all()"

    def func(self):
        caller = self.caller
        arg = self.args.strip()
        if not arg:
            caller.msg("Usage: |w+forget <id>|n")
            return

        entry, err = _resolve_entry(arg, caller, require_published=True)
        if err:
            caller.msg(err)
            return

        deleted, _ = LoreAcquisition.objects.filter(entry=entry, character=caller).delete()
        if deleted:
            caller.msg(
                f"You have forgotten '#{entry.entry_number} {entry.title}'. "
                f"You may re-acquire it passively."
            )
        else:
            caller.msg(f"You don't have '#{entry.entry_number} {entry.title}' in your compendium.")
