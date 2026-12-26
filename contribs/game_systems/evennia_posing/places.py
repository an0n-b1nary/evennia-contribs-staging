# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Room-local Places membership, projection, and management services."""

import logging
import unicodedata
from dataclasses import dataclass
from functools import wraps

from django.apps import apps
from django.db import DatabaseError, IntegrityError, connections
from django.db.models import F

from evennia_links import room_lines, rooms
from evennia_links.transactions import atomic_objects
from evennia_posing.models import Place, PlaceSeat

_log = logging.getLogger("evennia")
MAX_NAME_LENGTH = 100
MAX_CAPACITY = 2_147_483_647
_UNSET = object()


class PlaceError(ValueError):
    """A safe, actionable refusal for a Places command."""


@dataclass(frozen=True)
class PlaceRoster:
    """A Place and the occupants visible to one viewer."""

    place: Place
    occupants: tuple
    capacity: int | None
    show_murmur: bool


@dataclass(frozen=True)
class _DeliveryEndpoint:
    character: object
    session: object
    seat_id: int | None
    full: bool
    seat_character_id: int | None = None


def _service(function):
    """Wrap one mutation in a rollback-safe Evennia object transaction."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return atomic_objects(function)(*args, **kwargs)
        except IntegrityError:
            raise PlaceError("That place or membership changed. Please try again.") from None
        except DatabaseError as exc:
            cause = getattr(exc, "__cause__", None)
            if any(
                getattr(error, key, None) == "55P03"
                for error in (exc, cause)
                for key in ("pgcode", "sqlstate")
            ):
                raise PlaceError("That room is busy. Please try again.") from None
            raise

    return wrapped


def normalize_place_name(name):
    """Return a normalized display name and exact casefold key."""
    if not isinstance(name, str):
        raise PlaceError("Enter a place name.")
    normalized = " ".join(name.split())
    if not normalized:
        raise PlaceError("Enter a place name.")
    if len(normalized) > MAX_NAME_LENGTH:
        raise PlaceError(f"Place names may be at most {MAX_NAME_LENGTH} characters.")
    if any(unicodedata.category(char).startswith("C") for char in normalized):
        raise PlaceError("Place names cannot contain control or formatting characters.")
    if any(char in normalized for char in ("=", "/", "|")):
        raise PlaceError("Place names cannot contain '=', '/', or '|'.")
    key = normalized.casefold()
    if len(key) > 300:
        raise PlaceError("That place name is too long after normalization.")
    return normalized, key


def _require_room(room, *, require_live=True):
    if room is None or not getattr(room, "pk", None):
        raise PlaceError("You need to be in a room to use Places.")
    if not hasattr(room, "get_characters_by_pose_time"):
        raise PlaceError("This room is not configured for Places yet.")
    if require_live and not rooms.is_live(room):
        raise PlaceError("Places are unavailable in this room right now.")


def _require_character(character):
    if character is None or not getattr(character, "pk", None):
        raise PlaceError("You need a character to use Places.")
    if not hasattr(character, "record_pose"):
        raise PlaceError("This character is not configured for Places yet.")


def _room_visible(room, viewer):
    return bool(viewer and room.access(viewer, "view"))


def _sqlite_write_first(queryset, *, database="default"):
    """Reserve SQLite's writer before any Places decision reads."""
    if connections[database].vendor == "sqlite":
        queryset.update(db_location_id=F("db_location_id"))


def _reserve_room(room):
    """Take the room writer after its host ownership/lifecycle lock."""
    from django.conf import settings
    from evennia.objects.models import ObjectDB

    database = room._state.db or "default"
    connection = connections[database]
    guarded = bool(getattr(settings, "LINKS_ROOM_LOCK", None))
    queryset = ObjectDB.objects.using(database).filter(pk=room.pk)
    rooms.lock_state(room)
    if connection.vendor == "sqlite":
        _sqlite_write_first(queryset)
        return
    if connection.vendor == "postgresql":
        list(queryset.select_for_update(no_key=True, nowait=guarded).values_list("pk", flat=True))
        return
    if not connection.features.has_select_for_update:
        if guarded:
            raise PlaceError("Place management is unavailable on this database backend.")
        return
    if guarded and not connection.features.has_select_for_update_nowait:
        raise PlaceError("Place management is unavailable while the room is being changed.")
    list(queryset.select_for_update(nowait=guarded).values_list("pk", flat=True))


def _lock_characters(character_ids, *, nowait_ids=(), database="default"):
    """Reserve effective characters in ascending primary-key order."""
    from evennia.objects.models import ObjectDB

    ids = sorted({int(pk) for pk in character_ids if pk})
    if not ids:
        return
    connection = connections[database]
    queryset = ObjectDB.objects.using(database).filter(pk__in=ids).order_by("pk")
    _sqlite_write_first(queryset, database=database)
    if connection.vendor != "sqlite" and connection.features.has_select_for_update:
        nowait_ids = set(nowait_ids)
        for pk in ids:
            row = ObjectDB.objects.using(database).filter(pk=pk)
            kwargs = {"nowait": pk in nowait_ids}
            if connection.vendor == "postgresql":
                kwargs["no_key"] = True
            elif pk in nowait_ids and not connection.features.has_select_for_update_nowait:
                raise PlaceError("NPC portrayal is busy. Please try again.")
            list(row.select_for_update(**kwargs).values_list("pk", flat=True))


def _persisted_location_id(character):
    from evennia.objects.models import ObjectDB

    return (
        ObjectDB.objects.using(character._state.db or "default")
        .filter(pk=character.pk)
        .values_list("db_location_id", flat=True)
        .first()
    )


def _npc_seat_valid(seat, room_id):
    """Validate optional NPC generations through the NPCs public seam."""
    if not (seat.virtual_controller_id or seat.portrayal_epoch is not None):
        return True
    if not apps.is_installed("evennia_npcs"):
        return False
    try:
        from evennia_npcs.services import place_seat_is_current

        return bool(place_seat_is_current(seat, room_id=room_id))
    except (ImportError, AttributeError):
        return False


def _seat_is_present(seat, room_id):
    return (
        _persisted_location_id(seat.character) == room_id
        and (
            not seat.virtual_controller_id
            or _persisted_location_id(seat.virtual_controller) == room_id
        )
        and _npc_seat_valid(seat, room_id)
    )


def _place_rosters(room, viewer):
    """Project valid seats once, applying normal object-view access."""
    _require_room(room)
    if not _room_visible(room, viewer):
        raise PlaceError("You cannot see Places in that room.")

    results = []
    places_in_room = list(Place.objects.filter(room_id=room.pk).order_by("name_key", "pk"))
    for place in places_in_room:
        seats = list(
            PlaceSeat.objects.filter(place_id=place.pk)
            .select_related("character", "virtual_controller")
            .order_by("character_id", "pk")
        )
        visible = []
        for seat in seats:
            if not _seat_is_present(seat, room.pk):
                continue
            character = seat.character
            if (
                seat.virtual_controller_id
                and seat.virtual_controller_id != getattr(viewer, "pk", None)
                and not seat.virtual_controller.access(viewer, "view")
            ):
                continue
            if character.pk != getattr(viewer, "pk", None) and not character.access(viewer, "view"):
                continue
            visible.append(character)
        visible.sort(
            key=lambda character: (
                character.get_display_name(viewer).casefold(),
                character.get_display_name(viewer),
                character.pk,
            )
        )
        results.append(PlaceRoster(place, tuple(visible), place.capacity, place.show_murmur))
    return results


def list_places(room, viewer):
    """Return ordered PlaceRoster rows visible to *viewer*."""
    return _place_rosters(room, viewer)


def format_places(room, viewer, *, detail=False):
    """Format the common room-look and +places projection."""
    rosters = _place_rosters(room, viewer)
    if not rosters:
        return "No places have been set up here." if detail else ""
    lines = ["Places:" if detail else "At the places:"]
    for roster in rosters:
        place = roster.place
        line = f"  {place.name}"
        if place.description:
            # Reset, so an unclosed color code can't tint the rest of the look.
            line += f" — {place.description}|n"
        names = [character.get_display_name(viewer) for character in roster.occupants]
        if names:
            line += f" ({', '.join(names)})"
        elif detail:
            line += " (no one visible is seated here)"
        if detail:
            capacity = "unlimited" if roster.capacity is None else str(roster.capacity)
            murmur = "on" if roster.show_murmur else "off"
            line += f"\n    Capacity: {capacity}; murmur: {murmur}"
        lines.append(line)
    return "\n".join(lines)


def _authorized(actor, room):
    """Apply the Links action, Builder+ override, and room lifecycle policy."""
    if not rooms.is_live(room):
        return False
    if rooms.can(actor, room, "manage_places"):
        return True
    try:
        return bool(actor.locks.check_lockstring(actor, "cmd:perm(Builder)"))
    except Exception:
        return False


def _reserve_manage(actor, room):
    """Take the writer, then check the room and the actor's rights under it.

    Reserving first matters on SQLite: a transaction that has already read
    cannot wait for another writer, and fails with "database is locked".
    """
    _require_character(actor)
    _require_room(room, require_live=False)
    _reserve_room(room)
    _lock_characters([actor.pk], database=room._state.db or "default")
    _require_room(room)
    if not _authorized(actor, room):
        raise PlaceError("You do not have permission to manage places here.")


def _get_place(room, name):
    _, key = normalize_place_name(name)
    place = Place.objects.filter(room_id=room.pk, name_key=key).first()
    if place is None:
        raise PlaceError(f"There is no place named '{name.strip()}'.")
    return place


def _capacity_value(value, *, allow_unlimited=True):
    if value is None or (
        allow_unlimited and isinstance(value, str) and value.strip().casefold() == "unlimited"
    ):
        return None
    if type(value) is int:
        capacity = value
    elif isinstance(value, str) and value.strip().isdecimal():
        capacity = int(value.strip())
    else:
        raise PlaceError("Capacity must be a positive whole number or 'unlimited'.")
    if not 1 <= capacity <= MAX_CAPACITY:
        raise PlaceError(f"Capacity must be between 1 and {MAX_CAPACITY:,}.")
    return capacity


def _present_seats(place):
    return [
        seat
        for seat in PlaceSeat.objects.filter(place_id=place.pk).select_related(
            "character", "virtual_controller"
        )
        if _seat_is_present(seat, place.room_id)
    ]


@_service
def create_place(actor, room, name, *, description="", capacity=None, show_murmur=False):
    """Create a room-local place under its room and permission writer."""
    _reserve_manage(actor, room)
    normalized, key = normalize_place_name(name)
    if not isinstance(description, str) or len(description) > 400:
        raise PlaceError("Place descriptions may be at most 400 characters.")
    capacity = _capacity_value(capacity)
    if type(show_murmur) is not bool:
        raise PlaceError("Murmur must be on or off.")
    if Place.objects.filter(room_id=room.pk, name_key=key).exists():
        raise PlaceError(f"A place named '{normalized}' already exists here.")
    return Place.objects.create(
        room_id=room.pk,
        name=normalized,
        name_key=key,
        description=description.strip(),
        capacity=capacity,
        show_murmur=show_murmur,
    )


@_service
def update_place(
    actor,
    room,
    name,
    *,
    description=_UNSET,
    capacity=_UNSET,
    show_murmur=_UNSET,
):
    """Update description, capacity, or exterior murmur setting."""
    _reserve_manage(actor, room)
    if description is _UNSET and capacity is _UNSET and show_murmur is _UNSET:
        raise PlaceError("Choose a place setting to change.")
    if description is not _UNSET and (not isinstance(description, str) or len(description) > 400):
        raise PlaceError("Place descriptions may be at most 400 characters.")
    new_capacity = _UNSET if capacity is _UNSET else _capacity_value(capacity)
    if show_murmur is not _UNSET and type(show_murmur) is not bool:
        raise PlaceError("Murmur must be on or off.")
    place = _get_place(room, name)
    if new_capacity is not _UNSET and new_capacity is not None:
        if len(_present_seats(place)) > new_capacity:
            raise PlaceError("Capacity cannot be lowered below the current occupancy.")
        place.capacity = new_capacity
    elif new_capacity is None:
        place.capacity = None
    if description is not _UNSET:
        place.description = description.strip()
    if show_murmur is not _UNSET:
        place.show_murmur = show_murmur
    place.save(update_fields=["description", "capacity", "show_murmur"])
    return place


@_service
def remove_place(actor, room, name):
    """Remove a place and cascade its seats."""
    _reserve_manage(actor, room)
    place = _get_place(room, name)
    cleared = place.seats.count()
    place.delete()
    return cleared


@_service
def join_place(
    character,
    room,
    name,
    *,
    virtual_controller=None,
    portrayal_epoch=None,
    _responsible_controller_id=None,
):
    """Join a place, atomically switching from any current local seat."""
    _require_character(character)
    _require_room(room, require_live=False)
    _reserve_room(room)
    character_ids = [character.pk]
    if virtual_controller is not None:
        character_ids.append(virtual_controller.pk)
    nowait_ids = [_responsible_controller_id] if _responsible_controller_id else []
    _lock_characters(character_ids, nowait_ids=nowait_ids, database=room._state.db or "default")
    _require_room(room)
    if _persisted_location_id(character) != room.pk:
        raise PlaceError("You must be in the room to join a place.")
    if not _room_visible(room, character):
        raise PlaceError("You cannot see Places in that room.")
    if virtual_controller is not None and _persisted_location_id(virtual_controller) != room.pk:
        raise PlaceError("Your controller must be in the room too.")
    place = _get_place(room, name)
    existing = PlaceSeat.objects.filter(character_id=character.pk).first()
    same_controller = getattr(virtual_controller, "pk", None)
    if (
        existing
        and existing.place_id == place.pk
        and _seat_is_present(existing, room.pk)
        and existing.virtual_controller_id == same_controller
        and existing.portrayal_epoch == portrayal_epoch
    ):
        return existing
    occupants = _present_seats(place)
    if existing and existing in occupants:
        occupants = [seat for seat in occupants if seat.pk != existing.pk]
    if place.capacity is not None and len(occupants) >= place.capacity:
        raise PlaceError(f"{place.name} is full.")
    # The one-to-one row is replaced only after every check passes, preserving
    # a previous seat if this switch is refused.
    if existing:
        existing.delete()
    return PlaceSeat.objects.create(
        place=place,
        character_id=character.pk,
        virtual_controller_id=getattr(virtual_controller, "pk", None),
        portrayal_epoch=portrayal_epoch,
    )


@_service
def leave_place(character, room=None, *, _responsible_controller_id=None):
    """Leave the character's current seat; repeated leave is harmless."""
    _require_character(character)
    room = room or getattr(character, "location", None)
    database = (
        (getattr(room, "_state", None) and (room._state.db or "default"))
        or character._state.db
        or "default"
    )
    if room is not None:
        _require_room(room, require_live=False)
        _reserve_room(room)
    _lock_characters(
        [character.pk, _responsible_controller_id],
        nowait_ids=[_responsible_controller_id] if _responsible_controller_id else (),
        database=database,
    )
    seat = PlaceSeat.objects.filter(character_id=character.pk).select_related("place").first()
    if seat is None or (room is not None and seat.place.room_id != room.pk):
        return False
    seat.delete()
    return True


@_service
def _accept_table_talk(
    character,
    *,
    responsible,
    room,
    session,
    pose,
    responsible_controller_id=None,
    portrayal_epoch=None,
    binding_mode=None,
    binding_spawn_id=None,
):
    """Freeze one verified seat, scene reference and candidate endpoint set."""
    _require_character(character)
    _require_room(room, require_live=False)
    _reserve_room(room)
    _lock_characters(
        [character.pk, getattr(responsible, "pk", None)],
        nowait_ids=[responsible_controller_id] if responsible_controller_id else [],
        database=room._state.db or "default",
    )
    _require_room(room)
    if _persisted_location_id(character) != room.pk:
        raise PlaceError("You must be in the room to use table talk.")
    if not _room_visible(room, character):
        raise PlaceError("You cannot see Places in that room.")
    seat = PlaceSeat.objects.filter(character_id=character.pk).select_related("place").first()
    if seat is None or seat.place.room_id != room.pk or not _seat_is_present(seat, room.pk):
        raise PlaceError("Join a place before using table talk. Try +places to see what's here.")
    # An NPC's seat always has an epoch, so its line must come with the binding.
    if seat.portrayal_epoch != portrayal_epoch:
        raise PlaceError("Your NPC portrayal changed before table talk could begin.")
    if binding_mode == "virtual" and seat.virtual_controller_id != responsible.pk:
        raise PlaceError("Your virtual NPC seat no longer matches this controller.")
    if binding_mode == "full" and seat.virtual_controller_id is not None:
        raise PlaceError("Your full NPC seat no longer matches this puppet.")

    place_id = seat.place_id
    place_name = seat.place.name
    show_murmur = seat.place.show_murmur
    scene_id = rooms.active_scene_reference(room)
    scene_revision = rooms.scene_run_revision(scene_id) if scene_id else None
    scene_context = (scene_id, scene_revision) if scene_id and scene_revision else (None, None)
    if responsible.pk != character.pk and scene_id:
        try:
            from evennia_npcs.integrations import require_scene_access

            require_scene_access(character, responsible, scene_id=scene_id)
        except ImportError:
            pass

    endpoints = {}
    seated_ids = set()
    for peer in (
        PlaceSeat.objects.filter(place_id=place_id)
        .select_related("character", "virtual_controller")
        .order_by("character_id", "pk")
    ):
        if not _seat_is_present(peer, room.pk):
            continue
        seated_ids.add(peer.character_id)
        resolver = getattr(peer.character, "place_delivery_recipient", None)
        deliveries = (
            resolver(room, peer)
            if callable(resolver)
            else tuple(
                (peer.character, peer_session) for peer_session in _sessions_for(peer.character)
            )
        )
        for endpoint_character, peer_session in deliveries:
            if getattr(getattr(peer_session, "puppet", None), "pk", None) != endpoint_character.pk:
                continue
            endpoint = _DeliveryEndpoint(
                endpoint_character, peer_session, peer.pk, True, peer.character_id
            )
            endpoints[_session_key(peer_session)] = endpoint

    # The sender is a valid one-person audience, even if the session handler
    # has not returned it from the cached character session relation yet.
    if (
        session is not None
        and getattr(getattr(session, "puppet", None), "pk", None) == character.pk
    ):
        endpoints[_session_key(session)] = _DeliveryEndpoint(
            character, session, seat.pk, True, character.pk
        )

    if show_murmur:
        for occupant in list(room.contents):
            occupant_id = getattr(occupant, "pk", None)
            if (
                not occupant_id
                or occupant_id in seated_ids
                or not getattr(occupant, "has_account", False)
            ):
                continue
            if _persisted_location_id(occupant) != room.pk:
                continue
            for occupant_session in _sessions_for(occupant):
                if getattr(getattr(occupant_session, "puppet", None), "pk", None) != occupant_id:
                    continue
                key = _session_key(occupant_session)
                endpoints.setdefault(
                    key, _DeliveryEndpoint(occupant, occupant_session, None, False, None)
                )

    return {
        "character": character,
        "responsible": responsible,
        "room": room,
        "session": session,
        "place_id": place_id,
        "place_name": place_name,
        "seat_id": seat.pk,
        "portrayal_epoch": portrayal_epoch,
        "binding_mode": binding_mode,
        "binding_spawn_id": binding_spawn_id,
        "show_murmur": show_murmur,
        "pose": bool(pose),
        "scene_context": scene_context,
        "endpoints": tuple(endpoints.values()),
        # Poses use the bare name, so table talk does too: a display name may
        # carry a short description that reads badly in "Name nods".
        "accepted_name": character.name,
    }


def _sessions_for(character):
    try:
        return list(character.sessions.all())
    except Exception:
        return []


def _session_key(session):
    return getattr(session, "sessid", None) or id(session)


def _endpoint_still_eligible(endpoint, accepted):
    """Recheck the exact seat, place, location, and session before sending."""
    character = endpoint.character
    room = accepted["room"]
    session = endpoint.session
    if endpoint.full:
        seat = (
            PlaceSeat.objects.filter(
                pk=endpoint.seat_id,
                character_id=endpoint.seat_character_id,
                place_id=accepted["place_id"],
            )
            .select_related("character", "place", "virtual_controller")
            .first()
        )
        return bool(
            seat
            and seat.character_id == endpoint.seat_character_id
            and _seat_is_present(seat, room.pk)
            and getattr(getattr(session, "puppet", None), "pk", None) == character.pk
        )
    return bool(
        _persisted_location_id(character) == room.pk
        and getattr(getattr(session, "puppet", None), "pk", None) == character.pk
    )


def _speaker_still_eligible(accepted):
    seat = (
        PlaceSeat.objects.filter(
            pk=accepted["seat_id"],
            character_id=accepted["character"].pk,
            place_id=accepted["place_id"],
        )
        .select_related("character", "place", "virtual_controller")
        .first()
    )
    if not seat or not _seat_is_present(seat, accepted["room"].pk):
        return False
    if (
        accepted["portrayal_epoch"] is not None
        and seat.portrayal_epoch != accepted["portrayal_epoch"]
    ):
        return False
    if accepted["binding_mode"] == "virtual":
        return seat.virtual_controller_id == accepted["responsible"].pk
    if accepted["binding_mode"] == "full":
        return seat.virtual_controller_id is None
    return True


def _visible_source_name(source, recipient, accepted_name):
    try:
        if not source.access(recipient, "view"):
            return "Someone"
    except Exception:
        return "Someone"
    # For NPCs this is the generation-fenced attribution snapshot.
    return accepted_name


def _attributed_line(name, body, *, pose):
    """Attribute a line, joining punctuation to the name as ``pose`` does."""
    if not pose:
        return f'{name} says, "{body}"'
    joined = body[0] in "',:"
    return f"{name}{body}" if joined else f"{name} {body}"


def _deliver_table_talk(accepted, body):
    """Send one accepted body or fixed cue to each still-valid endpoint."""
    # A character with several sessions gets several copies of one event.
    with room_lines.marked(about=(accepted["responsible"],), event=object()):
        _deliver_to_endpoints(accepted, body)


def _deliver_to_endpoints(accepted, body):
    source = accepted["character"]
    responsible = accepted["responsible"]
    place_name = accepted["place_name"]
    rendered_type = "pose" if accepted["pose"] else "say"
    for endpoint in accepted["endpoints"]:
        if not _speaker_still_eligible(accepted):
            return
        if (
            Place.objects.filter(pk=accepted["place_id"], room_id=accepted["room"].pk).first()
            is None
        ):
            continue
        full = endpoint.full and _endpoint_still_eligible(endpoint, accepted)
        if not full and (
            not accepted["show_murmur"]
            or _persisted_location_id(endpoint.character) != accepted["room"].pk
            or getattr(getattr(endpoint.session, "puppet", None), "pk", None)
            != endpoint.character.pk
        ):
            continue
        recipient = endpoint.character
        name = _visible_source_name(source, recipient, accepted["accepted_name"])
        if full:
            line = f"[{place_name}] {_attributed_line(name, body, pose=accepted['pose'])}"
            message = (line, {"type": rendered_type})
        else:
            article = "" if place_name.casefold().startswith("the ") else "the "
            line = f"{name} murmurs at {article}{place_name}."
            message = (line, {"type": "say"})
        receiver = getattr(recipient, "receive_table_talk", None)
        try:
            if callable(receiver):
                receiver(
                    message,
                    source=source,
                    responsible=responsible,
                    session=endpoint.session,
                    source_name=name,
                )
            else:
                recipient.msg(message, from_obj=source, session=endpoint.session)
        except Exception:
            # Message exceptions can include the private body. Keep logs
            # fixed and continue to other already-authorized endpoints.
            _log.error("evennia_posing: table talk delivery failed")


def table_talk(
    character,
    text,
    *,
    pose=False,
    responsible=None,
    session=None,
    accepted_name=None,
    portrayal_epoch=None,
    npc_context=None,
    responsible_controller_id=None,
    binding_mode=None,
    binding_spawn_id=None,
):
    """Deliver table talk privately and record IC activity once."""
    room = getattr(character, "location", None)
    responsible = responsible or character
    from evennia_links.communication import denial

    blocked = denial(responsible, "room", room)
    if blocked:
        raise PlaceError(blocked)
    if not isinstance(text, str) or not text.strip():
        raise PlaceError("Usage: tt <message> or tt :<pose>")
    if apps.is_installed("evennia_npcs") and responsible.pk != character.pk:
        from evennia_npcs.services import NPCError, reserve_place_binding

        binding_actor = (
            character if session and getattr(session, "puppet", None) == character else responsible
        )
        try:
            with reserve_place_binding(binding_actor, session) as binding:
                if (
                    binding is None
                    or binding.npc.pk != character.pk
                    or binding.controller.pk != responsible.pk
                    or (portrayal_epoch is not None and binding.epoch != portrayal_epoch)
                ):
                    raise PlaceError("Your NPC portrayal changed. Please try again.")
                accepted = _accept_table_talk(
                    character,
                    responsible=responsible,
                    room=room,
                    session=session,
                    pose=pose,
                    responsible_controller_id=responsible_controller_id or responsible.pk,
                    portrayal_epoch=binding.epoch,
                    binding_mode=binding.mode,
                    binding_spawn_id=binding.spawn_id,
                )
                accepted["accepted_name"] = binding.attribution
                accepted_name = binding.attribution
                binding_mode = binding.mode
                binding_spawn_id = binding.spawn_id
                portrayal_epoch = binding.epoch
        except NPCError as exc:
            raise PlaceError(str(exc)) from None
    else:
        accepted = _accept_table_talk(
            character,
            responsible=responsible,
            room=room,
            session=session,
            pose=pose,
            responsible_controller_id=responsible_controller_id,
            portrayal_epoch=portrayal_epoch,
            binding_mode=binding_mode,
            binding_spawn_id=binding_spawn_id,
        )
    if accepted_name:
        accepted["accepted_name"] = str(accepted_name)
    if not _speaker_still_eligible(accepted):
        raise PlaceError("Your place membership changed. Please try again.")
    if responsible.pk != character.pk and apps.is_installed("evennia_npcs"):
        from evennia_npcs.services import note_activity

        note_activity(character, responsible)
    # The place travels separately, so the scene log can label the entry once.
    character.record_table_talk(
        _attributed_line(accepted["accepted_name"], text.strip(), pose=pose),
        place_name=accepted["place_name"],
        location=room,
        controller=responsible if responsible.pk != character.pk else None,
        scene_context=accepted["scene_context"],
        npc_context=(
            {
                "spawn_id": accepted["binding_spawn_id"],
                "epoch": accepted["portrayal_epoch"],
                "mode": accepted["binding_mode"],
            }
            if responsible.pk != character.pk
            else None
        ),
    )
    _deliver_table_talk(accepted, text.strip())
    return True
