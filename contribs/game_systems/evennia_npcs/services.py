# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Authorization and atomic NPC operations; commands are thin clients."""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from django.apps import apps
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone
from evennia.locks.lockhandler import check_lockstring
from evennia.objects.models import ObjectDB
from evennia.utils.create import create_object

from evennia_links import room_lines
from evennia_links.runtime import get as runtime
from evennia_rp_rules.ruleset import get_ruleset

from . import conf
from .models import (
    NPCBlueprint,
    NPCCombatProfile,
    NPCPermission,
    NPCPermissionRequest,
    NPCSpawnRecord,
    PlotNPCLink,
)

_FULL_RECEIPT_KEY = "evennia_npcs.full_puppet_receipt"
_FULL_TICKETS = {}
_FULL_IN_FLIGHT = set()


@dataclass(frozen=True)
class PlaceBinding:
    """Accepted NPC binding while its spawn reservation is held."""

    npc: object
    controller: object
    spawn_id: int
    epoch: int
    mode: str
    session: object
    attribution: str


class NPCError(ValueError):
    """A refusal safe to show the caller."""


def is_staff(actor):
    return bool(actor and check_lockstring(actor, conf.get("NPCS_STAFF_LOCK")))


def require(actor, *, write=False, cleanup=False):
    from evennia.objects.objects import DefaultCharacter

    if (
        not isinstance(actor, DefaultCharacter)
        or not actor.pk
        or actor.tags.has("npc", category="npc_system")
    ):
        raise NPCError("Use your own character to manage NPCs.")
    if cleanup:
        return
    if not runtime("NPCS_REVEALED") and not is_staff(actor):
        raise NPCError("NPCs are not available yet.")
    if write and runtime("NPCS_FROZEN"):
        raise NPCError("NPC activity is paused. You can still release or despawn an NPC.")


def text(value, *, maximum=200, empty=False):
    if not isinstance(value, str):
        raise NPCError("Expected text.")
    value = value.strip()
    if (not value and not empty) or len(value) > maximum or any(not c.isprintable() for c in value):
        raise NPCError(f"Use printable text of at most {maximum} characters.")
    if any(c in value for c in "|<>"):
        raise NPCError("Use plain text without formatting or markup.")
    return value


def find_blueprint(ref):
    value = str(ref).strip().lstrip("#")
    query = NPCBlueprint.objects
    query = query.filter(pk=int(value)) if value.isdecimal() else query.filter(name__iexact=value)
    result = query.first()
    if result is None:
        raise NPCError("No NPC blueprint matches that name or id.")
    return result


def can_manage(actor, blueprint):
    return is_staff(actor) or blueprint.permissions.filter(holder=actor, level="owner").exists()


def can_play(actor, blueprint):
    return not blueprint.archived and (
        blueprint.kind == "template"
        or is_staff(actor)
        or blueprint.permissions.filter(holder=actor).exists()
    )


def _reserve(rows, field):
    """Take the writer for *rows* before this transaction reads anything.

    SQLite has no row locks, and a transaction that has already read fails with
    "database is locked" instead of waiting. A no-op write on *field* takes its
    single writer first.
    """
    if connection.vendor == "sqlite":
        rows.update(**{field: F(field)})
    elif connection.features.has_select_for_update:
        no_key = connection.vendor == "postgresql"
        list(rows.select_for_update(no_key=no_key).values_list("pk", flat=True))


def _locked(actor, blueprint, *, manage=False, cleanup=False):
    rows = NPCBlueprint.objects.filter(pk=blueprint.pk)
    _reserve(rows, "updated_at")
    require(actor, write=True, cleanup=cleanup)
    blueprint = rows.get()
    allowed = can_manage(actor, blueprint) if manage else can_play(actor, blueprint)
    if not allowed:
        raise NPCError(
            "You do not have permission to manage this NPC."
            if manage
            else "You do not have permission to play this NPC."
        )
    return blueprint


def validate_stats(value):
    if not isinstance(value, dict) or len(value) > 100:
        raise NPCError("Stats must be a mapping of stat keys to ratings.")
    ruleset = get_ruleset()
    cleaned = {}
    for key, rating in value.items():
        stat = ruleset.stats.get(key)
        if stat is None or not isinstance(rating, str):
            raise NPCError(f"Unknown stat or invalid rating: {key}.")
        try:
            stat.scale.parse(rating)
        except (ValueError, KeyError) as exc:
            raise NPCError(f"Invalid rating for {key}: {rating}.") from exc
        cleaned[key] = rating.strip()
    return cleaned


def validate_abilities(value):
    if not isinstance(value, list) or len(value) > 100:
        raise NPCError("Abilities must be a list of at most 100 stable identifiers.")
    return list(dict.fromkeys(text(item, maximum=100) for item in value))


def create_blueprint(
    actor, name, kind="unique", *, description="", stat_block=None, abilities=None
):
    require(actor, write=True)
    name = text(name)
    if kind not in NPCBlueprint.Kind.values:
        raise NPCError("Choose template or unique.")
    stats = validate_stats(stat_block or {})
    abilities = validate_abilities(abilities or [])
    try:
        with transaction.atomic():
            # Serialize creation on the actor as well as checking case-folded
            # names. The DB unique constraint catches identical-name races.
            ObjectDB.objects.select_for_update().get(pk=actor.pk)
            if NPCBlueprint.objects.filter(name__iexact=name).exists():
                raise NPCError("An NPC already has that name.")
            blueprint = NPCBlueprint.objects.create(
                name=name,
                kind=kind,
                creator=actor,
                creator_name=actor.key[:200],
                description=text(description, maximum=10000, empty=True),
                stat_block=stats,
                abilities=abilities,
            )
            # Templates are intrinsically open. A nullable owner never turns
            # into an open permission when a character is deleted.
            NPCPermission.objects.create(
                blueprint=blueprint, holder=actor, holder_name=actor.key[:200], level="owner"
            )
            NPCCombatProfile.objects.create(blueprint=blueprint)
            return blueprint
    except IntegrityError as exc:
        raise NPCError("That NPC name is already in use; choose another.") from exc


def edit_blueprint(actor, blueprint, **changes):
    validators = {
        "description": lambda value: text(value, maximum=10000, empty=True),
        "short_desc": lambda value: text(value, empty=True),
        "stat_block": validate_stats,
        "abilities": validate_abilities,
    }
    if not changes or set(changes) - validators.keys():
        raise NPCError("Edit description, short_desc, stat_block or abilities.")
    cleaned = {key: validators[key](value) for key, value in changes.items()}
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        for key, value in cleaned.items():
            setattr(blueprint, key, value)
        blueprint.save(update_fields=[*cleaned, "updated_at"])
        # Descriptions update spawned objects; stats are read from the durable
        # blueprint so there is no stale copy to synchronize.
        if "description" in cleaned:
            for spawn in blueprint.spawns.filter(despawned_at=None, spawned_object__isnull=False):
                spawn.spawned_object.db.desc = blueprint.description
        return blueprint


def edit_stat(actor, blueprint, stat, rating):
    """Set one validated stat without replacing other, possibly concurrent edits."""
    require(actor, write=True)
    cleaned = validate_stats({stat: rating})
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        return edit_blueprint(actor, blueprint, stat_block={**blueprint.stat_block, **cleaned})


def permit(actor, blueprint, holder, *, revoke=False):
    require(holder, cleanup=True)
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        if blueprint.permissions.filter(holder=holder, level="owner").exists():
            raise NPCError("Transfer ownership before revoking the owner.")
        if revoke:
            blueprint.permissions.filter(holder=holder, level="player").delete()
            spawns = blueprint.spawns.filter(controller=holder)
            _reserve(spawns, "control_epoch")
            for spawn in spawns.order_by("pk"):
                _release(spawn)
        else:
            blueprint.permissions.update_or_create(
                holder=holder, defaults={"holder_name": holder.key[:200], "level": "player"}
            )


def transfer(actor, blueprint, holder):
    require(holder, cleanup=True)
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        blueprint.permissions.filter(level="owner").update(level="player")
        blueprint.permissions.update_or_create(
            holder=holder,
            defaults={
                "holder_name": holder.key[:200],
                "level": "owner",
                "last_played": timezone.now(),
            },
        )


def request_permission(actor, blueprint, reason=""):
    require(actor, write=True)
    reason = text(reason, maximum=2000, empty=True)
    with transaction.atomic():
        blueprint = NPCBlueprint.objects.select_for_update().get(pk=blueprint.pk)
        if blueprint.archived:
            raise NPCError("This NPC is archived.")
        if can_play(actor, blueprint):
            raise NPCError("You already have permission to play this NPC.")
        if blueprint.requests.filter(requester=actor, status="pending").exists():
            raise NPCError("You already have a pending request.")
        request = NPCPermissionRequest.objects.create(
            blueprint=blueprint, requester=actor, requester_name=actor.key[:200], reason=reason
        )
        owners = list(blueprint.permissions.filter(level="owner"))
        days = conf.get("NPCS_IDLE_OWNER_DAYS")
        # Only a sole, still-existing owner qualifies. Deletion or ambiguity
        # requires explicit staff recovery, never silent ownership takeover.
        if days is not None and len(owners) == 1 and owners[0].holder_id:
            owner = owners[0]
            since = owner.last_played or owner.granted_at
            if since <= timezone.now() - timedelta(days=days):
                _resolve_request(request, approved=True, automatic=True)
        recipients = [actor, *[owner.holder for owner in owners if owner.holder_id]]
        transaction.on_commit(
            lambda: _notify(
                recipients,
                f"NPC permission request #{request.pk} for {blueprint.name}: {request.status}.",
            )
        )
        return request


def pending_requests():
    """Return every permission request awaiting an answer, oldest first.

    This only reads and does not check permissions: callers narrow it for non-staff.
    """
    return NPCPermissionRequest.objects.filter(status="pending").order_by("pk")


def pending_request_count():
    """Return how many permission requests await an answer, across all NPCs."""
    return pending_requests().count()


def _resolve_request(request, *, approved, automatic=False):
    if approved:
        if request.requester_id is None:
            raise NPCError("The requester no longer exists.")
        NPCPermission.objects.get_or_create(
            blueprint=request.blueprint,
            holder=request.requester,
            defaults={"holder_name": request.requester_name, "level": "player"},
        )
    request.status = "auto_approved" if automatic else "approved" if approved else "denied"
    request.resolved_at = timezone.now()
    request.save(update_fields=["status", "resolved_at"])


def resolve_request(actor, ref, *, approved):
    try:
        # With its blueprint: the transaction below must start with a write.
        request = NPCPermissionRequest.objects.select_related("blueprint").get(
            pk=int(str(ref).lstrip("#"))
        )
    except (ValueError, NPCPermissionRequest.DoesNotExist) as exc:
        raise NPCError("No permission request matches that id.") from exc
    with transaction.atomic():
        _locked(actor, request.blueprint, manage=True)
        request.refresh_from_db()
        if request.status != "pending":
            raise NPCError("This request is already resolved.")
        _resolve_request(request, approved=approved)
        transaction.on_commit(
            lambda: _notify([request.requester], f"NPC request #{request.pk}: {request.status}.")
        )
        return request


def _notify(characters, message):
    from evennia.utils import logger

    for character in characters:
        if character is not None:
            try:
                character.msg(message)
            except Exception:
                logger.log_trace("NPC notification failed")


def spawn(actor, blueprint):
    try:
        with transaction.atomic():
            blueprint = _locked(actor, blueprint)
            # Read actual persisted location instead of trusting a stale caller.
            fresh_actor = ObjectDB.objects.select_for_update().get(pk=actor.pk)
            room = fresh_actor.location
            if room is None:
                raise NPCError("You need a room to spawn an NPC.")
            if blueprint.kind == "unique" and blueprint.spawns.filter(despawned_at=None).exists():
                raise NPCError("That unique NPC is already spawned.")
            npc = create_object(
                conf.get("NPCS_TYPECLASS"), key=blueprint.name, location=room, home=room
            )
            from .typeclasses import NPCCharacterMixin

            if not isinstance(npc, NPCCharacterMixin):
                raise NPCError("NPCS_TYPECLASS must include NPCCharacterMixin first.")
            npc.db.desc = blueprint.description
            record = NPCSpawnRecord.objects.create(
                blueprint=blueprint,
                spawned_object=npc,
                spawned_object_name=npc.key,
                spawner=actor,
                spawner_name=actor.key[:200],
                room_id_snapshot=room.pk,
                last_active_at=timezone.now(),
                unique_blueprint=blueprint if blueprint.kind == "unique" else None,
            )
            blueprint.permissions.filter(holder=actor).update(last_played=timezone.now())
            return record
    except IntegrityError as exc:
        raise NPCError("That unique NPC is already spawned; refresh and try again.") from exc


def record_for(npc):
    return (
        NPCSpawnRecord.objects.select_related("blueprint", "controller")
        .filter(spawned_object=npc, despawned_at=None)
        .first()
    )


def _receipt(session):
    """Return the session's full-puppet receipt, if it holds one.

    The live receipt stays in Server memory. The Portal overwrites
    ``server_data`` whenever a client renegotiates, for example on a window
    resize, so that copy is read only by a session restored after a reload.
    """
    live = session.ndb.npc_full_receipt
    if live is not None:
        return live or None  # False: cleared, so ignore any older carried copy.
    data = getattr(session, "server_data", None)
    return data.get(_FULL_RECEIPT_KEY) if isinstance(data, dict) else None


def _set_receipt(session, receipt):
    session.ndb.npc_full_receipt = dict(receipt)


def _clear_receipt(session, ticket_id):
    current = _receipt(session)
    if not isinstance(current, dict) or current.get("ticket_id") != ticket_id:
        return False
    session.ndb.npc_full_receipt = False
    data = dict(getattr(session, "server_data", None) or {})
    if data.pop(_FULL_RECEIPT_KEY, None) is not None:
        session.server_data = data
    return True


def carry_receipts(npc):
    """Copy live receipts to the data Evennia hands the Portal for a restart."""
    for session in npc.sessions.all():
        receipt = _receipt(session)
        if receipt:
            data = dict(getattr(session, "server_data", None) or {})
            data[_FULL_RECEIPT_KEY] = dict(receipt)
            session.server_data = data


def _receipt_matches(session, *, record=None, ticket=None, npc_id=None):
    value = _receipt(session)
    if not isinstance(value, dict):
        return False
    if ticket is not None:
        return all(value.get(key) == ticket.get(key) for key in ticket)
    if record is None:
        return False
    account = session.get_account() if callable(getattr(session, "get_account", None)) else None
    expected = {
        "spawn_id": record.pk,
        "npc_id": record.spawned_object_id,
        "controller_id": record.controller_id,
        "epoch": record.control_epoch,
        "mode": "full",
        "account_id": getattr(account, "pk", None),
        "sessid": session.sessid,
    }
    if npc_id is not None:
        expected["npc_id"] = npc_id
    if record.controller_id is None:
        # The original character was deleted. The rest of the receipt still
        # proves whose session this is, and its player must be able to leave;
        # every action separately requires a controller.
        expected.pop("controller_id")
    return all(value.get(key) == expected.get(key) for key in expected)


def _clear_seat_for_binding(npc_id, controller_id, epoch, mode):
    if not apps.is_installed("evennia_posing") or not npc_id:
        return
    from evennia_posing.models import PlaceSeat

    seats = PlaceSeat.objects.filter(character_id=npc_id, portrayal_epoch=epoch)
    if mode in ("", "virtual"):  # Bindings from before control modes are virtual.
        seats = seats.filter(virtual_controller_id=controller_id)
    else:
        seats = seats.filter(virtual_controller__isnull=True)
    seats.delete()


def _snapshot(record):
    return (
        record.pk,
        record.spawned_object_id,
        record.controller_id,
        record.control_epoch,
        record.control_mode,
    )


def _retire_snapshot(snapshot, *, restore=True):
    """Retire only the persisted binding generation named by *snapshot*."""
    spawn_id, npc_id, controller_id, epoch, mode = snapshot
    with transaction.atomic():
        query = NPCSpawnRecord.objects.filter(pk=spawn_id)
        _reserve(query, "control_epoch")
        record = NPCSpawnRecord.objects.filter(
            pk=spawn_id,
            spawned_object_id=npc_id,
            controller_id=controller_id,
            control_epoch=epoch,
            control_mode=mode,
        ).first()
        if record is None:
            return False
        _release(record, restore=restore)
        return True


def find_spawn(actor, ref, *, cleanup=False):
    require(actor, cleanup=cleanup)
    value = str(ref).strip().lstrip("#")
    query = NPCSpawnRecord.objects.filter(despawned_at=None, spawned_object__isnull=False)
    query = (
        query.filter(spawned_object_id=int(value))
        if value.isdecimal()
        else query.filter(spawned_object_name__iexact=value)
    )
    if not is_staff(actor):
        query = query.filter(spawned_object__db_location_id=getattr(actor.location, "pk", None))
    matches = list(query[:2])
    if len(matches) != 1:
        raise NPCError("Choose one spawned NPC by its object #id in this room.")
    return matches[0]


def control(actor, record):
    with transaction.atomic():
        if (
            connection.vendor == "sqlite"
            and NPCSpawnRecord.objects.filter(pk=record.pk).update(control_epoch=F("control_epoch"))
            != 1
        ):
            raise NPCError("That NPC spawn no longer exists.")
        _locked(actor, record.blueprint)
        actor_rows = ObjectDB.objects.filter(pk=actor.pk)
        if connection.vendor == "postgresql":
            actor_rows = actor_rows.select_for_update(no_key=True)
        elif connection.features.has_select_for_update:
            actor_rows = actor_rows.select_for_update()
        actor_rows.get()
        # Do not join nullable spawned_object into SELECT FOR UPDATE. PostgreSQL
        # cannot lock the nullable side of that outer join.
        spawn_rows = NPCSpawnRecord.objects.filter(pk=record.pk)
        if connection.vendor == "postgresql":
            spawn_rows = spawn_rows.select_for_update(no_key=True)
        elif connection.features.has_select_for_update:
            spawn_rows = spawn_rows.select_for_update()
        record = spawn_rows.get()
        npc = ObjectDB.objects.filter(pk=record.spawned_object_id).first()
        actor_location_id = (
            ObjectDB.objects.filter(pk=actor.pk).values_list("db_location_id", flat=True).first()
        )
        npc_location_id = (
            ObjectDB.objects.filter(pk=record.spawned_object_id)
            .values_list("db_location_id", flat=True)
            .first()
        )
        if record.despawned_at or npc is None or npc_location_id != actor_location_id:
            raise NPCError("The NPC must be active in your room.")
        if record.controller_id and record.controller_id != actor.pk:
            raise NPCError("Someone is already playing this NPC.")
        if record.control_mode in {"entering_full", "full"} or npc.account:
            raise NPCError("This NPC is fully puppeted; its player must return first.")
        same_virtual = bool(
            record.controller_id == actor.pk and record.control_mode in ("", "virtual")
        )
        old_ids = list(
            NPCSpawnRecord.objects.filter(controller=actor)
            .exclude(pk=record.pk)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        for old_id in old_ids:
            old_rows = NPCSpawnRecord.objects.filter(pk=old_id)
            if connection.vendor == "postgresql":
                old_rows = old_rows.select_for_update(no_key=True)
            elif connection.features.has_select_for_update:
                old_rows = old_rows.select_for_update()
            old = old_rows.first()
            if old and old.controller_id == actor.pk:
                _release(old)
        if not same_virtual:
            _clear_seat_for_binding(
                record.spawned_object_id,
                record.controller_id,
                record.control_epoch,
                record.control_mode or "virtual",
            )
            record.control_epoch += 1
        record.controller = actor
        record.controller_name = actor.key[:200]
        record.control_mode = "virtual"
        record.last_active_at = timezone.now()
        record.save(
            update_fields=[
                "controller",
                "controller_name",
                "control_epoch",
                "control_mode",
                "last_active_at",
            ]
        )
        record.blueprint.permissions.filter(holder=actor).update(last_played=timezone.now())
        return npc


def controlled(actor, session=None):
    """Revalidate every action, including after movement, revocation or reload."""
    if actor.tags.has("npc", category="npc_system"):
        record = record_for(actor)
        if not record or not record.controller:
            raise NPCError("This NPC is no longer controlled. Use +npc/unfullpuppet.")
        snapshot = _snapshot(record)
        player = record.controller
        if record.control_mode == "entering_full":
            raise NPCError("The NPC puppet handoff is still in progress.")
        if record.control_mode == "full":
            # Combat and other partners resolve the subject from the character
            # alone. Without a named session, any live one holding this
            # generation's exact receipt will do.
            candidates = [session] if session is not None else list(actor.sessions.all())
            if not any(
                getattr(candidate, "puppet", None) == actor
                and _receipt_matches(candidate, record=record, npc_id=actor.pk)
                for candidate in candidates
            ):
                raise NPCError("This full NPC puppet has no matching session receipt.")
        if (
            record.control_epoch == 0
            and record.control_mode == ""
            and session is not None
            and getattr(session, "puppet", None) == actor
        ):
            raise NPCError("This older full puppet can only be returned with +npc/unfullpuppet.")
        # A freeze only refuses the action. Losing permission ends the binding.
        require(player, write=True)
        if not can_play(player, record.blueprint):
            _retire_snapshot(snapshot)
            raise NPCError("Your permission to play this NPC has ended.")
        return actor, player
    record = (
        NPCSpawnRecord.objects.select_related("spawned_object", "blueprint")
        .filter(controller=actor, despawned_at=None)
        .first()
    )
    if record is None:
        return None, actor
    snapshot = _snapshot(record)
    if record.control_mode not in ("", "virtual"):
        raise NPCError("Your NPC portrayal is changing. Please try again.")
    require(actor, write=True)
    npc = record.spawned_object
    npc_location_id = (
        ObjectDB.objects.filter(pk=record.spawned_object_id)
        .values_list("db_location_id", flat=True)
        .first()
    )
    actor_location_id = (
        ObjectDB.objects.filter(pk=actor.pk).values_list("db_location_id", flat=True).first()
    )
    if npc is None or npc_location_id != actor_location_id or not can_play(actor, record.blueprint):
        _retire_snapshot(snapshot)
        raise NPCError("NPC portrayal ended: location or permission changed.")
    return npc, actor


def attribution(npc):
    from evennia.utils.ansi import strip_ansi

    def label(value):
        value = strip_ansi(value).replace("<", "").replace(">", "")
        value = "".join(c for c in value if c.isprintable())
        return value if len(value) <= 100 else value[:97] + "..."

    record = record_for(npc)
    if record and record.controller_id:
        return f"{label(npc.key)} (NPC, played by {label(record.controller_name)})"
    return f"{label(npc.key)} (NPC)"


def place_seat_is_current(seat, *, room_id):
    """Validate a persisted NPC Place seat against its current generation."""
    if not seat or not seat.character_id or seat.character_id is None:
        return False
    row = (
        NPCSpawnRecord.objects.filter(
            spawned_object_id=seat.character_id,
            despawned_at__isnull=True,
        )
        .select_related("blueprint", "controller")
        .first()
    )
    if row is None or row.spawned_object_id is None:
        return False
    facts = ObjectDB.objects.filter(pk__in=[row.spawned_object_id, row.controller_id]).values_list(
        "pk", "db_location_id"
    )
    locations = dict(facts)
    if locations.get(row.spawned_object_id) != room_id:
        return False
    if row.blueprint.archived or row.controller_id is None:
        return False
    if seat.portrayal_epoch != row.control_epoch:
        return False
    try:
        # A freeze stops the NPC from acting, but it still occupies its seat.
        require(row.controller)
    except NPCError:
        return False
    if not can_play(row.controller, row.blueprint):
        return False

    if seat.virtual_controller_id is not None:
        return bool(
            seat.virtual_controller_id == row.controller_id
            and row.control_mode in ("", "virtual")
            and locations.get(row.controller_id) == room_id
        )

    if row.control_mode != "full":
        return False
    npc = ObjectDB.objects.filter(pk=row.spawned_object_id).first()
    return bool(
        npc
        and any(
            getattr(session, "puppet", None) == npc
            and _receipt_matches(session, record=row, npc_id=npc.pk)
            for session in list(npc.sessions.all())
        )
    )


def place_delivery_recipient(room, seat):
    """Return current, authorized NPC endpoints for one Place seat.

    Each result is ``(receiving_character, session)``. Virtual seats resolve
    to the live controller session; full seats resolve to the exact NPC puppet
    session. This is a read only posture check for Places delivery.
    """
    if not place_seat_is_current(seat, room_id=room.pk):
        return ()
    row = (
        NPCSpawnRecord.objects.filter(
            spawned_object_id=seat.character_id, despawned_at__isnull=True
        )
        .select_related("controller")
        .first()
    )
    if row is None:
        return ()
    if seat.virtual_controller_id is not None:
        recipient = row.controller
        sessions = list(recipient.sessions.all()) if recipient else []
    else:
        recipient = seat.character
        sessions = list(recipient.sessions.all())
    return tuple(
        (recipient, session)
        for session in sessions
        if getattr(session, "puppet", None) == recipient
        and (
            seat.virtual_controller_id is not None
            or _receipt_matches(session, record=row, npc_id=recipient.pk)
        )
    )


@contextmanager
def reserve_place_binding(actor, session):
    """Reserve and validate the NPC generation before a Places room writer.

    Candidate discovery is read only and occurs before the transaction. The
    transaction first reserves the selected spawn on SQLite; PostgreSQL locks
    the candidate blueprint, then only the intended spawn row. It yields a
    generation snapshot and keeps the reservation until the caller exits.
    """
    if actor is None or not getattr(actor, "pk", None):
        raise NPCError("A character is required for NPC Places actions.")
    is_npc = actor.tags.has("npc", category="npc_system")
    candidates = NPCSpawnRecord.objects.filter(despawned_at__isnull=True)
    if is_npc:
        candidates = candidates.filter(spawned_object_id=actor.pk)
    else:
        candidates = candidates.filter(controller_id=actor.pk)
    candidate = (
        candidates.values(
            "pk",
            "blueprint_id",
            "spawned_object_id",
            "controller_id",
            "control_epoch",
            "control_mode",
        )
        .order_by("pk")
        .first()
    )
    if candidate is None:
        if is_npc:
            raise NPCError("This NPC no longer has an active portrayal binding.")
        yield None
        return

    try:
        with transaction.atomic():
            if connection.vendor == "sqlite":
                reserved = NPCSpawnRecord.objects.filter(pk=candidate["pk"])
                if reserved.update(control_epoch=F("control_epoch")) != 1:
                    raise NPCError("The NPC binding changed. Please try again.")
            else:
                if connection.vendor == "postgresql":
                    blueprint_rows = NPCBlueprint.objects.filter(pk=candidate["blueprint_id"])
                    list(blueprint_rows.select_for_update(no_key=True).values_list("pk", flat=True))
                    lock_kwargs = {"of": ("self",), "no_key": True}
                elif connection.features.has_select_for_update:
                    lock_kwargs = {}
                else:
                    raise NPCError("NPC Places actions are unavailable on this database backend.")
                list(
                    NPCSpawnRecord.objects.filter(pk=candidate["pk"])
                    .select_for_update(**lock_kwargs)
                    .values_list("pk", flat=True)
                )

            record = (
                NPCSpawnRecord.objects.filter(pk=candidate["pk"], despawned_at__isnull=True)
                .select_related("blueprint", "spawned_object", "controller")
                .first()
            )
            if record is None or record.spawned_object_id is None or record.controller_id is None:
                raise NPCError("The NPC portrayal binding ended. Please try again.")
            npc = record.spawned_object
            controller = record.controller
            if (
                record.blueprint.archived
                or record.blueprint_id != candidate["blueprint_id"]
                or record.spawned_object_id != candidate["spawned_object_id"]
                or record.controller_id != candidate["controller_id"]
                or record.control_epoch != candidate["control_epoch"]
                or record.control_mode != candidate["control_mode"]
            ):
                raise NPCError("The NPC portrayal binding changed. Please try again.")
            require(controller, write=True)
            if not can_play(controller, record.blueprint):
                raise NPCError("Your permission to play this NPC has ended.")
            account = (
                session.get_account()
                if session and callable(getattr(session, "get_account", None))
                else None
            )
            if session is None or account is None:
                raise NPCError("Use the session that is currently controlling this character.")
            npc_location_id = (
                ObjectDB.objects.filter(pk=npc.pk).values_list("db_location_id", flat=True).first()
            )
            controller_location_id = (
                ObjectDB.objects.filter(pk=controller.pk)
                .values_list("db_location_id", flat=True)
                .first()
            )
            if npc_location_id is None or npc_location_id != controller_location_id:
                raise NPCError("The NPC and its controller must be in the same room.")
            if is_npc:
                if actor.pk != npc.pk or record.control_mode != "full":
                    raise NPCError("Only an exact full puppet can use the NPC's Places commands.")
                if session.puppet != npc or not _receipt_matches(
                    session, record=record, npc_id=npc.pk
                ):
                    raise NPCError("This full NPC session has no matching receipt.")
            else:
                if record.controller_id != actor.pk or record.control_mode not in ("", "virtual"):
                    raise NPCError("Use the exact session that is portraying this NPC virtually.")
                if session.puppet != actor:
                    raise NPCError("This session is not currently puppeting your character.")
            binding = PlaceBinding(
                npc=npc,
                controller=controller,
                spawn_id=record.pk,
                epoch=record.control_epoch,
                mode=record.control_mode or "virtual",
                session=session,
                attribution=attribution(npc),
            )
            yield binding
    except DatabaseError as exc:
        cause = getattr(exc, "__cause__", None)
        if any(
            getattr(error, key, None) == "55P03"
            for error in (exc, cause)
            for key in ("pgcode", "sqlstate")
        ):
            raise NPCError("NPC portrayal is busy. Please try again.") from None
        raise


def portray(actor, body, *, pose_type="pose", session=None):
    npc, player = controlled(actor, session)
    if npc is None:
        raise NPCError("Choose an NPC with +npc/puppet first.")
    from evennia_links.communication import denial

    blocked = denial(player, "room", npc.location)
    if blocked:
        raise NPCError(blocked)
    body = text(body, maximum=10000)
    name = attribution(npc)
    rendered = (
        f'{name} says, "{body}"'
        if pose_type == "say"
        else f"{name}: {body}"
        if pose_type == "emit"
        else f"{name}{'' if pose_type == 'semipose' else ' '}{body}"
    )
    if npc.location is None:
        raise NPCError("The NPC has no location.")
    from .integrations import require_scene_access

    require_scene_access(npc, player)
    note_activity(npc, player)
    with room_lines.marked(about=(player,)):
        npc.location.msg_contents(
            text=("{npc_text}", {"type": "pose"}), mapping={"npc_text": rendered}, from_obj=npc
        )
    # NPCs use their own signal, so host PC activity hooks cannot accidentally
    # award RP XP or lock/spend a chargen build for virtual portrayal.
    from .signals import npc_pose_recorded

    npc.attributes.add("last_pose_time", timezone.now().timestamp())
    npc.attributes.add("last_pose_text", rendered)
    npc_pose_recorded.send_robust(
        sender=type(npc),
        npc=npc,
        actor=player,
        text=rendered,
        pose_type="pose" if pose_type == "semipose" else pose_type,
    )
    return rendered


def note_activity(npc, actor):
    now = timezone.now()
    record = record_for(npc)
    if record:
        NPCSpawnRecord.objects.filter(pk=record.pk).update(last_active_at=now)
        record.blueprint.permissions.filter(holder=actor).update(last_played=now)


def _return_retired_session(npc, player, session, ticket_id):
    """Return only the session whose exact retired receipt is still present."""
    if not _clear_receipt(session, ticket_id):
        return
    account = session.get_account() if callable(getattr(session, "get_account", None)) else None
    if account is None:
        return
    if npc is not None and getattr(session, "puppet", None) == npc:
        account.unpuppet_object(session)
    if getattr(session, "puppet", None) is None and player and player.access(account, "puppet"):
        account.puppet_object(session, player)


def _release(record, *, restore=True):
    """Retire this binding generation and defer any full-puppet return to commit."""
    npc = record.spawned_object
    player = record.controller
    old_epoch = record.control_epoch
    old_mode = record.control_mode
    receipt_sessions = []
    if restore and npc is not None and old_mode in {"entering_full", "full"}:
        for session in list(npc.sessions.all()):
            value = _receipt(session)
            if (
                isinstance(value, dict)
                and value.get("spawn_id") == record.pk
                and value.get("npc_id") == record.spawned_object_id
                and record.controller_id in (None, value.get("controller_id"))
                and value.get("epoch") == old_epoch
                and value.get("mode") == "full"
            ):
                receipt_sessions.append((session, value.get("ticket_id")))
    _clear_seat_for_binding(record.spawned_object_id, record.controller_id, old_epoch, old_mode)
    record.controller = None
    record.controller_name = ""
    record.control_epoch = old_epoch + 1
    record.control_mode = ""
    record.save(update_fields=["controller", "controller_name", "control_epoch", "control_mode"])
    if receipt_sessions:
        transaction.on_commit(
            lambda npc=npc, player=player, items=tuple(receipt_sessions): [
                _return_retired_session(npc, player, session, ticket_id)
                for session, ticket_id in items
            ]
        )


def release(actor):
    require(actor, cleanup=True)
    with transaction.atomic():
        rows = NPCSpawnRecord.objects.filter(controller=actor)
        _reserve(rows, "control_epoch")
        for record in rows.order_by("pk"):
            _release(record)


def release_npc(npc, session=None, *, restore=True):
    """Retire the exact full binding whose stock unpuppet just occurred."""
    record = NPCSpawnRecord.objects.filter(spawned_object_id=npc.pk).first()
    if record is None:
        return False
    if session is not None:
        value = _receipt(session)
        if not isinstance(value, dict) or not _receipt_matches(
            session, record=record, npc_id=npc.pk
        ):
            account = (
                session.get_account() if callable(getattr(session, "get_account", None)) else None
            )
            controller = record.controller
            if not (
                record.control_epoch == 0
                and record.control_mode == ""
                and getattr(session, "puppet", None) == npc
                and controller is not None
                and account is not None
                and getattr(controller, "account", None) == account
            ):
                return False
            return _retire_snapshot(_snapshot(record), restore=False)
    retired = _retire_snapshot(_snapshot(record), restore=restore)
    if retired and session is not None and not restore:
        value = _receipt(session)
        if isinstance(value, dict):
            _clear_receipt(session, value.get("ticket_id"))
    return retired


def despawn(actor, record):
    with transaction.atomic():
        spawn_rows = NPCSpawnRecord.objects.filter(pk=record.pk)
        _reserve(NPCBlueprint.objects.filter(pk=record.blueprint_id), "updated_at")
        _reserve(spawn_rows, "control_epoch")
        require(actor, cleanup=True)
        record = spawn_rows.get()
        if actor.pk not in (record.spawner_id, record.controller_id) and not can_manage(
            actor, record.blueprint
        ):
            raise NPCError("Only the spawner, controller, owner or staff may despawn this NPC.")
        _despawn(record)


def _despawn(record):
    if record.despawned_at:
        return
    npc = record.spawned_object
    if npc is not None and connection.features.has_select_for_update:
        # Deletion needs this row. A move locks it before clearing a seat, so
        # take it before _release does the same.
        list(ObjectDB.objects.filter(pk=npc.pk).select_for_update().values_list("pk", flat=True))
    _release(record)
    record.despawned_at = timezone.now()
    record.unique_blueprint = None
    record.save(update_fields=["despawned_at", "unique_blueprint"])
    if npc is not None and npc.delete() is False:
        raise NPCError("The host refused to delete this NPC.")


def archive(actor, blueprint, *, archived=True):
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        spawns = blueprint.spawns.filter(despawned_at=None)
        _reserve(spawns, "control_epoch")
        for record in spawns.order_by("pk"):
            _despawn(record)
        blueprint.archived = archived
        blueprint.save(update_fields=["archived", "updated_at"])


def maintain():
    """Periodic fallback; last NPC or live spawner activity keeps a spawn alive."""
    seconds = conf.get("NPCS_SPAWN_IDLE_SECONDS")
    cutoff = timezone.now() - timedelta(seconds=seconds) if seconds else None
    count = 0
    for candidate in NPCSpawnRecord.objects.filter(despawned_at=None).select_related(
        "spawner", "spawned_object"
    ):
        with transaction.atomic():
            spawn_rows = NPCSpawnRecord.objects.filter(pk=candidate.pk)
            _reserve(NPCBlueprint.objects.filter(pk=candidate.blueprint_id), "updated_at")
            _reserve(spawn_rows, "control_epoch")
            record = spawn_rows.get()
            if record.despawned_at:
                continue
            sessions = []
            for character in (record.spawner, record.spawned_object):
                if character is not None:
                    sessions.extend(character.sessions.all())
            timestamps = [getattr(session, "cmd_last_visible", 0) for session in sessions]
            if timestamps and max(timestamps) > record.last_active_at.timestamp():
                record.last_active_at = timezone.datetime.fromtimestamp(
                    max(timestamps), tz=timezone.get_current_timezone()
                )
                record.save(update_fields=["last_active_at"])
            if record.spawned_object_id is None or (cutoff and record.last_active_at < cutoff):
                _despawn(record)
                count += 1
    return count


def full_puppet(actor, record, session):
    if not conf.get("NPCS_ALLOW_FULL_PUPPET"):
        raise NPCError("Full puppeting is disabled; use +npc/puppet.")
    account = actor.account
    if not account or not session or session.get_account() != account or session.puppet != actor:
        raise NPCError("Full puppeting requires your active character session.")
    npc = control(actor, record)
    original_room = actor.location
    record, ticket = _begin_full_handoff(actor, npc, account, session)
    _FULL_IN_FLIGHT.add(record.pk)
    npc.ndb.npc_puppet_token = dict(ticket)
    succeeded = False
    try:
        account.puppet_object(session, npc)
        if session.puppet != npc:
            raise NPCError("The account could not switch to the NPC.")
        # The player's dormant character remains visible. Ordinary Evennia
        # unpuppeting stashes PCs off-grid; this is an intentional cameo switch.
        actor.location = original_room
        _finalize_full_handoff(ticket, npc, session)
        succeeded = True
    except Exception:
        _retire_snapshot(
            (
                ticket["spawn_id"],
                ticket["npc_id"],
                ticket["controller_id"],
                ticket["epoch"],
                "entering_full",
            )
        )
        if session.puppet != actor and actor.access(account, "puppet"):
            account.puppet_object(session, actor)
        _clear_receipt(session, ticket["ticket_id"])
        raise
    finally:
        token = npc.ndb.npc_puppet_token
        if isinstance(token, dict) and token.get("ticket_id") == ticket["ticket_id"]:
            npc.ndb.npc_puppet_token = None
        _FULL_TICKETS.pop(ticket["ticket_id"], None)
        _FULL_IN_FLIGHT.discard(record.pk)
        if not succeeded:
            _clear_receipt(session, ticket["ticket_id"])
    return npc


def _begin_full_handoff(actor, npc, account, session):
    """Persist the new generation and its exact stock-sync receipt."""
    with transaction.atomic():
        query = NPCSpawnRecord.objects.filter(spawned_object_id=npc.pk, despawned_at=None)
        _reserve(query, "control_epoch")
        record = query.first()
        if (
            record is None
            or record.controller_id != actor.pk
            or record.control_mode != "virtual"
            or record.spawned_object_id != npc.pk
        ):
            raise NPCError("The virtual NPC binding changed before full puppeting.")
        old_epoch = record.control_epoch
        _clear_seat_for_binding(npc.pk, actor.pk, old_epoch, "virtual")
        record.control_epoch = old_epoch + 1
        record.control_mode = "entering_full"
        record.save(update_fields=["control_epoch", "control_mode"])
        ticket = {
            "spawn_id": record.pk,
            "npc_id": npc.pk,
            "controller_id": actor.pk,
            "epoch": record.control_epoch,
            "mode": "full",
            "account_id": account.pk,
            "sessid": session.sessid,
            "ticket_id": uuid4().hex,
        }
        _set_receipt(session, ticket)
        _FULL_TICKETS[ticket["ticket_id"]] = {"ticket": dict(ticket), "consumed": False}
        return record, ticket


def _finalize_full_handoff(ticket, npc, session):
    """Finalize only the persisted pending generation and matching session."""
    if getattr(session, "puppet", None) != npc or not _receipt_matches(session, ticket=ticket):
        raise NPCError("The full puppet session receipt no longer matches.")
    with transaction.atomic():
        query = NPCSpawnRecord.objects.filter(pk=ticket["spawn_id"])
        _reserve(query, "control_epoch")
        record = query.filter(
            spawned_object_id=ticket["npc_id"],
            controller_id=ticket["controller_id"],
            control_epoch=ticket["epoch"],
            control_mode="entering_full",
            despawned_at__isnull=True,
        ).first()
        if record is None or not _receipt_matches(session, ticket=ticket):
            raise NPCError("The NPC binding changed before full puppeting completed.")
        record.control_mode = "full"
        record.save(update_fields=["control_mode"])


def consume_full_puppet_token(npc, account, session):
    token = npc.ndb.npc_puppet_token
    if not isinstance(token, dict) or session is None:
        return False
    ticket_id = token.get("ticket_id")
    pending = _FULL_TICKETS.get(ticket_id)
    if (
        not ticket_id
        or pending is None
        or pending["consumed"]
        or not _receipt_matches(session, ticket=token)
        or token.get("account_id") != account.pk
        or token.get("sessid") != session.sessid
    ):
        return False
    record = (
        NPCSpawnRecord.objects.filter(
            pk=token.get("spawn_id"),
            spawned_object_id=npc.pk,
            controller_id=token.get("controller_id"),
            control_epoch=token.get("epoch"),
            control_mode="entering_full",
            despawned_at__isnull=True,
        )
        .select_related("blueprint", "controller")
        .first()
    )
    if record is None or record.controller_id is None:
        return False
    try:
        require(record.controller, write=True)
    except NPCError:
        return False
    if not can_play(record.controller, record.blueprint):
        return False
    pending["consumed"] = True
    current = npc.ndb.npc_puppet_token
    if isinstance(current, dict) and current.get("ticket_id") == ticket_id:
        npc.ndb.npc_puppet_token = None
    return True


def return_from_full(npc, session):
    record = record_for(npc)
    if not record or not npc.account or session not in npc.sessions.all():
        raise NPCError("You are not fully puppeting this NPC.")
    if record.control_mode == "" and record.control_epoch == 0:
        controller = record.controller
        account = session.get_account() if callable(getattr(session, "get_account", None)) else None
        if (
            getattr(session, "puppet", None) != npc
            or controller is None
            or account is None
            or getattr(controller, "account", None) != account
            or not controller.access(account, "puppet")
        ):
            raise NPCError("This older full puppet cannot be safely returned to its controller.")
        account.unpuppet_object(session)
        if session.puppet is None:
            account.puppet_object(session, controller)
        if session.puppet != controller:
            raise NPCError("The account could not return to the original character.")
        return
    if record.control_mode != "full" or not _receipt_matches(session, record=record, npc_id=npc.pk):
        raise NPCError("You are not fully puppeting this NPC.")
    if not release_npc(npc, session=session):
        raise NPCError("The full NPC binding changed. Please try again.")


def reconcile_full_bindings():
    """Reconcile both pending and committed full bindings after Portal sync."""
    from evennia import SESSION_HANDLER

    sessions = list(SESSION_HANDLER.get_sessions())
    count = 0
    for candidate in NPCSpawnRecord.objects.filter(control_mode__in=("entering_full", "full")):
        if candidate.pk in _FULL_IN_FLIGHT:
            continue
        record = NPCSpawnRecord.objects.filter(pk=candidate.pk).first()
        if record is None or record.control_mode not in {"entering_full", "full"}:
            continue
        exact = [
            session
            for session in sessions
            if getattr(getattr(session, "puppet", None), "pk", None) == record.spawned_object_id
            and _receipt_matches(session, record=record, npc_id=record.spawned_object_id)
        ]
        if exact:
            if record.control_mode == "entering_full":
                with transaction.atomic():
                    locked = (
                        NPCSpawnRecord.objects.select_for_update()
                        .filter(
                            pk=record.pk,
                            control_mode="entering_full",
                            control_epoch=record.control_epoch,
                            controller_id=record.controller_id,
                        )
                        .first()
                    )
                    if locked:
                        locked.control_mode = "full"
                        locked.save(update_fields=["control_mode"])
            continue
        if _retire_snapshot(_snapshot(record)):
            count += 1
    return count


def edit_profile(actor, blueprint, data):
    require(actor, write=True)
    if not runtime("NPCS_COMBAT_PROFILES_REVEALED"):
        raise NPCError("NPC combat profiles are not available yet.")
    keys = {
        "target_policy",
        "action_weights",
        "special_moves",
        "reaction_policy",
        "boss_check_schedule",
    }
    if (
        not isinstance(data, dict)
        or not data
        or data.keys() - keys
        or len(json.dumps(data)) > 20000
    ):
        raise NPCError("Use a combat profile mapping with documented keys.")
    if "target_policy" in data:
        data["target_policy"] = text(data["target_policy"], maximum=100)
    if "action_weights" in data:
        weights = data["action_weights"]
        if (
            not isinstance(weights, dict)
            or any(
                not isinstance(k, str) or type(v) is not int or v < 0 for k, v in weights.items()
            )
            or (weights and not any(weights.values()))
        ):
            raise NPCError("Action weights must be nonnegative integers, with a positive total.")
        data["action_weights"] = {text(k, maximum=100): v for k, v in weights.items()}
    if "special_moves" in data:
        data["special_moves"] = validate_abilities(data["special_moves"])
    if "reaction_policy" in data and not isinstance(data["reaction_policy"], dict):
        raise NPCError("Reaction policy must be a mapping.")
    if "boss_check_schedule" in data:
        schedule = data["boss_check_schedule"]
        if not isinstance(schedule, list) or any(
            type(turn) is not int or turn < 1 for turn in schedule
        ):
            raise NPCError("Boss check schedule must list positive turn numbers.")
        data["boss_check_schedule"] = sorted(set(schedule))
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        profile, _ = NPCCombatProfile.objects.get_or_create(blueprint=blueprint)
        for key, value in data.items():
            setattr(profile, key, value)
        profile.save()
        return profile


def edit_profile_field(actor, blueprint, field, value):
    """Set a scalar/list field or one named mapping entry, without command-line JSON.

    An empty value clears a list or mapping, or removes a mapping entry.
    Mapping merges happen under the same blueprint lock as other profile edits.
    """
    require(actor, write=True)
    if not runtime("NPCS_COMBAT_PROFILES_REVEALED"):
        raise NPCError("NPC combat profiles are not available yet.")
    if any(c in value for c in ("{", "}", "[", "]", ";", "~", "|")):
        raise NPCError("Set one profile field at a time; use plain values.")
    key, dot, entry = field.partition(".")
    items = [part.strip() for part in value.split(",")] if value else []
    if any(not item for item in items):
        raise NPCError("Give a comma-separated list without empty entries.")
    with transaction.atomic():
        blueprint = _locked(actor, blueprint, manage=True)
        profile, _ = NPCCombatProfile.objects.get_or_create(blueprint=blueprint)
        if key in {"action_weights", "reaction_policy"}:
            if not dot:
                if value:
                    raise NPCError("Name a mapping entry, for example action_weights.standard.")
                parsed = {}
            else:
                if not entry or "." in entry:
                    raise NPCError("Name one profile mapping entry.")
                parsed = dict(getattr(profile, key))
                if key == "action_weights":
                    if value and (not value.isascii() or not value.isdigit()):
                        raise NPCError("Action weights must be nonnegative whole numbers.")
                    converted = int(value) if value else None
                else:
                    choices = {
                        "appetite": ("cautious", "balanced", "bold"),
                        "rps_appetite": ("cautious", "balanced", "bold"),
                        "preferred_reaction": ("evade", "resist", "overpower"),
                    }
                    if entry == "preferred_moves":
                        converted = validate_abilities(items)
                    elif entry not in choices or (value and value not in choices[entry]):
                        raise NPCError("Choose a documented reaction policy field and value.")
                    else:
                        converted = value
                if value:
                    parsed[entry] = converted
                else:
                    parsed.pop(entry, None)
        elif dot:
            raise NPCError("Only action_weights and reaction_policy have mapping entries.")
        elif key == "target_policy":
            parsed = value
        elif key == "special_moves":
            parsed = validate_abilities(items)
        elif key == "boss_check_schedule":
            if any(not item.isascii() or not item.isdigit() for item in items):
                raise NPCError("Boss check schedule must list positive turn numbers.")
            parsed = [int(item) for item in items]
        else:
            raise NPCError("Unknown NPC combat profile field.")
        return edit_profile(actor, blueprint, {key: parsed})


def partner_model(setting, model):
    label = conf.get(setting)
    cfg = next((cfg for cfg in apps.get_app_configs() if cfg.label == label), None)
    return cfg.get_model(model) if cfg else None


def link_plot(actor, blueprint, ref, *, unlink=False):
    model = partner_model("NPCS_PLOTS_APP_LABEL", "PlotThread")
    if model is None:
        raise NPCError("Plots are not installed.")
    with transaction.atomic():
        blueprint = _locked(actor, blueprint)
        try:
            thread = model.objects.get(plot_number=int(str(ref).lstrip("#")))
        except (ValueError, model.DoesNotExist) as exc:
            raise NPCError("No accessible plot matches that id.") from exc
        if not thread.can_link(actor):
            raise NPCError("No accessible plot matches that id.")
        if unlink:
            if not can_manage(actor, blueprint):
                raise NPCError("Only the NPC owner or staff may unlink it.")
            PlotNPCLink.objects.filter(blueprint=blueprint, thread_id=thread.pk).delete()
        else:
            PlotNPCLink.objects.get_or_create(
                blueprint=blueprint,
                thread_id=thread.pk,
                defaults={"linked_by_id_snapshot": actor.pk},
            )
        return thread


def history(actor, blueprint):
    require(actor)
    from .integrations import visible_scene

    lines = []
    for record in blueprint.spawns.all()[:50]:
        lines.append(
            f"Spawn #{record.pk}: {record.spawned_at.date()} by {record.spawner_name} ({'despawned' if record.despawned_at else 'active'})"
        )
        for appearance in record.scenes.all():
            scene = visible_scene(actor, appearance.scene_id)
            if scene:
                lines.append(f"  Scene #{scene.scene_number}: {scene.title}")
    return lines
