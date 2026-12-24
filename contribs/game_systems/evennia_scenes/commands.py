# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Scene lifecycle and log management commands for evennia_scenes.

Provides CmdScene (+scene) and CmdLog (+log). Add both to your
CharacterCmdSet::

    from evennia_scenes.commands import CmdScene, CmdLog

Settings:
    SCENES_STAFF_LOCK — lock string for staff operations (default
        "cmd:perm(Builder)").
    SITE_URL          — optional absolute URL base for web links (e.g.
        "https://mygame.com"). When absent, relative URLs are emitted
        (suitable for the webclient; MXP telnet clients need the full URL).
"""

from django.conf import settings
from evennia.commands.default.muxcommand import MuxCommand
from evennia.utils.eveditor import EvEditor

from evennia_links import EditingMixin
from evennia_links.command_syntax import StrictSwitchMixin
from evennia_scenes.models import LogEntry, LogEntryVersion, Scene, SceneParticipant
from evennia_scenes.permissions import can_view_scene, is_scene_staff, visible_scenes
from evennia_scenes.signals import scene_closed, scene_opened

# How many log entries to show per page in +log.
LOG_ENTRIES_PER_PAGE = 20

try:
    from evennia_accessibility import uses_screenreader
except ImportError:

    def uses_screenreader(_):
        return False


def _is_staff(character):
    """Check if character has staff permissions via SCENES_STAFF_LOCK setting.

    Kept for the partners that import it; the rule lives in
    ``permissions.is_scene_staff``.
    """
    return is_scene_staff(character)


def _can_read_scene(character, scene):
    """In-game read rule: can_view_scene plus staff's by-number access to archived scenes."""
    return can_view_scene(scene, character.pk, staff=_is_staff(character), staff_sees_archived=True)


def _find_readable_scene(caller, lookup, missing_msg):
    """Resolve a scene for an in-game reader, or message the caller and return None.

    Missing, and archived for a non-staff caller, give the same *missing_msg*
    (archived scenes don't exist for players, as on the web). A scene the
    caller may not read gives "That scene is private."
    """
    scene = Scene.all_objects.filter(**lookup).first()
    if scene is None or (scene.is_archived and not _is_staff(caller)):
        caller.msg(missing_msg)
        return None
    if not _can_read_scene(caller, scene):
        caller.msg("That scene is private.")
        return None
    return scene


def _find_readable_entry(caller, entry_ref, *, include_deleted):
    """Resolve a log entry whose scene the caller may read, else None.

    A hidden entry and a missing one get the identical message, so entry ids
    can't be probed for existence. *entry_ref* is the caller's digit string.
    """
    entries = LogEntry.objects.select_related("scene")
    if not include_deleted:
        entries = entries.filter(is_deleted=False)
    entry = entries.filter(pk=int(entry_ref)).first()
    if entry is None or not _can_read_scene(caller, entry.scene):
        caller.msg(f"No log entry found with ID #{entry_ref}.")
        return None
    return entry


def _is_scene_owner(character, scene):
    """Check if the character created the scene or is staff."""
    return scene.creator == character or _is_staff(character)


def _may_edit_description(character, scene):
    """+scene/desc's rule: a scene owner who can still read the scene."""
    return _is_scene_owner(character, scene) and _can_read_scene(character, scene)


def _may_edit_entry(character, entry):
    """+log/edit's rule: the author or staff, on a live entry in a readable, unarchived scene.

    The editor asks this again when a reload restores it and before each save,
    so a scene that turned private meanwhile shows and saves nothing.
    """
    scene = entry.scene
    return (
        not entry.is_deleted
        and not scene.is_archived
        and _can_read_scene(character, scene)
        and (entry.author == character or _is_staff(character))
    )


def _scene_web_path(pk):
    """Return a relative or absolute URL for a scene's web page.

    Uses SITE_URL if set (for MXP telnet clients); falls back to a
    relative path suitable for the webclient.
    """
    base = getattr(settings, "SITE_URL", "").rstrip("/")
    return f"{base}/scenes/{pk}/"


# ---------------------------------------------------------------------------
# +scene/desc EvEditor callbacks
# ---------------------------------------------------------------------------


def _desc_scene(caller, ctx):
    """Return the scene the description editor edits, or None after saying why not.

    Access is checked again because the editor is persistent: a reload
    restores it through ``_desc_load``, and a save can come much later.
    """
    try:
        scene = Scene.all_objects.get(pk=ctx["scene_pk"])
    except Scene.DoesNotExist:
        caller.msg("|rError: the scene no longer exists.|n")
        return None
    if not _may_edit_description(caller, scene):
        caller.msg(
            "|rYou can no longer edit this scene's description, so it can't be saved. "
            "Use |w:q|r to close the editor.|n"
        )
        return None
    return scene


def _desc_load(caller):
    """Load the scene description into the editor."""
    ctx = caller.attributes.get("scenes_description_editor")
    if not ctx:
        return ""
    scene = _desc_scene(caller, ctx)
    return scene.description if scene else ""


def _desc_save(caller, buffer):
    """Save the editor buffer to the scene description."""
    ctx = caller.attributes.get("scenes_description_editor")
    if not ctx:
        caller.msg("|rError: no scene editing context found.|n")
        return False
    scene = _desc_scene(caller, ctx)
    if scene is None:
        return False
    scene.description = buffer.strip()
    scene.save(update_fields=["description"])
    caller.msg("Scene description saved.")
    return True


def _desc_quit(caller):
    """Clean up the scene description editing context."""
    caller.attributes.remove("scenes_description_editor")
    caller.msg("Description editor closed.")


class CmdScene(StrictSwitchMixin, MuxCommand):
    """
    Manage scenes in the current room.

    Usage:
        +scene                              - View current scene or list recent
        +scene/open [<title>]               - Open a new scene in this room
        +scene/close                        - Close (pause) the active scene
        +scene/resume [<scene_number>]      - Resume a closed scene
        +scene/title <text>                 - Set or change the scene title
        +scene/desc [<scene_number>]        - Edit a scene's description (EvEditor);
                                              the active scene if no number
        +scene/privacy <public|pose-private|view-private>
                                            - Set scene privacy tier
        +scene/invite <character>           - Invite a character (gives a seat)
        +scene/uninvite <character>         - Withdraw an invite (creator or staff)
        +scene/join                         - Take a seat in the active scene
        +scene/leave                        - Leave the active scene
        +scene/info [<scene_number>]        - View scene details

    Privacy tiers:
        public       - Anyone can view on the web; anyone in the room gets a
                       seat by posing or with +scene/join.
        pose-private - Anyone can view on the web; only invited characters,
                       the creator and staff get a seat. Use +scene/invite
                       and +scene/uninvite.
        view-private - Only invited characters, the scene's creator and staff
                       can read it, and only they get a seat.

    Observers and seats:
        Entering a scene's room makes you an observer. In a public scene your
        first pose, say or emit, or +scene/join, gives you a seat: you're
        listed as a participant and your poses count. In a private scene only
        invited characters, the creator and staff have seats. Anyone else's
        poses still show in the room and are logged, but they stay observers,
        are warned each time, and the creator is told once. OOC never takes a
        seat or counts as a pose. Switching a scene to pose-private or
        view-private invites its participants (including any who used
        +scene/leave). Making a scene public again gives a seat to everyone
        who poses, and switching back to private invites them. Participant
        lists and counts show participants only.
        A scene observer isn't listed as a participant, and their poses don't
        count toward the scene. This is separate from +pot/obs, Posing's
        observe mode.

    Uninviting:
        Uninviting someone makes them an observer again. Their earlier poses
        stay in the log, but they lose their seat and aren't listed as a
        participant. In a view-private scene they can no longer read it.
        Uninvite works on anyone invited, even if they've left the room, and
        on a participant who was never invited. It works on the scene running
        in your room: to withdraw an invite to a paused scene, resume it in
        its room, uninvite, then close it.

    Scenes represent active RP sessions. Closed public and pose-private scenes
    appear automatically on the web log browser — no separate publish step is
    needed. Scenes can be paused (closed) and resumed multiple times.

    The recent list, +scene/info and +log only show scenes you can read.
    """

    switch_options = (
        "open",
        "close",
        "resume",
        "title",
        "desc",
        "privacy",
        "invite",
        "uninvite",
        "join",
        "leave",
        "info",
    )

    key = "+scene"
    aliases: list = []  # noqa: RUF012
    help_category = "Scenes"
    locks = "cmd:all()"

    def func(self):
        """Route to the appropriate switch handler."""
        caller = self.caller

        if not caller.location:
            caller.msg("You have no location.")
            return

        if not self.switches:
            self._show_status()
            return

        switch = self.switches[0].lower()
        handler = {
            "open": self._open,
            "close": self._close,
            "resume": self._resume,
            "title": self._title,
            "desc": self._desc,
            "privacy": self._privacy,
            "invite": self._invite,
            "uninvite": self._uninvite,
            "join": self._join,
            "leave": self._leave,
            "info": self._info,
        }.get(switch)

        if handler:
            handler()
        else:
            caller.msg(f"|rUnknown switch:|n /{switch}. See |whelp +scene|n for usage.")

    # --- Switch handlers ---------------------------------------------------

    def _show_status(self):
        """Show the current room's scene or list recent scenes."""
        caller = self.caller
        room = caller.location
        scene = self._get_active_scene()

        if scene:
            caller.msg(self._format_scene_brief(scene))
        else:
            # Filter in SQL before slicing, so a newer unreadable scene doesn't
            # crowd out older readable ones.
            recent = (
                visible_scenes(caller.pk, staff=_is_staff(caller))
                .filter(room=room)
                .order_by("-created_at", "-pk")[:3]
            )
            if recent:
                lines = ["|wRecent scenes in this room:|n"]
                for s in recent:
                    title = s.title or "Untitled"
                    lines.append(
                        f"  |lc+scene/info {s.scene_number}|lt#{s.scene_number}|le "
                        f"|lu{_scene_web_path(s.pk)}|lt[↗]|le "
                        f"{title} ({s.get_status_display()}) — "
                        f"{s.created_at.strftime('%Y-%m-%d')}"
                    )
                caller.msg("\n".join(lines))
            else:
                caller.msg("No active scene in this room. Use |w+scene/open|n to start one.")

    def _open(self):
        """Open a new scene in this room."""
        caller = self.caller
        room = caller.location

        # room_type is a game convention for IC/OOC room classification.
        room_type = getattr(room, "room_type", "ic") or "ic"
        if room_type != "ic":
            caller.msg("Scenes can only be opened in IC rooms.")
            return

        existing = self._get_active_scene()
        if existing:
            title = existing.title or "Untitled"
            caller.msg(
                f"This room already has an active scene: "
                f"|w{title}|n (#{existing.scene_number}). "
                f"Close it first with |w+scene/close|n."
            )
            return

        title = self.args.strip() if self.args else ""

        scene = Scene.objects.create(
            title=title,
            room=room,
            room_name=room.key,
            creator=caller,
            creator_name=caller.key,
        )
        room.active_scene_id = scene.pk

        SceneParticipant.objects.seat(scene, caller)

        LogEntry.create_entry(
            scene=scene,
            author=None,
            content=f"Scene opened by {caller.key}.",
            log_type="system",
        )

        scene_opened.send(sender=Scene, scene=scene, creator=caller)

        title_str = f' "{title}"' if title else ""
        room.msg_contents(
            f"|y{caller.key} has opened a scene{title_str}.|n "
            "Privacy: Public. This scene is readable on the web while it runs. "
            "Use +scene/privacy view-private to restrict viewing."
        )

    def _close(self):
        """Close (pause) the active scene."""
        caller = self.caller
        room = caller.location
        scene = self._get_active_scene()

        if not scene:
            caller.msg("There is no active scene in this room.")
            return

        if not _is_scene_owner(caller, scene):
            caller.msg("Only the scene creator or staff can close a scene.")
            return

        LogEntry.create_entry(
            scene=scene,
            author=None,
            content=f"Scene closed by {caller.key}.",
            log_type="system",
        )

        scene.close(closer=caller)
        room.active_scene_id = None

        scene.participants.filter(is_active=True).update(is_active=False)

        scene_closed.send(sender=Scene, scene=scene, closer=caller)

        room.msg_contents(f"|y{caller.key} has closed the scene.|n")

    def _resume(self):
        """Resume a closed scene."""
        caller = self.caller
        room = caller.location

        existing = self._get_active_scene()
        if existing:
            caller.msg(
                f"This room already has an active scene (#{existing.scene_number}). Close it first."
            )
            return

        if self.args and self.args.strip().isdigit():
            scene_number = int(self.args.strip())
            try:
                scene = Scene.objects.get(scene_number=scene_number, status=Scene.Status.CLOSED)
            except Scene.DoesNotExist:
                caller.msg(f"No closed scene found with number #{scene_number}.")
                return
        else:
            scene = (
                Scene.objects.filter(room=room, status=Scene.Status.CLOSED)
                .order_by("-ended_at")
                .first()
            )
            if not scene:
                caller.msg("No closed scenes found in this room to resume.")
                return

        if not _is_scene_owner(caller, scene):
            caller.msg("Only the scene creator or staff can resume a scene.")
            return

        scene.resume()
        room.active_scene_id = scene.pk

        # Re-activate participants who are currently in the room.
        # has_account is Evennia's standard check for player-controlled objects.
        chars_in_room = [obj for obj in room.contents if obj.has_account]
        for char in chars_in_room:
            SceneParticipant.objects.arrive(scene, char)

        LogEntry.create_entry(
            scene=scene,
            author=None,
            content=f"Scene resumed by {caller.key}.",
            log_type="system",
        )

        title = scene.title or "Untitled"
        room.msg_contents(f'|y{caller.key} has resumed scene "{title}" (#{scene.scene_number}).|n')

    def _title(self):
        """Set or change the scene title."""
        caller = self.caller
        scene = self._get_active_scene()

        if not scene:
            caller.msg("There is no active scene in this room.")
            return

        if not _is_scene_owner(caller, scene):
            caller.msg("Only the scene creator or staff can set the title.")
            return

        if not self.args or not self.args.strip():
            caller.msg("Usage: |w+scene/title <text>|n")
            return

        title = self.args.strip()
        scene.title = title
        scene.save(update_fields=["title"])

        caller.location.msg_contents(f"|yScene title set to:|n {title}")

    def _desc(self):
        """Edit the scene description via EvEditor."""
        caller = self.caller
        arg = self.args.strip() if self.args else ""

        # A number names the scene to edit, even in a room with a running one.
        if arg:
            if not arg.isdigit():
                caller.msg("Usage: |w+scene/desc [<scene_number>]|n")
                return
            scene_number = int(arg)
            scene = _find_readable_scene(
                caller,
                {"scene_number": scene_number},
                f"No scene found with number #{scene_number}.",
            )
            if scene is None:
                return
        else:
            scene = self._get_active_scene()
            if not scene:
                caller.msg("There is no active scene in this room.")
                return

        if not _is_scene_owner(caller, scene):
            caller.msg("Only the scene creator or staff can edit the description.")
            return

        if caller.attributes.get("scenes_description_editor"):
            caller.msg(
                "You already have a description editor open. "
                "Finish or quit it first (|w:q|n or |w:wq|n)."
            )
            return

        caller.attributes.add("scenes_description_editor", {"scene_pk": scene.pk})

        EvEditor(
            caller,
            loadfunc=_desc_load,
            savefunc=_desc_save,
            quitfunc=_desc_quit,
            key="scene_desc_editor",
            persistent=True,
        )

    def _privacy(self):
        """Set scene privacy."""
        from evennia_links.topics import topic_write

        with topic_write(Scene, self.caller):
            caller = self.caller
            scene = self._get_active_scene()

            if not scene:
                caller.msg("There is no active scene in this room.")
                return

            if not _is_scene_owner(caller, scene):
                caller.msg("Only the scene creator or staff can set privacy.")
                return

            PRIVACY_MAP = {
                "public": Scene.Privacy.PUBLIC,
                "pose-private": Scene.Privacy.POSE_PRIVATE,
                "pose": Scene.Privacy.POSE_PRIVATE,
                "view-private": Scene.Privacy.VIEW_PRIVATE,
                "private": Scene.Privacy.VIEW_PRIVATE,
            }
            arg = self.args.strip().lower() if self.args else ""
            privacy_value = PRIVACY_MAP.get(arg)
            if privacy_value is None:
                caller.msg("Usage: |w+scene/privacy <public|pose-private|view-private>|n")
                return

            scene.privacy = privacy_value
            scene.save(update_fields=["privacy"])
            invited = self._invite_participants(scene)

            visibility = (
                "Readable on the web while it runs."
                if Scene.is_web_readable(scene.privacy)
                else "Only invited participants, the scene's creator and staff can read it."
            )
            caller.location.msg_contents(
                f"|yScene privacy set to:|n {scene.get_privacy_display()}. {visibility}"
            )
            if invited:
                notice = f"Invited the scene's participants: {', '.join(invited)}."
                caller.msg(notice)
                creator = scene.creator
                if creator is not None and creator != caller:
                    sessions = creator.sessions.all()
                    if sessions:
                        creator.msg(notice, session=sessions)

    @staticmethod
    def _invite_participants(scene):
        """Invite the participants when the scene turns private; return their names.

        Participants who used +scene/leave are invited too (and stay left).
        The creator needs no invite and observers stay observers. Rows already
        invited are skipped, so switching again invites nobody new.
        """
        if scene.privacy == Scene.Privacy.PUBLIC:
            return []
        rows = (
            scene.participants.seated()
            .filter(is_invited=False)
            .exclude(character__isnull=True)
            .exclude(character_id=scene.creator_id)
            .select_related("character")
        )
        names = []
        for row in rows:
            # Re-checked on the locked row: a +scene/uninvite that lands after
            # this query demoted the row, and it stays an observer.
            invited, _change = SceneParticipant.objects.invite(
                scene, row.character, seated_only=True
            )
            if invited is not None and invited.is_invited:
                names.append(row.character_name)
        return names

    def _invite(self):
        """Invite a character to a non-public scene, giving them a seat."""
        from evennia_links.topics import topic_write

        with topic_write(Scene, self.caller):
            caller = self.caller
            scene = self._get_active_scene()

            if not scene:
                caller.msg("There is no active scene in this room.")
                return

            if not _is_scene_owner(caller, scene):
                caller.msg("Only the scene creator or staff can invite characters.")
                return

            if scene.privacy == Scene.Privacy.PUBLIC:
                caller.msg(
                    "This scene is public — anyone in the room gets a seat by posing. "
                    "Use |w+scene/privacy pose-private|n first if you want "
                    "to restrict seats to invited characters."
                )
                return

            target_name = self.args.strip() if self.args else ""
            if not target_name:
                caller.msg("Usage: |w+scene/invite <character>|n")
                return

            target = caller.search(target_name, quiet=True)
            if not target:
                caller.msg(f"Could not find a character named '{target_name}'.")
                return
            if isinstance(target, list):
                target = target[0]

            # An observer already here keeps their place and takes a seat; an
            # absent target gets an inactive, invited row.
            SceneParticipant.objects.invite(scene, target)

            title = scene.title or "Untitled"
            caller.msg(f'|g{target.key} is now invited to pose in "{title}".|n')
            if target.has_account:
                target.msg(
                    f"|g{caller.key} has invited you to pose in scene "
                    f'"{title}" (#{scene.scene_number}).|n'
                )

    def _uninvite(self):
        """Withdraw an invite (or a seat taken without one) in a non-public scene."""
        from evennia_links.topics import topic_write

        with topic_write(Scene, self.caller):
            caller = self.caller
            scene = self._get_active_scene()

            if not scene:
                caller.msg("There is no active scene in this room.")
                return

            if not _is_scene_owner(caller, scene):
                caller.msg("Only the scene creator or staff can uninvite characters.")
                return

            # Only public is refused: withdrawing access is the fail-closed
            # direction, so an unknown tier allows it.
            if scene.privacy == Scene.Privacy.PUBLIC:
                caller.msg("This scene is public, so there are no invites to withdraw.")
                return

            target_name = self.args.strip() if self.args else ""
            if not target_name:
                caller.msg("Usage: |w+scene/uninvite <character>|n")
                return

            target = self._uninvite_target(scene, target_name)
            if target is None:
                return

            if target == scene.creator:
                caller.msg(f"{target.key} opened this scene and doesn't need an invite to post.")
                return
            if is_scene_staff(target):
                caller.msg(f"{target.key} is staff and doesn't need an invite to post.")
                return

            row = SceneParticipant.objects.revoke(scene, target)
            if row is None:
                caller.msg(f"{target_name} isn't invited to this scene.")
                return

            title = scene.title or "Untitled"
            if row.had_invite:
                caller.msg(
                    f'{target.key} is no longer invited to "{title}" and is observing now. '
                    "Their earlier poses stay in the log."
                )
                notice = (
                    f"|y{caller.key} has withdrawn your invite to scene "
                    f'"{title}" (#{scene.scene_number}); you\'re observing now.|n'
                )
                if scene.privacy == Scene.Privacy.VIEW_PRIVATE:
                    notice += " You can no longer read it."
            else:
                caller.msg(
                    f'{target.key} is no longer a participant in "{title}" and is observing '
                    "now. Their earlier poses stay in the log."
                )
                notice = (
                    f"|y{caller.key} has removed you from the participants of scene "
                    f'"{title}" (#{scene.scene_number}); you\'re observing now.|n'
                )
            if target.has_account:
                target.msg(notice)

    def _uninvite_target(self, scene, target_name):
        """Resolve +scene/uninvite's target from the scene's rows, else None after saying why.

        Candidates are invited rows, participant rows without an invite, staff
        rows and the creator (so the refusal can name them). The room isn't
        searched, so an absent invitee can be uninvited. Search locks don't
        apply: the target is chosen from the scene, not from what the caller
        can see.
        """
        caller = self.caller
        candidates = {}
        if scene.creator is not None:
            candidates[scene.creator.pk] = scene.creator
        rows = scene.participants.exclude(character__isnull=True).select_related("character")
        for row in rows:
            if (
                row.is_invited
                or row.role == SceneParticipant.Role.PARTICIPANT
                or is_scene_staff(row.character)
            ):
                candidates.setdefault(row.character_id, row.character)
        found = caller.search(
            target_name, candidates=list(candidates.values()), quiet=True, use_locks=False
        )
        if found and not isinstance(found, list):
            found = [found]
        # A #dbref ignores the candidates, so keep only the scene's own.
        matches = []
        for obj in found or []:
            if obj.pk in candidates and obj not in matches:
                matches.append(obj)
        if not matches:
            caller.msg(f"{target_name} isn't invited to this scene.")
            return None
        if len(matches) > 1:
            names = ", ".join(obj.key for obj in matches)
            caller.msg(f"More than one invited character matches '{target_name}': {names}.")
            return None
        return matches[0]

    def _join(self):
        """Take a seat in the active scene."""
        caller = self.caller
        scene = self._get_active_scene()

        if not scene:
            caller.msg("There is no active scene in this room.")
            return

        # Public, creator, staff or invited; an unknown tier counts as invite-only.
        if not scene.has_seat(caller):
            caller.msg(
                "This scene is invite-only. Ask the scene creator "
                "for an invite via |w+scene/invite|n."
            )
            return

        # A seat that rests on the invite is taken only while the invite holds,
        # so an +scene/uninvite that lands meanwhile refuses it.
        participant, change = SceneParticipant.objects.seat(
            scene, caller, by_invite=not scene.has_standing_seat(caller)
        )
        if participant.role != SceneParticipant.Role.PARTICIPANT:
            caller.msg(
                "This scene is invite-only. Ask the scene creator "
                "for an invite via |w+scene/invite|n."
            )
            return

        if change in ("created", "seated"):
            caller.location.msg_contents(f"|y{caller.key} has joined the scene.|n")
        elif change == "rejoined":
            caller.location.msg_contents(f"|y{caller.key} has rejoined the scene.|n")
        else:
            caller.msg("You are already in this scene.")

    def _leave(self):
        """Leave the active scene."""
        caller = self.caller
        scene = self._get_active_scene()

        if not scene:
            caller.msg("There is no active scene in this room.")
            return

        try:
            participant = SceneParticipant.objects.get(scene=scene, character=caller)
        except SceneParticipant.DoesNotExist:
            caller.msg("You are not in this scene.")
            return

        if not participant.is_active:
            caller.msg("You have already left this scene.")
            return

        participant.leave()
        caller.location.msg_contents(f"|y{caller.key} has left the scene.|n")

    def _info(self):
        """Show scene details."""
        caller = self.caller

        if self.args and self.args.strip().isdigit():
            scene_number = int(self.args.strip())
            scene = _find_readable_scene(
                caller,
                {"scene_number": scene_number},
                f"No scene found with number #{scene_number}.",
            )
            if scene is None:
                return
        else:
            scene = self._get_active_scene()
            if not scene:
                caller.msg(
                    "No active scene. Use |w+scene/info <scene_number>|n to view a specific scene."
                )
                return
            if not _can_read_scene(caller, scene):
                caller.msg("That scene is private.")
                return

        caller.msg(self._format_scene_detail(scene))

    # --- Helpers -----------------------------------------------------------

    def _get_active_scene(self):
        """Get the active scene in the caller's room, or None."""
        room = self.caller.location
        scene_id = getattr(room, "active_scene_id", None)
        if not scene_id:
            return None
        try:
            return Scene.objects.get(
                pk=scene_id,
                status__in=(Scene.Status.OPEN, Scene.Status.ACTIVE),
            )
        except Scene.DoesNotExist:
            room.active_scene_id = None
            return None

    @staticmethod
    def _format_scene_brief(scene):
        """Format a brief scene status display."""
        title = scene.title or "Untitled"
        participant_count = scene.participants.seated().filter(is_active=True).count()
        entry_count = scene.log_entries.filter(is_deleted=False).count()
        return (
            f"|wActive Scene:|n {title} (#{scene.scene_number})\n"
            f"  Status: {scene.get_status_display()} | "
            f"Privacy: {scene.get_privacy_display()}\n"
            f"  Participants: {participant_count} | "
            f"Log entries: {entry_count}\n"
            f"  Use |w+scene/info|n for details, "
            f"|w+scene/close|n to pause."
        )

    @staticmethod
    def _format_scene_detail(scene):
        """Format a detailed scene info display."""
        title = scene.title or "Untitled"
        lines = [
            f"|wScene #{scene.scene_number}: {title}|n",
            f"  Status: {scene.get_status_display()} | Privacy: {scene.get_privacy_display()}",
            f"  Room: {scene.room_name}",
            f"  Creator: {scene.creator_name}",
            f"  Created: {scene.created_at.strftime('%Y-%m-%d %H:%M')}",
        ]
        if scene.description:
            lines.append(f"  Description: {scene.description}")
        if scene.started_at:
            lines.append(f"  Started: {scene.started_at.strftime('%Y-%m-%d %H:%M')}")
        if scene.ended_at:
            lines.append(f"  Ended: {scene.ended_at.strftime('%Y-%m-%d %H:%M')}")

        # Participants only: observers are never listed.
        participants = scene.participants.seated()
        if participants:
            lines.append("  |wParticipants:|n")
            for p in participants:
                status = "active" if p.is_active else "left"
                invited_tag = " |g[invited]|n" if p.is_invited else ""
                lines.append(
                    f"    {p.character_name}{invited_tag} — {p.pose_count} poses ({status})"
                )

        if scene.privacy != Scene.Privacy.PUBLIC:
            invited_absent = scene.participants.filter(
                is_invited=True, is_active=False, pose_count=0
            )
            if invited_absent.exists():
                names = ", ".join(p.character_name for p in invited_absent)
                lines.append(f"  |wInvited (not yet joined):|n {names}")

        entry_count = scene.log_entries.filter(is_deleted=False).count()
        lines.append(f"  Log entries: {entry_count}")

        if not scene.is_archived:
            lines.append(
                f"  |lc+log {scene.scene_number}|lt[View Log]|le"
                f"  |lu{_scene_web_path(scene.pk)}|lt[↗ web]|le"
            )

        return "\n".join(lines)


class CmdLog(StrictSwitchMixin, EditingMixin, MuxCommand):
    """
    View and edit scene logs.

    Usage:
        +log                          - List your recent scenes (ones you took part in and can read)
        +log <scene_number>           - View a scene's log
        +log <scene_number>=<page>    - View a specific page
        +log/edit <entry_id>          - Edit a log entry (your own)
        +log/history <entry_id>       - View edit history
        +log/rollback <entry_id>=<ver> - Rollback to version (staff)
        +log/diff <entry_id>=<ver>    - View diff against version
        +log/ic <scene_number>        - Show only IC entries
        +log/ooc <scene_number>       - Show only OOC entries
    """

    switch_options = ("edit", "history", "rollback", "diff", "ic", "ooc", "all")

    key = "+log"
    aliases: list = []  # noqa: RUF012
    help_category = "Scenes"
    locks = "cmd:all()"

    def func(self):
        """Route to the appropriate handler."""
        caller = self.caller

        if not self.switches:
            if not self.args:
                self._list_recent()
            else:
                self._view_log()
            return

        switch = self.switches[0].lower()

        if switch == "edit":
            self._edit()
        elif switch == "history":
            self._history()
        elif switch == "rollback":
            self._rollback()
        elif switch == "diff":
            self._diff()
        elif switch in ("ic", "ooc", "all"):
            self._view_log(filter_type=switch)
        else:
            caller.msg(f"|rUnknown switch:|n /{switch}. See |whelp +log|n for usage.")

    # --- Handlers ----------------------------------------------------------

    def _list_recent(self):
        """List the caller's recent scenes."""
        caller = self.caller
        readable = visible_scenes(caller.pk, staff=_is_staff(caller)).values("pk")
        participations = (
            SceneParticipant.objects.seated()
            .filter(character=caller, scene__in=readable)
            .select_related("scene")
            .order_by("-scene__created_at", "-scene__pk")[:10]
        )

        if not participations:
            caller.msg("You haven't participated in any scenes yet.")
            return

        lines = ["|wYour Recent Scenes:|n"]
        lines.append("-" * 60)
        for p in participations:
            s = p.scene
            title = s.title or "Untitled"
            entry_count = s.log_entries.filter(is_deleted=False).count()
            lines.append(
                f"  |lc+log {s.scene_number}|lt#{s.scene_number}|le "
                f"|lu{_scene_web_path(s.pk)}|lt[↗]|le "
                f"{title} ({s.get_status_display()}) — "
                f"{s.created_at.strftime('%Y-%m-%d')} — "
                f"{entry_count} entries, {p.pose_count} poses"
            )
        lines.append("-" * 60)
        caller.msg("\n".join(lines))

    def _view_log(self, filter_type=None):
        """View a scene's log entries."""
        caller = self.caller

        # lhs is the scene number; "=<page>", if given, is the rhs.
        args = self.lhs.strip() if self.lhs else ""

        if not args:
            scene_id = getattr(caller.location, "active_scene_id", None)
            if not scene_id:
                caller.msg("Usage: |w+log <scene_number>|n")
                return
            scene_lookup = {"pk": scene_id}
        else:
            if not args.isdigit():
                caller.msg("Usage: |w+log <scene_number>[=<page>]|n")
                return
            scene_lookup = {"scene_number": int(args)}

        page = 1
        if self.rhs and self.rhs.strip().isdigit():
            page = int(self.rhs.strip())

        scene = _find_readable_scene(caller, scene_lookup, "No scene found with that number.")
        if scene is None:
            return

        qs = scene.log_entries.filter(is_deleted=False)

        if filter_type == "ic":
            qs = qs.filter(
                log_type__in=[
                    LogEntry.LogType.POSE,
                    LogEntry.LogType.EMIT,
                    LogEntry.LogType.SAY,
                    LogEntry.LogType.TABLE_TALK,
                ]
            )
        elif filter_type == "ooc":
            qs = qs.filter(log_type__in=[LogEntry.LogType.OOC, LogEntry.LogType.WEB_OOC])

        total = qs.count()
        if total == 0:
            caller.msg("No log entries found.")
            return

        total_pages = (total + LOG_ENTRIES_PER_PAGE - 1) // LOG_ENTRIES_PER_PAGE
        page = max(1, min(page, total_pages))
        start = (page - 1) * LOG_ENTRIES_PER_PAGE
        entries = qs.order_by("order", "created_at")[start : start + LOG_ENTRIES_PER_PAGE]

        title = scene.title or "Untitled"
        lines = [f"|wScene #{scene.scene_number}: {title}|n (page {page}/{total_pages})"]
        lines.append("-" * 68)

        for entry in entries:
            timestamp = entry.created_at.strftime("%H:%M")
            type_tag = self._format_type_tag(entry.log_type, place_name=entry.place_name)
            lines.append(f"  {type_tag} [{timestamp}] |w{entry.author_name}|n: {entry.content}")

        lines.append("-" * 68)
        if total_pages > 1:
            lines.append(
                f"Page {page}/{total_pages}. Use |w+log {scene.scene_number}=<page>|n to navigate."
            )

        caller.msg("\n".join(lines))

    def _edit(self):
        """Edit a log entry via EvEditor."""
        caller = self.caller
        args = self.args.strip() if self.args else ""

        if not args or not args.isdigit():
            caller.msg("Usage: |w+log/edit <entry_id>|n")
            return

        entry = _find_readable_entry(caller, args, include_deleted=False)
        if entry is None:
            return

        if entry.author != caller and not _is_staff(caller):
            caller.msg("You can only edit your own log entries.")
            return

        if entry.scene.is_archived:
            caller.msg("Cannot edit entries in an archived scene.")
            return

        self.start_edit(entry, "content", LogEntryVersion, access_check=_may_edit_entry)

    def _history(self):
        """View edit history for a log entry."""
        caller = self.caller
        args = self.lhs.strip() if self.lhs else (self.args.strip() if self.args else "")

        if not args or not args.isdigit():
            caller.msg("Usage: |w+log/history <entry_id>[=<page>]|n")
            return

        entry = _find_readable_entry(caller, args, include_deleted=True)
        if entry is None:
            return

        page = 1
        if self.rhs and self.rhs.strip().isdigit():
            page = int(self.rhs.strip())

        self.view_versions(entry, LogEntryVersion, page=page)

    def _rollback(self):
        """Rollback a log entry to a previous version (staff only)."""
        caller = self.caller

        if not _is_staff(caller):
            caller.msg("Only staff can rollback log entries.")
            return

        if not self.lhs or not self.rhs:
            caller.msg("Usage: |w+log/rollback <entry_id>=<version>|n")
            return

        lhs = self.lhs.strip()
        rhs = self.rhs.strip()

        if not lhs.isdigit() or not rhs.isdigit():
            caller.msg("Usage: |w+log/rollback <entry_id>=<version>|n")
            return

        try:
            entry = LogEntry.objects.get(pk=int(lhs))
        except LogEntry.DoesNotExist:
            caller.msg(f"No log entry found with ID #{lhs}.")
            return

        self.do_rollback(entry, LogEntryVersion, int(rhs))

    def _diff(self):
        """View a diff against a specific version."""
        caller = self.caller

        if not self.lhs or not self.rhs:
            caller.msg("Usage: |w+log/diff <entry_id>=<version>|n")
            return

        lhs = self.lhs.strip()
        rhs = self.rhs.strip()

        if not lhs.isdigit() or not rhs.isdigit():
            caller.msg("Usage: |w+log/diff <entry_id>=<version>|n")
            return

        entry = _find_readable_entry(caller, lhs, include_deleted=True)
        if entry is None:
            return

        self.view_diff(entry, LogEntryVersion, int(rhs))

    # --- Helpers -----------------------------------------------------------

    @staticmethod
    def _format_type_tag(log_type, *, place_name=""):
        """Format a colored type tag for display."""
        tags = {
            "pose": "|G[pose]|n",
            "emit": "|G[emit]|n",
            "say": "|G[say] |n",
            "ooc": "|x[ooc] |n",
            "web_ooc": "|x[wooc]|n",
            "dice": "|C[dice]|n",
            "combat": "|R[cmbt]|n",
            "table_talk": "|C[table]|n",
            "system": "|x[sys] |n",
        }
        if log_type == "table_talk" and place_name:
            return f"|C[table talk at {place_name}]|n"
        return tags.get(log_type, f"[{log_type}]")
