# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Scene and log entry models for evennia_scenes.

Models:
    Scene            — RP session in a room (lifecycle: open → active → closed)
    SceneParticipant — a character's presence in a scene: observer or seated
                       participant, join/leave, pose count, invite flag
    LogEntry         — single captured pose/say/emit/ooc/dice/combat/system entry
    LogEntryVersion  — append-only edit-history table for LogEntry
"""

from contextlib import contextmanager

from django.db import IntegrityError, models, transaction
from django.db.models import F, Max
from django.utils import timezone

from evennia_links import AbstractArchived, AbstractVersion


class Scene(AbstractArchived):
    """
    An RP session in a room.

    Lifecycle: open → active → closed. Archive state is handled by
    AbstractArchived (separate from the status lifecycle).

    A scene is created when a player uses the open command in an IC room.
    It transitions to active automatically when the first seated IC action
    (pose, say, emit, dice, combat) is recorded; OOC never starts it.
    closed pauses the scene (resumable). Web visibility is controlled by
    privacy tier, not a separate publish step. Who may take a seat is
    ``has_seat``; ``has_standing_seat`` is the part that needs no invite.
    """

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        ACTIVE = "active", "Active"
        CLOSED = "closed", "Closed"

    class Privacy(models.TextChoices):
        PUBLIC = "public", "Public"
        # Anyone can view the scene on the web; only invited characters, the
        # creator and staff get a seat.
        POSE_PRIVATE = "pose_private", "Pose-Private"
        # Only invited characters, the creator and staff can view, and only
        # they get a seat.
        VIEW_PRIVATE = "view_private", "View-Private"

    # The single answer to "may a web visitor read this scene's log?" — used
    # by SceneListView, SceneDetailView, the log history/diff views and the
    # DRF SceneViewSet, which must agree with each other. Games adding their
    # own surface (a map overlay, a search index) should ask this too rather
    # than re-deriving the rule.
    #
    # Deliberately a membership test rather than "not VIEW_PRIVATE". The two
    # are equivalent only while there are exactly three tiers; stated this way
    # a tier added later is private until it is named here, so forgetting to
    # classify it fails closed instead of publishing it.
    WEB_READABLE_PRIVACY = (Privacy.PUBLIC, Privacy.POSE_PRIVATE)

    @classmethod
    def is_web_readable(cls, privacy):
        """Return True if *privacy* (a Privacy value) is world-readable on the web."""
        return privacy in cls.WEB_READABLE_PRIVACY

    title = models.CharField(
        max_length=200,
        blank=True,
        help_text="Optional scene title.",
    )
    scene_number = models.PositiveIntegerField(
        unique=True,
        editable=False,
        help_text="Stable public number used in player-facing scene commands.",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional scene summary/description.",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    # Changes only when a closed scene runs again, however it was reopened. An
    # action accepted before a close cannot be appended to the next run of the
    # same scene id. ``save`` owns the value; a stale copy cannot rewind it.
    run_revision = models.PositiveIntegerField(default=1)
    privacy = models.CharField(
        max_length=13,
        choices=Privacy.choices,
        default=Privacy.PUBLIC,
    )

    room = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        related_name="evennia_scenes",
        help_text="The room where this scene takes place.",
    )
    room_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Denormalized room name for display after deletion.",
    )

    creator = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        related_name="evennia_created_scenes",
        help_text="The character who opened this scene.",
    )
    creator_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Denormalized creator name for display after deletion.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when the first pose transitions status to active.",
    )
    ended_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when the scene is closed.",
    )

    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]  # noqa: RUF012
        indexes = [  # noqa: RUF012
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self):
        title = self.title or "Untitled"
        return f"Scene #{self.scene_number}: {title} ({self.get_status_display()})"

    def save(self, *args, **kwargs):
        """Allocate an immutable public number when a scene is first saved."""
        update_fields = kwargs.get("update_fields")
        lifecycle_save = bool(
            self.pk
            and (
                self.status == self.Status.CLOSED
                or self.is_archived
                # A full save, such as Django admin's, may reopen the scene.
                or (update_fields is None and self.scene_number is not None)
                or (
                    update_fields is not None
                    and {"status", "is_archived"}.intersection(update_fields)
                )
            )
        )
        if lifecycle_save:
            # Keep the persisted close/archive and the opposed-consent
            # post_save invalidation under one row lock. A concurrent resume
            # cannot reopen the consent window between the two writes.
            with transaction.atomic():
                type(self).all_objects.filter(pk=self.pk).update(ended_at=F("ended_at"))
                previous = (
                    type(self)
                    .all_objects.filter(pk=self.pk)
                    .values("status", "run_revision")
                    .first()
                )
                if previous:
                    reopened = previous["status"] == self.Status.CLOSED and self.status in (
                        self.Status.OPEN,
                        self.Status.ACTIVE,
                    )
                    self.run_revision = previous["run_revision"] + int(reopened)
                    if reopened and update_fields is not None:
                        kwargs["update_fields"] = set(update_fields) | {"run_revision"}
                self._check_scene_number()
                return super().save(*args, **kwargs)

        self._check_scene_number()
        if self.scene_number is not None:
            return super().save(*args, **kwargs)

        # The retry is intentionally bounded: max()+1 is portable across the
        # databases Evennia supports, while the unique constraint closes the
        # race between concurrent scene creation requests.
        for _attempt in range(5):
            try:
                with transaction.atomic():
                    self.scene_number = (
                        type(self).all_objects.aggregate(max_number=Max("scene_number"))[
                            "max_number"
                        ]
                        or 0
                    ) + 1
                    return super().save(*args, **kwargs)
            except IntegrityError:
                self.scene_number = None
        raise IntegrityError("Could not allocate a unique scene number after 5 attempts.")

    def _check_scene_number(self):
        if self.pk:
            previous = (
                type(self)
                .all_objects.filter(pk=self.pk)
                .values_list("scene_number", flat=True)
                .first()
            )
            if previous is not None and self.scene_number != previous:
                raise ValueError("scene_number is immutable")

    def has_seat(self, character, *, seated=False):
        """Return True if *character* may take a seat in this scene.

        A seat makes an IC action count: it promotes the character's row to
        participant, counts the pose and starts the scene. Without one the
        action is still logged but the character stays an observer.

        Seated when the character has a standing seat (``has_standing_seat``)
        or holds an invite. This is a read: the seat for an IC action is
        decided by ``SceneParticipantManager.seat_for_action``, which also
        re-checks the invite on the locked row.
        """
        if character is None:
            return False
        if self.has_standing_seat(character, seated=seated):
            return True
        return self.participants.filter(character_id=character.pk, is_invited=True).exists()

    def has_standing_seat(self, character, *, seated=False):
        """Return True if *character* has a seat that doesn't depend on an invite.

        True when the caller vouches for it (``seated=True``, e.g. the NPC
        contrib after its own access check), the scene is public, or the
        character is the creator or scene staff (``SCENES_STAFF_LOCK``).
        Public is a membership test, so an unknown privacy tier counts as
        invite-only.
        """
        if character is None:
            return False
        if seated or self.privacy == self.Privacy.PUBLIC:
            return True
        if self.creator_id is not None and character.pk == self.creator_id:
            return True
        from evennia_scenes.permissions import is_scene_staff

        return bool(is_scene_staff(character))

    def start(self):
        """Transition from OPEN to ACTIVE on the first seated IC action."""
        if self.status == self.Status.OPEN:
            self.status = self.Status.ACTIVE
            self.started_at = timezone.now()
            self.save(update_fields=["status", "started_at"])

    def close(self, closer=None):
        """Close (pause) the scene.

        Closed PUBLIC and POSE_PRIVATE scenes become visible on the web log
        automatically — no separate publish step is needed.
        """
        if self.status in (self.Status.OPEN, self.Status.ACTIVE):
            self.status = self.Status.CLOSED
            self.ended_at = timezone.now()
            self.save(update_fields=["status", "ended_at"])

    def resume(self):
        """Resume a closed scene, transitioning back to ACTIVE."""
        if self.status == self.Status.CLOSED:
            self.status = self.Status.ACTIVE
            self.ended_at = None
            self.save(update_fields=["status", "ended_at"])


class SceneParticipantQuerySet(models.QuerySet):
    """Queries over scene rows."""

    def seated(self):
        """Rows holding a seat (role participant). Observers are excluded."""
        return self.filter(role=SceneParticipant.Role.PARTICIPANT)


class SceneParticipantManager(models.Manager.from_queryset(SceneParticipantQuerySet)):
    """The only writer of scene rows' role and invite.

    ``seat`` and ``invite`` are the only paths that give a row the
    participant role, and ``invite`` the only one that grants an invite;
    ``seat_for_action`` decides the seat for an IC action; ``arrive`` records
    presence and never seats anyone who has no seat yet; ``revoke`` withdraws
    an invite (or a leftover seat) by demoting the row to observer.
    """

    def seat(self, scene, character, *, by_invite=False, activate=True):
        """Give *character* a seat in *scene*; return ``(participant, change)``.

        Creates the row as a participant or flips an observer row to
        participant (never a second row). ``activate=False`` leaves a new row
        inactive and an inactive row inactive. To invite as well, use
        ``invite``.

        ``by_invite=True`` says the seat is justified only by the row's
        invite. The decision is then made on the locked row (as ``revoke``
        does), the flip re-checks ``is_invited`` in the same UPDATE, and a
        missing row is created as an observer, so an invite withdrawn
        meanwhile leaves the row an observer and ``change`` None. Callers
        check ``participant.role``.

        ``change`` is ``"created"`` (a new participant row), ``"seated"``
        (observer became participant), ``"rejoined"`` (inactive participant
        reactivated) or None (nothing changed for the seat, including a
        by-invite seat that was refused).
        """
        if by_invite:
            with self._locked(scene, character):
                return self._seat(scene, character, by_invite=True, activate=activate)
        return self._seat(scene, character, by_invite=False, activate=activate)

    def _seat(self, scene, character, *, by_invite, activate):
        """``seat``'s body; a by-invite call holds the row lock (``_locked``)."""
        role = SceneParticipant.Role
        participant, created = self.get_or_create(
            scene=scene,
            character=character,
            defaults={
                "character_name": character.key,
                "role": role.OBSERVER if by_invite else role.PARTICIPANT,
                "is_active": activate,
            },
        )
        if created:
            return participant, ("created" if participant.role == role.PARTICIPANT else None)
        change = None
        if participant.role != role.PARTICIPANT:
            # Conditional so concurrent first poses flip the row once. A seat
            # that rests on the invite flips only while the invite holds.
            flip = self.filter(pk=participant.pk, role=role.OBSERVER)
            if by_invite:
                flip = flip.filter(is_invited=True)
            if flip.update(role=role.PARTICIPANT):
                participant.role = role.PARTICIPANT
                change = "seated"
            else:
                participant.refresh_from_db(fields=["role", "is_invited"])
        if activate and not participant.is_active:
            # Presence is recorded even when a by-invite seat was refused.
            participant.rejoin()
            change = change or "rejoined"
        if participant.role != role.PARTICIPANT:
            change = None
        return participant, change

    def arrive(self, scene, character):
        """Record *character* as present in *scene*; return the row.

        A new row is an observer, except for the creator, who is seated. An
        existing row keeps its role (never demoted); an invited row or the
        creator's row is seated through ``seat``. A row that had left is
        reactivated.
        """
        if scene.creator_id is not None and character.pk == scene.creator_id:
            return self.seat(scene, character)[0]
        participant, created = self.get_or_create(
            scene=scene,
            character=character,
            defaults={
                "character_name": character.key,
                "role": SceneParticipant.Role.OBSERVER,
            },
        )
        if created:
            return participant
        if participant.is_invited:
            return self.seat(scene, character, by_invite=True)[0]
        if not participant.is_active:
            participant.rejoin()
        return participant

    def _locked_row(self, scene, character):
        """Return *character*'s row in *scene*, locked; call inside the unit.

        The no-op UPDATE takes the SQLite writer (and the row lock elsewhere)
        before the read, so the decision is made on the row as it is now and
        a later write can't fail with BUSY inside a stale read transaction.
        """
        rows = self.filter(scene=scene, character_id=character.pk)
        rows.update(is_active=F("is_active"))
        return rows.select_for_update().first()

    @contextmanager
    def _locked(self, scene, character):
        """Enter the Topics producer unit, then lock and yield *character*'s row (or None).

        Every write that grants, rests on or withdraws an invite decides
        inside this block, so ``revoke`` and the invite paths serialise: the
        unit first, in the same order as every other Topics writer, then the
        row's writer (``_locked_row``).
        """
        from django.db import router

        from evennia_links.topics import producer_unit

        using = router.db_for_write(SceneParticipant)
        with producer_unit(using), transaction.atomic(using=using):
            yield self._locked_row(scene, character)

    def invite(self, scene, character, *, activate=False, seated_only=False):
        """Invite *character* to *scene*, giving them a seat; return ``(participant, change)``.

        Decided on the locked row, and the role and the invite are written in
        one guarded save, so a concurrent ``revoke`` lands wholly before or
        after it and never leaves an invited observer. ``activate=False``
        leaves a new row inactive and an inactive row inactive (an invite for
        someone elsewhere). ``change`` is as for ``seat``.

        ``seated_only=True`` (the privacy switch) invites only a row that is
        still a participant when it is locked: a row demoted meanwhile by
        ``+scene/uninvite``, or no row at all, is left alone and the call
        returns ``(row or None, None)`` with ``row.is_invited`` False.
        """
        role = SceneParticipant.Role
        with self._locked(scene, character) as participant:
            if participant is None:
                if seated_only:
                    return None, None
                participant, created = self.get_or_create(
                    scene=scene,
                    character=character,
                    defaults={
                        "character_name": character.key,
                        "role": role.PARTICIPANT,
                        "is_invited": True,
                        "is_active": activate,
                    },
                )
                if created:
                    return participant, "created"
            if seated_only and participant.role != role.PARTICIPANT:
                return participant, None
            change = None
            fields = []
            if participant.role != role.PARTICIPANT:
                participant.role = role.PARTICIPANT
                fields.append("role")
                change = "seated"
            if not participant.is_invited:
                participant.is_invited = True
                fields.append("is_invited")
            if fields:
                # One UPDATE for both fields; a Model.save naming is_invited,
                # so the Topics guard sees it.
                participant.save(update_fields=fields)
            if activate and not participant.is_active:
                participant.rejoin()
                change = change or "rejoined"
        return participant, change

    def seat_for_action(self, scene, character, *, seated=False):
        """Decide the seat for *character*'s IC action in *scene*; return the row or None.

        The one seat decision for an IC action (``LogEntry.create_entry``).
        A standing seat (``Scene.has_standing_seat``) is taken directly.
        Otherwise the decision is made on the locked row: an invited row is
        seated by invite; a participant row without an invite in a
        pose-private or view-private scene (a privacy-switch leftover, or a
        row kept by migration 0004) is invited first and then seated. None
        means no seat: no row, an observer without an invite (including a
        revoked row), or an invite withdrawn meanwhile.

        The Topics producer unit is entered before the row is read, in the
        same order as every other Topics writer, so the invite save can't
        deadlock against ``+scene/invite`` or an admin edit.
        """
        if scene.has_standing_seat(character, seated=seated):
            return self.seat(scene, character)[0]
        role = SceneParticipant.Role
        private = (Scene.Privacy.POSE_PRIVATE, Scene.Privacy.VIEW_PRIVATE)
        with self._locked(scene, character) as row:
            if row is None:
                return None
            if not row.is_invited:
                # Observers (walk-ins, revoked rows) are never repaired, and
                # an unknown tier never auto-invites.
                if row.role != role.PARTICIPANT or scene.privacy not in private:
                    return None
                row.is_invited = True
                # update_fields names is_invited so the Topics guard sees it.
                row.save(update_fields=["is_invited"])
            row, _change = self._seat(scene, character, by_invite=True, activate=True)
        return row if row.role == role.PARTICIPANT else None

    def revoke(self, scene, character):
        """Withdraw *character*'s invite or leftover seat in *scene*; return the row or None.

        The row is demoted to an observer without an invite in one guarded
        save. Its pose count, join time, activity and the log are kept. If
        the runner was never told about this character acting without a seat,
        ``runner_notified_at`` is stamped so they aren't told about someone
        they removed. The returned row carries a transient ``had_invite``.

        Returns None, writing nothing, when there is nothing to withdraw: no
        row, an observer without an invite, or the creator or scene staff
        (the command refuses those first; this is a second line of defence).
        Repeating a revoke is harmless.
        """
        from evennia_scenes.permissions import is_scene_staff

        role = SceneParticipant.Role
        with self._locked(scene, character) as row:
            if row is None or character.pk == scene.creator_id or is_scene_staff(character):
                return None
            if not row.is_invited and row.role != role.PARTICIPANT:
                return None
            row.had_invite = row.is_invited
            row.is_invited = False
            row.role = role.OBSERVER
            fields = ["is_invited", "role"]
            if row.runner_notified_at is None:
                row.runner_notified_at = timezone.now()
                fields.append("runner_notified_at")
            # One UPDATE for both fields, so no reader sees a half state; a
            # Model.save naming is_invited, so the Topics guard sees it.
            row.save(update_fields=fields)
        return row


class SceneParticipant(models.Model):
    """
    A character's presence in a scene, as an observer or a seated participant.

    Entering the room records an observer (``SceneParticipantManager.arrive``);
    the creator and invited characters arrive seated. A seat comes from an IC
    action where ``SceneParticipantManager.seat_for_action`` allows it,
    ``+scene/join``, ``+scene/invite`` or opening the scene
    (``SceneParticipantManager.seat``). ``+scene/uninvite``
    (``SceneParticipantManager.revoke``) demotes the row to observer again.
    Tracks join/leave times, pose count (seated IC actions only) and the
    invite flag. Lists and counts of participants use ``seated()``.
    """

    class Role(models.TextChoices):
        PARTICIPANT = "participant", "Participant"
        OBSERVER = "observer", "Observer"

    scene = models.ForeignKey(
        Scene,
        on_delete=models.CASCADE,
        related_name="participants",
    )
    character = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        # Renamed from "scene_participations" to avoid reverse-accessor clash
        # when an existing scenes app is present alongside this contrib.
        related_name="evennia_scene_participations",
    )
    character_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Denormalized character name for display after deletion.",
    )
    joined_at = models.DateTimeField(auto_now_add=True)
    left_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when the character leaves or the scene closes.",
    )
    pose_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(
        default=True,
        help_text="False if the character has left the scene.",
    )
    role = models.CharField(
        max_length=12,
        choices=Role.choices,
        default=Role.PARTICIPANT,
    )
    is_invited = models.BooleanField(
        default=False,
        help_text=("True if explicitly invited to pose in POSE_PRIVATE or VIEW_PRIVATE scenes."),
    )
    runner_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the scene's runner was told this character acted without a seat.",
    )

    objects = SceneParticipantManager()

    class Meta:
        unique_together = [("scene", "character")]  # noqa: RUF012
        ordering = ["joined_at"]  # noqa: RUF012

    def __str__(self):
        status = "active" if self.is_active else "left"
        return f"{self.character_name} in Scene #{self.scene_id} ({status})"

    def leave(self):
        """Mark the participant as having left the scene."""
        self.is_active = False
        self.left_at = timezone.now()
        self.save(update_fields=["is_active", "left_at"])

    def rejoin(self):
        """Re-activate a participant who previously left."""
        self.is_active = True
        self.left_at = None
        self.save(update_fields=["is_active", "left_at"])

    def increment_pose_count(self):
        """Increment the pose count using F() for race safety."""
        from django.db.models import F

        self.pose_count = F("pose_count") + 1
        self.save(update_fields=["pose_count"])
        self.refresh_from_db(fields=["pose_count"])


class LogEntry(models.Model):
    """
    A single captured entry within a scene log.

    Each pose, say, emit, OOC comment, dice roll, combat action, or
    system message in a scene is recorded as a LogEntry. Entries can
    be soft-deleted and edited with version history.
    """

    class LogType(models.TextChoices):
        POSE = "pose", "Pose"
        EMIT = "emit", "Emit"
        SAY = "say", "Say"
        OOC = "ooc", "OOC"
        # Reserved for web-viewer OOC: stored separately so room owners can mute
        # the peanut gallery without affecting in-room OOC.
        WEB_OOC = "web_ooc", "Web OOC"
        DICE = "dice", "Dice"
        COMBAT = "combat", "Combat"
        SYSTEM = "system", "System"
        TABLE_TALK = "table_talk", "Table talk"

    # IC log types: only these (when they count as activity) can seat a
    # character, count a pose or start a scene. A membership test, so a type
    # added later neither seats nor counts until it is named here.
    IC_LOG_TYPES = (
        LogType.POSE,
        LogType.EMIT,
        LogType.SAY,
        LogType.DICE,
        LogType.COMBAT,
        LogType.TABLE_TALK,
    )

    scene = models.ForeignKey(
        Scene,
        on_delete=models.CASCADE,
        related_name="log_entries",
    )
    author = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        help_text="The character who created this entry.",
    )
    author_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Denormalized author name for display after deletion.",
    )
    place_name = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Stored place label for table-talk entries; no Place foreign key.",
    )
    content = models.TextField(
        help_text="The full pose/say/emit/ooc/system text.",
    )
    log_type = models.CharField(
        max_length=10,
        choices=LogType.choices,
        default=LogType.POSE,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_deleted = models.BooleanField(
        default=False,
        help_text="Soft-delete flag for individual entries.",
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Explicit ordering within a scene.",
    )

    class Meta:
        ordering = ["order", "created_at"]  # noqa: RUF012
        indexes = [  # noqa: RUF012
            models.Index(fields=["scene", "created_at"]),
        ]

    def __str__(self):
        return f"LogEntry #{self.pk} ({self.get_log_type_display()}) by {self.author_name}"

    def get_log_type_display(self):
        """Include the immutable place label in every existing log reader."""
        if self.log_type == self.LogType.TABLE_TALK and self.place_name:
            return f"Table talk at {self.place_name}"
        choices = dict(self._meta.get_field("log_type").flatchoices)
        return choices.get(self.log_type, self.log_type)

    def soft_delete(self):
        """Soft-delete this entry."""
        self.is_deleted = True
        self.save(update_fields=["is_deleted"])

    @classmethod
    def create_entry(
        cls,
        scene,
        author,
        content,
        log_type="pose",
        *,
        counts_as_activity=True,
        seated=False,
        place_name="",
    ):
        """
        Create a new log entry in the scene.

        Handles auto-incrementing order. An IC entry (``IC_LOG_TYPES``) that
        counts as activity and whose author gets a seat
        (``SceneParticipantManager.seat_for_action``) seats the author, starts
        the scene and counts the pose. An IC entry
        without a seat is still logged, but only records the author as an
        observer: no seat, no pose count, and the scene does not start. OOC,
        web OOC and system entries never seat, count or start anything.

        Args:
            scene: The Scene instance.
            author: The ObjectDB instance (Character), or None for system entries.
            content: The text content of the entry.
            log_type: One of the LogType choices.
            counts_as_activity: False for attributed environmental/item events.
                These retain ordering and signals without starting the scene,
                registering/rejoining a participant, or incrementing pose counts.
                Ordinary player-authored emits retain the default True.
            seated: True when the caller has already checked that the author
                may act in this scene (the NPC contrib). Skips the invite check.

        Returns:
            The newly created LogEntry instance. Its transient
            ``seat_refused`` attribute is True when an IC entry was logged
            for an author without a seat. This method sends no messages.
        """
        if log_type == cls.LogType.TABLE_TALK and not str(place_name).strip():
            raise ValueError("Table-talk entries require a stored place name.")
        current_max = (
            cls.objects.filter(scene=scene)
            .aggregate(max_order=models.Max("order"))
            .get("max_order")
        ) or 0

        entry = cls.objects.create(
            scene=scene,
            author=author,
            author_name=author.key if author else "System",
            content=content,
            log_type=log_type,
            place_name=place_name if log_type == cls.LogType.TABLE_TALK else "",
            order=current_max + 1,
        )
        entry.seat_refused = False

        # Only a seated author's IC action starts the scene: an authorless
        # entry has nobody to seat, so it is logged without starting anything.
        ic = counts_as_activity and log_type in cls.IC_LOG_TYPES
        if ic and author is not None:
            participant = SceneParticipant.objects.seat_for_action(scene, author, seated=seated)
            if participant is not None:
                scene.start()
                participant.increment_pose_count()
            else:
                # Presence only: logged, but no seat, no count, no start.
                SceneParticipant.objects.arrive(scene, author)
                entry.seat_refused = True

        # Fire signal for cross-system listeners.
        from evennia_scenes.signals import log_entry_created

        log_entry_created.send(sender=cls, entry=entry, scene=scene)

        return entry


class LogEntryVersion(AbstractVersion):
    """Edit history for scene log entries."""

    parent = models.ForeignKey(
        LogEntry,
        on_delete=models.CASCADE,
        related_name="versions",
    )

    class Meta(AbstractVersion.Meta):
        unique_together = [("parent", "version_number")]  # noqa: RUF012
