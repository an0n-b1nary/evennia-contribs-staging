# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
+watch: watch characters connect and disconnect.

The rules live in ``evennia_social.watch``; this only sets and shows them.
"""

from evennia.commands.default.muxcommand import MuxCommand
from evennia.objects.models import ObjectDB

from evennia_links.command_syntax import StrictSwitchMixin
from evennia_social import watch
from evennia_social.social import find_character

_ON = "Watch hiding is on: watchers see you as offline."
_OFF = "Watch hiding is off. Watchers see you again, and your next connection won't be hidden."
_NEXT = "Your next connection will be hidden from watchers, until it ends."
_HIDE_USAGE = "Usage: +watch/hide on, off or next"


class CmdWatch(StrictSwitchMixin, MuxCommand):
    """
    Watch for characters connecting and disconnecting.

    Usage:
        +watch                     - List who you watch and who is online
        +watch <character>         - Watch a character
        +watch/remove <character>  - Stop watching a character
        +watch/hide                - Show your watch hiding settings
        +watch/hide on             - Show as offline to everyone who watches you
        +watch/hide off            - Stop hiding, including /hide next
        +watch/hide next           - Hide your next connection, until it ends

    While you're playing, you're told when a character you watch connects
    (starts being played) or disconnects (stops being played by anyone).
    Unfindable characters show as offline unless you could see them in who.
    Ignoring someone also keeps your connections out of their +watch, and
    theirs out of yours. Hidden characters show as offline.
    /hide next hides the connection after this one, from its start until its
    last session ends; later connections use your on/off setting. Switching
    your last session to another character or an NPC ends a connection.
    /hide off also cancels a pending /hide next and ends a one-time hide now.
    Changing these settings never alerts anyone. Lists and settings are per
    character.
    Watch reports connections only. /hide keeps your connections out of
    +watch; who still lists you unless you're +unfindable.
    """

    key = "+watch"
    aliases = []  # noqa: RUF012
    help_category = "Social"
    locks = "cmd:all()"
    switch_options = ("remove", "hide")

    def func(self):
        from evennia_links.guests import is_guest

        caller = self.caller
        if not isinstance(caller, ObjectDB):
            caller.msg("You must be playing a character to use +watch.")
            return
        if is_guest(caller):
            caller.msg("Guests can't use +watch.")
            return
        if "remove" in self.switches:
            self._remove(caller)
        elif "hide" in self.switches:
            self._hide(caller)
        elif self.args.strip():
            self._add(caller)
        else:
            self._list(caller)

    def _add(self, caller):
        from evennia_links.guests import is_guest

        target, error = find_character(self.args.strip())
        if error:
            caller.msg(error)
            return
        if target == caller:
            caller.msg("You can't watch yourself.")
            return
        if is_guest(target):
            caller.msg("Guest characters can't be watched.")
            return
        if watch.add(caller, target):
            caller.msg(f"You're now watching {target.key}.")
        else:
            caller.msg(f"You're already watching {target.key}.")

    def _remove(self, caller):
        name = self.args.strip()
        if not name:
            caller.msg("Usage: +watch/remove <character>")
            return
        removed = watch.remove(caller, name)
        if not removed:
            caller.msg(f"{name} isn't on your watch list.")
            return
        caller.msg(f"You stop watching {', '.join(removed)}.")

    def _list(self, caller):
        rows = []
        for _pk, obj, name in watch.entries(caller):
            # Offline and deleted entries need no visibility checks.
            online = watch.is_online(obj) and watch.shows(obj, caller)
            display = obj.get_display_name(caller) if obj is not None else name
            rows.append((not online, display.casefold(), display, online))
        if not rows:
            caller.msg("You aren't watching anyone. +watch <character> adds one.")
            return
        rows.sort(key=lambda row: row[:2])
        count = sum(1 for row in rows if row[3])
        lines = [f"|wWatching|n ({count} online)"]
        lines += [
            f"  {display} ({'online' if online else 'offline'})" for *_, display, online in rows
        ]
        caller.msg("\n".join(lines))

    def _hide(self, caller):
        arg = self.args.strip().lower()
        if not arg:
            lines = [_ON if watch.standing_hidden(caller) else "Watch hiding is off."]
            if watch.connection_hidden(caller):
                lines.append("This connection is hidden from watchers.")
            if watch.next_armed(caller):
                lines.append("Your next connection will be hidden from watchers.")
            caller.msg("\n".join(lines))
        elif arg == "on":
            caller.msg(_ON if watch.set_standing(caller) else "Watch hiding is already on.")
        elif arg == "off":
            caller.msg(_OFF if watch.hide_off(caller) else "Watch hiding is already off.")
        elif arg == "next":
            if watch.arm_next(caller):
                caller.msg(_NEXT)
            else:
                caller.msg("Your next connection is already hidden from watchers.")
        else:
            caller.msg(_HIDE_USAGE)
