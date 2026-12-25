# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
+xp command for evennia_xp.

CmdXp — balance, history, registered sources, and staff views and manual grant.

Usage:
    +xp                                  View your XP balance and projected XP
    +xp/log                              View your last 20 XP awards and spends
    +xp/log <N>                          View your last N entries (max 100)
    +xp <character>                      View a character's balance (staff)
    +xp/log <character>                  View a character's history (staff)
    +xp/log <character>=<N>              View a character's last N entries (staff)
    +xp/sources                          List registered XP sources
    +xp/grant <character>=<amt> # <reason> Award XP manually (staff)

Staff permission is governed by XP_STAFF_LOCK (default "cmd:perm(Builder)").

+spend and +upgrade are game-specific (XP spending ties into the ability
system).  They are not shipped here — implement them in your game's
commands and document them alongside +xp.
"""

from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.urls import NoReverseMatch, reverse
from evennia.commands.default.muxcommand import MuxCommand

from evennia_links.command_syntax import StrictSwitchMixin

from .command_syntax import split_comment

try:
    from evennia_accessibility import uses_screenreader
except ImportError:

    def uses_screenreader(_):
        """Fallback when evennia-accessibility is not installed."""
        return False


_PAGE_SIZE = 20
_MAX_COUNT = 100
_MATCHES_SHOWN = 10
_STAFF_ONLY = (
    "|rOnly staff can view another character's XP.|n Use +xp for your balance, "
    "or +xp/log <number> for your history."
)


def _staff_lock_expr():
    lock = getattr(settings, "XP_STAFF_LOCK", "cmd:perm(Builder)")
    return lock[4:] if lock.startswith("cmd:") else lock


def _is_staff(caller):
    return caller.locks.check_lockstring(caller, _staff_lock_expr())


def _count(text):
    """Return *text* as a number of entries within limits, or None if it isn't one."""
    try:
        return max(1, min(int(text), _MAX_COUNT))
    except ValueError:
        return None


def _has_web_history():
    """Whether this game mounts the XP web pages."""
    try:
        reverse("xp-summary")
    except NoReverseMatch:
        return False
    return True


def _own_subject(caller):
    from evennia_xp.history import XPSubject

    return XPSubject(caller.pk, caller.key)


def _title(subject):
    return f"{subject.name} (deleted)" if subject.deleted else subject.name


class CmdXp(StrictSwitchMixin, MuxCommand):
    """
    View your XP balance, history, and registered sources.

    Usage:
        +xp                              View your balance
        +xp/log                          View your last 20 XP awards and spends
        +xp/log <N>                      View your last N entries (max 100)
        +xp/sources                      List active XP sources
        +xp <character>                  View a character's balance (staff)
        +xp/log <character>              View a character's history (staff)
        +xp/log <character>=<N>          View a character's last N entries (staff)
        +xp/grant <character>=<amt> # <reason>  Award XP manually (staff)

    XP is earned automatically every Monday from activities registered in
    XP_COLLECTORS. +xp also shows what you have earned since then that has
    not been awarded yet. Use +xp/sources for a list of active sources.

    Staff can give #<number> instead of a name. That also finds a deleted
    character, or one whose name is a number.
    """

    key = "+xp"
    aliases = []  # noqa: RUF012
    help_category = "Character"
    locks = "cmd:all()"
    switch_options = ("grant", "log", "sources")

    def func(self):
        caller = self.caller

        if "grant" in self.switches:
            self._do_grant(caller)
        elif "log" in self.switches:
            self._do_log(caller)
        elif "sources" in self.switches:
            self._do_sources(caller)
        else:
            text = self.args.strip()
            subject = self._find_subject(caller, text) if text else _own_subject(caller)
            if subject:
                self._do_balance(caller, subject)

    def _find_subject(self, caller, text):
        """Return the character *text* names, or tell the caller why not.

        The staff check comes before any lookup, so the refusal can't tell a
        player which characters or ids exist.
        """
        if not _is_staff(caller):
            caller.msg(_STAFF_ONLY)
            return None

        from evennia.objects.models import ObjectDB
        from evennia.objects.objects import DefaultCharacter

        from evennia_xp.history import XPSubject, find_subject

        if text.startswith("#"):
            # By id, which also reaches a deleted character's history.
            dbref = ObjectDB.objects.dbref(text)
            subject = find_subject(int(dbref)) if dbref else None
            matches = [subject] if subject else []
        else:
            found = caller.search(text, global_search=True, quiet=True)
            characters = {obj.pk: obj for obj in found if isinstance(obj, DefaultCharacter)}
            matches = [XPSubject(pk, obj.key) for pk, obj in characters.items()]

        if not matches:
            caller.msg(f"No character found for '{text}'.")
            return None
        if len(matches) == 1:
            return matches[0]

        names = [f"{match.name} (#{match.character_id})" for match in matches]
        listed = ", ".join(names[:_MATCHES_SHOWN])
        if len(names) > _MATCHES_SHOWN:
            listed += f", and {len(names) - _MATCHES_SHOWN} more"
        caller.msg(f"More than one character matches '{text}': {listed}. Use the #number.")
        return None

    # ------------------------------------------------------------------
    # +xp [<character>] (balance view)
    # ------------------------------------------------------------------

    def _do_balance(self, caller, subject):
        from evennia_xp.models import CharacterXP, XPLog

        sr = uses_screenreader(caller)
        title = _title(subject)
        own = subject.character_id == caller.pk

        try:
            xp = CharacterXP.objects.get(character_id=subject.character_id)
            balance = xp.current_balance
            total_earned = xp.total_earned
            last_week = xp.last_payout_week or "—"
        except CharacterXP.DoesNotExist:
            balance = Decimal("0.00")
            total_earned = Decimal("0.00")
            last_week = "—"

        # Arc banner — shown if the active multiplier is below 1.0.
        downtime_banner = ""
        try:
            from evennia_xp.gating import resolve_xp_multiplier

            mult = resolve_xp_multiplier("rp_session")
            if mult < Decimal("1.0"):
                downtime_banner = (
                    f"|y[XP RATES MODIFIED: {mult}x]|n "
                    "XP rates are currently reduced. See +xp/sources."
                )
        except Exception:
            pass

        # Projected XP: what the collectors would pay now, not yet awarded.
        projected_lines = []
        if getattr(settings, "XP_COLLECTORS", []):
            try:
                from evennia_xp.projection import project_for_character, source_label

                projection = project_for_character(subject.character_id)
                projected_lines = [
                    (source_label(key), amount) for key, amount in projection.by_source.items()
                ]
                projected_lines.append(("Total", projection.total))
            except Exception:
                import logging

                logging.getLogger("evennia").exception(
                    "+xp: projection failed for character #%s", subject.character_id
                )
                projected_lines = []

        # Last payout breakdown (XPLog rows for the last payout week).
        last_payout_lines = []
        if last_week != "—":
            payout_logs = XPLog.objects.filter(
                character_id=subject.character_id, week=last_week
            ).order_by("source_type")
            by_source = {}
            for row in payout_logs:
                label = row.get_source_type_display()
                by_source[label] = by_source.get(label, Decimal("0.00")) + row.amount
            for src, amt in sorted(by_source.items()):
                last_payout_lines.append((src, f"+{amt}"))

        if sr:
            lines = [f"XP Balance for {title}"]
            lines.append(f"Current balance: {balance} XP")
            lines.append(f"Total earned: {total_earned} XP")
            lines.append(f"Last payout week: {last_week}")
            if downtime_banner:
                lines.append(downtime_banner)
            if projected_lines:
                lines.append("")
                lines.append("Projected, not yet awarded:")
                for src, amt in projected_lines:
                    lines.append(f"  {src}: {amt}")
            if last_payout_lines:
                lines.append("")
                lines.append(f"Last payout ({last_week}):")
                for src, amt in last_payout_lines:
                    lines.append(f"  {src}: {amt}")
            lines.append("")
            if own:
                lines.append("Use +xp/log to see your full history.")
            else:
                lines.append(f"Use +xp/log #{subject.character_id} to view their history.")
        else:
            sep = "-" * 50
            lines = [f"|wXP — {title}|n", sep]
            if downtime_banner:
                lines.append(downtime_banner)
                lines.append(sep)
            lines.append(f"  Balance : |w{balance}|n XP  (total earned: {total_earned})")
            lines.append(f"  Last payout : {last_week}")
            if projected_lines:
                lines.append(sep)
                lines.append("  |wProjected|n (not yet awarded):")
                *sources, (total_label, total) = projected_lines
                for src, amt in sources:
                    lines.append(f"    {src:<20} {amt}")
                lines.append(f"    {total_label:<20} |w{total}|n XP")
            if last_payout_lines:
                lines.append(sep)
                lines.append(f"  |wLast payout ({last_week})|n:")
                for src, amt in last_payout_lines:
                    lines.append(f"    {src:<20} {amt}")
            lines.append(sep)
            if own:
                lines.append("  Use |w+xp/log|n to view history  |  |w+xp/sources|n for rates")
            else:
                lines.append(f"  Use |w+xp/log #{subject.character_id}|n to view their history")

        caller.msg("\n".join(lines))

    # ------------------------------------------------------------------
    # +xp/log [<N> | <character>[=<N>]]
    # ------------------------------------------------------------------

    def _do_log(self, caller):
        from evennia_xp.history import history_keys, load_entries

        text = self.args.strip()
        limit = _count(text) if text else _PAGE_SIZE
        if limit is not None:
            # A bare number is always a count, even if a character has that name.
            subject = _own_subject(caller)
        else:
            name, limit = text, _PAGE_SIZE
            if self.rhs is not None:
                name, limit = self.lhs, _count(self.rhs)
                # Players get _find_subject's refusal instead of this message.
                if (not name or limit is None) and _is_staff(caller):
                    caller.msg("Usage: +xp/log <character>=<number>")
                    return
            subject = self._find_subject(caller, name)
            if not subject:
                return

        title = _title(subject)
        own = subject.character_id == caller.pk

        history = history_keys(subject.character_id)
        keys = list(history[:limit])
        entries = load_entries(keys)
        if not entries:
            whose = "" if own else f" for {title}"
            caller.msg(f"|wNo XP awards or spends found{whose}.|n")
            return

        left_out = ""
        # Only a full page can leave entries out.
        if len(keys) == limit and (total := history.count()) > limit:
            left_out = f"Showing {len(entries)} of {total}."
            if _has_web_history():
                left_out += " The full history is on the website."

        if uses_screenreader(caller):
            lines = [f"XP log for {title} (last {limit})"]
            for entry in entries:
                granted = f" (by {entry.granted_by})" if entry.granted_by else ""
                reason = f" — {entry.reason}" if entry.reason else ""
                week = f" | week {entry.week}" if entry.week else ""
                refunded = f" | refunded {entry.refunded_at:%Y-%m-%d}" if entry.refunded_at else ""
                lines.append(
                    f"  {entry.at:%Y-%m-%d} | {entry.amount} | {entry.label}"
                    f"{granted}{reason}{week}{refunded}"
                )
            if left_out:
                lines.append(left_out)
        else:
            sep = "-" * 60
            lines = [f"|wXP Log — {title}|n (last {limit})", sep]
            for entry in entries:
                granted = f" |x(by {entry.granted_by})|n" if entry.granted_by else ""
                reason = f" {entry.reason}" if entry.reason else ""
                refunded = (
                    f" |x(refunded {entry.refunded_at:%Y-%m-%d})|n" if entry.refunded_at else ""
                )
                lines.append(
                    f"  {entry.at:%Y-%m-%d}  |w{entry.amount}|n  {entry.label:<20}"
                    f"{granted}{reason}{refunded}"
                )
            lines.append(sep)
            count = len(entries)
            if left_out:
                closing = left_out
            elif own:
                closing = (
                    "Showing your most recent entry."
                    if count == 1
                    else f"Showing your {count} most recent entries."
                )
            else:
                shown = "the most recent entry" if count == 1 else f"{count} most recent entries"
                closing = f"Showing {shown} for {title}."
            lines.append(f"  {closing}")

        caller.msg("\n".join(lines))

    # ------------------------------------------------------------------
    # +xp/sources
    # ------------------------------------------------------------------

    def _do_sources(self, caller):
        sr = uses_screenreader(caller)
        registered = getattr(settings, "XP_COLLECTORS", [])

        # Current multiplier info (if a resolver is configured).
        mult_info = ""
        try:
            from evennia_xp.gating import resolve_xp_multiplier

            mult = resolve_xp_multiplier("rp_session")
            if mult != Decimal("1.0"):
                mult_info = f"  Current rp_session multiplier: {mult}x"
        except Exception:
            pass

        if sr:
            lines = ["XP Sources"]
            if registered:
                lines.append("Registered collectors:")
                for key, _ in registered:
                    lines.append(f"  {key}")
            else:
                lines.append("No XP collectors registered (XP_COLLECTORS is empty).")
            if mult_info:
                lines.append(mult_info)
            lines.append("")
            lines.append("No weekly cap. XP processed every Monday 00:00 UTC.")
        else:
            sep = "-" * 50
            lines = ["|wXP Sources|n", sep]
            if registered:
                lines.append("  |wRegistered collectors|n:")
                for key, _ in registered:
                    lines.append(f"    {key}")
            else:
                lines.append("  |xNo XP collectors registered.|n")
            if mult_info:
                lines.append(sep)
                lines.append(mult_info)
            lines.append(sep)
            lines.append("  No weekly cap. XP awarded every Monday at 00:00 UTC.")

        caller.msg("\n".join(lines))

    # ------------------------------------------------------------------
    # +xp/grant <character>=<amount> # <reason>  (staff)
    # ------------------------------------------------------------------

    def _do_grant(self, caller):
        if not _is_staff(caller):
            caller.msg("|rYou need staff permission to grant XP.|n")
            return

        text, reason = split_comment(self.args)
        target_text, separator, amt_str = text.partition("=")
        if not separator or not target_text.strip() or not amt_str.strip():
            caller.msg("Usage: +xp/grant <character>=<amount> # <reason>")
            return

        amt_str = amt_str.strip()

        if not reason:
            caller.msg("|rA reason is required for manual XP grants.|n")
            return

        try:
            amount = Decimal(amt_str)
            if not amount.is_finite() or amount <= 0:
                raise ValueError
        except (InvalidOperation, ValueError):
            caller.msg(f"|r'{amt_str}' is not a valid positive XP amount.|n")
            return

        target = caller.search(target_text.strip(), global_search=True)
        if not target:
            return

        from evennia_xp.awards import record_xp
        from evennia_xp.models import XPLog

        log = record_xp(
            character_id=target.pk,
            amount=amount,
            source_type=XPLog.SourceType.MANUAL_GRANT,
            source_ref_id=0,
            reason=reason,
            character_name=target.key,
            granted_by=caller,
        )

        caller.msg(f"|wGranted {amount} XP to {target.key}.|n  Reason: {reason}  (XPLog #{log.pk})")
        # Notify recipient if they're online.
        if target.has_account:
            target.msg(f"|w{caller.key} granted you {amount} XP.|n  Reason: {reason}")
