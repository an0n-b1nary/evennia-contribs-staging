# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Private consent and one-roll resolution for two-character contests."""

import logging
from dataclasses import dataclass

from django.apps import apps
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone
from evennia.accounts.models import AccountDB
from evennia.objects.models import ObjectDB

from evennia_links.guests import is_guest
from evennia_links.transactions import atomic_objects
from evennia_rp_contest import conf, narration, services, signals
from evennia_rp_contest.models import CheckRecord, OpposedInvitation
from evennia_rp_contest.parsing import ContestError, limited
from evennia_rp_rules.checks import Check, CheckError, resolve_check

MESSAGE_TYPE = {"type": "rp_test"}
PRIVATE_UNAVAILABLE = "That contest is unavailable."
logger = logging.getLogger("evennia")


@dataclass(frozen=True)
class Participant:
    subject: object
    controller: object
    account_id: int | None
    spawn_id: int | None = None
    blueprint_id: int | None = None

    @property
    def subject_id(self):
        return getattr(self.subject, "pk", None)

    @property
    def controller_id(self):
        return getattr(self.controller, "pk", None)


def _tagged_npc(obj):
    tags = getattr(obj, "tags", None)
    return bool(tags and tags.has("npc", category="npc_system"))


def _npc_services(*, required=False):
    label = conf.get("RP_CONTEST_NPCS_APP_LABEL")
    if not apps.is_installed(label) and not any(
        cfg.label == label for cfg in apps.get_app_configs()
    ):
        if required:
            raise ContestError("That character can no longer be played.")
        return None
    from evennia_npcs import services as npc_services

    return npc_services


def _linked_account_ids(controller):
    if controller is None or not getattr(controller, "pk", None):
        return set()
    from evennia_links.characters import account_ids

    return set(account_ids(controller))


def _account_id(controller, session=None):
    """Resolve only an account that actually lists this controller as playable."""
    linked = _linked_account_ids(controller)
    if session is not None:
        try:
            account = session.get_account()
        except (AttributeError, RuntimeError):
            account = None
        return account.pk if account is not None and account.pk in linked else None
    if controller is not None and getattr(controller, "pk", None):
        return next(iter(linked)) if len(linked) == 1 else None
    return None


def _active_account_id(character):
    """Find the unique linked account with a currently authorized delivery route."""
    candidates = [
        account_id
        for account_id in _linked_account_ids(character)
        if _has_live_session(character, account_id=account_id)
    ]
    return candidates[0] if len(candidates) == 1 else None


def _persisted_room_id(obj):
    """Read location state without trusting Evennia's idmapped object cache."""
    if obj is None or not getattr(obj, "pk", None):
        return None
    return ObjectDB.objects.filter(pk=obj.pk).values_list("db_location_id", flat=True).first()


def _require_character(obj):
    from evennia.objects.objects import DefaultCharacter

    if (
        obj is None
        or not getattr(obj, "pk", None)
        or not obj.is_typeclass(DefaultCharacter, exact=False)
    ):
        raise ContestError("Choose a character for the contest.")


def _require_session(session, *, account, puppet):
    if (
        session is None
        or account is None
        or session.get_account() != account
        or session.puppet != puppet
        or session not in puppet.sessions.all()
    ):
        raise ContestError("That NPC portrayal is no longer authorized.")


def _npc_record(npc):
    npc_services = _npc_services(required=True)
    record = npc_services.record_for(npc)
    if record is None or record.despawned_at or not record.spawned_object_id:
        raise ContestError("That NPC is no longer active.")
    return npc_services, record


def _validate_npc(npc, controller, record, *, session=None, require_session=False):
    npc_services, fresh = _npc_record(npc)
    if fresh.pk != record.pk or fresh.controller_id not in (None, controller.pk):
        raise ContestError("That NPC portrayal changed. Try again.")
    try:
        npc_services.require(controller, write=True)
    except npc_services.NPCError as exc:
        raise ContestError("You may no longer play that NPC.") from exc
    if not npc_services.can_play(controller, fresh.blueprint):
        raise ContestError("You may no longer play that NPC.")
    if getattr(npc, "account", None):
        if not require_session:
            raise ContestError("That NPC is fully puppeted by someone else.")
        _require_session(session, account=npc.account, puppet=npc)
        if _account_id(controller, session) != npc.account.pk:
            raise ContestError("That NPC portrayal is no longer authorized.")
    try:
        from evennia_npcs.integrations import require_scene_access

        require_scene_access(npc, controller)
    except npc_services.NPCError as exc:
        raise ContestError("You may not use that NPC in this scene.") from exc
    return fresh


def _live_virtual_record(controller):
    npc_services = _npc_services()
    if npc_services is None:
        return None
    from evennia_npcs.models import NPCSpawnRecord

    records = list(
        NPCSpawnRecord.objects.filter(
            controller_id=controller.pk,
            despawned_at__isnull=True,
            spawned_object__isnull=False,
        )
        .select_related("blueprint", "spawned_object")
        .order_by("pk")[:2]
    )
    if len(records) > 1:
        raise ContestError("Your NPC portrayal changed. Choose it again before contesting.")
    return records[0] if len(records) == 1 else None


def _participant_for_caller(caller, *, session=None):
    """Resolve a command caller's current subject without mutating NPC control."""
    _require_character(caller)
    if session is not None:
        try:
            account = session.get_account()
        except (AttributeError, RuntimeError):
            account = None
        if account is None or session.puppet != caller or session not in caller.sessions.all():
            raise ContestError("Use the character currently controlled by this session.")
    if _tagged_npc(caller):
        _, record = _npc_record(caller)
        controller = record.controller
        if controller is None:
            raise ContestError("That NPC is no longer controlled.")
        full = bool(getattr(caller, "account", None))
        if not full:
            raise ContestError("Use the character currently controlled by this session.")
        _require_session(session, account=caller.account, puppet=caller)
        if _account_id(controller, session) != caller.account.pk:
            raise ContestError("That NPC portrayal is no longer authorized.")
        fresh = _validate_npc(caller, controller, record, session=session, require_session=True)
        if _persisted_room_id(caller) != _persisted_room_id(controller):
            raise ContestError("Both characters and their controllers must be in the same room.")
        return Participant(
            caller,
            controller,
            caller.account.pk if full else _account_id(controller),
            fresh.pk,
            fresh.blueprint_id,
        )

    account_id = _account_id(caller, session)
    if session is not None and account_id is None:
        raise ContestError("This session cannot act for that character.")
    room_id = _persisted_room_id(caller)
    record = _live_virtual_record(caller)
    if record is not None:
        npc = record.spawned_object
        if _persisted_room_id(npc) != room_id:
            raise ContestError("Your NPC portrayal ended after a room change.")
        fresh = _validate_npc(npc, caller, record)
        return Participant(
            npc,
            caller,
            account_id,
            fresh.pk,
            fresh.blueprint_id,
        )
    return Participant(caller, caller, account_id)


def _participant_for_subject(subject, *, preferred=None):
    """Resolve the current owner/controller of a target, including released NPCs."""
    _require_character(subject)
    if not _tagged_npc(subject):
        return Participant(subject, subject, _active_account_id(subject))
    _, record = _npc_record(subject)
    if getattr(subject, "account", None):
        controller = record.controller
        if controller is None:
            raise ContestError("That NPC is no longer controlled.")
        sessions = list(subject.sessions.all())
        session = next((s for s in sessions if s.get_account() == subject.account), None)
        if session is None:
            raise ContestError("That NPC is not available for a private contest.")
        _validate_npc(subject, controller, record, session=session, require_session=True)
        return Participant(subject, controller, subject.account.pk, record.pk, record.blueprint_id)
    controller = record.controller or _eligible_uncontrolled_controller(subject, record, preferred)
    if controller is None:
        raise ContestError("That character is unavailable for a private contest.")
    fresh = _validate_npc(subject, controller, record)
    return Participant(
        subject,
        controller,
        _active_account_id(controller),
        fresh.pk,
        fresh.blueprint_id,
    )


def _require_private_recipient(participant):
    if not participant.account_id:
        raise ContestError("That character is unavailable for a private contest.")
    if not _has_live_session(participant.controller, account_id=participant.account_id):
        raise ContestError("That character is unavailable for a private contest.")


def _eligible_uncontrolled_controller(subject, record, preferred):
    """Choose one in-room eligible NPC player before checking Ignore."""
    from evennia_links.guests import is_guest
    from evennia_npcs.models import NPCPermission

    npc_services = _npc_services(required=True)
    room_id = _persisted_room_id(subject)

    def eligible(candidate):
        return bool(
            candidate
            and candidate.pk
            and not is_guest(candidate)
            and _persisted_room_id(candidate) == room_id
            and npc_services.can_play(candidate, record.blueprint)
            and _active_account_id(candidate) is not None
        )

    if preferred and eligible(preferred.controller):
        return preferred.controller
    if record.spawner_id:
        spawner = ObjectDB.objects.filter(pk=record.spawner_id).first()
        if eligible(spawner):
            return spawner
    candidates = []
    granted_ids = set(
        NPCPermission.objects.filter(blueprint_id=record.blueprint_id).values_list(
            "holder_id", flat=True
        )
    )
    for actor in ObjectDB.objects.filter(db_location_id=room_id).order_by("pk"):
        if actor.pk not in granted_ids and not npc_services.is_staff(actor):
            continue
        if eligible(actor):
            candidates.append(actor)
    return candidates[0] if len(candidates) == 1 else None


def _has_live_session(character, *, account_id=None):
    """A routed NPC recipient must be present in a current character session."""
    account_id = account_id or _account_id(character)
    if account_id not in _linked_account_ids(character):
        return False
    account = AccountDB.objects.filter(pk=account_id).first() if account_id else None
    if account is None:
        return False
    return any(
        _authorized_session_route(character, account, session) for session in account.sessions.all()
    )


def _session_puppet(account, session):
    """Return the actual session puppet only when both session views agree."""
    try:
        if session.get_account() != account:
            return None
        puppet = account.get_puppet(session)
    except Exception:
        return None
    if puppet is None or session.puppet != puppet or session not in puppet.sessions.all():
        return None
    return puppet


def _authorized_full_route(controller, account, session, puppet):
    room_id = _persisted_room_id(controller)
    if (
        not _tagged_npc(puppet)
        or getattr(puppet, "account", None) != account
        or _account_id(controller, session) != account.pk
        or room_id is None
        or _persisted_room_id(puppet) != room_id
    ):
        return False
    try:
        _, record = _npc_record(puppet)
        if record.controller_id != controller.pk:
            return False
        _validate_npc(puppet, controller, record, session=session, require_session=True)
    except ContestError:
        return False
    return True


def _authorized_session_route(character, account, session):
    puppet = _session_puppet(account, session)
    if puppet is character:
        return _account_id(character, session) == account.pk
    return _authorized_full_route(character, account, session, puppet)


def _label(obj):
    if obj is None:
        return "Unknown character"
    get_name = getattr(obj, "get_rp_actor_name", None)
    value = get_name() if callable(get_name) else getattr(obj, "key", str(obj))
    return _clean_label(value)


def _clean_label(value, *, maximum=255):
    from evennia.utils.ansi import strip_ansi

    value = strip_ansi(str(value)).replace("<", "").replace(">", "")
    value = "".join(char for char in value if char.isprintable())
    return value[:maximum]


def _participant_label(participant, *, controller_name=None):
    if not _tagged_npc(participant.subject):
        return _label(participant.subject)
    subject_name = _clean_label(participant.subject.key, maximum=100)
    controller_name = controller_name or (
        _label(participant.controller) if participant.controller is not None else ""
    )
    if controller_name:
        return f"{subject_name} (NPC, played by {_clean_label(controller_name, maximum=100)})"
    return f"{subject_name} (NPC)"


def _guest_check(actor, *others):
    if is_guest(actor.subject) or is_guest(actor.controller):
        raise ContestError("Guests may make practice tests, not shared contests.")
    if any(is_guest(p.subject) or is_guest(p.controller) for p in others):
        raise ContestError(PRIVATE_UNAVAILABLE)


def _room_id(*participants):
    ids = {_persisted_room_id(p.subject) for p in participants}
    if len(ids) != 1 or None in ids:
        raise ContestError("Both characters must be in the same room.")
    room_id = next(iter(ids))
    if any(_persisted_room_id(p.controller) != room_id for p in participants):
        raise ContestError("Both characters and their controllers must be in the same room.")
    return room_id


def _same_participant(first, second):
    return (
        first.subject_id,
        first.controller_id,
        first.account_id,
        first.spawn_id,
        first.blueprint_id,
    ) == (
        second.subject_id,
        second.controller_id,
        second.account_id,
        second.spawn_id,
        second.blueprint_id,
    )


def _communication_check(room, *participants):
    from evennia_links.communication import denial

    for participant in participants:
        if denial(participant.controller, "room", room):
            raise ContestError("You cannot start or answer a contest here.")


def _scene_check(*participants):
    for participant in participants:
        if participant.spawn_id:
            try:
                from evennia_npcs.integrations import require_scene_access

                require_scene_access(participant.subject, participant.controller)
            except Exception as exc:
                if isinstance(exc, ImportError):
                    continue
                raise ContestError("You may not use that character in this scene.") from exc


def _private_scene_check(actor, other):
    """Keep the caller's own scene error useful and hide the other side's state."""
    _scene_check(actor)
    try:
        _scene_check(other)
    except ContestError as exc:
        raise ContestError(PRIVATE_UNAVAILABLE) from exc


def _ignore_crossing(first, second):
    """Apply private Ignore in both directions to every real account boundary."""
    if not apps.is_installed("evennia_social"):
        return False
    from evennia_social.ignore import ignore_level

    first_accounts = _participant_accounts(first)
    second_accounts = _participant_accounts(second)
    first_chars = {obj.pk: obj for obj in (first.subject, first.controller) if obj is not None}
    second_chars = {obj.pk: obj for obj in (second.subject, second.controller) if obj is not None}
    for account in first_accounts:
        account.attributes.reset_cache()
        for target in second_chars.values():
            if ignore_level(account, target) != "none":
                return True
    for account in second_accounts:
        account.attributes.reset_cache()
        for target in first_chars.values():
            if ignore_level(account, target) != "none":
                return True
    return False


def _participant_accounts(participant):
    if participant.account_id:
        return list(AccountDB.objects.filter(pk=participant.account_id))
    ids = set()
    from evennia_links.characters import account_ids

    for character in (participant.subject, participant.controller):
        if character is not None:
            ids.update(account_ids(character))
            account = getattr(character, "account", None)
            if account is not None:
                ids.add(account.pk)
    return list(AccountDB.objects.filter(pk__in=ids).order_by("pk"))


def _participant_for_issuer(invitation):
    subject = invitation.challenger
    controller = invitation.challenger_controller
    if subject is None or controller is None:
        raise ContestError("That contest is no longer available.")
    if _tagged_npc(subject):
        _, record = _npc_record(subject)
        # A competing controller may not inherit a previous player's consent.
        if record.controller_id not in (None, invitation.challenger_controller_id):
            raise ContestError("That contest is no longer available.")
        account_id = invitation.challenger_controller_account_id
        if account_id is None or account_id not in _linked_account_ids(controller):
            raise ContestError("That contest is no longer available.")
        session = None
        if getattr(subject, "account", None):
            if subject.account.pk != account_id:
                raise ContestError("That contest is no longer available.")
            session = next(
                (
                    candidate
                    for candidate in subject.sessions.all()
                    if candidate.get_account() == subject.account and candidate.puppet == subject
                ),
                None,
            )
            if session is None or _account_id(controller, session) != account_id:
                raise ContestError("That contest is no longer available.")
        fresh = _validate_npc(
            subject, controller, record, session=session, require_session=bool(session)
        )
        return Participant(subject, controller, account_id, fresh.pk, fresh.blueprint_id)
    if subject.pk != controller.pk:
        raise ContestError("That contest is no longer available.")
    account_id = invitation.challenger_controller_account_id
    if account_id is not None and account_id not in _linked_account_ids(controller):
        raise ContestError("That contest is no longer available.")
    return Participant(
        subject,
        controller,
        account_id,
    )


def _private_invitation_query(actor, side):
    if not actor.account_id:
        raise ContestError(PRIVATE_UNAVAILABLE)
    query = OpposedInvitation.objects.all()
    if side == "challenger":
        return query.filter(
            challenger_id=actor.subject_id,
            challenger_controller_id=actor.controller_id,
            challenger_controller_account_id=actor.account_id,
        )
    return query.filter(challenged_id=actor.subject_id)


def _private_invitation(caller, invitation_id, side, *, session=None):
    """Authorize the acting side before resolving or disclosing the counterpart."""
    try:
        actor = _participant_for_caller(caller, session=session)
    except ContestError as exc:
        raise ContestError(PRIVATE_UNAVAILABLE) from exc
    invitation = _private_invitation_query(actor, side).filter(pk=invitation_id).first()
    if invitation is None:
        raise ContestError(PRIVATE_UNAVAILABLE)
    if invitation.status != OpposedInvitation.Status.PENDING:
        raise ContestError("That contest is no longer pending.")
    return invitation, actor


def _private_target(subject, *, preferred=None):
    # The caller selected the target explicitly, so report invalid object type
    # directly; privacy masking applies to another character's availability.
    _require_character(subject)
    try:
        return _participant_for_subject(subject, preferred=preferred)
    except ContestError as exc:
        raise ContestError("That character is unavailable for a private contest.") from exc


def _first_write(object_id):
    """Take SQLite's write lock before transactional reads, or lock rows on SQL DBs."""
    if connection.vendor == "sqlite":
        changed = ObjectDB.objects.filter(pk=object_id).update(db_location=F("db_location"))
        if not changed:
            raise ContestError("That contest resource is no longer available.")


def _lock_resources(participants, *, room_id, scene_ids=(), session_character_ids=()):
    """Acquire mutable partner resources in their documented global order."""
    if connection.vendor == "sqlite":
        object_id = room_id or next(
            (
                p.subject_id or p.controller_id
                for p in participants
                if p.subject_id or p.controller_id
            ),
            None,
        )
        if object_id:
            _first_write(object_id)
        _lock_scene_rows(scene_ids)
        _lock_tracker_sessions(session_character_ids)
        return
    _lock_identity_resources(participants)
    _lock_scene_rows(scene_ids)
    _lock_tracker_sessions(session_character_ids)


def _lock_identity_resources(participants):
    """Lock identity and permission rows before scene/session resources."""
    lock_kwargs = {"no_key": True} if connection.vendor == "postgresql" else {}
    blueprints = sorted({p.blueprint_id for p in participants if p.blueprint_id})
    if blueprints and apps.is_installed("evennia_npcs"):
        from evennia_npcs.models import NPCBlueprint

        list(
            NPCBlueprint.objects.select_for_update(**lock_kwargs)
            .filter(pk__in=blueprints)
            .order_by("pk")
        )
    controllers = sorted({p.controller_id for p in participants if p.controller_id})
    subjects = sorted({p.subject_id for p in participants if p.subject_id} - set(controllers))
    if controllers:
        list(
            ObjectDB.objects.select_for_update(**lock_kwargs)
            .filter(pk__in=controllers)
            .order_by("pk")
        )
    spawn_ids = sorted({p.spawn_id for p in participants if p.spawn_id})
    if spawn_ids and apps.is_installed("evennia_npcs"):
        from evennia_npcs.models import NPCSpawnRecord

        list(
            NPCSpawnRecord.objects.select_for_update(**lock_kwargs)
            .filter(pk__in=spawn_ids)
            .order_by("pk")
        )
    if subjects:
        list(
            ObjectDB.objects.select_for_update(**lock_kwargs).filter(pk__in=subjects).order_by("pk")
        )
    accounts = sorted({account.pk for p in participants for account in _participant_accounts(p)})
    if accounts:
        list(
            AccountDB.objects.select_for_update(**lock_kwargs)
            .filter(pk__in=accounts)
            .order_by("pk")
        )


def _lock_scene_rows(scene_ids):
    if scene_ids and apps.is_installed(conf.get("RP_CONTEST_SCENES_APP_LABEL")):
        from evennia_scenes.models import Scene

        list(Scene.objects.select_for_update().filter(pk__in=sorted(set(scene_ids))).order_by("pk"))


def _lock_tracker_sessions(session_character_ids):
    if session_character_ids and apps.is_installed(conf.get("RP_CONTEST_RPTRACKER_APP_LABEL")):
        from evennia_rptracker.models import RPSession

        participant_ids = [pk for pk in session_character_ids if pk]
        list(
            RPSession.objects.select_for_update()
            .filter(
                source_type=RPSession.Source.ROOM,
                character_id__in=participant_ids,
            )
            .order_by("pk")
        )


def _pending_write(invitation):
    changed = OpposedInvitation.objects.filter(
        pk=invitation.pk, status=OpposedInvitation.Status.PENDING
    ).update(status=F("status"))
    if not changed:
        if OpposedInvitation.objects.filter(
            pk=invitation.pk, status=OpposedInvitation.Status.EXPIRED
        ).exists():
            raise ContestError("That contest has expired.")
        raise ContestError("That contest is no longer pending.")
    invitation.refresh_from_db()


def _delivery_safe(invitation, recipient, other):
    try:
        if recipient.subject_id == invitation.challenger_id:
            current_recipient = _participant_for_issuer(invitation)
        elif recipient.subject_id == invitation.challenged_id:
            current_recipient = _participant_for_subject(invitation.challenged, preferred=recipient)
        else:
            return False
        if other.subject_id == invitation.challenger_id:
            current_other = _participant_for_issuer(invitation)
        elif other.subject_id == invitation.challenged_id:
            current_other = _participant_for_subject(invitation.challenged, preferred=other)
        else:
            return False
        if not _same_participant(recipient, current_recipient) or not _same_participant(
            other, current_other
        ):
            return False
        _require_private_recipient(current_recipient)
        room = ObjectDB.objects.filter(pk=invitation.room_id).first()
        if room is None or _room_id(current_recipient, current_other) != invitation.room_id:
            return False
        _communication_check(room, current_recipient, current_other)
        _scene_check(current_recipient, current_other)
        if _scene_invalid(invitation):
            return False
        return not _ignore_crossing(current_recipient, current_other)
    except (ContestError, AttributeError, TypeError):
        return False


def _send_to_account(account_id, text, *, expected_controller=None, expected_subject=None):
    if not account_id:
        return False
    account = AccountDB.objects.filter(pk=account_id).first()
    if account is None:
        return False
    sessions = list(account.sessions.all())
    for session in sorted(sessions, key=lambda item: getattr(item, "sessid", 0)):
        puppet = _session_puppet(account, session)
        if puppet is None:
            continue
        direct_subject = expected_subject is not None and puppet.pk == expected_subject.pk
        direct_controller = expected_controller is not None and puppet.pk == expected_controller.pk
        if direct_subject and _tagged_npc(puppet):
            if not _authorized_full_route(expected_controller, account, session, puppet):
                continue
        elif direct_subject or direct_controller:
            if _account_id(puppet, session) != account.pk:
                continue
        elif expected_controller is None or not _authorized_full_route(
            expected_controller, account, session, puppet
        ):
            continue
        try:
            session.msg((text, MESSAGE_TYPE.copy()))
        except Exception:
            logger.exception("Opposed contest private delivery failed")
        return True
    return False


def _send_participant(participant, text):
    try:
        if participant.account_id:
            return _send_to_account(
                participant.account_id,
                text,
                expected_controller=participant.controller,
                expected_subject=participant.subject,
            )
        participant.controller.msg((text, MESSAGE_TYPE.copy()))
        return True
    except Exception:
        logger.exception("Opposed contest private delivery failed")
        return False


def _after_commit(callback):
    def safe():
        try:
            callback()
        except Exception:
            logger.exception("Opposed contest post-commit callback failed")

    transaction.on_commit(safe)


def _invitation_label(invitation):
    return f"#{invitation.pk} {invitation.challenger_name}"


def _send_invitation(invitation_id, recipient, issuer):
    invitation = OpposedInvitation.objects.filter(pk=invitation_id).first()
    if invitation is None or invitation.status != OpposedInvitation.Status.PENDING:
        return
    other = _participant_for_issuer(invitation)
    if not _delivery_safe(invitation, recipient, other):
        return
    from evennia_rp_rules.ruleset import get_ruleset

    stat = get_ruleset().stats.get(invitation.stat)
    approach = stat.name if stat else invitation.stat
    tag = narration.tag_name(invitation.tag)
    detail = f"/{tag}" if tag else ""
    comment = f" — {invitation.comment}" if invitation.comment else ""
    _send_participant(
        recipient,
        f"{_invitation_label(invitation)} invites you to an opposed contest: "
        f"{approach}{detail}{comment}. Answer with +contest/answer #{invitation.pk}=<stat>[/<tag>].",
    )


def _safe_public_result(record):
    try:
        if record.room_id:
            from evennia_rp_contest.narration import announce_opposed

            announce_opposed(record)
    except Exception:
        logger.exception("Opposed contest room announcement failed after commit")


def _private_result(record, actor, target):
    invitation = OpposedInvitation.objects.filter(pk=record.opposed_invitation_id).first()
    if invitation is None:
        return
    for participant, rating, won in (
        (actor, record.rating_display, record.outcome_key == "win"),
        (target, record.opponent_rating_display, record.outcome_key == "loss"),
    ):
        try:
            line = (
                f"Your opposed contest as {_label(participant.subject)}: "
                f"{rating}; {'you won' if won else 'you drew' if record.outcome_key == 'draw' else 'you lost'}."
            )
            other = target if participant is actor else actor
            if _delivery_safe(invitation, participant, other):
                _send_participant(participant, line)
        except Exception:
            logger.exception("Opposed contest private result delivery failed")


def _opposed_detail(
    result, verdict, invitation, actor_name, opponent_name, target, stat, tag, comment
):
    detail = result.as_dict()
    # Preserve the untouched kernel outcome and result; contest verdict is a
    # separate durable contract derived only from the signed exact margin.
    detail["opposed_contest"] = {
        "verdict": verdict,
        "margin": str(result.resolution.margin),
        "kernel_outcome": detail["outcome"],
        "actor": {
            "subject_id": invitation.challenger_id,
            "name": actor_name,
            "stat": invitation.stat,
            "tag": invitation.tag,
            "comment": invitation.comment,
            "controller_id": invitation.challenger_controller_id,
            "controller_name": invitation.challenger_controller_name,
            "controller_account_id": invitation.challenger_controller_account_id,
        },
        "opponent": {
            "subject_id": target.subject_id,
            "name": opponent_name,
            "stat": stat,
            "tag": tag,
            "comment": comment,
            "controller_id": target.controller_id,
            "controller_name": _label(target.controller),
            "controller_account_id": target.account_id,
        },
    }
    return detail


def _validate_approach(stat, tag):
    from evennia_rp_rules.ruleset import get_ruleset
    from evennia_rp_rules.vocabulary import get_vocabulary

    if stat not in get_ruleset().stats:
        raise ContestError("Choose a valid stat.")
    if tag:
        definition = get_vocabulary().get(tag)
        kinds = conf.get("RP_CONTEST_TAG_KIND")
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if definition is None or (kinds is not None and definition.kind not in kinds):
            raise ContestError("Choose a valid tag.")


def issue(caller, challenged, stat, tag=None, comment="", *, session=None):
    """Create a private pending invitation; no check is rolled yet."""
    issuer = _participant_for_caller(caller, session=session)
    if not issuer.account_id:
        raise ContestError("Your character is unavailable for a private contest.")
    target = _private_target(challenged, preferred=issuer)
    _guest_check(issuer, target)
    if issuer.subject_id == target.subject_id:
        raise ContestError("Choose two distinct characters.")
    _require_private_recipient(target)
    _validate_approach(stat, tag)
    comment = limited(comment)
    room_id = _room_id(issuer, target)
    room = ObjectDB.objects.filter(pk=room_id).first()
    if room is None:
        raise ContestError("That room is no longer available.")
    _communication_check(room, issuer, target)
    _private_scene_check(issuer, target)
    if _ignore_crossing(issuer, target):
        raise ContestError("You cannot start a contest with that character.")
    scene_id = services.scene_id_for(issuer.subject)
    if scene_id is None:
        scene_id = services.scene_id_for(target.subject)
    return _issue_atomic(
        caller,
        challenged.pk,
        issuer,
        target,
        room_id,
        scene_id,
        stat,
        tag,
        comment,
        session=session,
    )


@atomic_objects
def _issue_atomic(
    caller,
    challenged_id,
    issuer_hint,
    target_hint,
    room_id,
    scene_id,
    stat,
    tag,
    comment,
    *,
    session,
):
    _lock_resources(
        [issuer_hint, target_hint],
        room_id=room_id,
        scene_ids=[scene_id] if scene_id else (),
        session_character_ids=[issuer_hint.subject_id, target_hint.subject_id],
    )
    # Re-resolve the actual caller after resource acquisition. A changed
    # virtual/full portrayal cannot reuse the identity selected before locking.
    issuer = _participant_for_caller(caller, session=session)
    if not issuer.account_id:
        raise ContestError("Your character is unavailable for a private contest.")
    challenged = ObjectDB.objects.filter(pk=challenged_id).first()
    if challenged is None:
        raise ContestError("That character is unavailable for a private contest.")
    target = _private_target(challenged, preferred=issuer)
    if (
        not _same_participant(issuer_hint, issuer)
        or not _same_participant(target_hint, target)
        or issuer.subject_id == target.subject_id
        or _room_id(issuer, target) != room_id
    ):
        raise ContestError("The characters' room or portrayal changed. Try again.")
    _guest_check(issuer, target)
    _require_private_recipient(target)
    room = ObjectDB.objects.filter(pk=room_id).first()
    _communication_check(room, issuer, target)
    _private_scene_check(issuer, target)
    if _ignore_crossing(issuer, target):
        raise ContestError("You cannot start a contest with that character.")
    fresh_scene_id = _current_scene_id(issuer, target)
    if fresh_scene_id != scene_id:
        raise ContestError("The scene changed before that contest could be sent. Try again.")
    if _scene_id_invalid(fresh_scene_id):
        raise ContestError("The scene changed before that contest could be sent.")
    _validate_approach(stat, tag)
    _reject_duplicate(issuer, target)
    invitation = OpposedInvitation.objects.create(
        room_id=room_id,
        room_name=room.key,
        scene_id=fresh_scene_id,
        challenger=issuer.subject,
        challenger_name=_label(issuer.subject),
        challenged=target.subject,
        challenged_name=_label(target.subject),
        challenger_controller=issuer.controller,
        challenger_controller_name=_label(issuer.controller),
        challenger_controller_account_id=issuer.account_id,
        stat=stat,
        tag=tag,
        comment=comment,
    )
    _after_commit(lambda: _send_invitation(invitation.pk, target, issuer))
    _after_commit(lambda: _send_participant(issuer, f"Contest #{invitation.pk} sent privately."))
    return invitation


def _reject_duplicate(issuer, target):
    """Allow one pending invitation from one subject to another at a time."""
    now = timezone.now()
    pending = OpposedInvitation.objects.filter(
        challenger_id=issuer.subject_id,
        challenged_id=target.subject_id,
        status=OpposedInvitation.Status.PENDING,
    )
    for invitation in pending:
        if _answer_error(invitation, now):
            _expire_one(invitation.pk)
        else:
            raise ContestError(
                f"Contest #{invitation.pk} to that character is still pending; "
                f"withdraw it with +contest/cancel #{invitation.pk} first."
            )


def _terminal(invitation, status):
    return OpposedInvitation.objects.filter(
        pk=invitation.pk, status=OpposedInvitation.Status.PENDING
    ).update(status=status, ended_at=timezone.now())


def _ttl_expired(invitation, now):
    ttl = conf.opposed_ttl()
    return ttl is not None and now >= invitation.created_at + ttl


def _scene_id_invalid(scene_id):
    label = conf.get("RP_CONTEST_SCENES_APP_LABEL")
    if not scene_id or not apps.is_installed(label):
        return False
    from evennia_scenes.models import Scene

    scene = Scene.objects.filter(pk=scene_id).first()
    return scene is None or scene.status == Scene.Status.CLOSED or scene.is_archived


def _scene_invalid(invitation):
    return _scene_id_invalid(invitation.scene_id)


def _current_scene_id(*participants):
    for participant in participants:
        scene_id = services.scene_id_for(participant.subject)
        if scene_id is not None:
            return scene_id
    return None


def _session_ended(invitation):
    label = conf.get("RP_CONTEST_RPTRACKER_APP_LABEL")
    if not apps.is_installed(label):
        return False
    from evennia_rptracker.models import RPSession

    session = RPSession.objects.filter(
        source_type=RPSession.Source.ROOM,
        character_id__in=(invitation.challenger_id, invitation.challenged_id),
        status__in=(RPSession.Status.COMPLETED, RPSession.Status.FLAGGED),
        ended_at__gte=invitation.created_at,
    )
    return session.exists()


def _answer_error(invitation, now):
    if _ttl_expired(invitation, now):
        return "That contest has expired."
    if (
        invitation.room_id is None
        or invitation.challenger_id is None
        or invitation.challenged_id is None
    ):
        return "That contest is no longer available."
    if _scene_invalid(invitation) or _session_ended(invitation):
        return "That contest has expired."
    return None


def answer(caller, invitation_id, stat, tag=None, comment="", *, session=None, roller=None):
    """Resolve a pending invitation once, using both current stat sources."""
    invitation, target = _private_invitation(caller, invitation_id, "challenged", session=session)
    if _answer_error(invitation, timezone.now()):
        _expire_one(invitation.pk)
        raise ContestError("That contest has expired.")
    try:
        issuer = _participant_for_issuer(invitation)
    except ContestError as exc:
        raise ContestError(PRIVATE_UNAVAILABLE) from exc
    _guest_check(target, issuer)
    if target.subject_id != invitation.challenged_id:
        raise ContestError("You are not currently authorized to answer that contest.")
    _validate_approach(stat, tag)
    comment = limited(comment)
    room_id = invitation.room_id
    _communication_check(ObjectDB.objects.filter(pk=room_id).first(), issuer, target)
    _private_scene_check(target, issuer)
    if _ignore_crossing(issuer, target):
        raise ContestError("You cannot answer that contest.")
    return _check_result(
        _answer_atomic(
            caller,
            target,
            issuer,
            invitation_id,
            invitation,
            room_id,
            stat,
            tag,
            comment,
            session=session,
            roller=roller,
        )
    )


@atomic_objects
def _answer_atomic(
    caller,
    target,
    issuer,
    invitation_id,
    invitation_hint,
    room_id,
    stat,
    tag,
    comment,
    *,
    session,
    roller,
):
    # SQLite's first statement in this transaction is a real room-row write.
    issuer_hint, target_hint = issuer, target
    session_ids = (invitation_hint.challenger_id, invitation_hint.challenged_id)
    if connection.vendor == "sqlite":
        _lock_resources([issuer, target], room_id=room_id)
    else:
        _lock_identity_resources([issuer, target])
    try:
        target = _participant_for_caller(caller, session=session)
        issuer = _participant_for_issuer(invitation_hint)
    except ContestError as exc:
        raise ContestError(PRIVATE_UNAVAILABLE) from exc
    if (
        not _same_participant(target_hint, target)
        or not _same_participant(issuer_hint, issuer)
        or invitation_hint.pk != invitation_id
        or invitation_hint.room_id != room_id
        or target.subject_id != invitation_hint.challenged_id
    ):
        raise ContestError(PRIVATE_UNAVAILABLE)

    original_scene_id = invitation_hint.scene_id
    locked_scene_id = (
        original_scene_id if original_scene_id is not None else _current_scene_id(issuer, target)
    )
    _lock_scene_rows([locked_scene_id] if locked_scene_id else ())
    _lock_tracker_sessions(session_ids)

    scene_id = original_scene_id
    if original_scene_id is None:
        fresh_scene_id = _current_scene_id(issuer, target)
        if fresh_scene_id != locked_scene_id:
            raise ContestError("That contest changed. List it again and retry.")
        scene_id = fresh_scene_id
    # The invitation is the final lock in the identity -> scene -> session ->
    # invitation order. Scene/session writes that finish first are visible
    # before this conditional pending write.
    invitation = invitation_hint
    _pending_write(invitation)
    if (
        invitation.room_id != room_id
        or invitation.challenger_id != issuer.subject_id
        or invitation.challenged_id != target.subject_id
        or invitation.scene_id != original_scene_id
    ):
        raise ContestError(PRIVATE_UNAVAILABLE)
    now = timezone.now()
    if _answer_error(invitation, now):
        _terminal(invitation, OpposedInvitation.Status.EXPIRED)
        return ContestError("That contest has expired.")
    _guest_check(target, issuer)
    room = ObjectDB.objects.filter(pk=invitation.room_id).first()
    if room is None:
        _terminal(invitation, OpposedInvitation.Status.EXPIRED)
        return ContestError("That contest has expired.")
    if _room_id(issuer, target) != invitation.room_id:
        raise ContestError("Both characters must still be in the contest room.")
    _communication_check(room, issuer, target)
    _private_scene_check(target, issuer)
    if _ignore_crossing(issuer, target):
        raise ContestError("You cannot answer that contest.")
    _validate_approach(stat, tag)
    try:
        _validate_approach(invitation.stat, invitation.tag)
    except ContestError as exc:
        raise ContestError("That contest is no longer available.") from exc
    try:
        check = Check(
            "test",
            issuer.subject,
            invitation.stat,
            tags=[invitation.tag] if invitation.tag else [],
            opponent=target.subject,
            opponent_stat=stat,
            opponent_tags=[tag] if tag else [],
            context={
                "room": room.pk,
                "scene_id": scene_id,
                "opposed_contest": invitation.pk,
                "opposed_actor_controller_account_id": invitation.challenger_controller_account_id,
                "opposed_opponent_controller_account_id": target.account_id,
            },
        )
        result = resolve_check(check, roller=roller, send_signal=False)
    except (CheckError, ValueError, KeyError) as exc:
        raise ContestError("One of those approaches is unavailable; no roll was made.") from exc

    margin = result.resolution.margin
    verdict = "win" if margin > 0 else "loss" if margin < 0 else "draw"
    degree = 1 if verdict == "win" else -1 if verdict == "loss" else 0
    actor_rating = result.actor_rating.display()
    target_rating = result.target_rating.display()
    actor_name = _participant_label(issuer, controller_name=invitation.challenger_controller_name)
    opponent_name = _participant_label(target)
    detail = _opposed_detail(
        result, verdict, invitation, actor_name, opponent_name, target, stat, tag, comment
    )
    record = CheckRecord.objects.create(
        record_type=CheckRecord.RecordType.OPPOSED,
        character=issuer.subject,
        actor_name=actor_name,
        opponent=target.subject,
        opponent_name=opponent_name,
        opponent_stat=stat,
        opponent_tag=tag,
        opponent_rating_display=target_rating,
        opponent_comment=comment,
        actor_controller=issuer.controller,
        actor_controller_name=invitation.challenger_controller_name,
        actor_controller_account_id=invitation.challenger_controller_account_id,
        opponent_controller=target.controller,
        opponent_controller_name=_label(target.controller),
        opponent_controller_account_id=target.account_id,
        opposed_invitation=invitation,
        room=room,
        room_name=invitation.room_name,
        scene_id=scene_id,
        stat=invitation.stat,
        tag=invitation.tag,
        rating_display=actor_rating,
        difficulty="Opposed",
        outcome_key=verdict,
        outcome_degree=degree,
        is_success=verdict == "win",
        comment=invitation.comment,
        detail=detail,
    )
    invitation.scene_id = scene_id
    invitation.status = OpposedInvitation.Status.RESOLVED
    invitation.ended_at = now
    invitation.save(update_fields=["scene_id", "status", "ended_at"])
    if apps.is_installed("evennia_npcs"):
        from evennia_npcs.services import note_activity

        acted = set()
        for participant in (issuer, target):
            if _tagged_npc(participant.subject) and participant.subject_id not in acted:
                note_activity(participant.subject, participant.controller)
                acted.add(participant.subject_id)
    from evennia_rp_rules.signals import check_resolved

    check_resolved.send(sender=Check, check=result.check, result=result)
    signals.check_recorded.send(sender=CheckRecord, record=record, result=result)
    _after_commit(lambda: _safe_public_result(record))
    _after_commit(lambda: _private_result(record, issuer, target))
    return record


def _check_result(value):
    if isinstance(value, ContestError):
        raise value
    return value


def refuse(caller, invitation_id, *, session=None):
    invitation, actor = _private_invitation(caller, invitation_id, "challenged", session=session)
    result, actor, counterpart = _terminal_action(
        caller, invitation, actor, OpposedInvitation.Status.REFUSED, session=session
    )
    refuser_name = _participant_label(actor)
    _after_commit(lambda: _send_participant(actor, f"You refused contest #{invitation.pk}."))
    _after_commit(
        lambda: _send_terminal_notice(
            result,
            actor,
            counterpart,
            OpposedInvitation.Status.REFUSED,
            f"{refuser_name} refused contest #{invitation.pk}.",
        )
    )
    return result


def cancel(caller, invitation_id, *, session=None):
    invitation, actor = _private_invitation(caller, invitation_id, "challenger", session=session)
    result, actor, counterpart = _terminal_action(
        caller, invitation, actor, OpposedInvitation.Status.CANCELLED, session=session
    )
    _after_commit(lambda: _send_participant(actor, f"You cancelled contest #{invitation.pk}."))
    _after_commit(
        lambda: _send_terminal_notice(
            result,
            actor,
            counterpart,
            OpposedInvitation.Status.CANCELLED,
            f"Contest #{invitation.pk} was cancelled.",
        )
    )
    return result


def _terminal_action(caller, invitation_hint, actor_hint, status, *, session=None):
    if _answer_error(invitation_hint, timezone.now()):
        _expire_one(invitation_hint.pk)
        raise ContestError("That contest has expired.")
    room_id = invitation_hint.room_id
    expired = False
    counterpart = None
    with transaction.atomic():
        _lock_resources(
            [actor_hint],
            room_id=room_id or _persisted_room_id(actor_hint.controller),
            scene_ids=[invitation_hint.scene_id] if invitation_hint.scene_id else (),
            session_character_ids=[invitation_hint.challenger_id, invitation_hint.challenged_id],
        )
        try:
            actor = _participant_for_caller(caller, session=session)
        except ContestError as exc:
            raise ContestError(PRIVATE_UNAVAILABLE) from exc
        if not _same_participant(actor_hint, actor):
            raise ContestError(PRIVATE_UNAVAILABLE)
        side = "challenged" if status == OpposedInvitation.Status.REFUSED else "challenger"
        invitation = _private_invitation_query(actor, side).filter(pk=invitation_hint.pk).first()
        if invitation is None:
            raise ContestError(PRIVATE_UNAVAILABLE)
        if invitation.status != OpposedInvitation.Status.PENDING:
            raise ContestError("That contest is no longer pending.")
        _pending_write(invitation)
        if _answer_error(invitation, timezone.now()):
            _terminal(invitation, OpposedInvitation.Status.EXPIRED)
            invitation.status = OpposedInvitation.Status.EXPIRED
            invitation.ended_at = timezone.now()
            expired = True
        else:
            if status == OpposedInvitation.Status.REFUSED:
                if actor.subject_id != invitation.challenged_id:
                    raise ContestError(PRIVATE_UNAVAILABLE)
            elif (
                actor.subject_id != invitation.challenger_id
                or actor.controller_id != invitation.challenger_controller_id
                or actor.account_id != invitation.challenger_controller_account_id
            ):
                raise ContestError(PRIVATE_UNAVAILABLE)
            _guest_check(actor)
            counterpart = _counterpart_for_terminal(invitation, actor, status)
            changed = _terminal(invitation, status)
            if not changed:
                raise ContestError("That contest is no longer pending.")
            invitation.refresh_from_db()
    if expired:
        raise ContestError("That contest has expired.")
    return invitation, actor, counterpart


def _counterpart_for_terminal(invitation, actor, status):
    """Snapshot a safe counterpart before the terminal state transition."""
    try:
        if status == OpposedInvitation.Status.REFUSED:
            counterpart = _participant_for_issuer(invitation)
        else:
            counterpart = _participant_for_subject(invitation.challenged, preferred=actor)
        safe = _delivery_safe(invitation, counterpart, actor)
    except (ContestError, AttributeError, TypeError):
        return None
    return counterpart if safe else None


def _send_terminal_notice(invitation, actor, counterpart, status, text):
    if counterpart is None or invitation.status != status:
        return
    if _delivery_safe(invitation, counterpart, actor):
        _send_participant(counterpart, text)


def list_pending(caller, *, session=None):
    participant = _participant_for_caller(caller, session=session)
    if not participant.account_id:
        return []
    issuer = _private_invitation_query(participant, "challenger").filter(
        status=OpposedInvitation.Status.PENDING,
    )
    received = OpposedInvitation.objects.filter(
        challenged_id=participant.subject_id,
        status=OpposedInvitation.Status.PENDING,
    )
    visible = []
    for invitation in (*issuer, *received):
        try:
            other = _participant_for_issuer(invitation)
            if invitation.challenged_id == participant.subject_id:
                if _ignore_crossing(other, participant):
                    continue
                other_name = invitation.challenger_name
                direction = "received"
            else:
                target = _participant_for_subject(invitation.challenged, preferred=participant)
                if _ignore_crossing(participant, target):
                    continue
                other_name = invitation.challenged_name
                direction = "sent"
            if _answer_error(invitation, timezone.now()):
                _expire_one(invitation.pk)
                continue
            visible.append(
                f"#{invitation.pk} {direction}: {other_name} — "
                f"{invitation.stat}{'/' + invitation.tag if invitation.tag else ''}"
            )
        except ContestError:
            continue
    return visible


def _expire_one(invitation_id):
    OpposedInvitation.objects.filter(
        pk=invitation_id, status=OpposedInvitation.Status.PENDING
    ).update(status=OpposedInvitation.Status.EXPIRED, ended_at=timezone.now())
