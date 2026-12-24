# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Public capture hooks for scene logging.

Called by the game's character pose hooks and room receive hooks to feed
activity into the scene log. No Evennia typeclass inheritance is required —
games call these functions from their own typeclasses.

``capture_to_scene(character, content, log_type, *, seated=False)`` — call from
your character's pose/emit/say recording hook whenever the character performs
an IC action (or OOC, which is logged but never takes a seat). In a private
scene an actor without a seat is still logged but stays an observer; they are
warned each time, and the scene's creator is told once. The seat decision is
``SceneParticipant.objects.seat_for_action``.

``capture_room_event(room, author, content)`` — log an attributed item or
environmental event without counting participation or activity. The author
need not be in the room (for example, a neighbouring room's Broadcast).

``register_room_entry(room, character)`` — call from your Room.at_object_receive
inside whatever guard identifies player characters. It records the arrival as
a scene observer (the creator and invited characters arrive seated). Evennia
ships no room-receive signal, so this hook cannot be auto-wired in
ScenesConfig.ready() — the game must call it manually.
"""


def _open_scene(room):
    """Return the room's open/active scene, clearing a stale id; or None."""
    scene_id = getattr(room, "active_scene_id", None)
    if not scene_id:
        return None

    from evennia_scenes.models import Scene

    try:
        return Scene.objects.get(
            pk=scene_id,
            status__in=(Scene.Status.OPEN, Scene.Status.ACTIVE),
        )
    except Scene.DoesNotExist:
        # Stale active_scene_id — clear it.
        room.active_scene_id = None
        return None


def _runner_name(scene):
    return scene.creator_name or "the scene's creator"


def _tell_unseated(scene, character):
    """Warn an actor without a seat; tell the scene's runner once.

    The warning goes out on every unseated IC action. The runner (the scene's
    creator) is told once per character per scene, wherever they are, and
    only when they have a live session. Sessions are resolved before the
    row's ``runner_notified_at`` is claimed (a cached session count can be
    stale), the claim is a conditional update so concurrent actions can't
    notify twice, and the claim is released if sending fails. An offline
    runner, or a failed send, is tried again on the next action.
    """
    from django.utils import timezone
    from evennia.utils import logger

    from evennia_scenes.models import SceneParticipant

    character.msg(
        "This scene is invite-only, so you're observing. "
        f"Ask {_runner_name(scene)} for an invite before posing."
    )
    runner = scene.creator
    if runner is None or runner.pk == character.pk:
        return
    sessions = runner.sessions.all()
    if not sessions:
        return
    stamp = timezone.now()
    unclaimed = SceneParticipant.objects.filter(
        scene=scene, character=character, runner_notified_at__isnull=True
    )
    if unclaimed.update(runner_notified_at=stamp) != 1:
        return
    title = scene.title or "Untitled"
    try:
        runner.msg(
            f'{character.key} is posing without an invite in your scene "{title}" '
            f"(#{scene.scene_number}, {scene.room_name}). "
            f"Use |w+scene/invite {character.key}|n there to give them a seat.",
            session=sessions,
        )
    except Exception:
        # Release only this claim, so the next action tries again.
        SceneParticipant.objects.filter(
            scene=scene, character=character, runner_notified_at=stamp
        ).update(runner_notified_at=None)
        logger.log_trace("evennia_scenes: runner notice could not be sent")


def capture_to_scene(character, content, log_type="pose", *, seated=False):
    """
    Create a LogEntry in the character's room's active scene, if any.

    An IC action by a character with a seat
    (``SceneParticipant.objects.seat_for_action``) seats them, counts the
    pose and starts the scene. In a private scene an actor without
    a seat is still logged but stays an observer: they are warned and the
    scene's creator is told once. OOC is logged and never seats anyone.

    This is a no-op if:
    - The character has no location.
    - The room has no ``active_scene_id`` attribute.
    - The referenced scene no longer exists or is not open/active
      (stale id is cleared from the room).

    Args:
        character: The ObjectDB (Character) instance.
        content: The text to log.
        log_type: One of the LogEntry.LogType values (e.g., "pose",
            "emit", "say", "ooc").
        seated: True when the caller has already checked that *character*
            may act in this scene (the NPC contrib does), so the seat rule is
            skipped and no warning or notice is sent.

    Returns:
        The LogEntry, or None when nothing was logged.
    """
    location = character.location
    if not location:
        return None

    scene = _open_scene(location)
    if scene is None:
        return None

    from evennia_scenes.models import LogEntry

    entry = LogEntry.create_entry(
        scene=scene,
        author=character,
        content=content,
        log_type=log_type,
        seated=seated,
    )
    if entry.seat_refused:
        _tell_unseated(scene, character)
    return entry


def capture_table_talk(
    character,
    room,
    content,
    *,
    place_name,
    scene_context,
    npc_policy=None,
):
    """Append a table line only to the accepted, still-current scene run.

    The live audience may already have received the line. This guarded write
    prevents a close, resume, privacy change, or changed room binding from
    redirecting it into another run. ``npc_policy`` is a server-side callback
    supplied by the optional NPC integration and is never stored on the log.
    """
    if not scene_context:
        return None
    if isinstance(scene_context, dict):
        scene_id = scene_context.get("scene_id")
        run_revision = scene_context.get("run_revision")
    else:
        scene_id, run_revision = scene_context
    if type(scene_id) is not int or type(run_revision) is not int:
        return None

    from django.db import connections, transaction
    from django.db.models import F
    from evennia.objects.models import ObjectDB

    from evennia_links.rooms import active_scene_reference
    from evennia_links.topics import topic_write
    from evennia_scenes.models import LogEntry, Scene, SceneParticipant

    with topic_write(SceneParticipant, character) as using, transaction.atomic(using=using):
        connection = connections[using]
        room_rows = ObjectDB.objects.using(using).filter(pk=room.pk)
        if connection.vendor == "sqlite":
            room_rows.update(db_location_id=F("db_location_id"))
        elif connection.features.has_select_for_update:
            list(
                room_rows.select_for_update(no_key=connection.vendor == "postgresql").values_list(
                    "pk", flat=True
                )
            )
        if active_scene_reference(room) != scene_id:
            return None

        scene_rows = Scene.all_objects.using(using).filter(pk=scene_id)
        if connection.vendor == "sqlite":
            scene_rows.update(ended_at=F("ended_at"))
        elif connection.features.has_select_for_update:
            list(
                scene_rows.select_for_update(no_key=connection.vendor == "postgresql").values_list(
                    "pk", flat=True
                )
            )
        scene = (
            Scene.all_objects.using(using)
            .filter(
                pk=scene_id,
                status__in=(Scene.Status.OPEN, Scene.Status.ACTIVE),
                is_archived=False,
                run_revision=run_revision,
            )
            .first()
        )
        if scene is None or active_scene_reference(room) != scene_id:
            return None

        seated = False
        if npc_policy is not None:
            try:
                seated = bool(npc_policy(scene))
            except Exception:
                # A stale NPC invitation or portrayal must not fall back
                # to the PC observer path or persist private NPC text.
                return None
            if not seated:
                return None
        entry = LogEntry.create_entry(
            scene=scene,
            author=character,
            content=content,
            log_type=LogEntry.LogType.TABLE_TALK,
            place_name=str(place_name),
            seated=seated,
        )
    if entry.seat_refused:
        _tell_unseated(scene, character)
    return entry


def register_room_entry(room, character):
    """
    Record an arriving character as present in the room's scene.

    Call this from the game's Room.at_object_receive inside whatever guard
    confirms that the arriving object is a player character. Evennia ships no
    room-receive signal, so this hook cannot be auto-wired in
    ScenesConfig.ready() — the game must call it manually.

    A new arrival is an observer: entering the room never takes a seat. The
    scene's creator and invited characters arrive seated, and a row that
    already holds a seat keeps it; a row that had left is reactivated. In a
    private scene a character without a seat is told, once per arrival, that
    they are observing.

    This is a no-op if:
    - The room has no ``active_scene_id`` attribute.
    - The referenced scene no longer exists or is not open/active
      (stale id is cleared from the room).

    Args:
        room: The Room (ObjectDB) instance the character entered.
        character: The ObjectDB (Character) instance that arrived.
    """
    scene = _open_scene(room)
    if scene is None:
        return

    from evennia_scenes.models import Scene, SceneParticipant

    SceneParticipant.objects.arrive(scene, character)
    if scene.privacy != Scene.Privacy.PUBLIC and not scene.has_seat(character):
        character.msg(
            "An invite-only scene is running here, so you're observing. "
            f"Ask {_runner_name(scene)} for an invite before posing."
        )


def capture_room_event(room, author, content):
    """Capture one non-activity emit in the room's newest open/active scene.

    Resolve the scene by its actual room, independently of the author's
    location or stale host ``active_scene_id`` attributes. Keep the scene's
    privacy and lifecycle unchanged. Return the entry, or None without a scene.
    """
    if room is None:
        return None
    from evennia_scenes.models import LogEntry, Scene

    scene = (
        Scene.objects.filter(room=room, status__in=(Scene.Status.OPEN, Scene.Status.ACTIVE))
        .order_by("-created_at", "-pk")
        .first()
    )
    if scene is None:
        return None
    return LogEntry.create_entry(
        scene=scene, author=author, content=content, log_type="emit", counts_as_activity=False
    )
