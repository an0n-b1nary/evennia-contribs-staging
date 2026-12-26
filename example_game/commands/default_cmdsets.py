"""
Command sets

All commands in the game must be grouped in a cmdset.  A given command
can be part of any number of cmdsets and cmdsets can be added/removed
and merged onto entities at runtime.

To create new commands to populate the cmdset, see
`commands/command.py`.

This module wraps the default command sets of Evennia; overloads them
to add/remove commands from the default lineup. You can create your
own cmdsets by inheriting from them or directly from `evennia.CmdSet`.

"""

from importlib import import_module

from django.apps import apps
from evennia import default_cmds

from commands.sandbox import CmdSandbox
from evennia_boards.commands import CmdBoard
from evennia_calendar.commands import CmdCalendar, CmdCluster, CmdRsvp
from evennia_jobs.commands import CmdBug, CmdDiscuss, CmdIssue, CmdJobs, CmdRequest
from evennia_links.commands import CmdRuntime, CmdSessionChannel
from evennia_links.identity import comms_identity
from evennia_lore.commands import (
    CmdForget,
    CmdHint,
    CmdInvestigate,
    CmdLore,
    CmdLoreCraft,
    CmdReadTome,
    CmdShare,
    CmdTome,
)
from evennia_maps.commands import CmdMap
from evennia_moderation.commands import (
    CmdAccountPage,
    CmdAdmissions,
    CmdApply,
    CmdBan,
    CmdMute,
    CmdNotes,
    CmdReferral,
    CmdSoftban,
    CmdStaffAccountPage,
    CmdUnban,
)
from evennia_plots.commands import CmdArc, CmdHook, CmdPlot, CmdThread
from evennia_posing.commands import (
    CmdEmit,
    CmdHighlight,
    CmdLastPose,
    CmdPlace,
    CmdPlaces,
    CmdPose,
    CmdPoseHeader,
    CmdPot,
    CmdSemipose,
    CmdTableTalk,
)
from evennia_regions.commands import CmdRegion
from evennia_social.commands import (
    CmdFinger,
    CmdHangouts,
    CmdHome,
    CmdIgnore,
    CmdJoin,
    CmdMood,
    CmdOoc,
    CmdOocTeleport,
    CmdPage,
    CmdRoomConfig,
    CmdRoulette,
    CmdSummon,
    CmdTel,
    CmdUnfindable,
    CmdWatch,
    CmdWhere,
    CmdWho,
)


def _optional_commands(app_label, *names):
    """A restart without an optional RP partner removes its commands too."""
    if not apps.is_installed(app_label):
        return ()
    module = import_module(f"{app_label}.commands")
    return tuple(getattr(module, name) for name in names)


class CharacterCmdSet(default_cmds.CharacterCmdSet):
    """
    The `CharacterCmdSet` contains general in-game commands like `look`,
    `get`, etc available on in-game Character objects. It is merged with
    the `AccountCmdSet` when an Account puppets a Character.
    """

    key = "DefaultCharacter"

    def at_cmdset_creation(self):
        """
        Populates the cmdset
        """
        super().at_cmdset_creation()
        self.add(CmdTome)
        self.add(CmdLoreCraft)
        for command in _optional_commands(
            "evennia_building",
            "CmdBuild",
            "CmdBuildAdmin",
            "CmdCollab",
            "CmdProperty",
            "CmdConsent",
            "CmdPassage",
            "CmdFrontier",
        ):
            self.add(command())
        for command in (CmdApply, CmdAdmissions, CmdSoftban, CmdMute, CmdNotes, CmdBan, CmdUnban):
            self.add(command)

        # Pose pipeline (evennia_posing) — CmdPose replaces Evennia's stock
        # pose/emote command, the same way the old hand-rolled stopgap did.
        self.add(CmdPose)
        self.add(CmdPlaces)
        self.add(CmdPlace)
        self.add(CmdTableTalk)
        self.add(CmdRuntime)
        for command in _optional_commands(
            "evennia_economy",
            "CmdBalance",
            "CmdOffer",
            "CmdAccept",
            "CmdGive",
            "CmdEconomy",
            "CmdStall",
            "CmdShop",
            "CmdBrowse",
            "CmdBuy",
            "CmdMarket",
        ):
            self.add(command)
        for command in _optional_commands("evennia_rp_resources", "CmdGather", "CmdResources"):
            self.add(command)
        for command in _optional_commands(
            "evennia_rp_crafting",
            "CmdWorkshop",
            "CmdCraft",
            "CmdRead",
            "CmdUse",
            "CmdCrafting",
            "CmdFixture",
            "CmdSense",
            "CmdListen",
            "CmdTouch",
            "CmdLook",
            "CmdModify",
            "CmdPet",
            "CmdJournal",
            "CmdLetter",
            "CmdPattern",
        ):
            self.add(command)
        self.add(CmdReadTome)
        self.add(CmdEmit)
        self.add(CmdSemipose)
        self.add(CmdPot)
        self.add(CmdLastPose)
        self.add(CmdPoseHeader)
        self.add(CmdHighlight)

        # Social QoL (evennia_social) — CmdTel replaces Evennia's stock @tel.
        self.add(CmdFinger)
        for command in _optional_commands("evennia_notices", "CmdFollow"):
            self.add(command)
        self.add(CmdWhere)
        self.add(CmdHangouts)
        self.add(CmdIgnore)
        self.add(CmdPage)
        self.add(CmdSummon)
        self.add(CmdJoin)
        self.add(CmdOoc)
        self.add(CmdOocTeleport)
        self.add(CmdHome)
        self.add(CmdRoomConfig)
        self.add(CmdMood)
        self.add(CmdRoulette)
        self.add(CmdTel)
        self.add(CmdUnfindable)
        # Watch (evennia_social): connect/disconnect alerts; follows who's presence rules.
        self.add(CmdWatch)

        # RP session tracking
        for command in _optional_commands(
            "evennia_rptracker", "CmdActivity", "CmdRPTrackerStaff", "CmdRPActivityReport"
        ):
            self.add(command)

        # Scenes
        for command in _optional_commands("evennia_scenes", "CmdScene", "CmdLog"):
            self.add(command)

        # RP checks and private builds need no character typeclass changes.
        for command in _optional_commands(
            "evennia_rp_chargen",
            "CmdSheet",
            "CmdStats",
            "CmdPips",
            "CmdAbilities",
            "CmdLock",
            "CmdUnlock",
            "CmdSpend",
            "CmdUpgrade",
            "CmdChargen",
            "CmdMoves",
        ):
            self.add(command)
        for command in _optional_commands(
            "evennia_rp_contest", "CmdTest", "CmdChallenge", "CmdContest"
        ):
            self.add(command)
        for command in _optional_commands(
            "evennia_rp_equipment", "CmdGear", "CmdWear", "CmdRemove", "CmdWorn", "CmdOutfit"
        ):
            self.add(command)

        # Boards
        self.add(CmdBoard)

        # Calendar
        self.add(CmdCalendar)
        self.add(CmdCluster)
        self.add(CmdRsvp)

        # Lore
        self.add(CmdLore)
        self.add(CmdInvestigate)
        self.add(CmdShare)
        self.add(CmdHint)
        self.add(CmdForget)

        # Plots — CmdArc/CmdHook are open at the command-lock level
        # (locks = "cmd:all()") but self-enforce PLOTS_STAFF_LOCK inside
        # func(), so they're safe to add here alongside CmdPlot.
        self.add(CmdPlot)
        self.add(CmdThread)
        self.add(CmdArc)
        self.add(CmdHook)

        # Regions and maps. Both are open at the command-lock level
        # (locks = "cmd:all()") and self-enforce REGIONS_STAFF_LOCK /
        # MAPS_STAFF_LOCK inside the switches that write — players get the
        # read-only switches (+map, +region), builders get the rest.
        self.add(CmdRegion)
        self.add(CmdMap)

        # XP
        for command in _optional_commands("evennia_xp", "CmdXp"):
            self.add(command)

        # Jobs
        self.add(CmdRequest)
        self.add(CmdBug)
        self.add(CmdIssue)
        self.add(CmdDiscuss)
        self.add(CmdJobs)

        # Demo-only: lets a playtester promote themselves to Builder and back,
        # so one account can see both halves of every contrib's staff lock.
        # Not something to copy into a real game.
        self.add(CmdSandbox)

        for command in _optional_commands(
            "evennia_rp_combat", "CmdCombat", "CmdCombatStory", "CmdTactics"
        ):
            self.add(command)
        if apps.is_installed("evennia_rp_combat"):
            from evennia_rp_combat.commands import ACTION_COMMANDS
            from evennia_rp_combat.improv_commands import CmdImprov

            for command in (*ACTION_COMMANDS, CmdImprov):
                self.add(command())
        for command in _optional_commands("evennia_rp_party", "CmdParty", "CmdCover"):
            self.add(command)
        if apps.is_installed("evennia_rp_party"):
            from evennia_rp_party.boss_commands import CmdBossCheck

            self.add(CmdBossCheck())
        # Last so NPC-aware pose/say/emit and +test replace the normal commands.
        if apps.is_installed("evennia_npcs"):
            from evennia_npcs.commands import NPCCmdSet

            self.add(NPCCmdSet)


class AccountCmdSet(default_cmds.AccountCmdSet):
    """
    This is the cmdset available to the Account at all times. It is
    combined with the `CharacterCmdSet` when the Account puppets a
    Character. It holds game-account-specific commands, channel
    commands, etc.
    """

    key = "DefaultAccount"

    def at_cmdset_creation(self):
        """
        Populates the cmdset
        """
        super().at_cmdset_creation()

        self.add(CmdReferral)
        if comms_identity() == "character":
            from commands.guests import CmdWelcome

            self.add(CmdPage)
            self.add(CmdStaffAccountPage)
            self.add(CmdWelcome)
            self.add(CmdIgnore)
        else:
            self.add(CmdAccountPage)

        # Boards support account-level (pre-puppet) reading and subscription,
        # per evennia_boards' README — expose +bb without a puppet too.
        for command in _optional_commands("evennia_notices", "CmdNotices"):
            self.add(command)
        if apps.is_installed("evennia_notices"):
            command = getattr(import_module("evennia_notices.commands"), "CmdFollowing", None)
            if command is not None:
                self.add(command)

        self.add(CmdBoard)

        # Accessibility (evennia_accessibility). Account-level so the toggle is
        # reachable before puppeting — a screen-reader user should not have to
        # read a character-select table to find it. The account cmdset merges
        # into the puppet's, so it works in character too.
        for command in _optional_commands(
            "evennia_accessibility",
            "CmdScreenreader",
            "CmdAmbient",
            "CmdReadMode",
            "CmdNext",
            "CmdCatchup",
        ):
            self.add(command)
        if apps.is_installed("evennia_rptracker"):
            from evennia_rptracker.channel_commands import CmdICChannel

            channel_command = CmdICChannel()
        else:
            channel_command = CmdSessionChannel()
        if comms_identity() == "character":
            # Stock moderation searches accounts; /create can choose a
            # typeclass that logs account keys. Keep that wiring with staff.
            channel_command.lockhandler.add("admin:perm(Builder);manage:perm(Builder)")
        self.add(channel_command)

        # Presence (evennia_social): replaces Evennia's who, leaving unfindable
        # characters out of it for players. +unfindable is in-character.
        self.add(CmdWho)

        if apps.is_installed("evennia_npcs"):
            from evennia_npcs.commands import NPCAccountCmdSet

            self.add(NPCAccountCmdSet)


class UnloggedinCmdSet(default_cmds.UnloggedinCmdSet):
    """
    Command set available to the Session before being logged in.  This
    holds commands like creating a new account, logging in, etc.
    """

    key = "DefaultUnloggedin"

    def at_cmdset_creation(self):
        """
        Populates the cmdset
        """
        super().at_cmdset_creation()
        #
        # any commands you add below will overload the default ones.
        #


class SessionCmdSet(default_cmds.SessionCmdSet):
    """
    This cmdset is made available on Session level once logged in. It
    is empty by default.
    """

    key = "DefaultSession"

    def at_cmdset_creation(self):
        """
        This is the only method defined in a cmdset, called during
        its creation. It should populate the set with command instances.

        As and example we just add the empty base `Command` object.
        It prints some info.
        """
        super().at_cmdset_creation()
        #
        # any commands you add below will overload the default ones.
        #
