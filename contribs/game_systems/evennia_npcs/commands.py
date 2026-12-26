# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Blueprint management and explicit, attributed NPC portrayal."""

import json
from functools import lru_cache

from django.apps import apps
from evennia import CmdSet
from evennia.commands.default.account import CmdIC
from evennia.commands.default.general import CmdPose as DefaultPose
from evennia.commands.default.general import CmdSay as DefaultSay
from evennia.commands.default.muxcommand import MuxCommand

from evennia_links import room_lines
from evennia_links.command_syntax import StrictSwitchMixin

from . import services as svc
from .models import NPCBlueprint


class CmdNPC(StrictSwitchMixin, MuxCommand):
    """Create, share and play NPCs. Names refer to blueprints, object #ids to spawns.

    Usage:
      +npc [name|#blueprint]
      +npc/search <text>
      +npc/create <name>=template|unique
      +npc/desc <name>=<description>
      +npc/short <name>=<short description>
      +npc/stat <name>/<stat>=<rating>
      +npc/abilities <name>=<stable identifier>,...
      +npc/archive <name>              +npc/restore <name>
      +npc/spawn <name>                +npc/despawn <object #id>
      +npc/puppet <object #id>          +npc/unpuppet
      +npc/fullpuppet <object #id>      +npc/unfullpuppet
      +npc/permit <name>=<character>    +npc/revoke <name>=<character>
      +npc/transfer <name>=<character>
      +npc/request <name>=<reason>     +npc/requests
      +npc/approve <request #id>       +npc/deny <request #id>
      +npc/history <name>
      +npc/plot <name>=<plot #id>       +npc/unplot <name>=<plot #id>
      +npc/profile <name>/<field>=<value> (separately revealed)

    Templates are open to play; unique NPCs need owner permission and can
    only appear once. Virtual portrayal redirects pose, say, emit, semipose
    and +test while keeping you on your character. Installed combat, Party
    and Boss Check commands follow the same puppet state. Movement or revocation
    ends it. Full puppeting requires a host opt-in. All NPC portrayal names
    the responsible player. /unpuppet and /despawn work while frozen/hidden.
    """

    key = "+npc"
    aliases = ["+npcs"]  # noqa: RUF012
    help_category = "NPCs"
    locks = "cmd:all()"

    switch_options = (
        "search",
        "create",
        "desc",
        "short",
        "stat",
        "abilities",
        "archive",
        "restore",
        "spawn",
        "despawn",
        "puppet",
        "unpuppet",
        "fullpuppet",
        "unfullpuppet",
        "permit",
        "revoke",
        "transfer",
        "request",
        "requests",
        "approve",
        "deny",
        "history",
        "plot",
        "unplot",
        "profile",
    )

    def func(self):
        try:
            self.execute()
        except svc.NPCError as exc:
            self.msg(str(exc))

    def execute(self):
        actor = self.caller
        if len(self.switches) > 1:
            raise svc.NPCError("Use one NPC switch at a time.")
        switch = self.switches[0].lower() if self.switches else ""
        if switch == "unfullpuppet":
            svc.return_from_full(actor, self.session)
            return
        svc.require(actor, cleanup=switch in {"unpuppet", "despawn"})
        if switch == "unpuppet":
            svc.release(actor)
            self.msg("NPC portrayal released.")
            return
        if switch in {"puppet", "fullpuppet", "despawn"}:
            record = svc.find_spawn(actor, self.args, cleanup=switch == "despawn")
            if switch == "despawn":
                svc.despawn(actor, record)
                self.msg("NPC despawned; its history is retained.")
            elif switch == "fullpuppet":
                svc.full_puppet(actor, record, self.session)
            else:
                npc = svc.control(actor, record)
                self.msg(f"Now portraying {svc.attribution(npc)}. Use +npc/unpuppet to stop.")
            return
        if switch in {"approve", "deny"}:
            request = svc.resolve_request(actor, self.args, approved=switch == "approve")
            self.msg(f"Request #{request.pk}: {request.status}.")
            return
        if switch == "requests":
            requests = svc.pending_requests()
            if not svc.is_staff(actor):
                requests = requests.filter(
                    blueprint__permissions__holder=actor, blueprint__permissions__level="owner"
                )
            lines = [
                f"#{r.pk}: {r.blueprint.name}, requested by {r.requester_name}: {r.reason}"
                for r in requests[:50]
            ]
            total = requests.count()
            if total > len(lines):
                lines.append(f"Showing {len(lines)} of {total}.")
            self.msg("\n".join(lines) or "No pending NPC requests.")
            return
        if switch == "create":
            blueprint = svc.create_blueprint(actor, self.lhs, self.rhs or "unique")
            self.msg(f"Created NPC blueprint #{blueprint.pk}: {blueprint.name} ({blueprint.kind}).")
            return
        if switch == "search" or (not switch and not self.args):
            query = NPCBlueprint.objects.filter(archived=False)
            if switch:
                query = query.filter(name__icontains=self.args.strip())
            self.msg(
                "\n".join(
                    f"#{b.pk}: {b.name} ({b.kind}){' [playable]' if svc.can_play(actor, b) else ''}"
                    for b in query[:50]
                )
                or "No NPC blueprints found."
            )
            return
        if switch in {"stat", "profile"}:
            name, sep, field = self.lhs.partition("/")
            if not sep or not name.strip() or not field.strip() or "/" in field or self.rhs is None:
                raise svc.NPCError(
                    f"Usage: +npc/{switch} <name>/<{'stat' if switch == 'stat' else 'field'}>=<value>"
                )
            blueprint = svc.find_blueprint(name.strip())
            if switch == "stat":
                svc.edit_stat(actor, blueprint, field.strip(), self.rhs.strip())
                self.msg("NPC blueprint updated.")
            else:
                svc.edit_profile_field(actor, blueprint, field.strip(), self.rhs.strip())
                self.msg("NPC combat profile saved. Combat actions require a combat provider.")
            return
        blueprint = svc.find_blueprint(self.lhs)
        if not switch:
            self.msg(
                f"#{blueprint.pk}: {blueprint.name} ({blueprint.kind}){' [archived]' if blueprint.archived else ''}\n{blueprint.description}\nStats: {json.dumps(blueprint.stat_block, sort_keys=True)}\nAbilities: {', '.join(blueprint.abilities) or 'none'}"
            )
        elif switch == "spawn":
            record = svc.spawn(actor, blueprint)
            self.msg(
                f"Spawned {blueprint.name}: object #{record.spawned_object_id}. Use +npc/puppet #{record.spawned_object_id}."
            )
        elif switch in {"desc", "short", "abilities"}:
            value = self.rhs or ""
            if switch == "abilities":
                value = [part.strip() for part in value.split(",") if part.strip()]
            field = {
                "desc": "description",
                "short": "short_desc",
                "abilities": "abilities",
            }[switch]
            svc.edit_blueprint(actor, blueprint, **{field: value})
            self.msg("NPC blueprint updated.")
        elif switch in {"archive", "restore"}:
            svc.archive(actor, blueprint, archived=switch == "archive")
            self.msg(f"NPC {'archived' if switch == 'archive' else 'restored'}.")
        elif switch in {"permit", "revoke", "transfer"}:
            if not self.rhs:
                raise svc.NPCError("Supply a character after =.")
            holder = actor.search(self.rhs, global_search=True)
            if holder:
                if switch == "transfer":
                    svc.transfer(actor, blueprint, holder)
                else:
                    svc.permit(actor, blueprint, holder, revoke=switch == "revoke")
                self.msg("NPC permissions updated.")
        elif switch == "request":
            request = svc.request_permission(actor, blueprint, self.rhs or "")
            self.msg(f"Request #{request.pk}: {request.status}.")
        elif switch == "history":
            self.msg("\n".join(svc.history(actor, blueprint)) or "No appearances yet.")
        elif switch in {"plot", "unplot"}:
            thread = svc.link_plot(actor, blueprint, self.rhs or "", unlink=switch == "unplot")
            self.msg(
                f"NPC {'unlinked from' if switch == 'unplot' else 'linked to'} plot #{thread.plot_number}."
            )
        else:
            raise svc.NPCError("Unknown NPC switch. See help +npc.")


class PortrayalMixin(StrictSwitchMixin):
    """Apply only to explicitly supported commands, never arbitrary execution."""

    npc_pose_type = "pose"

    def func(self):
        try:
            npc, _ = svc.controlled(self.caller, self.session)
            if npc is None:
                from evennia_links.communication import denial

                blocked = denial(self.caller, "room")
                if blocked:
                    raise svc.NPCError(blocked)
                if not callable(getattr(self.caller, "record_pose", None)):
                    if self.npc_pose_type == "pose":
                        return DefaultPose.func(self)
                    if self.npc_pose_type in {"semipose", "emit"}:
                        if self.caller.location and self.args:
                            body = (
                                f"{self.caller.key}{self.args}"
                                if self.npc_pose_type == "semipose"
                                else self.args
                            )
                            self.caller.location.msg_contents(
                                (body, {"type": "pose"}), from_obj=self.caller
                            )
                        return
                return super().func()
            svc.portray(
                self.caller,
                self.args.strip(),
                pose_type=self.npc_pose_type,
                session=self.session,
            )
        except svc.NPCError as exc:
            self.msg(str(exc))


if apps.is_installed("evennia_posing"):
    from evennia_posing.commands import CmdEmit as BaseEmit
    from evennia_posing.commands import CmdPlace as BasePlace
    from evennia_posing.commands import CmdPlaces as BasePlaces
    from evennia_posing.commands import CmdPose as BasePose
    from evennia_posing.commands import CmdSemipose as BaseSemipose
    from evennia_posing.commands import CmdTableTalk as BaseTableTalk
else:
    BasePose = DefaultPose
    BasePlace = BasePlaces = BaseTableTalk = None

    class BaseEmit(StrictSwitchMixin, MuxCommand):
        key = "emit"

        def func(self):
            if self.caller.location and self.args:
                self.caller.location.msg_contents(
                    (self.args, {"type": "pose"}), from_obj=self.caller
                )

    class BaseSemipose(BaseEmit):
        key = "semipose"
        aliases = [";"]  # noqa: RUF012

        def func(self):
            if self.caller.location and self.args:
                self.caller.location.msg_contents(
                    (f"{self.caller.key}{self.args}", {"type": "pose"}), from_obj=self.caller
                )


class CmdNPCPose(PortrayalMixin, BasePose):
    pass


class CmdNPCSay(PortrayalMixin, DefaultSay):
    npc_pose_type = "say"


class CmdNPCEmit(PortrayalMixin, BaseEmit):
    npc_pose_type = "emit"


class CmdNPCSemipose(PortrayalMixin, BaseSemipose):
    npc_pose_type = "semipose"


if BasePlace is not None:
    from evennia_posing.places import PlaceError as PlacesError

    class CmdNPCPlaces(BasePlaces):
        # Both the controller and the NPC must be able to see the room.
        __doc__ = BasePlaces.__doc__  # Players read this as the command's help.

        def func(self):
            try:
                npc, controller = svc.controlled(self.caller, self.session)
                if npc is None:
                    return super().func()
                binding_actor = npc if self.session and self.session.puppet == npc else controller
                with svc.reserve_place_binding(binding_actor, self.session) as binding:
                    if binding is None or binding.npc.pk != npc.pk:
                        raise svc.NPCError("The NPC portrayal binding changed.")
                    room = npc.location
                    if (
                        not room
                        or not room.access(controller, "view")
                        or not room.access(npc, "view")
                    ):
                        raise svc.NPCError("The NPC cannot see Places in this room.")
                    from evennia_posing.places import format_places

                    self.msg(format_places(room, controller, detail=True))
            except (svc.NPCError, PlacesError) as exc:
                self.msg(str(exc))

    class CmdNPCPlace(BasePlace):
        # Joining and leaving go through the exact NPC binding.
        __doc__ = BasePlace.__doc__  # Players read this as the command's help.

        def func(self):
            try:
                npc, controller = svc.controlled(self.caller, self.session)
                if npc is None:
                    return super().func()
                switch = self.switches[0].lower() if self.switches else ""
                if switch not in {"join", "leave"}:
                    raise svc.NPCError(
                        "NPCs may join or leave Places; release portrayal to manage them."
                    )
                binding_actor = npc if self.session and self.session.puppet == npc else controller
                with svc.reserve_place_binding(binding_actor, self.session) as binding:
                    if binding is None or binding.npc.pk != npc.pk:
                        raise svc.NPCError("The NPC portrayal binding changed.")
                    room = npc.location
                    if (
                        not room
                        or not room.access(controller, "view")
                        or not room.access(npc, "view")
                    ):
                        raise svc.NPCError("The NPC cannot see Places in this room.")
                    from evennia_links.rooms import active_scene_reference

                    scene_id = active_scene_reference(room)
                    if scene_id:
                        from .integrations import require_scene_access

                        require_scene_access(npc, controller, scene_id=scene_id)
                    from evennia_posing import places as place_services

                    if switch == "join":
                        if not self.args.strip():
                            raise svc.NPCError("Usage: +place/join <place>")
                        seat = place_services.join_place(
                            npc,
                            room,
                            self.args,
                            virtual_controller=controller if binding.mode == "virtual" else None,
                            portrayal_epoch=binding.epoch,
                            _responsible_controller_id=controller.pk,
                        )
                        self.msg(f"{binding.attribution} joins {seat.place.name}.")
                    else:
                        if self.args.strip():
                            raise svc.NPCError("Usage: +place/leave")
                        left = place_services.leave_place(
                            npc, room, _responsible_controller_id=controller.pk
                        )
                        self.msg(
                            f"{binding.attribution} leaves its place."
                            if left
                            else f"{binding.attribution} isn't at a place."
                        )
            except (svc.NPCError, PlacesError) as exc:
                self.msg(str(exc))

    class CmdNPCTableTalk(BaseTableTalk):
        # The NPC speaks only for its exact controlling session.
        __doc__ = BaseTableTalk.__doc__  # Players read this as the command's help.

        def func(self):
            try:
                npc, controller = svc.controlled(self.caller, self.session)
                if npc is None:
                    return super().func()
                text = self.args.strip()
                if not text:
                    raise svc.NPCError("Usage: tt <message> or tt :<pose>")
                pose = text.startswith(":")
                body = text[1:].strip() if pose else text
                if not body:
                    raise svc.NPCError("Usage: tt <message> or tt :<pose>")
                from evennia_posing.places import table_talk

                return table_talk(
                    npc,
                    body,
                    pose=pose,
                    responsible=controller,
                    session=self.session,
                    responsible_controller_id=controller.pk,
                )
            except (svc.NPCError, PlacesError) as exc:
                self.msg(str(exc))


@lru_cache(maxsize=1)
def contest_command():
    """Called only with the optional contest app installed."""
    from evennia_rp_contest.commands import CmdTest

    class CmdNPCTest(CmdTest):
        def func(self):
            player, about = self.caller, ()
            try:
                npc, _ = svc.controlled(player, self.session)
                if npc is not None:
                    if self.switches:
                        raise svc.NPCError("Release NPC portrayal to manage or review challenges.")
                    from .integrations import require_scene_access

                    require_scene_access(npc, svc.record_for(npc).controller)
                    svc.note_activity(npc, svc.record_for(npc).controller)
                    npc.ndb.npc_feedback_actor = player
                    self.caller, about = npc, (player,)
                with room_lines.marked(about=about):
                    return super().func()
            except svc.NPCError as exc:
                self.msg(str(exc))
            finally:
                if self.caller != player:
                    self.caller.ndb.npc_feedback_actor = None
                self.caller = player

        def msg(self, text=None, **kwargs):
            caller = self.caller
            if caller.tags.has("npc", category="npc_system"):
                record = svc.record_for(caller)
                if record and record.controller and not caller.account:
                    return record.controller.msg(text, **kwargs)
            return super().msg(text, **kwargs)

    return CmdNPCTest


@lru_cache(maxsize=1)
def challenge_command():
    """Keep challenge management on the player side of virtual portrayal."""
    from evennia_rp_contest.commands import CmdChallenge

    class CmdNPCChallenge(CmdChallenge):
        def func(self):
            try:
                npc, _ = svc.controlled(self.caller, self.session)
                if npc is not None:
                    raise svc.NPCError("Release NPC portrayal to manage or review challenges.")
                return super().func()
            except svc.NPCError as exc:
                self.msg(str(exc))

    return CmdNPCChallenge


class NPCCmdSet(CmdSet):
    key = "NPCCmdSet"

    def at_cmdset_creation(self):
        self.add(CmdNPC)
        self.add(CmdNPCPose)
        self.add(CmdNPCSay)
        self.add(CmdNPCEmit)
        self.add(CmdNPCSemipose)
        if BasePlace is not None:
            self.add(CmdNPCPlaces())
            self.add(CmdNPCPlace())
            self.add(CmdNPCTableTalk())
        self.add(CmdNPCIC)
        if apps.is_installed("evennia_rp_contest"):
            self.add(contest_command())
            self.add(challenge_command())
            from evennia_rp_contest import commands as contest_commands

            opposed_command = getattr(contest_commands, "CmdContest", None)
            if opposed_command is not None:
                self.add(opposed_command())


class CmdNPCIC(StrictSwitchMixin, CmdIC):
    """Preserve the login character when an NPC puppet attempt is refused.

    Evennia's stock CmdIC stores its target as _last_puppet even when
    account.puppet_object() refused and returned without switching.
    """

    def func(self):
        account = self.caller
        previous = account.db._last_puppet
        try:
            return super().func()
        finally:
            puppet = self.session.puppet if self.session else None
            if puppet and not puppet.tags.has("npc", category="npc_system"):
                account.db._last_puppet = puppet
            else:
                last = account.db._last_puppet
                if last and last.tags.has("npc", category="npc_system"):
                    account.db._last_puppet = (
                        previous
                        if previous and not previous.tags.has("npc", category="npc_system")
                        else None
                    )


class NPCAccountCmdSet(CmdSet):
    key = "NPCAccountCmdSet"

    def at_cmdset_creation(self):
        self.add(CmdNPCIC)


class NPCFullCmdSet(NPCCmdSet):
    """An immersive NPC has portrayal commands, never PC economy/build commands."""

    key = "NPCFullCmdSet"

    def at_cmdset_creation(self):
        from evennia.commands.default.general import CmdInventory, CmdLook
        from evennia.commands.default.help import CmdHelp

        super().at_cmdset_creation()
        self.add(CmdLook)
        self.add(CmdInventory)
        self.add(CmdHelp)
        if apps.is_installed("evennia_rp_combat"):
            from evennia_rp_combat.commands import CombatCmdSet

            self.add(CombatCmdSet)
        if apps.is_installed("evennia_rp_party"):
            from evennia_rp_party.commands import PartyCmdSet

            self.add(PartyCmdSet)
