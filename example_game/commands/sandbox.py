# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Self-service sandbox controls for the demo game.

Demo-only glue, and deliberately here rather than in any contrib: no real
game lets a player hand themselves Builder.

Why a toggle instead of simply making every playtester a Builder - all ten
installed contribs default their staff lock to ``perm(Builder)`` (see the
``*_STAFF_LOCK`` block in server/conf/settings.py), so one blanket promotion
would erase the entire player half of the demo at once: the lore approval
queue seen from the submitting side, the anonymised job submitter, read-only
boards, the +plot/+arc split. A toggle shows both halves, which is more
feature surface, not less.
"""

from evennia.commands.default.muxcommand import MuxCommand
from evennia.utils import logger

from evennia_links.command_syntax import StrictSwitchMixin

BUILDER_PERM = "Builder"

# Deliberately *above* what +sandbox/builder hands out. Gating the reset on
# Builder would be no gate at all here, since anyone can become a Builder on
# request - and a reset deletes every seeded room out from under whoever is
# standing in one.
RESET_LOCK = "perm(Admin)"


def _stray_rooms():
    """Rooms a reset will leave behind.

    seed_sandbox purges Evennia objects by tag, so any room a playtester dug
    by hand is untagged and survives. Reporting the count is the honest way to
    present that: the gap is visible instead of surprising.

    Rooms the seeder deliberately keeps across a purge - the Arrival Hall and
    the Drafting Room - are excluded. They carry STABLE_TAG rather than
    SANDBOX_TAG precisely so they survive, and counting them would put a
    permanent floor under a number that should read zero on an untouched
    sandbox. Counting by tag rather than naming them here means the two sets
    cannot drift.
    """
    from evennia.objects.objects import DefaultRoom
    from evennia.utils.search import search_tag
    from world.sandbox.building_seed import TAG as BUILDING_TAG

    # Imported lazily, and from the seeder rather than re-declared, so the tags
    # this counts against cannot drift from the tags the purge acts on.
    from world.sandbox.management.commands.seed_sandbox import (
        SANDBOX_TAG,
        SANDBOX_TAG_CATEGORY,
        STABLE_TAG,
    )

    known = set()
    for tag in (SANDBOX_TAG, STABLE_TAG, BUILDING_TAG):
        known |= {obj.id for obj in search_tag(tag, category=SANDBOX_TAG_CATEGORY)}
    return [room for room in DefaultRoom.objects.all_family() if room.id not in known]


class CmdSandbox(StrictSwitchMixin, MuxCommand):
    """
    Sandbox controls: promote yourself, and rebuild the world.

    Usage:
        +sandbox                  - Status, and what each level unlocks
        +sandbox/builder on       - Grant yourself the Builder permission
        +sandbox/builder off      - Drop it again
        +sandbox/notices          - Opt in your own account and character to examples
        +sandbox/notice-confirm <offer> - Confirm a simulated offer
        +sandbox/notice-decline <offer> - Decline a simulated offer
        +sandbox/reset            - (Admin) Rebuild the seeded world
        +sandbox/transplant       - (Builder) Preview the two-floor draft on the world map

    Builder is a single switch for the whole game: every installed system
    gates its staff side on perm(Builder). Turning it on opens map and region
    editing, the lore approval queue, the job queue, board administration,
    plot arcs, scene management and XP awards - and closes the player-side
    view of those same systems, which is the half worth looking at first.

    With Builder on you can grow the map with no map command at all: `@dig
    north=Some Room` places the new room automatically. The exit's key or one
    of its aliases has to be a compass direction for that to fire, so `@dig
    gate=Some Room` digs the room but leaves it off the map. The `nexus` exit
    off the Sandbox Plaza is there to show exactly that.
    """

    switch_options = (
        "builder",
        "reset",
        "transplant",
        "notices",
        "notice-confirm",
        "notice-decline",
    )
    key = "+sandbox"
    aliases = []  # noqa: RUF012
    help_category = "Sandbox"
    locks = "cmd:all()"

    def func(self):
        if not self.switches:
            self._do_status()
            return

        switch = self.switches[0].lower()
        if switch in {"notices", "notice-confirm", "notice-decline"}:
            from django.apps import apps

            if not apps.is_installed("evennia_notices"):
                self.msg("The example inbox is unavailable.")
                return
            from world.sandbox.notices_seed import (
                emit_calendar_demo_notices,
                emit_demo_notices,
                emit_lore_demo_notices,
                emit_moderation_demo_notices,
                emit_plot_demo_notice,
                emit_social_demo_notice,
                emit_topic_demo,
                resolve_demo_offer,
            )

            from evennia_notices.context import from_command

            try:
                context = from_command(self.caller, self.session)
                if switch == "notices":
                    emit_demo_notices(context.account, context.character)
                    emit_calendar_demo_notices(context.account, context.character)
                    emit_lore_demo_notices(context.account, context.character)
                    emit_moderation_demo_notices(context.account, context.character)
                    emit_plot_demo_notice(
                        context.account, context.character, session=context.session
                    )
                    emit_social_demo_notice(
                        context.account, context.character, session=context.session
                    )
                    if context.character is not None:
                        emit_topic_demo(context.account, context.character)
                    self.msg(
                        "Example notices ready. Use +notices. Moderation examples belong to your account across characters. Social examples use page/last. Plot examples use +thread. Lore examples use +lore/read; Calendar examples use +rsvp; simulated offers use +sandbox/notice-confirm or /notice-decline."
                    )
                else:
                    state = resolve_demo_offer(
                        context.account,
                        context.character,
                        self.args.strip(),
                        switch == "notice-confirm",
                    )
                    self.msg(f"Simulated offer {state}.")
            except ValueError as exc:
                self.msg(str(exc))
        elif switch == "builder":
            self._do_builder()
        elif switch == "transplant":
            self._do_transplant()
        elif switch == "reset":
            self._do_reset()
        else:
            self.caller.msg(f"|rUnknown switch: /{switch}|n")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _permission_targets(self):
        """The objects a self-promotion has to write to.

        Both the account and the puppet, because Evennia's perm() lockfunc
        reads them differently: unquelled it uses the account's hierarchy
        position and ignores the puppet's entirely, but under `quell` it takes
        the *minimum* of the two. Writing only the account would leave the
        toggle inert for a quelled session - and quelling is the only way the
        superuser running this sandbox can see the player side at all, since a
        superuser otherwise bypasses every lock outright.
        """
        account = getattr(self.caller, "account", None)
        return [obj for obj in (account, self.caller) if obj is not None]

    def _has_builder(self):
        """True if the Builder permission is actually set on this account.

        Not a lock check: perm(Builder) also answers yes for an Admin, a
        Developer, or a superuser bypass, and this reports the state of the
        toggle rather than the outcome of a lock.
        """
        account = getattr(self.caller, "account", None)
        if account is None:
            return False
        return BUILDER_PERM.lower() in [perm.lower() for perm in account.permissions.all()]

    # ------------------------------------------------------------------
    # Switches
    # ------------------------------------------------------------------

    def _do_status(self):
        account = getattr(self.caller, "account", None)
        strays = len(_stray_rooms())

        state = "|gON|n" if self._has_builder() else "|xoff|n"
        lines = [
            "|wSandbox controls|n",
            f"  Builder mode: {state}   (|w+sandbox/builder on|n / |woff|n)",
        ]

        if account is not None and account.is_superuser:
            lines.append(
                "  |ySuperuser: you bypass every lock.|n Turning Builder off will not show"
            )
            lines.append(
                "  you the player experience - type |wquell|n first, |wunquell|n to restore."
            )

        lines += [
            "",
            "Builder opens the staff half of every system at once: map and region",
            "editing, the lore approval queue, the job queue, board administration,",
            "plot arcs, scene management, XP awards. It also closes the player-side view",
            "of those same systems, so it is worth looking around before switching it on.",
            "",
            "|yKnown wart, not a bug:|n only |w+jobs|n, |w+discuss|n and |w+rptracker|n hide",
            "themselves from non-staff. Every other system lists its staff switches in",
            "|whelp|n for everyone and refuses them at execution.",
            "",
            "|w+sandbox/reset|n rebuilds the seeded world. Accounts, characters, and",
            "anything you dug yourself are left alone.",
            f"  Rooms made by hand, which a reset will not remove: |w{strays}|n",
        ]

        self.caller.msg("\n".join(lines))

    def _do_builder(self):
        arg = self.args.strip().lower()
        if arg not in ("on", "off"):
            self.caller.msg("|rUsage: +sandbox/builder on|n |ror|n |r+sandbox/builder off|n")
            return

        targets = self._permission_targets()
        if not targets:
            self.caller.msg("|rNo account is puppeting this object; nothing to promote.|n")
            return

        if arg == "on":
            for obj in targets:
                obj.permissions.add(BUILDER_PERM)
            self.caller.msg(
                "|gBuilder mode on.|n Try |w+map/check|n, |w+region/create|n, |w+jobs|n, or"
                " |w@dig north=A New Room|n to watch the map grow on its own."
            )
            return

        for obj in targets:
            obj.permissions.remove(BUILDER_PERM)
        self.caller.msg("|xBuilder mode off.|n You are back to the player view of every system.")
        if self.caller.locks.check_lockstring(self.caller, f"perm({BUILDER_PERM})"):
            # Dropping Builder cannot demote someone who outranks it, and a
            # superuser is not gated at all. Say so rather than let the toggle
            # look broken.
            self.caller.msg(
                "|yNote: you still pass perm(Builder) - through a higher permission"
                " (Admin, Developer) or through superuser bypass.|n"
            )

    def _do_reset(self):
        caller = self.caller
        if not caller.locks.check_lockstring(caller, RESET_LOCK):
            caller.msg(
                "|rOnly the sandbox's staff can reset the world.|n A reset deletes every"
                " seeded room, including one someone may be standing in, so it is held"
                " above the Builder permission |w+sandbox/builder|n hands out."
            )
            return

        from django.core.management import call_command

        caller.msg("Rebuilding the seeded world...")
        try:
            # In-process rather than a server restart: the seeder is content-only,
            # so accounts and characters ride through it untouched. verbosity=0
            # silences its stdout report, which would otherwise land in the server
            # log where the person who typed this cannot see it.
            call_command("seed_sandbox", verbosity=0)
        except Exception as err:
            logger.log_trace()
            caller.msg(f"|rReset failed: {err}|n Nothing further was changed.")
            return

        strays = len(_stray_rooms())
        caller.msg(
            "|gThe seeded world is rebuilt.|n Accounts and characters were not touched."
            " Anyone standing in a purged room was sent home to the Sandbox Plaza."
        )
        caller.msg(f"Rooms made by hand, left untouched by the purge: |w{strays}|n")

    def _do_transplant(self):
        """Read-only demo of the service future build checks will consume."""
        from evennia.objects.models import ObjectDB
        from world.sandbox import content

        from evennia_maps.transplant import plan_transplant

        if not self.caller.locks.check_lockstring(self.caller, "perm(Builder)"):
            self.caller.msg("Builder permission is required to preview the seeded draft.")
            return
        rooms = [ObjectDB.objects.get(db_key=name) for name in content.PRIVATE_PREVIEW_ROOMS]
        anchor = ObjectDB.objects.get(db_key=content.IC_ROOMS_BY_SLUG[content.MAP_ORIGIN_SLUG].name)
        plan = plan_transplant(
            rooms, entry_room=rooms[0], anchor_room=anchor, direction_name="northwest"
        )
        lines = ["Transplant preview (no changes saved):"]
        lines.extend(
            f"  {move.room.key}: {move.plane.name} ({move.x}, {move.y})" for move in plan.moves
        )
        lines.extend(f"  Blocked: {conflict}" for conflict in plan.conflicts)
        lines.extend(
            f"  Unconnected neighbors: #{a.room_id} beside #{a.neighbor_room_id}"
            for a in plan.adjacency
        )
        self.caller.msg("\n".join(lines))
