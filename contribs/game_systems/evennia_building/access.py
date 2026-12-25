from django.conf import settings
from django.core.exceptions import PermissionDenied

from evennia_links.rooms import ACTIONS
from evennia_links.runtime import get

from .models import DraftRoom, FrontierRoom, GuestInvitation, Resident, RoomOverride, RoomOwnership


def is_staff(actor):
    expression = getattr(settings, "BUILDING_STAFF_LOCK", "perm(Builder)").removeprefix("cmd:")
    return bool(actor and actor.locks.check_lockstring(actor, expression))


def require_revealed(actor):
    if (
        not actor
        or not actor.pk
        or not actor.is_typeclass("evennia.objects.objects.DefaultCharacter", exact=False)
        or (not is_staff(actor) and not get("BUILDING_REVEALED"))
    ):
        raise PermissionDenied("Building is not available yet.")


def ownership(room):
    return (
        RoomOwnership.objects.select_related("property", "owner")
        .filter(object_id=getattr(room, "pk", None))
        .first()
    )


def owner_of(room, *, include_inactive=False):
    record = ownership(room)
    return (
        record.owner
        if record and record.room_id and (include_inactive or record.property.state == "live")
        else None
    )


def room_is_live(room):
    record = ownership(room)
    if record:
        return bool(record.room_id and record.property.state == "live")
    frontier = FrontierRoom.objects.filter(object_id=room.pk).first()
    if frontier:
        return bool(frontier.room_id and frontier.frontier.state == "live")
    return not DraftRoom.objects.filter(object_id=room.pk).exists()


def owned_room_ids(character):
    return RoomOwnership.objects.filter(
        owner=character,
        property__owner=character,
        property__state="live",
        room__isnull=False,
        property__anchor__isnull=False,
    ).values_list("room_id", flat=True)


def lock_room_state(room):
    """Match the property-first write lock used by transfer/archive/residents."""
    from django.db.models import F

    from .models import Frontier, Property

    # Write before reading: SQLite must not retain a stale read snapshot while
    # waiting for a competing transfer transaction to commit.
    properties = Property.objects.filter(
        pk__in=RoomOwnership.objects.filter(object_id=room.pk).values("property_id")
    )
    properties.update(locked=F("locked"))
    list(properties.select_for_update())
    frontiers = Frontier.objects.filter(
        pk__in=FrontierRoom.objects.filter(object_id=room.pk).values("frontier_id")
    )
    frontiers.update(state=F("state"))
    list(frontiers.select_for_update())


def room_permission(actor, room, action):
    if action not in ACTIONS or not actor or not room:
        return False
    record = ownership(room)
    if record:
        if not get("BUILDING_REVEALED") and not is_staff(actor):
            return False
        if (
            not record.room_id
            or not record.owner_id
            or record.property.owner_id != record.owner_id
            or not record.property.anchor_id
            or record.property.state != "live"
        ):
            return False
        if actor.pk == record.owner_id:
            return action != "transfer"
        return (
            action == "install"
            and _override_allows(record, actor)
            and Resident.objects.filter(
                property=record.property, character=actor, can_install=True
            ).exists()
        ) or (
            action == "manage_places"
            and _override_allows(record, actor)
            and Resident.objects.filter(
                property=record.property, character=actor, can_manage_places=True
            ).exists()
        )
    frontier = FrontierRoom.objects.select_related("frontier").filter(object_id=room.pk).first()
    if frontier:
        return bool(
            get("BUILDING_REVEALED")
            and frontier.frontier.state == "live"
            and frontier.steward_id == actor.pk
            and action == "describe"
        )
    draft = DraftRoom.objects.select_related("project").filter(object_id=room.pk).first()
    if draft:
        # Draft edits must version the proposal and preserve isolation flags.
        # Generic room commands do neither; author through Building services.
        return False
    return bool(room.access(actor, "control"))


def _override_allows(record, actor):
    override = RoomOverride.objects.filter(ownership=record).first()
    return override is None or bool(actor and actor.pk in override.allowed_character_ids)


def _granted(record, actor, scope):
    if not actor:
        return False
    return (
        Resident.objects.filter(property=record.property, character=actor).exists()
        or GuestInvitation.objects.filter(
            property=record.property, character=actor, state="accepted", **{scope: True}
        ).exists()
    )


class _RoomFacts:
    """The rows ``managed_access`` reads, one room at a time.

    ``_BatchFacts`` answers the same questions from rows fetched for many
    rooms at once; ``managed_access`` holds the one copy of the rules.
    """

    def __init__(self, actor):
        self.actor = actor

    def ownership(self, room):
        return ownership(room)

    def frontier(self, room):
        return (
            FrontierRoom.objects.select_related("frontier")
            .filter(object_id=getattr(room, "pk", None))
            .first()
        )

    def draft(self, room):
        return (
            DraftRoom.objects.select_related("project")
            .filter(object_id=getattr(room, "pk", None))
            .first()
        )

    def staff(self):
        return is_staff(self.actor)

    def revealed(self):
        return get("BUILDING_REVEALED")

    def override_allows(self, record):
        return _override_allows(record, self.actor)

    def granted(self, record, scope):
        return _granted(record, self.actor, scope)

    def draft_author(self, project):
        return _draft_author(self.actor, project)


class _BatchFacts(_RoomFacts):
    """``_RoomFacts`` for many rooms and one actor, in a fixed number of queries."""

    def __init__(self, rooms, actor, scope):
        super().__init__(actor)
        from .models import ProjectContributor

        pks = {room.pk for room in rooms}
        self._owned = {
            record.object_id: record
            for record in RoomOwnership.objects.select_related("property", "owner").filter(
                object_id__in=pks
            )
        }
        rest = pks - set(self._owned)
        self._frontiers = {
            row.object_id: row
            for row in FrontierRoom.objects.select_related("frontier").filter(object_id__in=rest)
        }
        self._drafts = {}
        # managed_access takes .first(): the lowest pk for a room.
        for row in (
            DraftRoom.objects.select_related("project")
            .filter(object_id__in=rest - set(self._frontiers))
            .order_by("pk")
        ):
            self._drafts.setdefault(row.object_id, row)
        self._staff = is_staff(actor)
        self._revealed = get("BUILDING_REVEALED")
        records = list(self._owned.values())
        property_ids = {record.property_id for record in records}
        self._overrides = {
            row.ownership_id: row for row in RoomOverride.objects.filter(ownership__in=records)
        }
        self._resident_of = self._guest_of = self._author_of = set()
        if actor and property_ids:
            self._resident_of = set(
                Resident.objects.filter(property_id__in=property_ids, character=actor).values_list(
                    "property_id", flat=True
                )
            )
            self._guest_of = set(
                GuestInvitation.objects.filter(
                    property_id__in=property_ids,
                    character=actor,
                    state="accepted",
                    **{scope: True},
                ).values_list("property_id", flat=True)
            )
        project_ids = {row.project_id for row in self._drafts.values()}
        if actor and project_ids:
            self._author_of = set(
                ProjectContributor.objects.filter(
                    project_id__in=project_ids, character=actor, state="accepted"
                ).values_list("project_id", flat=True)
            )

    def ownership(self, room):
        return self._owned.get(room.pk)

    def frontier(self, room):
        return self._frontiers.get(room.pk)

    def draft(self, room):
        return self._drafts.get(room.pk)

    def staff(self):
        return self._staff

    def revealed(self):
        return self._revealed

    def override_allows(self, record):
        override = self._overrides.get(record.pk)
        return override is None or bool(
            self.actor and self.actor.pk in override.allowed_character_ids
        )

    def granted(self, record, scope):
        # Fetched for the one scope managed_access_many was asked about.
        if not self.actor:
            return False
        return record.property_id in self._resident_of or record.property_id in self._guest_of

    def draft_author(self, project):
        return bool(
            self.actor and (self.actor.pk == project.owner_id or project.pk in self._author_of)
        )


def managed_access_many(rooms, actor, *, scope="entry"):
    """
    ``managed_access`` for many rooms at once, in a fixed number of queries.

    Args:
        rooms: Iterable of rooms.
        actor: As for ``managed_access``.
        scope: As for ``managed_access``. Public entry is not offered here.

    Returns:
        dict: ``{room.pk: True | False | None}``, the same answer
        ``managed_access(room, actor, scope=scope)`` gives for each room.
    """
    rooms = {room.pk: room for room in rooms if room is not None and room.pk}
    if not rooms:
        return {}
    facts = _BatchFacts(rooms.values(), actor, scope)
    return {pk: _managed(room, actor, scope, False, facts) for pk, room in rooms.items()}


def managed_access(room, actor, *, scope="entry", public_entry=False):
    """Three-way answer. None means the host retains its existing policy."""
    return _managed(room, actor, scope, public_entry, _RoomFacts(actor))


def _managed(room, actor, scope, public_entry, facts):
    record = facts.ownership(room)
    if record:
        if (
            not record.room_id
            or not record.owner_id
            or record.property.owner_id != record.owner_id
            or not record.property.anchor_id
            or record.property.state != "live"
        ):
            return False
        if facts.staff():
            return True
        if not facts.revealed():
            return False
        if actor and actor.pk == record.owner_id:
            return True
        if scope == "entry" and public_entry:
            from .attachments import passage_allows

            if passage_allows(room, actor):
                return True
        if not facts.override_allows(record):
            return False
        return facts.granted(record, scope) or bool(public_entry and not record.property.locked)
    frontier = facts.frontier(room)
    if frontier:
        return bool(
            frontier.room_id
            and frontier.frontier.state == "live"
            and (facts.revealed() or facts.staff())
        )
    draft = facts.draft(room)
    if draft:
        return bool(
            draft.room_id
            and draft.project.state in {"draft", "submitted"}
            and actor
            and (facts.staff() or (facts.revealed() and facts.draft_author(draft.project)))
        )
    return None


def _draft_author(actor, project):
    from .collaboration import can_author

    return can_author(actor, project)


def steward_mood_permission(actor, room):
    """An additional temporary-atmosphere right; no lasting configuration grant."""
    if (
        actor
        and get("BUILDING_REVEALED")
        and FrontierRoom.objects.filter(room=room, steward=actor, frontier__state="live").exists()
    ):
        return True
    return None


def can_enter(actor, room):
    result = managed_access(room, actor, public_entry=True)
    return True if result is None else result


def can_teleport(actor, room):
    return managed_access(room, actor)
