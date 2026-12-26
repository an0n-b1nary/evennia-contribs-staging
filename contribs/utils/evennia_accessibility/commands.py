# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Accessibility commands: +screenreader, +ambient, and reading at your own pace
with +readmode, +next and +catchup.

Add them to your CharacterCmdSet (and AccountCmdSet, if players should reach
them out of character)::

    from evennia_accessibility.commands import CmdScreenreader

    self.add(CmdScreenreader)

The account options they store must be registered in ``OPTIONS_ACCOUNT_DEFAULT``
(see README). Without that registration Evennia's OptionHandler refuses to store
the value; the commands report that plainly instead of raising. The read mode
commands also need ``typeclasses.ReadModeCharacterMixin`` on the character.
"""

from types import SimpleNamespace

from django.apps import apps
from django.urls import NoReverseMatch, reverse
from evennia.commands.default.muxcommand import MuxCommand
from evennia.objects.models import ObjectDB
from evennia.objects.objects import DefaultCharacter
from evennia.utils import logger
from evennia.utils.ansi import raw

from evennia_links.command_syntax import StrictSwitchMixin, whole_number

from .accessibility import uses_screenreader
from .mxp import absolute_web_url, mxp_link

OPTION_KEY = "screenreader_mode"
MAX_READ = 10_000  # Keeps an absurd +next count inside what a database accepts.


def store_option(command, account, key, value, feature):
    """Write an account option, reporting an unregistered one instead of raising.

    ``OptionHandler.set`` raises ``ValueError("Option not found!")`` when the
    game never added the key to ``OPTIONS_ACCOUNT_DEFAULT``. That is a game
    configuration fault, so the player gets a plain answer and the server log
    gets the fix.

    Returns:
        bool: True if the option was stored.
    """
    try:
        account.options.set(key, value)
    except ValueError:
        logger.log_warn(
            f"{command.key}: '{key}' is not registered in "
            "OPTIONS_ACCOUNT_DEFAULT; see the evennia_accessibility README."
        )
        command.caller.msg(
            f"{feature} isn't available on this game yet. Please let the staff know."
        )
        return False
    return True


class CmdScreenreader(StrictSwitchMixin, MuxCommand):
    """
    Toggle screen-reader-friendly output mode.

    Usage:
        +screenreader          - Show current setting
        +screenreader/on       - Enable screen-reader output
        +screenreader/off      - Disable screen-reader output

    When enabled, ASCII tables and colour-only indicators in commands that
    support it are replaced with plain text lists that work well with NVDA,
    JAWS, VoiceOver, and similar tools.

    This option is stored on your account and persists across sessions.
    """

    switch_options = ("on", "off")

    key = "+screenreader"
    aliases = ["+sr"]  # noqa: RUF012
    help_category = "General"
    locks = "cmd:all()"

    def func(self):
        caller = self.caller
        account = getattr(caller, "account", None) or caller

        if not account:
            caller.msg("You must be logged in to use this command.")
            return

        if "on" in self.switches:
            if self._store(account, "True"):
                caller.msg(
                    "|gScreen-reader mode enabled.|n "
                    "Tables and colour indicators will be replaced with plain text."
                )
        elif "off" in self.switches:
            if self._store(account, "False"):
                caller.msg("|gScreen-reader mode disabled.|n Output will use standard formatting.")
        elif self.switches:
            caller.msg(
                f"Unknown switch '/{self.switches[0]}'. "
                "Use |w+screenreader/on|n or |w+screenreader/off|n."
            )
        else:
            enabled = account.options.get(OPTION_KEY, False)
            state = "|gEnabled|n" if enabled else "|xDisabled|n"
            caller.msg(
                f"Screen-reader mode: {state}\n"
                "Use |w+screenreader/on|n or |w+screenreader/off|n to change."
            )

    def _store(self, account, value):
        return store_option(self, account, OPTION_KEY, value, "Screen-reader mode")


class CmdAmbient(StrictSwitchMixin, MuxCommand):
    """Mute effects arriving from other rooms or through ambient channels.

    Usage: +ambient, +ambient/mute, +ambient/unmute

    Stored per account, across characters and logins. Effects used in your
    current room remain visible as scene content.
    """

    switch_options = ("mute", "unmute")

    key = "+ambient"
    help_category = "General"
    locks = "cmd:all()"

    def func(self):
        from .accessibility import mutes_ambient

        account = getattr(self.caller, "account", self.caller)
        if account is None or not hasattr(account, "options"):
            self.msg("You must be logged in to use this command.")
            return
        if not self.switches:
            self.msg(f"Ambient effects: {'muted' if mutes_ambient(account) else 'enabled'}.")
            return
        if len(self.switches) != 1 or self.switches[0] not in ("mute", "unmute"):
            self.msg("Use +ambient, +ambient/mute or +ambient/unmute.")
            return
        try:
            account.options.set("mute_ambient_effects", str(self.switches[0] == "mute"))
        except ValueError:
            self.msg("Ambient preferences aren't available on this game yet. Please tell staff.")
            return
        self.msg(f"Ambient effects: {'muted' if mutes_ambient(account) else 'enabled'}.")


class ReadModeCommand(StrictSwitchMixin, MuxCommand):
    """Shared answers for the read mode commands."""

    switch_options = ()
    help_category = "General"
    locks = "cmd:all()"

    def reader(self):
        """The caller's character, or None after saying why it can't read."""
        if not isinstance(self.caller, ObjectDB) or not self.caller.account:
            self.msg("Play a character first.")
        elif not hasattr(self.caller, "read_queued"):
            self.msg(f"{self.key} isn't available for this character.")
        else:
            return self.caller
        return None

    def report(self, reading):
        """Say what is left after reading."""
        if reading.failed:
            self.msg(
                f"Something went wrong, so reading stopped. {reading.remaining} still unread; "
                "try |w+next|n."
            )
        elif reading.remaining:
            self.msg(f"{reading.remaining} unread.")
        else:
            self.msg("You're caught up." if reading.delivered else "Nothing to read.")


class CmdReadMode(ReadModeCommand):
    """
    Read the room at your own pace.

    Usage:
        +readmode                      - Show your settings and unread count
        +readmode/on                   - Hold room lines until you read them
        +readmode/off                  - Show what's waiting, then go back to live
        +readmode/names on             - Lines with your name arrive at once
        +readmode/names off            - Lines with your name wait too
        +readmode/follow <character>   - Their lines arrive at once
        +readmode/unfollow <character> - Their lines wait again

    While it's on, poses, says, table talk, movement, crafted effects, and
    combat and contest lines in your room wait until you ask for them with
    +next or +catchup. Your own lines, room OOC, pages, whispers,
    offers, system messages, and combat or contest lines aimed at you still
    arrive at once.

    Others see "(reading at own pace)" beside your name, so they know you may
    take a while. Nobody is told whom you follow. On, off and names are saved
    on your account. Follows and unread lines are kept for each character.
    """

    key = "+readmode"
    switch_options = ("on", "off", "names", "follow", "unfollow")

    def func(self):
        caller = self.caller
        account = getattr(caller, "account", None) or caller
        if not hasattr(account, "options"):
            self.msg("You must be logged in to use this command.")
            return
        switch = self.switches[0] if self.switches else "show"
        getattr(self, f"do_{switch}")(account)

    def _store(self, account, key, value):
        return store_option(self, account, key, value, "Reading at your own pace")

    def _follows(self, account, character):
        from .models import ReadingFollow

        return ReadingFollow.objects.filter(account_id=account.pk, character_id=character.pk)

    def do_show(self, account):
        on = account.options.get("read_mode", False)
        names = account.options.get("read_names_live", True)
        reading = "on. Use |w+next|n or |w+catchup|n to read."
        if isinstance(self.caller, ObjectDB) and not hasattr(self.caller, "read_queued"):
            reading = "on, but this character can't hold lines."
        lines = [
            "Reading at your own pace: " + (reading if on else "off."),
            f"Lines with your name: {'arrive at once' if names else 'wait like the rest'}.",
        ]
        character = self.caller
        if hasattr(character, "read_queued") and character.account:
            followed = sorted(
                self._follows(account, character).values_list("target__db_key", flat=True),
                key=str.lower,
            )
            lines.append(f"Following: {', '.join(followed) or 'nobody'}.")
            lines.append(f"Unread: {character.unread_count()}.")
            dropped = character.dropped_count()
            if dropped:
                lines.append(f"Dropped because the queue was full: {dropped}.")
        else:
            lines.append("Follows and unread lines are kept for each character you play.")
        self.msg("\n".join(lines))

    def do_on(self, account):
        if not self._store(account, "read_mode", "True"):
            return
        if isinstance(self.caller, ObjectDB) and not hasattr(self.caller, "read_queued"):
            self.msg(
                "You're reading at your own pace, but this character can't hold lines, "
                "so they still arrive as they happen."
            )
        else:
            self.msg(
                "You're reading at your own pace. Room lines wait for |w+next|n or "
                "|w+catchup|n; anything aimed at you still arrives at once."
            )

    def do_off(self, account):
        reading = None
        if hasattr(self.caller, "read_queued") and self.caller.account:
            reading = self.caller.read_queued()
        if not self._store(account, "read_mode", "False"):
            return
        answer = "Room lines arrive as they happen."
        if reading and reading.remaining:
            answer += f" {reading.remaining} still unread; use |w+next|n to read them."
        others = self._other_unread(account)
        if others:
            answer += (
                f" Lines are also waiting for {', '.join(others)}; "
                "read them when you next play there."
            )
        self.msg(answer)

    def _other_unread(self, account):
        """Names of the account's other characters with unread lines."""
        from .models import ReadingQueue

        queues = ReadingQueue.objects.filter(account_id=account.pk, lines__isnull=False)
        if isinstance(self.caller, ObjectDB):
            queues = queues.exclude(character_id=self.caller.pk)
        return sorted(set(queues.values_list("character__db_key", flat=True)))

    def do_names(self, account):
        choice = self.args.strip().lower()
        if choice not in ("on", "off"):
            self.msg("Usage: +readmode/names on, or +readmode/names off")
            return
        if self._store(account, "read_names_live", str(choice == "on")):
            self.msg(
                "Lines with your name arrive at once."
                if choice == "on"
                else "Lines with your name wait like the rest."
            )

    def do_follow(self, account):
        character = self.reader()
        if not character:
            return
        name = self.args.strip()
        if not name:
            self.msg("Usage: +readmode/follow <character>")
            return
        target = self._one(
            self._search(character, name), name, f"No character called '{name}' was found."
        )
        if not target:
            return
        if target == character:
            self.msg("Your own lines always arrive at once.")
            return
        self._follows(account, character).get_or_create(
            account_id=account.pk, character_id=character.pk, target_id=target.pk
        )
        self.msg(f"{target.key}'s lines arrive at once. They aren't told.")

    def do_unfollow(self, account):
        character = self.reader()
        if not character:
            return
        name = self.args.strip()
        if not name:
            self.msg("Usage: +readmode/unfollow <character>")
            return
        follows = self._follows(account, character)
        targets = [follow.target for follow in follows.select_related("target")]
        # Whatever found them for /follow undoes it; part of a name does too.
        target = self._one(
            [one for one in self._search(character, name) if one in targets]
            or [one for one in targets if name.lower() in one.key.lower()],
            name,
            f"You aren't following anyone called '{name}'.",
        )
        if target:
            follows.filter(target_id=target.pk).delete()
            self.msg(f"{target.key}'s lines wait like the rest.")

    def _search(self, character, name):
        """Every character *character* finds by this name, alias or other search text."""
        found = character.search(name, global_search=True, quiet=True)
        # Not search(typeclass=...), which misses subclasses.
        return list({o.pk: o for o in found if isinstance(o, DefaultCharacter)}.values())

    def _one(self, objects, name, missing):
        """The one match, or None after saying what went wrong.

        A single exact key wins over partial matches.
        """
        exact = [obj for obj in objects if obj.key.lower() == name.lower()]
        matches = exact if len(exact) == 1 else objects
        if len(matches) == 1:
            return matches[0]
        if matches:
            names = ", ".join(obj.key for obj in matches[:10])
            self.msg(f"Several characters match '{name}': {names}. Type a fuller name.")
        else:
            self.msg(missing)
        return None


class CmdNext(ReadModeCommand):
    """
    Read the next waiting line, or several.

    Usage:
        +next       - Show the oldest unread line
        +next <n>   - Show the oldest <n> unread lines

    See help +readmode.
    """

    key = "+next"

    def func(self):
        try:
            count = whole_number(self.args.strip() or 1)
        except ValueError:
            count = 0
        if count < 1:
            self.msg("Usage: +next, or +next <n> with a whole number of 1 or more")
            return
        character = self.reader()
        if character:
            self.report(character.read_queued(min(count, MAX_READ)))


class CmdCatchup(ReadModeCommand):
    """
    Read everything that's waiting.

    Usage:
        +catchup

    Shows every unread line in order, then a link to the scene log if there
    is one you can open. See help +readmode.
    """

    key = "+catchup"

    def func(self):
        character = self.reader()
        if not character:
            return
        reading = character.read_queued()
        self.report(reading)
        for link in scene_links(character, reading.scenes):
            self.msg(link)


def scene_links(character, refs):
    """A line for each scene log *character*'s player may open, in the order of *refs*.

    The link opens on the website, so its staff policy and choice of character decide.
    """
    if not refs or not apps.is_installed("evennia_scenes"):
        return []
    from evennia_scenes.permissions import get_character_id, is_staff_user, visible_scenes

    account = character.account
    staff = is_staff_user(SimpleNamespace(user=account))
    scenes = visible_scenes(get_character_id(account), staff=staff).in_bulk(refs)
    plain = uses_screenreader(character)
    links = []
    for ref in refs:
        if ref not in scenes:
            continue
        try:
            url = absolute_web_url(reverse("evennia_scenes:scene-detail", kwargs={"pk": ref}))
        except NoReverseMatch:
            return []
        title = raw(scenes[ref].title or "Untitled")
        links.append(
            f"Scene log, {title}: {url}" if plain else f"Scene log: {mxp_link(url, title)}"
        )
    return links
